# Demo guide: from notebook to a running MLOps loop

A script for a 25 to 30 minute session. The audience has seen the prototype notebook and nothing else.

**The one sentence to remember:**
> The notebook proves the agent works once. The new files make it work every time, for many users,
> safely, and let us change it without fear.

---

## Part 1. From notebook to repo (5 min)

### A. The notebook, cut into files (same logic, new home)

| In the notebook | Now in | What to say |
|---|---|---|
| `pip install` cell | `requirements.txt` | Same libraries, fixed versions, so every machine installs the same thing |
| `config.json` with keys | `.env` | Keys stay out of the code and out of Git |
| Pydantic models, `WorkflowState` | `router/agent.py` section 2 | Same classes |
| Prompt strings, `PRIORITY_RULES` | `prompts/v1.0/` | Pulled out of the code, so a prompt change is a small file diff with a version number |
| `build_vectorstore` | `router/agent.py` section 4 | Same chunking |
| Tools and nodes | `router/agent.py` sections 5 and 6 | Same logic, but no global `session` (see state management) |
| `StateGraph` wiring | `router/agent.py` section 7 | Same edges |
| `run_test_case` loop | `scripts/eval.py` | Same loop, now run automatically by GitHub on every change |
| `evaluate_*` functions | `router/store.py` section 2 | Same metrics, now with pass/fail limits |
| `print_dashboard()` | `app.py`, Monitoring tab | Same numbers, now a web page |
| `interrupt()` with auto approve | `app.py`, Escalation Queue tab | A real person now approves or overrides |
| Test case CSV | `data/golden_cases.csv` | 5 curated + 15 new cases drafted from the rulebook |

### B. New things a notebook cannot do

| New file | Why it exists |
|---|---|
| `tests/test_router.py` | Checks the logic in one second without paying for LLM calls |
| `router/service.py` | The front desk: picks the version (canary), tags every trace, writes the audit log, fails safe |
| `router/store.py` | Permanent record of decisions, feedback and users, plus the metrics |
| `app.py` | The UI for dispatchers and for monitoring |
| `release.yaml` | What this commit releases: prompt version + the quality bar it must pass |
| `Dockerfile` | A recipe that packs the app so it runs the same on any machine |
| `docker-compose.yml` | Starts the app with one command, with storage and safety settings |
| `.github/workflows/ci.yml` | A robot that tests every change before it can be merged |
| `.github/workflows/cd.yml` | A robot that builds every new version and publishes the image to GHCR (GitHub Container Registry) |
| `Makefile` | Short names for long commands (`deploy` pulls from GHCR) |

### C. The whole repo on one screen

```
shipment-router/
├── router/agent.py        the agent (the notebook, cleaned up)
├── router/service.py      runs a case: canary, tracing, audit, resume, feedback
├── router/store.py        audit log, evaluation, metrics
├── app.py                 Streamlit: Run | Queue | Monitoring | Audit
├── prompts/v1.0/          the prompts, versioned
├── data/                  policy rulebook + golden test cases
├── tests/test_router.py   unit tests
├── scripts/eval.py        golden set eval + quality gates (used by CI)
├── release.yaml           prompt version + quality gates
├── Dockerfile             build the image
├── docker-compose.yml     run it, sandboxed
├── .github/workflows/     ci.yml (test + eval), cd.yml (build + push to GHCR)
└── feedback_fix/v1.1/     the fix we ship in the demo
```

Every file is explained in the **File guide** right after this part.

---

## File guide: what each file contains and why it is needed

Every file in the repository, grouped by job. **Contains** = what is inside. **Why needed** = what breaks or is missing without it.

### 1. Agent code (`router/`, `app.py`)

