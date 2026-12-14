"""Streamlit front end: one page, four tabs.

  Run Decision       run a golden case or a custom event, see the reasoning, give feedback
  Escalation Queue   cases the agent paused for a human; approve or override and the run resumes
  Monitoring         KPIs by prompt version and canary arm, plus LangSmith traces and cost
  Feedback and Audit feedback, new test case candidates, audit trail, user activity, eval results

Run with: streamlit run app.py
"""

import json
import os
from pathlib import Path

import pandas as pd
import streamlit as st

from router.agent import VALID_DECISIONS, get_settings, load_golden, prepare_event_data
from router.service import RouterService, setup_logging
from router.store import (
    by_version,
    dispatcher_agreement,
    feedback_to_golden_rows,
    fetch_langsmith_runs,
    kpis,
    langsmith_enabled,
)

ACCURACY_TARGET = 0.90
SEGMENTS = ["Consumer", "Corporate", "Home Office"]
MODES = ["Standard Class", "Second Class", "First Class", "Same Day"]
STATUSES = ["Late delivery", "Shipping on time", "Advance shipping", "Shipping canceled"]
CATEGORIES = ["Electronics", "Furniture", "Clothing", "Sports", "Books", "Fishing", "Water Sports", "Men's Footwear"]

st.set_page_config(page_title="Shipment Disruption Router", page_icon="📦", layout="wide")


@st.cache_resource
def get_service() -> RouterService:
    setup_logging()
    return RouterService(get_settings())


svc = get_service()
s = svc.settings

# ----------------------------------------------------------------------------- sidebar: user + release
with st.sidebar:
    st.markdown("### Signed in as")
    users = [u.strip() for u in os.environ.get("APP_USERS", "dispatcher-1,dispatcher-2,ops-lead").split(",")]
    user = st.selectbox("User", users, label_visibility="collapsed")
    if st.session_state.get("user") != user:
        st.session_state["user"] = user
        svc.audit.log_activity(user, "session_start")

    st.divider()
    st.markdown("### Release")
    st.markdown(f"App version: `{s.app_version}`  \nStable prompt: `{s.prompt_version}`")
    st.markdown(f"Canary: `{s.canary_prompt_version}` at **{s.canary_percent}%**"
                if s.canary_prompt_version and s.canary_percent > 0 else "Canary: off")
    st.markdown(f"LangSmith: {'connected' if langsmith_enabled() else 'not configured'}  \n"
                f"Project: `{s.langsmith_project}`")

st.title("📦 Shipment Disruption Router")
tab_run, tab_queue, tab_mon, tab_audit = st.tabs(
    ["Run Decision", "Escalation Queue", "Monitoring", "Feedback and Audit"])

