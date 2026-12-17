"""Distributor vs retail price report.

Run this after downloading a fresh petcompare.db from GitHub Actions, with
your distributor catalog Excel sitting in the same folder.

    python distributor_report.py
    python distributor_report.py --db petcompare.db --catalog Book.xlsx
    python distributor_report.py --retailers Kohepets Polypet Pawpy Kisses

What it does, every time you run it:
  1. Reads the distributor catalog Excel (SKU, Distributor, Brand/Range,
     Product Description, Category, Pack Config, Units/Case, Unit Cost,
     Case Cost).
  2. Writes/refreshes those rows into petcompare.db's `offers` table under
     each distributor's own name (e.g. "LGC", "CSL"), so they show up in the
     main app's Stockists tab too. Safe to re-run: old distributor rows are
     replaced, not duplicated.
  3. Fuzzy-matches each catalog item against your chosen retailers' crawled
     listings (same brand, close pack weight, similar wording) and writes
     two Excel reports:
       - distributor_prices_by_pack.xlsx   (catalog items, priced by pack/case)
       - retail_price_check.xlsx           (catalog items vs retailer prices)

Needs: pip install openpyxl  (pandas/rapidfuzz not required)
"""

import argparse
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


# --------------------------------------------------------------------------
# Self-contained copies of the parsing logic from petcompare/normalize.py and
# petcompare/match.py, so this script has no import dependency on the rest
# of the project and can be dropped in or moved freely.
# --------------------------------------------------------------------------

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
    "Royal Canin", "Hill's Prescription Diet", "Hill's Science Diet", "Hill's",
    "Purina Pro Plan", "Pro Plan", "Purina ONE", "Purina",
    "Orijen", "Acana", "Taste of the Wild", "Wellness CORE", "Wellness",
    "Ziwipeak", "ZiwiPeak", "Ziwi Peak", "Ziwi", "Instinct",
    "Applaws", "Almo Nature", "Schesir", "Monge", "Farmina",
    "Canidae", "Merrick", "Blue Buffalo", "Nutro", "Iams", "Eukanuba",
    "Fussie Cat", "Sheba", "Whiskas", "Pedigree", "Cesar", "Friskies",
    "Fancy Feast Royale", "Fancy Feast Inspirations", "Fancy Feast Broths",
    "Fancy Feast", "Felix", "Beneful", "Beggin'",
    "Kit Cat", "Aatas Cat", "Absolute Holistic", "Absolute Bites",
    "Nurture Pro", "Addiction", "SmartHeart", "ProBalance", "ProDiet",
]
BRAND_ALIASES = {
    "SmartHeart": ["Smart Heart", "Smart-Heart"],
    "ProBalance": ["Pro Balance", "Pro-Balance"],
    "ProDiet": ["Pro Diet", "Pro-Diet"],
    "Hill's Science Diet": ["Hills Science Diet"],
    "Hill's": ["Hills"],
}

NOISE = {"food", "foods", "formula", "recipe", "flavour", "flavor", "natural",
         "premium", "pouch", "pouches", "can", "cans", "tin", "tins", "tray",
         "trays", "pack", "packs", "bundle", "set", "with", "and", "for",
         "the", "in", "x", "of", "adult", "kitten", "puppy", "wet", "dry"}


def parse_pack(title: str):
    m = _SINGLE.search(title or "")
    if m:
        return round(float(m.group(1)) * UNIT_TO_G[m.group(2).lower()], 3)
    return None


def guess_brand(title: str):
    candidates = []
    for canon in KNOWN_BRANDS:
        names = [canon] + BRAND_ALIASES.get(canon, [])
        for n in names:
            pat = re.compile(r"(?<!\w)" + re.escape(n).replace(r"\ ", r"\s+")
                             + r"(?!\w)", re.I)
            if pat.search(title or ""):
                candidates.append((len(n), canon))
    if candidates:
        return max(candidates)[1]
    return None


