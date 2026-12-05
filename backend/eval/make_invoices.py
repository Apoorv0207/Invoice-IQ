"""
Synthetic invoice generator with ground truth.

6 vendors × 5 invoices, each vendor with its own layout, date format, number
format and tax label — so extraction is non-trivial and repeat vendors are a
real test of vendor memory. 3 invoices carry a printed math error (the
vendor's mistake) that must NOT be auto-approved.

Deterministic (seeded). Run:  cd backend && python eval/make_invoices.py
Writes eval/dataset/*.png + eval/dataset/labels.json
"""

import json
import os
import random
from datetime import date, timedelta

from PIL import Image, ImageDraw, ImageFont

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dataset")

VENDORS = [
    {"name": "Sharma Stationers", "gstin": "07AAKPS1234F1Z5", "date_fmt": "%d/%m/%Y", "inr": True,
     "tax": "CGST 9% + SGST 9%", "rate": 18, "inv": "SS/{y}/{n:04d}", "layout": "left",
     "items": [("A4 copier paper (ream of 500)", 280, "5005"), ("Printer toner cartridge HP 88A", 3450, "5005"),
               ("Ball pens (box of 50)", 400, "5005"), ("Visiting cards printing (box of 100)", 650, "5016")]},
    {"name": "TechNova IT Solutions Pvt Ltd", "gstin": "29AACCT5678K1Z2", "date_fmt": "%d-%b-%Y", "inr": False,
     "tax": "IGST @ 18%", "rate": 18, "inv": "TN-{n:05d}", "layout": "right",
     "items": [("Dell Latitude 5440 laptop", 68500, "1008"), ("Annual maintenance contract - servers", 42000, "5007"),
               ("Microsoft 365 Business licence (annual)", 7800, "5010"), ("24-port network switch", 15400, "1008")]},
    {"name": "SwiftMove Logistics", "gstin": "27AAFCS9012M1Z8", "date_fmt": "%d.%m.%Y", "inr": True,
     "tax": "GST 18%", "rate": 18, "inv": "SML{n:06d}", "layout": "left",
     "items": [("Courier charges - outward shipments", 180, "5013"), ("Inbound freight from supplier", 5200, "4003"),
               ("Corrugated packing cartons", 45, "4002")]},
    {"name": "GreenLeaf Caterers", "gstin": "07AGLPC3456Q1Z1", "date_fmt": "%B %d, %Y", "inr": False,
     "tax": "GST 5%", "rate": 5, "inv": "GLC-{y}-{n:03d}", "layout": "center",
     "items": [("Staff lunch - per plate", 220, "5015"), ("Tea and snacks for meeting", 85, "5015"),
               ("Office cleaning service (monthly)", 9500, "5014")]},
    {"name": "Prime Realty Leasing LLP", "gstin": "06AAPFP7890R1Z4", "date_fmt": "%d/%m/%y", "inr": True,
     "tax": "CGST 9% + SGST 9%", "rate": 18, "inv": "PRL/{n:03d}/{y}", "layout": "right",
     "items": [("Office rent - 2nd floor, Sector 44", 145000, "5002"), ("Common area maintenance charges", 12500, "5007"),
               ("Electricity reimbursement (sub-meter)", 18400, "5003")]},
    {"name": "BrightAds Media", "gstin": "27AABCB2345T1Z9", "date_fmt": "%d %b %Y", "inr": False,
     "tax": "IGST 18%", "rate": 18, "inv": "BAM-{n:04d}", "layout": "center",
     "items": [("Google Ads campaign management", 25000, "5009"), ("Social media content package", 18000, "5009"),
               ("Product brochure printing (1000 pcs)", 14, "5016")]},
]
PER_VENDOR = 5
MATH_ERRORS = {(0, 3), (2, 2), (4, 4)}  # (vendor index, invoice index) with a printed total error
W, H = 1240, 1754  # A4 @ 150 dpi


def money(x: float, inr: bool) -> str:
    whole, frac = f"{x:.2f}".split(".")
    if not inr or len(whole) <= 3:
        return f"{int(whole):,}.{frac}"
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups + [tail]) + "." + frac


def font(size: int):
    return ImageFont.load_default(size=size)


