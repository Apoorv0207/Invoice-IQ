"""
Graph behaviour checks — no Gemini, Mongo or Redis needed (all faked).
Run:  cd backend && python tests/test_agent.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MONGODB_URI"] = ""  # never touch a real DB here

from google.genai import types  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import agents.invoice_agent as ia  # noqa: E402
import tools.exception_agent as ea  # noqa: E402
from agents.invoice_agent import build_invoice_agent, resume_review, run_invoice_agent  # noqa: E402

GOOD = {
    "vendor_name": "Sharma Stationers", "invoice_number": "INV-1", "invoice_date": "2026-03-01",
    "line_items": [{"description": "A4 paper", "quantity": 10, "unit_price": 250, "total": 2500}],
    "subtotal": 2500, "tax_amount": 450, "total_amount": 2950, "confidence_score": 97,
}
BAD_LINE = {**GOOD, "line_items": [{"description": "A4 paper", "quantity": 10, "unit_price": 250, "total": 2800}]}


class Fakes:
    def __init__(self, reads, examples=(), gl_conf=95.0, extract_error=None):
        self.reads = list(reads)
        self.calls = []
        self.examples = list(examples)
        self.gl_conf = gl_conf
        self.extract_error = extract_error
        self.memory, self.agent_calls = [], []

    def install(self):
        async def extract(file_bytes, mime, vendor_hint=None, feedback=None):
            self.calls.append({"vendor_hint": vendor_hint, "feedback": feedback})
            if self.extract_error:
                raise RuntimeError(self.extract_error)
            data = dict(self.reads.pop(0) if len(self.reads) > 1 else self.reads[0])
            data["_few_shot_count"] = len(self.examples) if vendor_hint and self.examples else 0
            return data

        async def examples(vendor):
            return self.examples

        async def gl(items):
            return [{**i, "gl_code": "5005", "gl_description": "Office Supplies", "gl_category": "Opex",
                     "gl_confidence": self.gl_conf} for i in items]

        async def resolve(data, items, problems):
            self.agent_calls.append(problems)
            return {"resolved": True, "po_number": None, "summary": "picked 5005", "steps": [],
                    "gl_assignments": [{"line_index": 0, "gl_code": "5016", "gl_description": "Printing",
                                        "gl_category": "Opex", "reason": "vendor history"}]}

        async def memory(vendor, hint, data):
            self.memory.append(vendor)

        async def noop(*a, **k):
            return None

        async def no_dup(**k):
            return {"is_duplicate": False, "detail": "none"}

        async def no_po(**k):
            return {"po_status": "MISSING", "po_number": None, "mismatches": [], "summary": "no PO"}

        ia.extract_single_invoice, ia.get_vendor_examples, ia.assign_gl_codes_batch = extract, examples, gl
        ia.resolve_exceptions, ia.store_vendor_example = resolve, memory
        ia.store_explanations, ia.store_correction = noop, noop
        ia.check_duplicate, ia.match_po = no_dup, no_po
        return self


async def run(fakes, invoice_id):
    agent = build_invoice_agent()
    result = await run_invoice_agent(b"%PDF", "application/pdf", invoice_id, agent=agent)
    return agent, result


async def test_clean_invoice_without_po_auto_approves():
    f = Fakes([GOOD]).install()
    _, r = await run(f, "t1")
    assert r["extract_attempts"] == 1 and len(f.calls) == 1
    assert r["final_status"] == "auto_approved", r["final_status"]


async def test_cited_but_missing_po_goes_to_review():
    f = Fakes([{**GOOD, "po_number": "PO-9"}]).install()
    _, r = await run(f, "t1b")
    assert f.agent_calls, "missing cited PO should trigger the agent"
    assert r["final_status"] == "review_required", r["final_status"]  # capped at 70
    assert r.get("__interrupt__"), "should pause at human_review"


async def test_auto_approve_ends_without_pause():
    f = Fakes([GOOD]).install()
    async def po_pass(**k):
        return {"po_status": "PASS", "po_number": "PO-1", "mismatches": [], "summary": "ok"}
    ia.match_po = po_pass
    agent, r = await run(f, "t2")
    assert r["final_status"] == "auto_approved", r
    assert not r.get("__interrupt__")
    assert await resume_review("t2", {"action": "approve"}, agent=agent) is None


async def test_self_correction_fixes_misread():
    f = Fakes([BAD_LINE, GOOD]).install()
    _, r = await run(f, "t3")
    assert r["extract_attempts"] == 2
    assert f.calls[1]["feedback"] and "2800" in f.calls[1]["feedback"], f.calls
    assert r["math_result"]["math_valid"] is True


async def test_document_error_stops_after_identical_reread():
    f = Fakes([BAD_LINE]).install()  # every read returns the same wrong numbers
    _, r = await run(f, "t4")
    assert r["extract_attempts"] == 2, r["extract_attempts"]  # one retry, then stop
    assert r["math_result"]["math_valid"] is False
    assert r["final_status"] in ("flagged", "review_required")


async def test_retry_budget():
    reads = [{**BAD_LINE, "line_items": [{**BAD_LINE["line_items"][0], "total": 2800 + n}]} for n in range(5)]
    f = Fakes(reads).install()
    _, r = await run(f, "t5")
    assert r["extract_attempts"] == 3, r["extract_attempts"]  # 1 + MAX_EXTRACTION_RETRIES


async def test_vendor_memory_reextracts_known_vendor():
    low = {**GOOD, "confidence_score": 70}
    f = Fakes([low, GOOD], examples=[{"correct_extraction": GOOD}]).install()
    _, r = await run(f, "t6")
    assert len(f.calls) == 2 and f.calls[1]["vendor_hint"] == "Sharma Stationers", f.calls
    assert r["extracted_data"]["_few_shot_count"] == 1


async def test_unknown_vendor_single_read():
    low = {**GOOD, "confidence_score": 70}
    f = Fakes([low]).install()
    await run(f, "t7")
    assert len(f.calls) == 1


async def test_low_gl_runs_exception_agent_and_caps_confidence():
    f = Fakes([GOOD], gl_conf=60).install()
    async def po_pass(**k):
        return {"po_status": "PASS", "po_number": "PO-1", "mismatches": [], "summary": "ok"}
    ia.match_po = po_pass
    _, r = await run(f, "t8")
    assert f.agent_calls, "agent should run"
    assert r["enriched_line_items"][0]["gl_code"] == "5016"
    assert r["enriched_line_items"][0]["gl_source"] == "exception_agent"
    assert r["final_confidence"] <= 94 and r["final_status"] == "flagged", r["final_status"]
    assert any(e["decision"] == "Exception Agent" for e in r["explanations"])


async def test_gl_near_tie_goes_to_agent():
    import tools.gl_assigner as gla
    async def tie(description, k=3):  # the eval's real miss: 81.2 vs 81.1
        return [{"gl_code": "5007", "gl_description": "Repairs & Maintenance", "category": "Opex", "confidence": 81.2},
                {"gl_code": "5014", "gl_description": "Housekeeping & Security", "category": "Opex", "confidence": 81.1}][:k]
    orig, gla.gl_candidates = gla.gl_candidates, tie
    try:
        [item] = await gla.assign_gl_codes_batch([{"description": "Office cleaning service (monthly)"}])
    finally:
        gla.gl_candidates = orig
    assert item["gl_margin"] == 0.1 and item["gl_runner_up"] == "5014", item
    problems = ea.find_problems({}, {"po_status": "PASS"}, [item])
    assert len(problems) == 1 and "too close to call" in problems[0], problems
    assert not ea.find_problems({}, {"po_status": "PASS"}, [{**item, "gl_margin": 6.0}])


async def test_agent_cannot_attach_po_for_gl_only_problem():
    f = Fakes([GOOD], gl_conf=60).install()  # GL problem only; invoice cites no PO
    async def resolve(data, items, problems):
        return {"resolved": True, "po_number": "PO-OTHER", "summary": "linked a PO", "steps": [],
                "gl_assignments": []}
    ia.resolve_exceptions = resolve
    _, r = await run(f, "t8b")
    assert r["po_result"]["po_number"] is None and not r["po_result"].get("resolved_by_agent"), r["po_result"]
    assert r["final_status"] == "flagged", r["final_status"]  # capped at 94, not the PO cap of 70


async def test_extraction_error_then_reject():
    f = Fakes([GOOD], extract_error="boom").install()
    agent, r = await run(f, "t9")
    assert r["final_status"] == "review_required" and r.get("__interrupt__")
    out = await resume_review("t9", {"action": "reject", "original_data": {}}, agent=agent)
    assert out["final_status"] == "rejected" and f.memory == []


async def test_resume_approve_learns_vendor():
    f = Fakes([{**GOOD, "confidence_score": 80}]).install()
    agent, r = await run(f, "t10")
    assert r.get("__interrupt__")
    out = await resume_review("t10", {"action": "approve", "original_data": GOOD}, agent=agent)
    assert out["final_status"] == "approved"
    assert f.memory == ["Sharma Stationers"]
    assert out["review"]["vendor_memory_updated"] is True
    assert await resume_review("t10", {"action": "approve"}, agent=agent) is None  # finished


async def test_exception_agent_tool_loop():
    """The real resolve_exceptions loop with a scripted model."""
    def call(name, **args):
        part = types.Part(function_call=types.FunctionCall(name=name, args=args))
        return SimpleNamespace(function_calls=[part.function_call],
                               candidates=[SimpleNamespace(content=types.Content(role="model", parts=[part]))])

    script = [
        call("get_gl_candidates", description="Visiting cards"),
        call("submit_resolution", po_number="PO-404", summary="printing",
             gl_assignments=[{"line_index": 0, "gl_code": "5016", "reason": "candidate #1"},
                             {"line_index": 7, "gl_code": "5016", "reason": "bad index"},
                             {"line_index": 0, "gl_code": "0000", "reason": "made up"}]),
    ]
    seen = []

    async def generate_content(model, contents, config):
        seen.append(len(contents))
        # The Gemini API rejects any other role ("Role 'tool' is not supported").
        assert {c.role for c in contents} <= {"user", "model"}, [c.role for c in contents]
        return script.pop(0)

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))

    async def candidates(description):
        return [{"gl_code": "5016", "gl_description": "Printing", "confidence": 88}]

    class Col:
        def __init__(self, docs): self.docs = docs
        async def find_one(self, q, proj=None):
            key = "code" if "code" in q else "po_number"
            val = q[key] if key == "code" else None
            return self.docs.get(val) if key == "code" else None  # no POs exist

    ea.client = lambda: fake_client
    ea.TOOL_IMPLS["get_gl_candidates"] = candidates
    ea.gl_codes_col = lambda: Col({"5016": {"description": "Printing", "category": "Opex"}})
    ea.po_col = lambda: Col({})

    out = await ea.resolve_exceptions({"vendor_name": "X"}, [{"description": "Visiting cards"}], ["weak GL"])
    assert out["resolved"] and out["steps"][0]["tool"] == "get_gl_candidates"
    assert [a["gl_code"] for a in out["gl_assignments"]] == ["5016"], out["gl_assignments"]  # hallucinations dropped
    assert out["po_number"] is None  # PO-404 doesn't exist → dropped
    assert seen == [1, 3]  # prompt, then prompt + model call + tool reply


def test_eval_scoring():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
    from run_eval import score_invoice, summarize
    gt = {"vendor_name": "TechNova IT Solutions Pvt Ltd", "invoice_number": "TN-00169", "invoice_date": "2026-02-03",
          "subtotal": 186800, "tax_amount": 33624, "total_amount": 220424,
          "line_items": [{"gl_code": "5010"}, {"gl_code": "1008"}]}
    pred = {"vendor_name": "TechNova IT Solutions", "invoice_number": "TN 00169", "invoice_date": "2026-02-03",
            "subtotal": "186800.00", "tax_amount": 33624.2, "total_amount": 220424,
            "line_items": [{"gl_code": "5010", "gl_confidence": 91}, {"gl_code": "5007", "gl_confidence": 82}]}
    s = score_invoice(pred, gt)
    assert s["exact"], s["fields"]
    assert [g["correct"] for g in s["gl"]] == [True, False]
    assert not score_invoice({**pred, "invoice_date": "2026-03-02"}, gt)["exact"]
    row = {"score": s, "status": "auto_approved", "repeat_vendor": False, "doc_math_error": True,
           "confidence": 96, "attempts": 1, "agent_ran": False, "latency_ms": 10}
    summary = summarize([row])
    assert summary["gl_accuracy"] == 50.0 and summary["unsafe_auto_approvals"] == 1
    # Fields right but one GL code wrong: not "correct", so an auto-approval of it is unsafe.
    assert not s["correct"]
    clean = {**row, "doc_math_error": False}
    summary = summarize([clean])
    assert summary["auto_approve_precision_fields_only"] == 100.0
    assert summary["auto_approve_precision"] == 0.0 and summary["unsafe_auto_approvals"] == 1


def test_rate_limit():
    from routes import upload
    upload._upload_log.clear()
    req = SimpleNamespace(headers={"x-forwarded-for": "1.2.3.4, 10.0.0.1"}, client=None)
    for _ in range(upload.config.UPLOADS_PER_IP_PER_HOUR):
        upload.check_upload_quota(req)
    try:
        upload.check_upload_quota(req)
        raise AssertionError("expected 429")
    except HTTPException as e:
        assert e.status_code == 429
    other = SimpleNamespace(headers={}, client=SimpleNamespace(host="5.6.7.8"))
    upload.check_upload_quota(other)  # different IP still allowed


def test_subtotal_only_mismatch_fails_math():
    from tools.math_validator import validate_math
    items = [{"description": "A4 paper", "quantity": 2, "unit_price": 50, "total": 100}]
    r = validate_math(items, 999, 18, 1017)  # total adds up from the (wrong) subtotal
    assert not r["math_valid"] and "Subtotal mismatch" in r["detail"], r
    assert validate_math(items, 100, 18, 118)["math_valid"]


class FakeCol:
    """Just enough of a Motor collection for the route/tool checks below."""
    def __init__(self, doc=None):
        self.doc, self.queries = doc, []

    def _hit(self, q):
        if not self.doc or q.get("_id", self.doc["_id"]) != self.doc["_id"]:
            return None
        s = q.get("status")
        return self.doc if not isinstance(s, dict) or self.doc.get("status") in s["$in"] else None

    async def find_one(self, q, projection=None):
        self.queries.append(q)
        return self._hit(q) if "_id" in q else self.doc

    async def find_one_and_update(self, q, update):
        hit = self._hit(q)
        if hit:
            before = dict(hit)
            hit.update(update["$set"])
            return before
        return None

    async def update_one(self, q, update):
        self.doc.update(update["$set"])


async def test_duplicate_check_includes_pending_copies():
    from tools import duplicate_detector as dd
    col = FakeCol({"_id": "x", "status": "review_required"})
    dd.invoices_col = lambda: col
    r = await dd.check_duplicate("INV-1", "Sharma (Stationers)", 2950.0)
    q = col.queries[0]
    assert {"flagged", "review_required"} <= set(q["status"]["$in"]) and "rejected" not in q["status"]["$in"]
    assert q["extracted_data.vendor_name"]["$regex"] == r"^Sharma\ \(Stationers\)$"
    assert r["is_duplicate"]


async def test_po_lookup_has_no_vendor_fallback():
    from tools import po_matcher as pm
    col = FakeCol(None)
    pm.po_col = lambda: col
    r = await pm.match_po("INV-1", "PO-77", "Sharma Stationers", [], 100.0, 18.0)
    assert r["po_status"] == "MISSING" and len(col.queries) == 1 and "po_number" in col.queries[0]
    r = await pm.match_po("INV-1", None, "Sharma Stationers", [], 100.0, 18.0)
    assert r["po_status"] == "MISSING" and len(col.queries) == 1 and r["summary"] == "Invoice cites no PO number"


def test_batch_export_route_is_reachable():
    from starlette.routing import Match
    from routes import export
    scope = {"type": "http", "path": "/api/export/batch/csv", "method": "GET"}
    first = next(r for r in export.router.routes if r.matches(scope)[0] == Match.FULL)
    assert first.endpoint is export.export_batch_csv, first.path


async def test_review_is_one_shot_and_stores_numbers():
    from bson import ObjectId
    from routes import review
    oid = ObjectId()
    col = FakeCol({"_id": oid, "status": "flagged", "extracted_data": {"total_amount": 100.0}})
    review.invoices_col = lambda: col
    seen = {}

    async def no_paused_run(invoice_id, rv):
        return None

    async def apply(invoice_id, action, original, corrected):
        seen.update(original=original, corrected=corrected)
        return {"status": "approved"}

    review.resume_review, review.apply_review = no_paused_run, apply

    await review.update_field(str(oid), "total_amount", "1,234.50")
    assert col.doc["extracted_data.total_amount"] == 1234.5
    assert col.doc["original_extracted_data"] == {"total_amount": 100.0}
    try:
        await review.update_field(str(oid), "total_amount", "abc")
        raise AssertionError("expected 400")
    except HTTPException as e:
        assert e.status_code == 400

    payload = review.ReviewPayload(action="approve", corrected_data={"total_amount": "1,234.50"})
    out = await review.review_invoice(str(oid), payload)
    assert out["status"] == "approved" and col.doc["status"] == "approved"
    assert out["message"] == "Invoice approved successfully"
    assert seen["original"] == {"total_amount": 100.0} and seen["corrected"] == {"total_amount": 1234.5}
    for action in ("approve", "reject"):
        try:
            await review.review_invoice(str(oid), review.ReviewPayload(action=action))
            raise AssertionError("expected 409")
        except HTTPException as e:
            assert e.status_code == 409


def test_prompts_fix_indian_date_order():
    from agents.prompts import get_extraction_prompt, get_po_extraction_prompt
    for prompt in (get_extraction_prompt(), get_po_extraction_prompt()):
        assert "DAY/MONTH/YEAR" in prompt and "2026-12-05" in prompt


def test_explanations_match_the_code():
    from tools import explainability as ex
    no_po = " ".join(ex.explain_po_match({"po_status": "MISSING", "po_number": None})["reason"])
    assert "cites no PO number" in no_po and "'None'" not in no_po
    dup = " ".join(ex.explain_duplicate_check({"is_duplicate": False})["reason"])
    assert "review_required" in dup and "Hashed" not in dup
    gl = " ".join(ex.explain_gl_assignment("paper", {"gl_code": "5005", "confidence": 90})["reason"])
    assert "50 GL codes" not in gl


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        if asyncio.iscoroutinefunction(fn):
            asyncio.run(fn())
        else:
            fn()
        print(f"ok  {name}")
    print(f"\n{len(tests)} passed")
