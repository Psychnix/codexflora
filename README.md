# codexflora

Curated plant dataset for the [Gardenweaver](https://github.com/Psychnix/gardenweaver)
garden design platform.

© codexflora contributors. Licensed under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).

## Status

Pre-DS-1. The taxonomic backbone (World Flora Online) can be loaded into a local database; this
repository holds the code, not the data. Trait sources (USDA PLANTS, Wikidata) follow in DS-1.

## License & share-alike

Distributed under CC BY-SA 4.0 (full text in [`LICENSE`](LICENSE)). Any redistributed or
derivative version of the dataset must also be CC BY-SA 4.0 and must preserve attribution.
The product code that *queries* this dataset is a separate work under its own license — CC
BY-SA governs the data artifact, not the software that consumes it at runtime (Plant Dataset
Subprogram §13.4).

## Attribution

As sources are ingested they are attributed here and in `attribution/<source_id>.txt`, and
every record carries its source chain (§13.2).

- **World Flora Online** — taxonomy and synonyms, release 2026-12, CC0 1.0,
  [doi:10.5281/zenodo.25488478](https://doi.org/10.5281/zenodo.25488478)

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
| `make load-wfo` | download World Flora Online (about 125 MB) and load it into an empty, migrated database; `LIMIT=1000` loads only the first 1000 taxa. Names WFO has not checked are loaded with `taxonomic_status = 'unchecked'` |
| `make recompute` | recompute all recommended values, needed after a change to the policies |
| `make api` | run the HTTP API on `http://127.0.0.1:8000` (this machine only); documentation at `/docs` |
| `curl -X POST localhost:8000/v1/lookup -H 'Content-Type: application/json' -d '{"query": "Lavandula angustifolia"}'` | example: find the taxon for a name |
| `curl localhost:8000/v1/taxa/wfo-0000224116` | example: the full record of one plant |
| `make backup` | write the curator's corrections and decisions to a private folder (`BACKUP_DIR`) |
| `make backup-check` | show what is not backed up yet |
| `make restore` | load that backup into a rebuilt database |
| `make test` | run the tests |

To rebuild the database from scratch: `make db`, `make migrate-up`, `make load-wfo`, `make restore`, then
import the other sources.

## Layout

`src/plant_dataset/` (db · adapters · ingestion · api · resolution · curation) · `alembic/` ·
`tests/`