# ============================================================================= RUN DECISION
with tab_run:
    golden = load_golden(s.golden_file)
    source = st.radio("Input", ["Golden test case", "Custom event"], horizontal=True)
    expected = None

    if source == "Golden test case":
        options = {f"{r['Order Id']}  |  {r.get('label', '')}": r for r in golden.to_dict(orient="records")}
        row = options[st.selectbox("Test case", list(options))]
        event, expected = prepare_event_data(row), row["decision_expected"]
        st.dataframe(pd.DataFrame([event]), hide_index=True, width="stretch")
        st.caption(f"Expected decision: **{expected}**  |  expected policies: {row['expected_policies']}"
                   f"  |  {row.get('source', '')}")
    else:
        c1, c2, c3 = st.columns(3)
        order_id = c1.text_input("Order ID", "CUSTOM-001")
        status = c1.selectbox("Delivery status", STATUSES)
        mode = c1.selectbox("Shipping mode", MODES)
        scheduled = c2.number_input("Days scheduled", 0, 30, 4)
        real = c2.number_input("Days real (projected)", 0, 60, 6)
        late_risk = c2.selectbox("Late delivery risk", [1, 0])
        segment = c3.selectbox("Customer segment", SEGMENTS)
        category = c3.selectbox("Category", CATEGORIES)
        sales = c3.number_input("Sales ($)", 0.0, 100000.0, 250.0)
        region = st.text_input("Region", "Western Europe")
        event = {"order_id": order_id, "delivery_status": status, "shipping_mode": mode,
                 "days_scheduled": int(scheduled), "days_real": int(real), "delay_gap": int(real - scheduled),
                 "late_risk": int(late_risk), "customer_segment": segment, "sales": float(sales),
                 "category": category, "region": region, "city": ""}

    with st.expander("Advanced: choose prompt version"):
        choice = st.selectbox("Prompt version", ["auto (stable / canary split)"] + s.available_prompt_versions())
        force = None if choice.startswith("auto") else choice

    b1, b2 = st.columns([1, 3])
    if b1.button("Run agent", type="primary"):
        with st.spinner("Agent is working: classify, search policies, draft, validate..."):
            st.session_state["last_result"] = svc.run_case(event, user=user, source="ui",
                                                           expected_decision=expected, force_version=force)
            st.session_state.pop("feedback_done", None)

    if b2.button("Run all golden cases (fills the dashboard)"):
        rows, results = golden.to_dict(orient="records"), []
        bar = st.progress(0.0)
        for i, r in enumerate(rows):
            res = svc.run_case(prepare_event_data(r), user=user, source="batch",
                               expected_decision=r["decision_expected"], force_version=force)
            results.append({"order_id": res["order_id"], "expected": r["decision_expected"],
                            "actual": res["final_decision"], "correct": res["decision_correct"] == 1,
                            "version": res["prompt_version"], "arm": res["rollout_arm"], "status": res["status"]})
            bar.progress((i + 1) / len(rows), text=f"{i + 1}/{len(rows)} {r['Order Id']}")
        out = pd.DataFrame(results)
        st.success(f"Accuracy: {out['correct'].mean():.0%} on {len(out)} cases")
        st.dataframe(out, hide_index=True, width="stretch")

    res = st.session_state.get("last_result")
    if res:
        st.divider()
        m = st.columns(5)
        m[0].metric("Decision", res["final_decision"])
        m[1].metric("Status", res["status"])
        m[2].metric("Version / arm", f"{res['prompt_version']} / {res['rollout_arm']}")
        m[3].metric("Latency", f"{res['latency_s']:.1f}s")
        m[4].metric("Tokens", f"{res['total_tokens']:,}")

        if res.get("expected_decision"):
            if res["decision_correct"]:
                st.success(f"Matches expected decision ({res['expected_decision']}).")
            else:
                st.error(f"Expected **{res['expected_decision']}**, agent returned **{res['final_decision']}**.")
        if res["status"] == "pending_review":
            st.warning(f"Paused for a dispatcher: {res['escalation_reason']}. See the **Escalation Queue** tab.")
        if res["error"]:
            st.error(f"Run failed and was routed to a human: {res['error']}")

        left, right = st.columns(2)
        routing = res.get("routing") or {}
        with left:
            st.subheader("Recommendation")
            if routing:
                st.markdown(f"**{routing.get('decision')}** (confidence {routing.get('confidence', 0):.2f})")
                for step in routing.get("action_plan", []):
                    st.markdown(f"- {step}")
                st.markdown(f"**Citations:** {', '.join(routing.get('policy_citations', []))}")
                st.markdown(f"**Reasoning:** {routing.get('reasoning', '')}")
        with right:
            st.subheader("Validation and trail")
            val = res.get("validation") or {}
            if val.get("dimensions"):
                st.dataframe(pd.DataFrame(val["dimensions"])[["dimension", "score", "feedback"]],
                             hide_index=True, width="stretch")
            for t in res.get("trail", []):
                st.markdown(f"- {t}")
            st.caption(f"Policies retrieved: {', '.join(res['policies_retrieved']) or 'none'}  |  "
                       f"LangSmith run id: `{res['run_id']}`")

        st.subheader("Dispatcher feedback")
        if st.session_state.get("feedback_done") == res["run_id"]:
            st.info("Feedback recorded.")
        else:
            with st.form("feedback"):
                verdict = st.radio("Is this recommendation correct?", ["Correct", "Wrong"], horizontal=True)
                corrected = st.selectbox("If wrong, what should it be?", [""] + VALID_DECISIONS)
                comment = st.text_area("Comment (optional)")
                if st.form_submit_button("Submit feedback"):
                    ok = verdict == "Correct"
                    if not ok and not corrected:
                        st.error("Pick the correct decision so this case can become a test case.")
                    else:
                        sent = svc.submit_feedback(res["run_id"], user, ok, corrected, comment)
                        st.session_state["feedback_done"] = res["run_id"]
                        st.success("Saved" + (" and sent to LangSmith." if sent else " locally."))

