# Financial & Operational Insights Roadmap

All farm receipts, feed logs, harvests, egg counts, perennial herds, shearings, mill lots, pre-orders, and Iron Ledger POS sales live in one shared SQLite database (`homestead.db`). This roadmap tracks how that existing ledger powers farm intelligence across three phases — without requiring extra data entry.

---

## Connected Data Sources Already Captured

- **Feed & Hay Line Items:** `batch_feed_logs`, `layer_feed_logs`, `herd_feed_logs` (`feed_date`, `vendor`, `feed_type`/`feed_category`, `bags`/`bales`, `weight_lbs`/`feed_lbs`, `cost_total`, `receipt_url`, `receipt_group_id`)
- **Batch-Tagged Expenses & Processing:** `farm_expenses` (`batch_id`, `category`, `vendor`, `amount`, `expense_date`, `receipt_url`), `batch_harvests`, `harvest_shares`, `batch_sales`, `batch_losses`, `batches.historic_incomplete`
- **Laying Flock & Eggs:** `egg_logs` (`species`, `log_date`, `total_collected`, `cracked_unusable`, `home_used`), `egg_pack_logs`, and species `ledger_sku_id` links
- **Perennial Herds & Fiber:** `herds`, `herd_animals`, `fiber_shearings` (`prime_lbs`, `seconds_lbs`, `fiber_grade`, `fleece_factors`, `shearing_fee`), `fiber_mill_lots` (`shipping_out_cost`, `milling_fee`, `shipping_back_cost`, `other_handling_fee`), `fiber_lot_outputs` (`ledger_sku_id`)
- **Demand & POS Sales:** `batch_preorders`, `customers`, Iron Ledger `sales` + `sale_items` via `shared/bridge.py`

---

## Phase 1 — Core Price Intelligence, Enterprise P&L, Egg Cost/Dozen & Batch Actuals *(Shipped in `0.58.0`)*

Lives in **Financials & Taxes → Insights** (`/financials?tab=insights`), plus fixes to the **Batch Detail** screen (`/batches/{id}`):

1. **Feed & Hay Unit Cost Trends (`$/lb`, `$/bag`, `$/bale`):**
   - Unified feed ledger combining Meat Batch feed, Laying Flock feed, and Perennial Herd grain/hay/supplements (excluding negative refund lines from unit-price averages).
   - Monthly weighted `$/lb`, `$/50lb bag` equivalent, and `$/bale` (for hay), visualized with a responsive pure-SVG trend chart and a breakdown by feed type.
2. **Vendor Price Comparison & Outlier Detection:**
   - Side-by-side spend, total pounds, weighted `$/lb`, bag equivalent, and average `$/bale` by vendor — plus outlier detection (>40% off median `$/lb`) with direct links back to source receipts.
3. **1-Click Preset Calibration Nudges:**
   - Compares trailing 90-day weighted `$/bag` against `Starter`, `Grower`, `Layer`, and `Scratch` preset bag prices and surfaces 1-click **Update preset** buttons.
4. **Enterprise Spend & P&L Breakdown:**
   - Side-by-side cash scorecard across **Meat Batches**, **Laying Flocks & Eggs**, **Breeding Herds**, and **Alpaca & Fiber Herds**, pairing direct spend with Homestead & Iron Ledger POS revenue.
5. **Egg Feed Cost per Dozen by Month:**
   - Combines monthly usable eggs (`egg_logs`) with `layer_feed_logs` to track seasonal actual feed cost per dozen.
6. **Batch-to-Batch Actuals & FCR Table + Batch Detail Screen Fix:**
   - Surfaces `farm_expenses` linked to a batch (`batch_id`) directly on `/batches/{id}`, folds them into `reconciled_total_cost`, adds Actual vs. Planned comparisons on Batch Detail KPI cards, and tracks Actual FCR.

---

