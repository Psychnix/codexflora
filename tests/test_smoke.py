"""Smoke test — confirms the package and its subpackages import (DS0.1 scaffolding)."""


def test_package_imports():
    import plant_dataset

    assert plant_dataset.__version__ == "0.0.0"


def test_subpackages_import():
    from plant_dataset import adapters, api, curation, db, ingestion, resolution

    # Scaffolding only — assert presence, not behavior.
    for pkg in (db, adapters, ingestion, api, resolution, curation):
        assert pkg is not None
