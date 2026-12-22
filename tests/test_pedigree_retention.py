"""Tests for batch-to-herd promotion, pedigree trees, COI checks, and trait genetics."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta

from fastapi.testclient import TestClient

from app import app
from homestead.database import init_db
from homestead.db.batches import (
    add_batch_feed_log,
    add_batch_harvest,
    add_batch_loss,
    add_batch_sale,
    delete_batch,
    list_batches,
    save_batch,
)
from homestead.db.core import get_db_connection
from homestead.db.fiber import add_fiber_shearing, list_fiber_shearings
from homestead.db.herds import (
    delete_herd,
    delete_herd_animal,
    list_herd_animals,
    list_herds,
    promote_batch_animals_to_herd,
    save_herd,
    save_herd_animal,
    undo_retained_batch_animal,
)
from homestead.insights.pedigree import (
    build_pedigree_tree,
    check_common_ancestors,
    compute_genetics_scorecard,
    list_animal_offspring,
)
from homestead.scheduling import compute_batch_schedule, get_batch_status_badge
from shared.tz import local_today


class PedigreeAndRetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "farm.db")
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

    def tearDown(self):
        self.tmp.cleanup()

    def _get_batch(self, batch_id: int) -> dict:
        return next(b for b in list_batches(self.uid) if int(b["id"]) == int(batch_id))

    def _get_animal(self, animal_id: int) -> dict:
        return next(
            a
            for a in list_herd_animals(self.uid, include_inactive=True)
            if int(a["id"]) == int(animal_id)
        )

    def _create_pig_breeding_setup(self) -> tuple[int, int, int, int]:
        herd_id = save_herd(self.uid, name="Kune Breeder Herd", species="pig", herd_type="breeding")
        dam_id = save_herd_animal(
            self.uid, herd_id, name="Rosie", sex_role="Sow", birth_year=2023
        )
        sire_id = save_herd_animal(
            self.uid, herd_id, name="Barnaby", sex_role="Boar", birth_year=2022
        )
        batch_id = save_batch(
            {
                "name": "Winter 2026 Litter",
                "species": "kunekune pigs",
                "lifecycle_type": "mammal_breeding",
                "quantity": 8,
                "start_date": "2026-01-10",
                "days_to_birth": 0,
                "starter_weeks": 8,
                "grower_weeks": 20,
                "source_herd_id": herd_id,
                "dam_animal_id": dam_id,
                "sire_animal_id": sire_id,
                "sale_price_per_lb": 6.0,
                "processing_cost": 150.0,
                "expected_yield_lbs": 120.0,
            },
            user_id=self.uid,
        )
        return herd_id, dam_id, sire_id, batch_id

    def test_batch_to_herd_promotion_accounting_and_undo(self):
        herd_id, dam_id, sire_id, batch_id = self._create_pig_breeding_setup()
        add_batch_loss(batch_id, "2026-01-15", 1, "Weak runt")
        add_batch_sale(
            batch_id,
            "2026-03-01",
            "live sale",
            revenue=250.0,
            head_count=1,
            payment_method="cash",
        )

        # Promote 2 animals (1 breeding, 1 pet) into existing herd via web route
        r_prom = self.c.post(
            f"/batches/{batch_id}/promote-animals",
            data={
                "target_herd_id": str(herd_id),
                "retained_date": "2026-04-01",
                "animal_names": ["Daisy", "Piglet Pete"],
                "animal_sex_roles": ["Gilt", "Barrow"],
                "animal_purposes": ["breeding", "pet"],
                "animal_colors": ["Black/White", "Ginger"],
                "animal_notes": ["Keeper gilt", "Friendly pet"],
            },
            follow_redirects=False,
        )
        self.assertEqual(r_prom.status_code, 303)
        self.assertIn("Retained+2+animals", r_prom.headers["location"])

        # Promote 1 animal into a newly created inline companion herd
        r_new = self.c.post(
            f"/batches/{batch_id}/promote-animals",
            data={
                "target_herd_id": "__new__",
                "new_herd_name": "Barn Pets",
                "new_herd_type": "companion",
                "retained_date": "2026-04-02",
                "animal_names": ["Biscuit"],
                "animal_sex_roles": ["Barrow"],
                "animal_purposes": ["pet"],
            },
            follow_redirects=False,
        )
        self.assertEqual(r_new.status_code, 303)
        self.assertIn("Barn+Pets", r_new.headers["location"])

        herds = list_herds(self.uid, include_inactive=True)
        barn_pets = next(h for h in herds if h["name"] == "Barn Pets")
        self.assertEqual(barn_pets["herd_type"], "companion")
        self.assertEqual(barn_pets["species"], "pig")

        all_animals = list_herd_animals(self.uid, include_inactive=True)
        by_name = {a["name"]: a for a in all_animals}
        for name, expected_herd, expected_purpose, expected_date in (
            ("Daisy", herd_id, "breeding", "2026-04-01"),
            ("Piglet Pete", herd_id, "pet", "2026-04-01"),
            ("Biscuit", barn_pets["id"], "pet", "2026-04-02"),
        ):
            anm = by_name[name]
            self.assertEqual(anm["herd_id"], expected_herd)
            self.assertEqual(anm["dam_animal_id"], dam_id)
            self.assertEqual(anm["sire_animal_id"], sire_id)
            self.assertEqual(anm["source_batch_id"], batch_id)
            self.assertEqual(anm["birth_year"], 2026)
            self.assertEqual(anm["animal_purpose"], expected_purpose)
            self.assertEqual(anm["retained_date"], expected_date)

        sched = compute_batch_schedule(self._get_batch(batch_id))
        self.assertEqual(sched["surviving_quantity"], 7)
        self.assertEqual(sched["total_lost"], 1)
        self.assertEqual(sched["live_sold_head"], 1)
        self.assertEqual(sched["retained_head"], 3)
        self.assertEqual(sched["harvest_target_head"], 3)
        self.assertEqual(sched["on_farm_head"], 3)
        self.assertEqual(sched["actual_sales_revenue"], 250.0)

        # Promoting more than on_farm_head raises ValueError & web route shows Error:
        with self.assertRaises(ValueError):
            promote_batch_animals_to_herd(
                self.uid,
                batch_id,
                herd_id,
                [{"name": f"Extra {i}"} for i in range(4)],
            )
        r_over = self.c.post(
            f"/batches/{batch_id}/promote-animals",
            data={
                "target_herd_id": str(herd_id),
                "animal_names": ["Extra 1", "Extra 2", "Extra 3", "Extra 4"],
            },
            follow_redirects=False,
        )
        self.assertEqual(r_over.status_code, 303)
        self.assertIn("Error%3A", r_over.headers["location"])

        # Promoting from a planned future batch raises ValueError
        future_start = (local_today() + timedelta(days=30)).isoformat()
        future_bid = save_batch(
            {
                "name": "Future Litter",
                "species": "kunekune pigs",
                "quantity": 5,
                "start_date": future_start,
                "days_to_birth": 0,
            },
            user_id=self.uid,
        )
        with self.assertRaises(ValueError):
            promote_batch_animals_to_herd(
                self.uid, future_bid, herd_id, [{"name": "Too Early"}]
            )

        # Editing a promoted animal's notes via web route preserves source_batch_id and retained_date
        daisy = by_name["Daisy"]
        r_edit = self.c.post(
            f"/herds/{herd_id}/animals/save",
            data={
                "animal_id": str(daisy["id"]),
                "name": "Daisy",
                "sex_role": "Sow",
                "animal_purpose": "breeding",
                "color": "Black/White",
                "birth_year": "2026",
                "notes": "Updated keeper notes",
                "dam_animal_id": str(dam_id),
                "sire_animal_id": str(sire_id),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_edit.status_code, 303)
        daisy_after = self._get_animal(daisy["id"])
        self.assertEqual(daisy_after["notes"], "Updated keeper notes")
        self.assertEqual(daisy_after["source_batch_id"], batch_id)
        self.assertEqual(daisy_after["retained_date"], "2026-04-01")

        # Undo a promoted animal with no downstream records removes it and restores +1 on_farm_head
        pete = by_name["Piglet Pete"]
        r_undo = self.c.post(
            f"/batches/{batch_id}/retained-animals/{pete['id']}/undo",
            follow_redirects=False,
        )
        self.assertEqual(r_undo.status_code, 303)
        self.assertIn("restored+1+head", r_undo.headers["location"])
        remaining_ids = {a["id"] for a in list_herd_animals(self.uid, include_inactive=True)}
        self.assertNotIn(pete["id"], remaining_ids)
        sched_after_undo = compute_batch_schedule(self._get_batch(batch_id))
        self.assertEqual(sched_after_undo["retained_head"], 2)
        self.assertEqual(sched_after_undo["on_farm_head"], 4)

        # Undo a retained animal that HAS offspring detaches source_batch_id instead of deleting
        save_herd_animal(
            self.uid,
            herd_id,
            name="Daisy Junior",
            sex_role="Gilt",
            dam_animal_id=daisy["id"],
        )
        r_undo_child = self.c.post(
            f"/batches/{batch_id}/retained-animals/{daisy['id']}/undo",
            follow_redirects=False,
        )
        self.assertEqual(r_undo_child.status_code, 303)
        self.assertIn("Detached+Daisy", r_undo_child.headers["location"])
        daisy_detached = self._get_animal(daisy["id"])
        self.assertIsNone(daisy_detached["source_batch_id"])
        self.assertEqual(daisy_detached["retained_date"], "")

        # Undo a retained animal that HAS downstream shearing detaches source_batch_id instead of deleting
        alp_herd = save_herd(self.uid, name="Fiber Alpacas", species="alpaca", herd_type="fiber")
        alp_batch = save_batch(
            {
                "name": "Spring Cria Cohort",
                "species": "alpaca",
                "quantity": 2,
                "start_date": "2025-05-01",
                "days_to_birth": 0,
            },
            user_id=self.uid,
        )
        promo_alp = promote_batch_animals_to_herd(
            self.uid, alp_batch, alp_herd, [{"name": "Cloud", "animal_purpose": "fiber"}]
        )
        cloud_id = promo_alp["animal_ids"][0]
        add_fiber_shearing(
            self.uid,
            alp_herd,
            animal_id=cloud_id,
            shear_date="2026-05-10",
            fleece_color="White",
            fiber_grade="grade_2",
            total_lbs=6.2,
        )
        undo_res = undo_retained_batch_animal(self.uid, alp_batch, cloud_id)
        self.assertIsNotNone(undo_res)
        self.assertFalse(undo_res["deleted"])
        cloud_after = self._get_animal(cloud_id)
        self.assertIsNone(cloud_after["source_batch_id"])
        self.assertEqual(cloud_after["retained_date"], "")

    def test_retained_status_badges(self):
        herd_id = save_herd(self.uid, name="Badge Herd", species="pig", herd_type="breeding")
        # Retain all head with 0 harvests -> "🧬 Retained in Herd"
        b_ret = save_batch(
            {
                "name": "All Retained Litter",
                "species": "kunekune pigs",
                "quantity": 2,
                "start_date": "2026-02-01",
                "days_to_birth": 0,
            },
            user_id=self.uid,
        )
        promote_batch_animals_to_herd(
            self.uid,
            b_ret,
            herd_id,
            [{"name": "Keeper A"}, {"name": "Keeper B"}],
        )
        s_ret = compute_batch_schedule(self._get_batch(b_ret))
        self.assertEqual(s_ret["retained_head"], 2)
        self.assertEqual(s_ret["harvest_target_head"], 0)
        self.assertEqual(get_batch_status_badge(s_ret), "🧬 Retained in Herd")

        # Live sale + retained all remaining with 0 harvests -> "🐾 Sold / Retained"
        b_mix = save_batch(
            {
                "name": "Mixed Exit Litter",
                "species": "kunekune pigs",
                "quantity": 2,
                "start_date": "2026-02-05",
                "days_to_birth": 0,
            },
            user_id=self.uid,
        )
        add_batch_sale(b_mix, "2026-03-05", "live sale", revenue=180.0, head_count=1)
        promote_batch_animals_to_herd(
            self.uid, b_mix, herd_id, [{"name": "Keeper C"}]
        )
        s_mix = compute_batch_schedule(self._get_batch(b_mix))
        self.assertEqual(s_mix["live_sold_head"], 1)
        self.assertEqual(s_mix["retained_head"], 1)
        self.assertEqual(s_mix["harvest_target_head"], 0)
        self.assertEqual(get_batch_status_badge(s_mix), "🐾 Sold / Retained")

    def test_referential_cleanup_with_foreign_keys_on(self):
        herd_a = save_herd(self.uid, name="Herd A", species="pig", herd_type="breeding")
        herd_b = save_herd(self.uid, name="Herd B", species="pig", herd_type="breeding")
        dam_a = save_herd_animal(self.uid, herd_a, name="Dam A", sex_role="Sow")
        sire_a = save_herd_animal(self.uid, herd_a, name="Sire A", sex_role="Boar")
        child_b = save_herd_animal(
            self.uid,
            herd_b,
            name="Child B",
            sex_role="Gilt",
            dam_animal_id=dam_a,
            sire_animal_id=sire_a,
        )
        batch_id = save_batch(
            {
                "name": "Litter From A",
                "species": "kunekune pigs",
                "quantity": 4,
                "start_date": "2026-01-10",
                "days_to_birth": 0,
                "source_herd_id": herd_a,
                "dam_animal_id": dam_a,
                "sire_animal_id": sire_a,
            },
            user_id=self.uid,
        )
        promo = promote_batch_animals_to_herd(
            self.uid, batch_id, herd_b, [{"name": "Promoted B", "animal_purpose": "breeding"}]
        )
        promo_id = promo["animal_ids"][0]

        with get_db_connection() as conn:
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            self.assertEqual(fk, 1)

        # 1. Deleting a parent animal nulls dam_animal_id on child animal and batch
        self.assertTrue(delete_herd_animal(self.uid, dam_a))
        self.assertIsNone(self._get_animal(child_b)["dam_animal_id"])
        self.assertEqual(self._get_animal(child_b)["sire_animal_id"], sire_a)
        self.assertIsNone(self._get_batch(batch_id)["dam_animal_id"])
        self.assertEqual(self._get_batch(batch_id)["sire_animal_id"], sire_a)

        # 2. Deleting source batch nulls source_batch_id on promoted animal without deleting it
        delete_batch(batch_id)
        kept = self._get_animal(promo_id)
        self.assertIsNone(kept["source_batch_id"])
        self.assertEqual(kept["name"], "Promoted B")

        # 3. Deleting Herd A clears cross-herd sire pointer on Child B cleanly
        batch2 = save_batch(
            {
                "name": "Second Litter From A",
                "species": "kunekune pigs",
                "quantity": 3,
                "start_date": "2026-02-10",
                "days_to_birth": 0,
                "source_herd_id": herd_a,
                "sire_animal_id": sire_a,
            },
            user_id=self.uid,
        )
        self.assertTrue(delete_herd(self.uid, herd_a))
        self.assertIsNone(self._get_animal(child_b)["sire_animal_id"])
        b2 = self._get_batch(batch2)
        self.assertIsNone(b2["source_herd_id"])
        self.assertIsNone(b2["sire_animal_id"])

    def test_pedigree_tree_cycle_guard_and_coi_check(self):
        herd_id = save_herd(self.uid, name="Alpine Fiber Herd", species="alpaca", herd_type="fiber")

        # 3-generation tree with external great-grandparent
        ggd = save_herd_animal(
            self.uid,
            herd_id,
            name="Founder Dam",
            sex_role="Female",
            color="White",
            fiber_grade="grade_1",
            dam_external_name="External Matriarch",
            sire_external_name="External Patriarch",
        )
        ggs = save_herd_animal(
            self.uid,
            herd_id,
            name="Founder Sire",
            sex_role="Male",
            color="Light Fawn",
            fiber_grade="grade_2",
        )
        gm = save_herd_animal(
            self.uid,
            herd_id,
            name="Grandma",
            sex_role="Female",
            dam_animal_id=ggd,
            sire_animal_id=ggs,
        )
        gs = save_herd_animal(self.uid, herd_id, name="Grandpa", sex_role="Male")
        dam = save_herd_animal(
            self.uid,
            herd_id,
            name="Mother",
            sex_role="Female",
            fleece_factors=["suri"],
            fiber_grade="grade_1",
            color="White",
            dam_animal_id=gm,
            sire_animal_id=gs,
        )
        sire = save_herd_animal(
            self.uid,
            herd_id,
            name="Father",
            sex_role="Male",
            fiber_grade="grade_2",
            color="Medium Fawn",
        )
        subject = save_herd_animal(
            self.uid,
            herd_id,
            name="Cria Subject",
            sex_role="Female",
            dam_animal_id=dam,
            sire_animal_id=sire,
            birth_year=2026,
        )

        # Cycle guards: self-parent, dam == sire, 2-step cycle, 3-step cycle
        with self.assertRaises(ValueError):
            save_herd_animal(self.uid, herd_id, animal_id=dam, name="Mother", dam_animal_id=dam)
        with self.assertRaises(ValueError):
            save_herd_animal(
                self.uid,
                herd_id,
                animal_id=subject,
                name="Cria Subject",
                dam_animal_id=dam,
                sire_animal_id=dam,
            )
        # 2-step cycle: dam -> subject -> dam
        with self.assertRaises(ValueError):
            save_herd_animal(
                self.uid, herd_id, animal_id=dam, name="Mother", dam_animal_id=subject
            )
        # 3-step cycle: gm -> dam -> subject -> gm
        with self.assertRaises(ValueError):
            save_herd_animal(
                self.uid, herd_id, animal_id=gm, name="Grandma", dam_animal_id=subject
            )

        # Pedigree tree with max_depth=3 builds 4 generation columns
        all_animals = list_herd_animals(self.uid, include_inactive=True)
        herds_by_id = {h["id"]: h for h in list_herds(self.uid, include_inactive=True)}
        tree = build_pedigree_tree(all_animals, subject, herds_by_id=herds_by_id, max_depth=3)
        self.assertIsNotNone(tree)
        self.assertEqual(len(tree["generations"]), 4)
        self.assertEqual([n["name"] for n in tree["generations"][0]], ["Cria Subject"])
        self.assertEqual(tree["generations"][1][0]["name"], "Mother")
        self.assertEqual(tree["generations"][1][1]["name"], "Father")
        self.assertEqual(tree["generations"][2][0]["name"], "Grandma")
        self.assertEqual(tree["generations"][3][0]["name"], "Founder Dam")
        # External great-grandparent sits on Founder Dam (depth 3); build from Grandma to verify external node in gen 2
        gm_tree = build_pedigree_tree(all_animals, gm, herds_by_id=herds_by_id, max_depth=3)
        self.assertEqual(len(gm_tree["generations"]), 4)
        ext_names = {n["name"] for n in gm_tree["generations"][2] if n["kind"] == "external"}
        self.assertEqual(ext_names, {"External Matriarch", "External Patriarch"})

        off = list_animal_offspring(all_animals, [], dam, herds_by_id=herds_by_id)
        self.assertEqual([o["name"] for o in off["named_offspring"]], ["Cria Subject"])

        # Relationships & COI checks
        # 1. Parent x Offspring (25.0%)
        po = check_common_ancestors(all_animals, subject, sire)
        self.assertTrue(po["valid"])
        self.assertEqual(po["coi_pct"], 25.0)
        self.assertEqual(po["relationship"], "Parent × Offspring")
        self.assertEqual(po["risk"], "high")

        # 2. Full Siblings (25.0%)
        full_sib = save_herd_animal(
            self.uid, herd_id, name="Full Brother", sex_role="Male", dam_animal_id=dam, sire_animal_id=sire
        )
        # 3. Half Siblings (12.5%)
        other_dam = save_herd_animal(self.uid, herd_id, name="Other Dam", sex_role="Female")
        half_sib = save_herd_animal(
            self.uid,
            herd_id,
            name="Half Brother",
            sex_role="Male",
            dam_animal_id=other_dam,
            sire_animal_id=sire,
        )
        # 4. First Cousins (6.25%)
        uncle = save_herd_animal(
            self.uid, herd_id, name="Uncle", sex_role="Male", dam_animal_id=ggd, sire_animal_id=ggs
        )
        aunt_ext = save_herd_animal(self.uid, herd_id, name="Unrelated Aunt", sex_role="Female")
        cousin = save_herd_animal(
            self.uid,
            herd_id,
            name="Cousin",
            sex_role="Female",
            dam_animal_id=aunt_ext,
            sire_animal_id=uncle,
        )
        # 5. Unrelated (0.0%) + Suri x Huacaya warning
        unrelated_sire = save_herd_animal(
            self.uid, herd_id, name="Outsider", sex_role="Male", fiber_grade="grade_2"
        )

        all_animals = list_herd_animals(self.uid, include_inactive=True)
        fs_res = check_common_ancestors(all_animals, subject, full_sib)
        self.assertEqual(fs_res["coi_pct"], 25.0)
        self.assertEqual(fs_res["relationship"], "Full Siblings")

        hs_res = check_common_ancestors(all_animals, subject, half_sib)
        self.assertEqual(hs_res["coi_pct"], 12.5)
        self.assertEqual(hs_res["relationship"], "Half Siblings")

        fc_res = check_common_ancestors(all_animals, dam, cousin)
        self.assertEqual(fc_res["coi_pct"], 6.25)
        self.assertEqual(fc_res["relationship"], "First Cousins")
        self.assertEqual(fc_res["risk"], "moderate")

        un_res = check_common_ancestors(all_animals, dam, unrelated_sire)
        self.assertEqual(un_res["coi_pct"], 0.0)
        self.assertEqual(un_res["risk"], "clear")
        self.assertTrue(
            any("Suri" in note and "Huacaya" in note for note in un_res["fiber_notes"])
        )

    def test_genetics_scorecard_web_routes_and_rbac(self):
        # Meat herd + complete & historic_incomplete litters
        pig_herd, dam_id, sire_id, complete_bid = self._create_pig_breeding_setup()
        add_batch_loss(complete_bid, "2026-01-20", 2, "Overlay")  # 6/8 = 75.0% survival
        add_batch_harvest(complete_bid, "2026-07-01", 4, 480.0, 400.0)  # 120.0 lb/head
        add_batch_feed_log(complete_bid, "2026-04-01", "grower", 20, 1440.0, 400.0)  # FCR = 1440/480 = 3.0
        add_batch_sale(complete_bid, "2026-07-05", "sale", weight_lbs=400.0, revenue=2400.0)
        promote_batch_animals_to_herd(
            self.uid, complete_bid, pig_herd, [{"name": "Kept Gilt", "animal_purpose": "breeding"}]
        )

        # Historic incomplete litter should be excluded from averages
        inc_bid = save_batch(
            {
                "name": "Old 2024 Litter",
                "species": "kunekune pigs",
                "lifecycle_type": "mammal_breeding",
                "quantity": 10,
                "start_date": "2024-01-10",
                "days_to_birth": 0,
                "source_herd_id": pig_herd,
                "dam_animal_id": dam_id,
                "sire_animal_id": sire_id,
                "historic_incomplete": True,
            },
            user_id=self.uid,
        )
        add_batch_harvest(inc_bid, "2024-07-01", 1, 50.0, 100.0)

        # Fiber herd + parent vs offspring shearings
        alp_herd = save_herd(self.uid, name="Meadow Alpacas", species="alpaca", herd_type="fiber")
        alp_dam = save_herd_animal(
            self.uid,
            alp_herd,
            name="Luna",
            sex_role="Female",
            color="White",
            fiber_grade="grade_2",
            fleece_factors=["suri"],
        )
        alp_sire = save_herd_animal(
            self.uid,
            alp_herd,
            name="Orion",
            sex_role="Male",
            color="Dark Fawn",
            fiber_grade="grade_3",
        )
        alp_kid = save_herd_animal(
            self.uid,
            alp_herd,
            name="Nova",
            sex_role="Female",
            color="Light Fawn",
            fiber_grade="grade_1",
            dam_animal_id=alp_dam,
            sire_animal_id=alp_sire,
        )
        add_fiber_shearing(
            self.uid,
            alp_herd,
            animal_id=alp_dam,
            shear_date="2025-05-01",
            prime_lbs=4.5,
            seconds_lbs=1.5,
            fiber_grade="grade_2",
        )
        add_fiber_shearing(
            self.uid,
            alp_herd,
            animal_id=alp_kid,
            shear_date="2026-05-01",
            prime_lbs=6.0,
            seconds_lbs=1.5,
            fiber_grade="grade_1",
        )

        # Compute genetics scorecard directly
        all_animals = list_herd_animals(self.uid, include_inactive=True)
        herds = list_herds(self.uid, include_inactive=True)
        schedules = [compute_batch_schedule(b) for b in list_batches(self.uid)]
        shearings = list_fiber_shearings(self.uid)
        sc = compute_genetics_scorecard(all_animals, herds, schedules, shearings)

        bl_by_id = {r["animal_id"]: r for r in sc["bloodlines"]}
        rosie = bl_by_id[dam_id]
        self.assertEqual(rosie["litters_count"], 2)
        self.assertEqual(rosie["survival_pct"], 75.0)
        self.assertEqual(rosie["avg_dressed_lbs"], 120.0)
        self.assertEqual(rosie["avg_fcr"], 3.0)
        self.assertEqual(rosie["retained_offspring_count"], 1)

        pig_pair = next(
            p for p in sc["pairings"] if p["dam_id"] == dam_id and p["sire_id"] == sire_id
        )
        self.assertEqual(pig_pair["survival_pct"], 75.0)
        self.assertEqual(pig_pair["avg_dressed_lbs"], 120.0)
        self.assertEqual(pig_pair["avg_fcr"], 3.0)

        luna = bl_by_id[alp_dam]
        self.assertEqual(luna["own_avg_clip_lbs"], 6.0)
        self.assertEqual(luna["offspring_avg_clip_lbs"], 7.5)
        self.assertEqual(luna["clip_delta_vs_parent"], 1.5)
        self.assertIn("Grade 1", luna["offspring_grades_summary"])

        # Web route: GET /herds?herd_id=...&tab=pedigree&focus_animal=...&pair_dam=...&pair_sire=...
        r_ped = self.c.get(
            f"/herds?herd_id={alp_herd}&tab=pedigree&focus_animal={alp_kid}&pair_dam={alp_dam}&pair_sire={alp_sire}"
        )
        self.assertEqual(r_ped.status_code, 200)
        self.assertIn("Luna", r_ped.text)
        self.assertIn("Orion", r_ped.text)
        self.assertIn("Suri", r_ped.text)
        self.assertIn("Huacaya", r_ped.text)
        self.assertIn("7.5", r_ped.text)

        # Inbreeding warning rendered on pedigree tab for parent x offspring
        r_inb = self.c.get(
            f"/herds?herd_id={alp_herd}&tab=pedigree&focus_animal={alp_kid}&pair_dam={alp_kid}&pair_sire={alp_sire}"
        )
        self.assertEqual(r_inb.status_code, 200)
        self.assertIn("High inbreeding risk", r_inb.text)
        self.assertIn("Parent × Offspring", r_inb.text)

        # Web route: GET /batches/{id} shows promoted animal pill & Keep as Named Animal button
        r_batch = self.c.get(f"/batches/{complete_bid}")
        self.assertEqual(r_batch.status_code, 200)
        self.assertIn("Kept Gilt", r_batch.text)
        self.assertIn("Keep as Named Animal", r_batch.text)

        # Web route: GET /financials?tab=insights&year=all&sub=herds shows Tree ↗ and retained count
        r_fin = self.c.get("/financials?tab=insights&year=all&sub=herds")
        self.assertEqual(r_fin.status_code, 200)
        self.assertIn("Tree ↗", r_fin.text)
        self.assertIn("1 retained", r_fin.text)

        # RBAC: staff role receives 403 on promote-animals and undo
        self.c.post(
            "/settings/members",
            data={
                "username": "helper",
                "display_name": "Helper",
                "password": "secret",
                "role": "staff",
            },
            follow_redirects=False,
        )
        c_staff = TestClient(app)
        c_staff.post(
            "/login",
            data={"username": "helper", "password": "secret"},
            follow_redirects=False,
        )
        kept_gilt = next(a for a in all_animals if a["name"] == "Kept Gilt")
        self.assertEqual(
            c_staff.post(
                f"/batches/{complete_bid}/promote-animals",
                data={
                    "target_herd_id": str(pig_herd),
                    "animal_names": ["Blocked Pig"],
                },
                follow_redirects=False,
            ).status_code,
            403,
        )
        self.assertEqual(
            c_staff.post(
                f"/batches/{complete_bid}/retained-animals/{kept_gilt['id']}/undo",
                follow_redirects=False,
            ).status_code,
            403,
        )


if __name__ == "__main__":
    unittest.main()