## Phase 2 — Species Feed $/lb, Perennial Carrying Cost, Alpaca Curves, Mortality Impact & Incomplete Historic Batches *(Shipped in `0.61.0`)*

Organized into four desktop/mobile responsive Insights views (`Feed & Prices`, `Batches & Pricing`, `Herds & Fiber`, `Cash Flow & Demand`):

1. **Species-Specific Feed `$/lb` Over Time & Apples-to-Apples Vendor Matrix:**
   - Interactive pure-SVG charts toggled between **By Species & Feed** (`Chicken · Starter`, `Cornish Cross · Grower`, `Turkey · Starter`, `Kunekune Pig · Grower`, `Alpacas · Hay`, `Layers · Layer`, etc.) and **Broad Category**, with multi-line **Compare All**, **All Blended**, or single-type views, min/median/max/latest `$/lb`, YoY drift, species-scoped preset calibration, and a **Vendor × Feed Type Best-Price Matrix** showing potential savings.
2. **Incomplete Historic Batch Flag (`batches.historic_incomplete`):**
   - Allows logging legacy cohorts with missing harvest weights/sales (like estimated historical Cornish Cross batches) so their feed receipts enrich Feed `$/lb` and Tax Books without distorting survival %, dressed yield, FCR, or pricing benchmarks.
3. **Perennial Herd True Break-Even Cost:**
   - **Breeding Pigs:** Breeding herd grain/hay upkeep divided by piglets placed in `mammal_breeding` litters (true home-farrowed piglet cost vs. buying feeder stock).
   - **Alpaca Fiber:** Full annual carrying cost (hay + grain + shearing + milling + shipping) divided by finished units/oz (**all-in skein cost** alongside direct mill COGS and Iron Ledger POS margin).
4. **Per-Alpaca Fleece Yield & Grade Aging Curve + Mill Yield % Benchmarks:**
   - Chronological multi-year `prime_lbs`, `seconds_lbs`, `fiber_grade` aging trajectory and est. feed cost per prime lb per named alpaca, plus **Mill Yield %** (`finished_lbs ÷ raw_lbs`) and turnaround days grouped by mill, fleece color, and Huacaya vs. Suri.
5. **Mortality Timing & Sunk-Feed Impact:**
   - Attributes acquisition cost + daily Starter/Grower feed eaten up to `loss_date` on `batch_losses` across Early (0–25%), Mid (26–65%), and Late (>65%) grow-out stages, by species and by cause.
6. **Home Freezer & Kitchen Egg Value Tracker:**
   - Annual & batch-level summary of home-freezer meat (`for_sale = 0` / `Home Freezer`) and home-used eggs (`egg_logs.home_used`), showing out-of-pocket effective `$/lb`, farm-gate retail value, and net household savings.

---

## Phase 3 — Margin-Target Pricing, Demand Sizing & Seasonal Cash-Flow Forecast *(Shipped in `0.61.0`)*

1. **Dynamic Target-Margin Price Recommender:**
   - Blends trailing species Starter/Grower `$/lb`, completed-batch survival %, dressed yield, and butcher fees (excluding `historic_incomplete` batches) into break-even `$/lb`, 20% / 35% / 50% tiers, and an interactive target-margin slider — plus tracked egg feed break-even vs. linked Iron Ledger SKU price.
2. **Customer Retention & Pre-Order Demand Sizing:**
   - Tracks repeat-buyer rate (≥2 distinct batches), spend per buyer, payment-method mix, `batch_preorders` reserve + waitlist overflow, half vs. whole share mix, and survival-adjusted **Suggested Next Batch Headcount** per species.
3. **Monthly Cash-Flow Seasonality + 60-Day Planned Outlay Forecast:**
   - Pure-SVG Cash In (Homestead + Iron Ledger POS via `shared/bridge.py`) vs. Cash Out seasonality chart paired with upcoming 60-day planned `compute_purchasing_schedule` events and recurring Layer/Herd feed run-rate.
