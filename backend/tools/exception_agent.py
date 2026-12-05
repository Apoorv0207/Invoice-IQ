"""
Exception Agent — the one place the LLM decides what to do next.

Runs only when deterministic checks leave something unresolved:
  - the invoice cites a PO that doesn't match (FLAGGED) or can't be found (MISSING)
  - a line item's best GL match scores below GL_REVIEW_THRESHOLD

Gemini investigates with read-only tools, then calls submit_resolution.
Guardrails: tool-call budget, GL codes and POs are checked against the DB,
and nothing it decides can auto-approve (confidence is capped downstream).
"""

import json
import re

from google.genai import types
from langsmith import traceable

import config
from agents.prompts import EXCEPTION_AGENT_PROMPT
from services.gemini import client
from services.mongodb import gl_codes_col, invoices_col, po_col
from tools.gl_assigner import gl_candidates


# ─── Tools (read-only) ────────────────────────────────────
async def search_purchase_orders(vendor_name: str = None, po_number: str = None) -> list:
    query = {"$or": []}
    if po_number:
        query["$or"].append({"po_number": {"$regex": re.escape(po_number.strip()), "$options": "i"}})
    if vendor_name:
        query["$or"].append({"vendor_name": {"$regex": re.escape(vendor_name.strip()[:12]), "$options": "i"}})
    if not query["$or"]:
        return []
    docs = await po_col().find(query, {"_id": 0, "file_name": 0, "created_at": 0}).to_list(5)
    return docs


async def get_vendor_history(vendor_name: str) -> list:
    docs = await invoices_col().find(
        {"extracted_data.vendor_name": {"$regex": f"^{re.escape(vendor_name.strip())}$", "$options": "i"},
         "status": {"$in": ["approved", "auto_approved"]}},
        {"_id": 0, "extracted_data.invoice_number": 1, "extracted_data.invoice_date": 1,
         "extracted_data.po_number": 1, "extracted_data.total_amount": 1,
         "extracted_data.line_items.description": 1, "extracted_data.line_items.gl_code": 1},
    ).sort("created_at", -1).to_list(5)
    return [d.get("extracted_data", {}) for d in docs]


async def get_gl_candidates_tool(description: str) -> list:
    return await gl_candidates(description, k=3)


TOOL_IMPLS = {
    "search_purchase_orders": search_purchase_orders,
    "get_vendor_history": get_vendor_history,
    "get_gl_candidates": get_gl_candidates_tool,
}

_STR = {"type": "string"}
TOOLS = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name="search_purchase_orders",
        description="Find purchase orders by (partial) PO number and/or vendor name. Returns up to 5.",
        parameters_json_schema={"type": "object", "properties": {"vendor_name": _STR, "po_number": _STR}},
    ),
    types.FunctionDeclaration(
        name="get_vendor_history",
        description="Last 5 approved invoices from this vendor, with the GL codes used per line item.",
        parameters_json_schema={"type": "object", "properties": {"vendor_name": _STR}, "required": ["vendor_name"]},
    ),
    types.FunctionDeclaration(
        name="get_gl_candidates",
        description="Top 3 GL codes for a line item description by semantic similarity (score 50-100).",
        parameters_json_schema={"type": "object", "properties": {"description": _STR}, "required": ["description"]},
    ),
    types.FunctionDeclaration(
        name="submit_resolution",
        description="Final answer. Call exactly once when done investigating.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "po_number": {"type": "string", "description": "PO this invoice belongs to, or empty string if none fits"},
                "gl_assignments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_index": {"type": "integer", "description": "0-based index into line_items"},
                            "gl_code": _STR,
                            "reason": _STR,
                        },
                        "required": ["line_index", "gl_code", "reason"],
                    },
                },
                "summary": _STR,
            },
            "required": ["po_number", "gl_assignments", "summary"],
        },
    ),
])


