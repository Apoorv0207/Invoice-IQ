"""
Invoice Agent — LangGraph workflow.

  extract ──(error)──────────────────────────────────────────────┐
     │                                                           │
  validate_math ──(math failed, retries left)──► extract         │   self-correction loop
     │                                                           │
  check_duplicate ─► po_match ─► assign_gl_codes                 │
                                   │                             │
               (unresolved PO / weak GL match)                   │
                                   ▼                             │
                           resolve_exceptions  (tool-using agent)│
                                   │                             ▼
                              explain_and_route ◄────────────────┘
                                   │
                 auto_approved ──► END
                 otherwise ─────► human_review (interrupt) ─► learn ─► END

The graph is checkpointed per invoice (thread_id = invoice_id), so an invoice
waiting for a human survives restarts and resumes where it paused.
"""

import json
import time
from typing import Optional, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

import config
from models.invoice import InvoiceStatus
from services.learning_loop import store_correction
from services.vendor_memory import get_vendor_examples, store_vendor_example
from tools.confidence_scorer import compute_final_confidence, get_missing_critical_fields
from tools.duplicate_detector import check_duplicate
from tools.exception_agent import find_problems, resolve_exceptions
from tools.explainability import (
    explain_confidence_routing, explain_duplicate_check, explain_exception_agent,
    explain_extraction, explain_gl_assignment, explain_math_validation,
    explain_po_match, explain_self_correction, store_explanations,
)
from tools.extractor import extract_single_invoice
from tools.gl_assigner import assign_gl_codes_batch
from tools.math_validator import validate_math
from tools.po_matcher import match_po


class InvoiceAgentState(TypedDict, total=False):
    # Input (file bytes are NOT in state — see _FILES)
    invoice_id: str
    mime_type: str
    vendor_hint: Optional[str]
    start_time: float

    # Self-correction loop
    extract_attempts: int
    extraction_feedback: Optional[str]
    feedback_history: list
    last_math_signature: Optional[str]
    retry: bool

    # Intermediate
    extracted_data: Optional[dict]
    math_result: Optional[dict]
    duplicate_result: Optional[dict]
    po_result: Optional[dict]
    enriched_line_items: Optional[list]
    exception_problems: list
    exception_result: Optional[dict]
    explanations: Optional[list]

    # Output
    final_confidence: Optional[float]
    final_status: Optional[str]
    flagged_fields: Optional[list]
    routing_reason: Optional[str]
    processing_time_ms: Optional[float]
    error: Optional[str]
    review: Optional[dict]


# ponytail: in-process file store, so multi-MB uploads never land in checkpoints.
# Bytes live only while the invoice is being processed in this worker; a review
# resumed after a restart doesn't need them. Move to object storage if workers > 1.
_FILES: dict[str, bytes] = {}


# ─── NODE: Extract ────────────────────────────────────────
async def node_extract(state: InvoiceAgentState) -> dict:
    attempts = state.get("extract_attempts", 0) + 1
    print(f"🔍 Extract (attempt {attempts}) — {state['invoice_id']}")
    file_bytes = _FILES.get(state["invoice_id"])
    if file_bytes is None:
        return {"error": "Original file is no longer available", "extract_attempts": attempts}

    feedback = state.get("extraction_feedback")
    known_vendor = (state.get("extracted_data") or {}).get("vendor_name") or state.get("vendor_hint")
    try:
        extracted = await extract_single_invoice(
            file_bytes, state["mime_type"], vendor_hint=known_vendor, feedback=feedback
        )
        vendor = extracted.get("vendor_name")
        # Vendor memory: the vendor is only known after a first read. If we have
        # verified examples for it and the first read wasn't confident, read again
        # with those examples as few-shot context.
        if (not extracted.get("_few_shot_count") and vendor
                and (extracted.get("confidence_score") or 0) < config.AUTO_APPROVE_THRESHOLD
                and await get_vendor_examples(vendor)):
            extracted = await extract_single_invoice(
                file_bytes, state["mime_type"], vendor_hint=vendor, feedback=feedback
            )
        return {"extracted_data": extracted, "extract_attempts": attempts, "error": None}
    except Exception as e:
        return {"error": f"Extraction failed: {e}", "extract_attempts": attempts}


