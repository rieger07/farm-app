import csv
import io
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from app import app
from homestead.bulk_import import generate_receipt_csv_template, parse_receipt_csv
from homestead.database import init_db
from homestead.db.batches import list_batches
from homestead.db.core import get_db_connection
from homestead.insights.feed import collect_all_feed_records, compute_feed_insights
from homestead.receipt_allocation import apply_delivery_fee_to_lines, expand_receipt_lines
from homestead.receipt_ocr import normalize_parsed_receipt
from shared.tz import local_today_iso


class ReceiptDeliveryFeeUnitTest(unittest.TestCase):
    def test_prorate_delivery_fee_by_subtotal_exact_cents(self):
        lines = [
            {"kind": "layer_feed", "amount": 100.0, "bags": 4, "feed_lbs": 200},
            {"kind": "general", "category": "Supplies & Equipment", "amount": 50.0},
            {"kind": "general", "category": "Other", "amount": 50.0},
        ]
        out = apply_delivery_fee_to_lines(lines, delivery_fee=10.0)
        self.assertEqual([ln["delivery_fee"] for ln in out], [5.0, 2.5, 2.5])
        self.assertEqual([ln["amount"] for ln in out], [105.0, 52.5, 52.5])
        self.assertEqual(round(sum(ln["delivery_fee"] for ln in out), 2), 10.0)
        self.assertEqual(round(sum(ln["amount"] for ln in out), 2), 210.0)

    def test_prorate_delivery_fee_mixed_purchase_and_refund(self):
        lines = [
            {"kind": "layer_feed", "amount": 80.0, "bags": 4, "feed_lbs": 200},
            {"kind": "general", "category": "Supplies & Equipment", "amount": 20.0},
            {"kind": "layer_feed", "amount": -20.0, "bags": -1, "feed_lbs": -50},
        ]
        out = apply_delivery_fee_to_lines(lines, delivery_fee=15.0)
        # Positive delivery fee applies only to positive purchase lines (80/100 and 20/100)
        self.assertEqual(out[0]["delivery_fee"], 12.0)
        self.assertEqual(out[0]["amount"], 92.0)
        self.assertEqual(out[1]["delivery_fee"], 3.0)
        self.assertEqual(out[1]["amount"], 23.0)
        self.assertEqual(out[2]["delivery_fee"], 0.0)
        self.assertEqual(out[2]["amount"], -20.0)

    def test_prorate_negative_delivery_fee_on_standalone_refund(self):
        lines = [
            {"kind": "layer_feed", "amount": -60.0, "bags": -3, "feed_lbs": -150},
            {"kind": "general", "category": "Supplies & Equipment", "amount": -40.0},
        ]
        out = apply_delivery_fee_to_lines(lines, delivery_fee=-10.0)
        self.assertEqual([ln["delivery_fee"] for ln in out], [-6.0, -4.0])
        self.assertEqual([ln["amount"] for ln in out], [-66.0, -44.0])

    def test_expand_receipt_lines_applies_delivery_fee(self):
        expanded = expand_receipt_lines(
            [
                {
                    "kind": "layer_feed",
                    "feed_type": "layer",
                    "bags": 5,
                    "feed_lbs": 250,
                    "amount": 100.0,
                    "notes": "Layer pellets",
                },
                {
                    "kind": "general",
                    "category": "Supplies & Equipment",
                    "amount": 100.0,
                    "notes": "Bedding",
                },
            ],
            owned_batch_ids=set(),
            delivery_fee=25.0,
        )
        self.assertEqual(len(expanded), 2)
        self.assertEqual(expanded[0]["delivery_fee"], 12.5)
        self.assertEqual(expanded[0]["amount"], 112.5)
        self.assertEqual(expanded[1]["delivery_fee"], 12.5)
        self.assertEqual(expanded[1]["amount"], 112.5)

    def test_ocr_normalize_extracts_delivery_fee(self):
        parsed = normalize_parsed_receipt(
            {
                "date": "2026-05-01",
                "vendor": "Chewy",
                "receipt_total": 124.99,
                "tax_charged": 0.0,
                "delivery_fee": 24.99,
                "mixed_use_warning": False,
                "splits": [
                    {
                        "split_type": "laying_flock_feed",
                        "amount": 100.0,
                        "notes": "Layer feed",
                        "feed_type": "layer",
                        "bags": 5,
                        "total_weight_lb": 250,
                    }
                ],
            }
        )
        self.assertEqual(parsed["delivery_fee"], 24.99)
        self.assertEqual(parsed["receipt_total"], 124.99)
        self.assertEqual(parsed["splits"][0]["amount"], 100.0)


class ReceiptDeliveryFeeIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "farm.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        init_db()
        self.c = TestClient(app)
        r = self.c.post(
            "/register",
            data={
                "display_name": "Farmer",
                "username": "farmer",
                "password": "secret",
            },
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        with get_db_connection() as conn:
            self.user_id = int(
                conn.execute("SELECT id FROM users WHERE username = 'farmer'").fetchone()["id"]
            )

    def tearDown(self):
        self.tmp.cleanup()

    def test_receipt_save_edit_roundtrip_tax_books_and_insights(self):
        today = local_today_iso()

        # 1. Save a split receipt from Vendor A: 5 bags (250 lb) Layer Feed @ $100 subtotal + $100 supplies + $50 delivery
        #    Prorated 50/50 -> Layer Feed landed = $125 ($0.50/lb, $25 delivery), Supplies landed = $125 ($25 delivery)
        #    Wait: let's make Layer Feed $100 subtotal + $50 delivery (single feed line) = $150 landed ($0.60/lb, $0.40/lb base)
        lines_a = [
            {
                "kind": "layer_feed",
                "feed_type": "layer",
                "species_tags": ["all"],
                "bags": 5,
                "feed_lbs": 250,
                "amount": 100.0,
                "notes": "Delivered pellets",
            }
        ]
        r_a = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": today,
                "vendor": "Delivery Vendor A",
                "delivery_fee": "50.00",
                "lines_json": json.dumps(lines_a),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_a.status_code, 303)

        # 2. Save a pickup receipt from Vendor B: 5 bags (250 lb) Layer Feed @ $125 subtotal + $0 delivery ($0.50/lb)
        lines_b = [
            {
                "kind": "layer_feed",
                "feed_type": "layer",
                "species_tags": ["all"],
                "bags": 5,
                "feed_lbs": 250,
                "amount": 125.0,
                "notes": "Pickup pellets",
            }
        ]
        r_b = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": today,
                "vendor": "Local Pickup B",
                "delivery_fee": "0",
                "lines_json": json.dumps(lines_b),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_b.status_code, 303)

        # 3. Verify Feed Insights: Delivered (All-In) vs Base Shelf Price
        all_feed = collect_all_feed_records(self.user_id, bag_weight=50)
        delivered = compute_feed_insights(
            self.user_id,
            year=int(today[:4]),
            all_feed=all_feed,
            bag_weight=50,
            include_delivery=True,
        )
        self.assertEqual(delivered["feed_kpis"]["total_feed_spend"], 275.0)
        self.assertEqual(delivered["feed_kpis"]["total_delivery_spend"], 50.0)
        self.assertEqual(delivered["feed_kpis"]["delivery_entry_count"], 1)
        mat_deliv = delivered["vendor_type_matrix_species"][0]
        # In Delivered mode, Local Pickup B ($0.50/lb) beats Delivery Vendor A ($0.60/lb)
        self.assertEqual(mat_deliv["best_vendor"], "Local Pickup B")
        self.assertAlmostEqual(mat_deliv["best_per_lb"], 0.50, places=3)
        vendor_a_row = next(v for v in mat_deliv["vendors"] if v["vendor"] == "Delivery Vendor A")
        self.assertEqual(vendor_a_row["delivery_spend"], 50.0)
        self.assertAlmostEqual(vendor_a_row["avg_per_lb"], 0.60, places=3)

        shelf = compute_feed_insights(
            self.user_id,
            year=int(today[:4]),
            all_feed=all_feed,
            bag_weight=50,
            include_delivery=False,
        )
        self.assertEqual(shelf["feed_kpis"]["total_feed_spend"], 225.0)
        self.assertEqual(shelf["feed_kpis"]["total_delivery_spend"], 50.0)
        mat_shelf = shelf["vendor_type_matrix_species"][0]
        # In Base Shelf Price mode, Delivery Vendor A ($0.40/lb) looks cheaper than Local Pickup B ($0.50/lb)
        self.assertEqual(mat_shelf["best_vendor"], "Delivery Vendor A")
        self.assertAlmostEqual(mat_shelf["best_per_lb"], 0.40, places=3)
        # Preset calibrations always use landed (delivered) cost ($275 / 500 lb * 50 = $27.50/bag)
        self.assertEqual(delivered["preset_calibrations"], shelf["preset_calibrations"])

        # 4. Verify Insights HTML renders toggle and delivery fee notes
        ins_html = self.c.get(f"/financials?tab=insights&sub=feed&year={today[:4]}").text
        self.assertIn("Delivered (All-In)", ins_html)
        self.assertIn("Base Shelf Price", ins_html)
        self.assertIn("incl. $50.00 delivery", ins_html)

        shelf_html = self.c.get(f"/financials?tab=insights&sub=feed&year={today[:4]}&delivery=0").text
        self.assertIn("Excluding <b>$50.00</b> in delivery fees", shelf_html)

        # 5. Verify Tax Books HTML & Schedule F CSV export
        tax_html = self.c.get(f"/financials?tab=taxes&year={today[:4]}").text
        self.assertIn("incl. $50.00 delivery", tax_html)

        csv_resp = self.c.get(f"/financials/expenses.csv?year={today[:4]}")
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        self.assertIn("Delivery Fee ($)", rows[0])
        a_csv = next(r for r in rows if r["Vendor"] == "Delivery Vendor A")
        self.assertEqual(a_csv["Amount ($)"], "150.00")
        self.assertEqual(a_csv["Delivery Fee ($)"], "50.00")

        # 6. Verify Edit round-trip: load entry for edit -> base subtotal $100, delivery_fee $50 -> update to $20 delivery
        with get_db_connection() as conn:
            row_a = conn.execute(
                "SELECT id, cost_total, delivery_fee FROM layer_feed_logs WHERE vendor = 'Delivery Vendor A'"
            ).fetchone()
        self.assertEqual(row_a["cost_total"], 150.0)
        self.assertEqual(row_a["delivery_fee"], 50.0)

        edit_resp = self.c.get(
            f"/api/receipts/entry?source_key=layer_feed&entry_id={row_a['id']}"
        )
        self.assertEqual(edit_resp.status_code, 200)
        edit_data = edit_resp.json()
        self.assertEqual(edit_data["delivery_fee"], 50.0)
        self.assertEqual(edit_data["total_amount"], 150.0)
        self.assertEqual(edit_data["lines"][0]["amount"], 100.0)

        # Re-save with updated delivery_fee = 20.00 (base subtotal stays 100.00 -> landed = 120.00)
        r_upd = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": today,
                "vendor": "Delivery Vendor A",
                "delivery_fee": "20.00",
                "edit_mode": "single",
                "orig_source_key": "layer_feed",
                "orig_entry_id": str(row_a["id"]),
                "lines_json": json.dumps(edit_data["lines"]),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_upd.status_code, 303)
        with get_db_connection() as conn:
            row_a_upd = conn.execute(
                "SELECT cost_total, delivery_fee FROM layer_feed_logs WHERE vendor = 'Delivery Vendor A'"
            ).fetchone()
        self.assertEqual(row_a_upd["cost_total"], 120.0)
        self.assertEqual(row_a_upd["delivery_fee"], 20.0)

    def test_bulk_api_and_csv_import_with_delivery_fee(self):
        today = local_today_iso()
        # Bulk API /api/receipts/save
        resp = self.c.post(
            "/api/receipts/save",
            data={
                "receipt_date": today,
                "vendor": "Bulk Mill",
                "delivery_fee": "30.00",
                "lines_json": json.dumps(
                    [
                        {
                            "kind": "layer_feed",
                            "feed_type": "layer",
                            "bags": 4,
                            "feed_lbs": 200,
                            "amount": 80.0,
                            "notes": "Bulk bags",
                        }
                    ]
                ),
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["total_amount"], 110.0)

        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT cost_total, delivery_fee FROM layer_feed_logs WHERE vendor = 'Bulk Mill'"
            ).fetchone()
        self.assertEqual(row["cost_total"], 110.0)
        self.assertEqual(row["delivery_fee"], 30.0)

        # CSV template & parser
        tmpl = generate_receipt_csv_template()
        self.assertIn("delivery_fee", tmpl.splitlines()[0])
        csv_text = (
            "date,vendor,kind,category,batch_or_herd,feed_type,quantity,unit,weight_lbs,amount,delivery_fee,notes,receipt_url\n"
            f"{today},CSV Mill,layer_feed,,all,layer,2,bags,100,40.00,10.00,Delivered mash,\n"
        )
        preview = parse_receipt_csv(
            csv_text.encode("utf-8"),
            batches=list_batches(user_id=self.user_id),
            herds=[],
            bag_weight=50,
            existing_user_id=self.user_id,
        )
        self.assertEqual(preview["valid_count"], 1)
        row0 = preview["rows"][0]
        self.assertEqual(row0["amount"], 40.0)
        self.assertEqual(row0["delivery_fee"], 10.0)
        self.assertEqual(row0["landed_amount"], 50.0)

    def test_delivery_fee_backfill_split_and_same_day_preview_and_apply(self):
        from homestead.delivery_backfill import (
            find_delivery_fee_backfill_candidates,
        )

        today = local_today_iso()

        # 1. Historical split receipt: $100 Layer Feed + $100 Supplies + $30 Delivery Fee line
        split_lines = [
            {
                "kind": "layer_feed",
                "feed_type": "layer",
                "species_tags": ["all"],
                "bags": 4,
                "feed_lbs": 200,
                "amount": 100.0,
                "notes": "Layer mash",
            },
            {
                "kind": "general",
                "category": "Supplies & Equipment",
                "amount": 100.0,
                "notes": "Pine shavings",
            },
            {
                "kind": "general",
                "category": "Other",
                "amount": 30.0,
                "notes": "Delivery fee",
            },
        ]
        r1 = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": today,
                "vendor": "Historic Feed Mill",
                "lines_json": json.dumps(split_lines),
            },
            follow_redirects=False,
        )
        self.assertEqual(r1.status_code, 303)

        # 2. Historical ungrouped same-day + same-vendor pair: $80 Layer Feed + separate $20 Shipping fee
        r2a = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": "2024-06-15",
                "vendor": "Online Feed Co",
                "lines_json": json.dumps(
                    [
                        {
                            "kind": "layer_feed",
                            "feed_type": "layer",
                            "bags": 4,
                            "feed_lbs": 200,
                            "amount": 80.0,
                            "notes": "Organic pellets",
                        }
                    ]
                ),
            },
            follow_redirects=False,
        )
        self.assertEqual(r2a.status_code, 303)
        r2b = self.c.post(
            "/expenses/receipt",
            data={
                "receipt_date": "2024-06-15",
                "vendor": "Online Feed Co",
                "lines_json": json.dumps(
                    [
                        {
                            "kind": "general",
                            "category": "Other",
                            "amount": 20.0,
                            "notes": "Shipping & handling",
                        }
                    ]
                ),
            },
            follow_redirects=False,
        )
        self.assertEqual(r2b.status_code, 303)

        # Preview page renders both candidates
        page = self.c.get("/financials/delivery-backfill")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Historic Feed Mill", page.text)
        self.assertIn("Online Feed Co", page.text)
        self.assertIn("Split receipt", page.text)
        self.assertIn("Same date &amp; vendor", page.text)

        cands = find_delivery_fee_backfill_candidates(self.user_id)
        self.assertEqual(len(cands), 2)
        keys = [c["candidate_key"] for c in cands]

        # Apply both candidates via POST
        apply_resp = self.c.post(
            "/financials/delivery-backfill",
            data={"selected_keys": keys},
            follow_redirects=False,
        )
        self.assertEqual(apply_resp.status_code, 303)
        self.assertIn("/financials?tab=insights&sub=feed", apply_resp.headers["location"])

        # Verify split receipt was prorated 50/50 ($15 each) and delivery expense line deleted
        with get_db_connection() as conn:
            lf1 = conn.execute(
                "SELECT cost_total, delivery_fee FROM layer_feed_logs WHERE vendor = 'Historic Feed Mill'"
            ).fetchone()
            fe1 = conn.execute(
                "SELECT amount, delivery_fee, notes FROM farm_expenses WHERE vendor = 'Historic Feed Mill'"
            ).fetchall()
            lf2 = conn.execute(
                "SELECT cost_total, delivery_fee FROM layer_feed_logs WHERE vendor = 'Online Feed Co'"
            ).fetchone()
            fe2 = conn.execute(
                "SELECT id FROM farm_expenses WHERE vendor = 'Online Feed Co'"
            ).fetchall()

        self.assertEqual(lf1["cost_total"], 115.0)
        self.assertEqual(lf1["delivery_fee"], 15.0)
        self.assertEqual(len(fe1), 1)
        self.assertEqual(fe1[0]["amount"], 115.0)
        self.assertEqual(fe1[0]["delivery_fee"], 15.0)

        self.assertEqual(lf2["cost_total"], 100.0)
        self.assertEqual(lf2["delivery_fee"], 20.0)
        self.assertEqual(len(fe2), 0)

        # Re-running preview finds zero remaining candidates
        self.assertEqual(find_delivery_fee_backfill_candidates(self.user_id), [])


if __name__ == "__main__":
    unittest.main()
