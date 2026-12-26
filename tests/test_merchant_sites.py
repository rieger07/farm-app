import base64
import io
import os
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
from fastapi.testclient import TestClient

from homestead.database import init_db
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.marketplaces import archive_marketplace, save_marketplace
from inventory.merchants import MANAGER, OWNER, STAFF, add_member
from inventory.shop import save_shop_settings
from inventory.sites import (
    get_public_site_by_slug,
    get_site_settings,
    list_merchant_sites_for_admin,
    list_site_media,
    suspend_merchant_site,
    unsuspend_merchant_site,
)
from inventory.stock import add_ledger_entry, set_sku_photo
from shared.auth import create_user
from shared.demo import clear_demo_cache
from shared.demo_seed import DEMO_SHOP_SLUG
from shared.media import MERCHANT_MEDIA_QUOTA_BYTES, detect_image_mime
from shared.merchants import create_merchant

# Minimal valid 1x1 PNG bytes (magic bytes + IHDR/IDAT/IEND).
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _make_noisy_png(width: int, height: int, seed: int = 7) -> bytes:
    rng = random.Random(seed)
    img = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_exif_jpeg() -> bytes:
    img = Image.new("RGB", (80, 60), (90, 150, 70))
    exif = img.getexif()
    exif[0x010F] = "SiteSecretMake"
    exif[0x013B] = "SitePrivateGPS"
    exif[0x8825] = {1: "N", 3: "W"}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _insert_sku(
    merchant_id: int,
    *,
    name: str,
    sku_code: str,
    price_cents: int,
    on_hand: float = 0,
    category: str = "Eggs",
    sell_mode: str = "unit",
    item_type: str = "product",
    listed_on_shop: int = 0,
) -> int:
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO skus (
                merchant_id, zettle_product_uuid, zettle_variant_uuid, name, variant_name,
                sku_code, price_cents, active, category, sell_mode, item_type,
                listed_on_shop, updated_at
            ) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, ?, ?, ?, '2026-01-01T00:00:00')
            """,
            (
                merchant_id,
                f"prod-{sku_code}",
                f"var-{sku_code}",
                name,
                sku_code,
                price_cents,
                category,
                sell_mode,
                item_type,
                listed_on_shop,
            ),
        )
        sku_id = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()
    if on_hand:
        add_ledger_entry(merchant_id, sku_id, on_hand, "initial", note="Initial seed")
    return sku_id


class MerchantSitesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_env = {
            k: os.environ.get(k)
            for k in (
                "FARM_DB_PATH",
                "DEMO_DB_PATH",
                "FARM_COOKIE_SECURE",
                "INVENTORY_COOKIE_SECURE",
                "DEMO_ENABLED",
                "DEMO_RESET_HOURS",
                "DEMO_RESET_COOLDOWN_SECONDS",
                "RESEND_API_KEY",
                "RESEND_FROM_EMAIL",
                "CONTACT_FROM_EMAIL",
            )
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "sites.db")
        os.environ["DEMO_DB_PATH"] = os.path.join(self.tmp.name, "sites_demo.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        os.environ["DEMO_ENABLED"] = "1"
        os.environ["DEMO_RESET_HOURS"] = "4"
        os.environ["DEMO_RESET_COOLDOWN_SECONDS"] = "60"
        os.environ.pop("RESEND_API_KEY", None)
        os.environ.pop("RESEND_FROM_EMAIL", None)
        os.environ.pop("CONTACT_FROM_EMAIL", None)
        clear_demo_cache()
        init_db()
        init_inventory_db()

        self.owner = create_user("owner1", "secret123", "Owner One")
        self.mid = create_merchant("Maple Ridge Farm")
        add_member(self.mid, int(self.owner["id"]), OWNER)

        self.manager = create_user("mgr1", "secret123", "Manager One")
        add_member(self.mid, int(self.manager["id"]), MANAGER)

        self.staff = create_user("staff1", "secret123", "Staff One")
        add_member(self.mid, int(self.staff["id"]), STAFF)

        self.other = create_user("owner2", "secret123", "Owner Two")
        self.other_mid = create_merchant("Oak Valley Farm")
        add_member(self.other_mid, int(self.other["id"]), OWNER)

        self.owner_il = self._login("owner1", "secret123")
        self.mgr_il = self._login("mgr1", "secret123")
        self.staff_il = self._login("staff1", "secret123")
        self.other_il = self._login("owner2", "secret123")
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

    def _enable_site(
        self,
        client: TestClient | None = None,
        *,
        slug: str = "maple-ridge",
        extra: dict | None = None,
    ) -> str:
        c = client or self.owner_il
        data = {
            "site_enabled": "1",
            "shop_slug": slug,
            "theme_key": "meadow",
            "display_name": "Maple Ridge Farm",
            "tagline": "Pasture-raised meats and eggs.",
            "about_title": "About Our Farm",
            "about_body": "First paragraph.\n\nSecond paragraph.",
            "highlights_text": "Pasture-raised\nNon-GMO feed\nFamily owned",
            "show_shop_preview": "1",
            "show_markets": "1",
            "contact_form_enabled": "1",
        }
        if extra:
            data.update(extra)
        r = c.post("/website/settings", data=data)
        self.assertEqual(r.status_code, 303, r.text)
        return slug

    def _get_merchant_slug(self, merchant_id: int) -> str:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT shop_slug FROM merchants WHERE id = ?", (merchant_id,)
            ).fetchone()
            return (row["shop_slug"] or "") if row else ""
        finally:
            conn.close()

    def test_migration_0023_schema(self):
        conn = get_connection()
        try:
            mig = conn.execute(
                "SELECT version, name FROM schema_migrations WHERE version = 23"
            ).fetchone()
            self.assertIsNotNone(mig)
            self.assertEqual(mig["name"], "merchant_sites")

            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertIn("merchant_sites", tables)
            self.assertIn("merchant_site_media", tables)
            self.assertIn("merchant_site_inquiries", tables)

            mp_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(marketplaces)").fetchall()
            }
            self.assertIn("show_on_site", mp_cols)
            self.assertIn("public_schedule", mp_cols)
        finally:
            conn.close()

    def test_role_access_and_sidebar_nav(self):
        r_owner = self.owner_il.get("/website")
        self.assertEqual(r_owner.status_code, 200)
        self.assertIn('href="/website"', r_owner.text)
        self.assertIn("Website", r_owner.text)

        r_mgr = self.mgr_il.get("/website")
        self.assertEqual(r_mgr.status_code, 200)
        self.assertIn('href="/website"', r_mgr.text)

        r_owner_post = self.owner_il.post(
            "/website/settings",
            data={"site_enabled": "1", "display_name": "Owner Updated"},
        )
        self.assertEqual(r_owner_post.status_code, 303)

        r_mgr_post = self.mgr_il.post(
            "/website/settings",
            data={"site_enabled": "1", "display_name": "Manager Updated"},
        )
        self.assertEqual(r_mgr_post.status_code, 303)

        r_staff_get = self.staff_il.get("/website")
        self.assertIn(r_staff_get.status_code, (303, 403))

        r_staff_post = self.staff_il.post(
            "/website/settings",
            data={"site_enabled": "0", "display_name": "Hacked By Staff"},
        )
        self.assertIn(r_staff_post.status_code, (303, 403))

        r_staff_page = self.staff_il.get("/farm-stand")
        self.assertEqual(r_staff_page.status_code, 200)
        self.assertNotIn('href="/website"', r_staff_page.text)

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT site_enabled, display_name FROM merchant_sites WHERE merchant_id = ?",
                (self.mid,),
            ).fetchone()
            self.assertEqual(int(row["site_enabled"]), 1)
            self.assertEqual(row["display_name"], "Manager Updated")
        finally:
            conn.close()

    def test_settings_shared_slug_url_validation_and_xss_escaping(self):
        # Blank shop_slug auto-generates a slug on merchants.shop_slug
        r = self.owner_il.post(
            "/website/settings",
            data={"site_enabled": "1", "shop_slug": "", "display_name": "Maple Ridge Farm"},
        )
        self.assertEqual(r.status_code, 303)
        auto_slug = self._get_merchant_slug(self.mid)
        self.assertTrue(auto_slug)
        self.assertEqual(self.anon_il.get(f"/f/{auto_slug}").status_code, 200)

        # Enable Farm Stand with same merchant so /shop/<slug> matches
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug=auto_slug,
            shop_porch_enabled=True,
        )
        self.assertEqual(self.anon_il.get(f"/shop/{auto_slug}").status_code, 200)

        # Updating shop_slug updates BOTH /f/<slug> and /shop/<slug>
        new_slug = "maple-ridge-2026"
        r2 = self.owner_il.post(
            "/website/settings",
            data={"site_enabled": "1", "shop_slug": new_slug, "display_name": "Maple Ridge Farm"},
        )
        self.assertEqual(r2.status_code, 303)
        self.assertEqual(self._get_merchant_slug(self.mid), new_slug)
        self.assertEqual(self.anon_il.get(f"/f/{new_slug}").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/shop/{new_slug}").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/f/{auto_slug}").status_code, 404)

        # Invalid URL schemes rejected or stripped and never rendered
        self.owner_il.post(
            "/website/settings",
            data={
                "site_enabled": "1",
                "shop_slug": new_slug,
                "announcement_text": "Open Saturday",
                "announcement_url": "javascript:alert(1)",
                "maps_url": "data:text/html,<script>alert(2)</script>",
                "social_instagram": "javascript:alert(3)",
                "social_facebook": "data:text/html,evil",
            },
        )
        pub_urls = self.anon_il.get(f"/f/{new_slug}")
        self.assertEqual(pub_urls.status_code, 200)
        admin_urls = self.owner_il.get("/website")
        self.assertEqual(admin_urls.status_code, 200)
        for body in (pub_urls.text, admin_urls.text):
            self.assertNotIn("javascript:alert(", body)
            self.assertNotIn("data:text/html", body)

        conn = get_connection()
        try:
            url_row = conn.execute(
                """
                SELECT announcement_url, maps_url, social_instagram, social_facebook
                FROM merchant_sites WHERE merchant_id = ?
                """,
                (self.mid,),
            ).fetchone()
            for col in ("announcement_url", "maps_url", "social_instagram", "social_facebook"):
                val = (url_row[col] or "").lower()
                self.assertFalse(val.startswith(("javascript:", "data:")), f"{col}={val!r}")
        finally:
            conn.close()

        # XSS payloads are HTML-escaped on /f/<slug> and /website
        xss = '<script>alert("xss")</script>'
        self.owner_il.post(
            "/website/settings",
            data={
                "site_enabled": "1",
                "shop_slug": new_slug,
                "display_name": f"Farm {xss}",
                "tagline": f"Tag {xss}",
                "about_body": f"Story {xss}",
                "highlights_text": f"Highlight {xss}",
                "faq_q": [f"Question {xss}"],
                "faq_a": [f"Answer {xss}"],
            },
        )
        for path, client in ((f"/f/{new_slug}", self.anon_il), ("/website", self.owner_il)):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertNotIn(xss, resp.text, f"Unescaped XSS in {path}")
            self.assertIn("&lt;script&gt;", resp.text, f"Expected escaped script tag in {path}")

    def test_media_upload_limits_and_access_control(self):
        # Reject non-image bytes
        r_bad = self.owner_il.post(
            "/website/media",
            data={"slot": "logo", "caption": "Not an image"},
            files={"photo_file": ("bad.png", b"not an image at all", "image/png")},
        )
        self.assertEqual(r_bad.status_code, 303)
        conn = get_connection()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM merchant_site_media WHERE merchant_id = ?",
                    (self.mid,),
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

        # Upload logo twice -> replaces previous logo
        for cap in ("Logo 1", "Logo 2"):
            r = self.owner_il.post(
                "/website/media",
                data={"slot": "logo", "caption": cap},
                files={"photo_file": ("logo.png", _TINY_PNG, "image/png")},
            )
            self.assertEqual(r.status_code, 303)

        # Upload hero twice -> replaces previous hero
        for cap in ("Hero 1", "Hero 2"):
            r = self.owner_il.post(
                "/website/media",
                data={"slot": "hero", "caption": cap},
                files={"photo_file": ("hero.png", _TINY_PNG, "image/png")},
            )
            self.assertEqual(r.status_code, 303)

        # Upload 7 gallery photos -> allows 6, rejects 7th
        for i in range(1, 8):
            r = self.owner_il.post(
                "/website/media",
                data={"slot": "gallery", "caption": f"Gallery {i}"},
                files={"photo_file": (f"g{i}.png", _TINY_PNG, "image/png")},
            )
            self.assertEqual(r.status_code, 303)

        conn = get_connection()
        try:
            logo_rows = conn.execute(
                "SELECT id, caption, version FROM merchant_site_media WHERE merchant_id = ? AND slot = 'logo'",
                (self.mid,),
            ).fetchall()
            hero_rows = conn.execute(
                "SELECT id, caption, version FROM merchant_site_media WHERE merchant_id = ? AND slot = 'hero'",
                (self.mid,),
            ).fetchall()
            gal_rows = conn.execute(
                "SELECT id, caption, version FROM merchant_site_media WHERE merchant_id = ? AND slot = 'gallery' ORDER BY id",
                (self.mid,),
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual(len(logo_rows), 1)
        self.assertEqual(logo_rows[0]["caption"], "Logo 2")
        self.assertEqual(len(hero_rows), 1)
        self.assertEqual(hero_rows[0]["caption"], "Hero 2")
        self.assertEqual(len(gal_rows), 6)
        self.assertNotIn("Gallery 7", [r["caption"] for r in gal_rows])

        logo_id = int(logo_rows[0]["id"])
        logo_ver = str(logo_rows[0]["version"])

        # While site_enabled == 0: anon -> 404, owner -> 200, other tenant -> 404
        self.assertEqual(self.anon_il.get(f"/site-media/{logo_id}").status_code, 404)
        self.assertEqual(self.other_il.get(f"/site-media/{logo_id}").status_code, 404)
        r_own_media = self.owner_il.get(f"/site-media/{logo_id}")
        self.assertEqual(r_own_media.status_code, 200)
        self.assertIn(detect_image_mime(r_own_media.content), ("image/webp", "image/png"))
        self.assertIn(
            r_own_media.headers.get("content-type", "").split(";")[0].strip(),
            ("image/webp", "image/png"),
        )
        self.assertEqual(r_own_media.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_own_media.headers.get("content-security-policy"), "default-src 'none'")

        # Cross-tenant delete fails and leaves media intact
        self.other_il.post(f"/website/media/{logo_id}/delete")
        self.assertEqual(self.owner_il.get(f"/site-media/{logo_id}").status_code, 200)

        # Enable site -> anon gets 200 with public + immutable cache headers when ?v matches
        self._enable_site(slug="maple-media")
        r_pub_media = self.anon_il.get(f"/site-media/{logo_id}?v={logo_ver}")
        self.assertEqual(r_pub_media.status_code, 200)
        cc = r_pub_media.headers.get("cache-control", "").lower()
        self.assertIn("public", cc)
        self.assertIn("immutable", cc)

        # Owner can delete own media
        self.assertEqual(self.owner_il.post(f"/website/media/{logo_id}/delete").status_code, 303)
        self.assertEqual(self.anon_il.get(f"/site-media/{logo_id}").status_code, 404)

    def test_public_site_etag_shop_preview_sku_photo_markets_and_seo(self):
        slug = "maple-public"
        # Missing slug or disabled site -> 404
        self.assertEqual(self.anon_il.get("/f/nonexistent-farm").status_code, 404)
        self.assertEqual(self.anon_il.get("/f/nonexistent-farm/robots.txt").status_code, 404)
        self.assertEqual(self.anon_il.get("/f/nonexistent-farm/sitemap.xml").status_code, 404)

        self.owner_il.post(
            "/website/settings",
            data={"site_enabled": "0", "shop_slug": slug, "display_name": "Maple Public"},
        )
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/robots.txt").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/sitemap.xml").status_code, 404)

        # Seed 7 in-stock listed non-fee SKUs + excluded SKUs
        for i in range(1, 8):
            _insert_sku(
                self.mid,
                name=f"Listed Item {i}",
                sku_code=f"LST-{i}",
                price_cents=500 + i * 100,
                on_hand=5,
                listed_on_shop=1,
            )
        _insert_sku(
            self.mid,
            name="Out Of Stock Listed",
            sku_code="OOS-1",
            price_cents=900,
            on_hand=0,
            listed_on_shop=1,
        )
        _insert_sku(
            self.mid,
            name="Unlisted Secret Item",
            sku_code="UNL-1",
            price_cents=1200,
            on_hand=10,
            listed_on_shop=0,
        )
        _insert_sku(
            self.mid,
            name="Card Processing Fee",
            sku_code="FEE-1",
            price_cents=100,
            on_hand=10,
            item_type="fee",
            listed_on_shop=1,
        )

        # Add a SKU photo to one listed SKU while shop_enabled == 0
        photo_sku_id = _insert_sku(
            self.mid,
            name="Photo Listed Eggs",
            sku_code="PHO-1",
            price_cents=700,
            on_hand=10,
            listed_on_shop=1,
        )
        set_sku_photo(self.mid, photo_sku_id, _TINY_PNG)
        unlisted_photo_sku_id = _insert_sku(
            self.mid,
            name="Private Photo Item",
            sku_code="PHO-2",
            price_cents=700,
            on_hand=10,
            listed_on_shop=0,
        )
        set_sku_photo(self.mid, unlisted_photo_sku_id, _TINY_PNG)

        # Seed marketplaces: 1 active opt-in, 1 active opt-out, 1 inactive opt-in
        mp_show = save_marketplace(self.mid, "Saturday River Market", location="Main St")
        mp_hide = save_marketplace(self.mid, "Secret Wholesale Drop", location="Back Dock")
        mp_archived = save_marketplace(self.mid, "Retired Sunday Market", location="Old Lot")
        archive_marketplace(self.mid, mp_archived)

        self.owner_il.post(
            "/website/markets",
            data={
                f"show_on_site_{mp_show}": "1",
                f"schedule_{mp_show}": "Saturdays 8 AM - 12 PM",
                f"schedule_{mp_hide}": "Never show",
            },
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE marketplaces SET show_on_site = 1, public_schedule = 'Sundays 9 AM' WHERE id = ?",
                (mp_archived,),
            )
            conn.commit()
        finally:
            conn.close()

        # Before enabling site, photo is still private (shop_enabled=0, site_enabled=0)
        self.assertEqual(self.anon_il.get(f"/sku-photo/{photo_sku_id}").status_code, 404)

        # Enable site (shop_enabled remains 0)
        self._enable_site(slug=slug)

        # Public /sku-photo/{sku_id} works when listed_on_shop=1 and site_enabled=1 even if shop_enabled=0
        r_photo = self.anon_il.get(f"/sku-photo/{photo_sku_id}")
        self.assertEqual(r_photo.status_code, 200)
        self.assertIn(detect_image_mime(r_photo.content), ("image/webp", "image/jpeg"))
        self.assertEqual(r_photo.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_photo.headers.get("content-security-policy"), "default-src 'none'")
        self.assertEqual(self.anon_il.get(f"/sku-photo/{unlisted_photo_sku_id}").status_code, 404)

        # Public /f/{slug}: 200 with ETag & Cache-Control, If-None-Match -> 304
        r_pub = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub.status_code, 200)
        etag = r_pub.headers.get("etag")
        cc = r_pub.headers.get("cache-control", "")
        self.assertTrue(etag)
        self.assertIn("public", cc.lower())
        r_304 = self.anon_il.get(f"/f/{slug}", headers={"If-None-Match": etag})
        self.assertEqual(r_304.status_code, 304)

        # Shop preview: max 6 in-stock listed non-fee SKUs, excludes OOS / unlisted / fee
        shown_listed = sum(
            1
            for name in [*(f"Listed Item {i}" for i in range(1, 8)), "Photo Listed Eggs"]
            if name in r_pub.text
        )
        self.assertEqual(shown_listed, 6)
        self.assertNotIn("Out Of Stock Listed", r_pub.text)
        self.assertNotIn("Unlisted Secret Item", r_pub.text)
        self.assertNotIn("Card Processing Fee", r_pub.text)

        # Opt-in active marketplaces only
        self.assertIn("Saturday River Market", r_pub.text)
        self.assertIn("Saturdays 8 AM - 12 PM", r_pub.text)
        self.assertNotIn("Secret Wholesale Drop", r_pub.text)
        self.assertNotIn("Retired Sunday Market", r_pub.text)

        # robots.txt and sitemap.xml return 200 when enabled
        r_robots = self.anon_il.get(f"/f/{slug}/robots.txt")
        self.assertEqual(r_robots.status_code, 200)
        self.assertIn(f"/f/{slug}/sitemap.xml", r_robots.text)
        r_sitemap = self.anon_il.get(f"/f/{slug}/sitemap.xml")
        self.assertEqual(r_sitemap.status_code, 200)
        self.assertIn(f"/f/{slug}", r_sitemap.text)

        # Hiding shop preview & markets suppresses them
        self.owner_il.post(
            "/website/settings",
            data={
                "site_enabled": "1",
                "shop_slug": slug,
                "display_name": "Maple Public",
                "show_shop_preview": "0",
                "show_markets": "0",
            },
        )
        r_hidden = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_hidden.status_code, 200)
        self.assertNotIn("Listed Item 1", r_hidden.text)
        self.assertNotIn("Saturday River Market", r_hidden.text)

    def test_contact_form_honeypot_inbox_status_rate_limit_and_toggle(self):
        slug = self._enable_site(slug="maple-contact")

        # Honeypot returns 200 {"ok": true} and inserts NO row
        r_spam = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.1"},
            json={
                "name": "Spam Bot",
                "email": "bot@spam.example",
                "phone": "555-0000",
                "message": "Buy cheap links",
                "website": "http://spam.example",
            },
        )
        self.assertEqual(r_spam.status_code, 200)
        self.assertEqual(r_spam.json(), {"ok": True})
        conn = get_connection()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM merchant_site_inquiries").fetchone()[0],
                0,
            )
        finally:
            conn.close()

        # Valid submission persists and appears in /website inbox
        r_ok = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.2"},
            json={
                "name": "Clara Buyer",
                "email": "clara@example.com",
                "phone": "555-0142",
                "message": "Do you have duck eggs this weekend?",
                "website": "",
            },
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json(), {"ok": True})

        conn = get_connection()
        try:
            inq = conn.execute(
                "SELECT id, status FROM merchant_site_inquiries WHERE merchant_id = ?",
                (self.mid,),
            ).fetchone()
            self.assertIsNotNone(inq)
            inq_id = int(inq["id"])
            self.assertEqual(inq["status"], "new")
        finally:
            conn.close()

        r_inbox = self.owner_il.get("/website")
        self.assertEqual(r_inbox.status_code, 200)
        self.assertIn("Clara Buyer", r_inbox.text)
        self.assertIn("Do you have duck eggs this weekend?", r_inbox.text)

        # Cross-tenant status update leaves inquiry status unchanged
        self.other_il.post(
            f"/website/inquiries/{inq_id}/status",
            data={"status": "archived"},
        )
        conn = get_connection()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM merchant_site_inquiries WHERE id = ?", (inq_id,)
                ).fetchone()["status"],
                "new",
            )
        finally:
            conn.close()

        # Owner status updates: new -> read -> archived
        for new_status in ("read", "archived"):
            r_st = self.owner_il.post(
                f"/website/inquiries/{inq_id}/status",
                data={"status": new_status},
            )
            self.assertEqual(r_st.status_code, 303)
            conn = get_connection()
            try:
                self.assertEqual(
                    conn.execute(
                        "SELECT status FROM merchant_site_inquiries WHERE id = ?", (inq_id,)
                    ).fetchone()["status"],
                    new_status,
                )
            finally:
                conn.close()

        # Rate limit: 5 submissions succeed, 6th from same IP returns 429
        rl_ip = "198.51.100.50"
        for i in range(1, 6):
            r_rl = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": rl_ip},
                json={
                    "name": f"Visitor {i}",
                    "email": f"v{i}@example.com",
                    "message": f"Inquiry #{i}",
                    "website": "",
                },
            )
            self.assertEqual(r_rl.status_code, 200, f"Request {i} failed: {r_rl.text}")
        r_rl_6 = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": rl_ip},
            json={
                "name": "Visitor 6",
                "email": "v6@example.com",
                "message": "Should be rate limited",
                "website": "",
            },
        )
        self.assertEqual(r_rl_6.status_code, 429)

        # Contact form disabled -> returns 400
        self._enable_site(slug=slug, extra={"contact_form_enabled": "0"})
        r_off = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.99"},
            json={
                "name": "Late Visitor",
                "email": "late@example.com",
                "message": "Still open?",
                "website": "",
            },
        )
        self.assertEqual(r_off.status_code, 400)

    def test_demo_mode_public_site_and_bypass(self):
        # Seed demo DB by hitting /demo on a visitor client
        demo_client = TestClient(inventory_app, follow_redirects=False)
        r_enter = demo_client.get("/demo")
        self.assertEqual(r_enter.status_code, 303)

        # Confirm Meadowbrook Heritage Farm website is enabled in demo DB
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        dconn.row_factory = sqlite3.Row
        try:
            row = dconn.execute(
                """
                SELECT m.shop_slug, ms.site_enabled, ms.display_name
                FROM merchants m
                JOIN merchant_sites ms ON ms.merchant_id = m.id
                WHERE m.shop_slug = ?
                """,
                (DEMO_SHOP_SLUG,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(int(row["site_enabled"]), 1)
            media_row = dconn.execute(
                "SELECT id FROM merchant_site_media ORDER BY id LIMIT 1"
            ).fetchone()
        finally:
            dconn.close()

        # Anonymous visitor carrying only the demo DB cookie (no auth session cookie)
        # reaches /f/<demo_slug> cleanly with 200 and x-demo-mode: 1
        anon = TestClient(inventory_app, follow_redirects=False)
        anon.cookies.set("inv_demo", "1")
        r_site = anon.get(f"/f/{DEMO_SHOP_SLUG}")
        self.assertEqual(r_site.status_code, 200)
        self.assertEqual(r_site.headers.get("x-demo-mode"), "1")
        self.assertIn("Meadowbrook", r_site.text)

        # /api/site/... bypasses login redirect (returns 200 JSON, not 303)
        r_contact = anon.post(
            f"/api/site/{DEMO_SHOP_SLUG}/contact",
            headers={"x-forwarded-for": "192.0.2.77"},
            json={
                "name": "Demo Shopper",
                "email": "shopper@example.com",
                "message": "Hello from demo test!",
                "website": "",
            },
        )
        self.assertEqual(r_contact.status_code, 200, r_contact.text)
        self.assertEqual(r_contact.json(), {"ok": True})

        # /site-media/... bypasses login redirect (200 if media exists, 404 otherwise; never 303)
        media_id = int(media_row["id"]) if media_row else 999999
        r_media = anon.get(f"/site-media/{media_id}")
        self.assertEqual(r_media.status_code, 200 if media_row else 404)

        # Truly unauthenticated non-demo visitor also bypasses login redirect for /site-media & /api/site
        fresh_anon = TestClient(inventory_app, follow_redirects=False)
        self.assertEqual(fresh_anon.get("/site-media/999999").status_code, 404)
        self.assertEqual(
            fresh_anon.post(
                "/api/site/nonexistent-farm/contact",
                json={"name": "A", "email": "a@example.com", "message": "Hi"},
            ).status_code,
            404,
        )

    def test_hero_style_options_and_rendering(self):
        # Migration 0024 adds merchant_sites.hero_style defaulting to 'banner'
        conn = get_connection()
        try:
            cols = {
                str(r["name"]): r
                for r in conn.execute("PRAGMA table_info(merchant_sites)").fetchall()
            }
            self.assertIn("hero_style", cols)
            self.assertEqual(str(cols["hero_style"]["dflt_value"]).strip("'\""), "banner")
        finally:
            conn.close()

        slug = self._enable_site(slug="hero-farm")

        # Upload both logo and hero so we can verify no duplicate hero logo is rendered
        self.assertEqual(
            self.owner_il.post(
                "/website/media",
                data={"slot": "logo", "caption": "Farm logo"},
                files={"photo_file": ("logo.png", _TINY_PNG, "image/png")},
            ).status_code,
            303,
        )
        self.assertEqual(
            self.owner_il.post(
                "/website/media",
                data={"slot": "hero", "caption": "Farm banner"},
                files={"photo_file": ("hero.png", _TINY_PNG, "image/png")},
            ).status_code,
            303,
        )

        # /website renders the hero_style selector with all three choices
        r_admin = self.owner_il.get("/website")
        self.assertEqual(r_admin.status_code, 200)
        self.assertIn('name="hero_style"', r_admin.text)
        for opt in ("banner", "above", "split"):
            self.assertIn(f'value="{opt}"', r_admin.text)

        # Default and explicit valid styles render the corresponding hero class without duplicate logo
        expected_classes = (
            ("banner", "fsite-hero-banner"),
            ("above", "fsite-hero-above"),
            ("split", "fsite-hero-split"),
        )
        for style_key, expected_cls in expected_classes:
            r_save = self.owner_il.post(
                "/website/settings",
                data={
                    "site_enabled": "1",
                    "shop_slug": slug,
                    "theme_key": "meadow",
                    "hero_style": style_key,
                    "display_name": "Hero Farm",
                },
            )
            self.assertEqual(r_save.status_code, 303)
            self.assertNotIn("Error", r_save.headers.get("location", ""))

            r_pub = self.anon_il.get(f"/f/{slug}")
            self.assertEqual(r_pub.status_code, 200)
            self.assertIn(expected_cls, r_pub.text)
            self.assertNotIn("fsite-hero-logo", r_pub.text)
            # Logo remains present in the header bar
            self.assertIn('class="fsite-logo"', r_pub.text)

        # Invalid hero_style is rejected with an error notice
        r_bad = self.owner_il.post(
            "/website/settings",
            data={
                "site_enabled": "1",
                "shop_slug": slug,
                "theme_key": "meadow",
                "hero_style": "bogus",
                "display_name": "Hero Farm",
            },
        )
        self.assertEqual(r_bad.status_code, 303)
        self.assertIn("Error", r_bad.headers.get("location", ""))

    def test_site_media_compression_exif_framing_update_quota_and_headers(self):
        # 1. >2 MB raw hero PNG auto-compressed and framing/alt persisted
        big_png = _make_noisy_png(1100, 900, seed=11)
        self.assertGreater(len(big_png), 2 * 1024 * 1024)
        r_hero = self.owner_il.post(
            "/website/media",
            data={
                "slot": "hero",
                "caption": "Morning pasture",
                "alt_text": "Cows grazing on green hill",
                "focal_x": "22.5",
                "focal_y": "77.5",
                "fit_mode": "cover",
            },
            files={"photo_file": ("big_hero.png", big_png, "image/png")},
        )
        self.assertEqual(r_hero.status_code, 303)
        self.assertNotIn("Error", r_hero.headers.get("location", ""))

        # Logo without explicit fit_mode defaults to 'contain'
        r_logo = self.owner_il.post(
            "/website/media",
            data={"slot": "logo", "caption": "Crest", "alt_text": "Farm crest"},
            files={"photo_file": ("logo.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_logo.status_code, 303)
        self.assertNotIn("Error", r_logo.headers.get("location", ""))

        # Gallery upload with EXIF + GPS metadata -> stripped
        exif_jpg = _make_exif_jpeg()
        self.assertIn(b"SiteSecretMake", exif_jpg)
        r_gal = self.owner_il.post(
            "/website/media",
            data={"slot": "gallery", "caption": "Barn shot", "alt_text": "Red barn"},
            files={"photo_file": ("barn.jpg", exif_jpg, "image/jpeg")},
        )
        self.assertEqual(r_gal.status_code, 303)
        self.assertNotIn("Error", r_gal.headers.get("location", ""))

        media = list_site_media(self.mid)
        hero = media["hero"]
        logo = media["logo"]
        gal = media["gallery"][0]
        self.assertIsNotNone(hero)
        self.assertIsNotNone(logo)
        self.assertLessEqual(hero["byte_size"], 800 * 1024)
        self.assertEqual(hero["focal_x"], 22.5)
        self.assertEqual(hero["focal_y"], 77.5)
        self.assertEqual(hero["fit_mode"], "cover")
        self.assertEqual(hero["alt_text"], "Cows grazing on green hill")
        self.assertEqual(logo["fit_mode"], "contain")
        self.assertEqual(logo["alt_text"], "Farm crest")

        # Verify EXIF/GPS stripped on served gallery image
        r_gal_get = self.owner_il.get(f"/site-media/{gal['id']}")
        self.assertEqual(r_gal_get.status_code, 200)
        self.assertNotIn(b"SiteSecretMake", r_gal_get.content)
        self.assertNotIn(b"SitePrivateGPS", r_gal_get.content)
        with Image.open(io.BytesIO(r_gal_get.content)) as gal_img:
            self.assertEqual(len(gal_img.getexif()), 0)
            self.assertEqual(gal_img.getexif().get_ifd(0x8825), {})

        # 2. POST /website/media/{media_id}/update (JSON framing + caption/alt)
        r_upd_json = self.mgr_il.post(
            f"/website/media/{hero['id']}/update",
            headers={"Accept": "application/json"},
            json={
                "focal_x": 80,
                "focal_y": 20,
                "fit_mode": "contain",
                "caption": "Updated pasture",
                "alt_text": "Updated alt text",
            },
        )
        self.assertEqual(r_upd_json.status_code, 200, r_upd_json.text)
        body = r_upd_json.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["media"]["focal_x"], 80.0)
        self.assertEqual(body["media"]["focal_y"], 20.0)
        self.assertEqual(body["media"]["fit_mode"], "contain")
        self.assertEqual(body["media"]["caption"], "Updated pasture")
        self.assertEqual(body["media"]["alt_text"], "Updated alt text")
        self.assertEqual(body["media"]["version"], hero["version"])

        # Multipart replacement bumps version and compresses new bytes
        old_ver = body["media"]["version"]
        r_rep = self.owner_il.post(
            f"/website/media/{hero['id']}/update",
            headers={"X-Requested-With": "fetch"},
            data={"caption": "Replaced hero", "focal_x": "40", "focal_y": "60"},
            files={"photo_file": ("new_hero.jpg", exif_jpg, "image/jpeg")},
        )
        self.assertEqual(r_rep.status_code, 200, r_rep.text)
        rep_media = r_rep.json()["media"]
        self.assertNotEqual(rep_media["version"], old_ver)
        self.assertEqual(rep_media["caption"], "Replaced hero")
        self.assertEqual(rep_media["focal_x"], 40.0)
        self.assertEqual(rep_media["focal_y"], 60.0)

        # Auth & tenant scoping on /website/media/{id}/update
        self.assertIn(
            self.staff_il.post(
                f"/website/media/{hero['id']}/update",
                data={"caption": "Staff edit"},
            ).status_code,
            (303, 403),
        )
        r_other = self.other_il.post(
            f"/website/media/{hero['id']}/update",
            headers={"Accept": "application/json"},
            json={"caption": "Cross tenant"},
        )
        self.assertEqual(r_other.status_code, 404)
        self.assertEqual(list_site_media(self.mid)["hero"]["caption"], "Replaced hero")

        # 3. Hardened GET /site-media/{media_id}: headers + 304 Not Modified
        self._enable_site(slug="media-hardened")
        new_ver = rep_media["version"]
        r_pub = self.anon_il.get(f"/site-media/{hero['id']}?v={new_ver}")
        self.assertEqual(r_pub.status_code, 200)
        self.assertEqual(r_pub.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_pub.headers.get("content-security-policy"), "default-src 'none'")
        self.assertIn("immutable", r_pub.headers.get("cache-control", ""))
        etag = r_pub.headers.get("etag")
        self.assertTrue(etag)

        r_304 = self.anon_il.get(
            f"/site-media/{hero['id']}?v={new_ver}",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(r_304.status_code, 304)
        self.assertEqual(r_304.content, b"")
        self.assertEqual(r_304.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_304.headers.get("content-security-policy"), "default-src 'none'")

        r_no_v = self.anon_il.get(f"/site-media/{hero['id']}")
        self.assertEqual(r_no_v.status_code, 200)
        self.assertNotIn("immutable", r_no_v.headers.get("cache-control", ""))

        # 4. 50 MB quota rejection on /website/media (and replacement credit on hero)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE merchant_site_media SET byte_size = ? WHERE id = ?",
                (MERCHANT_MEDIA_QUOTA_BYTES - 10, hero["id"]),
            )
            conn.commit()
        finally:
            conn.close()

        r_quota_fail = self.owner_il.post(
            "/website/media",
            data={"slot": "gallery", "caption": "Over quota"},
            files={"photo_file": ("over.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_quota_fail.status_code, 303)
        self.assertIn("quota", r_quota_fail.headers.get("location", "").lower())
        self.assertEqual(len(list_site_media(self.mid)["gallery"]), 1)

        # Replacing the hero itself credits the existing hero byte_size and succeeds
        r_hero_replace = self.owner_il.post(
            "/website/media",
            data={"slot": "hero", "caption": "Fits via replacement"},
            files={"photo_file": ("fit.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_hero_replace.status_code, 303)
        self.assertNotIn("Error", r_hero_replace.headers.get("location", ""))

        # 5. Public site preview products expose SKU framing fields
        sku_id = _insert_sku(
            self.mid,
            name="Framed Honey",
            sku_code="FRM-1",
            price_cents=1200,
            on_hand=5,
            listed_on_shop=1,
        )
        set_sku_photo(self.mid, sku_id, _TINY_PNG, focal_x=18.0, focal_y=82.0, fit_mode="contain")
        pub_data = get_public_site_by_slug("media-hardened")
        self.assertIsNotNone(pub_data)
        prod = next(p for p in pub_data["shop_products"] if p["id"] == sku_id)
        self.assertEqual(prod["photo_focal_x"], 18.0)
        self.assertEqual(prod["photo_focal_y"], 82.0)
        self.assertEqual(prod["photo_fit_mode"], "contain")
        self.assertEqual(prod["photo_local_override"], 1)

    def test_draft_preview_authorization_and_cache_headers(self):
        slug = "draft-meadow"
        r_save = self.owner_il.post(
            "/website/settings",
            data={
                "site_enabled": "0",
                "shop_slug": slug,
                "display_name": "Draft Meadow Farm",
                "tagline": "Coming soon to pasture",
            },
        )
        self.assertEqual(r_save.status_code, 303)

        # Anonymous and other-merchant visitors receive 404 (no redirect to /login)
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 404)
        r_anon_prev = self.anon_il.get(f"/f/{slug}?preview=1")
        self.assertEqual(r_anon_prev.status_code, 404)
        r_other_prev = self.other_il.get(f"/f/{slug}?preview=1")
        self.assertEqual(r_other_prev.status_code, 404)

        # Members of the owning merchant (owner, manager, staff) can preview with private, no-store
        for client in (self.owner_il, self.mgr_il, self.staff_il):
            r_prev = client.get(f"/f/{slug}?preview=1")
            self.assertEqual(r_prev.status_code, 200, r_prev.text)
            self.assertIn("Draft Meadow Farm", r_prev.text)
            self.assertIn("fsite-preview-bar", r_prev.text)
            self.assertIn("Draft Preview", r_prev.text)
            self.assertEqual(r_prev.headers.get("cache-control"), "private, no-store")
            self.assertIsNone(r_prev.headers.get("etag"))
            self.assertTrue(r_prev.context.get("is_preview"))

        # Even if client sends If-None-Match, preview bypasses 304
        r_prev_inm = self.owner_il.get(
            f"/f/{slug}?preview=1",
            headers={"If-None-Match": '"anything"'},
        )
        self.assertEqual(r_prev_inm.status_code, 200)
        self.assertEqual(r_prev_inm.headers.get("cache-control"), "private, no-store")

        # Without ?preview=1, unpublished site still returns 404 even for owner
        self.assertEqual(self.owner_il.get(f"/f/{slug}").status_code, 404)

    def test_gallery_reorder_validation_and_public_order(self):
        slug = self._enable_site(slug="gallery-order-farm")

        # Upload logo and 3 gallery photos for merchant 1
        self.assertEqual(
            self.owner_il.post(
                "/website/media",
                data={"slot": "logo", "caption": "Crest Logo"},
                files={"photo_file": ("logo.png", _TINY_PNG, "image/png")},
            ).status_code,
            303,
        )
        for label in ("First Photo", "Second Photo", "Third Photo"):
            r_up = self.owner_il.post(
                "/website/media",
                data={"slot": "gallery", "caption": label},
                files={"photo_file": ("gal.png", _TINY_PNG, "image/png")},
            )
            self.assertEqual(r_up.status_code, 303)

        # Other merchant uploads a gallery photo
        self.assertEqual(
            self.other_il.post(
                "/website/media",
                data={"slot": "gallery", "caption": "Other Tenant Photo"},
                files={"photo_file": ("other.png", _TINY_PNG, "image/png")},
            ).status_code,
            303,
        )

        media = list_site_media(self.mid)
        logo_id = media["logo"]["id"]
        g1, g2, g3 = media["gallery"]
        other_g = list_site_media(self.other_mid)["gallery"][0]

        # JSON reorder by owner
        r_reord = self.owner_il.post(
            "/website/media/reorder",
            headers={"Accept": "application/json"},
            json={"media_ids": [g3["id"], g1["id"], g2["id"]]},
        )
        self.assertEqual(r_reord.status_code, 200, r_reord.text)
        body = r_reord.json()
        self.assertTrue(body["ok"])
        self.assertEqual(
            [item["id"] for item in body["gallery"]],
            [g3["id"], g1["id"], g2["id"]],
        )
        self.assertEqual([item["sort_order"] for item in body["gallery"]], [0, 1, 2])

        # Public page reflects persisted gallery order
        r_pub = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub.status_code, 200)
        idx_third = r_pub.text.index("Third Photo")
        idx_first = r_pub.text.index("First Photo")
        idx_second = r_pub.text.index("Second Photo")
        self.assertTrue(idx_third < idx_first < idx_second)

        # Subset reorder places provided IDs first, remaining deterministically after
        r_sub = self.mgr_il.post(
            "/website/media/reorder",
            headers={"X-Requested-With": "fetch"},
            json={"media_ids": [g2["id"]]},
        )
        self.assertEqual(r_sub.status_code, 200, r_sub.text)
        self.assertEqual(
            [item["id"] for item in r_sub.json()["gallery"]],
            [g2["id"], g3["id"], g1["id"]],
        )

        # Reject cross-tenant gallery ID and non-gallery (logo) ID
        r_cross = self.owner_il.post(
            "/website/media/reorder",
            headers={"Accept": "application/json"},
            json={"media_ids": [other_g["id"], g1["id"]]},
        )
        self.assertIn(r_cross.status_code, (400, 404))
        self.assertFalse(r_cross.json()["ok"])

        r_non_gal = self.owner_il.post(
            "/website/media/reorder",
            headers={"Accept": "application/json"},
            json={"media_ids": [logo_id, g1["id"]]},
        )
        self.assertIn(r_non_gal.status_code, (400, 404))
        self.assertFalse(r_non_gal.json()["ok"])

        # Order unchanged after rejected attempts
        self.assertEqual(
            [item["id"] for item in list_site_media(self.mid)["gallery"]],
            [g2["id"], g3["id"], g1["id"]],
        )

        # Staff cannot reorder
        r_staff = self.staff_il.post(
            "/website/media/reorder",
            headers={"Accept": "application/json"},
            json={"media_ids": [g1["id"], g2["id"], g3["id"]]},
        )
        self.assertIn(r_staff.status_code, (303, 403))

        # Standard form comma-separated reorder redirects 303 and persists
        r_form = self.owner_il.post(
            "/website/media/reorder",
            data={"media_ids": f"{g1['id']},{g2['id']},{g3['id']}"},
        )
        self.assertEqual(r_form.status_code, 303)
        self.assertEqual(
            [item["id"] for item in list_site_media(self.mid)["gallery"]],
            [g1["id"], g2["id"], g3["id"]],
        )

    def test_ajax_json_admin_actions_and_inquiry_delete(self):
        slug = self._enable_site(slug="ajax-farm")
        mp_id = save_marketplace(self.mid, "Downtown Farmers Market", location="Town Square")

        # 1. AJAX media upload returns media + quota bytes
        r_up = self.owner_il.post(
            "/website/media",
            headers={"Accept": "application/json"},
            data={"slot": "gallery", "caption": "AJAX Photo"},
            files={"photo_file": ("ajax.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        up_json = r_up.json()
        self.assertTrue(up_json["ok"])
        media_id = int(up_json["media"]["id"])
        self.assertGreater(up_json["media_usage_bytes"], 0)
        self.assertEqual(up_json["media_quota_bytes"], MERCHANT_MEDIA_QUOTA_BYTES)

        # 2. AJAX media update returns media + quota bytes
        r_upd = self.owner_il.post(
            f"/website/media/{media_id}/update",
            headers={"X-Requested-With": "fetch"},
            json={"caption": "AJAX Updated", "alt_text": "Fresh barn"},
        )
        self.assertEqual(r_upd.status_code, 200, r_upd.text)
        upd_json = r_upd.json()
        self.assertTrue(upd_json["ok"])
        self.assertEqual(upd_json["media"]["caption"], "AJAX Updated")
        self.assertGreater(upd_json["media_usage_bytes"], 0)
        self.assertEqual(upd_json["media_quota_bytes"], MERCHANT_MEDIA_QUOTA_BYTES)

        # 3. AJAX media delete returns deleted_id, slot, and reduced usage
        r_del = self.owner_il.post(
            f"/website/media/{media_id}/delete",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_del.status_code, 200, r_del.text)
        del_json = r_del.json()
        self.assertEqual(del_json["ok"], True)
        self.assertEqual(del_json["deleted_id"], media_id)
        self.assertEqual(del_json["slot"], "gallery")
        self.assertEqual(del_json["media_usage_bytes"], 0)
        self.assertEqual(del_json["media_quota_bytes"], MERCHANT_MEDIA_QUOTA_BYTES)

        # Deleting missing media via AJAX returns 404 JSON
        r_del_miss = self.owner_il.post(
            f"/website/media/{media_id}/delete",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_del_miss.status_code, 404)
        self.assertFalse(r_del_miss.json()["ok"])

        # 4. AJAX markets update returns JSON message and persists
        r_mkt = self.owner_il.post(
            "/website/markets",
            headers={"X-Requested-With": "fetch"},
            data={
                f"show_on_site_{mp_id}": "1",
                f"schedule_{mp_id}": "Saturdays 9 AM - 1 PM",
            },
        )
        self.assertEqual(r_mkt.status_code, 200, r_mkt.text)
        self.assertEqual(
            r_mkt.json(),
            {"ok": True, "message": "Market schedule visibility updated."},
        )
        r_pub = self.anon_il.get(f"/f/{slug}")
        self.assertIn("Downtown Farmers Market", r_pub.text)
        self.assertIn("Saturdays 9 AM - 1 PM", r_pub.text)

        # 5. Seed two inquiries for AJAX status update + delete + cross-tenant isolation
        for idx in (1, 2):
            r_inq = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": f"198.51.100.{10 + idx}"},
                json={
                    "name": f"Sender {idx}",
                    "email": f"sender{idx}@example.com",
                    "message": f"Question {idx}",
                },
            )
            self.assertEqual(r_inq.status_code, 200, r_inq.text)

        conn = get_connection()
        try:
            inq_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM merchant_site_inquiries WHERE merchant_id = ? ORDER BY id ASC",
                    (self.mid,),
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(len(inq_ids), 2)
        inq1, inq2 = inq_ids

        # AJAX status update (including 'replied')
        r_st = self.owner_il.post(
            f"/website/inquiries/{inq1}/status",
            headers={"Accept": "application/json"},
            data={"status": "replied"},
        )
        self.assertEqual(r_st.status_code, 200, r_st.text)
        self.assertEqual(r_st.json(), {"ok": True, "inquiry_id": inq1, "status": "replied"})

        # AJAX invalid status returns 400 JSON
        r_st_bad = self.owner_il.post(
            f"/website/inquiries/{inq1}/status",
            headers={"Accept": "application/json"},
            json={"status": "bogus"},
        )
        self.assertEqual(r_st_bad.status_code, 400)
        self.assertFalse(r_st_bad.json()["ok"])

        # Cross-tenant delete fails with 404 and leaves inquiry intact
        r_other_del = self.other_il.post(
            f"/website/inquiries/{inq1}/delete",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_other_del.status_code, 404)
        self.assertFalse(r_other_del.json()["ok"])

        # Staff cannot delete inquiries
        self.assertIn(
            self.staff_il.post(f"/website/inquiries/{inq1}/delete").status_code,
            (303, 403),
        )

        # Owner deletes inq1 via AJAX JSON
        r_inq_del = self.owner_il.post(
            f"/website/inquiries/{inq1}/delete",
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_inq_del.status_code, 200, r_inq_del.text)
        self.assertEqual(r_inq_del.json(), {"ok": True, "deleted_id": inq1})

        # Manager deletes inq2 via non-AJAX form submit (303 redirect)
        r_inq_del_form = self.mgr_il.post(f"/website/inquiries/{inq2}/delete")
        self.assertEqual(r_inq_del_form.status_code, 303)

        conn = get_connection()
        try:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM merchant_site_inquiries WHERE merchant_id = ?",
                (self.mid,),
            ).fetchone()[0]
            self.assertEqual(remaining, 0)
        finally:
            conn.close()

    def test_resend_inquiry_email_forwarding(self):
        slug = self._enable_site(
            slug="resend-farm",
            extra={
                "display_name": "Resend Valley Farm",
                "contact_email": "farmer@resendvalley.example",
            },
        )

        # 1. When RESEND_API_KEY is unset, httpx.post is NOT called
        with patch("httpx.post") as mock_post:
            r_no_key = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": "198.51.100.61"},
                json={
                    "name": "No Key Visitor",
                    "email": "nokey@example.com",
                    "message": "Hello without key",
                },
            )
            self.assertEqual(r_no_key.status_code, 200)
            mock_post.assert_not_called()

        # 2. When RESEND_API_KEY and contact_email are set, Resend API is called with reply_to
        os.environ["RESEND_API_KEY"] = "re_test_12345"
        os.environ["RESEND_FROM_EMAIL"] = "Iron Ledger <noreply@ironledger.example>"
        ok_resp = MagicMock(status_code=200)
        with patch("httpx.post", return_value=ok_resp) as mock_post:
            r_ok = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": "198.51.100.62"},
                json={
                    "name": "Alice Shopper",
                    "email": "alice@example.com",
                    "phone": "555-0199",
                    "message": "Do you have whole chickens?",
                },
            )
            self.assertEqual(r_ok.status_code, 200, r_ok.text)
            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://api.resend.com/emails")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test_12345")
            payload = kwargs["json"]
            self.assertEqual(payload["from"], "Iron Ledger <noreply@ironledger.example>")
            self.assertEqual(payload["to"], ["farmer@resendvalley.example"])
            self.assertEqual(payload["reply_to"], "alice@example.com")
            self.assertIn("Resend Valley Farm", payload["subject"])
            self.assertIn("Alice Shopper", payload["subject"])
            self.assertIn("Do you have whole chickens?", payload["text"])

        # 3. Resend HTTP 500 is non-fatal: inquiry still succeeds and persists
        err_resp = MagicMock(status_code=500)
        with patch("httpx.post", return_value=err_resp) as mock_post:
            r_500 = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": "198.51.100.63"},
                json={
                    "name": "Bob Resilient",
                    "email": "bob@example.com",
                    "message": "Should still save on 500",
                },
            )
            self.assertEqual(r_500.status_code, 200, r_500.text)
            self.assertEqual(r_500.json(), {"ok": True})
            mock_post.assert_called_once()

        # 4. Blank contact_email skips Resend even when RESEND_API_KEY is set
        self._enable_site(slug=slug, extra={"contact_email": ""})
        with patch("httpx.post") as mock_post:
            r_no_email = self.anon_il.post(
                f"/api/site/{slug}/contact",
                headers={"x-forwarded-for": "198.51.100.64"},
                json={
                    "name": "Carol",
                    "email": "carol@example.com",
                    "message": "No contact email on site",
                },
            )
            self.assertEqual(r_no_email.status_code, 200)
            mock_post.assert_not_called()

        conn = get_connection()
        try:
            saved_names = {
                r["sender_name"]
                for r in conn.execute(
                    "SELECT sender_name FROM merchant_site_inquiries WHERE merchant_id = ?",
                    (self.mid,),
                ).fetchall()
            }
            self.assertIn("Bob Resilient", saved_names)
            self.assertIn("Alice Shopper", saved_names)
        finally:
            conn.close()

    def test_suspended_site_blocks_all_public_endpoints_and_unsuspend_restores(self):
        slug = self._enable_site(slug="suspended-farm")
        r_up = self.owner_il.post(
            "/website/media",
            headers={"Accept": "application/json"},
            data={"slot": "hero", "caption": "Public Hero"},
            files={"photo_file": ("hero.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_up.status_code, 200)
        hero_id = int(r_up.json()["media"]["id"])

        # Before suspension: all public endpoints succeed
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/robots.txt").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/sitemap.xml").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/site-media/{hero_id}").status_code, 200)

        # Suspend merchant site
        sus = suspend_merchant_site(self.mid, "Pending compliance check")
        self.assertTrue(sus["suspended_at"])
        self.assertEqual(sus["suspended_reason"], "Pending compliance check")
        self.assertEqual(sus["preview_limit"], 12)
        self.assertTrue(sus["show_homestead_drops"])

        admin_map = list_merchant_sites_for_admin()
        self.assertIn(self.mid, admin_map)
        self.assertEqual(admin_map[self.mid]["shop_slug"], slug)
        self.assertTrue(admin_map[self.mid]["site_enabled"])
        self.assertEqual(admin_map[self.mid]["suspended_at"], sus["suspended_at"])
        self.assertEqual(admin_map[self.mid]["suspended_reason"], "Pending compliance check")

        # All public endpoints return 404 while suspended (even though site_enabled == 1)
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/robots.txt").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/sitemap.xml").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/site-media/{hero_id}").status_code, 404)
        self.assertEqual(self.other_il.get(f"/site-media/{hero_id}").status_code, 404)
        r_contact_sus = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.88"},
            json={
                "name": "Blocked Visitor",
                "email": "blocked@example.com",
                "message": "Should be 404",
            },
        )
        self.assertEqual(r_contact_sus.status_code, 404)

        # Owner can still access own media (private) and preview suspended site with ?preview=1
        r_own_media = self.owner_il.get(f"/site-media/{hero_id}")
        self.assertEqual(r_own_media.status_code, 200)
        self.assertIn("private", r_own_media.headers.get("cache-control", "").lower())
        r_own_prev = self.owner_il.get(f"/f/{slug}?preview=1")
        self.assertEqual(r_own_prev.status_code, 200)
        self.assertEqual(r_own_prev.headers.get("cache-control"), "private, no-store")
        self.assertTrue(r_own_prev.context.get("is_preview"))
        self.assertIn("Draft Preview", r_own_prev.text)
        self.assertIn("suspended publicly", r_own_prev.text)
        self.assertEqual(self.anon_il.get(f"/f/{slug}?preview=1").status_code, 404)

        # Saving settings does not clear suspension
        self._enable_site(slug=slug, extra={"tagline": "Updated while suspended"})
        self.assertTrue(get_site_settings(self.mid)["suspended_at"])
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 404)

        # Unsuspend restores all public endpoints
        unsus = unsuspend_merchant_site(self.mid)
        self.assertEqual(unsus["suspended_at"], "")
        self.assertEqual(unsus["suspended_reason"], "")
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/robots.txt").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/f/{slug}/sitemap.xml").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/site-media/{hero_id}").status_code, 200)
        r_contact_ok = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.89"},
            json={
                "name": "Restored Visitor",
                "email": "restored@example.com",
                "message": "Back online!",
            },
        )
        self.assertEqual(r_contact_ok.status_code, 200)


if __name__ == "__main__":
    unittest.main()
