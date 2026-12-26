"""codexflora — curated CC BY-SA 4.0 plant dataset for Gardenweaver.

This package is the dataset service: database models, source adapters, the ingestion runner,
the name-resolution service, the HTTP query API, and the curation CLI. It is scaffolding only
at DS0.1 — the subpackages are populated in later DS-0 tasks.
"""

__version__ = "0.0.0"

# Version of the unified schema (Plant Dataset Subprogram §3.3) this code reads and writes.
SCHEMA_VERSION = "1.0.0"
