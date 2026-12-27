# Contributing to Self-Healing API Resilience Mesh

Thank you for contributing! Here is how to set up and verify changes cleanly.

## Local Setup

```bash
git clone https://github.com/naveenkrishna-114/self-healing-api.git
cd self-healing-api
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## Required Checks Before Opening a PR

```bash
# 1. Core package tests with branch coverage (must stay >= 80%; currently 100%)
pytest --cov=src/self_healing_api --cov-branch

# 2. Isolated Workflow Builder tests
pytest workflow_builder/tests/test_workflow_builder.py -v

# 3. Lint, format, and strict type checks
ruff check src/ tests/ control_center_server.py method_detector.py workflow_builder/
ruff format --check src/ tests/ control_center_server.py method_detector.py workflow_builder/
mypy src/ method_detector.py control_center_server.py workflow_builder/ --ignore-missing-imports
```

## Guidelines

- Keep the core package dependency footprint minimal (`httpx` only).
- Add unit/integration tests for every bug fix or new feature.
- Never commit secrets, API keys, `.env` files, or local SQLite databases (`workflow_builder/data/`).
- Preserve backward compatibility in `self_healing_api` public exports.
- Use clear commit prefixes: `feat:`, `fix:`, `docs:`, `test:`, `chore:`.
