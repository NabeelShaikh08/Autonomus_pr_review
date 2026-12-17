.PHONY: install-dev test lint audit check

install-dev:
	pip install -r requirements-dev.txt

test:
	pytest tests/ -q --cov=app --cov-report=term-missing --cov-fail-under=70

lint:
	ruff check app tests

audit:
	pip-audit -r requirements.txt --progress-spinner off

check: lint test audit