| File | Contains | Why it is needed |
|---|---|---|
| `router/agent.py` | The agent, in 7 numbered sections: (1) settings read from environment, (2) Pydantic data models and `WorkflowState`, (3) prompt loader, (4) policy search (chunk the rulebook, embed with MiniLM, store in Chroma), (5) the four tools (`search_policies`, `draft_decision`, `redraft_decision`, `self_validate`), (6) graph nodes and routing rules (confidence gate, loop limits, deliver vs escalate), (7) graph assembly and the SQLite checkpointer | This is the notebook's logic as importable code. Everything else (UI, tests, eval, Docker) calls it. `WorkflowState` carries each run's own data, so two users never overwrite each other |
| `router/service.py` | `RouterService`: the front desk that runs a case. Picks the prompt version (stable or canary, `choose_version`), adds trace tags (app, prompt, arm, source) and user metadata, counts tokens and latency, writes the audit record, resumes paused runs (`resume`), sends feedback to LangSmith (`submit_feedback`), writes JSON logs, turns a crash into an escalation | Adds what a notebook never had: canary, tracing, audit, fail safe. The UI and the eval script both go through it, so live traffic and CI are treated the same way |
| `router/store.py` | `AuditStore` (SQLite tables for runs, human actions, feedback, user activity), the metric functions (policy recall, escalation correctness, LLM judge for reasoning, p50/p95 latency), `check_gates` (pass or fail against `release.yaml`), dashboard helpers (`kpis`, `by_version`), `feedback_to_golden_rows` | A permanent business record of every decision, plus the numbers that decide whether a release is allowed. Works even when LangSmith is down |
| `app.py` | Streamlit page with four tabs: **Run Decision**, **Escalation Queue** (human approves or overrides), **Monitoring** (KPIs, by release and canary arm), **Feedback and Audit** (feedback, audit trail, user activity, eval results) | The face of the system for dispatchers and for the demo. It replaces the notebook's `print_dashboard()` and auto-approved `interrupt()` |

### 2. Prompts and data (`prompts/`, `data/`, `feedback_fix/`)

| File | Contains | Why it is needed |
|---|---|---|
| `prompts/v1.0/classify.yaml` | Prompt that labels the disruption type, severity and confidence | Step 1 of the graph. Low confidence sends the case to a human |
| `prompts/v1.0/router_system.txt` | System prompt of the router agent: which tools to call and in what order | Controls the agent's tool use |
| `prompts/v1.0/draft.yaml` / `redraft.yaml` | Prompts that write the first decision (decision, reasoning, action plan, cited policies) and revise it after a failed check | Produce the recommendation |
| `prompts/v1.0/validate.yaml` | Prompt for the safety check: citations, consistency with policy, score per dimension | Blocks a wrong or unsupported decision before it is delivered |
| `prompts/v1.0/judge.yaml` | Prompt for the LLM judge that scores reasoning quality | Used by the eval (the `reasoning_quality_min` gate) |
| `prompts/v1.0/priority_rules.txt` | The 7 numbered rules, first match wins | Single source of truth for rule order, inserted into the prompts. A unit test also checks the golden set against it |
| `prompts/v1.0/CHANGELOG.md` | One line: baseline copied from the notebook | Says why this version exists. Each version gets its own folder and its own changelog |
| `data/policy_rulebook.txt` | The logistics policies (POL-001 to POL-006): weather, standard late delivery, critical escalation, shipping-mode SLA, customer segment priority, special cargo (electronics) | The knowledge the agent searches and cites. It is data, so a change goes through a pull request and the eval gate |
| `data/golden_cases.csv` | 20 test cases (TC001 to TC020): shipment fields, expected decision, expected policies, and a `source` column (5 `curated`, 15 `draft_needs_review`) | The answer key for the eval, the quality gates and CI. Feedback adds rows here, so a mistake is tested forever |
| `feedback_fix/v1.1/` | The ready-made fix for the demo: `validate.yaml`, `draft.yaml`, `redraft.yaml` changed to respect rule precedence, other prompt files unchanged, plus `CHANGELOG.md` explaining trigger, cause and changes | Lets you run the feedback iteration live. It is copied to `prompts/v1.1/` on a branch. It sits outside `prompts/` so nobody can deploy it by accident, and it is not copied into the image |

### 3. Quality: tests and evaluation (`tests/`, `scripts/`, `release.yaml`)

| File | Contains | Why it is needed |
|---|---|---|
| `tests/test_router.py` | 16 unit tests with scripted fake LLMs, in 7 sections: agent flow, state management (6 parallel runs), routing logic, canary split, feedback loop, data checks, evaluation gates | Checks our own logic in about a second, for free, with no API key. Runs in CI before anything else |
| `scripts/eval.py` | Runs all golden cases through the agent, computes the metrics, checks the gates, compares the new prompt version with the one on `main`, syncs the dataset to LangSmith, writes `eval_results/summary.md` and `<version>.json`. Exit code 1 if a gate fails | Answers "does the agent still make the right business decisions?". CI uses it to block a bad merge, CD attaches its table to the release |
| `scripts/export_feedback.py` | Turns "Wrong + corrected decision" feedback into candidate rows for the golden CSV | Closes the feedback loop: dispatcher feedback becomes a future test |
| `release.yaml` | `prompt_version` this commit ships, and the gates: accuracy min, policy recall, reasoning quality, escalation recall 1.0, error rate 0, p95 latency, no accuracy regression | The quality bar in one reviewed file. CI and the app read it |