# ─── NODE: Math Validation (+ decides whether to self-correct) ─
def _math_feedback(result: dict) -> str:
    lines = [result.get("detail", "")]
    for e in result.get("line_item_errors", []):
        lines.append(
            f"Line {e['line']} '{e['description']}': quantity × unit_price = {e['expected']} "
            f"but the line total was read as {e['stated']}."
        )
    return "\n".join(l for l in lines if l)


async def node_validate_math(state: InvoiceAgentState) -> dict:
    data = state["extracted_data"]
    items = data.get("line_items") or []
    result = validate_math(items, data.get("subtotal"), data.get("tax_amount"), data.get("total_amount"))
    signature = json.dumps([data.get("subtotal"), data.get("tax_amount"), data.get("total_amount"),
                            [i.get("total") for i in items]])
    update = {"math_result": result, "last_math_signature": signature,
              "retry": False, "extraction_feedback": None}

    if not result["math_valid"]:
        retries_left = state["extract_attempts"] <= config.MAX_EXTRACTION_RETRIES
        # Same numbers twice → the document itself is wrong; re-reading won't help.
        same_as_before = signature == state.get("last_math_signature")
        if retries_left and not same_as_before:
            feedback = _math_feedback(result)
            update.update(retry=True, extraction_feedback=feedback,
                          feedback_history=(state.get("feedback_history") or []) + [feedback])
            print(f"🔁 Math failed — retrying extraction with feedback")
    return update


# ─── NODE: Duplicate Detection ────────────────────────────
async def node_check_duplicate(state: InvoiceAgentState) -> dict:
    data = state["extracted_data"]
    return {"duplicate_result": await check_duplicate(
        invoice_number=data.get("invoice_number"), vendor_name=data.get("vendor_name"),
        total_amount=data.get("total_amount"), current_invoice_id=state["invoice_id"],
    )}


# ─── NODE: PO Matching ────────────────────────────────────
async def _match(data: dict, po_number: str) -> dict:
    return await match_po(
        invoice_number=data.get("invoice_number"), po_number=po_number,
        vendor_name=data.get("vendor_name"), invoice_line_items=data.get("line_items") or [],
        invoice_total=data.get("total_amount"), invoice_tax=data.get("tax_amount"),
    )


async def node_po_match(state: InvoiceAgentState) -> dict:
    data = state["extracted_data"]
    return {"po_result": await _match(data, data.get("po_number"))}


# ─── NODE: GL Assignment ──────────────────────────────────
async def node_assign_gl_codes(state: InvoiceAgentState) -> dict:
    data = state["extracted_data"]
    enriched = await assign_gl_codes_batch(data.get("line_items") or [])
    return {
        "enriched_line_items": enriched,
        "exception_problems": find_problems(data, state.get("po_result"), enriched),
    }


# ─── NODE: Exception Agent ────────────────────────────────
async def node_resolve_exceptions(state: InvoiceAgentState) -> dict:
    data = state["extracted_data"]
    items = [dict(i) for i in state.get("enriched_line_items") or []]
    print(f"🧠 Exception agent — {len(state['exception_problems'])} problem(s)")
    try:
        result = await resolve_exceptions(data, items, state["exception_problems"])
    except Exception as e:
        result = {"resolved": False, "po_number": None, "gl_assignments": [], "steps": [],
                  "summary": f"Exception agent failed: {e}"}

    for a in result["gl_assignments"]:
        items[a["line_index"]].update(
            gl_code=a["gl_code"], gl_description=a["gl_description"], gl_category=a["gl_category"],
            gl_source="exception_agent", gl_reason=a["reason"],
        )

    update = {"enriched_line_items": items, "exception_result": result}
    current_po = ((state.get("po_result") or {}).get("po_number") or "").lower()
    # Only take a PO from the agent when it was asked to fix a PO problem. Given only
    # GL problems, it once linked the vendor's unrelated PO to an invoice citing none.
    po_status = (state.get("po_result") or {}).get("po_status")
    po_problem = po_status == "FLAGGED" or (po_status == "MISSING" and data.get("po_number"))
    if po_problem and result.get("po_number") and result["po_number"].lower() != current_po:
        po_result = await _match(data, result["po_number"])
        po_result["resolved_by_agent"] = True
        update["po_result"] = po_result
    return update


