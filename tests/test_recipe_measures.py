"""Recipe-relative serving sizes: an amount counts servings of "# name"."""

from cronometer_mcp import custom_foods as cf
from cronometer_mcp import gwt_foods as g


def measure(mid, name, quantity, weight, mtype=3):
    return {"$class": g.MEASURE, "quantity": quantity, "unknown_1": False, "food_id": 0,
            "unknown_3": False, "id": mid, "unknown_5": None, "name": name,
            "translations": {"$class": g.HASH_MAP, "entries": []},
            "measure_type": g.GwtEnum(g.MEASURE_TYPE, mtype), "weight": weight}


# Captured shape of a real recipe: 424.8 g, 888.5 kcal, eleven 1/4-cup pancakes.
GRIDDLE_CAKES = {
    "$class": g.FOOD, "id": 31410739, "food_type": g.enum(g.FOOD_TYPE, "RECIPE"),
    "measures": {"$class": g.FOOD_MEASURES, "default_measure_id": 2,
                 "measures": {"$class": g.ARRAY_LIST, "items": [
                     measure(1, "g", 1.0, 424.8), measure(2, "cup pancake", 0.25, 11.0),
                     measure(3, "full recipe", 1.0, 1.0)]}},
    "translations": {"$class": g.ARRAY_LIST, "items": []},
    "nutrients": {"values": {"entries": [(208, {"amount": 888.5})]}},
}


def test_number_does_not_scale_the_share():
    m = cf.find_measure(GRIDDLE_CAKES, "cup pancake")
    assert round(cf.grams_per_unit(GRIDDLE_CAKES, m), 2) == 38.62  # 424.8 / 11


def test_diary_amount_counts_servings_of_the_size():
    # Logged on the web as "4.00 x 0.25 cup pancake", which the export prices at 323.09 kcal.
    serving = {"amount": 4.0, "measure_id": 2, "food_id": 31410739}
    grams, kcal, label, qty = cf.ingredient_contribution(serving, GRIDDLE_CAKES)
    assert (round(grams, 2), round(kcal, 2), label, qty) == (154.47, 323.09, "0.25 cup pancake", 4.0)


OLIVE_OIL = {
    "$class": g.FOOD, "id": 450087, "food_type": g.enum(g.FOOD_TYPE, "FOOD"),
    "measures": {"$class": g.FOOD_MEASURES, "default_measure_id": 994709,
                 "measures": {"$class": g.ARRAY_LIST, "items": [
                     measure(994709, "tbsp", 1.0, 13.5, 0), measure(994711, "g", 1.0, 1.0, 0)]}},
    "translations": {"$class": g.ARRAY_LIST, "items": []},
    "nutrients": {"values": {"entries": [(208, {"amount": 884.0})]}},
}


def test_serving_size_is_chosen_by_measure_id():
    # A tool call once sent a key the tool didn't read and got 1.5 g instead of 1.5 tbsp.
    for mid in (994709, "994709"):
        ing = cf.build_ingredient({"food_source_id": 450087, "quantity": 1.5, "measure_id": mid},
                                  OLIVE_OIL)
        assert (ing["measure_id"], ing["amount"]) == (994709, 20.25)


def test_names_and_unknown_keys_are_refused():
    import pytest
    with pytest.raises(ValueError, match="by measure_id, not by name"):
        cf.build_ingredient({"food_source_id": 450087, "quantity": 1.5, "measure": "tbsp"},
                            OLIVE_OIL)
    with pytest.raises(ValueError, match="unknown key"):
        cf.build_ingredient({"food_source_id": 450087, "quantity": 1.5, "unit": "tbsp"},
                            OLIVE_OIL)
    with pytest.raises(ValueError, match="no measure_id 1"):
        cf.build_ingredient({"food_source_id": 450087, "quantity": 1.5, "measure_id": 1},
                            OLIVE_OIL)


def test_get_food_info_row_round_trips():
    import pytest
    row = {"ingredient_id": "c15W2", "food_source_id": 450087, "name": "Olive Oil",
           "type": "FOOD", "quantity": 1.5, "measure": "tbsp", "measure_id": 994709,
           "grams": 20.25, "energy_kcal": 179.01}
    ing = cf.build_ingredient(row, OLIVE_OIL)
    assert (ing["measure_id"], ing["amount"]) == (994709, 20.25)
    # Changing quantity but not grams is ambiguous: refused, not guessed.
    with pytest.raises(ValueError, match="give only the one"):
        cf.build_ingredient({**row, "quantity": 2}, OLIVE_OIL)
    # Changing the name but not the id: refused.
    with pytest.raises(ValueError, match="give only measure_id"):
        cf.build_ingredient({**row, "measure": "g"}, OLIVE_OIL)
    # Dropping the stale field works.
    ing = cf.build_ingredient({k: v for k, v in {**row, "quantity": 2}.items() if k != "grams"},
                              OLIVE_OIL)
    assert ing["amount"] == 27.0


def test_recipe_relative_label_matches():
    ing = cf.build_ingredient({"food_source_id": 31410739, "quantity": 4,
                               "measure": "0.25 cup pancake", "measure_id": 2}, GRIDDLE_CAKES)
    assert (ing["measure_id"], ing["amount"]) == (2, 4.0)
