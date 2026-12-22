"""CPA-ready Schedule F Tax Packet ZIP generator for Homestead Planner."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import zipfile


def _csv_safe(val: object) -> str:
    """Sanitize spreadsheet cell text against CSV formula injection."""
    s = str("" if val is None else val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _fmt_money(val: object) -> str:
    return f"{float(val or 0.0):.2f}"


def _write_csv(rows: list[list[object]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def _build_schedule_f_summary_csv(
    books: dict, farm_name: str, year_label: str, generated_utc: str
) -> bytes:
    totals = books.get("totals") or {}
    pnl = books.get("pnl_summary") or {}
    channels = pnl.get("channels") or {}
    by_pm = pnl.get("by_payment_method") or {}
    cat_summary = books.get("category_summary") or []
    freezer_notes = books.get("freezer_notes") or []
    livestock_callout = float(pnl.get("livestock_resale_cost_callout") or 0.0)

    rows: list[list[object]] = [
        ["Section", "Line / Item", "Count / Detail", "Amount ($)", "Notes"],
        ["Header", "Farm Name", _csv_safe(farm_name), "", ""],
        ["Header", "Tax Year", _csv_safe(year_label), "", "Cash-basis bookkeeping summary"],
        ["Header", "Generated (UTC)", _csv_safe(generated_utc), "", ""],
        [],
        ["Part I - Gross Income", "Homestead Whole Harvests", "Homestead Planner", _fmt_money(channels.get("homestead_harvests")), "Paid / picked-up whole harvests"],
        ["Part I - Gross Income", "Homestead Carcass Shares", "Homestead Planner", _fmt_money(channels.get("homestead_shares")), "Paid / picked-up halves and shares"],
        ["Part I - Gross Income", "Homestead Bulk Meat Sales", "Homestead Planner", _fmt_money(channels.get("homestead_batch_sales")), "Customer bulk meat sales"],
        ["Part I - Gross Income", "Homestead Live Animal Sales", "Homestead Planner", _fmt_money(channels.get("homestead_live_sales")), "Live animal sales"],
        ["Part I - Gross Income", "Iron Ledger Zettle POS", "Iron Ledger", _fmt_money(channels.get("ledger_zettle")), "Completed Zettle POS product sales"],
        ["Part I - Gross Income", "Iron Ledger Quick Sale", "Iron Ledger", _fmt_money(channels.get("ledger_quick_sale")), "Completed Quick Sale product sales"],
        ["Part I - Gross Income", "Iron Ledger Farm Stand", "Iron Ledger", _fmt_money(channels.get("ledger_farm_stand")), "Completed Farm Stand product sales"],
        ["Part I - Gross Income", "Line 9 - Total Gross Farm Income", "", _fmt_money(totals.get("gross_income")), "Combined Homestead + Iron Ledger"],
        [],
    ]

    if by_pm:
        for pm_name, pm_total in by_pm.items():
            rows.append(
                ["Payment Methods", _csv_safe(str(pm_name).title()), "", _fmt_money(pm_total), "Gross income by payment method"]
            )
        rows.append([])

    for cat in cat_summary:
        rows.append(
            [
                "Part II - Expenses",
                _csv_safe(cat.get("schedule_f_label") or cat.get("schedule_f_code") or ""),
                f"{int(cat.get('count') or 0)} entries ({int(cat.get('missing_receipt_count') or 0)} missing receipt)",
                _fmt_money(cat.get("total")),
                _csv_safe(cat.get("schedule_f_code") or ""),
            ]
        )
    rows.append(["Part II - Expenses", "Line 33 - Total Farm Expenses", f"{len(books.get('entries') or [])} entries", _fmt_money(totals.get("total_expenses")), ""])
    rows.append(["Summary", "Line 34 - Net Farm Profit or (Loss)", "", _fmt_money(totals.get("estimated_net")), "Gross Income minus Total Expenses"])

    if livestock_callout > 0:
        rows.append([])
        rows.append(
            [
                "CPA Callout - Part I / 1b",
                "Livestock / Chicks Resale Cost",
                "CPA check required",
                _fmt_money(livestock_callout),
                "Review whether cost applies to Part I Line 1b (livestock bought for resale) vs current-year expense",
            ]
        )

    if freezer_notes:
        rows.append([])
        for fn in freezer_notes:
            rows.append(
                [
                    "Personal-Use Disclosure",
                    _csv_safe(fn.get("batch_name") or ""),
                    f"{float(fn.get('freezer_lbs') or 0.0):.2f} / {float(fn.get('total_lbs') or 0.0):.2f} lb",
                    f"{float(fn.get('freezer_pct') or 0.0):.1f}%",
                    "Home freezer personal-use share (non-deductible portion review)",
                ]
            )
    return _write_csv(rows)


def _build_income_ledger_csv(books: dict) -> bytes:
    rows: list[list[object]] = [
        [
            "Date",
            "Source App",
            "Channel",
            "Description",
            "Customer",
            "Payment Method",
            "Gross Amount ($)",
            "Fee Amount ($)",
            "Net Amount ($)",
        ]
    ]
    for inc in books.get("income_entries") or []:
        rows.append(
            [
                _csv_safe(inc.get("date")),
                _csv_safe(inc.get("source_app")),
                _csv_safe(inc.get("channel")),
                _csv_safe(inc.get("description")),
                _csv_safe(inc.get("customer_name")),
                _csv_safe(inc.get("payment_method")),
                _fmt_money(inc.get("gross_amount")),
                _fmt_money(inc.get("fee_amount")),
                _fmt_money(inc.get("net_amount")),
            ]
        )
    return _write_csv(rows)


def _build_expense_ledger_csv(books: dict) -> bytes:
    rows: list[list[object]] = [
        [
            "Date",
            "Schedule F Line",
            "Category",
            "Source",
            "Vendor",
            "Allocation / Details",
            "Amount ($)",
            "Delivery Fee ($)",
            "Receipt Index ID",
            "Receipt URL",
            "Notes",
        ]
    ]
    for entry in books.get("entries") or []:
        rows.append(
            [
                _csv_safe(entry.get("date")),
                _csv_safe(entry.get("schedule_f_code")),
                _csv_safe(entry.get("category")),
                _csv_safe(entry.get("source_label")),
                _csv_safe(entry.get("vendor")),
                _csv_safe(entry.get("allocation_label")),
                _fmt_money(entry.get("amount")),
                _fmt_money(entry.get("delivery_fee")),
                _csv_safe(entry.get("receipt_index_id")),
                _csv_safe(entry.get("receipt_url")),
                _csv_safe(entry.get("notes")),
            ]
        )
    return _write_csv(rows)


def _build_receipt_index_csv(books: dict) -> bytes:
    rows: list[list[object]] = [
        [
            "Receipt Index ID",
            "Status",
            "Date",
            "Schedule F Line",
            "Category",
            "Source",
            "Vendor",
            "Amount ($)",
            "Receipt URL",
            "Notes",
        ]
    ]
    entries = books.get("entries") or []
    attached = [e for e in entries if e.get("receipt_url")]
    missing = [e for e in entries if e.get("can_attach_receipt") and not e.get("receipt_url")]

    for entry in attached:
        rows.append(
            [
                _csv_safe(entry.get("receipt_index_id")),
                "Attached",
                _csv_safe(entry.get("date")),
                _csv_safe(entry.get("schedule_f_code")),
                _csv_safe(entry.get("category")),
                _csv_safe(entry.get("source_label")),
                _csv_safe(entry.get("vendor")),
                _fmt_money(entry.get("amount")),
                _csv_safe(entry.get("receipt_url")),
                _csv_safe(entry.get("notes")),
            ]
        )
    for entry in missing:
        rows.append(
            [
                "",
                "Missing Receipt",
                _csv_safe(entry.get("date")),
                _csv_safe(entry.get("schedule_f_code")),
                _csv_safe(entry.get("category")),
                _csv_safe(entry.get("source_label")),
                _csv_safe(entry.get("vendor")),
                _fmt_money(entry.get("amount")),
                "",
                _csv_safe(entry.get("notes")),
            ]
        )
    return _write_csv(rows)


def _build_monthly_pnl_csv(books: dict) -> bytes:
    pnl = books.get("pnl_summary") or {}
    monthly = pnl.get("monthly_pnl") or []
    rows: list[list[object]] = [
        [
            "Month",
            "Label",
            "Homestead Income ($)",
            "POS Income ($)",
            "Gross Income ($)",
            "Feed ($)",
            "Processing ($)",
            "Supplies ($)",
            "Market / POS Fees ($)",
            "Other Expenses ($)",
            "Total Expenses ($)",
            "Net Profit ($)",
        ]
    ]
    totals = {
        "homestead_income": 0.0,
        "ledger_income": 0.0,
        "gross_income": 0.0,
        "feed": 0.0,
        "processing": 0.0,
        "supplies": 0.0,
        "market_fees": 0.0,
        "other_expenses": 0.0,
        "total_expenses": 0.0,
        "net_profit": 0.0,
    }
    for m in monthly:
        for k in totals:
            totals[k] += float(m.get(k) or 0.0)
        rows.append(
            [
                int(m.get("month") or 0),
                _csv_safe(m.get("label")),
                _fmt_money(m.get("homestead_income")),
                _fmt_money(m.get("ledger_income")),
                _fmt_money(m.get("gross_income")),
                _fmt_money(m.get("feed")),
                _fmt_money(m.get("processing")),
                _fmt_money(m.get("supplies")),
                _fmt_money(m.get("market_fees")),
                _fmt_money(m.get("other_expenses")),
                _fmt_money(m.get("total_expenses")),
                _fmt_money(m.get("net_profit")),
            ]
        )
    rows.append(
        [
            "",
            "TOTAL",
            _fmt_money(totals["homestead_income"]),
            _fmt_money(totals["ledger_income"]),
            _fmt_money(totals["gross_income"]),
            _fmt_money(totals["feed"]),
            _fmt_money(totals["processing"]),
            _fmt_money(totals["supplies"]),
            _fmt_money(totals["market_fees"]),
            _fmt_money(totals["other_expenses"]),
            _fmt_money(totals["total_expenses"]),
            _fmt_money(totals["net_profit"]),
        ]
    )
    return _write_csv(rows)


def _build_readme_txt(
    books: dict, farm_name: str, year_label: str, yr_slug: str, generated_utc: str
) -> bytes:
    totals = books.get("totals") or {}
    pnl = books.get("pnl_summary") or {}
    livestock_callout = float(pnl.get("livestock_resale_cost_callout") or 0.0)
    freezer_notes = books.get("freezer_notes") or []
    cat_summary = books.get("category_summary") or []
    has_capex = any(
        "Line 14" in str(c.get("schedule_f_code") or "")
        for c in cat_summary
        if float(c.get("total") or 0.0) > 0
    )

    lines = [
        f"SCHEDULE F TAX PACKET — {farm_name}",
        "=" * 60,
        f"Tax Year:        {year_label}",
        "Accounting Basis: Cash Basis",
        f"Generated (UTC): {generated_utc}",
        "",
        "SUMMARY SNAPSHOT",
        "-" * 60,
        f"Gross Farm Income:     ${_fmt_money(totals.get('gross_income'))}",
        f"  Homestead Planner:   ${_fmt_money(totals.get('homestead_income'))}",
        f"  Iron Ledger POS:     ${_fmt_money(totals.get('ledger_income'))} ({int(totals.get('ledger_sale_count') or 0)} completed sales)",
        f"Total Farm Expenses:   ${_fmt_money(totals.get('total_expenses'))}",
        f"Estimated Net P&L:     ${_fmt_money(totals.get('estimated_net'))}",
        f"Receipt Coverage:      {int(totals.get('with_receipt_count') or 0)} attached / {int(totals.get('receipt_eligible_count') or 0)} eligible ({int(totals.get('missing_receipt_count') or 0)} missing)",
        "",
        "FILES INCLUDED",
        "-" * 60,
        f"1. schedule_f_summary_{yr_slug}.csv  — Part I income channels, payment methods, Part II expense lines, Line 33/34 totals, disclosures",
        f"2. income_ledger_{yr_slug}.csv       — Itemized cash-basis sales from Homestead Planner and Iron Ledger",
        f"3. expense_ledger_{yr_slug}.csv      — Itemized farm expenses, feed, processing, market fees, and POS supplies with REC-XXXX index IDs",
        f"4. receipt_index_{yr_slug}.csv       — Attached receipt index (REC-XXXX + URL) followed by missing-receipt checklist",
        f"5. monthly_pnl_{yr_slug}.csv         — 12-month unified P&L breakdown across income and Schedule F expense buckets",
        "6. README_FOR_CPA.txt                — This cover note",
        "",
        "CPA REVIEW NOTES",
        "-" * 60,
    ]
    if livestock_callout > 0:
        lines.append(
            f"- Livestock / Chicks (Part I Line 1b): ${_fmt_money(livestock_callout)} recorded. "
            "Verify whether resale basis (Part I Line 1b) or current-year deduction applies."
        )
    if has_capex:
        lines.append(
            "- Capital Equipment / Depreciation (Line 14): One or more capital items are included. "
            "Review for Section 179, bonus depreciation, or de minimis safe harbor treatment."
        )
    if freezer_notes:
        lines.append("- Home Freezer / Personal-Use Allocations recorded:")
        for fn in freezer_notes:
            lines.append(
                f"    * {fn.get('batch_name')}: {float(fn.get('freezer_lbs') or 0.0):.2f} lb "
                f"of {float(fn.get('total_lbs') or 0.0):.2f} lb ({float(fn.get('freezer_pct') or 0.0):.1f}%)"
            )
    lines.extend(
        [
            "- Iron Ledger POS consumable/packaging purchases are included under Line 28 (Supplies).",
            "- Fee items charged on POS sales (when present) are broken out separately under Line 32 (Market / Selling Fees).",
            "- Text cells in CSV files are sanitized against spreadsheet formula injection.",
            "- This packet is a bookkeeping preparation aid and does not constitute tax advice.",
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_schedule_f_tax_packet_zip(
    books: dict,
    *,
    farm_name: str = "Homestead",
    tax_year: int | None = None,
) -> bytes:
    """Build a CPA-ready Schedule F ZIP packet containing 5 CSVs and README_FOR_CPA.txt."""
    eff_year = tax_year if tax_year is not None else books.get("selected_year")
    yr_slug = str(int(eff_year)) if eff_year is not None else "all-years"
    year_label = str(int(eff_year)) if eff_year is not None else "All Years"
    clean_farm = str(farm_name or "Homestead").strip() or "Homestead"
    generated_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"schedule_f_summary_{yr_slug}.csv",
            _build_schedule_f_summary_csv(books, clean_farm, year_label, generated_utc),
        )
        zf.writestr(
            f"income_ledger_{yr_slug}.csv",
            _build_income_ledger_csv(books),
        )
        zf.writestr(
            f"expense_ledger_{yr_slug}.csv",
            _build_expense_ledger_csv(books),
        )
        zf.writestr(
            f"receipt_index_{yr_slug}.csv",
            _build_receipt_index_csv(books),
        )
        zf.writestr(
            f"monthly_pnl_{yr_slug}.csv",
            _build_monthly_pnl_csv(books),
        )
        zf.writestr(
            "README_FOR_CPA.txt",
            _build_readme_txt(books, clean_farm, year_label, yr_slug, generated_utc),
        )
    return out.getvalue()
