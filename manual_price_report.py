"""Manually-researched market price report.

This is for prices YOU looked up yourself and typed in (e.g. checking a
product's listing on Shopee, Lazada, FairPrice or a shop's own site by hand).
It does not scrape or automate fetching from any site -- it only organises
prices you've already gathered, which is why marketplaces that forbid
automated scraping (Shopee, Lazada) are fine to include here: a human typing
in a price they saw is not the same as a bot crawling the page.

Edit manual_market_prices.csv whenever you gather new prices, then run:

    python manual_price_report.py
    python manual_price_report.py --db petcompare.db --catalog Book.xlsx \
        --manual manual_market_prices.csv

What it does:
  1. Reads manual_market_prices.csv (columns: no, sku, supplier, unit_price,
     remarks) and matches each row to its catalog item in Book.xlsx by SKU.
  2. Writes priced rows into petcompare.db's `offers` table under each
     supplier's own name, tagged so they're clearly distinguishable from
     auto-crawled data (distributor = "manual_entry"). Re-running replaces
     old manual rows rather than duplicating them.
  3. Produces market_price_report.xlsx: one row per catalog item showing the
     manual market price, the distributor's wholesale unit cost, the markup
     in dollars and percent, and which rows still need a price (blank in the
     CSV) so nothing is silently treated as free or zero.

Needs: pip install openpyxl
"""

import argparse
import csv
import re
import sqlite3
import sys
from datetime import datetime, timezone

try:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
except ImportError:
    sys.exit("Missing dependency. Run: pip install openpyxl")


# ---------------------------------------------------------------- parsing --
# Same self-contained pack-size / brand / category helpers as
# distributor_report.py, duplicated here so this file has no dependency on
# anything else in the project and can be moved or run on its own.

UNIT_TO_G = {
    "kilograms": 1000.0, "kilogram": 1000.0, "kilos": 1000.0, "kilo": 1000.0,
    "kgs": 1000.0, "kg": 1000.0,
    "grams": 1.0, "gram": 1.0, "gms": 1.0, "gm": 1.0, "g": 1.0,
    "pounds": 453.59237, "pound": 453.59237, "lbs": 453.59237, "lb": 453.59237,
    "ounces": 28.349523, "ounce": 28.349523, "oz": 28.349523,
    "litres": 1000.0, "liters": 1000.0, "litre": 1000.0, "liter": 1000.0,
    "ltr": 1000.0, "l": 1000.0, "ml": 1.0,
}
_UNITS = "|".join(sorted(UNIT_TO_G, key=len, reverse=True))
_SINGLE = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNITS})\b", re.I)

KNOWN_BRANDS = [
    "Pro Plan", "Purina ONE", "Friskies", "Fancy Feast Royale",
    "Fancy Feast Inspirations", "Fancy Feast Broths", "Fancy Feast",
    "Felix", "Beneful", "Beggin'",
]


def parse_pack(title: str):
    m = _SINGLE.search(title or "")
    if m:
        return round(float(m.group(1)) * UNIT_TO_G[m.group(2).lower()], 3)
    return None


def guess_brand(title: str, fallback: str = ""):
    for b in sorted(KNOWN_BRANDS, key=len, reverse=True):
        pat = re.compile(r"(?<!\w)" + re.escape(b).replace(r"\ ", r"\s+") + r"(?!\w)", re.I)
        if pat.search(title or ""):
            return b
    return fallback or None


def price_per_kg(price, total_grams):
    if not price or not total_grams:
        return None
    return round(price / (total_grams / 1000.0), 2)


# ------------------------------------------------------------------- data --

