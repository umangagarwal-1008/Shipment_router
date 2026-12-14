"""Unit tests. No API key, no cost, under a second: the LLMs are replaced by scripted fakes.

Sections:
  0. Test helpers (fake LLMs, fake vector store)
  1. Agent flow            the full graph, end to end
  2. State management      concurrent runs stay isolated; pause and resume works
  3. Routing logic         confidence gate, loop limits, deliver vs escalate
  4. Canary                traffic split and version choice
  5. Feedback loop         feedback becomes a candidate test case
  6. Data management       golden set follows the rulebook; every prompt version loads
  7. Evaluation gates      what blocks a release in CI
"""

import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from router.agent import (
    PLACEHOLDER,
    VALID_DECISIONS,
    AgentDeps,
    DisruptionClassification,
    RoutingDecision,
    Settings,
    ValidationDimension,
    ValidationResult,
    check_citations,
    compile_graph,
    load_golden,
    load_prompts,
    make_after_check_route,
    make_agent_should_continue,
    make_confidence_gate,
    make_memory_checkpointer,
    prepare_event_data,
    score_passes,
)
from router.service import RouterService, canary_arm, choose_version
from router.store import (
    AuditStore,
    check_gates,
    feedback_to_golden_rows,
    kpis,
    policy_recall,
    summarize,
)

# =============================================================================
# 0. TEST HELPERS
# =============================================================================


class FakeChain:
    """Returns queued results in order, then keeps repeating the last one."""

    def __init__(self, *results: Any):
        self.results: list[Any] = list(results)

    def invoke(self, inputs, *args, **kwargs):
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


class FakeVectorStore:
    def similarity_search_with_score(self, query: str, k: int = 5):
        return [(Document(page_content="POL-002: Standard Late Delivery ...", metadata={"policy_id": "POL-002"}), 0.2),
                (Document(page_content="POL-004: SLA Commitments ...", metadata={"policy_id": "POL-004"}), 0.3)]


class ScriptedRouter:
    """Fake tool-calling LLM: search, draft, validate; on FAIL redraft and validate again; on PASS finish."""

    def invoke(self, messages):
        tool_msgs = [m for m in messages if m.type == "tool"]
        n, last = len(tool_msgs), (tool_msgs[-1].content if tool_msgs else "")

        def call(name, args=None):
            return AIMessage(content="", tool_calls=[{"name": name, "args": args or {}, "id": f"c{n}"}])

        if n == 0:
            return call("search_policies_tool", {"query": "late delivery", "k": 5})
        if n == 1:
            return call("draft_decision_tool")
        if '"status": "PASS"' in last:
            return AIMessage(content="DONE")
        if '"status": "FAIL"' in last:
            return call("redraft_decision_tool")
        return call("self_validate_tool")


def classification(conf=0.9):
    return DisruptionClassification(disruption_types=["standard_delay"], primary_disruption_type="standard_delay",
                                    severity="medium", severity_score=0.5, confidence=conf, reasoning="t")


def decision(kind="reroute", cites=("POL-002",)):
    return RoutingDecision(decision=kind, action_plan=["step"], policy_citations=list(cites),
                           confidence=0.8, reasoning="because")


def validation(score):
    dims = [ValidationDimension(dimension=d, score=score, feedback="fb", remediation="" if score >= 0.6 else "fix")
            for d in ["citation_entailment", "completeness", "schema_correctness", "logical_consistency"]]
    return ValidationResult(dimensions=dims, overall_score=score, issues_found=[],
                            recommended_next_action="accept" if score >= 0.7 else "redraft: weak", reasoning="r")


@pytest.fixture(autouse=True)
def no_langsmith(monkeypatch):
    for var in ["LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), state_dir=tmp_path / "state", app_version="test", prompt_version="v1.0",
                   canary_prompt_version="", canary_percent=0)


def make_deps(settings, conf=0.9, validations=(0.9,), draft=None):
    return AgentDeps(
        settings=settings, prompts=load_prompts(str(settings.prompts_dir), settings.prompt_version),
        classify_chain=FakeChain(classification(conf)), draft_chain=FakeChain(draft or decision()),
        validate_chain=FakeChain(*[validation(v) for v in validations]), redraft_chain=FakeChain(draft or decision()),
        router_llm=ScriptedRouter(), vectorstore=FakeVectorStore(),
    )


@pytest.fixture
def make_service(settings):
    def _make(**kw) -> RouterService:
        saver = make_memory_checkpointer()
        return RouterService(settings, saver, AuditStore(settings.audit_db),
                             lambda version: compile_graph(make_deps(settings, **kw), saver))
    return _make


