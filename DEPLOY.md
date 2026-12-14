# Deployment guide

From your laptop to a running staging system:
**GitHub** (code + CI/CD) → **GitHub Container Registry, GHCR** (images, published by GitHub CD) → **Docker on your machine** (staging) → **LangSmith** (monitoring).

GitHub Actions logs in to GHCR with its built-in token. 

Each `make` command has the plain command next to it, for machines without `make` (Windows).

---

## 0. Prerequisites

| Tool or account | Why | Check |
|---|---|---|
| Docker Desktop (or Docker Engine + Compose v2) | Runs staging | `docker compose version` |
| Git + GitHub account | Code, pull requests, Actions | `git --version` |
| GitHub personal access token (classic) with `read:packages` | Lets your machine pull the image from GHCR (only needed while the package is private) | GitHub → Settings → Developer settings → Personal access tokens → Tokens (classic) |
| OpenAI API key | The agent's LLM calls | |
| LangSmith API key | Traces, feedback, datasets, experiments | smith.langchain.com → Settings → API Keys |
| Python 3.11 (optional) | Tests and evals on your laptop | `python --version` |

---

## 1. Fill in `.env`

```bash
cp .env.example .env
```
Fill the first block (everything else reads it):
```ini
GITHUB_REPOSITORY=your-github-name/your-repo-name
```
Rules: `owner/repo` only, **all lowercase**, no `https://`, no `.git`, no quotes. GHCR rejects uppercase, and the
workflow lowercases the name when it pushes. Example: repo `Shipment_router` of `umangagarwal-1008` becomes
`umangagarwal-1008/shipment_router`. The image is then `ghcr.io/umangagarwal-1008/shipment_router:<tag>`.

Then `OPENAI_API_KEY` and `LANGSMITH_API_KEY`. `.env` is in `.gitignore` and is never committed.

---

