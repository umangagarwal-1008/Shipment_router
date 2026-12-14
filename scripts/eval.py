"""Runs the golden test set through the agent and checks the quality gates in release.yaml.

  python scripts/eval.py                                    # active prompt version from release.yaml
  python scripts/eval.py --prompt-version v1.1 --baseline-version v1.0
  python scripts/eval.py --sync                             # first push data/golden_cases.csv to LangSmith
  python scripts/eval.py --sync-only                        # only sync the dataset
  python scripts/eval.py --mode local                       # do not create a LangSmith experiment

This is the notebook's run_test_case loop, made automatic. CI runs it on every pull request.
Exit code 1 when a gate fails, so the pull request is blocked.
Writes eval_results/<version>.json and eval_results/summary.md (posted as a PR comment).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from router.agent import (
    ReasoningEvaluation,
    get_settings,
    load_golden,
    load_prompts,
    make_memory_checkpointer,
    prepare_event_data,
    read_release_file,
)
from router.service import RouterService
from router.store import (
    AuditStore,
    check_gates,
    escalation_correct,
    judge_reasoning,
    policy_recall,
    summarize,
)

# ----------------------------------------------------------------------------- dataset sync


def sync_dataset(settings) -> None:
    """data/golden_cases.csv in Git is the source of truth; LangSmith gets a copy for experiments."""
    from langsmith import Client

    client = Client()
    rows = {r["Order Id"]: r for r in load_golden(settings.golden_file).fillna("").to_dict(orient="records")}
    name = settings.langsmith_dataset
    ds = client.read_dataset(dataset_name=name) if client.has_dataset(dataset_name=name) else \
        client.create_dataset(name, description="Golden routing decisions (from Git)")

    existing = {ex.inputs["row"]["Order Id"]: ex for ex in client.list_examples(dataset_id=ds.id)}
    stale = [ex.id for oid, ex in existing.items()
             if oid not in rows or json.dumps(ex.inputs["row"], sort_keys=True, default=str)
             != json.dumps(rows[oid], sort_keys=True, default=str)]
    for ex_id in stale:
        client.delete_example(ex_id)
    kept = {oid for oid, ex in existing.items() if ex.id not in stale}
    new = [r for oid, r in rows.items() if oid not in kept]
    if new:
        client.create_examples(
            dataset_id=ds.id,
            inputs=[{"row": r} for r in new],
            outputs=[{"decision_expected": r["decision_expected"], "expected_policies": r["expected_policies"]}
                     for r in new],
            metadata=[{"order_id": r["Order Id"], "source": r.get("source", "")} for r in new],
        )
    print(f"Dataset '{name}': {len(rows)} rows, {len(new)} added or updated, {len(stale)} replaced or removed")


# ----------------------------------------------------------------------------- scoring


def make_service(settings) -> RouterService:
    tmp = Path(tempfile.mkdtemp(prefix="eval_"))
    return RouterService(settings, make_memory_checkpointer(), AuditStore(tmp / "audit.sqlite"))


def make_judge(settings, version: str):
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(model=settings.validator_model, temperature=0)
    return load_prompts(str(settings.prompts_dir), version).judge | llm.with_structured_output(ReasoningEvaluation)


def score_case(service: RouterService, judge, version: str, row: dict[str, Any]) -> dict[str, Any]:
    event, expected = prepare_event_data(row), row["decision_expected"]
    r = service.run_case(event, user="ci-eval", source="eval", expected_decision=expected, force_version=version)
    return {
        "order_id": event["order_id"], "expected_decision": expected, "final_decision": r["final_decision"],
        "decision_correct": r["final_decision"] == expected,
        "policy_recall": policy_recall(r["policies_retrieved"], row.get("expected_policies")),
        "escalation_correct": escalation_correct(r["final_decision"], expected),
        "reasoning_quality": judge_reasoning(judge, r) if judge else None,
        "latency_s": r["latency_s"], "total_tokens": r["total_tokens"], "error": r["error"], "run_id": r["run_id"],
    }


def run_cases(settings, version: str, rows: list[dict], args) -> list[dict]:
    service = make_service(settings)
    judge = None if args.no_judge else make_judge(settings, version)
    if args.mode == "local":
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            return list(pool.map(lambda r: score_case(service, judge, version, r), rows))

    # LangSmith mode: same scoring, run through langsmith.evaluate so each version becomes an
    # experiment on the dataset that can be compared side by side in the LangSmith UI.
    from langsmith import Client, evaluate

    by_id, collected = {r["Order Id"]: r for r in rows}, []
    examples = [ex for ex in Client().list_examples(dataset_name=settings.langsmith_dataset)
                if ex.inputs["row"]["Order Id"] in by_id]
    if not examples:
        raise SystemExit("LangSmith dataset is empty or missing. Run: python scripts/eval.py --sync-only")

    def target(inputs: dict) -> dict:
        scored = score_case(service, judge, version, by_id[inputs["row"]["Order Id"]])
        collected.append(scored)
        return scored

    def decision_eval(outputs: dict, reference_outputs: dict) -> dict:
        return {"key": "decision_correct", "score": int(outputs["final_decision"] == reference_outputs["decision_expected"])}

    def recall_eval(outputs: dict) -> dict:
        return {"key": "policy_recall", "score": outputs["policy_recall"]}

    def reasoning_eval(outputs: dict) -> dict:
        return {"key": "reasoning_quality", "score": outputs["reasoning_quality"]}

    evaluate(target, data=examples, evaluators=[decision_eval, recall_eval, reasoning_eval],
             experiment_prefix=f"router-{version}", max_concurrency=args.concurrency,
             metadata={"prompt_version": version, "git_sha": os.environ.get("GITHUB_SHA", "local")})
    return collected


def evaluate_version(settings, version: str, rows: list[dict], args) -> dict[str, Any]:
    print(f"\n=== Evaluating prompt version {version} on {len(rows)} cases ({args.mode}) ===")
    results = run_cases(settings, version, rows, args)
    summary = {**summarize(results), "prompt_version": version}
    for r in sorted(results, key=lambda x: x["order_id"]):
        print(f"  {'PASS' if r['decision_correct'] else 'FAIL'} {r['order_id']:<6} "
              f"expected={r['expected_decision']:<15} actual={r['final_decision']}")
    return {"summary": summary, "cases": results}


def to_markdown(cand: dict, base: dict | None, failures: list[str]) -> str:
    c, b = cand["summary"], base["summary"] if base else None
    metrics = ["decision_accuracy", "policy_recall", "reasoning_quality", "escalation_recall", "error_rate",
               "hitl_rate", "latency_p50_s", "latency_p95_s", "avg_tokens"]
    lines = ["## Agent evaluation", "",
             f"| Metric | {c['prompt_version']} (candidate) |" + (f" {b['prompt_version']} (baseline) |" if b else ""),
             "|---|---|" + ("---|" if b else "")]
    lines += [f"| {m} | {c.get(m)} |" + (f" {b.get(m)} |" if b else "") for m in metrics]
    lines += ["", f"Cases: {c['cases']}", ""]
    if c.get("failed_cases"):
        lines.append("Failed cases: " + ", ".join(
            f"{f['order_id']} (expected {f['expected']}, got {f['actual']})" for f in c["failed_cases"]))
    lines += ["", "**Gates: PASS**" if not failures else "**Gates: FAIL**\n\n" + "\n".join(f"- {f}" for f in failures)]
    return "\n".join(lines)


def main() -> int:
    settings = get_settings()
    p = argparse.ArgumentParser()
    p.add_argument("--prompt-version", default=settings.prompt_version)
    p.add_argument("--baseline-version", default=None)
    p.add_argument("--mode", choices=["local", "langsmith"],
                   default="langsmith" if os.environ.get("LANGSMITH_API_KEY") else "local")
    p.add_argument("--sync", action="store_true", help="Sync the golden CSV to LangSmith first")
    p.add_argument("--sync-only", action="store_true")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--limit", type=int, default=None, help="Only the first N cases")
    p.add_argument("--no-judge", action="store_true", help="Skip the LLM reasoning judge")
    p.add_argument("--out-dir", default=str(ROOT / "eval_results"))
    args = p.parse_args()

    if args.sync or args.sync_only:
        sync_dataset(settings)
        if args.sync_only:
            return 0

    rows = load_golden(settings.golden_file).to_dict(orient="records")[: args.limit]
    cand = evaluate_version(settings, args.prompt_version, rows, args)
    base = None
    if args.baseline_version and args.baseline_version != args.prompt_version:
        base = evaluate_version(settings, args.baseline_version, rows, args)

    failures = check_gates(cand["summary"], read_release_file()["gates"], base["summary"] if base else None)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for result in [cand, base]:
        if result:
            (out / f"{result['summary']['prompt_version']}.json").write_text(json.dumps(result, indent=2, default=str))
    md = to_markdown(cand, base, failures)
    (out / "summary.md").write_text(md)
    print("\n" + md)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
