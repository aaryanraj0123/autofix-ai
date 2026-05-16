# AutoFix AI v5.0 — Makefile
.PHONY: help dev prod test lint fmt migrate seed rust-build gateway-build clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS=":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ── Development ────────────────────────────────────────────────────────────────
dev: ## Start all services in development mode
	docker compose up --build -d postgres redis
	sleep 3
	docker compose run --rm migrate
	uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

prod: ## Start full production stack
	docker compose up --build -d

stop: ## Stop all services
	docker compose down

# ── Database ───────────────────────────────────────────────────────────────────
migrate: ## Run Alembic migrations
	alembic upgrade head

migrate-down: ## Rollback last migration
	alembic downgrade -1

migrate-gen: ## Generate new migration
	alembic revision --autogenerate -m "$(msg)"

seed: ## Run database seeding
	python -m seeds.run_all

reset-db: ## Drop and recreate database (DESTRUCTIVE)
	docker compose exec postgres psql -U autofix -c "DROP DATABASE IF EXISTS autofix"
	docker compose exec postgres psql -U autofix -c "CREATE DATABASE autofix"
	make migrate
	make seed

# ── Testing ────────────────────────────────────────────────────────────────────
test: ## Run all tests
	pytest tests/ -v --tb=short

test-unit: ## Run unit tests only
	pytest tests/test_core.py -v

test-cov: ## Run tests with coverage
	pytest tests/ --cov=app --cov-report=html --cov-report=term-missing

test-watch: ## Run tests in watch mode
	ptw tests/ --tb=short

# ── Code Quality ───────────────────────────────────────────────────────────────
lint: ## Run linters
	ruff check app/ tests/ seeds/ scripts/
	mypy app/ --ignore-missing-imports

fmt: ## Format code
	ruff check --fix app/ tests/ seeds/ scripts/
	black app/ tests/ seeds/ scripts/
	isort app/ tests/ seeds/ scripts/

# ── Rust Extension ─────────────────────────────────────────────────────────────
rust-build: ## Build Rust extension (debug)
	cd autofix_core && maturin develop

rust-build-release: ## Build Rust extension (release, optimized)
	cd autofix_core && maturin develop --release

rust-test: ## Run Rust tests
	cd autofix_core && cargo test

# ── Go Gateway ─────────────────────────────────────────────────────────────────
gateway-build: ## Build Go gateway binary
	cd gateway && go build -o ../bin/gateway ./cmd/main.go

gateway-run: ## Run Go gateway locally
	BACKEND_URL=http://localhost:8000 ./bin/gateway

gateway-test: ## Run Go tests
	cd gateway && go test ./...

# ── ML / Fine-tuning ───────────────────────────────────────────────────────────
mine-data: ## Mine training data (requires data sources)
	python scripts/dataset/mine_all.py --source all --limit 10000

finetune: ## Run fine-tuning (requires GPU + Unsloth)
	python scripts/finetune/colab_qlora.py

# ── Model download (for local llama.cpp) ──────────────────────────────────────
download-model: ## Download Qwen2.5-Coder-7B GGUF for llama.cpp
	mkdir -p models
	@echo "Downloading Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf (~4.7 GB)..."
	wget -c -O models/qwen2.5-coder-7b-instruct-q4_k_m.gguf \
	  "https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/main/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
	cp models/*.gguf /var/lib/docker/volumes/autofix-v5_model_data/_data/ 2>/dev/null || true

# ── Observability ─────────────────────────────────────────────────────────────
logs: ## Tail all service logs
	docker compose logs -f --tail=50

logs-api: ## Tail API logs only
	docker compose logs -f api worker

metrics: ## Open Prometheus metrics
	open http://localhost:9090

grafana: ## Open Grafana dashboard
	open http://localhost:3001

# ── Cleanup ───────────────────────────────────────────────────────────────────
clean: ## Remove generated files
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .pytest_cache htmlcov .coverage dist build *.egg-info

clean-docker: ## Remove all Docker data (DESTRUCTIVE)
	docker compose down -v --rmi local
