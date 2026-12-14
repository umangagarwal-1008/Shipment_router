"""Storage and measurement.

  1. Audit store   SQLite record of every decision, human action, feedback item and user action
  2. Evaluation    scoring functions and the CI quality gates
  3. Metrics       numbers for the Monitoring tab (local audit log + LangSmith)
"""

from __future__ import annotations

import json
import os
import sqlite3
import statistics
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def langsmith_enabled() -> bool:
    return bool(os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY"))


# =============================================================================
# 1. AUDIT STORE
# =============================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, ts TEXT NOT NULL, user TEXT, source TEXT,
    order_id TEXT, app_version TEXT, prompt_version TEXT, rollout_arm TEXT, status TEXT,
    final_decision TEXT, expected_decision TEXT, decision_correct INTEGER, requires_human INTEGER,
    escalation_reason TEXT, classifier_confidence REAL, decision_confidence REAL, validation_score REAL,
    validation_failures INTEGER, citations TEXT, policies_retrieved TEXT, latency_s REAL, total_tokens INTEGER,
    error TEXT, event TEXT, routing TEXT, trail TEXT,
    human_action TEXT, human_decision TEXT, human_note TEXT, human_user TEXT, human_ts TEXT
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, ts TEXT NOT NULL, user TEXT,
    is_correct INTEGER, correct_decision TEXT, comment TEXT, sent_to_langsmith INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, user TEXT, action TEXT, detail TEXT
);
"""


class AuditStore:
    def __init__(self, db_path: Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()

    def _df(self, sql: str) -> pd.DataFrame:
        with self._lock:
            return pd.read_sql_query(sql, self._conn)

    # runs
    def record_run(self, row: dict[str, Any]) -> None:
        row = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in row.items()}
        cols, marks = ", ".join(row), ", ".join("?" for _ in row)
        self._exec(f"INSERT OR REPLACE INTO runs ({cols}) VALUES ({marks})", tuple(row.values()))

    def record_human_action(self, thread_id: str, user: str, action: str, decision: str, note: str) -> None:
        self._exec(
            "UPDATE runs SET status='resolved', human_action=?, human_decision=?, human_note=?, human_user=?, "
            "human_ts=? WHERE thread_id=?",
            (action, decision, note, user, now_iso(), thread_id),
        )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def runs_df(self) -> pd.DataFrame:
        return self._df("SELECT * FROM runs ORDER BY ts DESC")

    def pending_reviews(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM runs WHERE status='pending_review' ORDER BY ts").fetchall()
        return [dict(r) for r in rows]

    # feedback
    def record_feedback(self, run_id: str, user: str, is_correct: bool, correct_decision: str, comment: str,
                        sent: bool) -> None:
        self._exec(
            "INSERT INTO feedback (run_id, ts, user, is_correct, correct_decision, comment, sent_to_langsmith) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, now_iso(), user, int(is_correct), correct_decision, comment, int(sent)),
        )

    def feedback_df(self) -> pd.DataFrame:
        return self._df(
            "SELECT f.*, r.order_id, r.final_decision, r.prompt_version, r.app_version, r.event "
            "FROM feedback f LEFT JOIN runs r ON f.run_id = r.run_id ORDER BY f.ts DESC"
        )

    # user activity
    def log_activity(self, user: str, action: str, detail: str = "") -> None:
        self._exec("INSERT INTO activity (ts, user, action, detail) VALUES (?, ?, ?, ?)",
                   (now_iso(), user, action, detail))

    def activity_df(self) -> pd.DataFrame:
        return self._df("SELECT * FROM activity ORDER BY ts DESC")


# =============================================================================
# 2. EVALUATION (used by scripts/eval.py in CI)
# =============================================================================


def expected_policy_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value.strip():
        return []
    return [p.strip() for p in value.split("|") if p.strip()]


def policy_recall(retrieved: list[str], expected_policies: Any) -> float:
    expected = expected_policy_list(expected_policies)
    if not expected:
        return 1.0
    return sum(1 for p in expected if p in (retrieved or [])) / len(expected)


def escalation_correct(final_decision: str, expected: str) -> bool | None:
    """Only scored when the case must go to a human. Missing one is a safety failure."""
    if expected != "escalate_human":
        return None
    return final_decision == "escalate_human"


def judge_reasoning(judge_chain: Any, result: dict[str, Any]) -> float:
    routing = result.get("routing") or {}
    if not routing:
        return 0.0
    event, cls = result.get("event") or {}, result.get("classification") or {}
    try:
        out = judge_chain.invoke({
            "context": f"severity={cls.get('severity', '')} delay={event.get('delay_gap')}d",
            "decision": routing.get("decision", ""),
            "confidence": routing.get("confidence", 0),
            "reasoning": (routing.get("reasoning") or "")[:300],
            "citations": ", ".join(routing.get("policy_citations", [])),
            "plan": "; ".join((routing.get("action_plan") or [])[:3]),
        })
        return float(out.overall_quality)
    except Exception:
        return 0.0


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(pct * (len(ordered) - 1))))]


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"cases": 0}
    esc = [r["escalation_correct"] for r in rows if r.get("escalation_correct") is not None]
    lat = [r["latency_s"] for r in rows if r.get("latency_s") is not None]
    rq = [r["reasoning_quality"] for r in rows if r.get("reasoning_quality") is not None]
    return {
        "cases": n,
        "decision_accuracy": round(sum(r["decision_correct"] for r in rows) / n, 3),
        "policy_recall": round(statistics.mean(r["policy_recall"] for r in rows), 3),
        "reasoning_quality": round(statistics.mean(rq), 3) if rq else None,
        "escalation_recall": round(sum(esc) / len(esc), 3) if esc else None,
        "error_rate": round(sum(1 for r in rows if r.get("error")) / n, 3),
        "hitl_rate": round(sum(1 for r in rows if r.get("final_decision") == "escalate_human") / n, 3),
        "latency_p50_s": round(percentile(lat, 0.5), 2),
        "latency_p95_s": round(percentile(lat, 0.95), 2),
        "avg_tokens": round(statistics.mean(r.get("total_tokens", 0) for r in rows)),
        "failed_cases": [{"order_id": r["order_id"], "expected": r["expected_decision"], "actual": r["final_decision"]}
                         for r in rows if not r["decision_correct"]],
    }


def check_gates(summary: dict[str, Any], gates: dict[str, float],
                baseline: dict[str, Any] | None = None) -> list[str]:
    """Readable list of failed gates. Empty list means the release can ship."""
    failures = []
    checks = [
        ("decision_accuracy", ">=", gates.get("decision_accuracy_min")),
        ("policy_recall", ">=", gates.get("policy_recall_min")),
        ("reasoning_quality", ">=", gates.get("reasoning_quality_min")),
        ("escalation_recall", ">=", gates.get("escalation_recall_min")),
        ("error_rate", "<=", gates.get("error_rate_max")),
        ("latency_p95_s", "<=", gates.get("latency_p95_max_s")),
    ]
    for metric, op, limit in checks:
        value = summary.get(metric)
        if limit is None or value is None:
            continue
        if not (value >= limit if op == ">=" else value <= limit):
            failures.append(f"{metric} = {value} (gate {op} {limit})")
    if baseline and gates.get("max_accuracy_regression") is not None:
        drop = (baseline.get("decision_accuracy") or 0) - (summary.get("decision_accuracy") or 0)
        if drop > gates["max_accuracy_regression"]:
            failures.append(f"decision_accuracy regressed by {drop:.3f} vs baseline "
                            f"(allowed {gates['max_accuracy_regression']})")
    return failures


# =============================================================================
# 3. METRICS (Monitoring tab)
# =============================================================================


def kpis(df: pd.DataFrame) -> dict[str, Any]:
    if df.empty:
        return {}
    n, lat, labelled = len(df), df["latency_s"].dropna().tolist(), df["decision_correct"].dropna()
    return {
        "runs": n,
        "error_rate": round((df["status"] == "error").sum() / n, 3),
        "hitl_rate": round((df["final_decision"] == "escalate_human").sum() / n, 3),
        "pending_reviews": int((df["status"] == "pending_review").sum()),
        "accuracy_vs_golden": round(labelled.mean(), 3) if len(labelled) else None,
        "latency_p50_s": round(percentile(lat, 0.5), 2),
        "latency_p95_s": round(percentile(lat, 0.95), 2),
        "avg_tokens": int(df["total_tokens"].fillna(0).mean()),
    }


def by_version(df: pd.DataFrame) -> pd.DataFrame:
    """One row per prompt version and rollout arm: the canary comparison table."""
    if df.empty:
        return df
    return df.groupby(["prompt_version", "rollout_arm"]).agg(
        runs=("run_id", "count"),
        accuracy_vs_golden=("decision_correct", "mean"),
        hitl_rate=("requires_human", "mean"),
        errors=("error", lambda s: s.notna().sum()),
        latency_p50_s=("latency_s", "median"),
        avg_tokens=("total_tokens", "mean"),
    ).reset_index().round(3)


def dispatcher_agreement(feedback: pd.DataFrame) -> pd.DataFrame:
    if feedback.empty:
        return feedback
    return feedback.groupby("prompt_version").agg(
        feedback_items=("id", "count"), agreement=("is_correct", "mean")).reset_index().round(3)


def feedback_to_golden_rows(feedback: pd.DataFrame) -> pd.DataFrame:
    """Wrong decisions with a correction become candidate rows for data/golden_cases.csv."""
    rows = []
    for _, fb in feedback.iterrows():
        if fb.get("is_correct") == 1 or not fb.get("correct_decision"):
            continue
        try:
            e = json.loads(fb["event"])
        except Exception:
            continue
        rows.append({
            "Order Id": e["order_id"], "Type": "DEBIT",
            "Days for shipping (real)": e["days_real"], "Days for shipment (scheduled)": e["days_scheduled"],
            "Delivery Status": e["delivery_status"], "Late_delivery_risk": e["late_risk"],
            "Order Status": "CANCELED" if e["delivery_status"] == "Shipping canceled" else "COMPLETE",
            "Shipping Mode": e["shipping_mode"], "Order Region": e["region"], "Order City": e.get("city", ""),
            "Order Country": "", "Customer Segment": e["customer_segment"], "Category Name": e["category"],
            "Sales": e["sales"], "Order Item Quantity": 1, "delay_gap": e["delay_gap"],
            "decision_expected": fb["correct_decision"], "expected_policies": "",
            "label": fb.get("comment") or "", "source": "from_feedback_needs_review",
        })
    return pd.DataFrame(rows).drop_duplicates(subset=["Order Id"]) if rows else pd.DataFrame()


def fetch_langsmith_runs(project: str, max_runs: int = 200, run_name: str = "shipment-router") -> pd.DataFrame | None:
    """Top level runs from LangSmith with latency, tokens, cost, errors and version tags."""
    if not langsmith_enabled():
        return None
    try:
        from langsmith import Client

        runs = list(Client().list_runs(project_name=project, is_root=True, limit=max_runs,
                                       filter=f'eq(name, "{run_name}")'))
    except Exception:
        return None
    records = []
    for r in runs:
        meta = (r.extra or {}).get("metadata", {}) if getattr(r, "extra", None) else {}
        records.append({
            "run_id": str(r.id),
            "start_time": r.start_time,
            "latency_s": (r.end_time - r.start_time).total_seconds() if r.start_time and r.end_time else None,
            "total_tokens": r.total_tokens or 0,
            "total_cost": float(r.total_cost) if getattr(r, "total_cost", None) is not None else None,
            "error": r.error,
            "final_decision": (r.outputs or {}).get("final_decision", ""),
            "prompt_version": meta.get("prompt_version"),
            "rollout_arm": meta.get("rollout_arm"),
            "user": meta.get("user"),
            "url": getattr(r, "url", None),
        })
    return pd.DataFrame(records)
