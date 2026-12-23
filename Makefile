.PHONY: install install-pip test lint fmt run review redraft redraft-preview roster-sync roster-push resume-push clean

install:        ## Create venv + install dev deps (uv, recommended)
	uv sync --extra dev

install-pip:    ## Fallback: venv + pip
	python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

test:
	uv run pytest

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

run:
	uv run python -m internship_pipeline.run_daily

review:         ## Local CV review app (pick bullets, preview the page, submit to sheet)
	uv run python -m internship_pipeline.review

# The ladder drafts each artifact once, so rows already waiting on you keep the
# copy they were written with. Re-run drafting over them after improving a hook,
# a background, or the prompt itself — then roster-sync pushes the new text out.
redraft-preview:  ## Show what re-drafting the in-flight rows would produce
	uv run python -m internship_pipeline.networking.redraft --dry-run

redraft:        ## Re-draft every connect/message already waiting on you
	uv run python -m internship_pipeline.networking.redraft

# networking_targets.yaml is git-ignored (real names, public repo), so your local
# copy is the master and CI reads it from the NETWORKING_TARGETS_YAML secret.
# After naming someone on the sheet's Networking tab: roster-sync, then roster-push.
roster-sync:    ## Pull people named on the sheet back into your local roster
	uv run python -m internship_pipeline.run_daily --stage networking

# gzip+base64 because GitHub caps a secret at 48KB and the raw roster is ~71KB
# (it compresses to ~28KB). daily.yml reverses this exactly.
roster-push:    ## Upload the local roster to the Actions secret CI reads
	@test -s networking_targets.yaml || { echo "networking_targets.yaml missing/empty"; exit 1; }
	@gzip -9 -c networking_targets.yaml | base64 \
	  | gh secret set NETWORKING_TARGETS_YAML --repo Paullitsc/cadence
	@echo "NETWORKING_TARGETS_YAML updated ($$(gzip -9 -c networking_targets.yaml | base64 | wc -c) bytes encoded, 49152 max)"

resume-push:    ## Upload the local master résumé to the Actions secret CI tailors from
	@test -s master_resume.yaml || { echo "master_resume.yaml missing/empty"; exit 1; }
	@gh secret set MASTER_RESUME_YAML --repo Paullitsc/cadence < master_resume.yaml
	@echo "MASTER_RESUME_YAML updated"

clean:
	rm -rf .pytest_cache .ruff_cache build dist
