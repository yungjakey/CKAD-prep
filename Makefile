# Entry point. `make check` is what CI runs; `make live` needs the kind cluster.
UV ?= uv
CONTEXT ?= kind-ckad-prep

.PHONY: help sync lint types test validate check cluster cluster-down live doctor practice mock demo

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

sync: ## install dependencies
	$(UV) sync --all-groups

lint: ## ruff and shellcheck
	$(UV) run ruff check src tests parse_exercises.py
	shellcheck scripts/*.sh

types: ## mypy
	$(UV) run mypy

test: ## unit and contract tests (offline)
	$(UV) run pytest -q

validate: ## static corpus lint
	$(UV) run ckad validate

check: lint types test validate ## everything CI runs

cluster: ## create the kind cluster (never touches other contexts)
	scripts/setup.sh

cluster-down: ## delete the kind cluster
	scripts/cleanup.sh

live: ## live tests and a full corpus replay on the cluster
	$(UV) run pytest -q --live --live-context $(CONTEXT)
	$(UV) run ckad --context $(CONTEXT) validate --live

doctor: ## check prerequisites, cluster and corpus
	$(UV) run ckad doctor

practice: ## 10 random exercises
	$(UV) run ckad run

mock: ## timed 2-hour mock exam
	$(UV) run ckad mock

demo: ## re-record docs/demo.gif against the cluster (macOS Menlo font)
	python3 -I scripts/demo-record.py .demo.cast $(CURDIR)
	uvx --with pyte --with pillow python -I scripts/demo-render.py .demo.cast docs/demo.gif /System/Library/Fonts/Menlo.ttc
