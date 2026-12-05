"""
Eval — runs the real pipeline (Gemini + Atlas Vector Search) on the synthetic
dataset and scores it against ground truth.

    cd backend
    python eval/make_invoices.py          # once: builds eval/dataset/
    python eval/run_eval.py               # both modes: no-memory vs memory
    python eval/run_eval.py --mode memory --limit 10

Needs GEMINI_API_KEY and MONGODB_URI (GL codes seeded + vector index) in .env.
Uses an in-memory checkpointer and doesn't write invoices or explanations.
"Memory" mode simulates a human approving each invoice with the correct data
(store_vendor_example), so later invoices from the same vendor get few-shot
examples — this is what measures the vendor-memory claim.

Writes eval/results/<timestamp>.json and prints a summary table.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agents.invoice_agent as ia  # noqa: E402
from services.mongodb import vendor_memory_col  # noqa: E402
from services.vendor_memory import _normalize, store_vendor_example  # noqa: E402

DATASET = os.path.join(HERE, "dataset")
FIELDS = ("vendor_name", "invoice_number", "invoice_date", "subtotal", "tax_amount", "total_amount", "line_count")


# ─── Scoring (pure) ───────────────────────────────────────
def _norm_text(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _num_eq(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) <= 0.5
    except (TypeError, ValueError):
        return False


def score_invoice(pred: dict, gt: dict) -> dict:
    """Field-level correctness of one extraction vs ground truth."""
    pred = pred or {}
    pv, gv = _norm_text(pred.get("vendor_name")), _norm_text(gt["vendor_name"])
    pred_items = pred.get("line_items") or []
    fields = {
        "vendor_name": bool(pv) and (pv == gv or pv in gv or gv in pv),
        "invoice_number": _norm_text(pred.get("invoice_number")) == _norm_text(gt["invoice_number"]),
        "invoice_date": pred.get("invoice_date") == gt["invoice_date"],
        "subtotal": _num_eq(pred.get("subtotal"), gt["subtotal"]),
        "tax_amount": _num_eq(pred.get("tax_amount"), gt["tax_amount"]),
        "total_amount": _num_eq(pred.get("total_amount"), gt["total_amount"]),
        "line_count": len(pred_items) == len(gt["line_items"]),
    }
    gl = [
        {"correct": i < len(pred_items) and pred_items[i].get("gl_code") == it["gl_code"],
         "score": pred_items[i].get("gl_confidence") if i < len(pred_items) else None,
         "by_agent": i < len(pred_items) and pred_items[i].get("gl_source") == "exception_agent"}
        for i, it in enumerate(gt["line_items"])
    ]
    exact = all(fields.values())
    # "correct" = what an approver would post: every field AND every GL code right.
    return {"fields": fields, "exact": exact, "gl": gl, "correct": exact and all(g["correct"] for g in gl)}


def summarize(rows: list) -> dict:
    def pct(n, d):
        return round(100 * n / d, 1) if d else None

    n = len(rows)
    gl = [g for r in rows for g in r["score"]["gl"]]
    auto = [r for r in rows if r["status"] == "auto_approved"]
    first = [r for r in rows if not r["repeat_vendor"]]
    repeat = [r for r in rows if r["repeat_vendor"]]
    bands = {}
    for lo, hi in [(0, 80), (80, 85), (85, 90), (90, 101)]:
        b = [g for g in gl if not g["by_agent"] and g["score"] is not None and lo <= g["score"] < hi]
        bands[f"{lo}-{min(hi, 100)}"] = {"n": len(b), "accuracy": pct(sum(g["correct"] for g in b), len(b))}

    return {
        "invoices": n,
        "field_accuracy": {f: pct(sum(r["score"]["fields"][f] for r in rows), n) for f in FIELDS},
        "exact_extraction": pct(sum(r["score"]["exact"] for r in rows), n),
        "exact_first_seen_vendor": pct(sum(r["score"]["exact"] for r in first), len(first)),
        "exact_repeat_vendor": pct(sum(r["score"]["exact"] for r in repeat), len(repeat)),
        "avg_confidence_first_seen": round(sum(r["confidence"] for r in first) / len(first), 1) if first else None,
        "avg_confidence_repeat": round(sum(r["confidence"] for r in repeat) / len(repeat), 1) if repeat else None,
        "gl_accuracy": pct(sum(g["correct"] for g in gl), len(gl)),
        "gl_accuracy_by_score_band": bands,
        "fully_correct": pct(sum(r["score"]["correct"] for r in rows), n),
        "auto_approve_rate": pct(len(auto), n),
        # The number that matters: of what we auto-approved, how much was fully right
        # (fields AND GL codes)? The fields-only figure is kept for comparison.
        "auto_approve_precision": pct(sum(r["score"]["correct"] for r in auto), len(auto)),
        "auto_approve_precision_fields_only": pct(sum(r["score"]["exact"] for r in auto), len(auto)),
        "unsafe_auto_approvals": sum(1 for r in auto if not r["score"]["correct"] or r["doc_math_error"]),
        "doc_math_errors_caught": f'{sum(1 for r in rows if r["doc_math_error"] and r["status"] != "auto_approved")}'
                                  f'/{sum(1 for r in rows if r["doc_math_error"])}',
        "self_correction_runs": sum(1 for r in rows if r["attempts"] > 1),
        "exception_agent_runs": sum(1 for r in rows if r["agent_ran"]),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in rows) / n) if n else None,
    }


# ─── Run ──────────────────────────────────────────────────
async def reset_memory(labels):
    keys = list({_normalize(l["vendor_name"]) for l in labels})
    await vendor_memory_col().delete_many({"vendor_key": {"$in": keys}})


async def run_mode(labels: list, use_memory: bool, run_id: str) -> list:
    await reset_memory(labels)
    agent = ia.build_invoice_agent()  # in-memory checkpoints
    seen, rows = set(), []
    for i, gt in enumerate(labels):
        with open(os.path.join(DATASET, gt["file"]), "rb") as f:
            data = f.read()
        t0 = time.time()
        try:
            state = await ia.run_invoice_agent(data, "image/png", f"eval-{run_id}-{i}", agent=agent)
            error = state.get("error")
        except Exception as e:
            state, error = {}, f"{type(e).__name__}: {e}"
        pred = dict(state.get("extracted_data") or {})
        if state.get("enriched_line_items"):
            pred["line_items"] = state["enriched_line_items"]
        row = {
            "file": gt["file"], "vendor": gt["vendor_name"], "repeat_vendor": gt["vendor_name"] in seen,
            "doc_math_error": gt["doc_math_error"], "status": state.get("final_status", "error"),
            "confidence": state.get("final_confidence") or 0, "attempts": state.get("extract_attempts", 0),
            "agent_ran": bool(state.get("exception_result")), "latency_ms": round((time.time() - t0) * 1000),
            "error": error, "score": score_invoice(pred, gt),
        }
        rows.append(row)
        seen.add(gt["vendor_name"])
        mark = "✓" if row["score"]["exact"] else "✗"
        wrong = [f for f, ok in row["score"]["fields"].items() if not ok]
        print(f"  {mark} {gt['file']:<22} {row['status']:<16} {row['confidence']:>5}  "
              f"{'wrong: ' + ', '.join(wrong) if wrong else ''}{' ERROR ' + error if error else ''}")
        if use_memory:  # simulate the human approving the correct data
            hint = f"Invoice #{gt['invoice_number']} dated {gt['invoice_date']}"
            await store_vendor_example(gt["vendor_name"], hint, {k: gt[k] for k in gt if not k.startswith("printed")})
    return rows


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["both", "memory", "no-memory"], default="both")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    labels_path = os.path.join(DATASET, "labels.json")
    if not os.path.exists(labels_path):
        sys.exit("No dataset — run: python eval/make_invoices.py")
    with open(labels_path, encoding="utf-8") as f:
        labels = json.load(f)
    if args.limit:
        labels = labels[: args.limit]

    async def no_store(*a, **k):
        return None
    ia.store_explanations = no_store  # keep eval runs out of the app's collections

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    modes = {"both": [False, True], "memory": [True], "no-memory": [False]}[args.mode]
    results = {}
    for use_memory in modes:
        name = "memory" if use_memory else "no_memory"
        print(f"\n▶ {name} ({len(labels)} invoices)")
        rows = await run_mode(labels, use_memory, f"{run_id}-{name}")
        results[name] = {"summary": summarize(rows), "rows": rows}
    await reset_memory(labels)

    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    out = os.path.join(HERE, "results", f"{run_id}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=1, default=str)

    print("\n" + "─" * 64)
    names = list(results)
    print(f"{'metric':<32}" + "".join(f"{n:>16}" for n in names))
    for key in results[names[0]]["summary"]:
        vals = [results[n]["summary"][key] for n in names]
        if isinstance(vals[0], dict):
            for sub in vals[0]:
                cells = [f"{v[sub]['accuracy']}% n={v[sub]['n']}" if isinstance(v[sub], dict) else str(v[sub])
                         for v in vals]
                print(f"  {key[:14] + '.' + sub:<30}" + "".join(f"{c:>16}" for c in cells))
        else:
            print(f"{key:<32}" + "".join(f"{str(v):>16}" for v in vals))
    print(f"\nSaved {out}")


if __name__ == "__main__":
    asyncio.run(main())
