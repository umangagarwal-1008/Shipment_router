# Short names for long commands. Reads DOCKERHUB_USERNAME and keys from .env
-include .env
export

IMAGE = $(DOCKERHUB_USERNAME)/shipment-router
TAG ?= dev
LINT = ruff check --isolated --select E7,E9,F,I,B --line-length 120 .

.PHONY: help install test lint run sync eval compare build push release deploy rollback status logs export-feedback

help:
	@echo "make install | test | lint | run"
	@echo "make sync | eval | compare BASE=v1.0 CAND=v1.1"
	@echo "make build TAG=v1.0 | push TAG=v1.0 | release TAG=v1.1"
	@echo "make deploy TAG=v1.1 | rollback TAG=v1.0 | status | logs | export-feedback"

install:                ## libraries for local development
	pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu
	pip install -r requirements.txt

test:                   ## unit tests, no API key needed
	python -m pytest tests -q

lint:
	$(LINT)

run:                    ## app on http://localhost:8501 without Docker
	streamlit run app.py

sync:                   ## push data/golden_cases.csv to LangSmith
	python scripts/eval.py --sync-only

eval:                   ## evaluate the prompt version in release.yaml
	python scripts/eval.py

compare:                ## evaluate CAND against BASE, as CI does
	python scripts/eval.py --prompt-version $(CAND) --baseline-version $(BASE)

build:
	docker build --build-arg APP_VERSION=$(TAG) -t $(IMAGE):$(TAG) .

push:
	docker push $(IMAGE):$(TAG)

release:                ## git tag; GitHub Actions builds and pushes the image
	git tag $(TAG)
	git push origin $(TAG)

deploy:                 ## pull and run a version
	IMAGE_TAG=$(TAG) docker compose pull
	IMAGE_TAG=$(TAG) docker compose up -d
	@echo "Running $(IMAGE):$(TAG) at http://localhost:8501"

rollback: deploy        ## same as deploy, with an older TAG

status:
	docker compose ps
	@docker inspect --format 'Running version: {{ index .Config.Labels "org.opencontainers.image.version" }}' shipment-router 2>/dev/null || true

logs:
	docker compose logs -f --tail=100

export-feedback:        ## feedback -> feedback_candidates.csv
	docker compose exec router python scripts/export_feedback.py --out /tmp/feedback_candidates.csv
	docker compose cp router:/tmp/feedback_candidates.csv ./feedback_candidates.csv
