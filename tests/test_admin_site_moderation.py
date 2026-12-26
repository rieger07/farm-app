import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from homestead.database import init_db
from inventory.app import app as inventory_app
from inventory.db import init_inventory_db
from inventory.merchants import OWNER, STAFF, add_member
from inventory.sites import get_site_settings, save_site_settings
from shared.auth import create_user
from shared.demo import clear_demo_cache
from shared.merchants import create_merchant


class AdminSiteModerationTest(unittest.TestCase):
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
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "admin_mod.db")
        os.environ["DEMO_DB_PATH"] = os.path.join(self.tmp.name, "admin_mod_demo.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        clear_demo_cache()
        init_db()
        init_inventory_db()

        self.admin_user = create_user("superadmin", "adminpass123", "Super Admin", is_admin=True)
        self.owner_user = create_user("owner1", "secret123", "Owner One", is_admin=False)
        self.staff_user = create_user("staff1", "secret123", "Staff One", is_admin=False)

        self.mid_pub = create_merchant("Maple Ridge Farm")
        add_member(self.mid_pub, int(self.owner_user["id"]), OWNER)
        add_member(self.mid_pub, int(self.staff_user["id"]), STAFF)
        save_site_settings(
            self.mid_pub,
            site_enabled=True,
            shop_slug="maple-ridge",
            display_name="Maple Ridge Farm",
            tagline="Pasture-raised goods",
        )

        self.mid_draft = create_merchant("Willow Draft Farm")
        save_site_settings(
            self.mid_draft,
            site_enabled=False,
            shop_slug="willow-draft",
            display_name="Willow Draft Farm",
        )

        self.admin_client = self._login("superadmin", "adminpass123")
        self.owner_client = self._login("owner1", "secret123")
        self.staff_client = self._login("staff1", "secret123")
        self.anon_client = TestClient(inventory_app, follow_redirects=False)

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
        resp = client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        return client

    def test_admin_sees_draft_published_and_suspended_statuses(self):
        resp = self.admin_client.get("/admin")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("Site · Published", html)
        self.assertIn("Site · Draft", html)
        self.assertIn('href="/f/maple-ridge"', html)
        self.assertIn(f'/admin/merchants/{self.mid_pub}/site-suspend', html)
        self.assertIn('maxlength="300"', html)

        # Suspend the published site and confirm Suspended pill replaces Published
        s_resp = self.admin_client.post(
            f"/admin/merchants/{self.mid_pub}/site-suspend",
            data={"reason": "Terms violation pending review"},
            follow_redirects=False,
        )
        self.assertEqual(s_resp.status_code, 303)
        self.assertTrue(s_resp.headers["location"].startswith("/admin"))

        after = self.admin_client.get("/admin")
        self.assertEqual(after.status_code, 200)
        self.assertIn("Site · Suspended", after.text)
        self.assertIn("Terms violation pending review", after.text)
        self.assertIn(f"/admin/merchants/{self.mid_pub}/site-unsuspend", after.text)
        self.assertNotIn('href="/f/maple-ridge"', after.text)

    def test_suspend_blocks_public_site_shows_owner_banner_and_unsuspend_restores(self):
        # Public site initially reachable
        pub_before = self.anon_client.get("/f/maple-ridge")
        self.assertEqual(pub_before.status_code, 200)
        self.assertIn("Maple Ridge Farm", pub_before.text)

        # Super Admin suspends with reason (including >300 chars truncation check)
        reason = "Prohibited product listing — contact support@example.com"
        s_resp = self.admin_client.post(
            f"/admin/merchants/{self.mid_pub}/site-suspend",
            data={"reason": reason},
            follow_redirects=False,
        )
        self.assertEqual(s_resp.status_code, 303)

        # Public site now returns 404 even though site_enabled is still True
        pub_suspended = self.anon_client.get("/f/maple-ridge")
        self.assertEqual(pub_suspended.status_code, 404)

        settings = get_site_settings(self.mid_pub)
        self.assertTrue(settings["site_enabled"])
        self.assertTrue(settings["suspended_at"])
        self.assertEqual(settings["suspended_reason"], reason)

        # Owner /website page renders the suspension alert banner + reason
        owner_site = self.owner_client.get("/website")
        self.assertEqual(owner_site.status_code, 200)
        self.assertIn("notice err", owner_site.text)
        self.assertIn(reason, owner_site.text)

        # Admin dashboard reflects Suspended state and reason
        admin_html = self.admin_client.get("/admin").text
        self.assertIn("Suspended", admin_html)
        self.assertIn(reason, admin_html)

        # Super Admin unsuspends the site
        u_resp = self.admin_client.post(
            f"/admin/merchants/{self.mid_pub}/site-unsuspend",
            follow_redirects=False,
        )
        self.assertEqual(u_resp.status_code, 303)
        self.assertTrue(u_resp.headers["location"].startswith("/admin"))

        settings_after = get_site_settings(self.mid_pub)
        self.assertEqual(settings_after["suspended_at"], "")
        self.assertEqual(settings_after["suspended_reason"], "")

        # Public site returns 200 again
        pub_restored = self.anon_client.get("/f/maple-ridge")
        self.assertEqual(pub_restored.status_code, 200)
        self.assertIn("Maple Ridge Farm", pub_restored.text)

        # Suspension banner removed from owner /website page
        owner_site_after = self.owner_client.get("/website")
        self.assertEqual(owner_site_after.status_code, 200)
        self.assertNotIn(reason, owner_site_after.text)

    def test_reason_capped_at_300_chars_and_missing_merchant_returns_404(self):
        long_reason = "X" * 420
        resp = self.admin_client.post(
            f"/admin/merchants/{self.mid_pub}/site-suspend",
            data={"reason": long_reason},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        settings = get_site_settings(self.mid_pub)
        self.assertEqual(len(settings["suspended_reason"]), 300)

        missing_suspend = self.admin_client.post(
            "/admin/merchants/999999/site-suspend",
            data={"reason": "No such merchant"},
            follow_redirects=False,
        )
        self.assertEqual(missing_suspend.status_code, 404)

        missing_unsuspend = self.admin_client.post(
            "/admin/merchants/999999/site-unsuspend",
            follow_redirects=False,
        )
        self.assertEqual(missing_unsuspend.status_code, 404)

    def test_non_super_admin_blocked_from_moderation_routes(self):
        for client, expected_redirect in (
            (self.owner_client, "/inventory"),
            (self.staff_client, "/quick-sale"),
            (self.anon_client, "/login"),
        ):
            r_susp = client.post(
                f"/admin/merchants/{self.mid_pub}/site-suspend",
                data={"reason": "Unauthorized attempt"},
                follow_redirects=False,
            )
            self.assertIn(r_susp.status_code, (303, 403))
            if r_susp.status_code == 303:
                self.assertEqual(r_susp.headers["location"], expected_redirect)

            r_unsusp = client.post(
                f"/admin/merchants/{self.mid_pub}/site-unsuspend",
                follow_redirects=False,
            )
            self.assertIn(r_unsusp.status_code, (303, 403))
            if r_unsusp.status_code == 303:
                self.assertEqual(r_unsusp.headers["location"], expected_redirect)

        # Ensure site was never suspended by unauthorized calls
        self.assertEqual(get_site_settings(self.mid_pub)["suspended_at"], "")
        self.assertEqual(self.anon_client.get("/f/maple-ridge").status_code, 200)


if __name__ == "__main__":
    unittest.main()