### 4. Packaging and run (Docker, Compose, Make, env)

| File | Contains | Why it is needed |
|---|---|---|
| `requirements.txt` | Libraries with fixed versions (LangChain, LangGraph, Chroma, Streamlit, pytest, ruff, ...) | Every machine and every CI run installs exactly the same thing. Torch (CPU) is installed first, separately |
| `Dockerfile` | 4 steps: install libraries; copy code, prompts and data; download the embedding model and smoke test policy search; run as non-root `appuser`. Has a health check and the `APP_VERSION` label | Builds the one image that runs everywhere. The model is inside the image, so no internet is needed at runtime |
| `.dockerignore` | Excludes `.env`, `.git`, tests, `*.md`, `feedback_fix`, caches | Keeps secrets out of the image and keeps it small |
| `docker-compose.yml` | Pulls `ghcr.io/<GITHUB_REPOSITORY>:<IMAGE_TAG>`, port 8501, the `router_state` volume, sandbox settings (read-only filesystem, no capabilities, no new privileges, 2 CPU and 3 GB limit) | Starts staging with one command. The volume keeps paused runs and the audit trail across restarts, upgrades and rollbacks |
| `Makefile` | Short names: `install`, `test`, `lint`, `run`, `sync`, `eval`, `compare`, `login`, `build`, `push`, `release`, `deploy`, `rollback`, `status`, `logs`, `export-feedback` | One word instead of a long command. `release` creates the Git tag that triggers CD; `deploy` pulls from GHCR |
| `.env.example` | Template for `.env`: `GITHUB_REPOSITORY` (image name), `IMAGE_TAG`, OpenAI and LangSmith keys, canary and rollback switches (`PROMPT_VERSION`, `CANARY_PROMPT_VERSION`, `CANARY_PERCENT`), model names, user list, log level | Shows which settings exist. You copy it to `.env`, which is never committed |
| `.gitignore` | Ignores `.env`, `state/`, virtual environments, caches, `eval_results/`, `feedback_candidates.csv` | Stops secrets and local data from reaching Git |

### 5. Automation (`.github/workflows/`)

| File | Contains | Why it is needed |
|---|---|---|
| `ci.yml` | Runs on every pull request and push to `main`. Three jobs: **Lint and unit tests**; **Docker build check** (builds, does not push); **Agent eval gate** (syncs golden set, evaluates this branch's prompt version against `main`'s, fails on a gate, comments the table on the PR, uploads `eval-results`) | Nothing reaches `main` without passing. These three job names are the required checks in branch protection |
| `cd.yml` | Runs when a tag `v*` is pushed (or by hand with a tag). Downloads the eval results of that commit from CI, logs in to GHCR with the built-in `GITHUB_TOKEN`, builds the image and pushes `:<tag>`, `:sha-<commit>`, `:latest` to `ghcr.io/<owner>/<repo>`, then creates the GitHub Release with the eval table | Publishes every version as an unchanging, traceable image. Needs no extra registry secrets. This replaced the earlier Docker Hub push |

### 6. Documentation

| File | Contains | Why it is needed |
|---|---|---|
| `README.md` | Overview, repo map, architecture sketch, quick start, open notes | The front page for anyone new |
| `DEPLOY.md` | Setup from laptop to staging: `.env`, GitHub secrets and branch protection, LangSmith, release, GHCR login and deploy, backup, troubleshooting, command reference | The how-to for a person doing it for the first time |
| `DEMO.md` | This file: notebook-to-repo map, file guide, demo script, capability map, preparation, command list, likely questions | The script for the session |

### 7. Created at run time (not in Git)

| Item | What it is |
|---|---|
| `.env` | Your copy of `.env.example` with real keys |
| Volume `router_state` | Holds `checkpoints.sqlite` (paused runs) and `audit.sqlite` (decisions, feedback, activity) |
| `eval_results/` | Output of `scripts/eval.py`: `summary.md` and `<version>.json` |
| `feedback_candidates.csv` | Output of `make export-feedback` |

---

---

## Part 2. The loop we will run