## 2. (Optional) Run on your laptop

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
make install        # pip install torch (CPU) + requirements.txt
make test           # python -m pytest tests -q
make run            # streamlit run app.py
```

---

## 3. Put the code on GitHub

```bash
git init && git add . && git commit -m "Shipment router v1.0"
git branch -M main
git remote add origin https://github.com/<owner>/<repo>.git
git push -u origin main
```

**Secrets:** repo → Settings → Secrets and variables → Actions → New repository secret

| Secret | Value |
|---|---|
| `OPENAI_API_KEY` | Used by the eval gate |
| `LANGSMITH_API_KEY` | Used by the eval gate |
| `OPENAI_BASE_URL` | Only for an OpenAI compatible gateway |

No registry secret is needed: `cd.yml` logs in to GHCR with the automatic `GITHUB_TOKEN` and has `packages: write`.
Also check **Settings → Actions → General → Workflow permissions** is not blocking it (Read and write is simplest).

**Branch protection:** Settings → Branches → rule for `main`: require a pull request, and require the checks
`Lint and unit tests`, `Docker build check`, `Agent eval gate`.

| Workflow | Trigger | Does |
|---|---|---|
| `ci.yml` | Pull request or push to `main` | lint → unit tests → Docker build → sync golden set → eval this branch's prompt version vs `main`'s → fail on a gate → comment on PR |
| `cd.yml` | Tag `v*` (or run manually with a tag) | download the commit's eval results → build → push to GHCR as `:<tag>`, `:sha-<commit>`, `:latest` → GitHub release with eval table |

---

## 4. LangSmith

```bash
make sync           # python scripts/eval.py --sync-only
```
Creates the dataset `shipment-router-golden` from `data/golden_cases.csv` (CI does this on every run too).

| In LangSmith | Contents |
|---|---|
| Project `shipment-router-staging` | Live runs from the app |
| Project `shipment-router-ci` | Runs from CI evals |
| Dataset `shipment-router-golden` → Experiments | One experiment per eval (`router-v1.0-*`, `router-v1.1-*`); select two and Compare |

Every trace has tags `app:`, `prompt:`, `arm:`, `source:` and metadata `user`, `order_id`.

---

## 5. Release v1.0

```bash
make eval                 # optional local baseline: python scripts/eval.py
make release TAG=v1.0     # git tag v1.0 && git push origin v1.0
```
Wait for **Actions → CD** to go green. The image is now `ghcr.io/<GITHUB_REPOSITORY>:v1.0`
(repo page → **Packages** on the right).
v1.0 is expected to miss TC004; that is the starting point of the feedback iteration.

Without GitHub Actions (manual fallback; the token needs `write:packages`):
```bash
make login
make build TAG=v1.0 && make push TAG=v1.0
```

---

## 6. Deploy to local staging

The first push creates the GHCR package. It may be private, so log in once on your machine
(username = your GitHub name, password = the `read:packages` token):
```bash
make login          # docker login ghcr.io
```
Or make the package public (repo → Packages → the package → Package settings → Change visibility) and skip the login.

```bash
make deploy TAG=v1.0
```
Without make:
```bash
IMAGE_TAG=v1.0 docker compose pull && IMAGE_TAG=v1.0 docker compose up -d
```
PowerShell: `$env:IMAGE_TAG="v1.0"; docker compose pull; docker compose up -d`

Open **http://localhost:8501**.

| Check | Command |
|---|---|
| Healthy | `make status` (STATUS shows `healthy`) |
| Running version | `make status`, or the app sidebar |
| Logs (JSON lines) | `make logs` |

Paused runs, audit trail and feedback live in the Docker volume `router_state` and survive restarts, upgrades and rollbacks.

---

## 7. Feedback iteration, canary, rollback

See **DEMO.md, Part 5** for the full command list. Summary:

| Action | How |
|---|---|
| Ship a fix | Branch → `prompts/v1.1` + `release.yaml` → PR (CI compares) → merge → `make release TAG=v1.1` |
| Canary | `.env`: `PROMPT_VERSION=v1.0`, `CANARY_PROMPT_VERSION=v1.1`, `CANARY_PERCENT=30` → `make deploy TAG=v1.1` |
| Promote | `.env`: `PROMPT_VERSION=v1.1`, `CANARY_PERCENT=0` → `docker compose up -d` |
| Roll back a prompt | `.env`: `PROMPT_VERSION=v1.0` → `docker compose up -d` |
| Roll back the image | `make rollback TAG=v1.0` |

---

## 8. Data and backups

| Data | Where | How to change or get it |
|---|---|---|
| Golden test set | `data/golden_cases.csv` (Git) | Pull request; CI syncs to LangSmith |
| Policy rulebook | `data/policy_rulebook.txt` (Git) | Pull request + eval gate |
| Prompts | `prompts/<version>/` (Git) | New folder per version; never edit a released one |
| Audit, feedback, activity | `audit.sqlite` in volume `router_state` | CSV download in the Feedback and Audit tab |
| Paused runs | `checkpoints.sqlite` in the same volume | Escalation Queue tab |

Backup the volume (name is `<folder>_router_state`, see `docker volume ls`):
```bash
docker run --rm -v shipment-router_router_state:/s -v "$PWD":/b alpine tar czf /b/state-backup.tgz -C /s .
```

---

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| `Set GITHUB_REPOSITORY (owner/repo, lowercase) in .env` | Fill the first line of `.env`, lowercase, no URL |
| `pull access denied` / `unauthorized` | Package is private: `make login` with a `read:packages` token. Or the image is not pushed yet: check **Actions → CD** and the tag under Packages |
| `invalid reference format` | `GITHUB_REPOSITORY` has uppercase letters, `https://`, `.git` or quotes. Use `owner/repo` in lowercase |
| CD fails with `denied` when pushing to GHCR | Settings → Actions → General → Workflow permissions → Read and write (the workflow already asks for `packages: write`). If the package was first pushed by hand, open Package settings → Manage Actions access and add the repo |
| `dataset is empty or missing` | `make sync` |
| Eval gate fails | Read the PR comment (failed cases, failed gate); open traces in project `shipment-router-ci` |
| `Read-only file system` in logs | A library wrote outside `/app/state` or `/tmp`: add the path under `tmpfs` in `docker-compose.yml`, or remove `read_only: true` |
| Nothing in LangSmith | `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` set; EU workspace needs `LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com` |
| Port 8501 in use | Change `"8501:8501"` to `"8502:8501"` in `docker-compose.yml` |

---

## Command reference

| Make | Plain command |
|---|---|
| `make test` | `python -m pytest tests -q` |
| `make lint` | `ruff check --isolated --select E7,E9,F,I,B --line-length 120 .` |
| `make sync` | `python scripts/eval.py --sync-only` |
| `make eval` | `python scripts/eval.py` |
| `make compare BASE=v1.0 CAND=v1.1` | `python scripts/eval.py --prompt-version v1.1 --baseline-version v1.0` |
| `make login` | `docker login ghcr.io` |
| `make build TAG=v1.1` | `docker build --build-arg APP_VERSION=v1.1 -t ghcr.io/<owner>/<repo>:v1.1 .` |
| `make push TAG=v1.1` | `docker push ghcr.io/<owner>/<repo>:v1.1` (manual fallback) |
| `make release TAG=v1.1` | `git tag v1.1 && git push origin v1.1` (triggers `cd.yml`) |
| `make deploy TAG=v1.1` | `IMAGE_TAG=v1.1 docker compose pull && IMAGE_TAG=v1.1 docker compose up -d` |
| `make rollback TAG=v1.0` | `IMAGE_TAG=v1.0 docker compose up -d` |
| `make status` / `make logs` | `docker compose ps` / `docker compose logs -f` |
| `make export-feedback` | `docker compose exec router python scripts/export_feedback.py --out /tmp/f.csv` then `docker compose cp router:/tmp/f.csv .` |
