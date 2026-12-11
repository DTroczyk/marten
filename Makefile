.DEFAULT_GOAL := help

UV_IMAGE ?= ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Runs a command in a throwaway uv container with the repository mounted.
# The virtualenv lives inside the container; the uv cache is kept in .uv-cache/.
DOCKER_RUN = docker run --rm --user "$$(id -u):$$(id -g)" \
	-e HOME=/tmp -e UV_CACHE_DIR=/repo/.uv-cache -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy \
	-v "$(CURDIR):/repo" -w /repo $(UV_IMAGE)

.PHONY: help check test fmt migrate migration check-docker test-docker fmt-docker schema schema-docker

help: ## List available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

check: ## Lint, format check, type check and tests (needs uv)
	sh tools/check.sh

test: ## Run tests only (needs uv)
	uv run pytest

fmt: ## Format code and apply safe lint fixes (needs uv)
	uv run ruff format .
	uv run ruff check --fix .

migrate: ## Upgrade the database in DATA_DIR to the latest revision (needs uv)
	uv run alembic upgrade head

migration: ## Generate a migration from model changes: make migration name="add x" (needs uv)
	uv run alembic revision --autogenerate -m "$(name)"

check-docker: ## Same as check, inside a uv container (needs Docker only)
	$(DOCKER_RUN) sh tools/check.sh

test-docker: ## Same as test, inside a uv container
	$(DOCKER_RUN) uv run pytest

fmt-docker: ## Same as fmt, inside a uv container
	$(DOCKER_RUN) sh -c "uv run ruff format . && uv run ruff check --fix ."

schema: ## Export the script.yaml JSON Schema to docs/ (needs uv)
	uv run python -m marten.manifest.schema docs/script-manifest.schema.json

schema-docker: ## Same as schema, inside a uv container
	$(DOCKER_RUN) uv run python -m marten.manifest.schema docs/script-manifest.schema.json

# Base image versions are defined once, in the Dockerfile.
PYTHON_VERSION := $(shell sed -n 's/^ARG PYTHON_VERSION=//p' Dockerfile)
UV_VERSION := $(shell sed -n 's/^ARG UV_VERSION=//p' Dockerfile)

.PHONY: pull-base dev image test-image

# Pull base images through the Docker daemon first. Behind TLS-inspecting proxies BuildKit's
# own registry access can fail while the daemon's works; elsewhere this is just a cache warm-up.
pull-base:
	docker pull -q python:$(PYTHON_VERSION)-slim-bookworm
	docker pull -q ghcr.io/astral-sh/uv:$(UV_VERSION)

dev: pull-base ## App with reload and a local Seq (compose.dev.yaml)
	docker compose -f compose.dev.yaml up --build

image: pull-base ## Build the production image as marten:local
	docker build --target runtime -t marten:local .

test-image: pull-base ## Run all checks in the image's test stage, then smoke-test the runtime image
	docker build --target test .
	docker build --target runtime -t marten:local .
	sh tests/image/test_image.sh marten:local
