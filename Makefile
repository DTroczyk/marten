.DEFAULT_GOAL := help

UV_IMAGE ?= ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Runs a command in a throwaway uv container with the repository mounted.
# The virtualenv lives inside the container; the uv cache is kept in .uv-cache/.
DOCKER_RUN = docker run --rm --user "$$(id -u):$$(id -g)" \
	-e HOME=/tmp -e UV_CACHE_DIR=/repo/.uv-cache -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy \
	-v "$(CURDIR):/repo" -w /repo $(UV_IMAGE)

.PHONY: help check test fmt check-docker test-docker fmt-docker

help: ## List available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

check: ## Lint, format check, type check and tests (needs uv)
	sh tools/check.sh

test: ## Run tests only (needs uv)
	uv run pytest

fmt: ## Format code and apply safe lint fixes (needs uv)
	uv run ruff format .
	uv run ruff check --fix .

check-docker: ## Same as check, inside a uv container (needs Docker only)
	$(DOCKER_RUN) sh tools/check.sh

test-docker: ## Same as test, inside a uv container
	$(DOCKER_RUN) uv run pytest

fmt-docker: ## Same as fmt, inside a uv container
	$(DOCKER_RUN) sh -c "uv run ruff format . && uv run ruff check --fix ."