# ─── NODE: Explainability + Confidence Routing ────────────
async def node_explain_and_route(state: InvoiceAgentState) -> dict:
    elapsed = round((time.time() - state.get("start_time", time.time())) * 1000, 1)

    if state.get("error"):
        explanations = [{"decision": "Processing Error", "output": state["error"],
                         "confidence": 0, "reason": [state["error"]]}]
        await store_explanations(state["invoice_id"], explanations)
        return {"final_status": InvoiceStatus.REVIEW_REQUIRED.value, "final_confidence": 0,
                "flagged_fields": ["extraction_error"], "routing_reason": state["error"],
                "explanations": explanations, "processing_time_ms": elapsed}

    data = state["extracted_data"]
    math_result = state.get("math_result") or {}
    dup_result = state.get("duplicate_result") or {}
    po_result = state.get("po_result") or {}
    enriched = state.get("enriched_line_items") or []

    explanations = [explain_extraction(data, data.get("_few_shot_count", 0))]
    if state.get("extract_attempts", 1) > 1:
        explanations.append(explain_self_correction(
            state["extract_attempts"], state.get("feedback_history") or [], math_result.get("math_valid", True)))
    explanations += [explain_math_validation(math_result), explain_duplicate_check(dup_result),
                     explain_po_match(po_result)]
    for item in enriched:
        if item.get("gl_code"):
            explanations.append(explain_gl_assignment(item.get("description", ""), {
                "gl_code": item["gl_code"], "gl_description": item.get("gl_description"),
                "confidence": item.get("gl_confidence", 0), "category": item.get("gl_category", ""),
            }))
    if state.get("exception_result"):
        explanations.append(explain_exception_agent(state["exception_problems"], state["exception_result"]))

    # ─── Routing ──────────────────────────────────────────
    confidence = data.get("confidence_score") or 50
    missing_fields = get_missing_critical_fields(data)
    # PO problems cap confidence: a mismatch, or a cited PO that doesn't exist.
    # Invoices that reference no PO (utilities, services) aren't penalised.
    po_status = po_result.get("po_status")
    if po_status == "FLAGGED" or (po_status == "MISSING" and data.get("po_number")):
        confidence = min(confidence, 70)
    if state.get("exception_problems"):
        # Something needed the agent → never auto-approve; a human confirms.
        confidence = min(confidence, config.AGENT_RESOLVED_MAX_CONFIDENCE)

    routing = compute_final_confidence(
        gemini_confidence=confidence,
        math_valid=math_result.get("math_valid", True),
        is_duplicate=dup_result.get("is_duplicate", False),
        missing_critical_fields=missing_fields,
    )
    status = InvoiceStatus(routing["status"]).value
    explanations.append(explain_confidence_routing(
        score=routing["final_score"], status=status,
        flagged_fields=routing["flagged_fields"], reason=routing["reason"]))
    await store_explanations(state["invoice_id"], explanations)
    print(f"✅ {routing['final_score']}% | {status} | {round(elapsed)}ms")

    return {"final_confidence": routing["final_score"], "final_status": status,
            "flagged_fields": routing["flagged_fields"], "routing_reason": routing["reason"],
            "explanations": explanations, "processing_time_ms": elapsed}


# ─── NODE: Human Review (pauses the graph) ────────────────
async def node_human_review(state: InvoiceAgentState) -> dict:
    decision = interrupt({
        "invoice_id": state["invoice_id"],
        "status": state.get("final_status"),
        "flagged_fields": state.get("flagged_fields"),
        "routing_reason": state.get("routing_reason"),
    })
    return {"review": decision}