def find_problems(extracted: dict, po_result: dict, line_items: list) -> list[str]:
    """What the deterministic pipeline couldn't settle. Empty → agent doesn't run."""
    problems = []
    status = (po_result or {}).get("po_status")
    if status == "FLAGGED":
        problems.append(f"PO match flagged: {json.dumps(po_result.get('mismatches', []))[:800]}")
    elif status == "MISSING" and extracted.get("po_number"):
        problems.append(f"Invoice cites PO '{extracted['po_number']}' but no PO with that number exists.")
    for i, item in enumerate(line_items or []):
        if item.get("description") and item.get("gl_confidence", 0) < config.GL_REVIEW_THRESHOLD:
            problems.append(
                f"Line {i} '{item['description']}': best GL match {item.get('gl_code')} "
                f"({item.get('gl_description')}) scored only {item.get('gl_confidence')}."
            )
        elif item.get("description") and item.get("gl_margin") is not None and item["gl_margin"] < config.GL_MARGIN:
            problems.append(
                f"Line {i} '{item['description']}': best GL match {item.get('gl_code')} "
                f"({item.get('gl_description')}) is only {item['gl_margin']} points ahead of "
                f"{item.get('gl_runner_up')}; too close to call."
            )
    return problems


@traceable(run_type="chain", name="exception_agent")
async def resolve_exceptions(extracted: dict, line_items: list, problems: list[str]) -> dict:
    invoice_view = {
        "vendor_name": extracted.get("vendor_name"),
        "invoice_number": extracted.get("invoice_number"),
        "po_number": extracted.get("po_number"),
        "total_amount": extracted.get("total_amount"),
        "line_items": [
            {"index": i, "description": it.get("description"), "quantity": it.get("quantity"),
             "unit_price": it.get("unit_price"), "gl_code": it.get("gl_code")}
            for i, it in enumerate(line_items or [])
        ],
    }
    prompt = EXCEPTION_AGENT_PROMPT.format(
        invoice=json.dumps(invoice_view, indent=1, default=str), problems="\n".join(f"- {p}" for p in problems)
    )
    contents = [types.Content(role="user", parts=[types.Part.from_text(text=prompt)])]
    cfg = types.GenerateContentConfig(
        tools=[TOOLS],
        temperature=0,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
    )
    steps = []

    for _ in range(config.EXCEPTION_AGENT_MAX_STEPS):
        response = await client().aio.models.generate_content(
            model=config.GEMINI_MODEL, contents=contents, config=cfg
        )
        calls = response.function_calls or []
        if not calls:
            break
        contents.append(response.candidates[0].content)
        replies = []
        for call in calls:
            args = dict(call.args or {})
            if call.name == "submit_resolution":
                return await _validate(args, line_items, steps)
            impl = TOOL_IMPLS.get(call.name)
            try:
                result = await impl(**args) if impl else {"error": f"unknown tool {call.name}"}
            except Exception as e:
                result = {"error": str(e)}
            steps.append({"tool": call.name, "args": args, "returned": _count(result)})
            replies.append(types.Part.from_function_response(
                name=call.name, response={"result": json.loads(json.dumps(result, default=str))}
            ))
        contents.append(types.Content(role="user", parts=replies))  # Gemini API: user/model only

    return {"resolved": False, "po_number": None, "gl_assignments": [], "steps": steps,
            "summary": f"Agent stopped after {len(steps)} tool calls without a resolution."}


async def _validate(args: dict, line_items: list, steps: list) -> dict:
    """Drop anything the agent made up: unknown GL codes, bad indexes, non-existent POs."""
    valid_gl = []
    for a in args.get("gl_assignments") or []:
        idx, code = a.get("line_index"), str(a.get("gl_code", ""))
        if isinstance(idx, float) and idx.is_integer():  # JSON numbers can arrive as floats
            idx = int(idx)
        if not (isinstance(idx, int) and 0 <= idx < len(line_items or [])):
            continue
        gl = await gl_codes_col().find_one({"code": code}, {"_id": 0, "description": 1, "category": 1})
        if gl:
            valid_gl.append({"line_index": idx, "gl_code": code, "gl_description": gl.get("description"),
                             "gl_category": gl.get("category"), "reason": a.get("reason", "")})

    po_number = str(args.get("po_number") or "").strip()
    if po_number.lower() in ("", "null", "none"):
        po_number = None
    if po_number and not await po_col().find_one(
            {"po_number": {"$regex": f"^{re.escape(po_number)}$", "$options": "i"}}, {"_id": 1}):
        po_number = None

    return {"resolved": True, "po_number": po_number, "gl_assignments": valid_gl,
            "summary": args.get("summary", ""), "steps": steps}


def _count(result) -> str:
    return f"{len(result)} result(s)" if isinstance(result, list) else "1 result"
