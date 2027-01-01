# Shortcuts for the local dataset database (DS0.3). Run from the repository root.
ALEMBIC := uv run alembic

.PHONY: db migrate-up migrate-down migrate-new migrate-current load-wfo recompute api backup backup-check restore test

db:  ## start PostgreSQL and create the dev database and .env if missing
	scripts/dev_db.sh

migrate-up:  ## apply every migration up to the newest
	$(ALEMBIC) upgrade head

migrate-down:  ## revert the most recent migration
	$(ALEMBIC) downgrade -1

migrate-new:  ## create a migration from model changes: make migrate-new name=add_taxa
	@test -n "$(name)" || { echo "usage: make migrate-new name=<short_name>"; exit 1; }
	$(ALEMBIC) revision --autogenerate -m "$(name)"

migrate-current:  ## show the revision the database is at
	$(ALEMBIC) current

load-wfo:  ## load the World Flora Online backbone into an empty database: make load-wfo [LIMIT=1000]
	uv run python -m plant_dataset.ingestion.wfo_backbone $(if $(LIMIT),--limit $(LIMIT))

recompute:  ## recompute all recommended values, after a change to the policies
	uv run python -m plant_dataset.ingestion.recompute

api:  ## run the HTTP API on http://127.0.0.1:8000
	LOG_FORMAT=pretty uv run python -m plant_dataset.api.main

BACKUP := uv run python -m plant_dataset.curation.backup

backup:  ## write the curator's work to BACKUP_DIR (default: ../gardenweaver/backup/codexflora)
	$(BACKUP) export

backup-check:  ## is everything backed up?
	$(BACKUP) check

restore:  ## load the backup into a rebuilt database: after load-wfo, before the other sources
	$(BACKUP) restore

test:  ## run the test suite
	uv run pytest
