import io
import os
import random
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from fastapi.testclient import TestClient

from homestead.database import init_db
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.merchants import MANAGER, OWNER, STAFF, add_member
from inventory.shop import get_public_shop_by_slug, save_shop_settings
from inventory.sites import get_public_site_by_slug, save_site_settings
from inventory.stock import add_ledger_entry, list_stock, set_sku_photo
from shared.auth import create_user
from shared.demo import clear_demo_cache
from shared.media import (
    MERCHANT_MEDIA_QUOTA_BYTES,
    RAW_MAX_IMAGE_BYTES,
    SLOT_SPECS,
    detect_image_mime,
)
from shared.merchants import create_merchant


def _make_png(width: int, height: int, *, color=(120, 170, 80)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_noisy_png(width: int, height: int, seed: int = 42) -> bytes:
    rng = random.Random(seed)
    img = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_exif_jpeg() -> bytes:
    img = Image.new("RGB", (96, 64), (180, 120, 60))
    exif = img.getexif()
    exif[0x010F] = "PrivateCameraMake"
    exif[0x0110] = "PrivateCameraModel"
    exif[0x013B] = "PrivateFarmerGPS"
    exif[0x8825] = {1: "N", 3: "W"}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _insert_sku(
    merchant_id: int,
    *,
    name: str,
    sku_code: str,
    price_cents: int = 800,
    on_hand: float = 10,
    category: str = "Pantry",
    listed_on_shop: int = 1,
) -> int:
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO skus (
                merchant_id, zettle_product_uuid, zettle_variant_uuid, name, variant_name,
                sku_code, price_cents, active, category, sell_mode, item_type,
                listed_on_shop, updated_at
            ) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, 'unit', 'product', ?, '2026-01-01T00:00:00')
            """,
            (
                merchant_id,
                f"prod-{sku_code}",
                f"var-{sku_code}",
                name,
                sku_code,
                price_cents,
                category,
                listed_on_shop,
            ),
        )
        sku_id = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()
    if on_hand:
        add_ledger_entry(merchant_id, sku_id, on_hand, "initial", note="Seed")
    return sku_id


class InventoryMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_env = {
            k: os.environ.get(k)
            for k in (
                "FARM_DB_PATH",
                "DEMO_DB_PATH",
                "FARM_COOKIE_SECURE",
                "INVENTORY_COOKIE_SECURE",
            )
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "inv_media.db")
        os.environ["DEMO_DB_PATH"] = os.path.join(self.tmp.name, "inv_media_demo.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        clear_demo_cache()
        init_db()
        init_inventory_db()

        self.owner = create_user("media_owner", "secret123", "Media Owner")
        self.mid = create_merchant("Cedar Creek Farm")
        add_member(self.mid, int(self.owner["id"]), OWNER)

        self.manager = create_user("media_mgr", "secret123", "Media Manager")
        add_member(self.mid, int(self.manager["id"]), MANAGER)

        self.staff = create_user("media_staff", "secret123", "Media Staff")
        add_member(self.mid, int(self.staff["id"]), STAFF)

        self.other = create_user("media_other", "secret123", "Other Owner")
        self.other_mid = create_merchant("Willow Farm")
        add_member(self.other_mid, int(self.other["id"]), OWNER)

        self.sku_id = _insert_sku(
            self.mid,
            name="Wildflower Honey",
            sku_code="HONEY-1",
            price_cents=1200,
            on_hand=12,
            listed_on_shop=1,
        )
        self.sku2_id = _insert_sku(
            self.mid,
            name="Pasture Eggs",
            sku_code="EGGS-1",
            price_cents=700,
            on_hand=8,
            listed_on_shop=0,
        )

        self.owner_il = self._login("media_owner", "secret123")
        self.mgr_il = self._login("media_mgr", "secret123")
        self.staff_il = self._login("media_staff", "secret123")
        self.other_il = self._login("media_other", "secret123")
        self.anon_il = TestClient(inventory_app, follow_redirects=False)

    def tearDown(self):
        clear_demo_cache()
        for k, prev in self.prev_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        self.tmp.cleanup()

    def _login(self, username: str, password: str) -> TestClient:
        client = TestClient(inventory_app, follow_redirects=False)
        r = client.post("/login", data={"username": username, "password": password})
        self.assertEqual(r.status_code, 303, f"Login failed for {username}: {r.text}")
        return client

    def test_sku_photo_auto_compresses_over_2mb_and_exposes_framing(self):
        raw_png = _make_noisy_png(1100, 900, seed=19)
        self.assertGreater(len(raw_png), 2 * 1024 * 1024)

        r = self.owner_il.post(
            "/inventory/stock",
            data={
                "sku_id": str(self.sku_id),
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "focal_x": "32.5",
                "focal_y": "68.5",
                "fit_mode": "contain",
            },
            files={"photo_file": ("big_honey.png", raw_png, "image/png")},
        )
        self.assertEqual(r.status_code, 303)
        self.assertNotIn("Error", r.headers.get("location", ""))

        conn = get_connection()
        try:
            row = conn.execute(
                """
                SELECT content_type, data, focal_x, focal_y, fit_mode,
                       local_override, source_url, byte_size
                FROM sku_photos WHERE sku_id = ?
                """,
                (self.sku_id,),
            ).fetchone()
        finally:
            conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row["content_type"], "image/webp")
        self.assertLessEqual(len(row["data"]), SLOT_SPECS["sku"]["target_bytes"])
        self.assertEqual(row["byte_size"], len(row["data"]))
        self.assertEqual(row["focal_x"], 32.5)
        self.assertEqual(row["focal_y"], 68.5)
        self.assertEqual(row["fit_mode"], "contain")
        self.assertEqual(row["local_override"], 1)
        self.assertEqual(row["source_url"], "")

        # Verify list_stock, public shop, and public site preview all expose framing fields
        stock_row = next(s for s in list_stock(self.mid) if s["id"] == self.sku_id)
        self.assertTrue(stock_row["photo_version"])
        self.assertEqual(stock_row["photo_focal_x"], 32.5)
        self.assertEqual(stock_row["photo_focal_y"], 68.5)
        self.assertEqual(stock_row["photo_fit_mode"], "contain")
        self.assertEqual(stock_row["photo_local_override"], 1)

        save_shop_settings(self.mid, shop_enabled=True, shop_slug="cedar-creek", shop_porch_enabled=True)
        shop_data = get_public_shop_by_slug("cedar-creek")
        shop_prod = next(p for p in shop_data["products"] if p["id"] == self.sku_id)
        self.assertEqual(shop_prod["photo_focal_x"], 32.5)
        self.assertEqual(shop_prod["photo_focal_y"], 68.5)
        self.assertEqual(shop_prod["photo_fit_mode"], "contain")
        self.assertEqual(shop_prod["photo_local_override"], 1)

        save_site_settings(self.mid, site_enabled=True, shop_slug="cedar-creek", show_shop_preview=True)
        site_data = get_public_site_by_slug("cedar-creek")
        site_prod = next(p for p in site_data["shop_products"] if p["id"] == self.sku_id)
        self.assertEqual(site_prod["photo_focal_x"], 32.5)
        self.assertEqual(site_prod["photo_focal_y"], 68.5)
        self.assertEqual(site_prod["photo_fit_mode"], "contain")
        self.assertEqual(site_prod["photo_local_override"], 1)

        # Oversized (>15 MB) upload is rejected cleanly
        too_big = b"\xff\xd8\xff" + (b"\x00" * RAW_MAX_IMAGE_BYTES)
        r_big = self.owner_il.post(
            "/inventory/stock",
            data={"sku_id": str(self.sku2_id), "low_stock_threshold": "5", "sell_mode": "unit"},
            files={"photo_file": ("huge.jpg", too_big, "image/jpeg")},
        )
        self.assertEqual(r_big.status_code, 303)
        self.assertIn("Error", r_big.headers.get("location", ""))

    def test_sku_photo_strips_exif_and_gps(self):
        exif_jpg = _make_exif_jpeg()
        self.assertIn(b"PrivateCameraMake", exif_jpg)
        r = self.owner_il.post(
            "/inventory/stock",
            data={"sku_id": str(self.sku_id), "low_stock_threshold": "5", "sell_mode": "unit"},
            files={"photo_file": ("camera.jpg", exif_jpg, "image/jpeg")},
        )
        self.assertEqual(r.status_code, 303)
        self.assertNotIn("Error", r.headers.get("location", ""))

        r_img = self.owner_il.get(f"/sku-photo/{self.sku_id}")
        self.assertEqual(r_img.status_code, 200)
        self.assertNotIn(b"PrivateCameraMake", r_img.content)
        self.assertNotIn(b"PrivateCameraModel", r_img.content)
        self.assertNotIn(b"PrivateFarmerGPS", r_img.content)
        with Image.open(io.BytesIO(r_img.content)) as out_img:
            self.assertEqual(len(out_img.getexif()), 0)
            self.assertEqual(out_img.getexif().get_ifd(0x8825), {})

    def test_sku_photo_framing_endpoint_json_form_and_scoping(self):
        set_sku_photo(self.mid, self.sku_id, _make_png(32, 32))

        # JSON update via Accept: application/json
        r_json = self.owner_il.post(
            f"/inventory/sku/{self.sku_id}/photo-framing",
            headers={"Accept": "application/json"},
            json={"focal_x": 15.5, "focal_y": 84.5, "fit_mode": "contain"},
        )
        self.assertEqual(r_json.status_code, 200, r_json.text)
        self.assertEqual(
            r_json.json(),
            {
                "ok": True,
                "sku_id": self.sku_id,
                "focal_x": 15.5,
                "focal_y": 84.5,
                "fit_mode": "contain",
            },
        )

        # Form post clamps out-of-range values and redirects to /inventory
        r_form = self.mgr_il.post(
            f"/inventory/sku/{self.sku_id}/photo-framing",
            data={"focal_x": "-25", "focal_y": "140", "fit_mode": "cover"},
        )
        self.assertEqual(r_form.status_code, 303)
        self.assertNotIn("Error", r_form.headers.get("location", ""))
        row = next(s for s in list_stock(self.mid) if s["id"] == self.sku_id)
        self.assertEqual(row["photo_focal_x"], 0.0)
        self.assertEqual(row["photo_focal_y"], 100.0)
        self.assertEqual(row["photo_fit_mode"], "cover")

        # X-Requested-With: fetch returns JSON even for form data
        r_fetch = self.owner_il.post(
            f"/inventory/sku/{self.sku_id}/photo-framing",
            headers={"X-Requested-With": "fetch"},
            data={"focal_x": "42", "focal_y": "58", "fit_mode": "contain"},
        )
        self.assertEqual(r_fetch.status_code, 200)
        self.assertTrue(r_fetch.json()["ok"])
        self.assertEqual(r_fetch.json()["focal_x"], 42.0)

        # Staff forbidden; other tenant gets 404; SKU without photo gets 404
        self.assertIn(
            self.staff_il.post(
                f"/inventory/sku/{self.sku_id}/photo-framing",
                data={"focal_x": "10", "focal_y": "10", "fit_mode": "cover"},
            ).status_code,
            (303, 403),
        )
        r_other = self.other_il.post(
            f"/inventory/sku/{self.sku_id}/photo-framing",
            headers={"Accept": "application/json"},
            json={"focal_x": 10, "focal_y": 10, "fit_mode": "cover"},
        )
        self.assertEqual(r_other.status_code, 404)
        r_missing = self.owner_il.post(
            f"/inventory/sku/{self.sku2_id}/photo-framing",
            headers={"Accept": "application/json"},
            json={"focal_x": 10, "focal_y": 10, "fit_mode": "cover"},
        )
        self.assertEqual(r_missing.status_code, 404)

    def test_sku_photo_50mb_quota_rejection_and_replacement_credit(self):
        tiny = _make_png(16, 16)
        set_sku_photo(self.mid, self.sku_id, tiny)

        # Simulate Zettle-imported photo near the 50 MB quota limit
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE sku_photos
                SET byte_size = ?, local_override = 0, source_url = 'https://image.izettle.com/productimage/o/abc'
                WHERE sku_id = ?
                """,
                (MERCHANT_MEDIA_QUOTA_BYTES - 10, self.sku_id),
            )
            conn.commit()
        finally:
            conn.close()

        # Uploading a new photo to a second SKU exceeds the 50 MB merchant quota
        r_over = self.owner_il.post(
            "/inventory/stock",
            data={"sku_id": str(self.sku2_id), "low_stock_threshold": "5", "sell_mode": "unit"},
            files={"photo_file": ("eggs.png", tiny, "image/png")},
        )
        self.assertEqual(r_over.status_code, 303)
        self.assertIn("quota", r_over.headers.get("location", "").lower())
        self.assertEqual(self.owner_il.get(f"/sku-photo/{self.sku2_id}").status_code, 404)

        # Replacing the first SKU's photo credits old_size, succeeds, and locks local_override=1
        r_rep = self.owner_il.post(
            "/inventory/stock",
            data={"sku_id": str(self.sku_id), "low_stock_threshold": "5", "sell_mode": "unit"},
            files={"photo_file": ("honey_new.png", tiny, "image/png")},
        )
        self.assertEqual(r_rep.status_code, 303)
        self.assertNotIn("Error", r_rep.headers.get("location", ""))

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT local_override, source_url, byte_size FROM sku_photos WHERE sku_id = ?",
                (self.sku_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["local_override"], 1)
        self.assertEqual(row["source_url"], "")
        self.assertLess(row["byte_size"], 100 * 1024)

    def test_sku_photo_get_headers_304_and_immutable_v_guard(self):
        save_shop_settings(self.mid, shop_enabled=True, shop_slug="cedar-headers", shop_porch_enabled=True)
        ver = set_sku_photo(self.mid, self.sku_id, _make_png(24, 24))
        priv_ver = set_sku_photo(self.mid, self.sku2_id, _make_png(24, 24))

        # Public photo without v -> max-age=300, NO immutable, hardened headers
        r_no_v = self.anon_il.get(f"/sku-photo/{self.sku_id}")
        self.assertEqual(r_no_v.status_code, 200)
        self.assertEqual(r_no_v.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_no_v.headers.get("content-security-policy"), "default-src 'none'")
        cc_no_v = r_no_v.headers.get("cache-control", "")
        self.assertIn("public", cc_no_v)
        self.assertIn("max-age=300", cc_no_v)
        self.assertNotIn("immutable", cc_no_v)
        self.assertEqual(r_no_v.headers.get("etag"), f'"{ver}"')
        self.assertIn(detect_image_mime(r_no_v.content), ("image/webp", "image/jpeg"))

        # Public photo with mismatched v -> NO immutable
        r_wrong_v = self.anon_il.get(f"/sku-photo/{self.sku_id}?v=stale123")
        self.assertEqual(r_wrong_v.status_code, 200)
        self.assertNotIn("immutable", r_wrong_v.headers.get("cache-control", ""))

        # Public photo with matching v == photo_version -> max-age=31536000, immutable
        r_match_v = self.anon_il.get(f"/sku-photo/{self.sku_id}?v={ver}")
        self.assertEqual(r_match_v.status_code, 200)
        self.assertEqual(
            r_match_v.headers.get("cache-control"),
            "public, max-age=31536000, immutable",
        )
        self.assertEqual(r_match_v.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_match_v.headers.get("content-security-policy"), "default-src 'none'")

        # If-None-Match returns 304 with identical security and cache headers
        for inm in (f'"{ver}"', f'W/"{ver}"', "*"):
            r_304 = self.anon_il.get(
                f"/sku-photo/{self.sku_id}?v={ver}",
                headers={"If-None-Match": inm},
            )
            self.assertEqual(r_304.status_code, 304)
            self.assertEqual(r_304.content, b"")
            self.assertEqual(r_304.headers.get("etag"), f'"{ver}"')
            self.assertEqual(r_304.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(r_304.headers.get("content-security-policy"), "default-src 'none'")
            self.assertEqual(
                r_304.headers.get("cache-control"),
                "public, max-age=31536000, immutable",
            )

        # Private photo: owner matching v gets private immutable; without v gets private no-cache
        r_priv_match = self.owner_il.get(f"/sku-photo/{self.sku2_id}?v={priv_ver}")
        self.assertEqual(r_priv_match.status_code, 200)
        self.assertEqual(
            r_priv_match.headers.get("cache-control"),
            "private, max-age=31536000, immutable",
        )
        r_priv_no_v = self.owner_il.get(f"/sku-photo/{self.sku2_id}")
        self.assertEqual(r_priv_no_v.status_code, 200)
        self.assertEqual(r_priv_no_v.headers.get("cache-control"), "private, no-cache")

        # Anon with If-None-Match: * on private photo still receives 404
        r_priv_anon = self.anon_il.get(
            f"/sku-photo/{self.sku2_id}?v={priv_ver}",
            headers={"If-None-Match": "*"},
        )
        self.assertEqual(r_priv_anon.status_code, 404)

    def test_inventory_sync_photos_endpoint(self):
        fake_res = {"imported": 3, "skipped": 2, "failed": 1, "remaining": 4}
        with patch(
            "inventory.sync.sync_missing_zettle_photos",
            return_value=fake_res,
            create=True,
        ) as mock_sync:
            r_json = self.owner_il.post(
                "/inventory/sync-photos",
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r_json.status_code, 200, r_json.text)
            self.assertEqual(r_json.json(), {"ok": True, **fake_res})
            mock_sync.assert_called_once_with(self.mid)

            r_redir = self.mgr_il.post("/inventory/sync-photos")
            self.assertEqual(r_redir.status_code, 303)
            loc = r_redir.headers.get("location", "")
            self.assertIn("/inventory?msg=", loc)
            self.assertIn("Imported+3+photos", loc)
            self.assertIn("4+remaining", loc)

            mock_sync.reset_mock()
            r_staff = self.staff_il.post("/inventory/sync-photos")
            self.assertIn(r_staff.status_code, (303, 403))
            mock_sync.assert_not_called()

            r_anon = self.anon_il.post("/inventory/sync-photos")
            self.assertEqual(r_anon.status_code, 303)
            self.assertEqual(r_anon.headers.get("location"), "/login")
            mock_sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
