# Shipment Disruption Router: staging system

A single LangGraph agent that recommends how to handle a disrupted shipment (**monitor, reroute, hold,
expedite** or **escalate to a dispatcher**), grounded in a logistics policy rulebook. Taken from a prototype
notebook to a staging setup with tests, monitoring, a feedback loop, canary rollouts and CI/CD.

**Stack:** LangGraph + OpenAI, Chroma + MiniLM embeddings, Streamlit, SQLite, LangSmith, Docker, GitHub Actions, GitHub Container Registry (GHCR).

| Read | For |
|---|---|
| [DEMO.md](DEMO.md) | Walkthrough script: notebook-to-repo map, file-by-file guide, capability map, demo steps |
| [DEPLOY.md](DEPLOY.md) | Setting up GitHub (Actions + GHCR), LangSmith and local staging |

## Repository

```
shipment-router/
├── README.md, DEMO.md, DEPLOY.md
├── .env.example            settings: GitHub repo (image name), keys, canary and rollback switches
├── requirements.txt        libraries (fixed versions)
├── Dockerfile              build the image (built and pushed to GHCR by cd.yml)
├── docker-compose.yml      run it (sandboxed, with a state volume)
├── Makefile                test / eval / login / release / deploy / rollback
├── release.yaml            active prompt version + CI quality gates
│
├── prompts/v1.0/           classify, draft, validate, redraft, router, judge, priority rules
├── data/
│   ├── policy_rulebook.txt
│   └── golden_cases.csv    20 test cases (5 curated + 15 draft_needs_review)
│
├── router/
│   ├── agent.py            settings, data models, prompts, policy search, tools, nodes, graph
│   ├── service.py          run a case: canary, tracing tags, tokens, audit, resume, feedback, logging
│   └── store.py            audit store, evaluation and gates, monitoring metrics
│
├── app.py                  Streamlit: Run Decision | Escalation Queue | Monitoring | Feedback and Audit
├── scripts/
│   ├── eval.py             golden set eval + gates (+ LangSmith dataset sync); used by CI
│   └── export_feedback.py  feedback to candidate test cases
├── tests/test_router.py    16 unit tests, fake LLMs, no API key
├── feedback_fix/v1.1/      the prompt fix shipped in the feedback iteration
└── .github/workflows/      ci.yml (every PR), cd.yml (every version tag)
```

## Architecture

```
 developer ─PR─▶ GitHub CI: lint → unit tests → docker build → eval v-new vs v-main → PR comment
                 tag v*  ─▶ GitHub CD: build image → GHCR → GitHub release
                                              │
                                 make deploy TAG=v1.1 (docker compose)
                                              ▼
 ┌──────────── local staging container (non root, read only) ────────────┐
 │ app.py ─▶ RouterService (stable / canary, tags, audit, fail safe)     │
 │              └─▶ LangGraph agent: classify → gate → router ⇄ tools    │
 │                                   → check → deliver | escalate(pause) │
 │ volume: checkpoints.sqlite (paused runs) + audit.sqlite (records)     │
 └──────────────────────────────┬────────────────────────────────────────┘
                                ▼ traces + feedback + experiments
                            LangSmith
```

## Quick start

```bash
cp .env.example .env              # fill GITHUB_REPOSITORY (owner/repo, lowercase), OPENAI_API_KEY, LANGSMITH_API_KEY
make install && make test         # 16 tests, no key needed
make run                          # app without Docker, http://localhost:8501
make login                        # one time: docker login ghcr.io (DEPLOY.md section 6)
make deploy TAG=v1.0              # after the first release is on GHCR (DEPLOY.md)
```

## Notes

- The 15 cases marked `draft_needs_review` follow the written priority rules (checked by a unit test) but
  need sign off from an operations expert. Then raise `decision_accuracy_min` in `release.yaml` to 0.90.
- TC005 is labelled *Minor delay monitor*: the notebook called it *Minor Delay Hold* but expected `monitor`.
- The fix in `feedback_fix/v1.1` is based on the symptom seen in the notebook. Confirm the cause on the
  TC004 trace in LangSmith before shipping it.
