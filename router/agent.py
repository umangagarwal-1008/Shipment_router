"""The Shipment Disruption Router agent.

Reads top to bottom like the prototype notebook:
  1. Settings          (was config.json)
  2. Data models       (Pydantic outputs + WorkflowState)
  3. Prompts           (now versioned files in prompts/<version>/)
  4. Policy search     (vector store)
  5. Tools             (search, draft, redraft, validate)
  6. Graph nodes and routing
  7. Graph assembly and checkpointers

The one big change from the notebook: there is no global `session` object.
Everything a run knows lives in WorkflowState, so runs are isolated from each other
and the whole run is saved by the checkpointer (needed to pause and resume escalations).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

import pandas as pd
import yaml
from langchain_core.documents import Document
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.tools import tool
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from langsmith import traceable
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[1]


# =============================================================================
# 1. SETTINGS (read from environment variables, see .env.example)
# =============================================================================


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def read_release_file() -> dict[str, Any]:
    """release.yaml holds the active prompt version and the CI quality gates."""
    path = REPO_ROOT / "release.yaml"
    return yaml.safe_load(path.read_text()) if path.exists() else {}


@dataclass(frozen=True)
class Settings:
    # Release identity
    app_version: str = field(default_factory=lambda: _env("APP_VERSION", "dev"))
    prompt_version: str = field(
        default_factory=lambda: _env("PROMPT_VERSION", read_release_file().get("prompt_version", "v1.0"))
    )
    # Canary: send CANARY_PERCENT of requests to CANARY_PROMPT_VERSION
    canary_prompt_version: str = field(default_factory=lambda: _env("CANARY_PROMPT_VERSION", ""))
    canary_percent: int = field(default_factory=lambda: int(_env("CANARY_PERCENT", "0")))

    # Models
    fast_model: str = field(default_factory=lambda: _env("FAST_MODEL", "gpt-4o-mini"))
    validator_model: str = field(default_factory=lambda: _env("VALIDATOR_MODEL", "gpt-4o"))
    embedding_model: str = field(
        default_factory=lambda: _env("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    )

    # Agent limits and thresholds (same values as the notebook)
    confidence_threshold: float = 0.6
    dimension_threshold: float = 0.6
    overall_threshold: float = 0.7
    max_searches: int = 3
    max_iterations: int = 8
    max_validation_failures: int = 2

    # Paths
    prompts_dir: Path = REPO_ROOT / "prompts"
    policy_file: Path = REPO_ROOT / "data" / "policy_rulebook.txt"
    golden_file: Path = REPO_ROOT / "data" / "golden_cases.csv"
    state_dir: Path = field(default_factory=lambda: Path(_env("STATE_DIR", str(REPO_ROOT / "state"))))

    # LangSmith
    langsmith_project: str = field(default_factory=lambda: _env("LANGSMITH_PROJECT", "shipment-router-staging"))
    langsmith_dataset: str = field(default_factory=lambda: _env("LANGSMITH_DATASET", "shipment-router-golden"))

    @property
    def checkpoint_db(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    @property
    def audit_db(self) -> Path:
        return self.state_dir / "audit.sqlite"

    def available_prompt_versions(self) -> list[str]:
        return sorted(p.name for p in self.prompts_dir.iterdir() if p.is_dir())


def get_settings() -> Settings:
    # Drop empty optional variables (an empty OPENAI_BASE_URL would break the OpenAI client)
    for name in ["OPENAI_BASE_URL", "LANGSMITH_ENDPOINT"]:
        if os.environ.get(name) == "":
            del os.environ[name]
    return Settings()


# =============================================================================
# 2. DATA MODELS
# =============================================================================

VALID_DECISIONS = ["reroute", "hold", "expedite", "escalate_human", "monitor"]


class DisruptionClassification(BaseModel):
    disruption_types: list[str] = Field(
        description="All applicable: weather, carrier_failure, capacity_breach, customs_hold, standard_delay"
    )
    primary_disruption_type: str
    severity: str = Field(description="low, medium, high, or critical")
    severity_score: float
    confidence: float
    reasoning: str


class RoutingDecision(BaseModel):
    decision: str = Field(description="reroute, hold, expedite, escalate_human, or monitor")
    action_plan: list[str]
    policy_citations: list[str]
    geographic_routing: str | None = None
    confidence: float
    reasoning: str


class ValidationDimension(BaseModel):
    dimension: str
    score: float
    feedback: str
    remediation: str = Field(description="Concrete action if score < 0.6, empty if passed")


class ValidationResult(BaseModel):
    dimensions: list[ValidationDimension]
    overall_score: float
    issues_found: list[str]
    recommended_next_action: str = Field(description="re-search / redraft / escalate / accept")
    reasoning: str


class ReasoningEvaluation(BaseModel):
    logical_soundness: float
    policy_alignment: float
    completeness: float
    clarity: float
    overall_quality: float
    justification: str


class WorkflowState(TypedDict, total=False):
    """Everything one run knows. Saved by the checkpointer after every step.
    (In the notebook, policy_bank, decision and validation lived in a global Session.)"""

    event_data: dict[str, Any]
    classification: dict[str, Any]
    messages: Annotated[list[AnyMessage], add_messages]
    agent_iterations: int
    search_count: int
    policy_bank: dict[str, dict[str, Any]]
    routing_decision: dict[str, Any]
    validation_result: dict[str, Any]
    validation_fail_count: int
    final_decision: str
    requires_human: bool
    escalation_reason: str
    human_resolution: dict[str, Any]
    reasoning_trail: list[str]


def load_golden(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, encoding="ISO-8859-1")


def prepare_event_data(row: dict[str, Any] | pd.Series) -> dict[str, Any]:
    delay = int(row["Days for shipping (real)"]) - int(row["Days for shipment (scheduled)"])
    return {
        "order_id": str(row["Order Id"]),
        "delivery_status": row["Delivery Status"],
        "shipping_mode": row["Shipping Mode"],
        "days_scheduled": int(row["Days for shipment (scheduled)"]),
        "days_real": int(row["Days for shipping (real)"]),
        "delay_gap": delay,
        "late_risk": int(row["Late_delivery_risk"]),
        "customer_segment": row["Customer Segment"],
        "sales": float(row["Sales"]),
        "category": row["Category Name"],
        "region": row["Order Region"],
        "city": row["Order City"],
    }


# =============================================================================
# 3. PROMPTS (one folder per version: prompts/v1.0, prompts/v1.1, ...)
# =============================================================================

PLACEHOLDER = "<<PRIORITY_RULES>>"


@dataclass(frozen=True)
class PromptSet:
    version: str
    priority_rules: str
    router_system: str
    classify: ChatPromptTemplate
    draft: ChatPromptTemplate
    validate: ChatPromptTemplate
    redraft: ChatPromptTemplate
    judge: ChatPromptTemplate


def _template(path: Path, priority_rules: str) -> ChatPromptTemplate:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    system = data["system"].replace(PLACEHOLDER, priority_rules.strip())
    return ChatPromptTemplate.from_messages([("system", system), ("human", data["human"])])


@lru_cache(maxsize=16)
def load_prompts(prompts_dir: str, version: str) -> PromptSet:
    base = Path(prompts_dir) / version
    if not base.is_dir():
        raise FileNotFoundError(f"Prompt version '{version}' not found in {prompts_dir}")
    rules = (base / "priority_rules.txt").read_text(encoding="utf-8")
    return PromptSet(
        version=version,
        priority_rules=rules,
        router_system=(base / "router_system.txt").read_text(encoding="utf-8").strip(),
        classify=_template(base / "classify.yaml", rules),
        draft=_template(base / "draft.yaml", rules),
        validate=_template(base / "validate.yaml", rules),
        redraft=_template(base / "redraft.yaml", rules),
        judge=_template(base / "judge.yaml", rules),
    )


# =============================================================================
# 4. POLICY SEARCH (same chunking as the notebook)
#    The embedding model is downloaded when the Docker image is built.
# =============================================================================


def split_policies(text: str) -> list[Document]:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500, chunk_overlap=100, separators=["\n\nPOL-", "\n\n", "\n", " ", ""]
    )
    docs, current_id = [], None
    for chunk in splitter.split_text(text):
        match = re.search(r"POL-\d{3}", chunk)
        if match:
            current_id = match.group()
        docs.append(Document(page_content=chunk, metadata={"policy_id": current_id or "GENERAL"}))
    return docs


@lru_cache(maxsize=1)
def build_vectorstore(policy_file: str, embedding_model: str) -> Any:
    from langchain_chroma import Chroma
    from langchain_huggingface import HuggingFaceEmbeddings

    docs = split_policies(Path(policy_file).read_text(encoding="utf-8"))
    return Chroma.from_documents(
        documents=docs,
        embedding=HuggingFaceEmbeddings(model_name=embedding_model),
        collection_name=f"logistics_policies_{uuid.uuid4().hex[:8]}",
        collection_metadata={"hnsw:space": "cosine"},
    )


# =============================================================================
# 5. TOOLS
# =============================================================================


@dataclass
class AgentDeps:
    """What the agent needs. Real LLM chains in production, fakes in unit tests."""

    settings: Settings
    prompts: PromptSet
    classify_chain: Any
    draft_chain: Any
    validate_chain: Any
    redraft_chain: Any
    router_llm: Any
    vectorstore: Any


# Tool descriptions shown to the LLM. The actual work happens in the functions below.


@tool
def search_policies_tool(query: str, k: int = 5) -> str:
    """
    Search the policy vector store.
    Provide a query string and k (3-10).
    Maximum 3 searches are allowed per run.
    Results are added to the shared policy bank.
    """
    raise NotImplementedError


@tool
def draft_decision_tool() -> str:
    """Draft a routing decision from the retrieved policies. Call after searching."""
    raise NotImplementedError


@tool
def redraft_decision_tool() -> str:
    """Revise the decision using validator feedback. Same policies, no new search.
    Call after self_validate_tool returns FAIL with recommended_next_action='redraft'."""
    raise NotImplementedError


@tool
def self_validate_tool() -> str:
    """Validate the current decision. Returns pass/fail with per-dimension remediation."""
    raise NotImplementedError


ROUTER_TOOLS = [search_policies_tool, draft_decision_tool, redraft_decision_tool, self_validate_tool]


def _policies_text(bank: dict[str, dict[str, Any]]) -> str:
    return "\n".join(f"{pid}: {d['content'][:300]}" for pid, d in bank.items())


def _event_fields(event: dict[str, Any]) -> dict[str, Any]:
    keys = ["order_id", "delivery_status", "shipping_mode", "delay_gap", "customer_segment", "sales", "category", "region"]
    return {k: event[k] for k in keys}


# Each tool receives `run`: this run's working data, copied from WorkflowState.


@traceable(name="search_policies_tool", run_type="tool")
def _search(deps: AgentDeps, run: dict[str, Any], query: str, k: int = 5) -> str:
    if run["search_count"] >= deps.settings.max_searches:
        return json.dumps({"status": "SEARCH_LIMIT_REACHED", "policies_in_bank": list(run["policy_bank"].keys())})

    k = max(3, min(int(k), 10))
    results = deps.vectorstore.similarity_search_with_score(query, k=k)
    run["search_count"] += 1

    new_ids, bank = [], run["policy_bank"]
    for doc, score in results:
        pid = doc.metadata.get("policy_id", "UNKNOWN")
        if pid in bank:
            if doc.page_content.strip() not in bank[pid]["content"]:
                bank[pid]["content"] += "\n\n" + doc.page_content
                bank[pid]["chunks"] += 1
        else:
            bank[pid] = {"content": doc.page_content, "score": float(score), "chunks": 1}
            new_ids.append(pid)
    return json.dumps({"status": "SUCCESS", "new_policies": new_ids, "all_policies": list(bank.keys())})


@traceable(name="draft_decision_tool", run_type="tool")
def _draft(deps: AgentDeps, run: dict[str, Any]) -> str:
    if not run["policy_bank"]:
        return json.dumps({"status": "NO_POLICIES", "message": "Call search_policies_tool first"})
    cls = run["classification"]
    result = deps.draft_chain.invoke(
        {
            "disruption_types": ", ".join(cls["disruption_types"]),
            "severity": cls["severity"],
            **_event_fields(run["event"]),
            "policies": _policies_text(run["policy_bank"]),
        }
    )
    run["decision"] = result.model_dump()
    return json.dumps({"status": "SUCCESS", "decision": run["decision"]})


@traceable(name="redraft_decision_tool", run_type="tool")
def _redraft(deps: AgentDeps, run: dict[str, Any]) -> str:
    if not run["decision"]:
        return json.dumps({"status": "NO_DECISION", "message": "Draft first before redrafting"})
    if not run["validation"]:
        return json.dumps({"status": "NOTHING_TO_REDRAFT", "message": "No prior validation feedback"})
    v = run["validation"]
    result = deps.redraft_chain.invoke(
        {
            "previous_decision": json.dumps(run["decision"], indent=2),
            "issues": "\n".join(f"- {i}" for i in v.get("issues", [])) or "(none)",
            "remediation": "\n".join(f"- {r}" for r in v.get("remediation", [])) or "(none)",
            "policies": _policies_text(run["policy_bank"]),
            **_event_fields(run["event"]),
        }
    )
    run["decision"] = result.model_dump()
    return json.dumps({"status": "SUCCESS", "decision": run["decision"]})


def check_citations(decision: dict[str, Any], bank_ids: set) -> list:
    """Cited policy IDs that were never retrieved (hallucinated)."""
    return [p for p in decision.get("policy_citations", []) if p not in bank_ids]


def score_passes(dimensions: list, overall: float, dim_threshold: float, overall_threshold: float) -> bool:
    return all(d.score >= dim_threshold for d in dimensions) and overall >= overall_threshold


@traceable(name="self_validate_tool", run_type="tool")
def _validate(deps: AgentDeps, run: dict[str, Any]) -> str:
    s = deps.settings
    if not run["decision"]:
        return json.dumps({"status": "NO_DECISION", "recommended_next_action": "redraft"})

    bank_ids = set(run["policy_bank"].keys())
    hallucinated = check_citations(run["decision"], bank_ids)
    if hallucinated:
        run["validation_fail_count"] += 1
        run["validation"] = {
            "validation_passed": False,
            "overall_score": 0.0,
            "issues": [f"HALLUCINATED CITATIONS: {hallucinated} not in {sorted(bank_ids)}"],
            "remediation": [],
            "recommended_next_action": "redraft: remove hallucinated citations, use only retrieved policies",
        }
        return json.dumps({"status": "FAIL", "fail_count": run["validation_fail_count"], **run["validation"]})

    result = deps.validate_chain.invoke(
        {
            "decision": json.dumps(run["decision"], indent=2),
            **_event_fields(run["event"]),
            "severity": run["classification"]["severity"],
            "policies": _policies_text(run["policy_bank"]),
        }
    )
    passed = score_passes(result.dimensions, result.overall_score, s.dimension_threshold, s.overall_threshold)
    if not passed:
        run["validation_fail_count"] += 1

    issues, remediation = list(result.issues_found), []
    for d in result.dimensions:
        if d.score < s.dimension_threshold:
            issues.append(f"{d.dimension} {d.score:.2f}: {d.feedback}")
            if d.remediation:
                remediation.append(f"[{d.dimension}] {d.remediation}")

    run["validation"] = {
        "validation_passed": passed,
        "overall_score": result.overall_score,
        "dimensions": [d.model_dump() for d in result.dimensions],
        "issues": issues,
        "remediation": remediation,
        "recommended_next_action": "accept" if passed else result.recommended_next_action,
    }
    return json.dumps({"status": "PASS" if passed else "FAIL", "fail_count": run["validation_fail_count"],
                       **run["validation"]})


TOOL_IMPLS: dict[str, Callable[..., str]] = {
    "search_policies_tool": _search,
    "draft_decision_tool": _draft,
    "redraft_decision_tool": _redraft,
    "self_validate_tool": _validate,
}


# =============================================================================
# 6. GRAPH NODES AND ROUTING
# =============================================================================


def escalation_reason(state: WorkflowState, s: Settings) -> str:
    conf = state.get("classification", {}).get("confidence", 1.0)
    if conf < s.confidence_threshold:
        return f"Low classifier confidence ({conf:.2f})"
    fails = state.get("validation_fail_count", 0)
    if fails >= s.max_validation_failures:
        return f"Validation failed {fails} times"
    return "Router agent could not produce a validated decision"


def make_nodes(deps: AgentDeps) -> dict[str, Callable]:
    s = deps.settings

    def classify_node(state: WorkflowState) -> dict:
        c = deps.classify_chain.invoke(state["event_data"]).model_dump()
        trail = state.get("reasoning_trail", []) + [
            f"Classify: {c['primary_disruption_type']} severity={c['severity']} conf={c['confidence']:.2f}"
        ]
        return {"classification": c, "reasoning_trail": trail}

    def setup_node(state: WorkflowState) -> dict:
        e, c = state["event_data"], state["classification"]
        context = (
            f"DISRUPTION EVENT:\n"
            f"Order {e['order_id']} | {e['delivery_status']} | {e['shipping_mode']}\n"
            f"Delay: {e['delay_gap']}d | Late risk: {e['late_risk']} | {e['customer_segment']}\n"
            f"Value: ${e['sales']} | {e['category']} | {e['region']}\n\n"
            f"CLASSIFICATION: {', '.join(c['disruption_types'])} | Primary: {c['primary_disruption_type']}\n"
            f"Severity: {c['severity']} ({c['severity_score']}) | Confidence: {c['confidence']}\n\n"
            f"Begin: search, draft, validate. Follow the validator's feedback."
        )
        return {
            "messages": [SystemMessage(content=deps.prompts.router_system), HumanMessage(content=context)],
            "agent_iterations": 0, "search_count": 0, "policy_bank": {},
            "routing_decision": {}, "validation_result": {}, "validation_fail_count": 0,
        }

    def agent_node(state: WorkflowState) -> dict:
        response = deps.router_llm.invoke(state["messages"])
        return {"messages": [response], "agent_iterations": state.get("agent_iterations", 0) + 1}

    def tools_node(state: WorkflowState) -> dict:
        # Copy this run's data out of the state, let the tools work on it, write it back.
        run = {
            "event": state["event_data"],
            "classification": state["classification"],
            "policy_bank": json.loads(json.dumps(state.get("policy_bank", {}))),
            "search_count": state.get("search_count", 0),
            "decision": dict(state.get("routing_decision", {})),
            "validation": dict(state.get("validation_result", {})),
            "validation_fail_count": state.get("validation_fail_count", 0),
        }
        out = []
        for call in state["messages"][-1].tool_calls:
            impl = TOOL_IMPLS.get(call["name"])
            try:
                content = impl(deps, run, **(call.get("args") or {})) if impl else json.dumps(
                    {"status": "ERROR", "message": f"Unknown tool {call['name']}"})
            except Exception as exc:  # a tool error goes back to the agent instead of crashing the run
                content = json.dumps({"status": "ERROR", "message": f"{type(exc).__name__}: {exc}"})
            out.append(ToolMessage(content=content, tool_call_id=call["id"], name=call["name"]))
        return {
            "messages": out,
            "policy_bank": run["policy_bank"],
            "search_count": run["search_count"],
            "routing_decision": run["decision"],
            "validation_result": run["validation"],
            "validation_fail_count": run["validation_fail_count"],
        }

    def safety_check(state: WorkflowState) -> dict:
        if state.get("validation_fail_count", 0) >= s.max_validation_failures:
            return {"messages": []}
        if state.get("validation_result", {}).get("validation_passed"):
            return {"messages": []}
        called = {tc["name"] for m in state["messages"] if isinstance(m, AIMessage)
                  for tc in (getattr(m, "tool_calls", None) or [])}
        # Nudge once more to validate, but never past the iteration cap (avoids an endless loop)
        if "self_validate_tool" not in called and state.get("agent_iterations", 0) < s.max_iterations:
            return {"messages": [HumanMessage(
                content="You did not call self_validate_tool. This is MANDATORY. Please validate now.")]}
        return {"messages": []}

    def deliver_node(state: WorkflowState) -> dict:
        decision = state.get("routing_decision", {}).get("decision", "monitor")
        return {
            "final_decision": decision,
            "requires_human": decision == "escalate_human",
            "reasoning_trail": state.get("reasoning_trail", []) + [f"Delivered: {decision}"],
        }

    def escalate_node(state: WorkflowState) -> dict:
        event, reason = state["event_data"], escalation_reason(state, s)
        # Pauses the run here. The Escalation Queue tab resumes it with Command(resume=...).
        resolution = interrupt({
            "reason": reason, "order_id": event["order_id"], "segment": event["customer_segment"],
            "value": event["sales"], "status": event["delivery_status"], "delay": event["delay_gap"],
            "agent_recommendation": state.get("routing_decision", {}).get("decision"),
        })
        trail = state.get("reasoning_trail", []) + [f"Escalated: {reason}"]
        if isinstance(resolution, dict):
            trail.append(f"Human resolution: {resolution.get('action')} -> {resolution.get('decision')}")
        return {
            "final_decision": "escalate_human",
            "requires_human": True,
            "escalation_reason": reason,
            "human_resolution": resolution if isinstance(resolution, dict) else {"action": str(resolution)},
            "reasoning_trail": trail,
        }

    return {"classify": classify_node, "setup": setup_node, "agent": agent_node, "tools": tools_node,
            "check": safety_check, "deliver": deliver_node, "escalate": escalate_node}


def make_confidence_gate(s: Settings) -> Callable[[WorkflowState], Literal["setup", "escalate"]]:
    def confidence_gate(state: WorkflowState) -> Literal["setup", "escalate"]:
        return "escalate" if state["classification"]["confidence"] < s.confidence_threshold else "setup"
    return confidence_gate


def make_agent_should_continue(s: Settings) -> Callable[[WorkflowState], Literal["tools", "check"]]:
    def agent_should_continue(state: WorkflowState) -> Literal["tools", "check"]:
        if state.get("validation_result", {}).get("validation_passed"):
            return "check"
        if state.get("validation_fail_count", 0) >= s.max_validation_failures:
            return "check"
        if state.get("agent_iterations", 0) >= s.max_iterations:
            return "check"
        return "tools" if getattr(state["messages"][-1], "tool_calls", None) else "check"
    return agent_should_continue


def make_after_check_route(s: Settings) -> Callable[[WorkflowState], Literal["agent", "deliver", "escalate"]]:
    def after_check_route(state: WorkflowState) -> Literal["agent", "deliver", "escalate"]:
        last = state["messages"][-1]
        if isinstance(last, HumanMessage) and "MANDATORY" in last.content:
            return "agent"
        validation = state.get("validation_result", {})
        if state.get("validation_fail_count", 0) >= s.max_validation_failures:
            return "escalate"
        if validation.get("validation_passed"):
            return "deliver"
        if state.get("routing_decision") and validation.get("overall_score", 0) >= 0.6:
            return "deliver"
        return "escalate"
    return after_check_route


# =============================================================================
# 7. GRAPH ASSEMBLY AND CHECKPOINTERS
# =============================================================================


def build_real_deps(settings: Settings, prompt_version: str) -> AgentDeps:
    from langchain_openai import ChatOpenAI

    prompts = load_prompts(str(settings.prompts_dir), prompt_version)
    llm_fast = ChatOpenAI(model=settings.fast_model, temperature=0)
    llm_validator = ChatOpenAI(model=settings.validator_model, temperature=0)
    return AgentDeps(
        settings=settings,
        prompts=prompts,
        classify_chain=prompts.classify | llm_fast.with_structured_output(DisruptionClassification),
        draft_chain=prompts.draft | llm_fast.with_structured_output(RoutingDecision),
        validate_chain=prompts.validate | llm_validator.with_structured_output(ValidationResult),
        redraft_chain=prompts.redraft | llm_fast.with_structured_output(RoutingDecision),
        router_llm=llm_fast.bind_tools(ROUTER_TOOLS),
        vectorstore=build_vectorstore(str(settings.policy_file), settings.embedding_model),
    )


def compile_graph(deps: AgentDeps, checkpointer: Any | None = None):
    s, nodes = deps.settings, make_nodes(deps)
    workflow = StateGraph(WorkflowState)
    for name, fn in nodes.items():
        workflow.add_node(name, fn)

    workflow.add_edge(START, "classify")
    workflow.add_conditional_edges("classify", make_confidence_gate(s), {"setup": "setup", "escalate": "escalate"})
    workflow.add_edge("setup", "agent")
    workflow.add_conditional_edges("agent", make_agent_should_continue(s), {"tools": "tools", "check": "check"})
    workflow.add_edge("tools", "agent")
    workflow.add_conditional_edges("check", make_after_check_route(s),
                                   {"agent": "agent", "deliver": "deliver", "escalate": "escalate"})
    workflow.add_edge("deliver", END)
    workflow.add_edge("escalate", END)
    return workflow.compile(checkpointer=checkpointer)


def make_sqlite_checkpointer(settings: Settings):
    """Saves every step to disk, so paused escalations survive a container restart."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(settings.checkpoint_db), check_same_thread=False))


def make_memory_checkpointer():
    """In-memory checkpointer for tests and CI evals."""
    from langgraph.checkpoint.memory import MemorySaver

    return MemorySaver()
