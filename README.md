# codexflora

Curated plant dataset for the [Gardenweaver](https://github.com/Psychnix/gardenweaver)
garden design platform.

© codexflora contributors. Licensed under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).

## Status

Pre-DS-1 — scaffolding only. No plant data yet; the first sources (World Flora Online,
USDA PLANTS, Wikidata) land in DS-1.

## License & share-alike

Distributed under CC BY-SA 4.0 (full text in [`LICENSE`](LICENSE)). Any redistributed or
derivative version of the dataset must also be CC BY-SA 4.0 and must preserve attribution.
The product code that *queries* this dataset is a separate work under its own license — CC
BY-SA governs the data artifact, not the software that consumes it at runtime (Plant Dataset
Subprogram §13.4).

## Attribution

As sources are ingested they are attributed here and in `attribution/<source_id>.txt`, and
every record carries its source chain (§13.2). None yet — pre-DS-1.

## Local database

The dataset service uses PostgreSQL. Create or start the local development database with:

```
scripts/dev_db.sh
```

It is safe to run any time: it starts PostgreSQL if needed, creates the `plant_dataset_dev`
database, and writes `.env` from `.env.example`. Login uses the local Unix socket, so no
password is involved.

Shortcuts, run from the repository root:

| Command | What it does |
|---|---|
| `make db` | start PostgreSQL and create the database if needed |
| `make migrate-up` | apply all migrations |
| `make migrate-down` | revert the most recent migration |
| `make migrate-new name=<short_name>` | create a migration from model changes |
| `make migrate-current` | show the revision the database is at |
| `make test` | run the tests |

## Layout

`src/plant_dataset/` (db · adapters · ingestion · api · resolution · curation) · `alembic/` ·
`tests/`