# ─── NODE: Learn from the human decision ──────────────────
async def apply_review(invoice_id: str, action: str, original_data: dict, corrected_data: dict = None) -> dict:
    """Learning loop. Also called directly for invoices that have no paused graph."""
    original_data = original_data or {}
    final_data = corrected_data or original_data
    learning_updated = memory_updated = False
    if action == "approve":
        vendor = final_data.get("vendor_name")
        if corrected_data and corrected_data != original_data:
            await store_correction(invoice_id, vendor or "unknown", original_data, corrected_data)
            learning_updated = True
        if vendor:
            hint = (f"Invoice #{final_data.get('invoice_number', 'N/A')} dated "
                    f"{final_data.get('invoice_date', 'N/A')} total ₹{final_data.get('total_amount', 'N/A')}")
            await store_vendor_example(vendor, hint, final_data)
            memory_updated = True
    status = InvoiceStatus.APPROVED if action == "approve" else InvoiceStatus.REJECTED
    return {"status": status.value, "learning_updated": learning_updated, "vendor_memory_updated": memory_updated}


async def node_learn(state: InvoiceAgentState) -> dict:
    review = state.get("review") or {}
    result = await apply_review(state["invoice_id"], review.get("action"),
                                review.get("original_data"), review.get("corrected_data"))
    return {"final_status": result["status"], "review": {**review, **result}}


# ─── Build Graph ──────────────────────────────────────────
def build_invoice_agent(checkpointer=None):
    graph = StateGraph(InvoiceAgentState)
    for name, fn in [
        ("extract", node_extract), ("validate_math", node_validate_math),
        ("check_duplicate", node_check_duplicate), ("po_match", node_po_match),
        ("assign_gl_codes", node_assign_gl_codes), ("resolve_exceptions", node_resolve_exceptions),
        ("explain_and_route", node_explain_and_route), ("human_review", node_human_review),
        ("learn", node_learn),
    ]:
        graph.add_node(name, fn)

    graph.set_entry_point("extract")
    graph.add_conditional_edges("extract", lambda s: "explain_and_route" if s.get("error") else "validate_math",
                                ["explain_and_route", "validate_math"])
    graph.add_conditional_edges("validate_math", lambda s: "extract" if s.get("retry") else "check_duplicate",
                                ["extract", "check_duplicate"])
    graph.add_edge("check_duplicate", "po_match")
    graph.add_edge("po_match", "assign_gl_codes")
    graph.add_conditional_edges(
        "assign_gl_codes",
        lambda s: "resolve_exceptions" if s.get("exception_problems") else "explain_and_route",
        ["resolve_exceptions", "explain_and_route"])
    graph.add_edge("resolve_exceptions", "explain_and_route")
    graph.add_conditional_edges(
        "explain_and_route",
        lambda s: END if s.get("final_status") == InvoiceStatus.AUTO_APPROVED.value else "human_review",
        [END, "human_review"])
    graph.add_edge("human_review", "learn")
    graph.add_edge("learn", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())


_agent = None


def get_agent():
    """Compiled graph with a MongoDB checkpointer (in-memory when no DB is configured)."""
    global _agent
    if _agent is None:
        checkpointer = None
        if config.MONGODB_URI:
            from pymongo import MongoClient
            from langgraph.checkpoint.mongodb import MongoDBSaver
            checkpointer = MongoDBSaver(MongoClient(config.MONGODB_URI), db_name=config.MONGODB_DB_NAME,
                                        ttl=60 * 60 * 24 * 30)  # paused reviews kept 30 days
        _agent = build_invoice_agent(checkpointer)
    return _agent


def _thread(invoice_id: str) -> dict:
    return {"configurable": {"thread_id": invoice_id}}


async def run_invoice_agent(file_bytes: bytes, mime_type: str, invoice_id: str,
                            vendor_hint: str = None, agent=None) -> dict:
    _FILES[invoice_id] = file_bytes
    try:
        return await (agent or get_agent()).ainvoke(
            {"invoice_id": invoice_id, "mime_type": mime_type, "vendor_hint": vendor_hint,
             "start_time": time.time(), "extract_attempts": 0, "feedback_history": []},
            config=_thread(invoice_id),
        )
    finally:
        _FILES.pop(invoice_id, None)


async def resume_review(invoice_id: str, review: dict, agent=None) -> Optional[dict]:
    """Resume a graph paused at human_review. None if this invoice has no paused graph."""
    agent = agent or get_agent()
    snapshot = await agent.aget_state(_thread(invoice_id))
    if "human_review" not in (snapshot.next or ()):
        return None
    return await agent.ainvoke(Command(resume=review), config=_thread(invoice_id))
