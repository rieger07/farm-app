import base64
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from homestead.database import init_db
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.merchants import OWNER, add_member
from inventory.shop import get_public_shop_by_slug, save_shop_settings
from inventory.sites import (
    save_site_media,
    save_site_settings,
    suspend_merchant_site,
    unsuspend_merchant_site,
)
from shared.auth import create_user
from shared.merchants import create_merchant

# Minimal valid 1x1 PNG bytes.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ShopBrandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_env = {
            k: os.environ.get(k)
            for k in ("FARM_DB_PATH", "FARM_COOKIE_SECURE", "INVENTORY_COOKIE_SECURE")
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "shop_branding.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        init_db()
        init_inventory_db()

        self.owner = create_user("brandowner", "secret123", "Brand Owner")
        self.mid = create_merchant("Cedar Creek Farm")
        add_member(self.mid, int(self.owner["id"]), OWNER)

        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="cedar-creek",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
        )
        self.anon = TestClient(inventory_app, follow_redirects=False)

    def tearDown(self):
        for k, v in self.prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_defaults_when_no_merchant_site_row(self):
        shop = get_public_shop_by_slug("cedar-creek")
        self.assertIsNotNone(shop)
        self.assertEqual(shop["site_display_name"], "Cedar Creek Farm")
        self.assertEqual(shop["site_theme"], "meadow")
        self.assertFalse(shop["site_published"])
        self.assertIsNone(shop["site_logo"])

        resp = self.anon.get("/shop/cedar-creek")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("<h1>Cedar Creek Farm</h1>", html)
        self.assertIn("<title>Cedar Creek Farm · Farm Stand</title>", html)
        self.assertIn('class="shop-page fsite-theme-meadow"', html)
        self.assertIn('src="/static/logo.png"', html)
        self.assertIn('href="/static/favicon.png"', html)
        self.assertNotIn('href="/f/cedar-creek"', html)
        self.assertNotIn("← Farm Website", html)
        self.assertIn('href="https://www.ironcladsystems.dev"', html)
        self.assertIn('target="_blank" rel="noopener"', html)

    def test_custom_branding_logo_and_draft_site_access(self):
        save_site_settings(
            self.mid,
            site_enabled=False,
            shop_slug="cedar-creek",
            theme_key="barnwood",
            display_name="Cedar Creek Heritage Farm",
        )
        logo = save_site_media(
            self.mid,
            "logo",
            _TINY_PNG,
            focal_x=35,
            focal_y=65,
            fit_mode="cover",
            alt_text="Cedar Creek emblem",
        )
        logo_url = f"/site-media/{logo['id']}?v={logo['version']}"

        shop = get_public_shop_by_slug("cedar-creek")
        self.assertIsNotNone(shop)
        self.assertEqual(shop["site_display_name"], "Cedar Creek Heritage Farm")
        self.assertEqual(shop["site_theme"], "barnwood")
        self.assertFalse(shop["site_published"])
        self.assertIsNotNone(shop["site_logo"])
        self.assertEqual(shop["site_logo"]["id"], logo["id"])
        self.assertEqual(shop["site_logo"]["version"], logo["version"])
        self.assertEqual(shop["site_logo"]["focal_x"], 35.0)
        self.assertEqual(shop["site_logo"]["focal_y"], 65.0)
        self.assertEqual(shop["site_logo"]["fit_mode"], "cover")
        self.assertEqual(shop["site_logo"]["alt_text"], "Cedar Creek emblem")

        resp = self.anon.get("/shop/cedar-creek")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("<h1>Cedar Creek Heritage Farm</h1>", html)
        self.assertIn("<title>Cedar Creek Heritage Farm · Farm Stand</title>", html)
        self.assertIn('class="shop-page fsite-theme-barnwood"', html)
        self.assertIn(f'<link rel="icon" href="{logo_url}">', html)
        self.assertIn(f'src="{logo_url}"', html)
        self.assertIn('alt="Cedar Creek emblem"', html)
        self.assertIn("object-position: 35.0% 65.0%; object-fit: cover;", html)
        self.assertNotIn('src="/static/logo.png"', html)
        # Site is still in draft (site_enabled=0) -> no back-link to /f/cedar-creek
        self.assertNotIn('href="/f/cedar-creek"', html)

        # Public logo endpoint must serve 200 for an enabled shop even when site is draft
        r_logo = self.anon.get(logo_url)
        self.assertEqual(r_logo.status_code, 200)

    def test_backlink_visibility_for_published_and_suspended_sites(self):
        save_site_settings(
            self.mid,
            site_enabled=True,
            shop_slug="cedar-creek",
            theme_key="slate",
            display_name="Cedar Creek Stand",
        )
        logo = save_site_media(self.mid, "logo", _TINY_PNG)
        logo_url = f"/site-media/{logo['id']}?v={logo['version']}"

        # Published and not suspended -> back-link and logo shown
        shop_pub = get_public_shop_by_slug("cedar-creek")
        self.assertTrue(shop_pub["site_published"])
        self.assertIsNotNone(shop_pub["site_logo"])
        r_pub = self.anon.get("/shop/cedar-creek")
        self.assertEqual(r_pub.status_code, 200)
        self.assertIn('href="/f/cedar-creek"', r_pub.text)
        self.assertIn("← Farm Website", r_pub.text)
        self.assertIn('class="shop-page fsite-theme-slate"', r_pub.text)
        self.assertIn(f'src="{logo_url}"', r_pub.text)

        # Suspended -> back-link hidden AND logo suppressed (fallback to default logo/favicon)
        suspend_merchant_site(self.mid, "Policy review")
        shop_susp = get_public_shop_by_slug("cedar-creek")
        self.assertFalse(shop_susp["site_published"])
        self.assertIsNone(shop_susp["site_logo"])
        r_susp = self.anon.get("/shop/cedar-creek")
        self.assertEqual(r_susp.status_code, 200)
        self.assertNotIn('href="/f/cedar-creek"', r_susp.text)
        self.assertNotIn("← Farm Website", r_susp.text)
        self.assertNotIn(logo_url, r_susp.text)
        self.assertIn('src="/static/logo.png"', r_susp.text)
        self.assertIn('href="/static/favicon.png"', r_susp.text)
        self.assertEqual(self.anon.get(logo_url).status_code, 404)

        # Unsuspended -> back-link and logo restored
        unsuspend_merchant_site(self.mid)
        r_restored = self.anon.get("/shop/cedar-creek")
        self.assertEqual(r_restored.status_code, 200)
        self.assertIn('href="/f/cedar-creek"', r_restored.text)
        self.assertIn(f'src="{logo_url}"', r_restored.text)
        self.assertEqual(self.anon.get(logo_url).status_code, 200)

    def test_invalid_theme_falls_back_to_meadow(self):
        save_site_settings(
            self.mid,
            site_enabled=True,
            shop_slug="cedar-creek",
            theme_key="harvest",
            display_name="",
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE merchant_sites SET theme_key = 'neon-invalid' WHERE merchant_id = ?",
                (self.mid,),
            )
            conn.commit()
        finally:
            conn.close()

        shop = get_public_shop_by_slug("cedar-creek")
        self.assertEqual(shop["site_theme"], "meadow")
        self.assertEqual(shop["site_display_name"], "Cedar Creek Farm")
        resp = self.anon.get("/shop/cedar-creek")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('class="shop-page fsite-theme-meadow"', resp.text)


if __name__ == "__main__":
    unittest.main()