```
  ┌────────────► 1. agent v1.0 running in staging (Docker)
  │                        │
  │              2. a dispatcher marks TC004 wrong  (feedback)
  │                        │
  │              3. LangSmith trace shows why       (observability)
  │                        │
  │              4. fix in prompts/v1.1 + test case (data management)
  │                        │
  │              5. CI: unit tests + eval v1.1 vs v1.0  (CI, quality gate)
  │                        │
  │              6. CD: image v1.1 on GHCR          (CD)
  │                        │
  │              7. canary 30% → promote            (canary)
  │                        │
  └── 8. rollback is one command if needed  ◄──────(reversibility)
```

**The case:** TC004, Corporate customer, Electronics, $3,500, late risk, 2 days late.
The rulebook says **expedite** (rule 2: value over $3,000 with late risk). The v1.0 agent kept failing its
own validation on this case and escalated to a human instead.

---

## Part 3. Walkthrough script (20 min)

Each step: **Open** (what is on screen), **Say** (talking points), **Proves** (capability).

### Step 1. The agent (2 min)
**Open** `router/agent.py`, scroll the 7 section headers, stop at `WorkflowState` (section 2) and `tools_node` (section 6).
**Say**
- Same graph as the notebook: classify, confidence gate, router agent with 4 tools, safety check, deliver or escalate.
- The notebook kept the policy bank and the draft decision in a global `session`. Two users at once would overwrite each other.
- Now every run carries its own `WorkflowState`. `tools_node` copies the run's data out, the tools work on it, it is written back.

**Proves:** agent state management.

### Step 2. Unit tests (2 min)
**Open** a terminal: `make test` (16 passed in about a second). Then `tests/test_router.py`, the section list at the top.
**Say**
- The LLMs are replaced by scripted fakes, so tests are free, fast and always give the same answer.
- Point at `test_concurrent_runs_do_not_share_state`: 6 runs in parallel, none mixes up with another.
- Point at `test_escalation_pauses_and_resumes_with_human_decision`: a paused run picks up where it stopped.
- Point at `test_golden_set_is_valid_and_follows_rules`: the test data itself is checked against the rulebook.

**Proves:** unit testing, state management, data quality.

### Step 3. Test set and quality bar (1 min)
**Open** `data/golden_cases.csv` (point at TC004 and the `source` column), then `release.yaml`.
**Say**
- 20 cases with the expected decision. Curated ones from the notebook, drafts that an expert signs off.
- `release.yaml` says which prompt version this commit ships and the bar it must clear: 85% accuracy today
  (90% target), every must-escalate case escalated, no regression against the current version.

**Proves:** data management (versioned test data), quality gates.

### Step 4. CI (2 min)
**Open** `.github/workflows/ci.yml`, then on GitHub the PR from the feedback iteration and its **eval comment**.
**Say**
- Every pull request: lint, unit tests, Docker build, then the agent runs all 20 cases.
- It evaluates the new version and the one on `main` side by side and posts the table on the PR.
- Branch protection: if a gate fails, the merge button stays grey.

**Proves:** CI, automated evaluation.

### Step 5. Docker and sandboxing (2 min)
**Open** `Dockerfile` (4 numbered steps), then `docker-compose.yml` (the Sandboxing block).
**Say**
- The image contains Python, the libraries, the code and the embedding model, so it needs no downloads at runtime.
- Runs as a normal user, filesystem is read only, no Linux capabilities, CPU and memory capped.
- The agent's tools can only read policies. Decisions are recommendations; nothing calls a carrier system.

**Live**
```bash
docker compose exec router touch /app/hack.txt      # Read-only file system
docker compose exec router whoami                   # appuser
```
**Proves:** sandboxing, containerization.

### Step 6. CD (1 min)
**Open** `.github/workflows/cd.yml`, then GitHub **Releases** (v1.0, v1.1 with eval tables) and the image tags under the repo's **Packages**.
**Say**
- `make release TAG=v1.1` pushes a Git tag. GitHub builds the image, pushes it to GitHub Container Registry (GHCR) as `v1.1`, and writes a release note with the eval table.
- Tags never change, so `v1.0` is always exactly v1.0. That is what makes rollback safe.

**Proves:** CD, versioned artifacts.

