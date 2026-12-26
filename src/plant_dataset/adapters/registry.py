"""Every source the dataset knows, by source id (DS0.14). New adapters are added here."""
from plant_dataset.adapters.base import SourceAdapter
from plant_dataset.adapters.wfo import WfoAdapter

SOURCES: dict[str, type[SourceAdapter]] = {adapter.SOURCE_ID: adapter for adapter in (WfoAdapter,)}
