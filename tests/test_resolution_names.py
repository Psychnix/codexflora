"""DS0.8: splitting raw source names."""
import pytest

from plant_dataset.resolution.names import edit_distance, parse_name


@pytest.mark.parametrize("raw, name, authority, cultivar", [
    ("Salvia", "Salvia", None, None),
    ("  lavandula   angustifolia ", "Lavandula angustifolia", None, None),
    ("Lavandula angustifolia Mill.", "Lavandula angustifolia", "Mill.", None),
    ("Lavandula angustifolia 'Munstead'", "Lavandula angustifolia", None, "Munstead"),
    ("Lavandula angustifolia \u2018Miss Katherine\u2019", "Lavandula angustifolia", None, "Miss Katherine"),
    ("Pelargonium graveolens L'Hér.", "Pelargonium graveolens", "L'Hér.", None),
    ("Lavandula x intermedia Emeric ex Loisel.", "Lavandula × intermedia", "Emeric ex Loisel.", None),
    ("×Citrofortunella microcarpa", "× Citrofortunella microcarpa", None, None),
    ("Achillea millefolium L. subsp. millefolium", "Achillea millefolium subsp. millefolium", None, None),
    ("Brassica oleracea ssp capitata", "Brassica oleracea subsp. capitata", None, None),
    ("Rosa canina L. f.", "Rosa canina", "L. f.", None),
    ("Salvia de Vries", "Salvia", "de Vries", None),
    ("", "", None, None),
])
def test_parse_name(raw, name, authority, cultivar):
    parsed = parse_name(raw)
    assert (parsed.name, parsed.authority, parsed.cultivar) == (name, authority, cultivar)


@pytest.mark.parametrize("a, b, distance", [
    ("Rosa canina", "rosa canina", 0),
    ("Rosa canina", "Rosa canino", 1),
    ("Echinacea purpurea", "Echinacea purpurae", 1),
    ("Salvia officinalis", "Salvia officinarum", 3),
    ("", "Rosa", 4),
])
def test_edit_distance(a, b, distance):
    assert edit_distance(a, b) == distance
