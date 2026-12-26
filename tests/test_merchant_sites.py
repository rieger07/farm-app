import base64
import csv
from datetime import date, timedelta
import io
import json
import os
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
from fastapi.testclient import TestClient

from homestead.database import init_db
from homestead.db.batches import add_batch_harvest, save_batch
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.marketplaces import archive_marketplace, save_marketplace
from inventory.merchants import MANAGER, OWNER, STAFF, add_member
from inventory.shop import save_shop_settings
from inventory.sites import (
    DEFAULT_SECTION_ORDER,
    SECTION_META,
    STAT_FIELDS,
    build_sku_promo_fields,
    get_public_site_by_slug,
    get_site_daily_stats_summary,
    get_site_settings,
    is_bot_user_agent,
    list_merchant_sites_for_admin,
    list_shop_products_for_website_admin,
    list_site_media,
    list_site_subscribers,
    normalize_section_order,
    record_site_stat,
    reset_subscribe_rate_limits,
    save_site_settings,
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
                "APP_MODE",
                "APP_MODE_FILE",
                "FARM_BASE_URL",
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
        os.environ.pop("APP_MODE", None)
        os.environ.pop("APP_MODE_FILE", None)
        os.environ.pop("FARM_BASE_URL", None)
        reset_subscribe_rate_limits()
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
        reset_subscribe_rate_limits()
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
            "show_homestead_drops": "1",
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

        # Enable site (shop_enabled remains 0) with preview_limit=6
        self._enable_site(slug=slug, extra={"preview_limit": "6"})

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

    def test_preview_limit_clamping_categories_and_total_listed_count(self):
        slug = "preview-farm"
        categories = ("Eggs", "Beef", "Pork", "Honey")
        sku_ids: list[int] = []
        for i in range(1, 15):
            cat = categories[(i - 1) % len(categories)]
            sell_mode = "lb_stock_lb" if i == 1 else "unit"
            sku_id = _insert_sku(
                self.mid,
                name=f"Farm Cut {i:02d}",
                sku_code=f"PRV-{i:02d}",
                price_cents=600 + i * 50,
                on_hand=3 if i == 1 else 10,
                category=cat,
                sell_mode=sell_mode,
                listed_on_shop=1,
            )
            sku_ids.append(sku_id)

        # Set a low_stock_threshold on SKU #1 and a photo on SKU #1
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE skus SET low_stock_threshold = 5 WHERE id = ?",
                (sku_ids[0],),
            )
            conn.commit()
        finally:
            conn.close()
        set_sku_photo(self.mid, sku_ids[0], _TINY_PNG, focal_x=30.0, focal_y=70.0, fit_mode="contain")

        # Excluded SKUs must not count in total_listed_count
        _insert_sku(
            self.mid,
            name="Out of stock cut",
            sku_code="PRV-OOS",
            price_cents=900,
            on_hand=0,
            category="Beef",
            listed_on_shop=1,
        )
        _insert_sku(
            self.mid,
            name="Unlisted cut",
            sku_code="PRV-UNL",
            price_cents=900,
            on_hand=12,
            category="Beef",
            listed_on_shop=0,
        )
        _insert_sku(
            self.mid,
            name="Fee item",
            sku_code="PRV-FEE",
            price_cents=100,
            on_hand=12,
            category="Fees",
            item_type="fee",
            listed_on_shop=1,
        )

        # Clamping > 12 -> 12 via POST /website/settings
        self._enable_site(slug=slug, extra={"preview_limit": "99"})
        self.assertEqual(get_site_settings(self.mid)["preview_limit"], 12)
        pub = get_public_site_by_slug(slug)
        self.assertIsNotNone(pub)
        self.assertEqual(len(pub["shop_products"]), 12)
        self.assertEqual(pub["total_listed_count"], 14)
        self.assertEqual(
            pub["preview_categories"],
            sorted({p["category"] for p in pub["shop_products"] if p["category"]}),
        )

        required_keys = {
            "id",
            "name",
            "variant_name",
            "category",
            "price_cents",
            "sell_mode",
            "on_hand",
            "stock_unit",
            "low_stock_threshold",
            "photo_version",
            "photo_focal_x",
            "photo_focal_y",
            "photo_fit_mode",
        }
        for prod in pub["shop_products"]:
            self.assertTrue(required_keys.issubset(prod.keys()))

        p1 = next(p for p in pub["shop_products"] if p["id"] == sku_ids[0])
        self.assertEqual(p1["stock_unit"], "lb")
        self.assertEqual(p1["low_stock_threshold"], 5)
        self.assertEqual(p1["on_hand"], 3)
        self.assertEqual(p1["photo_focal_x"], 30.0)
        self.assertEqual(p1["photo_focal_y"], 70.0)
        self.assertEqual(p1["photo_fit_mode"], "contain")

        p2 = next(p for p in pub["shop_products"] if p["id"] != sku_ids[0])
        self.assertEqual(p2["stock_unit"], "units")

        # Clamping < 1 -> 1
        self._enable_site(slug=slug, extra={"preview_limit": "0"})
        self.assertEqual(get_site_settings(self.mid)["preview_limit"], 1)
        pub_one = get_public_site_by_slug(slug)
        self.assertEqual(len(pub_one["shop_products"]), 1)
        self.assertEqual(pub_one["total_listed_count"], 14)

        saved_neg = save_site_settings(
            self.mid, site_enabled=True, shop_slug=slug, preview_limit=-10
        )
        self.assertEqual(saved_neg["preview_limit"], 1)

        # Explicit preview_limit = 5 enforced and passed to template context
        self._enable_site(slug=slug, extra={"preview_limit": "5"})
        self.assertEqual(get_site_settings(self.mid)["preview_limit"], 5)
        r_pub = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub.status_code, 200)
        self.assertEqual(len(r_pub.context["shop_products"]), 5)
        self.assertEqual(r_pub.context["total_listed_count"], 14)
        self.assertEqual(
            r_pub.context["preview_categories"],
            sorted({p["category"] for p in r_pub.context["shop_products"] if p["category"]}),
        )

        # Blank/omitted preview_limit defaults to 12
        self._enable_site(slug=slug, extra={"preview_limit": ""})
        self.assertEqual(get_site_settings(self.mid)["preview_limit"], 12)

    def test_public_logo_access_when_shop_enabled_and_site_draft_or_suspended(self):
        # Upload logo, hero, and gallery while both site_enabled=0 and shop_enabled=0
        ids: dict[str, int] = {}
        for slot in ("logo", "hero", "gallery"):
            r = self.owner_il.post(
                "/website/media",
                headers={"Accept": "application/json"},
                data={"slot": slot, "caption": f"{slot} pic"},
                files={"photo_file": (f"{slot}.png", _TINY_PNG, "image/png")},
            )
            self.assertEqual(r.status_code, 200, r.text)
            ids[slot] = int(r.json()["media"]["id"])

        # Neither site nor shop enabled -> all 404 for anon
        for slot, mid in ids.items():
            self.assertEqual(self.anon_il.get(f"/site-media/{mid}").status_code, 404, slot)

        # Enable shop while site remains draft (site_enabled=0)
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="shop-logo-only",
            shop_porch_enabled=True,
        )
        self.assertFalse(get_site_settings(self.mid)["site_enabled"])

        # Logo is now publicly accessible for /shop/{slug}, while hero/gallery stay private
        r_logo = self.anon_il.get(f"/site-media/{ids['logo']}")
        self.assertEqual(r_logo.status_code, 200)
        self.assertIn("public", r_logo.headers.get("cache-control", "").lower())
        self.assertEqual(self.anon_il.get(f"/site-media/{ids['hero']}").status_code, 404)
        self.assertEqual(self.anon_il.get(f"/site-media/{ids['gallery']}").status_code, 404)

        # Suspended merchant blocks public logo even when shop_enabled=1
        suspend_merchant_site(self.mid, "Suspended for review")
        self.assertEqual(self.anon_il.get(f"/site-media/{ids['logo']}").status_code, 404)
        self.assertEqual(self.other_il.get(f"/site-media/{ids['logo']}").status_code, 404)
        self.assertEqual(self.owner_il.get(f"/site-media/{ids['logo']}").status_code, 200)

        # Unsuspend restores public logo access
        unsuspend_merchant_site(self.mid)
        self.assertEqual(self.anon_il.get(f"/site-media/{ids['logo']}").status_code, 200)

    def test_seo_json_ld_canonical_og_and_meta_tags(self):
        slug = "seo-ridge"
        r_logo = self.owner_il.post(
            "/website/media",
            headers={"Accept": "application/json"},
            data={"slot": "logo", "caption": "Logo"},
            files={"photo_file": ("logo.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_logo.status_code, 200)
        logo = r_logo.json()["media"]

        r_hero = self.owner_il.post(
            "/website/media",
            headers={"Accept": "application/json"},
            data={"slot": "hero", "caption": "Hero"},
            files={"photo_file": ("hero.png", _TINY_PNG, "image/png")},
        )
        self.assertEqual(r_hero.status_code, 200)
        hero = r_hero.json()["media"]

        _insert_sku(
            self.mid,
            name="Pasture Eggs",
            sku_code="SEO-1",
            price_cents=650,
            on_hand=8,
            category="Eggs",
            listed_on_shop=1,
        )
        _insert_sku(
            self.mid,
            name="Raw Honey",
            sku_code="SEO-2",
            price_cents=1200,
            on_hand=4,
            category="Honey",
            listed_on_shop=1,
        )

        self._enable_site(
            slug=slug,
            extra={
                "display_name": "SEO Ridge Farm",
                "tagline": "Fresh eggs & honey </script><script>alert(1)</script>",
                "farm_address": "123 Meadow Lane, Springfield",
                "farm_hours": "Sat 8am-1pm",
                "contact_email": "hello@seoridge.example",
                "contact_phone": "555-0188",
            },
        )

        r = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["canonical_url"], f"http://testserver/f/{slug}")
        self.assertEqual(
            r.context["og_image_url"],
            f"http://testserver/site-media/{hero['id']}?v={hero['version']}",
        )

        raw_ld = r.context["json_ld_json"]
        self.assertNotIn("</script>", raw_ld)
        self.assertIn("<\\/script>", raw_ld)
        ld = json.loads(raw_ld)
        self.assertEqual(ld["@context"], "https://schema.org")
        self.assertEqual(ld["@type"], "LocalBusiness")
        self.assertEqual(ld["name"], "SEO Ridge Farm")
        self.assertEqual(ld["url"], f"http://testserver/f/{slug}")
        self.assertEqual(ld["image"], r.context["og_image_url"])
        self.assertEqual(ld["telephone"], "555-0188")
        self.assertEqual(ld["email"], "hello@seoridge.example")
        self.assertEqual(ld["address"], "123 Meadow Lane, Springfield")
        self.assertEqual(ld["openingHours"], "Sat 8am-1pm")
        self.assertEqual(len(ld["makesOffer"]), 2)
        offer_names = {o["itemOffered"]["name"] for o in ld["makesOffer"]}
        self.assertEqual(offer_names, {"Pasture Eggs", "Raw Honey"})
        for offer in ld["makesOffer"]:
            self.assertEqual(offer["@type"], "Offer")
            self.assertEqual(offer["itemOffered"]["@type"], "Product")
            self.assertEqual(offer["priceCurrency"], "USD")
            self.assertEqual(offer["availability"], "https://schema.org/InStock")
            self.assertEqual(offer["url"], f"http://testserver/shop/{slug}")

        # Rendered SEO head tags from site_public.html
        self.assertIn(f'<link rel="canonical" href="http://testserver/f/{slug}"', r.text)
        self.assertIn('name="twitter:card"', r.text)
        self.assertIn("summary_large_image", r.text)
        self.assertIn(
            f'<link rel="icon" href="/site-media/{logo["id"]}?v={logo["version"]}"',
            r.text,
        )
        self.assertIn('type="application/ld+json"', r.text)

        # Removing hero falls back to logo for og_image_url
        self.owner_il.post(f"/website/media/{hero['id']}/delete")
        r_no_hero = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_no_hero.status_code, 200)
        self.assertEqual(
            r_no_hero.context["og_image_url"],
            f"http://testserver/site-media/{logo['id']}?v={logo['version']}",
        )

    def test_readonly_mode_banner_disabled_forms_and_503_on_subscribe(self):
        slug = self._enable_site(
            slug="readonly-farm",
            extra={
                "contact_email": "standby@readonlyfarm.example",
                "contact_phone": "555-0177",
            },
        )
        r_primary = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_primary.status_code, 200)
        self.assertFalse(r_primary.context["is_readonly"])
        primary_etag = r_primary.headers.get("etag")

        os.environ["APP_MODE"] = "readonly"

        # Primary ETag must not produce a stale 304 in readonly mode
        r_ro = self.anon_il.get(
            f"/f/{slug}",
            headers={"If-None-Match": primary_etag} if primary_etag else {},
        )
        self.assertEqual(r_ro.status_code, 200)
        self.assertTrue(r_ro.context["is_readonly"])
        self.assertIn("notice warn", r_ro.text)
        self.assertIn("mailto:standby@readonlyfarm.example", r_ro.text)
        self.assertIn("tel:555-0177", r_ro.text)
        self.assertIn("disabled", r_ro.text)

        # Subscribe & unsubscribe reject cleanly with 503 during readonly mode
        r_sub_503 = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "198.51.100.120"},
            json={"email": "ro@example.com", "name": "RO User"},
        )
        self.assertEqual(r_sub_503.status_code, 503)
        self.assertIn("application/json", r_sub_503.headers.get("content-type", ""))

        r_unsub_503 = self.anon_il.get(
            f"/api/site/{slug}/unsubscribe?token=some-token",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_unsub_503.status_code, 503)
        self.assertFalse(r_unsub_503.json()["ok"])

        r_unsub_html_503 = self.anon_il.get(f"/api/site/{slug}/unsubscribe?token=some-token")
        self.assertEqual(r_unsub_html_503.status_code, 503)

    def test_drop_alert_subscribe_unsubscribe_and_csv_export(self):
        slug = "drop-alerts-farm"
        # Unpublished site returns 404
        self.owner_il.post(
            "/website/settings",
            data={"site_enabled": "0", "shop_slug": slug, "display_name": "Drop Farm"},
        )
        r_draft = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.1"},
            json={"email": "draft@example.com"},
        )
        self.assertEqual(r_draft.status_code, 404)
        self.assertFalse(r_draft.json()["ok"])

        # Enable site (also enable other merchant site for tenant scoping)
        self._enable_site(
            slug=slug,
            extra={"display_name": "Drop & <Alert> Farm"},
        )
        self._enable_site(
            self.other_il,
            slug="other-drop-farm",
            extra={"display_name": "Other Farm"},
        )

        # 1. Valid JSON signup normalizes email lowercase
        r_ok = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.2"},
            json={"email": "  Alice@Example.COM ", "name": "Alice Buyer", "website": ""},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertTrue(r_ok.json()["ok"])
        self.assertIn("drop-alert", r_ok.json()["message"].lower())

        # 2. Valid form-encoded signup
        r_form = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.3"},
            data={"email": "bob@example.com", "name": "=SUM(A1:A2)", "website": ""},
        )
        self.assertEqual(r_form.status_code, 200, r_form.text)
        self.assertTrue(r_form.json()["ok"])

        # Additional formula-injection test names
        for idx, bad_name in enumerate(("+cmd|calc", "-1+1", "@evil"), start=4):
            r_fi = self.anon_il.post(
                f"/api/site/{slug}/subscribe",
                headers={"x-forwarded-for": f"203.0.113.{idx}"},
                json={"email": f"fi{idx}@example.com", "name": bad_name},
            )
            self.assertEqual(r_fi.status_code, 200, r_fi.text)

        # Other merchant subscriber (must never leak into merchant 1)
        r_other_sub = self.anon_il.post(
            "/api/site/other-drop-farm/subscribe",
            headers={"x-forwarded-for": "203.0.113.20"},
            json={"email": "other@example.com", "name": "Other Tenant"},
        )
        self.assertEqual(r_other_sub.status_code, 200)

        # 3. Duplicate signup is idempotent and updates name
        r_dup = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.21"},
            json={"email": "alice@example.com", "name": "Alice Updated"},
        )
        self.assertEqual(r_dup.status_code, 200)

        # 4. Invalid emails rejected with 400
        for idx, bad_email in enumerate(
            ("", "not-an-email", "a@b", "bad space@example.com", "a\n@example.com", "x" * 115 + "@example.com"),
            start=30,
        ):
            r_bad = self.anon_il.post(
                f"/api/site/{slug}/subscribe",
                headers={"x-forwarded-for": f"203.0.113.{idx}"},
                json={"email": bad_email, "name": "Bad"},
            )
            self.assertEqual(r_bad.status_code, 400, f"email={bad_email!r}: {r_bad.text}")
            self.assertFalse(r_bad.json()["ok"])

        # 5. Honeypot returns 200 without writing a row
        r_hp = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.40"},
            json={"email": "bot@spam.example", "name": "Bot", "website": "https://spam.example"},
        )
        self.assertEqual(r_hp.status_code, 200)
        self.assertTrue(r_hp.json()["ok"])
        emails_now = {s["email"] for s in list_site_subscribers(self.mid, active_only=False)}
        self.assertNotIn("bot@spam.example", emails_now)

        # 6. Rate limit: 5 attempts succeed, 6th returns 429
        rl_ip = "203.0.113.99"
        for i in range(1, 6):
            r_rl = self.anon_il.post(
                f"/api/site/{slug}/subscribe",
                headers={"x-forwarded-for": rl_ip},
                json={"email": f"rl{i}@example.com", "name": f"RL {i}"},
            )
            self.assertEqual(r_rl.status_code, 200, f"Attempt {i}: {r_rl.text}")
        r_rl_6 = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": rl_ip},
            json={"email": "rl6@example.com", "name": "RL 6"},
        )
        self.assertEqual(r_rl_6.status_code, 429)
        self.assertFalse(r_rl_6.json()["ok"])

        # 7. Suspended site blocks new signups with 404
        suspend_merchant_site(self.mid, "Paused")
        r_sus = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.105"},
            json={"email": "sus@example.com"},
        )
        self.assertEqual(r_sus.status_code, 404)
        unsuspend_merchant_site(self.mid)

        # Fetch unsubscribe tokens from DB
        conn = get_connection()
        try:
            alice_row = conn.execute(
                "SELECT unsubscribe_token, name FROM merchant_site_subscribers WHERE merchant_id = ? AND email = 'alice@example.com'",
                (self.mid,),
            ).fetchone()
            other_row = conn.execute(
                "SELECT unsubscribe_token FROM merchant_site_subscribers WHERE merchant_id = ? AND email = 'other@example.com'",
                (self.other_mid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(alice_row)
        self.assertEqual(alice_row["name"], "Alice Updated")
        alice_token = str(alice_row["unsubscribe_token"])
        other_token = str(other_row["unsubscribe_token"])
        self.assertTrue(len(alice_token) >= 20)

        # 8. Unsubscribe: invalid or cross-tenant tokens -> 404
        self.assertEqual(
            self.anon_il.get(f"/api/site/{slug}/unsubscribe?token=bogus-token").status_code,
            404,
        )
        self.assertEqual(
            self.anon_il.get(
                f"/api/site/{slug}/unsubscribe?token={other_token}",
                headers={"Accept": "application/json"},
            ).status_code,
            404,
        )

        # Valid unsubscribe HTML escapes farm name and marks unsubscribed_at
        r_unsub = self.anon_il.get(f"/api/site/{slug}/unsubscribe?token={alice_token}")
        self.assertEqual(r_unsub.status_code, 200)
        self.assertIn("alice@example.com", r_unsub.text)
        self.assertIn("Drop &amp; &lt;Alert&gt; Farm", r_unsub.text)
        self.assertNotIn("<Alert>", r_unsub.text)

        active_emails = {s["email"] for s in list_site_subscribers(self.mid, active_only=True)}
        self.assertNotIn("alice@example.com", active_emails)

        # Valid unsubscribe JSON (idempotent repeat)
        r_unsub_json = self.anon_il.get(
            f"/api/site/{slug}/unsubscribe?token={alice_token}",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_unsub_json.status_code, 200)
        self.assertEqual(r_unsub_json.json()["email"], "alice@example.com")

        # 9. Re-subscribe reactivates unsubscribed row and updates name
        r_resub = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "203.0.113.110"},
            json={"email": "alice@example.com", "name": "Alice Returned"},
        )
        self.assertEqual(r_resub.status_code, 200)
        active_subs = list_site_subscribers(self.mid, active_only=True)
        alice_sub = next(s for s in active_subs if s["email"] == "alice@example.com")
        self.assertEqual(alice_sub["name"], "Alice Returned")
        self.assertEqual(alice_sub["unsubscribed_at"], "")

        # Unsubscribe rl1 so we can also verify CSV excludes unsubscribed rows
        conn = get_connection()
        try:
            rl1_tok = conn.execute(
                "SELECT unsubscribe_token FROM merchant_site_subscribers WHERE merchant_id = ? AND email = 'rl1@example.com'",
                (self.mid,),
            ).fetchone()["unsubscribe_token"]
        finally:
            conn.close()
        self.assertEqual(
            self.anon_il.get(f"/api/site/{slug}/unsubscribe?token={rl1_tok}").status_code,
            200,
        )

        # 10. GET /website passes active subscribers
        r_admin = self.owner_il.get("/website")
        self.assertEqual(r_admin.status_code, 200)
        admin_sub_emails = {s["email"] for s in r_admin.context["subscribers"]}
        self.assertIn("alice@example.com", admin_sub_emails)
        self.assertNotIn("rl1@example.com", admin_sub_emails)
        self.assertNotIn("other@example.com", admin_sub_emails)

        # 11. GET /website/subscribers.csv auth, scoping, headers, formula neutralization
        self.assertEqual(self.anon_il.get("/website/subscribers.csv").status_code, 303)
        self.assertIn(
            self.staff_il.get("/website/subscribers.csv").status_code,
            (303, 403),
        )

        for client in (self.owner_il, self.mgr_il):
            r_csv = client.get("/website/subscribers.csv")
            self.assertEqual(r_csv.status_code, 200)
            self.assertIn("text/csv", r_csv.headers.get("content-type", ""))
            self.assertIn("charset=utf-8", r_csv.headers.get("content-type", "").lower())
            self.assertEqual(
                r_csv.headers.get("content-disposition"),
                'attachment; filename="drop-alert-subscribers.csv"',
            )
            parsed = list(csv.reader(io.StringIO(r_csv.text)))
            self.assertEqual(parsed[0], ["email", "name", "subscribed_at"])
            rows_by_email = {row[0]: row for row in parsed[1:]}
            self.assertIn("alice@example.com", rows_by_email)
            self.assertEqual(rows_by_email["alice@example.com"][1], "Alice Returned")
            self.assertNotIn("other@example.com", rows_by_email)
            self.assertNotIn("rl1@example.com", rows_by_email)
            # Formula injection cells neutralized with leading single quote
            self.assertEqual(rows_by_email["bob@example.com"][1], "'=SUM(A1:A2)")
            self.assertEqual(rows_by_email["fi4@example.com"][1], "'+cmd|calc")
            self.assertEqual(rows_by_email["fi5@example.com"][1], "'-1+1")
            self.assertEqual(rows_by_email["fi6@example.com"][1], "'@evil")

    def test_homestead_drops_toggle_rendering_and_etag_invalidation(self):
        os.environ["FARM_BASE_URL"] = "https://farm.test.example"
        slug = self._enable_site(slug="drops-farm")

        owner_uid = int(self.owner["id"])
        other_uid = int(self.other["id"])

        # Seed 1 pre-order batch + 1 live picking batch for owner, and 1 batch for other tenant
        preorder_bid = save_batch(
            {
                "name": "Spring Cornish Cross",
                "species": "Cornish Cross Chicken",
                "quantity": 40,
                "start_date": "2026-04-01",
                "end_date": "2026-06-01",
            },
            user_id=owner_uid,
        )
        picking_bid = save_batch(
            {
                "name": "May Pasture Broilers",
                "species": "Freedom Ranger Chicken",
                "quantity": 25,
                "start_date": "2026-03-01",
                "end_date": "2026-05-10",
            },
            user_id=owner_uid,
        )
        other_bid = save_batch(
            {
                "name": "Other Tenant Turkeys",
                "species": "Heritage Turkey",
                "quantity": 15,
                "start_date": "2026-04-01",
                "end_date": "2026-11-15",
            },
            user_id=other_uid,
        )

        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE batches
                SET picking_slug = ?, preorder_enabled = 1, pickup_date = '2026-06-05'
                WHERE id = ?
                """,
                ("spring-cornish", preorder_bid),
            )
            conn.execute(
                """
                UPDATE batches
                SET picking_slug = ?, picking_enabled = 1, preorder_enabled = 0, pickup_date = '2026-05-12'
                WHERE id = ?
                """,
                ("may-broilers", picking_bid),
            )
            conn.execute(
                """
                UPDATE batches
                SET picking_slug = ?, preorder_enabled = 1, pickup_date = '2026-11-20'
                WHERE id = ?
                """,
                ("other-turkeys", other_bid),
            )
            conn.commit()
        finally:
            conn.close()

        add_batch_harvest(picking_bid, "2026-05-10", 1, 4.5, 0.0, for_sale=True)
        add_batch_harvest(picking_bid, "2026-05-10", 1, 5.1, 0.0, for_sale=True)

        # Enabled by default: both owner drops appear on /f/{slug}, other tenant excluded
        r_on = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_on.status_code, 200)
        drops = r_on.context["homestead_drops"]
        drop_slugs = [d["slug"] for d in drops]
        self.assertIn("may-broilers", drop_slugs)
        self.assertIn("spring-cornish", drop_slugs)
        self.assertNotIn("other-turkeys", drop_slugs)

        self.assertIn("Seasonal Pre-Orders", r_on.text)
        self.assertIn("May Pasture Broilers", r_on.text)
        self.assertIn("Spring Cornish Cross", r_on.text)
        self.assertIn("https://farm.test.example/pick/may-broilers", r_on.text)
        self.assertIn("https://farm.test.example/reserve/spring-cornish", r_on.text)
        self.assertNotIn("Other Tenant Turkeys", r_on.text)
        etag_1 = r_on.headers.get("etag")
        self.assertTrue(etag_1)

        # Adding a new unclaimed bird changes drop available_count and invalidates /f/{slug} ETag
        add_batch_harvest(picking_bid, "2026-05-10", 1, 4.8, 0.0, for_sale=True)
        r_after_add = self.anon_il.get(f"/f/{slug}", headers={"If-None-Match": etag_1})
        self.assertEqual(r_after_add.status_code, 200)
        etag_2 = r_after_add.headers.get("etag")
        self.assertNotEqual(etag_2, etag_1)

        # Toggle show_homestead_drops OFF via POST /website/settings
        self._enable_site(slug=slug, extra={"show_homestead_drops": "0"})
        self.assertFalse(get_site_settings(self.mid)["show_homestead_drops"])

        r_off = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_off.status_code, 200)
        self.assertEqual(r_off.context["homestead_drops"], [])
        self.assertNotIn("May Pasture Broilers", r_off.text)
        self.assertNotIn("Spring Cornish Cross", r_off.text)
        self.assertNotIn('id="seasonal-drops"', r_off.text)

        # Toggle show_homestead_drops back ON via POST /website/settings
        self._enable_site(slug=slug, extra={"show_homestead_drops": "1"})
        self.assertTrue(get_site_settings(self.mid)["show_homestead_drops"])
        r_back = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_back.status_code, 200)
        self.assertEqual(len(r_back.context["homestead_drops"]), 2)
        self.assertIn("May Pasture Broilers", r_back.text)

    def test_daily_stats_counters_exclusions_and_admin_summary(self):
        # 1. Bot User-Agent classification
        self.assertEqual(
            STAT_FIELDS,
            frozenset({"site_views", "shop_clicks", "contact_submits", "drop_signups"}),
        )
        for bot_ua in (
            None,
            "",
            "   ",
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            "facebookexternalhit/1.1",
            "Twitterbot/1.0",
            "LinkedInBot/1.0",
            "Slackbot-LinkExpanding 1.0",
            "WhatsApp/2.23.20.0",
            "Applebot/0.1",
            "HeadlessChrome/120.0",
            "Uptime-Kuma/1.23.0",
            "Pingdom.com_bot_version_1.4",
            "curl/8.4.0",
            "Wget/1.21.4",
            "Baiduspider/2.0",
            "Yahoo! Slurp",
        ):
            self.assertTrue(is_bot_user_agent(bot_ua), f"Expected bot for {bot_ua!r}")

        for human_ua in (
            "testclient",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Safari/604.1",
        ):
            self.assertFalse(is_bot_user_agent(human_ua), f"Expected non-bot for {human_ua!r}")

        with self.assertRaises(ValueError):
            record_site_stat(self.mid, "invalid_field")

        # Enable site and Farm Stand
        slug = self._enable_site(slug="stats-farm")
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug=slug,
            shop_porch_enabled=True,
        )

        # 2. site_views: normal view + 304 view count; bots, blank UA, ?preview=1, readonly excluded
        r_view1 = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_view1.status_code, 200)
        etag = r_view1.headers.get("etag")
        self.assertTrue(etag)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["site_views"],
            1,
        )

        # 304 Not Modified still counts as a view
        r_view304 = self.anon_il.get(f"/f/{slug}", headers={"If-None-Match": etag})
        self.assertEqual(r_view304.status_code, 304)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["site_views"],
            2,
        )

        # Googlebot and blank UA excluded
        self.assertEqual(
            self.anon_il.get(
                f"/f/{slug}",
                headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.anon_il.get(f"/f/{slug}", headers={"User-Agent": ""}).status_code,
            200,
        )
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["site_views"],
            2,
        )

        # ?preview=1 excluded (both on live site and unpublished draft)
        self.assertEqual(self.owner_il.get(f"/f/{slug}?preview=1").status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["site_views"],
            2,
        )

        # Readonly mode excluded for site_views, record_site_stat, and shop_clicks
        os.environ["APP_MODE"] = "readonly"
        self.assertEqual(self.anon_il.get(f"/f/{slug}").status_code, 200)
        self.assertFalse(record_site_stat(self.mid, "site_views"))
        self.assertFalse(record_site_stat(self.mid, "shop_clicks"))
        os.environ.pop("APP_MODE", None)
        with patch("inventory.routes.shop.get_runtime_mode", return_value="readonly"):
            self.assertEqual(self.anon_il.get(f"/shop/{slug}?from=site").status_code, 200)
        totals_after_ro = get_site_daily_stats_summary(self.mid, days=30)["totals"]
        self.assertEqual(totals_after_ro["site_views"], 2)
        self.assertEqual(totals_after_ro["shop_clicks"], 0)

        # 3. shop_clicks: requires ?from=site and non-bot UA
        self.assertEqual(self.anon_il.get(f"/shop/{slug}").status_code, 200)
        self.assertEqual(self.anon_il.get(f"/shop/{slug}?from=email").status_code, 200)
        self.assertEqual(
            self.anon_il.get(
                f"/shop/{slug}?from=site",
                headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
            ).status_code,
            200,
        )
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["shop_clicks"],
            0,
        )
        self.assertEqual(self.anon_il.get(f"/shop/{slug}?from=site").status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["shop_clicks"],
            1,
        )

        # 4. contact_submits: honeypot skipped, valid inquiry counted
        r_hp_contact = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.201"},
            json={
                "name": "Bot",
                "email": "bot@example.com",
                "message": "Spam",
                "website": "http://spam.example",
            },
        )
        self.assertEqual(r_hp_contact.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["contact_submits"],
            0,
        )
        r_real_contact = self.anon_il.post(
            f"/api/site/{slug}/contact",
            headers={"x-forwarded-for": "198.51.100.202"},
            json={
                "name": "Hannah Buyer",
                "email": "hannah@example.com",
                "message": "When are broilers ready?",
                "website": "",
            },
        )
        self.assertEqual(r_real_contact.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["contact_submits"],
            1,
        )

        # 5. drop_signups: honeypot and duplicate active submits skipped; new + reactivate counted
        r_hp_sub = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "198.51.100.203"},
            json={
                "email": "spambot@example.com",
                "name": "Spam",
                "website": "http://spam.example",
            },
        )
        self.assertEqual(r_hp_sub.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["drop_signups"],
            0,
        )

        r_sub1 = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "198.51.100.204"},
            json={"email": "stats-sub@example.com", "name": "Sam"},
        )
        self.assertEqual(r_sub1.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["drop_signups"],
            1,
        )

        # Duplicate active submit does NOT increment drop_signups
        r_sub_dup = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "198.51.100.205"},
            json={"email": "stats-sub@example.com", "name": "Sam Updated"},
        )
        self.assertEqual(r_sub_dup.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["drop_signups"],
            1,
        )

        # Unsubscribe then re-subscribe DOES increment drop_signups
        conn = get_connection()
        try:
            tok = conn.execute(
                "SELECT unsubscribe_token FROM merchant_site_subscribers WHERE merchant_id = ? AND email = 'stats-sub@example.com'",
                (self.mid,),
            ).fetchone()["unsubscribe_token"]
        finally:
            conn.close()
        self.assertEqual(
            self.anon_il.get(f"/api/site/{slug}/unsubscribe?token={tok}").status_code,
            200,
        )
        r_resub = self.anon_il.post(
            f"/api/site/{slug}/subscribe",
            headers={"x-forwarded-for": "198.51.100.206"},
            json={"email": "stats-sub@example.com", "name": "Sam Back"},
        )
        self.assertEqual(r_resub.status_code, 200)
        self.assertEqual(
            get_site_daily_stats_summary(self.mid, days=30)["totals"]["drop_signups"],
            2,
        )

        # 6. Rolling window filtering, newest-first ordering, and multi-tenant isolation
        five_days_ago = (date.today() - timedelta(days=5)).isoformat()
        forty_five_days_ago = (date.today() - timedelta(days=45)).isoformat()
        self.assertTrue(record_site_stat(self.mid, "site_views", stat_date=five_days_ago))
        self.assertTrue(record_site_stat(self.mid, "shop_clicks", stat_date=five_days_ago))
        self.assertTrue(record_site_stat(self.mid, "site_views", stat_date=forty_five_days_ago))
        # Other merchant stat must never leak into self.mid
        self.assertTrue(record_site_stat(self.other_mid, "site_views"))

        summary_30 = get_site_daily_stats_summary(self.mid, days=30)
        self.assertEqual(summary_30["days"], 30)
        self.assertEqual(
            summary_30["totals"],
            {
                "site_views": 3,
                "shop_clicks": 2,
                "contact_submits": 1,
                "drop_signups": 2,
            },
        )
        self.assertEqual(len(summary_30["daily"]), 2)
        self.assertGreater(summary_30["daily"][0]["stat_date"], summary_30["daily"][1]["stat_date"])
        self.assertEqual(summary_30["daily"][1]["stat_date"], five_days_ago)

        summary_90 = get_site_daily_stats_summary(self.mid, days=999)
        self.assertEqual(summary_90["days"], 90)
        self.assertEqual(summary_90["totals"]["site_views"], 4)

        summary_1 = get_site_daily_stats_summary(self.mid, days=0)
        self.assertEqual(summary_1["days"], 1)

        # 7. GET /website passes 30-day summary and renders Site Activity card
        r_admin = self.owner_il.get("/website")
        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual(r_admin.context["site_stats"], summary_30)
        self.assertIn("Site Activity", r_admin.text)
        self.assertIn(five_days_ago, r_admin.text)

    def test_section_order_reorder_reset_normalization_etag_and_access(self):
        # 1. Pure normalization edge cases
        self.assertEqual(normalize_section_order(None), list(DEFAULT_SECTION_ORDER))
        self.assertEqual(normalize_section_order(""), list(DEFAULT_SECTION_ORDER))
        self.assertEqual(normalize_section_order("not-valid-json"), list(DEFAULT_SECTION_ORDER))
        self.assertEqual(normalize_section_order([]), list(DEFAULT_SECTION_ORDER))
        self.assertEqual(
            normalize_section_order(["products", "bogus", "products", "contact"]),
            [
                "products",
                "contact",
                "about",
                "seasonal_drops",
                "gallery",
                "markets",
                "faq",
                "drops",
            ],
        )
        self.assertEqual(
            normalize_section_order('["faq", "about", "faq", "unknown"]'),
            [
                "faq",
                "about",
                "products",
                "seasonal_drops",
                "gallery",
                "markets",
                "drops",
                "contact",
            ],
        )

        # 2. Seed site with multiple visible sections (about, products, markets, faq, contact)
        _insert_sku(
            self.mid,
            name="Pasture Eggs",
            sku_code="SEC-EGG-1",
            price_cents=700,
            on_hand=10,
            listed_on_shop=1,
        )
        mp_id = save_marketplace(self.mid, "Saturday Valley Market", location="Town Square")
        self.owner_il.post(
            "/website/markets",
            data={f"show_on_site_{mp_id}": "1", f"schedule_{mp_id}": "Sat 8am"},
        )
        slug = self._enable_site(
            slug="section-order-farm",
            extra={
                "faq_q": ["Do you deliver?"],
                "faq_a": ["Pickup at the farm stand and Saturday market."],
            },
        )

        # GET /website exposes section_order, section_meta, and shop_admin_products
        r_admin = self.owner_il.get("/website")
        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual(r_admin.context["section_order"], list(DEFAULT_SECTION_ORDER))
        self.assertEqual(r_admin.context["section_meta"], SECTION_META)
        self.assertEqual(len(r_admin.context["shop_admin_products"]), 1)

        r_pub_initial = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_initial.status_code, 200)
        etag_initial = r_pub_initial.headers.get("etag")
        self.assertTrue(etag_initial)
        self.assertEqual(
            r_pub_initial.context["site"]["section_order"],
            list(DEFAULT_SECTION_ORDER),
        )

        # 3. Staff rejected & cross-tenant isolated
        r_staff = self.staff_il.post(
            "/website/sections/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sections": ["contact", "about"]},
        )
        self.assertIn(r_staff.status_code, (303, 403))
        self.assertEqual(
            get_site_settings(self.mid)["section_order"],
            list(DEFAULT_SECTION_ORDER),
        )

        r_other = self.other_il.post(
            "/website/sections/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sections": ["contact", "products"]},
        )
        self.assertEqual(r_other.status_code, 200)
        self.assertEqual(
            get_site_settings(self.mid)["section_order"],
            list(DEFAULT_SECTION_ORDER),
        )
        self.assertEqual(
            get_site_settings(self.other_mid)["section_order"][:2],
            ["contact", "products"],
        )

        # 4. Manager/Owner JSON reorder with duplicates & invalid keys normalizes cleanly
        r_reord = self.mgr_il.post(
            "/website/sections/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sections": ["products", "markets", "bogus", "about", "products"]},
        )
        self.assertEqual(r_reord.status_code, 200, r_reord.text)
        expected_custom = [
            "products",
            "markets",
            "about",
            "seasonal_drops",
            "gallery",
            "faq",
            "drops",
            "contact",
        ]
        self.assertEqual(
            r_reord.json(),
            {"ok": True, "section_order": expected_custom},
        )

        # Saving /website/settings must preserve custom section_order
        self._enable_site(
            slug=slug,
            extra={
                "faq_q": ["Do you deliver?"],
                "faq_a": ["Pickup at the farm stand and Saturday market."],
            },
        )
        self.assertEqual(get_site_settings(self.mid)["section_order"], expected_custom)

        # ETag invalidated and rendered HTML order on /f/{slug} reflects custom order
        r_pub_reord = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_reord.status_code, 200)
        etag_reord = r_pub_reord.headers.get("etag")
        self.assertNotEqual(etag_initial, etag_reord)
        self.assertEqual(r_pub_reord.context["site"]["section_order"], expected_custom)
        self.assertLess(
            r_pub_reord.text.index('id="products"'),
            r_pub_reord.text.index('id="markets"'),
        )
        self.assertLess(
            r_pub_reord.text.index('id="markets"'),
            r_pub_reord.text.index('id="about"'),
        )

        # 5. Form POST reorder returns 303 redirect and updates order
        r_form = self.owner_il.post(
            "/website/sections/reorder",
            data={"sections": "faq,about"},
        )
        self.assertEqual(r_form.status_code, 303)
        self.assertEqual(get_site_settings(self.mid)["section_order"][:2], ["faq", "about"])

        # 6. Reset via JSON restores default order and invalidates ETag
        r_reset = self.owner_il.post(
            "/website/sections/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"reset": True},
        )
        self.assertEqual(r_reset.status_code, 200)
        self.assertEqual(
            r_reset.json(),
            {"ok": True, "section_order": list(DEFAULT_SECTION_ORDER)},
        )
        r_pub_reset = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_reset.status_code, 200)
        self.assertNotEqual(etag_reord, r_pub_reset.headers.get("etag"))
        self.assertLess(
            r_pub_reset.text.index('id="about"'),
            r_pub_reset.text.index('id="products"'),
        )

        # Reset via form POST returns 303
        self.owner_il.post("/website/sections/reorder", data={"sections": "contact,about"})
        r_reset_form = self.owner_il.post("/website/sections/reorder", data={"reset": "1"})
        self.assertEqual(r_reset_form.status_code, 303)
        self.assertEqual(
            get_site_settings(self.mid)["section_order"],
            list(DEFAULT_SECTION_ORDER),
        )

    def test_product_reorder_survives_preview_limit_and_cross_tenant(self):
        sku_apple = _insert_sku(
            self.mid, name="Apple Butter", sku_code="ORD-A", price_cents=800, on_hand=5, category="Pantry", listed_on_shop=1
        )
        sku_berry = _insert_sku(
            self.mid, name="Berry Jam", sku_code="ORD-B", price_cents=900, on_hand=5, category="Pantry", listed_on_shop=1
        )
        sku_cherry = _insert_sku(
            self.mid, name="Cherry Syrup", sku_code="ORD-C", price_cents=1000, on_hand=5, category="Pantry", listed_on_shop=1
        )
        sku_date = _insert_sku(
            self.mid, name="Date Honey", sku_code="ORD-D", price_cents=1100, on_hand=5, category="Pantry", listed_on_shop=1
        )
        sku_elder = _insert_sku(
            self.mid, name="Elderberry Tonic", sku_code="ORD-E", price_cents=1200, on_hand=5, category="Pantry", listed_on_shop=1
        )
        sku_oos = _insert_sku(
            self.mid, name="Fig Jam Zero Stock", sku_code="ORD-F", price_cents=950, on_hand=0, category="Pantry", listed_on_shop=1
        )
        _insert_sku(
            self.mid, name="Unlisted Secret", sku_code="ORD-U", price_cents=500, on_hand=5, category="Pantry", listed_on_shop=0
        )
        _insert_sku(
            self.mid, name="Card Fee", sku_code="ORD-FEE", price_cents=100, on_hand=5, category="Pantry", item_type="fee", listed_on_shop=1
        )
        other_sku = _insert_sku(
            self.other_mid, name="Other Farm Eggs", sku_code="ORD-OTH", price_cents=600, on_hand=5, listed_on_shop=1
        )

        slug = self._enable_site(slug="product-order-farm", extra={"preview_limit": "3"})

        # Website admin list includes ALL 6 active listed non-fee SKUs (including 0-stock)
        admin_products = list_shop_products_for_website_admin(self.mid)
        self.assertEqual(len(admin_products), 6)
        self.assertIn(sku_oos, [p["id"] for p in admin_products])

        # Default public preview (limit=3) shows alphabetical first 3 in-stock items
        r_pub_before = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_before.status_code, 200)
        etag_before = r_pub_before.headers.get("etag")
        self.assertEqual(
            [p["name"] for p in r_pub_before.context["shop_products"]],
            ["Apple Butter", "Berry Jam", "Cherry Syrup"],
        )

        # Staff rejected
        r_staff = self.staff_il.post(
            "/website/products/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sku_ids": [sku_elder, sku_date]},
        )
        self.assertIn(r_staff.status_code, (303, 403))

        # Cross-tenant SKU ID rejected
        r_cross = self.owner_il.post(
            "/website/products/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sku_ids": [sku_elder, other_sku]},
        )
        self.assertIn(r_cross.status_code, (400, 404))
        self.assertFalse(r_cross.json()["ok"])

        # Reorder Elderberry, Date, Cherry to top -> must win preview_limit=3 on /f/{slug}
        r_reord = self.owner_il.post(
            "/website/products/reorder",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"sku_ids": [sku_elder, sku_date, sku_cherry]},
        )
        self.assertEqual(r_reord.status_code, 200, r_reord.text)
        body = r_reord.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["sku_ids"][:3], [sku_elder, sku_date, sku_cherry])
        self.assertEqual(len(body["sku_ids"]), 6)

        r_pub_after = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_after.status_code, 200)
        self.assertNotEqual(etag_before, r_pub_after.headers.get("etag"))
        self.assertEqual(
            [p["name"] for p in r_pub_after.context["shop_products"]],
            ["Elderberry Tonic", "Date Honey", "Cherry Syrup"],
        )
        self.assertLess(
            r_pub_after.text.index("Elderberry Tonic"),
            r_pub_after.text.index("Date Honey"),
        )
        self.assertLess(
            r_pub_after.text.index("Date Honey"),
            r_pub_after.text.index("Cherry Syrup"),
        )
        self.assertNotIn("Apple Butter", r_pub_after.text)

        # Form POST reorder returns 303 redirect and updates order
        r_form = self.mgr_il.post(
            "/website/products/reorder",
            data={"sku_ids": f"{sku_berry},{sku_apple}"},
        )
        self.assertEqual(r_form.status_code, 303)
        r_pub_form = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(
            [p["name"] for p in r_pub_form.context["shop_products"][:2]],
            ["Berry Jam", "Apple Butter"],
        )

    def test_sku_site_promo_deals_validation_jsonld_and_etag(self):
        # 1. Helper unit checks
        normal = build_sku_promo_fields(1200, "", "Ignored", 800)
        self.assertEqual(normal["promo_kind"], "")
        self.assertEqual(normal["promo_badge"], "")
        self.assertEqual(normal["promo_badge_display"], "")
        self.assertIsNone(normal["promo_price_cents"])
        self.assertEqual(normal["effective_price_cents"], 1200)
        self.assertFalse(normal["has_deal_price"])
        self.assertEqual(normal["discount_pct"], 0)

        feat = build_sku_promo_fields(1200, "featured", "", None)
        self.assertEqual(feat["promo_badge_display"], "Featured")
        self.assertFalse(feat["has_deal_price"])

        deal = build_sku_promo_fields(1200, "hot_deal", "", 900)
        self.assertEqual(deal["promo_badge_display"], "Hot Deal")
        self.assertEqual(deal["effective_price_cents"], 900)
        self.assertEqual(deal["effective_price_dollars"], 9.0)
        self.assertTrue(deal["has_deal_price"])
        self.assertEqual(deal["discount_pct"], 25)

        long_badge = build_sku_promo_fields(1000, "hot_deal", "X" * 50, 1500)
        self.assertEqual(len(long_badge["promo_badge"]), 32)
        self.assertEqual(long_badge["effective_price_cents"], 1000)
        self.assertFalse(long_badge["has_deal_price"])
        self.assertEqual(long_badge["discount_pct"], 0)

        # 2. Seed products & enable site
        honey_id = _insert_sku(
            self.mid, name="Raw Honey", sku_code="PRM-H", price_cents=1200, on_hand=8, category="Honey", listed_on_shop=1
        )
        eggs_id = _insert_sku(
            self.mid, name="Pasture Eggs", sku_code="PRM-E", price_cents=800, on_hand=12, category="Eggs", listed_on_shop=1
        )
        other_sku_id = _insert_sku(
            self.other_mid, name="Other SKU", sku_code="PRM-O", price_cents=1000, on_hand=5, listed_on_shop=1
        )
        slug = self._enable_site(slug="promo-deals-farm")

        r_pub_0 = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_0.status_code, 200)
        etag_0 = r_pub_0.headers.get("etag")
        self.assertFalse(r_pub_0.context["has_hot_deals"])
        self.assertFalse(r_pub_0.context["has_featured"])

        # 3. Access control & cross-tenant 404
        r_staff = self.staff_il.post(
            f"/website/products/{honey_id}/promo",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"promo_kind": "hot_deal", "promo_badge": "Deal", "promo_price_dollars": "9.00"},
        )
        self.assertIn(r_staff.status_code, (303, 403))

        r_cross = self.owner_il.post(
            f"/website/products/{other_sku_id}/promo",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={"promo_kind": "hot_deal", "promo_badge": "Stolen", "promo_price_dollars": "5.00"},
        )
        self.assertEqual(r_cross.status_code, 404)
        self.assertFalse(r_cross.json()["ok"])

        # 4. Validation rejects invalid promo_kind, negative, >= regular price, NaN/Inf/non-numeric
        for bad_payload in (
            {"promo_kind": "bogus", "promo_badge": "", "promo_price_dollars": ""},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "-1.00"},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "12.00"},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "14.50"},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "NaN"},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "Infinity"},
            {"promo_kind": "hot_deal", "promo_badge": "Bad", "promo_price_dollars": "not-a-price"},
        ):
            r_bad = self.owner_il.post(
                f"/website/products/{honey_id}/promo",
                headers={"Accept": "application/json", "X-Requested-With": "fetch"},
                json=bad_payload,
            )
            self.assertEqual(r_bad.status_code, 400, f"Expected 400 for {bad_payload}: {r_bad.text}")
            self.assertFalse(r_bad.json()["ok"])

        # 5. Featured without deal price on Eggs
        r_feat = self.owner_il.post(
            f"/website/products/{eggs_id}/promo",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={
                "promo_kind": "featured",
                "promo_badge": "Farm Favorite",
                "promo_price_dollars": "",
            },
        )
        self.assertEqual(r_feat.status_code, 200, r_feat.text)
        feat_prod = r_feat.json()["product"]
        self.assertEqual(feat_prod["promo_kind"], "featured")
        self.assertEqual(feat_prod["promo_badge_display"], "Farm Favorite")
        self.assertFalse(feat_prod["has_deal_price"])
        self.assertEqual(feat_prod["effective_price_cents"], 800)

        # 6. Hot Deal with Clearance badge and deal price on Honey
        r_deal = self.mgr_il.post(
            f"/website/products/{honey_id}/promo",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={
                "promo_kind": "hot_deal",
                "promo_badge": "Clearance",
                "promo_price_dollars": "9.00",
            },
        )
        self.assertEqual(r_deal.status_code, 200, r_deal.text)
        deal_prod = r_deal.json()["product"]
        self.assertEqual(deal_prod["promo_kind"], "hot_deal")
        self.assertEqual(deal_prod["promo_badge"], "Clearance")
        self.assertEqual(deal_prod["promo_badge_display"], "Clearance")
        self.assertEqual(deal_prod["price_cents"], 1200)
        self.assertEqual(deal_prod["promo_price_cents"], 900)
        self.assertEqual(deal_prod["effective_price_cents"], 900)
        self.assertEqual(deal_prod["effective_price_dollars"], 9.0)
        self.assertTrue(deal_prod["has_deal_price"])
        self.assertEqual(deal_prod["discount_pct"], 25)

        # Regular skus.price_cents remains untouched in DB
        conn = get_connection()
        try:
            sku_row = conn.execute(
                "SELECT price_cents, promo_kind, promo_badge, promo_price_cents FROM skus WHERE id = ?",
                (honey_id,),
            ).fetchone()
            self.assertEqual(int(sku_row["price_cents"]), 1200)
            self.assertEqual(sku_row["promo_kind"], "hot_deal")
            self.assertEqual(sku_row["promo_badge"], "Clearance")
            self.assertEqual(int(sku_row["promo_price_cents"]), 900)
        finally:
            conn.close()

        # 7. Public /f/{slug}: ETag invalidated, flags True, JSON-LD Offer uses effective deal price
        r_pub_1 = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_1.status_code, 200)
        etag_1 = r_pub_1.headers.get("etag")
        self.assertNotEqual(etag_0, etag_1)
        self.assertTrue(r_pub_1.context["has_hot_deals"])
        self.assertTrue(r_pub_1.context["has_featured"])

        ld_data = json.loads(r_pub_1.context["json_ld_json"].replace("<\\/", "</"))
        offers_by_name = {
            o["itemOffered"]["name"]: o["price"]
            for o in ld_data.get("makesOffer", [])
        }
        self.assertEqual(offers_by_name["Raw Honey"], "9.00")
        self.assertEqual(offers_by_name["Pasture Eggs"], "8.00")

        # 8. Reset Honey back to Normal clears promo_badge & promo_price_cents, updates ETag & JSON-LD
        r_clear = self.owner_il.post(
            f"/website/products/{honey_id}/promo",
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
            json={
                "promo_kind": "",
                "promo_badge": "Should Clear",
                "promo_price_dollars": "5.00",
            },
        )
        self.assertEqual(r_clear.status_code, 200, r_clear.text)
        cleared = r_clear.json()["product"]
        self.assertEqual(cleared["promo_kind"], "")
        self.assertEqual(cleared["promo_badge"], "")
        self.assertIsNone(cleared["promo_price_cents"])
        self.assertEqual(cleared["effective_price_cents"], 1200)
        self.assertFalse(cleared["has_deal_price"])

        r_pub_2 = self.anon_il.get(f"/f/{slug}")
        self.assertEqual(r_pub_2.status_code, 200)
        self.assertNotEqual(etag_1, r_pub_2.headers.get("etag"))
        self.assertFalse(r_pub_2.context["has_hot_deals"])
        self.assertTrue(r_pub_2.context["has_featured"])
        ld_data_2 = json.loads(r_pub_2.context["json_ld_json"].replace("<\\/", "</"))
        offers_by_name_2 = {
            o["itemOffered"]["name"]: o["price"]
            for o in ld_data_2.get("makesOffer", [])
        }
        self.assertEqual(offers_by_name_2["Raw Honey"], "12.00")

        # 9. Form POST returns 303 redirect and persists promo
        r_form_promo = self.owner_il.post(
            f"/website/products/{honey_id}/promo",
            data={
                "promo_kind": "hot_deal",
                "promo_badge": "Weekend Deal",
                "promo_price_dollars": "10.50",
            },
        )
        self.assertEqual(r_form_promo.status_code, 303)
        refreshed = next(
            p for p in list_shop_products_for_website_admin(self.mid) if p["id"] == honey_id
        )
        self.assertEqual(refreshed["promo_kind"], "hot_deal")
        self.assertEqual(refreshed["promo_badge_display"], "Weekend Deal")
        self.assertEqual(refreshed["promo_price_cents"], 1050)


if __name__ == "__main__":
    unittest.main()