# ============================================================================= ESCALATION QUEUE
with tab_queue:
    pending = svc.audit.pending_reviews()
    if not pending:
        st.success("No cases waiting for a dispatcher.")
    else:
        st.caption(f"{len(pending)} case(s) paused by the agent. Your resolution resumes the saved run and is "
                   "written to the audit trail. Overrides are also sent to LangSmith.")
    for run in pending:
        ev = json.loads(run["event"]) if run["event"] else {}
        routing = json.loads(run["routing"]) if run["routing"] else {}
        with st.expander(f"{run['order_id']}  |  {ev.get('customer_segment', '')}  |  ${ev.get('sales', 0):,.2f}"
                         f"  |  {run['escalation_reason']}", expanded=len(pending) == 1):
            c1, c2 = st.columns(2)
            c1.json(ev, expanded=False)
            c1.caption(f"Queued {run['ts']} by {run['user']}, prompt {run['prompt_version']} ({run['rollout_arm']})")
            c2.markdown("**Agent's last recommendation**")
            c2.markdown(f"{routing.get('decision')} citing {', '.join(routing.get('policy_citations', []))}"
                        if routing else "None (agent stopped before drafting).")
            for t in json.loads(run["trail"]) if run["trail"] else []:
                c2.markdown(f"- {t}")
            with st.form(f"resolve_{run['thread_id']}"):
                action = st.radio("Resolution", ["approve", "override"], horizontal=True)
                default = routing.get("decision") if routing.get("decision") in VALID_DECISIONS else "hold"
                decision = st.selectbox("Final decision", VALID_DECISIONS, index=VALID_DECISIONS.index(default))
                note = st.text_input("Note")
                if st.form_submit_button("Resolve and resume run"):
                    if action == "approve" and routing and decision != routing.get("decision"):
                        st.error("Approve keeps the agent's decision. Choose override to change it.")
                    else:
                        svc.resume(run["thread_id"], user, action, decision, note)
                        st.rerun()

