.PHONY: lock lint typecheck test

lock:
	uv pip compile requirements/runtime.txt --python-platform x86_64-unknown-linux-gnu --python-version 3.12 --generate-hashes -o requirements/runtime.lock
	uv pip compile requirements/dev.txt --python-platform x86_64-unknown-linux-gnu --python-version 3.12 --generate-hashes -o requirements/dev.lock

lint:
	ruff check app
	ruff format --check app

typecheck:
	mypy app --ignore-missing-imports

test:
	pytest --cov=app --cov-fail-under=80
