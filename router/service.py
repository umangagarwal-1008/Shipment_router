"""The front desk between the app and the agent.

Every run goes through RouterService.run_case(), which:
  1. picks the prompt version (stable, or canary for CANARY_PERCENT of requests)
  2. tags the LangSmith trace with app version, prompt version, rollout arm and user
  3. measures latency and tokens
  4. fails safe: a crash becomes a human escalation, never a silent wrong answer
  5. writes the audit log

It also resumes paused escalations and sends dispatcher feedback to LangSmith.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

from langchain_core.callbacks import get_usage_metadata_callback
from langgraph.types import Command

from .agent import (
    Settings,
    build_real_deps,
    compile_graph,
    get_settings,
    make_sqlite_checkpointer,
)
from .store import AuditStore, langsmith_enabled, now_iso

log = logging.getLogger("router")
RUN_NAME = "shipment-router"


# =============================================================================
# Logging: one JSON line per event, read with `docker compose logs`
# =============================================================================

_STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
                   "msg": record.getMessage(), "app_version": os.environ.get("APP_VERSION", "dev")}
        payload.update({k: v for k, v in record.__dict__.items() if k not in _STANDARD_ATTRS})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def setup_logging() -> None:
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.handlers = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO"))


# =============================================================================
# Canary: which prompt version serves this request
# =============================================================================


def canary_arm(request_key: str, percent: int) -> bool:
    """True if this request goes to the canary. A stable hash keeps the split reproducible."""
    if percent <= 0:
        return False
    if percent >= 100:
        return True
    return int(hashlib.sha256(request_key.encode()).hexdigest(), 16) % 100 < percent


def choose_version(settings: Settings, request_key: str, force_version: str | None = None) -> tuple[str, str]:
    if force_version:
        return force_version, "forced"
    if settings.canary_prompt_version and canary_arm(request_key, settings.canary_percent):
        return settings.canary_prompt_version, "canary"
    return settings.prompt_version, "stable"


def _pending_interrupt(snapshot) -> dict[str, Any] | None:
    for task in getattr(snapshot, "tasks", ()) or ():
        for intr in getattr(task, "interrupts", ()) or ():
            return intr.value if isinstance(intr.value, dict) else {"value": intr.value}
    return None


# =============================================================================
# RouterService
# =============================================================================


class RouterService:
    def __init__(self, settings: Settings | None = None, checkpointer: Any = None,
                 audit: AuditStore | None = None, graph_factory: Callable[[str], Any] | None = None):
        self.settings = settings or get_settings()
        self.checkpointer = checkpointer if checkpointer is not None else make_sqlite_checkpointer(self.settings)
        self.audit = audit or AuditStore(self.settings.audit_db)
        self._graphs: dict[str, Any] = {}
        self._graph_factory = graph_factory or (
            lambda version: compile_graph(build_real_deps(self.settings, version), self.checkpointer))

    def graph(self, version: str):
        """One compiled graph per prompt version, built on first use."""
        if version not in self._graphs:
            self._graphs[version] = self._graph_factory(version)
        return self._graphs[version]

    def _config(self, thread_id: str, run_id: str, version: str, arm: str, user: str, source: str,
                order_id: str, extra_tags: tuple[str, ...] = ()) -> dict[str, Any]:
        s = self.settings
        return {
            "configurable": {"thread_id": thread_id},
            "run_id": run_id,
            "run_name": RUN_NAME,
            "recursion_limit": 50,
            "tags": [f"app:{s.app_version}", f"prompt:{version}", f"arm:{arm}", f"source:{source}", *extra_tags],
            "metadata": {"app_version": s.app_version, "prompt_version": version, "rollout_arm": arm,
                         "user": user, "source": source, "order_id": order_id, "thread_id": thread_id},
        }

    def run_case(self, event: dict[str, Any], user: str = "anonymous", source: str = "ui",
                 expected_decision: str | None = None, force_version: str | None = None) -> dict[str, Any]:
        thread_id = f"{event['order_id']}-{uuid.uuid4().hex[:8]}"
        run_id = str(uuid.uuid4())
        version, arm = choose_version(self.settings, thread_id, force_version)
        config = self._config(thread_id, run_id, version, arm, user, source, event["order_id"])

        started = time.perf_counter()
        error, state, pending, tokens = None, {}, None, 0
        try:
            app = self.graph(version)
            with get_usage_metadata_callback() as usage:
                app.invoke({"event_data": event, "reasoning_trail": [], "messages": []}, config)
            tokens = int(sum((u or {}).get("total_tokens", 0) for u in usage.usage_metadata.values()))
            snapshot = app.get_state({"configurable": {"thread_id": thread_id}})
            state = dict(snapshot.values)
            pending = _pending_interrupt(snapshot) if snapshot.next else None
        except Exception as exc:  # fail safe: any crash becomes a human escalation
            error = f"{type(exc).__name__}: {exc}"
            log.exception("run failed", extra={"run_id": run_id, "order_id": event.get("order_id")})
        latency = time.perf_counter() - started

        if error:
            status, final, reason = "error", "escalate_human", f"System error, routed to human: {error}"
        elif pending is not None:
            status, final, reason = "pending_review", "escalate_human", pending.get("reason", "")
        else:
            status, final, reason = "completed", state.get("final_decision", ""), state.get("escalation_reason", "")

        routing = state.get("routing_decision", {}) or {}
        validation = state.get("validation_result", {}) or {}
        result = {
            "run_id": run_id, "thread_id": thread_id, "ts": now_iso(), "user": user, "source": source,
            "order_id": event["order_id"], "app_version": self.settings.app_version,
            "prompt_version": version, "rollout_arm": arm, "status": status, "final_decision": final,
            "expected_decision": expected_decision,
            "decision_correct": None if not expected_decision else int(final == expected_decision),
            "requires_human": int(final == "escalate_human"), "escalation_reason": reason,
            "classifier_confidence": (state.get("classification") or {}).get("confidence"),
            "decision_confidence": routing.get("confidence"),
            "validation_score": validation.get("overall_score"),
            "validation_failures": state.get("validation_fail_count", 0),
            "citations": routing.get("policy_citations", []),
            "policies_retrieved": sorted((state.get("policy_bank") or {}).keys()),
            "latency_s": round(latency, 2), "total_tokens": tokens, "error": error,
            "event": event, "routing": routing, "trail": state.get("reasoning_trail", []),
        }
        self.audit.record_run(result)
        self.audit.log_activity(user, "run_case", f"{event['order_id']} -> {final} ({version}/{arm})")
        log.info("run complete", extra={"run_id": run_id, "decision": final, "version": version, "arm": arm})

        result.update(classification=state.get("classification", {}), validation=validation,
                      policy_bank=state.get("policy_bank", {}), pending=pending)
        return result

    def resume(self, thread_id: str, user: str, action: str, decision: str, note: str = "") -> dict[str, Any]:
        """Continue a paused escalation with the dispatcher's resolution."""
        df = self.audit.runs_df()
        match = df[df["thread_id"] == thread_id]
        if match.empty:
            raise ValueError(f"Unknown thread {thread_id}")
        row = match.iloc[0]
        config = self._config(thread_id, str(uuid.uuid4()), row["prompt_version"], row["rollout_arm"], user,
                              "hitl_resume", row["order_id"], ("hitl",))
        self.graph(row["prompt_version"]).invoke(
            Command(resume={"action": action, "decision": decision, "note": note, "user": user}), config)
        self.audit.record_human_action(thread_id, user, action, decision, note)
        self.audit.log_activity(user, "resolve_escalation", f"{row['order_id']}: {action} -> {decision}")
        if action == "override":
            self._send_feedback(row["run_id"], "human_override", 0, decision, note)
        return {"thread_id": thread_id, "action": action, "decision": decision}

    def submit_feedback(self, run_id: str, user: str, is_correct: bool, correct_decision: str = "",
                        comment: str = "") -> bool:
        sent = self._send_feedback(run_id, "dispatcher_correct", int(is_correct), correct_decision or None, comment)
        self.audit.record_feedback(run_id, user, is_correct, correct_decision, comment, sent)
        self.audit.log_activity(user, "feedback", f"{run_id}: correct={is_correct} {correct_decision}")
        return sent

    @staticmethod
    def _send_feedback(run_id: str, key: str, score: int, correct_decision: str | None, comment: str) -> bool:
        """Attach feedback to the run's trace in LangSmith."""
        if not langsmith_enabled():
            return False
        try:
            from langsmith import Client

            Client().create_feedback(
                run_id=run_id, key=key, score=score,
                correction={"decision": correct_decision} if correct_decision else None,
                comment=comment or None, stop_after_attempt=2,
            )
            return True
        except Exception as exc:
            log.warning("LangSmith feedback not sent: %s", exc)
            return False