def render(v: dict, inv: dict, path: str):
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    big, mid, small = font(40), font(24), font(20)
    x = {"left": 80, "right": 640, "center": 360}[v["layout"]]

    d.text((x, 70), v["name"], fill="black", font=big)
    d.text((x, 125), f"GSTIN: {v['gstin']}", fill="#333", font=small)
    d.text((x, 150), "Plot 12, Industrial Area, New Delhi 110020", fill="#333", font=small)
    title_x, meta_x = (760, 80) if v["layout"] == "right" else (80, 760)
    d.text((title_x, 230), "TAX INVOICE", fill="black", font=mid)
    d.text((meta_x, 230), f"Invoice No: {inv['printed_number']}", fill="black", font=small)
    d.text((meta_x, 260), f"Date: {inv['printed_date']}", fill="black", font=small)
    d.text((meta_x, 290), "Terms: Net 30", fill="black", font=small)
    d.text((80, 340), "Bill To: Acme Manufacturing Pvt Ltd, Gurugram", fill="black", font=small)

    y = 400
    d.line([(80, y), (1160, y)], fill="black", width=2)
    cols = [(90, "Description"), (700, "Qty"), (820, "Rate"), (1000, "Amount")]
    for cx, label in cols:
        d.text((cx, y + 10), label, fill="black", font=small)
    y += 45
    d.line([(80, y), (1160, y)], fill="black", width=1)
    for it in inv["line_items"]:
        y += 15
        d.text((90, y), it["description"], fill="black", font=small)
        d.text((700, y), f"{it['quantity']:g}", fill="black", font=small)
        d.text((820, y), money(it["unit_price"], v["inr"]), fill="black", font=small)
        d.text((1000, y), money(it["total"], v["inr"]), fill="black", font=small)
        y += 30
    d.line([(80, y + 10), (1160, y + 10)], fill="black", width=1)

    y += 30
    for label, val in [("Sub Total", inv["subtotal"]), (v["tax"], inv["tax_amount"]),
                       ("Grand Total (INR)", inv["printed_total"])]:
        d.text((700, y), label, fill="black", font=small)
        d.text((1000, y), money(val, v["inr"]), fill="black", font=small)
        y += 35
    d.text((80, H - 160), "Bank: HDFC Bank, A/c 50200012345678, IFSC HDFC0001234", fill="#333", font=small)
    d.text((80, H - 120), "This is a computer generated invoice.", fill="#777", font=small)

    if v["layout"] == "center":  # light scan skew for some vendors
        img = img.rotate(0.6, expand=False, fillcolor="white")
    img.save(path, optimize=True)


def make():
    rng = random.Random(42)
    os.makedirs(OUT, exist_ok=True)
    labels = []
    start = date(2026, 1, 5)
    for vi, v in enumerate(VENDORS):
        for k in range(PER_VENDOR):
            day = start + timedelta(days=7 * k + vi)
            n = 100 + 17 * k + vi
            items = []
            for desc, price, gl in rng.sample(v["items"], rng.randint(1, min(3, len(v["items"])))):
                qty = rng.choice([1, 2, 3, 5, 10, 25, 50]) if price < 1000 else rng.choice([1, 2])
                items.append({"description": desc, "quantity": qty, "unit_price": float(price),
                              "total": round(qty * price, 2), "gl_code": gl})
            subtotal = round(sum(i["total"] for i in items), 2)
            tax = round(subtotal * v["rate"] / 100, 2)
            total = round(subtotal + tax, 2)
            math_error = (vi, k) in MATH_ERRORS
            inv = {
                "file": f"{vi}{k}_{v['name'].split()[0].lower()}.png",
                "vendor_name": v["name"],
                "invoice_number": v["inv"].format(y=day.year, n=n),
                "invoice_date": day.isoformat(),
                "line_items": items,
                "subtotal": subtotal, "tax_amount": tax, "total_amount": total,
                "doc_math_error": math_error,
                # what's printed (the truth an extractor should read)
                "printed_number": v["inv"].format(y=day.year, n=n),
                "printed_date": day.strftime(v["date_fmt"]),
                "printed_total": round(total + 1000, 2) if math_error else total,
            }
            if math_error:
                inv["total_amount"] = inv["printed_total"]  # correct extraction = printed value
            render(v, inv, os.path.join(OUT, inv["file"]))
            labels.append(inv)

    # Interleave by date so each vendor's first invoice comes before its repeats.
    labels.sort(key=lambda l: l["invoice_date"])
    with open(os.path.join(OUT, "labels.json"), "w", encoding="utf-8") as f:
        json.dump(labels, f, indent=1)
    print(f"Wrote {len(labels)} invoices to {OUT}")


if __name__ == "__main__":
    make()