### Step 7. The live app: feedback and state handling (4 min)
**Open** http://localhost:8501 running v1.0 (sidebar shows the version).
1. **Run Decision** → TC004 → **Run agent**. Show the red "Expected expedite" box and the reasoning trail.
2. **Dispatcher feedback** → Wrong → expedite → comment → Submit ("sent to LangSmith").
3. **Escalation Queue** → TC004 is waiting.
4. Terminal: `docker compose restart`. Refresh. **TC004 is still in the queue.**
5. Resolve it: override → expedite. The saved run resumes.
6. **Feedback and Audit**: the feedback row, the new test case candidate, the audit trail with user and time, the user activity log.

**Say:** paused runs are saved step by step to `checkpoints.sqlite` in a Docker volume (`router/agent.py`, `make_sqlite_checkpointer`), so a restart or an upgrade loses nothing.
**Proves:** feedback loop (capture), state handling, human in the loop, audit trail, user activity.

### Step 8. LangSmith (2 min)
**Open** LangSmith → project `shipment-router-staging` → the TC004 run.
**Say**
- Every step of the agent is traced: each tool call, each LLM call, tokens, latency, cost.
- Tags on every trace: app version, prompt version, canary or stable, user. The feedback we just gave is attached here.
- Open the two `self_validate_tool` spans: this is **why** it failed. The validator treated the Electronics rule as a conflict, but rules are first match wins.

Then **Datasets → shipment-router-golden → Experiments**, select `router-v1.0` and `router-v1.1`, **Compare**.
**Proves:** observability, error analysis, experiment tracking.

### Step 9. The fix (2 min)
**Open** the PR diff: `prompts/v1.1/validate.yaml` (about 10 added lines), `release.yaml` (`v1.0` → `v1.1`).
**Say**
- The fix is a prompt change, not a code change. It is a new folder, so v1.0 stays untouched.
- The PR also adds the feedback case to the golden set, so this mistake is tested forever.
- CI comment: v1.1 vs v1.0 on all 20 cases. Merged only because it passed.

**Proves:** feedback loop (fix), data management, controlled change.

### Step 10. Canary, then promote (2 min)
**Open** `.env`, set:
```ini
PROMPT_VERSION=v1.0
CANARY_PROMPT_VERSION=v1.1
CANARY_PERCENT=30
```
`make deploy TAG=v1.1`, then **Run all golden cases**, then **Monitoring → By release and canary arm**.
**Say**
- About 30% of requests used v1.1. We compare accuracy, escalation rate, latency and tokens before everyone gets it.
- The split is in `router/service.py`, `choose_version`: a hash of the request id.

Promote: `PROMPT_VERSION=v1.1`, `CANARY_PERCENT=0`, `docker compose up -d`. Run TC004: **expedite**. Give it Correct feedback.
**Proves:** canary rollout, monitoring by version.

### Step 11. Rollback (1 min)
```bash
make rollback TAG=v1.0
make status          # Running version: v1.0
make deploy TAG=v1.1
```
**Say:** two levels of undo. Prompt problem: change one line in `.env`. Code problem: run the previous image tag. History and paused runs are kept in the volume either way.
**Proves:** reversibility.

### Step 12. Close (1 min)
Show the capability map below, and finish with: *the loop ran once, end to end, and every step left evidence.*

---

## Capability map

| Capability | Where it lives | Seen in step |
|---|---|---|
| Agent state management | `router/agent.py`: `WorkflowState`, `tools_node` | 1, 2 |
| State handling (persistence) | `router/agent.py`: `make_sqlite_checkpointer`; volume in `docker-compose.yml` | 7 |
| Unit testing | `tests/test_router.py`, `make test` | 2, 4 |
| Data management | `data/golden_cases.csv`, `prompts/<version>/`, `scripts/eval.py --sync` | 3, 9 |
| CI and quality gates | `.github/workflows/ci.yml`, `release.yaml`, `scripts/eval.py` | 4, 9 |
| Containerization | `Dockerfile`, `docker-compose.yml` | 5 |
| Sandboxing | `Dockerfile` (`USER appuser`), `docker-compose.yml` (sandboxing block) | 5 |
| CD | `.github/workflows/cd.yml`, GHCR image tags, GitHub Releases | 6 |
| Feedback loop | `app.py` feedback form, `router/service.py`: `submit_feedback`, `router/store.py`: `feedback_to_golden_rows` | 7, 8, 9 |
| Human in the loop | `app.py` Escalation Queue, `router/service.py`: `resume` | 7 |
| Monitoring and observability | `app.py` Monitoring tab, LangSmith traces with version tags | 7, 8, 10 |
| Error tracking | `router/service.py`: crash becomes escalation; error column; LangSmith errors; JSON logs | 7, 8 |
| Performance monitoring | Monitoring tab: latency p50/p95, tokens; LangSmith cost | 10 |
| Audit trail and user activity | `router/store.py`: `AuditStore`; Feedback and Audit tab | 7 |
| Canary rollout | `.env`: `CANARY_*`; `router/service.py`: `choose_version` | 10 |
| Reversibility | Image tags + `PROMPT_VERSION`; `make rollback` | 11 |

