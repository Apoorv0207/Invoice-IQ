"""
Extractor — Gemini extraction with vendor memory (few-shot) and
validation feedback (self-correction).
"""

from agents.prompts import get_extraction_prompt, get_po_extraction_prompt
from services.gemini import generate_json
from services.vendor_memory import get_vendor_examples, build_few_shot_section


async def extract_single_invoice(
    file_bytes: bytes,
    mime_type: str,
    vendor_hint: str = None,
    feedback: str = None,
) -> dict:
    """
    Extract invoice data. Gemini is always called.
    vendor_hint: known vendor → its verified examples are injected as few-shot.
    feedback: validation errors from the previous attempt.
    """
    examples = await get_vendor_examples(vendor_hint) if vendor_hint else []
    prompt = get_extraction_prompt(
        few_shot_section=build_few_shot_section(examples),
        feedback=feedback or "",
    )
    extracted = await generate_json(prompt, file_bytes, mime_type)
    if isinstance(extracted, list):  # model occasionally wraps the object in a list
        extracted = extracted[0] if extracted else {}
    extracted["_few_shot_count"] = len(examples)  # for explainability
    return extracted


async def extract_po(file_bytes: bytes, mime_type: str) -> dict:
    """Extract structured data from a Purchase Order document."""
    po = await generate_json(get_po_extraction_prompt(), file_bytes, mime_type)
    return po[0] if isinstance(po, list) and po else po
