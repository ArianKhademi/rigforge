# Rigforge task runner. `make help` lists the targets.

SHELL := /bin/bash
.DEFAULT_GOAL := help

# docker compose would otherwise read .env from this directory on its own,
# and .env holds the R2 values (docs/r2-setup.md): every target here would
# silently run against R2 as soon as that file existed. Only dev-r2 reads it.
COMPOSE := docker compose --env-file /dev/null

# The test suites reach the docker-compose services on these host ports.
# Go and Python tests use different Redis databases so they cannot collide.
TEST_DB := postgres://rigforge:rigforge@localhost:55432/rigforge
export RIGFORGE_TEST_DATABASE_URL ?= $(TEST_DB)
export RIGFORGE_TEST_S3_ENDPOINT ?= http://localhost:9000

POSE_MODEL := worker/models/pose_landmarker_heavy.task
POSE_MODEL_URL := https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_heavy/float16/1/pose_landmarker_heavy.task
POSE_MODEL_SHA256 := 64437af838a65d18e5ba7a0d39b465540069bc8aae8308de3e318aad31fcbc7b

.PHONY: help
help: ## List the targets
	@grep -E '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  \033[1m%-14s\033[0m %s\n", $$1, $$2}'

# ---- running ----------------------------------------------------------------

.PHONY: dev
dev: ## Build and run the whole stack with docker-compose (web: http://localhost:8081)
	$(COMPOSE) up --build

.PHONY: dev-r2
dev-r2: ## Same, but against Cloudflare R2 using the S3_* values in .env
	@test -f .env || { echo "create .env from .env.example first"; exit 1; }
	docker compose --env-file .env up --build api worker web issuer postgres redis

.PHONY: infra
infra: ## Start only postgres, redis and minio (for tests and native development)
	$(COMPOSE) up -d --wait postgres redis minio

.PHONY: down
down: ## Stop the docker-compose stack (keeps volumes)
	$(COMPOSE) down

# ---- observability (optional; see deploy/observability/compose.yml) ------------

OBS := $(COMPOSE) -f docker-compose.yml -f deploy/observability/compose.yml

.PHONY: obs-up
obs-up: ## The stack plus Collector, Tempo, Prometheus, Loki, Pyroscope, Alertmanager, Grafana (http://localhost:3000)
	RIGFORGE_VERSION=$$(git rev-parse --short HEAD) $(OBS) up -d --build --wait

.PHONY: obs-down
obs-down: ## Stop the stack started by obs-up (keeps volumes)
	$(OBS) down

.PHONY: obs-check
obs-check: ## Alert rule tests, Prometheus/Collector config validation, dashboards, compose and kustomize renders
	scripts/obs_check.sh

.PHONY: obs-load
obs-load: ## Load and fault run against obs-up (scripts/obs_load.py; writes tmp/obs/)
	worker/.venv/bin/python scripts/obs_load.py

# ---- one-time setup -----------------------------------------------------------

.PHONY: setup
setup: models ## Install worker and web dependencies for native development
	cd worker && python3.11 -m venv .venv && .venv/bin/pip install -q -e ".[dev]"
	cd web && pnpm install

.PHONY: models
models: $(POSE_MODEL) ## Download the MediaPipe pose model (checksum verified)

$(POSE_MODEL):
	mkdir -p $(dir $@)
	curl -fsSL -o $@.tmp $(POSE_MODEL_URL)
	echo "$(POSE_MODEL_SHA256)  $@.tmp" | shasum -a 256 -c -
	mv $@.tmp $@

.PHONY: sample
sample: ## Rebuild docs/samples/power_jump.mp4 from its public-domain source
	scripts/make_sample_video.sh sample

.PHONY: character
character: ## Regenerate the default character (needs Blender, or `pip install bpy`)
	@if command -v blender >/dev/null; then \
		blender --background --python worker/rig/make_default_character.py; \
	else \
		python3.11 worker/rig/make_default_character.py; \
	fi
	node web/scripts/validate-gltf.mjs worker/rig/default_character.glb

# ---- tests ----------------------------------------------------------------------

.PHONY: test
test: infra test-api test-worker test-web obs-check ## Run every test suite (starts the infra containers)

.PHONY: test-api
test-api: ## Go: formatting, vet, unit and integration tests
	@cd api && test -z "$$(gofmt -l .)" || { echo "gofmt needed:"; gofmt -l .; exit 1; }
	cd api && go vet ./...
	cd api && RIGFORGE_TEST_REDIS_URL=redis://localhost:56379/15 go test ./...

.PHONY: test-worker
test-worker: models ## Python: lint, queue tests on Redis, maths tests, pipeline smoke test
	cd worker && .venv/bin/ruff check . && .venv/bin/ruff format --check .
	cd worker && RIGFORGE_TEST_REDIS_URL=redis://localhost:56379/14 RIGFORGE_REQUIRE_SERVICES=1 .venv/bin/python -m pytest tests -q

.PHONY: test-web
test-web: ## Web: type check, unit and component tests
	cd web && pnpm typecheck && pnpm test

.PHONY: e2e
e2e: ## Playwright end-to-end tests against the full docker-compose stack
	$(COMPOSE) up -d --build --wait
	cd web && pnpm exec playwright install chromium && pnpm exec playwright test

.PHONY: resume-test
resume-test: ## The 2 GB resumable-upload test (needs the stack running: make dev)
	scripts/upload_resume_test.sh

.PHONY: validate
validate: ## Run the sample clip through the worker and validate the glTF output
	cd worker && .venv/bin/python -m rigforge_worker.main run ../docs/samples/power_jump.mp4 --out ../tmp/sample_out
	node web/scripts/validate-gltf.mjs tmp/sample_out/motion.glb

# ---- images and Kubernetes ----------------------------------------------------

.PHONY: build
build: ## Build the four images (tagged :dev)
	docker build -t rigforge-api:dev --target api api
	docker build -t rigforge-issuer:dev --target issuer api
	docker build -t rigforge-worker:dev worker
	docker build -t rigforge-web:dev web

.PHONY: deploy-kind
deploy-kind: ## Create a kind cluster, build and load the images, deploy, print the URL
	scripts/deploy_kind.sh

.PHONY: deploy-kind-obs
deploy-kind-obs: ## deploy-kind plus the observability stack in-cluster (Grafana via port-forward)
	RIGFORGE_KIND_VARIANT=kind-observability scripts/deploy_kind.sh

.PHONY: deploy-kind-keda
deploy-kind-keda: ## deploy-kind-obs plus KEDA scaling the workers on the job backlog
	RIGFORGE_KIND_VARIANT=kind-autoscaling scripts/deploy_kind.sh

.PHONY: keda-burst
keda-burst: ## Burst of jobs on deploy-kind-keda, 1 fixed worker vs KEDA (writes tmp/obs/keda-*.json)
	worker/.venv/bin/python scripts/keda_burst.py

.PHONY: kind-status
kind-status: ## Show the pods of the kind deployment
	scripts/deploy_kind.sh status

.PHONY: kind-down
kind-down: ## Delete the kind cluster
	kind delete cluster --name rigforge

# ---- the on-demand hosted deployment (k3s VM on this Mac + Cloudflare Tunnel) ----

.PHONY: hosted-up
hosted-up: ## Start (or create) the k3s VM, deploy the newest images, and bring https://rigforge.khademi.tech up
	scripts/hosted.sh up

.PHONY: hosted-down
hosted-down: ## Stop the VM; the public URL goes offline, state is kept
	scripts/hosted.sh down

.PHONY: hosted-status
hosted-status: ## VM, pods and whether the public URL answers
	scripts/hosted.sh status
