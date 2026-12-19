.PHONY: setup lint test eval check wheel

setup:
	uv sync --locked

lint:
	uv run --locked ruff check hangar tests evals macos .github/check_release.py
	uv run --locked ruff format --check hangar tests evals macos .github/check_release.py
	uv run --locked ty check --python-version 3.11 --python-platform darwin --baseline .github/ty-baseline.json hangar

test:
	uv run --locked python -m unittest -v

eval:
	uv run --locked python -m evals.disk
	uv run --locked python -m evals.growth

check: lint test eval

wheel:
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	uv build --wheel --out-dir "$$tmp"; \
	uv venv "$$tmp/env"; \
	uv pip install --python "$$tmp/env/bin/python" --no-index "$$tmp"/*.whl; \
	mkdir -p dist; cp "$$tmp"/*.whl dist/; \
	cd "$$tmp"; env/bin/hangar-3-5 --help >/dev/null; env/bin/hangar-export --help >/dev/null
