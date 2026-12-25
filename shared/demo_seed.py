"""Deterministic, date-relative demo dataset for Homestead Planner and Iron Ledger."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import json
import random
import secrets
import sqlite3
import uuid

from shared.auth import hash_password
from shared.tz import local_today

DEMO_USERNAME = "demo"
DEMO_MANAGER_USERNAME = "demo_mgr"
DEMO_MERCHANT_NAME = "Meadowbrook Heritage Farm (Demo)"
DEMO_PICKING_SLUG = "demo-cornish-spring"
DEMO_RESERVE_SLUG = "demo-turkeys-fall"
DEMO_SHOP_SLUG = "demo-meadowbrook-stand"
_DEMO_SHOP_LISTED_KEYS = frozenset(
    {
        "eggs_chicken",
        "eggs_duck",
        "pork_chops",
        "pork_sausage",
        "honey_jar",
        "alpaca_yarn",
    }
)

_DEFAULT_PRESETS: tuple[tuple[str, str, int, int, float, int, float, float, float, float, float, float, float], ...] = (
    ("chicken eggs", "poultry_incubation", 21, 3, 3.0, 5, 12.0, 24.0, 22.0, 2.50, 5.00, 4.5, 6.50),
    ("chicken chicks", "direct_arrival", 0, 3, 3.0, 5, 12.0, 24.0, 22.0, 4.00, 5.00, 4.5, 6.50),
    ("turkey chicks", "direct_arrival", 0, 6, 12.0, 12, 63.0, 28.0, 24.0, 12.00, 15.00, 16.0, 7.50),
    ("kunekune pigs", "mammal_breeding", 116, 8, 50.0, 44, 600.0, 26.0, 20.0, 250.00, 350.00, 120.0, 9.00),
)


def _iso_dt(d: date, hr: int = 12, mn: int = 0) -> str:
    return datetime.combine(d, time(hr, mn, 0)).isoformat(timespec="seconds")


def seed_demo_database(
    conn: sqlite3.Connection, *, today: date | None = None
) -> dict[str, object]:
    """Populate a freshly migrated SQLite connection with Meadowbrook Heritage Farm demo data."""
    ref = today or local_today()
    now_utc = datetime.utcnow().isoformat(timespec="seconds")
    rng = random.Random(42)

    def _d(delta_days: int) -> str:
        return (ref + timedelta(days=delta_days)).isoformat()

    # 1. Users, Workspace & Subscription
    pw_hash, pw_salt = hash_password(secrets.token_urlsafe(24))
    demo_uid = int(
        conn.execute(
            "INSERT INTO users (username, display_name, password_hash, password_salt, is_admin, created_at)"
            " VALUES (?, ?, ?, ?, 0, ?)",
            (DEMO_USERNAME, "Hannah (Demo)", pw_hash, pw_salt, now_utc),
        ).lastrowid
    )
    mgr_hash, mgr_salt = hash_password(secrets.token_urlsafe(24))
    mgr_uid = int(
        conn.execute(
            "INSERT INTO users (username, display_name, password_hash, password_salt, is_admin, created_at)"
            " VALUES (?, ?, ?, ?, 0, ?)",
            (DEMO_MANAGER_USERNAME, "Caleb (Demo)", mgr_hash, mgr_salt, now_utc),
        ).lastrowid
    )
    mid = int(
        conn.execute(
            """
            INSERT INTO merchants (
                name, venmo_handle, paypal_handle, cogs_enabled,
                shop_slug, shop_enabled, shop_porch_enabled, shop_market_hold_enabled,
                shop_pickup_instructions, shop_market_label, created_at
            ) VALUES (
                ?, 'MeadowbrookFarmDemo', 'MeadowbrookFarmDemo', 1,
                ?, 1, 1, 1,
                'Self-serve insulated cooler on the covered farm stand porch (open daily 8 AM - 7 PM).',
                'Saturday Riverfront Farmers Market',
                ?
            )
            """,
            (DEMO_MERCHANT_NAME, DEMO_SHOP_SLUG, now_utc),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO merchant_members (merchant_id, user_id, role, created_at) VALUES (?, ?, 'owner', ?)",
        (mid, demo_uid, now_utc),
    )
    conn.execute(
        "INSERT INTO merchant_members (merchant_id, user_id, role, created_at) VALUES (?, ?, 'manager', ?)",
        (mid, mgr_uid, now_utc),
    )
    conn.execute(
        "INSERT INTO merchant_subscriptions (merchant_id, plan_key, status, updated_at)"
        " VALUES (?, 'lifetime', 'comp', ?)",
        (mid, now_utc),
    )
    for sk, sv in (
        ("demo_seeded_at", now_utc),
        ("bag_weight", "50"),
        ("public_registration", "0"),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (sk, sv),
        )
    for uk, uv in (
        ("farm_name", DEMO_MERCHANT_NAME),
        ("bag_weight", "50"),
        ("layer_enabled_species", "chicken,duck"),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
            (demo_uid, uk, uv),
        )

    # 2. Species Presets
    for row in _DEFAULT_PRESETS:
        (
            sp,
            lc,
            days_b,
            st_wks,
            st_lbs,
            gr_wks,
            gr_lbs,
            st_bag,
            gr_bag,
            ucost,
            pcost,
            eyield,
            sprice,
        ) = row
        conn.execute(
            """
            INSERT INTO species_presets (
                user_id, species, lifecycle_type, days_to_birth,
                starter_weeks, starter_feed_lbs, grower_weeks, grower_feed_lbs,
                starter_bag_price, grower_bag_price, unit_cost, processing_cost,
                expected_yield_lbs, sale_price_per_lb, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                demo_uid,
                sp,
                lc,
                days_b,
                st_wks,
                st_lbs,
                gr_wks,
                gr_lbs,
                st_bag,
                gr_bag,
                ucost,
                pcost,
                eyield,
                sprice,
                now_utc,
            ),
        )

    # 3. Customers
    cust_ids: dict[str, int] = {}
    for cname, phone, email, pref, notes in (
        ("Elena Alvarez", "555-0101", "elena.alvarez@example.com", "sms", "Prefers 4.5-5 lb broilers"),
        ("Marcus Vance", "555-0102", "marcus.vance@example.com", "email", "Regular egg & honey buyer"),
        ("Priya Nair", "555-0103", "priya.nair@example.com", "sms", "Thanksgiving & pork shares"),
        ("Derek Lindholm", "555-0104", "derek.lindholm@example.com", "sms", "Saturday morning pickup"),
        ("Tessa Kowalski", "555-0105", "tessa.kowalski@example.com", "email", "Half hog repeat customer"),
        ("Devon Brooks", "555-0106", "devon.brooks@example.com", "sms", "Farm stand supporter"),
    ):
        cust_ids[cname] = int(
            conn.execute(
                "INSERT INTO customers (user_id, name, phone, email, preferred_contact, notes, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (demo_uid, cname, phone, email, pref, notes, now_utc),
            ).lastrowid
        )

    # 4. Iron Ledger SKUs & Venues
    sku_specs = [
        ("eggs_chicken", "Pasture-Raised Chicken Eggs", "Dozen", "MB-EGG-12", "Eggs", 700, 320, 10.0, "unit", 24),
        ("eggs_duck", "Pasture-Raised Duck Eggs", "Half Dozen", "MB-DUCK-6", "Eggs", 600, 275, 8.0, "unit", 14),
        ("chicken_whole", "Whole Pasture Chicken", "Per lb", "MB-CHK-LB", "Poultry", 550, 310, 8.0, "lb_stock_unit", 18),
        ("pork_chops", "Kunekune Pork Chops", "1 lb pack", "MB-PK-CHOP", "Pork", 1200, 640, 6.0, "unit", 16),
        ("pork_sausage", "Kunekune Breakfast Sausage", "1 lb chub", "MB-PK-SAUS", "Pork", 1050, 520, 6.0, "unit", 15),
        ("honey_jar", "Raw Wildflower Honey", "16 oz Jar", "MB-HNY-16", "Pantry", 1400, 580, 8.0, "unit", 3),
        ("alpaca_yarn", "Alpaca Fingering Yarn", "Fawn · 200 yd Skein", "MB-ALP-FAWN", "Fiber", 2800, 1150, 4.0, "unit", 12),
        ("market_tote", "Canvas Market Tote", "Meadowbrook Logo", "MB-TOTE", "Merch", 1500, 650, 5.0, "unit", 20),
    ]
    sku_map: dict[str, tuple[int, int, str, int]] = {}
    for key, name, variant, code, cat, price_c, cost_c, thresh, sell_mode, target_stock in sku_specs:
        sid = int(
            conn.execute(
                """
                INSERT INTO skus (
                    merchant_id, zettle_product_uuid, zettle_variant_uuid,
                    name, variant_name, sku_code, category, price_cents, zettle_cost_cents,
                    active, low_stock_threshold, show_in_quick_sale, listed_on_shop,
                    sell_mode, item_type, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?, 'product', ?)
                """,
                (
                    mid,
                    f"demo-prod-{code}",
                    f"demo-var-{code}",
                    name,
                    variant,
                    code,
                    cat,
                    price_c,
                    cost_c,
                    thresh,
                    1 if key in _DEMO_SHOP_LISTED_KEYS else 0,
                    sell_mode,
                    now_utc,
                ),
            ).lastrowid
        )
        sku_map[key] = (sid, price_c, f"{name} · {variant}", target_stock)

    mp_market = int(
        conn.execute(
            "INSERT INTO marketplaces (merchant_id, name, location, booth_fee_cents, travel_cost_cents, active, show_on_site, public_schedule, created_at)"
            " VALUES (?, 'Riverfront Farmers Market', 'Downtown Pavilion', 4500, 1800, 1, 1, 'Saturdays, 8:00 AM - 1:00 PM (May - Oct)', ?)",
            (mid, now_utc),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO marketplaces (merchant_id, name, location, booth_fee_cents, travel_cost_cents, active, show_on_site, public_schedule, created_at)"
        " VALUES (?, 'Meadowbrook Farm Stand', 'On-Farm Self-Serve', 0, 0, 1, 0, '', ?)",
        (mid, now_utc),
    )

    demo_highlights = [
        "Pasture-Raised Eggs",
        "Woodland Kunekune Pork",
        "Raw Wildflower Honey",
        "Small-Batch Alpaca Yarn",
    ]
    demo_faq = [
        {
            "q": "How does porch pickup work?",
            "a": "Reserve items online through our Farm Stand link. We pack your order into the insulated porch cooler and send pickup confirmation.",
        },
        {
            "q": "Do you use antibiotics or synthetic sprays?",
            "a": "No. Our flocks and herds graze rotated pastures year-round and our apiary and hay fields are managed without synthetic sprays.",
        },
        {
            "q": "When is the Riverfront Farmers Market open?",
            "a": "Find us at the Downtown Pavilion every Saturday from 8:00 AM to 1:00 PM, May through October.",
        },
    ]
    conn.execute(
        """
        INSERT INTO merchant_sites (
            merchant_id, site_enabled, theme_key, display_name, tagline,
            about_title, about_body, highlights_json, announcement_text, announcement_url,
            show_shop_preview, show_markets, farm_address, farm_hours, maps_url,
            contact_email, contact_phone, contact_form_enabled,
            social_instagram, social_facebook, faq_json, updated_at
        ) VALUES (?, 1, 'meadow', 'Meadowbrook Heritage Farm',
                  'Pasture-raised eggs, woodland pork, raw honey, and small-batch fiber.',
                  'About Our Farm', ?, ?,
                  'Spring broiler pre-orders and Saturday market holds are now open!', '',
                  1, 1,
                  '418 Meadowbrook Lane, Greenfield, OH 45123',
                  'Porch Farm Stand: Daily 8:00 AM - 7:00 PM',
                  '',
                  'hello@meadowbrook-demo.example', '555-0199', 1,
                  '', '', ?, ?)
        ON CONFLICT(merchant_id) DO UPDATE SET
            site_enabled = excluded.site_enabled,
            theme_key = excluded.theme_key,
            display_name = excluded.display_name,
            tagline = excluded.tagline,
            about_title = excluded.about_title,
            about_body = excluded.about_body,
            highlights_json = excluded.highlights_json,
            announcement_text = excluded.announcement_text,
            announcement_url = excluded.announcement_url,
            show_shop_preview = excluded.show_shop_preview,
            show_markets = excluded.show_markets,
            farm_address = excluded.farm_address,
            farm_hours = excluded.farm_hours,
            maps_url = excluded.maps_url,
            contact_email = excluded.contact_email,
            contact_phone = excluded.contact_phone,
            contact_form_enabled = excluded.contact_form_enabled,
            social_instagram = excluded.social_instagram,
            social_facebook = excluded.social_facebook,
            faq_json = excluded.faq_json,
            updated_at = excluded.updated_at
        """,
        (
            mid,
            "Meadowbrook Heritage Farm is a family-run pasture farm focused on soil health, "
            "heritage breeds, and transparent direct-to-neighbor food.\n\n"
            "Every morning our heritage hens and Khaki Campbell ducks forage on fresh grass, "
            "our Kunekune pigs rotate through oak woodlots, and our fiber flock produces soft "
            "natural-color yarn milled in small runs. Stop by our porch cooler or visit us "
            "Saturday mornings at the Riverfront Farmers Market.",
            json.dumps(demo_highlights),
            json.dumps(demo_faq),
            now_utc,
        ),
    )

    # 5. Perennial Herds & Fiber (Pigs & Alpacas)
    kune_herd_id = int(
        conn.execute(
            "INSERT INTO herds (user_id, name, species, herd_type, head_count, active, notes, created_at)"
            " VALUES (?, 'Kune Breeders', 'pig', 'breeding', 3, 1, 'Pasture Kunekune breeding trio', ?)",
            (demo_uid, now_utc),
        ).lastrowid
    )
    penelope_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, notes, created_at)"
            " VALUES (?, ?, 'Penelope', 'Sow', 'Black & White', ?, 1, 'Lead farrowing sow', ?)",
            (kune_herd_id, demo_uid, ref.year - 3, now_utc),
        ).lastrowid
    )
    hazel_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, notes, created_at)"
            " VALUES (?, ?, 'Hazel', 'Sow', 'Ginger', ?, 1, 'Second sow', ?)",
            (kune_herd_id, demo_uid, ref.year - 2, now_utc),
        ).lastrowid
    )
    wilbur_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, notes, created_at)"
            " VALUES (?, ?, 'Wilbur', 'Boar', 'Ginger & Black', ?, 1, 'Herd sire', ?)",
            (kune_herd_id, demo_uid, ref.year - 4, now_utc),
        ).lastrowid
    )
    for delta, cat, qty, unit, w_lbs, cost, vendor in (
        (-280, "grain", 4, "bags", 200.0, 88.00, "Runnings Farm Supply"),
        (-210, "hay", 8, "bales", 400.0, 68.00, "Valley Feed Mill"),
        (-135, "grain", 4, "bags", 200.0, 86.00, "Valley Feed Mill"),
        (-60, "hay", 8, "bales", 400.0, 72.00, "Valley Feed Mill"),
        (-14, "grain", 4, "bags", 200.0, 90.00, "Runnings Farm Supply"),
    ):
        conn.execute(
            "INSERT INTO herd_feed_logs (user_id, herd_id, feed_date, feed_category, quantity, unit, weight_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (demo_uid, kune_herd_id, _d(delta), cat, qty, unit, w_lbs, cost, vendor, now_utc),
        )

    alpaca_herd_id = int(
        conn.execute(
            "INSERT INTO herds (user_id, name, species, herd_type, head_count, active, notes, created_at)"
            " VALUES (?, 'Meadowbrook Alpacas', 'alpaca', 'fiber', 3, 1, 'Fine fleece fiber herd & yarn clip', ?)",
            (demo_uid, now_utc),
        ).lastrowid
    )
    luna_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, fiber_grade, fleece_factors, notes, created_at)"
            " VALUES (?, ?, 'Luna', 'Female', 'White', ?, 1, 'grade_1', 'suri', 'Bright suri luster', ?)",
            (alpaca_herd_id, demo_uid, ref.year - 4, now_utc),
        ).lastrowid
    )
    cinn_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, fiber_grade, fleece_factors, notes, created_at)"
            " VALUES (?, ?, 'Cinnamon', 'Female', 'Medium Fawn', ?, 1, 'grade_2', '', 'Consistent prime blanket', ?)",
            (alpaca_herd_id, demo_uid, ref.year - 5, now_utc),
        ).lastrowid
    )
    clover_id = int(
        conn.execute(
            "INSERT INTO herd_animals (herd_id, user_id, name, sex_role, color, birth_year, active, fiber_grade, fleece_factors, notes, created_at)"
            " VALUES (?, ?, 'Clover', 'Gelding', 'Dark Brown', ?, 1, 'grade_3', '', 'Guard & fiber companion', ?)",
            (alpaca_herd_id, demo_uid, ref.year - 6, now_utc),
        ).lastrowid
    )
    for delta, cat, qty, unit, w_lbs, cost, vendor in (
        (-260, "hay", 10, "bales", 450.0, 85.00, "Valley Feed Mill"),
        (-150, "supplement", 1, "bags", 40.0, 32.00, "Runnings Farm Supply"),
        (-45, "hay", 10, "bales", 450.0, 90.00, "Valley Feed Mill"),
    ):
        conn.execute(
            "INSERT INTO herd_feed_logs (user_id, herd_id, feed_date, feed_category, quantity, unit, weight_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (demo_uid, alpaca_herd_id, _d(delta), cat, qty, unit, w_lbs, cost, vendor, now_utc),
        )

    shear_cur_ids: list[tuple[int, float]] = []
    for aid, sdate, col, prime, sec, fee, grade, factors in (
        (luna_id, _d(-390), "White", 4.4, 1.2, 45.0, "grade_1", "suri"),
        (cinn_id, _d(-390), "Medium Fawn", 4.6, 1.4, 45.0, "grade_1", ""),
        (clover_id, _d(-390), "Dark Brown", 4.0, 1.8, 45.0, "grade_2", ""),
        (luna_id, _d(-32), "White", 4.2, 1.3, 45.0, "grade_1", "suri"),
        (cinn_id, _d(-32), "Medium Fawn", 4.8, 1.2, 45.0, "grade_2", ""),
        (clover_id, _d(-32), "Dark Brown", 3.9, 1.6, 45.0, "grade_3", ""),
    ):
        sh_id = int(
            conn.execute(
                """
                INSERT INTO fiber_shearings (
                    user_id, herd_id, animal_id, shear_date, fleece_color,
                    prime_lbs, seconds_lbs, total_lbs, shearing_fee,
                    fiber_grade, fleece_factors, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    demo_uid,
                    alpaca_herd_id,
                    aid,
                    sdate,
                    col,
                    prime,
                    sec,
                    round(prime + sec, 2),
                    fee,
                    grade,
                    factors,
                    now_utc,
                ),
            ).lastrowid
        )
        if sdate == _d(-32):
            shear_cur_ids.append((sh_id, prime))

    lot_id = int(
        conn.execute(
            """
            INSERT INTO fiber_mill_lots (
                user_id, herd_id, lot_name, mill_name, color_group, status,
                sent_date, received_date, shipping_out_cost, milling_fee,
                shipping_back_cost, other_handling_fee, include_in_tax_books, notes, created_at
            ) VALUES (?, ?, 'Spring Blend Skein Run', 'Green Mountain Spinnery', 'Fawn / Natural', 'received', ?, ?, 24.0, 180.0, 26.0, 0.0, 1, '200 yd fingering weight', ?)
            """,
            (demo_uid, alpaca_herd_id, _d(-28), _d(-10), now_utc),
        ).lastrowid
    )
    for sh_id, raw_used in shear_cur_ids[:2]:
        conn.execute(
            "INSERT INTO fiber_mill_lot_inputs (lot_id, shearing_id, raw_lbs_used) VALUES (?, ?, ?)",
            (lot_id, sh_id, raw_used),
        )
    yarn_sku_id = sku_map["alpaca_yarn"][0]
    yarn_ledger_id = int(
        conn.execute(
            "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, note, created_by, created_at)"
            " VALUES (?, ?, 14, 'restock', 'From Mill Lot: Spring Blend Skein Run', ?, ?)",
            (mid, yarn_sku_id, demo_uid, _iso_dt(ref + timedelta(days=-10), 14, 0)),
        ).lastrowid
    )
    conn.execute(
        """
        INSERT INTO fiber_lot_outputs (
            user_id, lot_id, product_type, product_name, unit, quantity,
            finished_weight_oz, ledger_sku_id, ledger_entry_id, notes, created_at
        ) VALUES (?, ?, 'yarn_skein', 'Alpaca Fingering Yarn (Fawn)', 'skeins', 14.0, 56.0, ?, ?, 'Linked to Iron Ledger SKU', ?)
        """,
        (demo_uid, lot_id, yarn_sku_id, yarn_ledger_id, now_utc),
    )

    # 6. Batches: Active, Pre-Order, Herd-Linked, Planned, Archived Complete & Partial Historic
    b_cornish_id = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                actual_feed_lbs, actual_feed_cost, picking_enabled, picking_slug,
                max_birds_per_customer, preorder_enabled, deposit_per_bird,
                picking_preorder_only, pickup_date, pickup_window, pickup_location,
                active, notes, created_at, sale_unit
            ) VALUES (?, 'Spring Cornish Cross #1', 'chicken chicks', 'direct_arrival', 40, ?, ?, 0, 8, 600.0, 3, 120.0, 5, 480.0, 24.0, 22.0, 4.0, 5.0, 4.8, 6.50, 550.0, 255.0, 1, ?, 8, 0, 0.0, 0, ?, '9:00 AM - 1:00 PM', 'Meadowbrook Farm Stand', 1, 'First spring pasture tractor batch', ?, 'whole')
            """,
            (demo_uid, _d(-36), _d(-36), DEMO_PICKING_SLUG, _d(2), now_utc),
        ).lastrowid
    )
    for ldate, lcnt, lreason in ((_d(-33), 1, "Shipping stress"), (_d(-18), 1, "Leg weakness")):
        conn.execute(
            "INSERT INTO batch_losses (batch_id, loss_date, count, reason, created_at) VALUES (?, ?, ?, ?, ?)",
            (b_cornish_id, ldate, lcnt, lreason, now_utc),
        )
    for fdate, ftype, bags, lbs, cost, vendor, notes in (
        (_d(-35), "starter", 3, 150.0, 72.00, "Runnings Farm Supply", "Chick starter 22%"),
        (_d(-22), "grower", 4, 200.0, 86.00, "Valley Feed Mill", "Broiler grower"),
        (_d(-14), "grower", 1, 50.0, 36.50, "Tractor Supply", "Emergency quick bag"),
        (_d(-9), "grower", 3, 150.0, 60.50, "Valley Feed Mill", "Bulk finisher run"),
    ):
        conn.execute(
            "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, notes, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (b_cornish_id, fdate, ftype, bags, lbs, cost, vendor, notes, now_utc),
        )

    elena_id = cust_ids["Elena Alvarez"]
    derek_id = cust_ids["Derek Lindholm"]
    marcus_id = cust_ids["Marcus Vance"]
    priya_id = cust_ids["Priya Nair"]
    tessa_id = cust_ids["Tessa Kowalski"]
    devon_id = cust_ids["Devon Brooks"]

    cornish_harvest_specs = [
        (4.6, elena_id, "paid", "picked_up", 29.90, "venmo", _iso_dt(ref + timedelta(days=-4), 10, 15)),
        (4.9, elena_id, "paid", "picked_up", 31.85, "venmo", _iso_dt(ref + timedelta(days=-4), 10, 15)),
        (5.1, derek_id, "paid", "picked_up", 33.15, "cash", _iso_dt(ref + timedelta(days=-3), 11, 20)),
        (4.8, derek_id, "paid", "picked_up", 31.20, "cash", _iso_dt(ref + timedelta(days=-3), 11, 20)),
        (5.2, marcus_id, "paid", "picked_up", 33.80, "paypal", _iso_dt(ref + timedelta(days=-2), 14, 5)),
        (4.7, priya_id, "unpaid", "assigned", None, "", ""),
        (5.0, priya_id, "unpaid", "assigned", None, "", ""),
        (4.5, devon_id, "unpaid", "assigned", None, "", ""),
        (4.8, None, "unpaid", "unassigned", None, "", ""),
        (5.3, None, "unpaid", "unassigned", None, "", ""),
        (4.6, None, "unpaid", "unassigned", None, "", ""),
        (5.1, None, "unpaid", "unassigned", None, "", ""),
    ]
    for dlbs, cid, pstat, pkstat, act_price, pmethod, paid_at in cornish_harvest_specs:
        conn.execute(
            """
            INSERT INTO batch_harvests (
                batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                customer_id, for_sale, payment_status, pickup_status, actual_sale_price,
                payment_method, paid_at, created_at
            ) VALUES (?, ?, 1, ?, 5.0, ?, 1, ?, ?, ?, ?, ?, ?)
            """,
            (
                b_cornish_id,
                _d(-6),
                dlbs,
                cid,
                pstat,
                pkstat,
                act_price,
                pmethod,
                paid_at,
                now_utc,
            ),
        )

    b_turkeys_id = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                preorder_enabled, picking_slug, preorder_cap, deposit_per_bird,
                preorder_notes, active, notes, created_at, sale_unit
            ) VALUES (?, 'Pasture Turkeys', 'turkey chicks', 'direct_arrival', 20, ?, ?, 0, 18, 1500.0, 6, 240.0, 12, 1260.0, 28.0, 24.0, 12.0, 15.0, 16.5, 7.50, 1, ?, 16, 25.0, 'Reserve early for holiday pickup.', 1, 'Broad-breasted bronze on clover pasture', ?, 'whole')
            """,
            (demo_uid, _d(-18), _d(-18), DEMO_RESERVE_SLUG, now_utc),
        ).lastrowid
    )
    for fdate, ftype, bags, lbs, cost, vendor in (
        (_d(-18), "starter", 3, 150.0, 82.50, "Runnings Farm Supply"),
        (_d(-5), "grower", 2, 100.0, 48.00, "Valley Feed Mill"),
    ):
        conn.execute(
            "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (b_turkeys_id, fdate, ftype, bags, lbs, cost, vendor, now_utc),
        )
    for cid, qty, st, dep_paid, dep_stat in (
        (elena_id, 2, "reserved", 50.0, "paid"),
        (priya_id, 2, "reserved", 50.0, "paid"),
        (derek_id, 2, "reserved", 50.0, "paid"),
        (devon_id, 2, "waitlist", 0.0, "unpaid"),
    ):
        conn.execute(
            """
            INSERT INTO batch_preorders (
                batch_id, user_id, customer_id, quantity, status, deposit_per_bird,
                deposit_paid, deposit_status, created_at
            ) VALUES (?, ?, ?, ?, ?, 25.0, ?, ?, ?)
            """,
            (b_turkeys_id, demo_uid, cid, qty, st, dep_paid, dep_stat, now_utc),
        )

    b_kune_spring = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                active, notes, created_at, sale_unit, customer_pays_butcher,
                butcher_name, source_herd_id, dam_animal_id, sire_animal_id
            ) VALUES (?, 'Kune Litter — Spring', 'kunekune pigs', 'mammal_breeding', 7, ?, ?, 0, 52, 4550.0, 8, 350.0, 44, 4200.0, 26.0, 20.0, 45.0, 350.0, 125.0, 9.0, 1, 'Spring litter from Penelope & Wilbur', ?, 'shares', 1, 'Valley Custom Meats', ?, ?, ?)
            """,
            (demo_uid, _d(-45), _d(-45), now_utc, kune_herd_id, penelope_id, wilbur_id),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, created_at)"
        " VALUES (?, ?, 'starter', 4, 200.0, 98.00, 'Valley Feed Mill', ?)",
        (b_kune_spring, _d(-30), now_utc),
    )
    conn.execute(
        "INSERT INTO batch_preorders (batch_id, user_id, customer_id, quantity, status, deposit_per_bird, deposit_paid, deposit_status, share_fraction, share_label, created_at)"
        " VALUES (?, ?, ?, 1, 'reserved', 100.0, 100.0, 'paid', 0.5, 'half', ?)",
        (b_kune_spring, demo_uid, tessa_id, now_utc),
    )

    conn.execute(
        """
        INSERT INTO batches (
            user_id, name, species, lifecycle_type, quantity, start_date, end_date,
            days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
            grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
            unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
            active, notes, created_at, sale_unit
        ) VALUES (?, 'Late Summer Broilers', 'chicken chicks', 'direct_arrival', 35, ?, ?, 0, 8, 525.0, 3, 105.0, 5, 420.0, 24.0, 22.0, 4.0, 5.0, 4.5, 6.50, 1, 'Planned late-summer pasture run', ?, 'whole')
        """,
        (demo_uid, _d(12), _d(12), now_utc),
    )

    # Batch 5: Archived Complete Kune Litter (linked to Kune Breeders, Penelope & Wilbur)
    b_kune_fall = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                actual_feed_lbs, actual_feed_cost, active, notes, created_at,
                sale_unit, customer_pays_butcher, butcher_name,
                source_herd_id, dam_animal_id, sire_animal_id
            ) VALUES (?, 'Kune Breeders Litter — Last Fall', 'kunekune pigs', 'direct_arrival', 8, ?, ?, 0, 52, 5200.0, 8, 400.0, 44, 4800.0, 26.0, 20.0, 40.0, 150.0, 125.0, 5.00, 1400.0, 560.0, 0, 'Farrowed cleanly on pasture; 1 sold live as pet', ?, 'shares', 1, 'Valley Custom Meats', ?, ?, ?)
            """,
            (demo_uid, _d(-290), _d(-290), now_utc, kune_herd_id, penelope_id, wilbur_id),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO batch_losses (batch_id, loss_date, count, reason, created_at) VALUES (?, ?, 1, 'Runt failure to thrive', ?)",
        (b_kune_fall, _d(-282), now_utc),
    )
    for delta, bags, lbs, cost, vendor in (
        (-260, 8, 400.0, 168.00, "Valley Feed Mill"),
        (-160, 10, 500.0, 195.00, "Valley Feed Mill"),
        (-80, 10, 500.0, 197.00, "Runnings Farm Supply"),
    ):
        conn.execute(
            "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, 'grower', ?, ?, ?, ?, ?)",
            (b_kune_fall, _d(delta), bags, lbs, cost, vendor, now_utc),
        )
    conn.execute(
        "INSERT INTO batch_sales (batch_id, entry_date, allocation_type, weight_lbs, revenue, payment_method, head_count, customer_id, notes, created_at)"
        " VALUES (?, ?, 'Live Sale', 0.0, 300.0, 'cash', 1, ?, 'Sold live as homestead pet', ?)",
        (b_kune_fall, _d(-210), marcus_id, now_utc),
    )
    for idx, (wt, cid, pm, paid_delta, split_halves) in enumerate(
        (
            (126.0, tessa_id, "venmo", -24, False),
            (122.0, priya_id, "cash", -24, False),
            (130.0, elena_id, "venmo", -23, True),
            (124.0, derek_id, "cash", -22, False),
            (123.0, devon_id, "cash", -22, False),
        ),
        start=1,
    ):
        hid_pig = int(
            conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, payment_status, pickup_status, actual_sale_price,
                    payment_method, paid_at, animal_label, weight_basis, created_at
                ) VALUES (?, ?, 1, ?, 0.0, ?, 1, 'paid', 'picked_up', ?, ?, ?, ?, 'hanging', ?)
                """,
                (
                    b_kune_fall,
                    _d(-30),
                    wt,
                    cid,
                    round(wt * 4.5, 2),
                    pm,
                    _d(paid_delta),
                    f"Hog #{idx}",
                    now_utc,
                ),
            ).lastrowid
        )
        if split_halves:
            for slot, buyer in (("half_a", elena_id), ("half_b", tessa_id)):
                conn.execute(
                    """
                    INSERT INTO harvest_shares (
                        harvest_id, batch_id, share_slot, share_fraction, share_weight_lbs,
                        customer_id, for_sale, actual_sale_price, payment_status,
                        payment_method, paid_at, pickup_status, created_at
                    ) VALUES (?, ?, ?, 0.5, ?, ?, 1, ?, 'paid', 'venmo', ?, 'picked_up', ?)
                    """,
                    (hid_pig, b_kune_fall, slot, round(wt * 0.5, 1), buyer, round(wt * 2.25, 2), _d(paid_delta), now_utc),
                )
        else:
            conn.execute(
                """
                INSERT INTO harvest_shares (
                    harvest_id, batch_id, share_slot, share_fraction, share_weight_lbs,
                    customer_id, for_sale, actual_sale_price, payment_status,
                    payment_method, paid_at, pickup_status, created_at
                ) VALUES (?, ?, 'whole', 1.0, ?, ?, 1, ?, 'paid', ?, ?, 'picked_up', ?)
                """,
                (hid_pig, b_kune_fall, wt, cid, round(wt * 4.5, 2), pm, _d(paid_delta), now_utc),
            )

    # Batch 6: Archived Complete Cornish Batch (powers FCR, Price Recommender, Freezer)
    b_cornish_old = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                actual_feed_lbs, actual_feed_cost, active, notes, created_at, sale_unit
            ) VALUES (?, 'Cornish Cross — Last Autumn', 'chicken chicks', 'direct_arrival', 35, ?, ?, 0, 8, 525.0, 3, 105.0, 5, 420.0, 24.0, 22.0, 4.0, 5.0, 4.9, 6.50, 500.0, 224.0, 0, 'Clean autumn batch benchmark', ?, 'whole')
            """,
            (demo_uid, _d(-160), _d(-160), now_utc),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO batch_losses (batch_id, loss_date, count, reason, created_at) VALUES (?, ?, 3, 'Early brooder & pasture loss', ?)",
        (b_cornish_old, _d(-150), now_utc),
    )
    for delta, ftype, bags, lbs, cost in (
        (-158, "starter", 3, 150.0, 72.00),
        (-132, "grower", 4, 200.0, 88.00),
        (-115, "grower", 3, 150.0, 64.00),
    ):
        conn.execute(
            "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'Valley Feed Mill', ?)",
            (b_cornish_old, _d(delta), ftype, bags, lbs, cost, now_utc),
        )
    conn.execute(
        """
        INSERT INTO batch_harvests (
            batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
            customer_id, for_sale, payment_status, pickup_status, actual_sale_price,
            payment_method, paid_at, created_at
        ) VALUES (?, ?, 28, 145.6, 140.0, ?, 1, 'paid', 'picked_up', 946.40, 'cash', ?, ?)
        """,
        (b_cornish_old, _d(-102), elena_id, _d(-100), now_utc),
    )
    conn.execute(
        """
        INSERT INTO batch_harvests (
            batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
            for_sale, payment_status, pickup_status, created_at
        ) VALUES (?, ?, 4, 20.8, 20.0, 0, 'unpaid', 'unassigned', ?)
        """,
        (b_cornish_old, _d(-102), now_utc),
    )

    # Batch 7: Historic incomplete feed-only batch
    b_partial = int(
        conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total, starter_weeks, starter_feed_lbs,
                grower_weeks, grower_feed_lbs, starter_bag_price, grower_bag_price,
                unit_cost, processing_cost, expected_yield_lbs, sale_price_per_lb,
                actual_feed_lbs, actual_feed_cost, active, historic_incomplete, notes,
                created_at, sale_unit
            ) VALUES (?, 'Past Broilers — Feed Estimate Only', 'chicken chicks', 'direct_arrival', 30, ?, ?, 0, 8, 450.0, 3, 90.0, 5, 360.0, 24.0, 22.0, 4.0, 5.0, 4.5, 6.50, 400.0, 180.0, 0, 1, 'Estimated feed receipts only — missing harvest weights', ?, 'whole')
            """,
            (demo_uid, _d(-240), _d(-240), now_utc),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO batch_feed_logs (batch_id, feed_date, feed_type, bags, feed_lbs, cost_total, vendor, created_at)"
        " VALUES (?, ?, 'grower', 8, 400.0, 180.00, 'Runnings Farm Supply', ?)",
        (b_partial, _d(-225), now_utc),
    )

    # 7. Daily Eggs & Laying Flock (Chickens + Ducks, synced with Iron Ledger Egg SKU)
    conn.execute(
        "INSERT INTO layer_flock_events (user_id, species, event_date, delta, reason, notes, created_at)"
        " VALUES (?, 'chicken', ?, 38, 'purchase', 'Heritage Red & Sussex laying flock', ?)",
        (demo_uid, _d(-180), now_utc),
    )
    conn.execute(
        "INSERT INTO layer_flock_events (user_id, species, event_date, delta, reason, notes, created_at)"
        " VALUES (?, 'duck', ?, 10, 'purchase', 'Khaki Campbell runners', ?)",
        (demo_uid, _d(-120), now_utc),
    )
    for d_off in range(-29, 1):
        ch_eggs = 25 + ((d_off * 3 + 7) % 8)
        cracked = 1 if abs(d_off) % 5 == 0 else 0
        home_used = 3 if abs(d_off) % 3 == 0 else 2
        conn.execute(
            "INSERT INTO egg_logs (user_id, species, log_date, total_collected, cracked_unusable, home_used, created_by, created_at)"
            " VALUES (?, 'chicken', ?, ?, ?, ?, ?, ?)",
            (demo_uid, _d(d_off), ch_eggs, cracked, home_used, demo_uid, now_utc),
        )
    for d_off in range(-13, 1):
        dk_eggs = 6 + (abs(d_off) % 3)
        conn.execute(
            "INSERT INTO egg_logs (user_id, species, log_date, total_collected, cracked_unusable, home_used, created_by, created_at)"
            " VALUES (?, 'duck', ?, ?, 0, 1, ?, ?)",
            (demo_uid, _d(d_off), dk_eggs, demo_uid, now_utc),
        )
    for delta, sp_tag, bags, lbs, cost, vendor in (
        (-130, "chicken", 3, 150.0, 58.50, "Runnings Farm Supply"),
        (-85, "chicken,duck", 3, 150.0, 57.00, "Valley Feed Mill"),
        (-42, "chicken", 4, 200.0, 74.00, "Valley Feed Mill"),
        (-15, "chicken,duck", 3, 150.0, 57.00, "Runnings Farm Supply"),
    ):
        conn.execute(
            "INSERT INTO layer_feed_logs (user_id, feed_date, feed_type, species_tags, bags, feed_lbs, cost_total, vendor, created_at)"
            " VALUES (?, ?, 'layer', ?, ?, ?, ?, ?, ?)",
            (demo_uid, _d(delta), sp_tag, bags, lbs, cost, vendor, now_utc),
        )

    eggs_sku_id = sku_map["eggs_chicken"][0]
    duck_eggs_sku_id = sku_map["eggs_duck"][0]
    for uk, uv in (
        ("layer_ledger_sku_id", str(eggs_sku_id)),
        ("layer_ledger_sku_id_duck", str(duck_eggs_sku_id)),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
            (demo_uid, uk, uv),
        )
    for delta, dz in ((-20, 14), (-13, 14), (-6, 15)):
        le_id = int(
            conn.execute(
                "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, note, created_by, created_at)"
                " VALUES (?, ?, ?, 'restock', 'Packed farm eggs into cartons', ?, ?)",
                (mid, eggs_sku_id, dz, demo_uid, _iso_dt(ref + timedelta(days=delta), 17, 0)),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO egg_pack_logs (user_id, species, pack_date, dozens_packed, pack_size, eggs_used, ledger_sku_id, ledger_entry_id, created_by, created_at)"
            " VALUES (?, 'chicken', ?, ?, 12, ?, ?, ?, ?, ?)",
            (demo_uid, _d(delta), dz, dz * 12, eggs_sku_id, le_id, demo_uid, now_utc),
        )

    # 8. Schedule F Expenses & Team Notes
    for edate, vendor, cat, amt, notes in (
        (_d(-95), "Runnings Farm Supply", "Supplies & Equipment", 142.80, "Heat lamps, poultry nipple waterers"),
        (_d(-64), "Valley Hardware", "Repairs & Maintenance", 89.40, "Pasture fence charger & polywire"),
        (_d(-41), "County Co-op", "Utilities & Fuel", 64.25, "Propane & chore tractor fuel"),
        (_d(-14), "Riverfront Farmers Market", "Market / Selling Fees", 45.00, "Seasonal booth registration"),
        (_d(-7), "Local Print Shop", "Supplies & Equipment", 38.50, "Poultry shrink bags & labels"),
    ):
        conn.execute(
            "INSERT INTO farm_expenses (user_id, expense_date, vendor, category, amount, notes, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (demo_uid, edate, vendor, cat, amt, notes, now_utc),
        )

    chore_note_id = int(
        conn.execute(
            "INSERT INTO farm_notes (user_id, title, body, category, pinned, archived, batch_id, created_by, updated_by, created_at, updated_at)"
            " VALUES (?, 'Morning Chore Checklist', ?, 'chores', 1, 0, ?, ?, ?, ?, ?)",
            (
                demo_uid,
                "- [x] Move Cornish Cross tractor to fresh pasture strip\n- [ ] Top up layer oyster shell & grit\n- [ ] Check Kune water trough float valve\n- [ ] Pack 12 dozen eggs for Saturday market",
                b_cornish_id,
                demo_uid,
                demo_uid,
                now_utc,
                now_utc,
            ),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO farm_note_comments (note_id, user_id, author_id, body, created_at)"
        " VALUES (?, ?, ?, 'Finished moving the turkey & broiler netting before rain.', ?)",
        (chore_note_id, demo_uid, mgr_uid, now_utc),
    )
    conn.execute(
        "INSERT INTO farm_notes (user_id, title, body, category, pinned, archived, herd_id, created_by, updated_by, created_at, updated_at)"
        " VALUES (?, 'Butcher Drop-off & Cut Sheet SOP', 'Confirm half-share buyer names at least 48h prior. Hanging weights log directly into **Harvest Tally**.', 'sop', 1, 0, ?, ?, ?, ?, ?)",
        (demo_uid, kune_herd_id, demo_uid, demo_uid, now_utc, now_utc),
    )
    conn.execute(
        "INSERT INTO farm_notes (user_id, title, body, category, pinned, archived, created_by, updated_by, created_at, updated_at)"
        " VALUES (?, 'Saturday Market Pack Reminder', 'Bring extra cash drawer singles ($1s and $5s) and two coolers with ice packs.', 'supplies', 0, 0, ?, ?, ?, ?)",
        (demo_uid, mgr_uid, mgr_uid, now_utc, now_utc),
    )

    # 8b. Iron Ledger Supplies & Product Builds (COGS pre-enabled in demo)
    def _seed_supply(
        name: str,
        cat: str,
        sup: str,
        unit: str,
        track: int,
        thresh: float,
        uc_mills: int,
        last_mills: int,
        notes: str = "",
    ) -> int:
        return int(
            conn.execute(
                """
                INSERT INTO consumables (
                    merchant_id, name, category, supplier, base_unit, track_stock,
                    low_stock_threshold, unit_cost_mills, last_unit_cost_mills,
                    notes, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (mid, name, cat, sup, unit, track, thresh, uc_mills, last_mills, notes, now_utc, now_utc),
            ).lastrowid
        )

    c_jar = _seed_supply("16 oz Glass Honey Jar", "Packaging", "Fillmore Container", "each", 1, 24.0, 848, 880, "Weighted avg after price hike")
    c_lid = _seed_supply("Gold Metal Jar Lid", "Packaging", "Fillmore Container", "each", 1, 24.0, 220, 220)
    c_lbl = _seed_supply("Printed Farm Label", "Packaging", "Local Print Shop", "each", 0, 0.0, 65, 65)
    c_honey = _seed_supply("Raw Wildflower Honey (Bulk)", "Ingredients", "Apiary Harvest", "lb", 0, 0.0, 3250, 3250)
    c_egg_c = _seed_supply("12-Count Pulp Egg Carton", "Packaging", "EggCartons.com", "each", 1, 20.0, 380, 380)
    c_egg_d = _seed_supply("6-Count Duck Egg Carton", "Packaging", "EggCartons.com", "each", 1, 12.0, 340, 340)
    c_bag = _seed_supply("Poultry Shrink Bag", "Packaging", "Cornerstone Farm Supply", "each", 1, 15.0, 420, 420)

    # Honey jar ledger demonstrates changing supply prices + WAC blending (48 @ $0.75, -36 bottled, +36 @ $0.88 -> 48 on hand @ $0.848)
    for delta_q, p_qty, p_unit, item_c, ship_c, tot_c, uc_m, rsn, vnd, n_txt, d_off in (
        (48.0, 48.0, "each", 3600, 0, 3600, 750, "purchase", "Fillmore Container", "Spring case order", -120),
        (-36.0, None, "", 0, 0, 0, 750, "production", "", "Restocked 36 × Raw Wildflower Honey", -60),
        (36.0, 36.0, "each", 2880, 288, 3168, 880, "purchase", "Fillmore Container", "Fall order (price increased)", -20),
    ):
        conn.execute(
            """
            INSERT INTO consumable_ledger (
                merchant_id, consumable_id, delta, purchase_qty, purchase_unit,
                item_cost_cents, shipping_cents, total_cost_cents, unit_cost_mills,
                reason, vendor, note, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (mid, c_jar, delta_q, p_qty, p_unit, item_c, ship_c, tot_c, uc_m, rsn, vnd, n_txt, demo_uid, _iso_dt(ref + timedelta(days=d_off), 10, 0)),
        )
    for cid, qty_on_hand, uc_m, thresh_note in (
        (c_lid, 18.0, 220, "Opening count (running low)"),
        (c_egg_c, 45.0, 380, "Opening count"),
        (c_egg_d, 22.0, 340, "Opening count"),
        (c_bag, 30.0, 420, "Opening count"),
    ):
        conn.execute(
            "INSERT INTO consumable_ledger (merchant_id, consumable_id, delta, unit_cost_mills, reason, note, created_by, created_at)"
            " VALUES (?, ?, ?, ?, 'initial', ?, ?, ?)",
            (mid, cid, qty_on_hand, uc_m, thresh_note, demo_uid, _iso_dt(ref + timedelta(days=-90), 9, 0)),
        )
    for cid, uc_m, vnd in (
        (c_lbl, 65, "Local Print Shop"),
        (c_honey, 3250, "Apiary Harvest"),
    ):
        conn.execute(
            "INSERT INTO consumable_ledger (merchant_id, consumable_id, delta, unit_cost_mills, reason, vendor, note, created_by, created_at)"
            " VALUES (?, ?, 0, ?, 'price_update', ?, 'Current cost rate', ?, ?)",
            (mid, cid, uc_m, vnd, demo_uid, _iso_dt(ref + timedelta(days=-90), 9, 0)),
        )

    # Product recipes & flat costs (leave alpaca_yarn uncosted for interactive exploration)
    demo_sku_builds = (
        ("honey_jar", 1.0, 0, "Jar + lid + label + 1 lb honey", [(c_jar, 1.0, "each"), (c_lid, 1.0, "each"), (c_lbl, 1.0, "each"), (c_honey, 1.0, "lb")], 4383),
        ("eggs_chicken", 1.0, 185, "Carton + label + feed/flock share", [(c_egg_c, 1.0, "each"), (c_lbl, 1.0, "each")], 2295),
        ("eggs_duck", 1.0, 160, "Duck carton + label + feed share", [(c_egg_d, 1.0, "each"), (c_lbl, 1.0, "each")], 2005),
        ("chicken_whole", 1.0, 925, "Bag + label + chick/feed/processing", [(c_bag, 1.0, "each"), (c_lbl, 1.0, "each")], 9735),
        ("pork_chops", 1.0, 475, "Label + cut/butcher allocation", [(c_lbl, 1.0, "each")], 4815),
        ("pork_sausage", 1.0, 410, "Label + butcher/seasoning allocation", [(c_lbl, 1.0, "each")], 4165),
        ("market_tote", 1.0, 580, "Wholesale screen-printed canvas tote", [], 5800),
    )
    demo_sku_unit_costs: dict[str, int] = {}
    for key, y_qty, flat_c, n_txt, lines, tot_mills in demo_sku_builds:
        sid = sku_map[key][0]
        demo_sku_unit_costs[key] = tot_mills
        conn.execute(
            "INSERT INTO sku_cost_profiles (sku_id, merchant_id, yield_qty, flat_cost_cents, notes, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (sid, mid, y_qty, flat_c, n_txt, now_utc),
        )
        for cid, l_qty, l_unit in lines:
            conn.execute(
                "INSERT INTO sku_recipe_items (merchant_id, sku_id, consumable_id, quantity, unit)"
                " VALUES (?, ?, ?, ?, ?)",
                (mid, sid, cid, l_qty, l_unit),
            )

    # 9. Iron Ledger Sales History (All 4 seasons across ~335 days + Stock Ledger Reconciliation)
    # Build clear seasonal velocity profiles while preserving recent sales & Honey stock = 3.
    sale_events: list[tuple[datetime, str, str, list[tuple[str, int]]]] = []
    for d_off in range(-335, 0):
        tx_day = ref + timedelta(days=d_off)
        m = tx_day.month
        is_recent = d_off >= -45
        # Weekend / Saturday market boost plus ~1-2 sale days per week earlier in the year
        if tx_day.weekday() == 5:
            count = 3 + rng.randint(0, 1)
        elif is_recent:
            count = 2 + rng.randint(0, 1)
        elif tx_day.weekday() in (2, 4):
            count = 1
        else:
            continue

        if m in (3, 4, 5):  # Spring: Chicken & Duck eggs surge
            pick_pool = (
                ["eggs_chicken"] * 5
                + ["eggs_duck"] * 4
                + ["chicken_whole"] * 2
                + ["pork_sausage", "honey_jar", "alpaca_yarn"]
            )
        elif m in (6, 7, 8):  # Summer: Pasture Chicken & Totes surge
            pick_pool = (
                ["chicken_whole"] * 5
                + ["market_tote"] * 4
                + ["eggs_chicken"] * 4
                + ["eggs_duck", "pork_chops"]
            )
        elif m in (9, 10, 11):  # Fall: Honey & Pork Chops surge
            pick_pool = (
                ["pork_chops"] * 5
                + ["honey_jar"] * 4
                + ["eggs_chicken"] * 4
                + ["pork_sausage", "chicken_whole", "alpaca_yarn"]
            )
        else:  # Winter: Alpaca Yarn & Breakfast Sausage surge
            pick_pool = (
                ["alpaca_yarn"] * 5
                + ["pork_sausage"] * 5
                + ["eggs_chicken"] * 4
                + ["pork_chops", "honey_jar"]
            )

        for _ in range(count):
            hr = rng.randint(9, 16)
            mn = rng.randint(0, 59)
            when = datetime.combine(tx_day, time(hr, mn, 0))
            if rng.random() < 0.55:
                src, pm = "zettle", ("card" if rng.random() < 0.72 else "cash")
            else:
                src = "cash"
                r_pm = rng.random()
                pm = "cash" if r_pm < 0.55 else ("venmo" if r_pm < 0.85 else "paypal")
            chosen_key = rng.choice(pick_pool)
            lines = [(chosen_key, 1 if chosen_key in ("honey_jar", "chicken_whole") else rng.randint(1, 2))]
            if rng.random() < 0.3:
                lines.append(("eggs_chicken", 1))
            sale_events.append((when, src, pm, lines))

    sold_counts: dict[str, int] = {k: 0 for k in sku_map}
    for _, _, _, lines in sale_events:
        for k, qty in lines:
            # lb_stock_unit SKUs decrement stock ledger by 1 unit regardless of billed weight qty
            sold_counts[k] += 1 if k == "chicken_whole" else qty
    # Account for held demo Farm Stand order FS-DEMO1 (2x eggs_chicken, 1x pork_chops)
    demo_hold_items = (("eggs_chicken", 2, "dozen"), ("pork_chops", 1, "1 lb pack"))
    for h_key, h_qty, _ in demo_hold_items:
        sold_counts[h_key] += h_qty

    # Seed initial stock accounting for prior egg packs (+43) and yarn mill output (+14)
    extra_restocks = {"eggs_chicken": 43, "alpaca_yarn": 14}
    init_date = _iso_dt(ref + timedelta(days=-345), 8, 0)
    for k, (sid, _, _, target_stock) in sku_map.items():
        needed = max(target_stock + sold_counts[k] - extra_restocks.get(k, 0), 4)
        conn.execute(
            "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, note, created_by, created_at)"
            " VALUES (?, ?, ?, 'initial', 'Demo opening inventory', ?, ?)",
            (mid, sid, needed, demo_uid, init_date),
        )

    snapshot_cutoff = datetime.combine(ref + timedelta(days=-60), time(0, 0, 0))
    for when, src, pm, lines in sale_events:
        when_iso = when.isoformat(timespec="seconds")
        tot_c = sum(sku_map[k][1] * qty for k, qty in lines)
        cash_rx = tot_c if (src == "cash" and pm == "cash") else None
        sale_id = int(
            conn.execute(
                """
                INSERT INTO sales (
                    merchant_id, source, external_id, occurred_at, total_cents,
                    cash_received_cents, payment_type, created_by, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?)
                """,
                (mid, src, f"demo-{uuid.uuid4()}", when_iso, tot_c, cash_rx, pm, demo_uid, when_iso),
            ).lastrowid
        )
        for k, qty in lines:
            sid, price_c, snap, _ = sku_map[k]
            stock_delta = -1 if k == "chicken_whole" else -qty
            snap_cost = demo_sku_unit_costs.get(k) if when >= snapshot_cutoff else None
            si_id = int(
                conn.execute(
                    "INSERT INTO sale_items (sale_id, sku_id, name_snapshot, quantity, unit_price_cents, unit_cost_mills)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (sale_id, sid, snap, qty, price_c, snap_cost),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, sale_item_id, created_at)"
                " VALUES (?, ?, ?, 'sale', ?, ?)",
                (mid, sid, stock_delta, si_id, when_iso),
            )

    # Seed one active held Farm Stand pickup order with matching stock holds
    hold_ts = _iso_dt(ref, 9, 30)
    hold_total_cents = sum(sku_map[k][1] * qty for k, qty, _ in demo_hold_items)
    demo_order_id = int(
        conn.execute(
            """
            INSERT INTO shop_orders (
                merchant_id, order_code, status, fulfillment_type, fulfillment_label,
                customer_name, customer_phone, customer_email, pickup_note,
                payment_method, payment_status, total_cents, created_at
            ) VALUES (?, 'FS-DEMO1', 'held', 'porch', 'Porch Cooler Pickup',
                      'Elena Alvarez', '555-0142', 'elena.alvarez@example.com',
                      'Picking up around 4 PM today.',
                      'venmo', 'unpaid', ?, ?)
            """,
            (mid, hold_total_cents, hold_ts),
        ).lastrowid
    )
    for h_key, h_qty, h_unit in demo_hold_items:
        h_sid, h_price_c, h_snap, _ = sku_map[h_key]
        h_ledger_id = int(
            conn.execute(
                """
                INSERT INTO stock_ledger (
                    merchant_id, sku_id, delta, reason, sale_item_id, note, created_by, created_at
                ) VALUES (?, ?, ?, 'sale', NULL, 'Farm Stand hold FS-DEMO1', ?, ?)
                """,
                (mid, h_sid, -h_qty, demo_uid, hold_ts),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO shop_order_items (
                order_id, sku_id, name_snapshot, unit_label,
                quantity, unit_price_cents, subtotal_cents, stock_ledger_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                demo_order_id,
                h_sid,
                h_snap,
                h_unit,
                float(h_qty),
                h_price_c,
                h_price_c * h_qty,
                h_ledger_id,
            ),
        )

    # 10. Market Days: 3 past closed Saturdays + 1 active open Market Day today
    for m_off, weather, counted_cash in ((-21, "Sunny 68F", 24200), (-14, "Breezy 64F", 21800), (-7, "Clear 70F", 26500)):
        md_date = _d(m_off)
        md_id = int(
            conn.execute(
                """
                INSERT INTO market_days (
                    merchant_id, market_date, marketplace_id, booth_fee_cents, travel_cost_cents,
                    starting_cash_cents, counted_cash_cents, status, started_at, closed_at,
                    weather, notes, created_at
                ) VALUES (?, ?, ?, 4500, 1800, 15000, ?, 'closed', ?, ?, ?, 'Strong morning rush', ?)
                """,
                (
                    mid,
                    md_date,
                    mp_market,
                    counted_cash,
                    _iso_dt(ref + timedelta(days=m_off), 8, 0),
                    _iso_dt(ref + timedelta(days=m_off), 14, 0),
                    weather,
                    now_utc,
                ),
            ).lastrowid
        )
        for k, brought, left in (("eggs_chicken", 18, 2), ("pork_chops", 10, 3), ("honey_jar", 8, 2)):
            conn.execute(
                "INSERT INTO market_day_items (market_day_id, sku_id, brought_qty, write_off_qty, counted_left_qty, updated_at)"
                " VALUES (?, ?, ?, 0, ?, ?)",
                (md_id, sku_map[k][0], brought, left, now_utc),
            )

    open_md_id = int(
        conn.execute(
            """
            INSERT INTO market_days (
                merchant_id, market_date, marketplace_id, booth_fee_cents, travel_cost_cents,
                starting_cash_cents, status, started_at, weather, notes, created_at
            ) VALUES (?, ?, ?, 4500, 1800, 15000, 'open', ?, 'Partly sunny', 'Cooler packed & cash drawer ready', ?)
            """,
            (mid, _d(0), mp_market, now_utc, now_utc),
        ).lastrowid
    )
    for k, brought in (
        ("eggs_chicken", 16),
        ("eggs_duck", 8),
        ("pork_chops", 10),
        ("pork_sausage", 10),
        ("alpaca_yarn", 6),
    ):
        conn.execute(
            "INSERT INTO market_day_items (market_day_id, sku_id, brought_qty, write_off_qty, updated_at)"
            " VALUES (?, ?, ?, 0, ?)",
            (open_md_id, sku_map[k][0], brought, now_utc),
        )

    conn.commit()
    return {
        "demo_user_id": demo_uid,
        "merchant_id": mid,
        "batches": [b_cornish_id, b_turkeys_id, b_kune_spring, b_kune_fall, b_cornish_old, b_partial],
    }