def read_catalog(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    header = [str(h).strip() for h in rows[0]]
    col = lambda name: header.index(name)
    catalog = {}
    for r in rows[1:]:
        if r[0] is None:
            continue
        sku = str(r[col("SKU Code")])
        catalog[sku] = {
            "distributor": r[col("Distributor")],
            "brand_range": r[col("Brand / Range")],
            "title": r[col("Product Description")],
            "category": r[col("Category")],
            "units_per_case": r[col("Units / Case")],
            "unit_cost": r[col("Unit Cost (Ex-GST)")],
            "case_cost": r[col("Case Cost (Ex-GST)")],
        }
    return catalog


def read_manual_prices(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(r)
    return rows


def refresh_manual_offers(con, manual_rows, catalog):
    con.execute("DELETE FROM offers WHERE distributor = 'manual_entry'")

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cols = ["captured_at", "retailer", "retailer_domain", "product_url", "sku",
            "title", "brand", "distributor", "species", "subclass",
            "formulation", "protein", "pack_grams", "pack_count",
            "total_grams", "price", "currency", "price_per_kg", "in_stock",
            "image"]
    rows = []
    for m in manual_rows:
        sku = m["sku"]
        cat = catalog.get(sku)
        if not cat or not m["unit_price"]:
            continue
        if not m["supplier"]:
            continue
        title = cat["title"]
        grams = parse_pack(title)
        price = round(float(m["unit_price"]), 2)
        rows.append((
            now, m["supplier"].strip(), "manual-research.local",
            f"manual://{m['supplier']}/{sku}", sku, title.strip(),
            guess_brand(title, cat["brand_range"]), "manual_entry", None, None,
            "", "", grams, 1, grams, price, "SGD",
            price_per_kg(price, grams), 1, None,
        ))
    sql = f"INSERT OR IGNORE INTO offers ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    con.executemany(sql, rows)
    con.commit()
    return len(rows)


def write_report(manual_rows, catalog, out_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Market Price Check"
    headers = ["No.", "SKU", "Brand", "Product", "Required qty (= case size)",
               "Distributor", "Distributor unit cost", "Distributor cost for qty",
               "Market supplier", "Market price (SGD)", "Markup $", "Markup %",
               "Remarks"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", wrap_text=True)

    incomplete_fill = PatternFill("solid", fgColor="FCE4E4")
    ok_fill = PatternFill("solid", fgColor="E2F0D9")
    lgc_fill = PatternFill("solid", fgColor="DDEBF7")
    csl_fill = PatternFill("solid", fgColor="FFF2CC")

    for m in manual_rows:
        sku = m["sku"]
        cat = catalog.get(sku, {})
        title = cat.get("title", "(unknown SKU)")
        brand = guess_brand(title, cat.get("brand_range", ""))
        distributor = cat.get("distributor", "?")
        units_per_case = cat.get("units_per_case")
        unit_cost = cat.get("unit_cost")
        # "Required Qty" in your original list always equals one full case,
        # so the distributor cost for that quantity is the case cost as-is.
        dist_cost_for_qty = cat.get("case_cost")

        has_price = bool(m["unit_price"])
        market_price = float(m["unit_price"]) if has_price else None

        markup_dollar = markup_pct = None
        if market_price is not None and unit_cost:
            markup_dollar = round(market_price - float(unit_cost), 2)
            markup_pct = round(markup_dollar / float(unit_cost) * 100, 1)

        remarks = m["remarks"] or ("NEEDS PRICE - not yet looked up" if not has_price else "")

        ws.append([
            m["no"], sku, brand, title, units_per_case,
            distributor, unit_cost, dist_cost_for_qty,
            m["supplier"] or "(none yet)",
            market_price if market_price is not None else "MISSING",
            markup_dollar, markup_pct, remarks,
        ])
        rr = ws.max_row
        ws.cell(rr, 6).fill = csl_fill if distributor == "CSL" else lgc_fill
        ws.cell(rr, 10).fill = ok_fill if has_price else incomplete_fill

    widths = [5, 13, 16, 44, 10, 11, 14, 15, 15, 15, 10, 10, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    wb.save(out_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="petcompare.db")
    ap.add_argument("--catalog", default="Book.xlsx")
    ap.add_argument("--manual", default="manual_market_prices.csv")
    ap.add_argument("--out", default="market_price_report.xlsx")
    args = ap.parse_args()

    print(f"Reading catalog: {args.catalog}")
    catalog = read_catalog(args.catalog)
    print(f"  {len(catalog)} catalog items")

    print(f"Reading manual prices: {args.manual}")
    manual_rows = read_manual_prices(args.manual)
    missing = sum(1 for m in manual_rows if not m["unit_price"])
    print(f"  {len(manual_rows)} rows, {missing} still missing a price")

    con = sqlite3.connect(args.db)
    n = refresh_manual_offers(con, manual_rows, catalog)
    print(f"Wrote {n} manually-researched prices into {args.db} "
          f"(as retailer = supplier name, distributor = 'manual_entry')")

    write_report(manual_rows, catalog, args.out)
    print(f"Wrote: {args.out}")


if __name__ == "__main__":
    main()
