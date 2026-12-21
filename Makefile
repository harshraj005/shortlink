.PHONY: migrate migrate-down migration test lint format

migrate:
	alembic upgrade head

migrate-down:
	alembic downgrade base

migration:
	alembic revision --autogenerate -m "$(m)"

test:
	pytest -v

lint:
	ruff check .
	ruff format --check .

format:
	ruff format .
