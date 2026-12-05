from fastapi import APIRouter, HTTPException
from bson import ObjectId
from datetime import datetime
from pydantic import BaseModel
from typing import Optional

from services.mongodb import invoices_col
from agents.invoice_agent import apply_review, resume_review

router = APIRouter(prefix="/api", tags=["review"])

REVIEWABLE = ["flagged", "review_required"]
NUMERIC_FIELDS = {"total_amount", "tax_amount", "subtotal"}


def _to_number(field: str, value):
    """Edited amounts arrive as strings from the inline editor; store numbers."""
    if field not in NUMERIC_FIELDS or value is None or isinstance(value, (int, float)):
        return value
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"'{field}' must be a number, got '{value}'")


def _normalize(data: Optional[dict]) -> Optional[dict]:
    return {k: _to_number(k, v) for k, v in data.items()} if data else data


class ReviewPayload(BaseModel):
    action: str  # "approve" | "reject"
    corrected_data: Optional[dict] = None
    reviewer: Optional[str] = "human"


@router.patch("/invoices/{invoice_id}/review")
async def review_invoice(invoice_id: str, payload: ReviewPayload):
    """
    Human decision on a flagged / review_required invoice. Resumes its paused
    LangGraph run (human_review → learn); invoices without a paused run
    (processed before checkpointing) go through the same learning step directly.
    Anything else (already approved, rejected, auto-approved) → 409.
    """
    col = invoices_col()
    try:
        oid = ObjectId(invoice_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid invoice ID")

    if payload.action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'")

    corrected = _normalize(payload.corrected_data)

    # Atomically claim the invoice so a double click or a second reviewer can't
    # approve it twice (or flip a rejection into an approval).
    doc = await col.find_one_and_update(
        {"_id": oid, "status": {"$in": REVIEWABLE}},
        {"$set": {"status": "reviewing", "updated_at": datetime.utcnow()}},
    )
    if not doc:
        current = await col.find_one({"_id": oid}, {"status": 1})
        if not current:
            raise HTTPException(status_code=404, detail="Invoice not found")
        raise HTTPException(status_code=409, detail=f"Invoice is '{current.get('status')}', not awaiting review")

    # Inline edits overwrite extracted_data, so compare against the pre-edit copy.
    original_data = doc.get("original_extracted_data") or doc.get("extracted_data") or {}
    review = {"action": payload.action, "original_data": original_data,
              "corrected_data": corrected, "reviewer": payload.reviewer}

    try:
        final_state = await resume_review(invoice_id, review)
        if final_state is not None:
            result = final_state.get("review") or {}
            resumed = True
        else:
            result = await apply_review(invoice_id, payload.action, original_data, corrected)
            resumed = False
    except Exception:
        await col.update_one({"_id": oid}, {"$set": {"status": doc["status"]}})  # release the claim
        raise

    corrected_data = corrected or doc.get("extracted_data") or original_data
    await col.update_one(
        {"_id": oid},
        {"$set": {
            "status": result["status"],
            "approved_data": corrected_data if payload.action == "approve" else None,
            "human_corrections": corrected,
            "reviewed_by": payload.reviewer,
            "awaiting_review": False,
            "updated_at": datetime.utcnow()
        }}
    )

    return {
        "invoice_id": invoice_id,
        "status": result["status"],
        "resumed_graph": resumed,
        "learning_updated": result.get("learning_updated", False),
        "vendor_memory_updated": result.get("vendor_memory_updated", False),
        "message": f"Invoice {result['status']} successfully"
    }


@router.patch("/invoices/{invoice_id}/field")
async def update_field(invoice_id: str, field: str, value: str):
    """Quick inline field update for flagged invoices."""
    col = invoices_col()
    try:
        oid = ObjectId(invoice_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid invoice ID")

    allowed_fields = [
        "vendor_name", "invoice_number", "invoice_date", "due_date",
        "po_number", "total_amount", "tax_amount", "subtotal",
        "payment_terms", "bank_details"
    ]
    if field not in allowed_fields:
        raise HTTPException(status_code=400, detail=f"Field '{field}' not editable")
    new_value = _to_number(field, value)

    doc = await col.find_one({"_id": oid}, {"status": 1, "extracted_data": 1, "original_extracted_data": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if doc.get("status") not in REVIEWABLE:
        raise HTTPException(status_code=409, detail=f"Invoice is '{doc.get('status')}', not editable")

    update = {f"extracted_data.{field}": new_value, "updated_at": datetime.utcnow()}
    if "original_extracted_data" not in doc:
        update["original_extracted_data"] = doc.get("extracted_data") or {}  # keep the model's read for the audit
    await col.update_one({"_id": oid}, {"$set": update})
    return {"invoice_id": invoice_id, "field": field, "updated_to": new_value}


@router.get("/invoices/{invoice_id}/explain")
async def get_explanations(invoice_id: str):
    """Fetch all AI decision explanations for an invoice."""
    from tools.explainability import get_explanations
    explanations = await get_explanations(invoice_id)
    return {"invoice_id": invoice_id, "explanations": explanations}
