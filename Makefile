.PHONY: lint test package plan

lint:
	ruff check . && ruff format --check . && mypy

test:
	pytest -q

package:
	./scripts/package.sh

plan: package
	cd infra/terraform && terraform init && terraform plan