# ============================================================================= MONITORING
with tab_mon:
    runs = svc.audit.runs_df()
    if runs.empty:
        st.info("No runs logged yet. Run some cases in the Run Decision tab.")
    else:
        f1, f2 = st.columns(2)
        versions = sorted(runs["prompt_version"].dropna().unique())
        sources = sorted(runs["source"].dropna().unique())
        view = runs[runs["prompt_version"].isin(f1.multiselect("Prompt version", versions, default=versions))
                    & runs["source"].isin(f2.multiselect("Source", sources, default=sources))]
        k = kpis(view)
        if k:
            t = st.columns(6)
            t[0].metric("Runs", k["runs"])
            acc = k["accuracy_vs_golden"]
            t[1].metric("Accuracy (golden)", "n/a" if acc is None else f"{acc:.0%}",
                        delta=None if acc is None else f"{acc - ACCURACY_TARGET:+.0%} vs 90% target")
            t[2].metric("Escalation rate", f"{k['hitl_rate']:.0%}")
            t[3].metric("Error rate", f"{k['error_rate']:.0%}")
            t[4].metric("Latency p50 / p95", f"{k['latency_p50_s']:.0f}s / {k['latency_p95_s']:.0f}s")
            t[5].metric("Avg tokens / run", f"{k['avg_tokens']:,}")
            if k["error_rate"] > 0:
                st.error("There are failed runs. Check Recent runs and the container logs.")
            if k["pending_reviews"]:
                st.warning(f"{k['pending_reviews']} case(s) waiting in the Escalation Queue.")

            st.subheader("By release and canary arm")
            st.dataframe(by_version(view), hide_index=True, width="stretch")

            c1, c2 = st.columns(2)
            c1.subheader("Decision distribution")
            dist = view["final_decision"].value_counts().rename_axis("decision").reset_index(name="runs")
            c1.bar_chart(dist, x="decision", y="runs", horizontal=True)
            c2.subheader("Latency per run (seconds)")
            lat = view.assign(ts=pd.to_datetime(view["ts"])).sort_values("ts")[["ts", "latency_s"]]
            c2.line_chart(lat.set_index("ts"))

            st.subheader("Dispatcher agreement")
            agreement = dispatcher_agreement(svc.audit.feedback_df())
            if agreement.empty:
                st.caption("No feedback yet.")
            else:
                st.dataframe(agreement, hide_index=True, width="stretch")

            st.subheader("Recent runs")
            cols = ["ts", "order_id", "user", "source", "prompt_version", "rollout_arm", "status", "final_decision",
                    "expected_decision", "decision_correct", "latency_s", "total_tokens", "error", "run_id"]
            st.dataframe(view[cols].head(100), hide_index=True, width="stretch")

    st.divider()
    st.subheader("LangSmith")
    if not langsmith_enabled():
        st.caption("Set LANGSMITH_API_KEY to see traces, token cost and errors from LangSmith here.")
    else:
        if st.button("Fetch latest runs from LangSmith"):
            st.session_state["ls_runs"] = fetch_langsmith_runs(s.langsmith_project)
        ls = st.session_state.get("ls_runs")
        if ls is not None and not ls.empty:
            t = st.columns(3)
            t[0].metric("Traced runs", len(ls))
            t[1].metric("Errors", int(ls["error"].notna().sum()))
            cost = ls["total_cost"].dropna()
            t[2].metric("Total cost", f"${cost.sum():.4f}" if len(cost) else "n/a")
            st.dataframe(ls, hide_index=True, width="stretch",
                         column_config={"url": st.column_config.LinkColumn("Trace", display_text="open")})

# ============================================================================= FEEDBACK AND AUDIT
with tab_audit:
    fb_tab, audit_tab, act_tab, eval_tab = st.tabs(["Feedback", "Audit trail", "User activity", "Eval results"])
    with fb_tab:
        fb = svc.audit.feedback_df()
        if fb.empty:
            st.info("No feedback yet.")
        else:
            st.dataframe(fb.drop(columns=["event"]), hide_index=True, width="stretch")
            candidates = feedback_to_golden_rows(fb)
            st.subheader("New test case candidates")
            st.caption("Wrong decisions with a correction. Review, fill expected_policies, and add them to "
                       "data/golden_cases.csv in a pull request. CI then tests the next release on them.")
            if not candidates.empty:
                st.dataframe(candidates, hide_index=True, width="stretch")
                st.download_button("Download candidates CSV", candidates.to_csv(index=False),
                                   "feedback_candidates.csv", "text/csv")
    with audit_tab:
        runs = svc.audit.runs_df()
        st.caption("Every decision with inputs, citations, reasoning trail, versions, user and human action.")
        if not runs.empty:
            st.dataframe(runs, hide_index=True, width="stretch")
            st.download_button("Download audit trail CSV", runs.to_csv(index=False), "audit_trail.csv", "text/csv")
    with act_tab:
        act = svc.audit.activity_df()
        if not act.empty:
            st.dataframe(act, hide_index=True, width="stretch")
    with eval_tab:
        summary = Path(__file__).parent / "eval_results" / "summary.md"
        if summary.exists():
            st.markdown(summary.read_text())
        else:
            st.caption("No eval results in this image. CD bakes in the results of the CI eval for the tagged commit.")
