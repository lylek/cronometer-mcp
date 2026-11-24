"""REST food JSON -> GWT Food dict (rest_foods), and the client's REST reads."""

from unittest.mock import MagicMock

import pytest
import requests

from cronometer_mcp import gwt_foods as g
from cronometer_mcp import rest_foods as rf
from cronometer_mcp.client import CronometerClient

# Shaped like GET /api/v3/food/{id} with Accept-Food-Version: 1.
RECIPE_JSON = {
    "id": 501, "owner": 77, "name": "Soup", "category": "SOUPS_SAUCES_AND_GRAVIES",
    "source": "Custom", "sourceReference": "Custom", "retired": False,
    "labelType": "AMERICAN", "defaultMeasureId": 9001, "meal": False,
    "comments": "notes here", "alternateId": None, "duplicateOf": None,
    "measures": [
        {"id": 9001, "name": "full recipe", "value": 300.0, "amount": 1.0,
         "type": "Weight", "derived": False, "derivable": False, "hidden": False,
         "translations": []},
        {"id": 9002, "name": "Serving", "value": 3.0, "amount": 1.0, "type": "Recipe",
         "derived": False, "derivable": True, "hidden": False, "ml": 250.0,
         "translations": [{"locale": "fr", "translationId": 44, "name": "Portion"}]},
        {"id": 9003, "name": "cup", "value": 0.0, "amount": 1.0, "type": "Recipe",
         "derived": True, "derivable": False, "hidden": True, "translations": []},
    ],
    "nutrients": [{"id": 208, "amount": 1.5, "type": "PRIMARY"},
                  {"id": 203, "amount": 0.1, "type": "CALCULATED"}],
    "properties": {"advancedServingSize": "false", "gone": None},
    "ingredients": [{"id": 129582656, "foodId": 453687, "grams": 40.0, "value": 2.0,
                     "measureId": 1014541, "translationId": 401323}],
    "barcodes": ["012345678905"], "foodTags": ["Vegan", "GlutenFree"],
    "translations": [{"name": "Soup", "languageCode": "en", "translationId": 26359147},
                     {"name": "Zuppa", "languageCode": "xx", "translationId": 5}],
    "lastModified": 1676787465000, "foodType": "RECIPE",
}

PLAIN_JSON = {
    "id": 42, "owner": 0, "name": "Arugula, Raw", "category": None,
    "sourceReference": "USDA", "retired": False, "labelType": "AMERICAN_2016",
    "defaultMeasureId": 12345, "meal": False,
    "measures": [{"id": 1, "name": "g", "value": 1.0, "amount": 1.0, "type": "Weight"}],
    "nutrients": [], "properties": {}, "barcodes": None, "foodTags": [],
    "translations": [], "lastModified": None, "foodType": None,
}


def test_recipe_fields():
    f = rf.food_from_rest(RECIPE_JSON)
    assert f["$class"] == g.FOOD
    assert (f["id"], f["owner"], f["source"], f["notes"]) == (501, 77, "Custom", "notes here")
    assert f["unknown_3"] == 22  # Soups, Sauces, and Gravies
    assert f["food_type"].name == "RECIPE"
    assert f["label_type"] == g.GwtEnum(g.NUTRITION_LABEL_TYPE, 0)
    assert g.long_from_gwt(f["version"]) == 1676787465000
    assert f["barcodes"]["items"] == ["012345678905"]
    assert {t.name for t in f["tags"]["items"]} == {"Vegan", "GlutenFree"}
    assert f["properties"]["entries"] == [("advancedServingSize", "false")]


def test_recipe_measures():
    f = rf.food_from_rest(RECIPE_JSON)
    assert f["measures"]["default_measure_id"] == 9001
    full, serving, cup = f["measures"]["measures"]["items"]
    assert full["$class"] == g.MEASURE and full["measure_type"].ordinal == 0
    assert full["food_id"] == 501 and full["weight"] == 300.0
    assert serving["measure_type"].ordinal == 3
    assert serving["unknown_1"] is True and serving["unknown_5"] == 250.0
    (loc, mt), = serving["translations"]["entries"]
    assert loc == {"$class": g.LOCALIZATION, "value": "fr"} and mt["language"] is loc
    assert mt["unknown_1"] == 9002 and g.long_from_gwt(mt["id"]) == 44
    # A derived measure keeps its class; a Recipe measure of weight 0 becomes 1,
    # as in the web app.
    assert cup["$class"] == g.DERIVED_MEASURE
    assert cup["weight"] == 1.0 and cup["unknown_3"] is True


