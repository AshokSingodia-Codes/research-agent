# Contributing to Research Agent

## Development Setup

```bash
pip install -r requirements/dev.txt
cp .env.example .env
# Set ENV=development in .env
alembic upgrade head
```

## Quality Gates

Before opening a pull request, ensure all checks pass:

```bash
ruff check app
ruff format --check app
mypy app --ignore-missing-imports
pytest --cov=app --cov-fail-under=80
```

## Guidelines
- Keep functions small, typed, and well-documented.
- Never commit secrets or real API keys.
- Add unit or integration tests for every behavioral change.
