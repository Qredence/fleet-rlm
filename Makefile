.PHONY: help check check-backend check-frontend dev-backend dev-frontend neon-branch mlflow daytona-image-context

BRANCH_VARIABLES = FLEET_DATABASE_URL FLEET_DATABASE_DIRECT_URL FLEET_S3_ACCESS_KEY_ID \
	FLEET_S3_SECRET_ACCESS_KEY FLEET_S3_ENDPOINT_URL FLEET_S3_REGION
PYTHON_PATHS = src tests alembic skills eval_datasets

help:
	@echo "Fleet-RLM targets:"
	@echo "  make check          Run all backend and frontend checks"
	@echo "  make check-backend  Run ruff check/format, ty, and pytest"
	@echo "  make check-frontend Run pnpm lint, typecheck, test, and build"
	@echo "  make dev-backend    Start FastAPI dev server on port 8000"
	@echo "  make dev-frontend   Start Vite dev server on port 5173"
	@echo "  make neon-branch    Create an expiring Neon branch of main for development"
	@echo "  make mlflow         Start a local MLflow server on 127.0.0.1:5001"
	@echo "  make daytona-image-context REV=<commit> OUT=<tar>  Archive committed sandbox build inputs"

check: check-backend check-frontend

.PHONY: check-hygiene
check-hygiene:
	uv run --locked python scripts/check_hygiene.py

check-backend: check-hygiene
	uv run --locked ruff check $(PYTHON_PATHS)
	uv run --locked ruff format --check $(PYTHON_PATHS)
	uv run --locked ty check
	uv run --locked pytest -n auto --maxprocesses=4 --dist worksteal

check-frontend:
	cd frontend && pnpm lint && pnpm typecheck && pnpm test && pnpm build

# The branch file loads after .env, and an exported variable can't override it.
dev-backend:
ifdef BRANCH
	@test -f .env.branch || { echo ".env.branch is missing. Run make neon-branch."; exit 1; }
	@head -n 1 .env.branch
endif
	$(if $(BRANCH),unset $(BRANCH_VARIABLES) &&) \
		uv run --locked $(if $(wildcard .env),--env-file .env) $(if $(BRANCH),--env-file .env.branch) \
		uvicorn fleet_rlm.api:app \
		--reload --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 15

dev-frontend:
	cd frontend && pnpm dev --port 5173 --strictPort

neon-branch:
	uv run --locked python scripts/neon/dev_branch.py

mlflow:
	uv run --locked mlflow server --host 127.0.0.1 --port 5001 \
		--backend-store-uri sqlite:///mlflow.db --serve-artifacts --artifacts-destination mlruns

daytona-image-context: export DAYTONA_CONTEXT_REV = $(REV)
daytona-image-context: export DAYTONA_CONTEXT_OUT = $(OUT)
daytona-image-context:
	@test -n "$$DAYTONA_CONTEXT_REV" && test -n "$$DAYTONA_CONTEXT_OUT" || { echo 'Usage: make daytona-image-context REV=<commit> OUT=<tar>' >&2; exit 2; }
	@commit=$$(git rev-parse --verify --end-of-options "$$DAYTONA_CONTEXT_REV^{commit}") && \
		if git cat-file -e "$${commit}:snapshot/Dockerfile" 2>/dev/null; then \
			git archive --format=tar --prefix=backend/ --output="$$DAYTONA_CONTEXT_OUT" "$$commit" -- \
				snapshot/Dockerfile snapshot/requirements.lock skills; \
		else \
			git archive --format=tar --output="$$DAYTONA_CONTEXT_OUT" "$$commit" -- \
				backend/snapshot/Dockerfile backend/snapshot/requirements.lock backend/skills; \
		fi && \
		echo "Daytona image context for $$commit: $$DAYTONA_CONTEXT_OUT"
