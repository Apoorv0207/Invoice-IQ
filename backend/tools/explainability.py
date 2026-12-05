"""
Explainability Layer — generates human-readable reasoning for every AI decision.

Stored per invoice so users can always ask "why did this happen?"
"""

from datetime import datetime
import config
from services.mongodb import explainability_col
from tools.duplicate_detector import DUPLICATE_CANDIDATE_STATUSES


async def store_explanations(invoice_id: str, explanations: list):
    """Persist all explanations for an invoice to MongoDB."""
    col = explainability_col()
    await col.update_one(
        {"invoice_id": invoice_id},
        {"$set": {
            "invoice_id": invoice_id,
            "explanations": explanations,
            "created_at": datetime.utcnow()
        }},
        upsert=True
    )


async def get_explanations(invoice_id: str) -> list:
    """Retrieve all explanations for an invoice."""
    col = explainability_col()
    doc = await col.find_one({"invoice_id": invoice_id})
    return doc.get("explanations", []) if doc else []


def explain_extraction(extracted_data: dict, few_shot_count: int) -> dict:
    """Generate explanation for the extraction decision."""
    confidence = extracted_data.get("confidence_score", 0)
    vendor = extracted_data.get("vendor_name", "Unknown vendor")
    field_count = sum(1 for v in extracted_data.values() if v is not None)

    reasons = [
        f"{config.GEMINI_MODEL} processed the document and returned {field_count} fields",
        f"Model self-reported confidence: {confidence}%",
    ]
    if few_shot_count > 0:
        reasons.append(f"Used {few_shot_count} historical example(s) from vendor memory for '{vendor}'")
    else:
        reasons.append("Read without vendor examples (they are added only when a known vendor's first read is below the auto-approve threshold)")

    missing = [k for k, v in extracted_data.items()
               if v is None and k in ["vendor_name", "invoice_number", "total_amount", "invoice_date"]]
    if missing:
        reasons.append(f"Critical fields not found: {', '.join(missing)}")

    return {
        "decision": "Invoice Extraction",
        "output": f"Extracted {field_count} fields from document",
        "confidence": round(confidence / 100, 2),
        "reason": reasons
    }


def explain_math_validation(math_result: dict) -> dict:
    """Generate explanation for math validation decision."""
    valid = math_result.get("math_valid", True)
    discrepancy = math_result.get("discrepancy")
    line_errors = math_result.get("line_item_errors", [])

    reasons = ["Performed deterministic arithmetic check (no AI involved)"]
    if valid:
        reasons.append("All line items × quantities match their stated totals")
        reasons.append("Sum of line items + tax equals invoice total ✓")
    else:
        if line_errors:
            reasons.append(f"{len(line_errors)} line item(s) have arithmetic errors")
        if discrepancy:
            reasons.append(f"Total discrepancy of ₹{discrepancy} detected")

    return {
        "decision": "Math Validation",
        "output": "PASS" if valid else f"FAIL — ₹{discrepancy or 'line item'} mismatch",
        "confidence": 1.0,  # Always deterministic
        "reason": reasons
    }


def explain_duplicate_check(dup_result: dict) -> dict:
    """Generate explanation for duplicate detection decision."""
    is_dup = dup_result.get("is_duplicate", False)
    dup_id = dup_result.get("duplicate_invoice_id")

    reasons = [
        "Matched invoice_number + vendor_name (exact, case-insensitive) + total_amount (±1)",
        f"Searched all past invoices with status {', '.join(DUPLICATE_CANDIDATE_STATUSES)}"
    ]
    if is_dup:
        reasons.append(f"Matching invoice found with ID: {dup_id}")
        reasons.append("Invoice flagged to prevent double payment")
    else:
        reasons.append("No matching invoice found in history ✓")

    return {
        "decision": "Duplicate Detection",
        "output": f"DUPLICATE FOUND (ID: {dup_id})" if is_dup else "No duplicate",
        "confidence": 1.0,
        "reason": reasons
    }


