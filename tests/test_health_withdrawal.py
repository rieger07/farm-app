"""Tests for animal health records, medication withdrawal holds, and breeding due dates."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta
from urllib.parse import unquote_plus

from fastapi.testclient import TestClient

from app import app
from homestead.database import (
    compute_egg_dashboard,
    delete_batch,
    init_db,
    list_batches,
    save_batch,
)
from homestead.db.core import get_db_connection
from homestead.db.herds import (
    delete_herd,
    delete_herd_animal,
    save_herd,
    save_herd_animal,
)
from inventory.db import get_connection as get_inv_connection, init_inventory_db
from shared.db import get_connection, list_migrations, migrate
from shared.tz import local_today


class HealthAndWithdrawalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        self.prev_sec = os.environ.get("FARM_COOKIE_SECURE")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "health.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        init_db()
        self.c = TestClient(app)
        r = self.c.post(
            "/register",
            data={
                "display_name": "Steve",
                "username": "steve",
                "password": "secret",
            },
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE username = 'steve'"
            ).fetchone()
            self.uid = int(row["id"])
            m_row = conn.execute(
                "SELECT merchant_id FROM merchant_members WHERE user_id = ? LIMIT 1",
                (self.uid,),
            ).fetchone()
            self.mid = int(m_row["merchant_id"])

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        if self.prev_sec is None:
            os.environ.pop("FARM_COOKIE_SECURE", None)
        else:
            os.environ["FARM_COOKIE_SECURE"] = self.prev_sec
        self.tmp.cleanup()

    def _create_broiler_batch(self, name: str = "Spring Broilers") -> int:
        start = (local_today() - timedelta(days=30)).isoformat()
        return save_batch(
            {
                "name": name,
                "species": "cornish cross",
                "lifecycle_type": "live_arrival",
                "quantity": 20,
                "start_date": start,
                "days_to_birth": 0,
                "starter_weeks": 3,
                "grower_weeks": 5,
                "sale_price_per_lb": 5.5,
                "processing_cost": 4.0,
                "expected_yield_lbs": 4.5,
            },
            user_id=self.uid,
        )

    def _harvest_count(self, batch_id: int) -> int:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM batch_harvests WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            return int(row["cnt"])

    def test_migration_0019_schema_and_idempotency(self):
        self.assertEqual(migrate(), [])
        expected_versions = [v for v, _, _ in list_migrations()]
        self.assertIn(19, expected_versions)

        conn = get_connection()
        try:
            applied = [
                int(r["version"])
                for r in conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
            self.assertIn(19, applied)

            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(animal_health_events)").fetchall()
            }
            expected_cols = {
                "id",
                "user_id",
                "event_date",
                "event_type",
                "target_scope",
                "batch_id",
                "herd_id",
                "animal_id",
                "sire_animal_id",
                "layer_species",
                "title",
                "dosage",
                "meat_withdrawal_days",
                "meat_clear_date",
                "egg_milk_withdrawal_days",
                "egg_milk_clear_date",
                "gestation_days",
                "due_date",
                "completed",
                "vet_or_administered_by",
                "cost",
                "notes",
                "created_at",
            }
            self.assertTrue(expected_cols.issubset(cols))

            indexes = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'animal_health_events'"
                ).fetchall()
            }
            expected_indexes = {
                "idx_animal_health_user_date",
                "idx_animal_health_batch",
                "idx_animal_health_herd",
                "idx_animal_health_animal",
                "idx_animal_health_due",
            }
            self.assertTrue(expected_indexes.issubset(indexes))
        finally:
            conn.close()

        # Re-running migrate must remain a no-op
        self.assertEqual(migrate(), [])

    def test_batch_withdrawal_blocks_harvest_and_renders_banners(self):
        bid = self._create_broiler_batch("Withdrawal Broilers")
        today = local_today()
        clear_date = (today + timedelta(days=14)).isoformat()

        r_add = self.c.post(
            "/health-events/add",
            data={
                "event_date": today.isoformat(),
                "event_type": "medication",
                "target_scope": "batch",
                "batch_id": str(bid),
                "title": "LA-200 Antibiotic",
                "dosage": "1 mL IM",
                "meat_withdrawal_days": "14",
                "vet_or_administered_by": "Dr. Miller",
                "cost": "18.50",
                "notes": "Respiratory treatment",
                "next_url": f"/batches/{bid}",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_add.status_code, 303)

        # Banners render on batch detail, harvest tally, and pickup day pages
        for path in (
            f"/batches/{bid}",
            f"/batches/{bid}/harvest",
            f"/batches/{bid}/pickup",
        ):
            resp = self.c.get(path)
            self.assertEqual(resp.status_code, 200, f"GET {path} failed")
            self.assertIn("notice err", resp.text, f"Missing .notice.err on {path}")
            self.assertIn("LA-200 Antibiotic", resp.text, f"Missing title on {path}")
            self.assertIn(clear_date, resp.text, f"Missing clear date on {path}")

        # Harvest Tally API blocks while harvest_date < meat_clear_date
        r_api_blocked = self.c.post(
            f"/api/batches/{bid}/harvest",
            json={
                "harvest_date": (today + timedelta(days=7)).isoformat(),
                "head_count": 1,
                "dressed_lbs": 5.0,
            },
        )
        self.assertEqual(r_api_blocked.status_code, 409)
        self.assertIn(clear_date, r_api_blocked.json()["detail"])
        self.assertIn("LA-200 Antibiotic", r_api_blocked.json()["detail"])
        self.assertEqual(self._harvest_count(bid), 0)

        # Manual log-harvest form blocks without override
        r_form_blocked = self.c.post(
            "/batches/log-harvest",
            data={
                "batch_id": str(bid),
                "harvest_date": (today + timedelta(days=7)).isoformat(),
                "head_count": "2",
                "dressed_lbs": "10.0",
                "next_url": f"/batches/{bid}",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_form_blocked.status_code, 303)
        msg_blocked = unquote_plus(r_form_blocked.headers["location"])
        self.assertIn("Error:", msg_blocked)
        self.assertIn(clear_date, msg_blocked)
        self.assertEqual(self._harvest_count(bid), 0)

        # Manual log-harvest form succeeds with explicit override_withdrawal="1"
        r_form_override = self.c.post(
            "/batches/log-harvest",
            data={
                "batch_id": str(bid),
                "harvest_date": (today + timedelta(days=7)).isoformat(),
                "head_count": "1",
                "dressed_lbs": "4.8",
                "override_withdrawal": "1",
                "next_url": f"/batches/{bid}",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_form_override.status_code, 303)
        self.assertNotIn("Error:", unquote_plus(r_form_override.headers["location"]))
        self.assertEqual(self._harvest_count(bid), 1)

        # Harvest Tally API succeeds with override_withdrawal=True
        r_api_override = self.c.post(
            f"/api/batches/{bid}/harvest",
            json={
                "harvest_date": (today + timedelta(days=7)).isoformat(),
                "head_count": 1,
                "dressed_lbs": 5.2,
                "override_withdrawal": True,
            },
        )
        self.assertEqual(r_api_override.status_code, 200)
        self.assertEqual(self._harvest_count(bid), 2)

        # Harvest Tally API succeeds ON clear_date without override
        r_api_clear = self.c.post(
            f"/api/batches/{bid}/harvest",
            json={
                "harvest_date": clear_date,
                "head_count": 1,
                "dressed_lbs": 5.5,
            },
        )
        self.assertEqual(r_api_clear.status_code, 200)
        self.assertEqual(self._harvest_count(bid), 3)

        # Also succeeds after clear_date
        r_api_after = self.c.post(
            f"/api/batches/{bid}/harvest",
            json={
                "harvest_date": (today + timedelta(days=20)).isoformat(),
                "head_count": 1,
                "dressed_lbs": 5.6,
            },
        )
        self.assertEqual(r_api_after.status_code, 200)
        self.assertEqual(self._harvest_count(bid), 4)

    def test_herd_breeding_gestation_radar_ics_and_complete(self):
        # Pig herd (114d gestation) + goat herd (150d gestation)
        pig_herd_id = save_herd(self.uid, name="Kune Sows", species="pig", herd_type="breeding")
        sow_id = save_herd_animal(self.uid, pig_herd_id, name="Rosie", sex_role="Sow")
        boar_id = save_herd_animal(self.uid, pig_herd_id, name="Barnaby", sex_role="Boar")

        goat_herd_id = save_herd(self.uid, name="Dairy Does", species="goat", herd_type="dairy")
        doe_id = save_herd_animal(self.uid, goat_herd_id, name="Clover", sex_role="Doe")
        buck_id = save_herd_animal(self.uid, goat_herd_id, name="Atlas", sex_role="Buck")

        # Set breeding date so pig due_date is 10 days from today (within 21-day Radar horizon)
        pig_breed_date = local_today() + timedelta(days=10) - timedelta(days=114)
        pig_due_expected = (pig_breed_date + timedelta(days=114)).isoformat()

        r_pig = self.c.post(
            "/health-events/add",
            data={
                "event_date": pig_breed_date.isoformat(),
                "event_type": "breeding",
                "herd_id": str(pig_herd_id),
                "animal_id": str(sow_id),
                "sire_animal_id": str(boar_id),
                "title": "Spring AI / Live Cover",
                "notes": "Confirmed standing heat",
                "next_url": f"/herds?herd_id={pig_herd_id}&tab=health",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_pig.status_code, 303)

        # Goat breeding date -> auto-computes 150d gestation
        goat_breed_date = local_today() - timedelta(days=145)
        goat_due_expected = (goat_breed_date + timedelta(days=150)).isoformat()
        r_goat = self.c.post(
            "/health-events/add",
            data={
                "event_date": goat_breed_date.isoformat(),
                "event_type": "breeding",
                "herd_id": str(goat_herd_id),
                "animal_id": str(doe_id),
                "sire_animal_id": str(buck_id),
                "title": "Fall Kidding Cover",
                "next_url": f"/herds?herd_id={goat_herd_id}&tab=health",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_goat.status_code, 303)

        with get_db_connection() as conn:
            pig_ev = conn.execute(
                "SELECT id, gestation_days, due_date, completed FROM animal_health_events WHERE animal_id = ?",
                (sow_id,),
            ).fetchone()
            goat_ev = conn.execute(
                "SELECT id, gestation_days, due_date, completed FROM animal_health_events WHERE animal_id = ?",
                (doe_id,),
            ).fetchone()
        self.assertEqual(int(pig_ev["gestation_days"]), 114)
        self.assertEqual(pig_ev["due_date"], pig_due_expected)
        self.assertEqual(int(goat_ev["gestation_days"]), 150)
        self.assertEqual(goat_ev["due_date"], goat_due_expected)

        # Renders on /herds?herd_id=...&tab=health
        herd_html = self.c.get(f"/herds?herd_id={pig_herd_id}&tab=health")
        self.assertEqual(herd_html.status_code, 200)
        self.assertIn("Spring AI / Live Cover", herd_html.text)
        self.assertIn("Rosie", herd_html.text)
        self.assertIn("Barnaby", herd_html.text)
        self.assertIn(pig_due_expected, herd_html.text)

        # Appears on Today Radar and /calendar.ics
        radar_html = self.c.get("/")
        self.assertEqual(radar_html.status_code, 200)
        self.assertIn("Spring AI / Live Cover", radar_html.text)
        self.assertIn("Fall Kidding Cover", radar_html.text)
        self.assertIn(pig_due_expected, radar_html.text)

        ics_resp = self.c.get("/calendar.ics")
        self.assertEqual(ics_resp.status_code, 200)
        self.assertIn("BEGIN:VEVENT", ics_resp.text)
        self.assertIn("Spring AI / Live Cover", ics_resp.text)
        self.assertIn(pig_due_expected.replace("-", ""), ics_resp.text)
        self.assertIn("Fall Kidding Cover", ics_resp.text)
        self.assertIn(goat_due_expected.replace("-", ""), ics_resp.text)

        # Completing the event removes it from upcoming reminders on Radar & ICS
        r_done = self.c.post(
            f"/health-events/{int(pig_ev['id'])}/complete",
            data={"completed": "1", "next_url": "/"},
            follow_redirects=False,
        )
        self.assertEqual(r_done.status_code, 303)

        radar_after = self.c.get("/").text
        self.assertNotIn("Spring AI / Live Cover", radar_after)
        self.assertIn("Fall Kidding Cover", radar_after)

        ics_after = self.c.get("/calendar.ics").text
        self.assertNotIn("Spring AI / Live Cover", ics_after)
        self.assertIn("Fall Kidding Cover", ics_after)

    def test_layer_egg_withdrawal_blocks_pack_and_renders_banners(self):
        init_inventory_db()
        conn = get_inv_connection()
        try:
            s_cur = conn.execute(
                """
                INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,
                                  name, variant_name, sku_code, category, price_cents,
                                  currency, active, sell_mode, updated_at)
                VALUES (?, 'p-eggs-hw', '', 'Chicken Eggs (dz)', '', '', 'Eggs', 500,
                        'USD', 1, 'unit', '2026-01-01T00:00:00')
                """,
                (self.mid,),
            )
            egg_sku_id = int(s_cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        today = local_today()
        clear_date = (today + timedelta(days=10)).isoformat()

        # Configure linked SKU and log 36 loose chicken eggs
        self.c.post(
            "/eggs/settings",
            data={"ledger_sku_id": str(egg_sku_id)},
            follow_redirects=False,
        )
        self.c.post(
            "/eggs/log",
            data={
                "species": "chicken",
                "log_date": today.isoformat(),
                "total_collected": "36",
                "cracked_unusable": "0",
                "home_used": "0",
            },
            follow_redirects=False,
        )

        # Log layers medication with 10-day egg withdrawal
        r_med = self.c.post(
            "/health-events/add",
            data={
                "event_date": today.isoformat(),
                "event_type": "medication",
                "target_scope": "layers",
                "layer_species": "chicken",
                "title": "Corid Amprolium",
                "dosage": "9.5 mL/gal water",
                "egg_milk_withdrawal_days": "10",
                "next_url": "/eggs?species=chicken",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_med.status_code, 303)

        # Hold banner shows on /eggs and Today Radar
        eggs_html = self.c.get("/eggs?species=chicken")
        self.assertEqual(eggs_html.status_code, 200)
        self.assertIn("notice err", eggs_html.text)
        self.assertIn("Corid Amprolium", eggs_html.text)
        self.assertIn(clear_date, eggs_html.text)

        radar_html = self.c.get("/")
        self.assertEqual(radar_html.status_code, 200)
        self.assertIn("notice err", radar_html.text)
        self.assertIn("Corid Amprolium", radar_html.text)
        self.assertIn(clear_date, radar_html.text)

        # Packing retail cartons during hold window is blocked
        r_pack_blocked = self.c.post(
            "/eggs/pack",
            data={
                "species": "chicken",
                "pack_date": (today + timedelta(days=3)).isoformat(),
                "dozens_packed": "1",
                "sync_to_ledger": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_pack_blocked.status_code, 303)
        msg_blocked = unquote_plus(r_pack_blocked.headers["location"])
        self.assertIn("Error:", msg_blocked)
        self.assertIn(clear_date, msg_blocked)

        dash_blocked = compute_egg_dashboard(self.uid, species="chicken")
        self.assertEqual(dash_blocked["loose_eggs"], 36)
        self.assertEqual(dash_blocked["linked_sku"]["on_hand"], 0.0)

        # Packing with explicit override succeeds during hold
        r_pack_override = self.c.post(
            "/eggs/pack",
            data={
                "species": "chicken",
                "pack_date": (today + timedelta(days=3)).isoformat(),
                "dozens_packed": "1",
                "sync_to_ledger": "1",
                "override_withdrawal": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_pack_override.status_code, 303)
        self.assertNotIn("Error:", unquote_plus(r_pack_override.headers["location"]))

        dash_ov = compute_egg_dashboard(self.uid, species="chicken")
        self.assertEqual(dash_ov["loose_eggs"], 24)
        self.assertEqual(dash_ov["linked_sku"]["on_hand"], 1.0)

        # Packing ON clear date succeeds without override
        r_pack_clear = self.c.post(
            "/eggs/pack",
            data={
                "species": "chicken",
                "pack_date": clear_date,
                "dozens_packed": "1",
                "sync_to_ledger": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_pack_clear.status_code, 303)
        self.assertNotIn("Error:", unquote_plus(r_pack_clear.headers["location"]))

        dash_clear = compute_egg_dashboard(self.uid, species="chicken")
        self.assertEqual(dash_clear["loose_eggs"], 12)
        self.assertEqual(dash_clear["linked_sku"]["on_hand"], 2.0)

    def test_referential_cleanup_with_foreign_keys_enabled(self):
        from homestead.db.health import add_health_event

        bid = self._create_broiler_batch("Cleanup Batch")
        herd_id_1 = save_herd(self.uid, name="Herd One", species="pig", herd_type="breeding")
        dam_id = save_herd_animal(self.uid, herd_id_1, name="DamA", sex_role="Sow")
        sire_id = save_herd_animal(self.uid, herd_id_1, name="SireA", sex_role="Boar")
        herd_id_2 = save_herd(self.uid, name="Herd Two", species="goat", herd_type="dairy")
        other_dam_id = save_herd_animal(self.uid, herd_id_2, name="OtherDoe", sex_role="Doe")

        ev_batch = add_health_event(
            self.uid,
            event_date="2026-06-01",
            event_type="medication",
            batch_id=bid,
            title="Batch Med",
            meat_withdrawal_days=7,
        )
        ev_sire_ref = add_health_event(
            self.uid,
            event_date="2026-06-02",
            event_type="breeding",
            herd_id=herd_id_2,
            animal_id=other_dam_id,
            sire_animal_id=sire_id,
            title="Cross Sire Event",
        )
        ev_sire_own = add_health_event(
            self.uid,
            event_date="2026-06-03",
            event_type="vaccination",
            herd_id=herd_id_1,
            animal_id=sire_id,
            title="Sire Vax",
        )
        ev_herd1_only = add_health_event(
            self.uid,
            event_date="2026-06-04",
            event_type="deworming",
            herd_id=herd_id_1,
            title="Herd1 Wormer",
        )
        ev_herd2_only = add_health_event(
            self.uid,
            event_date="2026-06-05",
            event_type="hoof_dental",
            herd_id=herd_id_2,
            title="Herd2 Trim",
        )

        # Verify FK enforcement and clean deletion behavior
        with get_db_connection() as conn:
            conn.execute("PRAGMA foreign_keys = ON")

        delete_batch(bid)
        delete_herd_animal(self.uid, sire_id)
        delete_herd(self.uid, herd_id_1)

        with get_db_connection() as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            self.assertEqual(fk_issues, [])

            rows = {
                int(r["id"]): dict(r)
                for r in conn.execute(
                    "SELECT id, sire_animal_id, herd_id, animal_id, batch_id FROM animal_health_events"
                ).fetchall()
            }

        self.assertNotIn(ev_batch, rows)
        self.assertNotIn(ev_sire_own, rows)
        self.assertNotIn(ev_herd1_only, rows)
        self.assertIn(ev_sire_ref, rows)
        self.assertIsNone(rows[ev_sire_ref]["sire_animal_id"])
        self.assertIn(ev_herd2_only, rows)

    def test_rbac_staff_forbidden_on_health_event_mutations(self):
        bid = self._create_broiler_batch("RBAC Batch")
        r_ev = self.c.post(
            "/health-events/add",
            data={
                "event_date": local_today().isoformat(),
                "event_type": "vaccination",
                "target_scope": "batch",
                "batch_id": str(bid),
                "title": "Marek Booster",
                "next_url": f"/batches/{bid}",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_ev.status_code, 303)

        with get_db_connection() as conn:
            ev_id = int(
                conn.execute(
                    "SELECT id FROM animal_health_events WHERE title = 'Marek Booster'"
                ).fetchone()["id"]
            )

        # Invite/create staff member
        r_mem = self.c.post(
            "/settings/members",
            data={
                "username": "helper",
                "display_name": "Helper",
                "password": "secret",
                "role": "staff",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_mem.status_code, 303)

        c_staff = TestClient(app)
        r_login = c_staff.post(
            "/login",
            data={"username": "helper", "password": "secret"},
            follow_redirects=False,
        )
        self.assertEqual(r_login.status_code, 303)

        self.assertEqual(
            c_staff.post(
                "/health-events/add",
                data={
                    "event_date": local_today().isoformat(),
                    "event_type": "medication",
                    "target_scope": "batch",
                    "batch_id": str(bid),
                    "title": "Staff Attempt",
                },
                follow_redirects=False,
            ).status_code,
            403,
        )
        self.assertEqual(
            c_staff.post(
                f"/health-events/{ev_id}/complete",
                data={"completed": "1", "next_url": "/"},
                follow_redirects=False,
            ).status_code,
            403,
        )
        self.assertEqual(
            c_staff.post(
                f"/health-events/{ev_id}/delete",
                data={"next_url": "/"},
                follow_redirects=False,
            ).status_code,
            403,
        )

        # Owner can still delete cleanly; deleting missing returns 404
        self.assertEqual(
            self.c.post(
                f"/health-events/{ev_id}/delete",
                data={"next_url": f"/batches/{bid}"},
                follow_redirects=False,
            ).status_code,
            303,
        )
        self.assertEqual(
            self.c.post(
                f"/health-events/{ev_id}/delete",
                data={"next_url": "/"},
                follow_redirects=False,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.c.post(
                f"/health-events/{ev_id}/complete",
                data={"completed": "1", "next_url": "/"},
                follow_redirects=False,
            ).status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()