@pytest.fixture
def event():
    return {"order_id": "TC002", "delivery_status": "Late delivery", "shipping_mode": "Second Class",
            "days_scheduled": 2, "days_real": 6, "delay_gap": 4, "late_risk": 1, "customer_segment": "Corporate",
            "sales": 129.99, "category": "Men's Footwear", "region": "Northern Europe", "city": "London"}


# =============================================================================
# 1. AGENT FLOW
# =============================================================================


def test_happy_path_delivers_validated_decision(make_service, event):
    r = make_service(validations=(0.9,)).run_case(event, user="tester", expected_decision="reroute")
    assert r["status"] == "completed" and r["final_decision"] == "reroute" and r["decision_correct"] == 1
    assert r["policies_retrieved"] == ["POL-002", "POL-004"]
    assert r["validation"]["validation_passed"] is True


def test_low_confidence_skips_agent_and_escalates(make_service, event):
    r = make_service(conf=0.4).run_case(event)
    assert r["status"] == "pending_review" and "Low classifier confidence" in r["escalation_reason"]


def test_hallucinated_citation_fails_validation(make_service, event):
    r = make_service(draft=decision("reroute", cites=("POL-999",))).run_case(event)
    assert r["final_decision"] == "escalate_human"
    assert r["validation"]["issues"][0].startswith("HALLUCINATED CITATIONS")


def test_crash_fails_safe_to_human(make_service, event):
    r = make_service().run_case({k: v for k, v in event.items() if k != "category"})
    assert r["status"] == "error" and r["final_decision"] == "escalate_human" and r["error"]


# =============================================================================
# 2. STATE MANAGEMENT
# =============================================================================


def test_concurrent_runs_do_not_share_state(make_service, event):
    """The notebook's global session would mix these runs up. WorkflowState keeps them apart."""
    svc = make_service(validations=(0.9,))
    events = [{**event, "order_id": f"C{i}"} for i in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(svc.run_case, events))
    assert {r["order_id"] for r in results} == {e["order_id"] for e in events}
    assert all(r["final_decision"] == "reroute" for r in results)


def test_escalation_pauses_and_resumes_with_human_decision(make_service, event):
    svc = make_service(validations=(0.3, 0.3))
    r = svc.run_case(event)
    assert r["status"] == "pending_review" and "Validation failed 2 times" in r["escalation_reason"]
    assert len(svc.audit.pending_reviews()) == 1

    svc.resume(r["thread_id"], user="dispatcher-1", action="override", decision="expedite", note="rule 2")
    state = svc.graph("v1.0").get_state({"configurable": {"thread_id": r["thread_id"]}}).values
    assert state["human_resolution"]["decision"] == "expedite"
    assert svc.audit.pending_reviews() == []
    assert svc.audit.get_run(r["run_id"])["human_user"] == "dispatcher-1"


# =============================================================================
# 3. ROUTING LOGIC
# =============================================================================


def test_confidence_gate(settings):
    gate = make_confidence_gate(settings)
    assert gate({"classification": {"confidence": 0.59}}) == "escalate"
    assert gate({"classification": {"confidence": 0.6}}) == "setup"


def test_agent_loop_limits(settings):
    route = make_agent_should_continue(settings)
    tools = AIMessage(content="", tool_calls=[{"name": "x", "args": {}, "id": "1"}])
    assert route({"messages": [tools]}) == "tools"
    assert route({"messages": [AIMessage(content="DONE")]}) == "check"
    assert route({"messages": [tools], "validation_fail_count": 2}) == "check"
    assert route({"messages": [tools], "agent_iterations": 8}) == "check"


def test_deliver_or_escalate(settings):
    route, done = make_after_check_route(settings), AIMessage(content="DONE")
    assert route({"messages": [HumanMessage(content="This is MANDATORY.")]}) == "agent"
    assert route({"messages": [done], "validation_fail_count": 2}) == "escalate"
    assert route({"messages": [done], "validation_result": {"validation_passed": True}}) == "deliver"
    assert route({"messages": [done]}) == "escalate"


def test_citation_and_score_helpers():
    assert check_citations({"policy_citations": ["POL-002", "POL-999"]}, {"POL-002"}) == ["POL-999"]
    assert score_passes(validation(0.9).dimensions, 0.9, 0.6, 0.7)
    assert not score_passes(validation(0.5).dimensions, 0.9, 0.6, 0.7)


# =============================================================================
# 4. CANARY
# =============================================================================


def test_canary_split(settings):
    assert not canary_arm("abc", 0) and canary_arm("abc", 100)
    share = sum(canary_arm(f"key-{i}", 30) for i in range(2000)) / 2000
    assert 0.25 < share < 0.35

    s = replace(settings, canary_prompt_version="v1.1", canary_percent=100)
    assert choose_version(s, "k") == ("v1.1", "canary")
    assert choose_version(replace(s, canary_percent=0), "k") == ("v1.0", "stable")
    assert choose_version(s, "k", force_version="v1.0") == ("v1.0", "forced")


