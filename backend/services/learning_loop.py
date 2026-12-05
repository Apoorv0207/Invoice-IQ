from datetime import datetime

from services.mongodb import corrections_col


async def store_correction(invoice_id: str, vendor_name: str, original_data: dict, corrected_data: dict):
    """
    Audit trail of human corrections (what the model got wrong, per field).
    The learning itself happens through vendor memory (services/vendor_memory.py).
    """
    await corrections_col().insert_one({
        "invoice_id": invoice_id,
        "vendor_name": vendor_name,
        "original": original_data,
        "corrected": corrected_data,
        "diff": _compute_diff(original_data or {}, corrected_data or {}),
        "created_at": datetime.utcnow(),
    })


def _compute_diff(original: dict, corrected: dict) -> dict:
    """Returns only fields that changed between original and corrected."""
    return {
        key: {"was": original.get(key), "corrected_to": corrected.get(key)}
        for key in corrected
        if corrected.get(key) != original.get(key)
    }