def explain_po_match(po_result: dict) -> dict:
    """Generate explanation for PO matching decision."""
    status = po_result.get("po_status", "MISSING")
    mismatches = po_result.get("mismatches", [])
    po_num = po_result.get("po_number", "unknown")

    reasons = [f"Searched MongoDB for PO matching PO# '{po_num}'" if po_num else "Invoice cites no PO number"]

    if status == "MISSING" and po_num:
        reasons.append("No matching Purchase Order found in database")
        reasons.append("Invoice cannot be verified against a PO")
    elif status == "MISSING":
        reasons.append("No PO check performed; confidence is not capped for this")
    elif status == "PASS":
        reasons.append(f"PO {po_num} found and matched")
        reasons.append(f"All fields within {config.PO_MATCH_TOLERANCE_PERCENT:g}% tolerance threshold ✓")
    else:
        reasons.append(f"PO {po_num} found but {len(mismatches)} field(s) exceeded tolerance")
        for m in mismatches:
            reasons.append(
                f"  • {m['field']}: invoice={m['invoice_value']}, PO={m['po_value']} "
                f"({m['difference_percent']}% variance)"
            )

    return {
        "decision": "PO Matching",
        "output": status,
        "confidence": 1.0,
        "reason": reasons
    }


def explain_gl_assignment(line_item_description: str, gl_result: dict) -> dict:
    """Generate explanation for a single GL code assignment."""
    gl_code = gl_result.get("gl_code", "9999")
    gl_desc = gl_result.get("gl_description", "Unclassified")
    confidence = gl_result.get("confidence", 0)
    category = gl_result.get("category", "Unknown")

    reasons = [
        f"Embedded line item description using {config.EMBEDDING_MODEL}",
        "Searched the GL code chart with MongoDB Atlas Vector Search",
        f"Semantic similarity score: {confidence}%",
        f"Matched category: {category}",
    ]
    if confidence >= 85:
        reasons.append("High similarity — confident assignment")
    elif confidence >= 60:
        reasons.append("Moderate similarity — review recommended")
    else:
        reasons.append("Low similarity — manual GL assignment advised")

    return {
        "decision": "GL Assignment",
        "output": f"{gl_code} — {gl_desc}",
        "confidence": round(confidence / 100, 2),
        "reason": reasons,
        "metadata": {
            "line_item": line_item_description,
            "gl_code": gl_code,
            "gl_description": gl_desc
        }
    }


def explain_confidence_routing(score: float, status: str, flagged_fields: list, reason: str) -> dict:
    """Generate explanation for the final routing decision."""
    reasons = [
        f"Final confidence score computed: {score}%",
        f"Auto-approve threshold: ≥{95}%",
        f"Flag threshold: ≥{75}%",
    ]
    if flagged_fields:
        reasons.append(f"Fields that lowered score: {', '.join(flagged_fields)}")
    reasons.append(reason)

    return {
        "decision": "Confidence Routing",
        "output": status,
        "confidence": round(score / 100, 2),
        "reason": reasons
    }


def explain_self_correction(attempts: int, feedback_history: list, math_valid: bool) -> dict:
    """Explain the extract → validate → re-extract loop."""
    reasons = [f"Extraction ran {attempts} time(s)"]
    for i, fb in enumerate(feedback_history, 1):
        reasons.append(f"Retry {i} feedback: {fb[:300]}")
    reasons.append(
        "Math passed after self-correction" if math_valid
        else "Math still fails with the same printed values — likely an error on the document itself"
    )
    return {
        "decision": "Self-Correction",
        "output": "Corrected" if math_valid else "Kept printed values",
        "confidence": 1.0 if math_valid else 0.5,
        "reason": reasons,
    }


def explain_exception_agent(problems: list, result: dict) -> dict:
    """Explain what the exception agent investigated and proposed."""
    reasons = [f"Problem: {p}" for p in problems]
    for s in result.get("steps", []):
        reasons.append(f"Tool {s['tool']}({', '.join(f'{k}={v}' for k, v in s['args'].items())}) → {s['returned']}")
    if result.get("po_number"):
        reasons.append(f"Proposed PO: {result['po_number']}")
    for a in result.get("gl_assignments", []):
        reasons.append(f"Line {a['line_index']}: GL {a['gl_code']} — {a['reason']}")
    reasons.append(result.get("summary") or "")
    reasons.append("Agent decisions are capped below auto-approve — a human confirms them")
    return {
        "decision": "Exception Agent",
        "output": "Resolution proposed" if result.get("resolved") else "Unresolved",
        "confidence": 0.9 if result.get("resolved") else 0.3,
        "reason": [r for r in reasons if r],
    }