def clean_title(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", t)
    t = re.sub(rf"\d+(?:\.\d+)?\s*(?:{_UNITS})\b", " ", t)
    t = re.sub(r"[''`]", "", t)
    t = re.sub(r"[^a-z0-9&+ ]", " ", t)
    return " ".join(w for w in t.split() if w not in NOISE and len(w) > 1)


def token_set_ratio(a: str, b: str) -> float:
    ta, tb = set(a.split()), set(b.split())
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    overlap = inter / min(len(ta), len(tb))
    jaccard = inter / len(ta | tb)
    return 100.0 * (0.5 * overlap + 0.5 * jaccard)


def price_per_kg(price, total_grams):
    if not price or not total_grams:
        return None
    return round(price / (total_grams / 1000.0), 2)


# --------------------------------------------------------------------------

def read_catalog(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    header = [str(h).strip() for h in rows[0]]

    def col(name):
        return header.index(name)

    out = []
    for r in rows[1:]:
        if r[0] is None:
            continue
        out.append({
            "distributor": r[col("Distributor")],
            "sku": str(r[col("SKU Code")]),
            "brand_range": r[col("Brand / Range")],
            "title": r[col("Product Description")],
            "category": r[col("Category")],
            "pack_config": r[col("Pack Config")],
            "units_per_case": r[col("Units / Case")],
            "unit_cost": r[col("Unit Cost (Ex-GST)")],
            "case_cost": r[col("Case Cost (Ex-GST)")],
        })
    return out


def refresh_distributor_offers(con, catalog):
    distributors = sorted({c["distributor"] for c in catalog})
    con.execute(f"DELETE FROM offers WHERE retailer IN "
                f"({','.join('?' * len(distributors))})", distributors)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cols = ["captured_at", "retailer", "retailer_domain", "product_url", "sku",
            "title", "brand", "distributor", "species", "subclass",
            "formulation", "protein", "pack_grams", "pack_count",
            "total_grams", "price", "currency", "price_per_kg", "in_stock",
            "image"]
    rows = []
    for c in catalog:
        title = c["title"]
        grams = parse_pack(title)
        brand = guess_brand(title) or c["brand_range"]
        price = round(float(c["unit_cost"]), 2)
        rows.append((
            now, c["distributor"], "distributor-catalog.local",
            f"catalog://{c['distributor']}/{c['sku']}", c["sku"], title.strip(),
            brand, c["distributor"], None, None, "", "", grams, 1, grams,
            price, "SGD", price_per_kg(price, grams), 1, None,
        ))
    sql = f"INSERT OR IGNORE INTO offers ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    con.executemany(sql, rows)
    con.commit()
    return len(rows)


def match_against_retailers(con, catalog, retailers, threshold=70):
    results = []
    for c in catalog:
        title = c["title"]
        brand = guess_brand(title) or c["brand_range"]
        grams = parse_pack(title)
        title_clean = clean_title(title)

        placeholders = ",".join("?" * len(retailers))
        cur = con.execute(f"""
            SELECT retailer, title, price, price_per_kg, total_grams
            FROM offers
            WHERE brand = ? AND retailer IN ({placeholders}) AND in_stock = 1
              AND price > 0
              AND lower(title) NOT LIKE '%free sample%'
              AND lower(title) NOT LIKE '%trial pack%'
        """, [brand] + retailers)
        candidates = cur.fetchall()

        best = {}
        for retailer, cand_title, price, ppk, total_grams in candidates:
            score = token_set_ratio(title_clean, clean_title(cand_title))
            if grams and total_grams:
                if abs(total_grams - grams) / grams > 0.15:
                    score -= 25
            if retailer not in best or score > best[retailer][0]:
                best[retailer] = (score, cand_title, price)

        row = {"sku": c["sku"], "brand": brand, "title": title,
               "pack_config": c["pack_config"],
               "units_per_case": c["units_per_case"],
               "unit_cost": c["unit_cost"], "case_cost": c["case_cost"],
               "pack_grams": grams}
        for r in retailers:
            if r in best and best[r][0] >= threshold:
                row[r + "_price"] = best[r][2]
                row[r + "_match"] = best[r][1]
                row[r + "_score"] = round(best[r][0], 1)
            else:
                row[r + "_price"] = None
                row[r + "_match"] = ""
                row[r + "_score"] = round(best[r][0], 1) if r in best else None
        results.append(row)
    return results


def write_pack_report(catalog, out_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Distributor Prices by Pack"
    headers = ["SKU", "Distributor", "Brand", "Product", "Pack config (case)",
               "Units/case", "Unit cost (ex-GST)", "Case cost (ex-GST)",
               "Price per kg"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", wrap_text=True)

    for c in catalog:
        grams = parse_pack(c["title"])
        ppk = price_per_kg(float(c["unit_cost"]), grams)
        ws.append([c["sku"], c["distributor"], guess_brand(c["title"]) or c["brand_range"],
                   c["title"], c["pack_config"], c["units_per_case"],
                   c["unit_cost"], c["case_cost"], ppk])

    for i, w in enumerate([13, 11, 13, 42, 15, 10, 14, 14, 11], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    wb.save(out_path)


def write_retail_check(results, retailers, out_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Retail Price Check"
    headers = ["SKU", "Brand", "Distributor product"]
    for r in retailers:
        headers += [f"{r} price", f"{r} matched listing"]
    headers.append("Notes")
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", wrap_text=True)

    found_fill = PatternFill("solid", fgColor="E2F0D9")
    not_found_fill = PatternFill("solid", fgColor="FCE4E4")

    for row in results:
        notes = []
        if all(row[r + "_price"] is None for r in retailers):
            notes.append("Not stocked at any listed retailer (or no confident match)")
        line = [row["sku"], row["brand"], row["title"]]
        for r in retailers:
            price = row[r + "_price"]
            line += [price if price is not None else "Not found", row[r + "_match"]]
        line.append("; ".join(notes))
        ws.append(line)
        rr = ws.max_row
        col = 4
        for r in retailers:
            ws.cell(rr, col).fill = found_fill if row[r + "_price"] is not None else not_found_fill
            col += 2

    widths = [13, 13, 42] + [12, 42] * len(retailers) + [35]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    wb.save(out_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="petcompare.db")
    ap.add_argument("--catalog", default="Book.xlsx")
    ap.add_argument("--retailers", nargs="+", default=["Kohepets", "Polypet"])
    ap.add_argument("--threshold", type=float, default=70,
                    help="Minimum match score (0-100) to count as found")
    ap.add_argument("--out-dir", default=".")
    args = ap.parse_args()

    print(f"Reading catalog: {args.catalog}")
    catalog = read_catalog(args.catalog)
    print(f"  {len(catalog)} catalog items")

    con = sqlite3.connect(args.db)
    print(f"Refreshing distributor rows in {args.db} ...")
    n = refresh_distributor_offers(con, catalog)
    print(f"  {n} distributor rows written")

    print(f"Matching against: {', '.join(args.retailers)} (threshold {args.threshold})")
    results = match_against_retailers(con, catalog, args.retailers, args.threshold)
    for r in args.retailers:
        found = sum(1 for row in results if row[r + "_price"] is not None)
        print(f"  {r}: {found}/{len(results)} matched")

    pack_path = f"{args.out_dir}/distributor_prices_by_pack.xlsx"
    retail_path = f"{args.out_dir}/retail_price_check.xlsx"
    write_pack_report(catalog, pack_path)
    write_retail_check(results, args.retailers, retail_path)
    print(f"\nWrote: {pack_path}")
    print(f"Wrote: {retail_path}")


if __name__ == "__main__":
    main()
