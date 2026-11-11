.PHONY: sync lint typecheck test redteam verify

sync:
	uv sync --extra dev

lint:
	uv run ruff format --check services tests benchmarks
	uv run ruff check services tests benchmarks

typecheck:
	uv run mypy services

test:
	uv run pytest --cov-fail-under=85

redteam:
	uv run python benchmarks/redteam/run_eval.py

verify: lint typecheck test redteam

