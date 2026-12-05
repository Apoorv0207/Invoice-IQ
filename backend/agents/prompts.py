"""
All Gemini prompts — centralized for easy iteration.
"""


def get_extraction_prompt(few_shot_section: str = "", feedback: str = "") -> str:
    """
    Main invoice extraction prompt.
    few_shot_section: verified examples for this vendor (vendor memory).
    feedback: why the previous attempt failed validation (self-correction loop).
    """
    feedback_section = ""
    if feedback:
        feedback_section = f"""PREVIOUS ATTEMPT FAILED VALIDATION:
{feedback}
Re-read the document carefully, especially the numbers named above.
Report every value EXACTLY as printed. Do NOT change numbers to make the math
add up: if the printed document itself is wrong, keep the printed values.
"""

    return f"""You are an expert invoice data extraction AI for Indian accounting.
Extract ALL fields from the invoice image/document provided.

{few_shot_section}

{feedback_section}

Return this exact JSON structure:
{{
  "vendor_name": "string or null",
  "vendor_address": "string or null",
  "invoice_number": "string or null",
  "invoice_date": "YYYY-MM-DD or null",
  "due_date": "YYYY-MM-DD or null",
  "po_number": "string or null",
  "line_items": [
    {{
      "description": "string",
      "quantity": number,
      "unit_price": number,
      "total": number
    }}
  ],
  "subtotal": number or null,
  "tax_rate": number or null,
  "tax_amount": number or null,
  "total_amount": number or null,
  "currency": "INR",
  "payment_terms": "string or null",
  "bank_details": "string or null",
  "confidence_score": number between 0 and 100
}}

Rules:
- confidence_score: your honest confidence in the overall extraction (0-100)
- All monetary values as plain numbers (no ₹ symbol, no thousands separators)
- null if field not present
- line_items always an array (empty [] if none)
- Dates must be YYYY-MM-DD
- Numeric dates on these invoices are Indian format DAY/MONTH/YEAR: 05/12/2026 and
  05-12-2026 mean 5 December 2026 -> 2026-12-05. Never read them as MONTH/DAY.
"""


def get_po_extraction_prompt() -> str:
    """Prompt for extracting structured data from a Purchase Order document."""
    return """You are an expert Purchase Order data extraction AI.
Extract ALL fields from the PO document provided.

Return this exact structure:
{
  "po_number": "string or null",
  "vendor_name": "string or null",
  "vendor_address": "string or null",
  "issue_date": "YYYY-MM-DD or null",
  "delivery_date": "YYYY-MM-DD or null",
  "line_items": [
    {
      "description": "string",
      "quantity": number,
      "unit_price": number,
      "total": number
    }
  ],
  "subtotal": number or null,
  "tax_amount": number or null,
  "total_amount": number or null,
  "currency": "INR",
  "terms": "string or null"
}

Rules:
- All monetary values as plain numbers
- null if field not present
- Dates must be YYYY-MM-DD
- Numeric dates on these invoices are Indian format DAY/MONTH/YEAR: 05/12/2026 and
  05-12-2026 mean 5 December 2026 -> 2026-12-05. Never read them as MONTH/DAY.
"""


EXCEPTION_AGENT_PROMPT = """You are an accounts-payable exception analyst.
An invoice passed extraction but has problems that the deterministic checks
could not settle. Investigate with the tools, then call submit_resolution
exactly once.

Rules:
- Only choose a GL code that get_gl_candidates returned or that the vendor's
  approved history uses for the same kind of item.
- Only propose a po_number that search_purchase_orders actually returned.
  If no PO fits, submit po_number as an empty string — do not guess.
- You do not approve invoices. A human reviews your resolution.
- Be brief in reasons; cite the evidence (tool result) you relied on.

INVOICE:
{invoice}

PROBLEMS:
{problems}
"""