---

## Part 4. Before the session

CI evals and image builds take a few minutes each, so run the loop once the day before and keep the evidence.
In the session, show the evidence for the slow steps and do the fast steps live.

| When | Do |
|---|---|
| Day before | Follow `DEPLOY.md` sections 1 to 6: v1.0 image on GHCR and running locally (`make login` once) |
| Day before | Run the feedback iteration below up to release v1.1, so the PR with its CI comment, the GitHub release and both GHCR tags (v1.0, v1.1) exist |
| Day before | `make deploy TAG=v1.0`, set `.env` back to `PROMPT_VERSION=v1.0`, `CANARY_PERCENT=0`, and run all golden cases once so Monitoring has data |
| Before you start | Tabs open: the app, LangSmith (TC004 trace + experiment compare), GitHub (PR, Actions, Releases, Packages), the repo in an editor, a terminal |
| Live | Steps 2, 5, 7, 10, 11 (tests, sandbox check, app, canary, rollback) |
| Show evidence | Steps 4, 6, 8, 9 (CI comment, release, traces, PR diff) |

---

## Part 5. Feedback iteration commands (v1.0 → v1.1)

```bash
# 1. Baseline is running
make deploy TAG=v1.0

# 2. In the app: run TC004, give Wrong -> expedite feedback, resolve it in the queue.
#    Read the TC004 trace in LangSmith and confirm the cause.

# 3. Fix on a branch
git checkout -b fix/rule-precedence-tc004
cp -r feedback_fix/v1.1 prompts/v1.1
sed -i 's/^prompt_version: v1.0/prompt_version: v1.1/' release.yaml    # or edit by hand
make export-feedback        # optional: add new rows from feedback_candidates.csv to data/golden_cases.csv

# 4. Check locally (optional, costs a few cents)
make test
make compare BASE=v1.0 CAND=v1.1

# 5. Pull request: CI runs and comments v1.1 vs v1.0
git add prompts/v1.1 release.yaml data/golden_cases.csv
git commit -m "v1.1: enforce priority rule precedence (TC004 feedback)"
git push -u origin fix/rule-precedence-tc004
#    open the PR on GitHub, wait for the eval comment, merge when green

# 6. Release: GitHub builds and pushes the v1.1 image
git checkout main && git pull
make release TAG=v1.1

# 7. Canary, then promote (edit .env as in step 10), then rollback check
make deploy TAG=v1.1
make rollback TAG=v1.0
make deploy TAG=v1.1
```

If the CI gate fails on v1.1: read the failed cases in the PR comment, adjust `prompts/v1.1`, push again.
The proposed fix is based on the notebook's symptom; confirm the cause on your own TC004 trace first.

---

## Likely learner questions

| Question | Short answer |
|---|---|
| Why not keep the notebook? | A notebook runs once, for one person, with hidden state. Staging needs many users, saved state, tests, versions and a way back |
| Why are prompts files? | So a prompt change is reviewed, versioned and tested like code, and two versions can run side by side (canary) |
| Why fake LLMs in unit tests? | Unit tests check our logic (routing, state, limits) fast and for free. Real LLM quality is checked by the eval in CI |
| What is the difference between unit tests and the eval? | Unit tests: does the code do what we wrote? Eval: does the agent make the right business decisions? |
| Why GHCR and not Docker Hub? | The image lives next to the code. GitHub Actions pushes with its built-in token, so there is no separate account or stored password, and access follows the repo permissions |
| Why both a local audit log and LangSmith? | LangSmith is for engineers (traces, debugging, experiments). The audit log is the business record and works even if LangSmith is down |
| Why does a crash escalate? | A wrong automatic decision costs more than a human look. Fail safe, not fail silent |
| Canary vs shadow? | Canary: some real users get the new version. Shadow: the new version runs in the background, users never see it. We built canary |
| How would this go to production? | Same image from GHCR and the same pipeline; swap SQLite for a managed database, add real login, deploy to a cloud container service instead of local Docker |