def test_recipe_ingredients_nutrients_translations():
    f = rf.food_from_rest(RECIPE_JSON)
    (ing,) = f["ingredients"]["items"]
    assert ing["amount"] == 2.0  # "value", not "grams", as the web app reads it
    assert (ing["food_id"], ing["measure_id"], ing["unknown_4"]) == (453687, 1014541, 401323)
    assert g.long_from_gwt(ing["id"]) == 129582656
    values = dict(f["nutrients"]["values"]["entries"])
    assert values[208]["amount"] == 1.5 and values[203]["nutrient_type"].ordinal == 2
    # Unknown languages are skipped, as the web app does.
    assert [(t["language"]["code"], t["name"], t["id"])
            for t in f["translations"]["items"]] == [("en", "Soup", 26359147)]


def test_plain_food_defaults():
    f = rf.food_from_rest(PLAIN_JSON)
    assert f["food_type"].name == "FOOD"
    assert f["ingredients"] is None and f["barcodes"] is None and f["tags"] is None
    assert f["unknown_3"] == 0 and f["version"] == "A"
    # No measure has the default id, so none is set.
    assert f["measures"]["default_measure_id"] == 0
    # No translations: the name becomes an English one with id 0.
    (t,) = f["translations"]["items"]
    assert (t["language"]["code"], t["name"], t["id"]) == ("en", "Arugula, Raw", 0)


def test_type_inferred_without_food_type():
    meal = dict(PLAIN_JSON, meal=True)
    assert rf.food_from_rest(meal)["food_type"].name == "MEAL"
    assert rf.food_from_rest(meal)["ingredients"]["items"] == []
    recipe = dict(PLAIN_JSON, ingredients=[])
    assert rf.food_from_rest(recipe)["food_type"].name == "RECIPE"


def test_tables_match_custom_foods():
    from cronometer_mcp import custom_foods as cf
    assert rf.CATEGORIES == cf.CATEGORIES
    assert rf.LANGUAGES == cf.LANGUAGES


def test_formulation_refused():
    with pytest.raises(ValueError, match="FORMULATION"):
        rf.food_from_rest(dict(PLAIN_JSON, foodType="FORMULATION"))


def test_every_category_maps():
    for i, label in enumerate(rf.CATEGORIES, 1):
        name = label.upper().replace(", ", "_").replace(",", "_").replace(" ", "_")
        assert rf._category_id(name) == i
    with pytest.raises(ValueError):
        rf._category_id("NOPE")


@pytest.mark.parametrize("src", [RECIPE_JSON, PLAIN_JSON])
def test_converted_food_survives_edit_food_encoding(src):
    food = rf.food_from_rest(src)
    body = g.encode_request("H" * 32, "editFood", [(g.STRING, "N"), (g.FOOD, food)])
    method, decoded = g.RequestDecoder(body).call()
    assert method == "editFood" and decoded[1] == food


def _client(rest):
    c = CronometerClient.__new__(CronometerClient)
    c._rest = rest
    return c


def test_client_reads_one_food_over_rest():
    resp = MagicMock()
    resp.json.return_value = PLAIN_JSON
    rest = MagicMock(return_value=resp)
    food = _client(rest)._get_food_raw(42)
    assert food["id"] == 42
    method, url = rest.call_args.args
    assert (method, url) == ("GET", "https://cronometer.com/api/v3/food/42")
    assert rest.call_args.kwargs["headers"] == {"Accept-Food-Version": "1"}


def test_client_missing_food_is_value_error():
    err = requests.HTTPError(response=MagicMock(status_code=404))
    rest = MagicMock(side_effect=err)
    with pytest.raises(ValueError, match="No food with id 7"):
        _client(rest)._get_food_raw(7)


def test_client_batches_25_ids_per_call():
    def rest(method, url, headers, params):
        ids = [int(i) for i in params["ids"].split(",")]
        resp = MagicMock()
        resp.json.return_value = {"foods": [dict(PLAIN_JSON, id=i) for i in ids]}
        return resp
    spy = MagicMock(side_effect=rest)
    got = _client(spy).get_foods_raw(list(range(1, 31)) + [3])
    assert sorted(got) == list(range(1, 31))
    assert [len(c.kwargs["params"]["ids"].split(",")) for c in spy.call_args_list] == [25, 5]
    assert spy.call_args.args == ("GET", "https://cronometer.com/api/v3/food/batch")