# =============================================================================
# 5. FEEDBACK LOOP AND AUDIT
# =============================================================================


def test_feedback_becomes_test_case_candidate(make_service, event):
    svc = make_service(validations=(0.9,))
    r = svc.run_case({**event, "order_id": "TC004"}, user="dispatcher-1", expected_decision="expedite")
    svc.submit_feedback(r["run_id"], "dispatcher-1", False, "expedite", "rule 2 applies")

    fb = svc.audit.feedback_df()
    assert fb.iloc[0]["correct_decision"] == "expedite"
    candidates = feedback_to_golden_rows(fb)
    assert candidates.iloc[0]["Order Id"] == "TC004" and candidates.iloc[0]["decision_expected"] == "expedite"

    k = kpis(svc.audit.runs_df())
    assert k["runs"] == 1 and k["accuracy_vs_golden"] == 0.0
    assert set(svc.audit.activity_df()["action"]) == {"run_case", "feedback"}


# =============================================================================
# 6. DATA MANAGEMENT
# =============================================================================

TOLERANCE = {"Standard Class": 3, "Second Class": 2, "First Class": 1, "Same Day": 0}


def reference_decision(e: dict) -> str:
    """The written priority rules as plain code: an independent check on the golden set."""
    if e["delivery_status"] == "Shipping canceled":
        return "escalate_human"
    if e["sales"] > 3000 and e["late_risk"] == 1:
        return "expedite"
    if e["category"] == "Electronics" and e["delay_gap"] > 2:
        return "reroute"
    if e["delay_gap"] <= TOLERANCE[e["shipping_mode"]]:
        return "monitor"
    if 2 <= e["delay_gap"] <= 5:
        return "reroute"
    return "escalate_human"


def test_golden_set_is_valid_and_follows_rules(settings):
    df = load_golden(settings.golden_file)
    assert df["Order Id"].is_unique
    assert set(df["decision_expected"]) <= set(VALID_DECISIONS)
    for _, row in df.iterrows():
        e = prepare_event_data(row)
        assert e["delay_gap"] == row["delay_gap"], row["Order Id"]
        assert reference_decision(e) == row["decision_expected"], row["Order Id"]


def test_every_prompt_version_loads(settings):
    versions = settings.available_prompt_versions()
    assert "v1.0" in versions
    for v in versions:
        p = load_prompts(str(settings.prompts_dir), v)
        for tpl in (p.classify, p.draft, p.validate, p.redraft, p.judge):
            assert PLACEHOLDER not in json.dumps(tpl.messages[0].prompt.template)
        assert {"order_id", "policies"} <= set(p.draft.input_variables)


# =============================================================================
# 7. EVALUATION GATES
# =============================================================================


def _row(oid, exp, act):
    return {"order_id": oid, "expected_decision": exp, "final_decision": act, "decision_correct": exp == act,
            "policy_recall": 1.0, "escalation_correct": (act == exp) if exp == "escalate_human" else None,
            "reasoning_quality": 0.8, "latency_s": 10.0, "total_tokens": 1000, "error": None}


def test_gates_block_bad_or_regressed_release():
    s = summarize([_row("A", "monitor", "monitor"), _row("B", "expedite", "escalate_human"),
                   _row("C", "escalate_human", "escalate_human"), _row("D", "reroute", "reroute")])
    assert s["decision_accuracy"] == 0.75 and s["escalation_recall"] == 1.0
    gates = {"decision_accuracy_min": 0.85, "max_accuracy_regression": 0.0}
    assert any("decision_accuracy" in f for f in check_gates(s, gates))
    better = {**s, "decision_accuracy": 1.0}
    assert check_gates(better, gates, baseline=s) == []
    assert any("regressed" in f for f in check_gates(s, gates, baseline=better))
    assert policy_recall(["POL-002"], "POL-002|POL-006") == 0.5


def test_eval_script_end_to_end(tmp_path, monkeypatch, settings):
    spec = importlib.util.spec_from_file_location("eval_script", ROOT / "scripts" / "eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def fake_service(_settings):
        saver = make_memory_checkpointer()
        return RouterService(settings, saver, AuditStore(tmp_path / "a.sqlite"),
                             lambda v: compile_graph(make_deps(settings), saver))

    monkeypatch.setattr(mod, "make_service", fake_service)
    monkeypatch.setattr(sys, "argv", ["eval.py", "--mode", "local", "--no-judge", "--limit", "5",
                                      "--out-dir", str(tmp_path)])
    assert mod.main() == 1  # the fake agent always says "reroute", so the gate must block
    assert "Gates: FAIL" in (tmp_path / "summary.md").read_text()
