"""Tests for the food object codec and custom food/recipe/meal support."""

import copy
import json
import math
from unittest.mock import MagicMock

import pytest

from cronometer_mcp import custom_foods as cf
from cronometer_mcp import gwt_foods as g
from cronometer_mcp import server
from cronometer_mcp.client import CronometerClient, FoodInUseError

HEADER = "B82D6F42004DB8749BB1C2080E1A4479"


def as_response(obj) -> str:
    """Serialize ``obj`` the way the server does: tokens reversed, table last."""
    enc = g._Encoder()
    enc.object(obj)
    toks = []
    for t in reversed(enc.out):
        try:
            toks.append(int(t))
        except ValueError:
            try:
                toks.append(float(t))
            except ValueError:
                toks.append(t)  # base64 long
    return "//OK" + json.dumps(toks + [enc.strings, 0, 7])


def plain_food(fid, kcal_per_100g, measures):
    food = cf.new_recipe("Plain", 1, "RECIPE")
    food.update(id=fid, food_type=g.enum(g.FOOD_TYPE, "FOOD"), owner=0)
    food["measures"]["measures"]["items"] = [
        dict(cf.food_measure(name, qty, grams, fid), id=mid)
        for mid, name, qty, grams in measures
    ]
    cf.set_nutrients(food, {"energy_kcal": kcal_per_100g})
    return food


def recipe(fid, total_g, servings, kcal, ingredients=()):
    food = cf.new_recipe("Soup", 1, "RECIPE", servings)
    food["id"] = fid
    for i, m in enumerate(food["measures"]["measures"]["items"]):
        m["id"] = fid * 10 + i
    cf.find_measure(food, "g")["weight"] = total_g
    food["nutrients"]["values"]["entries"] = [
        (208, {"$class": g.NUTRIENT, "amount": kcal, "nutrient_id": 208,
               "nutrient_type": g.GwtEnum(g.NUTRIENT_TYPE, 0)}),
    ]
    food["ingredients"]["items"] = list(ingredients)
    return food


# A deleteFood call captured from the web app, nonce swapped for a placeholder.
DELETE_FOOD = (
    "7|0|7|https://cronometer.com/cronometer/|" + HEADER + "|"
    "com.cronometer.shared.rpc.CronometerService|deleteFood|"
    "java.lang.String/2004016611|I|NONCE|1|2|3|4|2|5|6|7|87293467|"
)


class TestCodec:
    def test_simple_request_matches_web_app_bytes(self):
        body = g.encode_request(HEADER, "deleteFood", [(g.STRING, "NONCE"), ("I", 87293467)])
        assert body == DELETE_FOOD

    def test_request_round_trip_of_full_recipe(self):
        food = cf.new_recipe("Test Soup", 6979138, "MEAL", 2, "notes")
        food["ingredients"]["items"] = [
            {"$class": g.INGREDIENT, "amount": 85.0, "food_id": 452740, "id": "A",
             "measure_id": 1009634, "unknown_4": 0},
        ]
        params = [(g.STRING, "NONCE"), ("I", 6979138), (g.FOOD, food),
                  (g.INGREDIENT_SUBSTITUTIONS, None)]
        body = g.encode_request(HEADER, "addFood", params)
        method, decoded = g.RequestDecoder(body).call()
        assert method == "addFood"
        assert decoded[2] == food
        assert g.encode_request(HEADER, "addFood", list(zip([t for t, _ in params], decoded))) == body

    def test_shared_objects_become_back_references(self):
        food = cf.new_recipe("X", 1)
        body = g.encode_request(HEADER, "editFood", [(g.FOOD, food)])
        # Three recipe measures share one Measure$Type enum: written once.
        assert body.count(g.MEASURE_TYPE) == 1
        assert "|-" in body

    def test_response_decoding(self):
        food = recipe(5, 300.0, 3, 450.0)
        decoded = g.decode_response(as_response(food))
        assert decoded == food
        assert decoded["food_type"].name == "RECIPE"

    def test_response_with_split_array(self):
        raw = as_response({"$class": g.ARRAY_LIST, "items": [1, 2]})
        head, tail = raw.split(",", 1)
        assert g.decode_response(head + "].concat([" + tail)["items"] == [1, 2]

    def test_void_response(self):
        assert g.decode_response("//OK[[],0,7]") is None

    def test_food_usage_response(self):
        raw = '//OK[0,2,1,0,1,["com.cronometer.shared.foods.models.FoodUsage/734642561"],0,7]'
        usage = g.decode_response(raw)
        assert (usage["meals"], usage["recipes"], usage["diary_servings"], usage["retire_only"]) == (0, 1, 2, False)

    def test_unknown_class_is_an_error(self):
        with pytest.raises(ValueError, match="no GWT layout"):
            g.decode_response('//OK[1,["com.example.Mystery/123456"],0,7]')

    def test_trailing_tokens_are_an_error(self):
        with pytest.raises(ValueError, match="unread"):
            g.decode_response('//OK[9,0,[],0,7]')

    @pytest.mark.parametrize("n", [0, 1, 63, 64, 324182459, 2**40 + 7])
    def test_long_round_trip(self, n):
        assert g.long_from_gwt(g.long_to_gwt(n)) == n

    def test_long_matches_gwt(self):
        # Big-endian base64 digits, A=0 ... 9=61, $=62, _=63.
        assert [g.long_to_gwt(n) for n in (0, 1, 63, 64, 4095)] == ["A", "B", "_", "BA", "__"]


class TestModel:
    def test_plain_food_ingredient_in_grams(self):
        almonds = plain_food(7, 580.0, [(70, "oz", 1.0, 28.35), (71, "g", 1.0, 1.0)])
        ing = cf.build_ingredient({"food_source_id": 7, "quantity": 2, "measure_id": 70}, almonds)
        assert (ing["amount"], ing["measure_id"], ing["food_id"]) == (56.7, 70, 7)
        assert cf.build_ingredient({"food_source_id": 7, "grams": 10}, almonds)["measure_id"] == 71

    def test_measure_quantity_divides_weight(self):
        sauce = plain_food(8, 100.0, [(80, "Tbsp", 2.0, 30.0)])
        ing = cf.build_ingredient({"food_source_id": 8, "quantity": 1, "measure_id": 80}, sauce)
        assert ing["amount"] == 15.0

    def test_nested_recipe_ingredient_counts_its_measure(self):
        soup = recipe(9, 400.0, 4, 800.0)
        one_serving = cf.build_ingredient({"food_source_id": 9, "quantity": 1, "measure_id": 91}, soup)
        assert (one_serving["amount"], one_serving["measure_id"]) == (1.0, 91)
        assert cf.ingredient_grams(one_serving, soup) == 100.0
        whole = cf.build_ingredient({"food_source_id": 9, "quantity": 1}, soup)
        assert (whole["amount"], whole["measure_id"]) == (1.0, 90)
        by_weight = cf.build_ingredient({"food_source_id": 9, "grams": 100}, soup)
        assert (by_weight["amount"], by_weight["measure_id"]) == (100.0, 92)
        assert cf.ingredient_grams(by_weight, soup) == 100.0

    def test_ingredient_spec_errors(self):
        soup = recipe(9, 400.0, 4, 800.0)
        with pytest.raises(ValueError, match="grams or quantity"):
            cf.build_ingredient({"food_source_id": 9}, soup)
        with pytest.raises(ValueError, match="no measure_id 5"):
            cf.build_ingredient({"food_source_id": 9, "quantity": 1, "measure_id": 5}, soup)
        with pytest.raises(ValueError, match="by measure_id, not by name"):
            cf.build_ingredient({"food_source_id": 9, "quantity": 1, "measure": "Serving"}, soup)

    def test_existing_ingredient_keeps_row_id(self):
        almonds = plain_food(7, 580.0, [(71, "g", 1.0, 1.0)])
        old = {"$class": g.INGREDIENT, "amount": 5.0, "food_id": 7, "id": "cD86l",
               "measure_id": 71, "unknown_4": 3}
        ing = cf.build_ingredient({"food_source_id": 7, "grams": 20}, almonds, old)
        assert (ing["id"], ing["unknown_4"], ing["amount"]) == ("cD86l", 3, 20.0)
        assert old["amount"] == 5.0

    def test_summary_of_nested_recipe(self):
        almonds = plain_food(7, 580.0, [(71, "g", 1.0, 1.0)])
        soup = recipe(9, 400.0, 4, 800.0)
        ings = [
            {"$class": g.INGREDIENT, "amount": 50.0, "food_id": 7, "id": "B", "measure_id": 71, "unknown_4": 0},
            {"$class": g.INGREDIENT, "amount": 2.0, "food_id": 9, "id": "C", "measure_id": 91, "unknown_4": 0},
        ]
        bowl = recipe(1, 250.0, 2, 690.0, ings)
        out = cf.summarize_food(bowl, {7: almonds, 9: soup}, depth=1)
        assert out["servings"] == 2.0
        assert out["nutrients_per_serving"]["energy_kcal"] == 345.0
        a, s = out["ingredients"]
        assert (a["grams"], a["energy_kcal"], a["measure"]) == (50.0, 290.0, "g")
        assert (s["grams"], s["energy_kcal"], s["measure"], s["quantity"]) == (200.0, 400.0, "Serving", 2.0)
        assert s["recipe"]["name"] == "Soup"
        assert "recipe" not in cf.summarize_food(bowl, {7: almonds, 9: soup}, depth=0)["ingredients"][1]

    def test_gram_based_recipe(self):
        # Older recipes: gram measures and nutrients per 100 g, like a plain food.
        old = plain_food(3, 30.0, [(30, "full recipe", 1.0, 280.0), (31, "Serving", 1.0, 140.0),
                                   (32, "g", 1.0, 1.0)])
        old["food_type"] = g.enum(g.FOOD_TYPE, "RECIPE")
        assert not cf.whole_recipe_basis(old)
        assert (cf.total_weight_g(old), cf.servings(old)) == (280.0, 2.0)
        out = cf.summarize_food(old, {}, 0)
        assert out["nutrients_whole_recipe"]["energy_kcal"] == 84.0
        assert out["nutrients_per_serving"]["energy_kcal"] == 42.0
        ing = cf.build_ingredient({"food_source_id": 3, "quantity": 1, "measure_id": 31}, old)
        assert (ing["amount"], ing["measure_id"]) == (140.0, 31)  # grams
        assert cf.ingredient_contribution(ing, old)[:2] == (140.0, 42.0)
        cf.set_servings(old, 4)
        assert cf.grams_per_unit(old, cf.find_measure(old, "Serving")) == 70.0

    def test_zero_weight_serving_has_no_per_serving(self):
        old = plain_food(3, 30.0, [(30, "full recipe", 1.0, 280.0), (31, "Serving", 1.0, 0.0)])
        old["food_type"] = g.enum(g.FOOD_TYPE, "RECIPE")
        out = cf.summarize_food(old, {}, 0)
        assert out["servings"] is None and "nutrients_per_serving" not in out

    @pytest.mark.parametrize("ordinal", cf.UNWEIGHED)
    def test_unweighed_label_serving(self, ordinal):
        roll = plain_food(4, 150.0, [(40, "roll", 1.0, 100.0)])
        cf.measures(roll)[0]["measure_type"] = g.GwtEnum(g.MEASURE_TYPE, ordinal)
        ing = cf.build_ingredient({"food_source_id": 4, "quantity": 1, "measure_id": 40}, roll)
        assert ing["amount"] == 100.0
        assert cf.ingredient_contribution(ing, roll)[:3] == (None, 150.0, "roll")
        assert cf.describe_measures(roll)[0]["grams"] is None

    def test_set_nutrients_scales_to_100g(self):
        bar = plain_food(7, 380.0, [(71, "g", 1.0, 1.0)])
        cf.set_nutrients(bar, {"energy_kcal": 200, "203": 12}, per_grams=50)
        assert cf.nutrient_values(bar) == {208: 400.0, 203: 24.0}

    def test_set_nutrients_rejects_recipes_and_unknown_names(self):
        with pytest.raises(ValueError, match="ingredients"):
            cf.set_nutrients(recipe(1, 1, 1, 1), {"energy_kcal": 1})
        with pytest.raises(ValueError, match="unknown nutrient"):
            cf.set_nutrients(plain_food(7, 1, []), {"vitamin_zz": 1})

    def test_set_food_measures_keeps_ids_by_name(self):
        bar = plain_food(7, 380.0, [(70, "bar", 1.0, 51.0), (71, "g", 1.0, 1.0)])
        cf.set_food_measures(bar, [{"name": "bar", "grams": 50}, {"name": "half bar", "grams": 25}])
        assert [(m["name"], m["id"], m["weight"]) for m in cf.measures(bar)] == [
            ("bar", 70, 50.0), ("half bar", 0, 25.0)]

    def test_cooked_weight(self):
        almonds = plain_food(7, 580.0, [(71, "g", 1.0, 1.0)])
        ing = {"$class": g.INGREDIENT, "amount": 200.0, "food_id": 7, "id": "B",
               "measure_id": 71, "unknown_4": 0}
        bread = recipe(1, 150.0, 2, 1160.0, [ing])
        cf.set_cooked_weight(bread, 150)
        assert bread["properties"]["entries"][0] == ("cooked_weight", "150")
        out = cf.summarize_food(bread, {7: almonds}, 0)
        assert (out["original_weight_g"], out["cooked_weight_g"], out["total_weight_g"]) == (200.0, 150.0, 150.0)
        cf.set_cooked_weight(bread, None)
        assert cf.cooked_weight_g(bread) is None
        assert ("advancedServingSize", "false") in bread["properties"]["entries"]
        with pytest.raises(ValueError):
            cf.set_cooked_weight(bread, -1)

    def test_set_name_and_servings(self):
        food = recipe(1, 100, 1, 100)
        cf.set_food_name(food, "Renamed")
        cf.set_servings(food, 3)
        assert cf.food_name(food) == "Renamed"
        assert cf.find_measure(food, "Serving")["weight"] == 3.0


def make_client(usage=(0, 0, 0), *stored):
    """A client whose Cronometer is a dict of foods (c.foods): reads come
    from it, and addFood saves into it under id 99. ``stored`` foods are
    there from the start, owned by user 42."""
    c = CronometerClient.__new__(CronometerClient)
    c.user_id = "42"
    c.foods = {}
    for f in stored:
        c.foods[f["id"]] = copy.deepcopy({**f, "owner": 42})
    c.reads = []
    calls = []

    def rpc(method, params):
        calls.append((method, params))
        if method == "getFoodUsage":
            return {"$class": g.FOOD_USAGE, "meals": usage[0], "recipes": usage[1],
                    "diary_servings": usage[2], "retire_only": False}
        if method == "editFood":
            return params[1][1]
        if method == "addFood":
            saved = {**params[1][1], "id": 99}  # the server assigns the new id
            c.foods[99] = copy.deepcopy(saved)
            return saved
        if method == "retireFood":
            return None
        raise AssertionError(method)

    def read(fid):
        c.reads.append(fid)
        if fid not in c.foods:
            raise ValueError(f"No food with id {fid}")
        return copy.deepcopy(c.foods[fid])

    c._food_rpc = rpc
    c._get_food_raw = read
    return c, calls


def soup(fid=5, ftype="RECIPE"):
    """A stored recipe with two ingredients, owned by user 42."""
    food = recipe(fid, 300, 2, 400, [
        {"$class": g.INGREDIENT, "id": "c4uJS", "unknown_4": 0,
         "amount": 100.0, "food_id": 1234, "measure_id": 3776},
        {"$class": g.INGREDIENT, "id": "c4uJT", "unknown_4": 0,
         "amount": 200.0, "food_id": 464877, "measure_id": 1073268},
    ])
    food.update(owner=42, version="aJ1Ya_Q", food_type=g.enum(g.FOOD_TYPE, ftype))
    return food


def misread(c, **changes):
    """Make the new copy (id 99) read back changed in some way."""
    real = c._get_food_raw

    def read(fid):
        food = real(fid)
        if fid == 99:
            for k, v in changes.items():
                v(food) if callable(v) else food.__setitem__(k, v)
        return food

    c._get_food_raw = read


class TestSaveFood:
    def test_unused_food_is_edited_in_place(self):
        c, calls = make_client((0, 0, 0), soup())
        c._save_food(soup(), None)
        assert [m for m, _ in calls] == ["getFoodUsage", "editFood"]

    def test_used_food_needs_a_decision(self):
        c, calls = make_client((0, 0, 3), soup())
        with pytest.raises(FoodInUseError) as exc:
            c._save_food(soup(), None)
        assert exc.value.usage["diary_servings"] == 3
        assert [m for m, _ in calls] == ["getFoodUsage"]

    def test_update_logged_entries_edits_in_place(self):
        c, calls = make_client((1, 0, 0), soup())
        c._save_food(soup(), True)
        assert calls[-1][0] == "editFood"

    def test_not_updating_past_entries_saves_a_copy_and_retires_the_old_recipe(self):
        # As the web app does on "No" (seen 2026-12-26): addFood, then
        # retireFood(old, new). Past entries keep the retired recipe.
        c, calls = make_client((0, 2, 0), soup())
        food = soup()
        saved = c._save_food(food, False)
        assert [m for m, _ in calls] == ["getFoodUsage", "addFood", "retireFood"]
        assert calls[-1][1] == [("I", 5), ("I", 99)]
        assert saved["id"] == 99 and food["id"] == 5

    @pytest.mark.parametrize("bad", [
        {"id": 98},
        {"food_type": g.enum(g.FOOD_TYPE, "FOOD")},
        {"owner": 7},
        {"name": lambda f: cf.set_food_name(f, "Other")},
        {"unknown_13": True},  # retired
        # Same name and owner, but not what was just saved: some other recipe.
        {"servings": lambda f: cf.set_servings(f, 3)},
        {"serving name": lambda f: cf.serving_measure(f).__setitem__("name", "bowl")},
        {"one ingredient": lambda f: f["ingredients"]["items"].pop()},
        {"other amount": lambda f: f["ingredients"]["items"][1].__setitem__("amount", 50.0)},
        {"other order": lambda f: f["ingredients"]["items"].reverse()},
        {"no ingredients": lambda f: f.__setitem__("ingredients", None)},
    ])
    def test_unconfirmed_copy_retires_nothing(self, bad):
        # An id that doesn't read back as the copy just saved must never
        # reach retireFood.
        c, calls = make_client((0, 0, 1), soup())
        misread(c, **bad)
        with pytest.raises(RuntimeError, match="Soup.*not retired"):
            c._save_food(soup(), False)
        assert "retireFood" not in [m for m, _ in calls]

    def test_unreadable_copy_retires_nothing(self):
        c, calls = make_client((0, 0, 1), soup())
        real = c._get_food_raw
        c._get_food_raw = lambda fid: real(fid) if fid != 99 else 1 / 0
        with pytest.raises(RuntimeError, match="not retired"):
            c._save_food(soup(), False)
        assert "retireFood" not in [m for m, _ in calls]

    @pytest.mark.parametrize("reply", [None, {}, {"id": 0}, "x"])
    def test_reply_without_an_id_retires_nothing(self, reply):
        c, calls = make_client((0, 0, 1), soup())
        rpc = c._food_rpc
        c._food_rpc = lambda m, p: reply if m == "addFood" else rpc(m, p)
        with pytest.raises(RuntimeError, match="not retired"):
            c._save_food(soup(), False)
        assert "retireFood" not in [m for m, _ in calls]

    def test_copy_with_the_old_id_retires_nothing(self):
        c, calls = make_client((0, 0, 1), soup())
        rpc = c._food_rpc
        c._food_rpc = lambda m, p: {**p[1][1], "id": 5} if m == "addFood" else rpc(m, p)
        with pytest.raises(RuntimeError, match="not retired"):
            c._save_food(soup(), False)
        assert "retireFood" not in [m for m, _ in calls]

    def test_failed_retire_says_the_old_state_is_unknown(self):
        c, _ = make_client((0, 0, 1), soup())
        rpc = c._food_rpc

        def failing(m, p):
            if m == "retireFood":
                raise RuntimeError("GWT-RPC call failed")
            return rpc(m, p)

        c._food_rpc = failing
        with pytest.raises(RuntimeError, match="new recipe 99.*recipe 5") as e:
            c._save_food(soup(), False)
        assert "may or may not" in str(e.value) and "get_food_info" in str(e.value)

    def test_new_food_without_an_id_in_the_reply_is_an_error(self):
        c, _ = make_client()
        c._food_rpc = lambda m, p: {"$class": "x"}
        with pytest.raises(RuntimeError, match="no id.*list_recipes"):
            c._save_food(recipe(0, 1, 1, 1), None)

    @pytest.mark.parametrize("ftype", ["MEAL", "FOOD"])
    def test_meals_and_custom_foods_are_retired_too(self, ftype):
        # The web app retires them on "No" as well (seen 2026-12-27).
        c, calls = make_client((1, 0, 0), soup(ftype=ftype))
        c._save_food(soup(ftype=ftype), False)
        assert [m for m, _ in calls] == ["getFoodUsage", "addFood", "retireFood"]
        assert calls[-1][1] == [("I", 5), ("I", 99)]

    def test_retire_needs_the_same_type_back(self):
        c, calls = make_client((1, 0, 0), soup(ftype="MEAL"))
        misread(c, food_type=g.enum(g.FOOD_TYPE, "RECIPE"))
        with pytest.raises(RuntimeError, match="meal 5 was not retired.*list_recipes"):
            c._save_food(soup(ftype="MEAL"), False)
        assert "retireFood" not in [m for m, _ in calls]

    def test_server_added_measures_still_confirm(self):
        # The server fills in "g" and may add derived measures to the copy.
        c, calls = make_client((1, 0, 0), soup())

        def server_side(f):
            cf.find_measure(f, "g")["weight"] = 300.0
            f["measures"]["measures"]["items"].append(
                {**cf.recipe_measure("oz", 1.0), "$class": g.DERIVED_MEASURE})

        misread(c, extra=server_side)
        c._save_food(soup(), False)
        assert calls[-1][0] == "retireFood"

    def test_retired_food_is_refused_before_any_request(self):
        c, calls = make_client((1, 0, 0), soup())
        with pytest.raises(ValueError, match="recipe 5 is retired.*list_recipes"):
            c._save_food({**soup(), "unknown_13": True}, True)
        assert calls == []

    @pytest.mark.parametrize("flag", [None, True, False])
    @pytest.mark.parametrize("now", [
        {"version": "aJ1Ya_R"},                       # saved again since it was read
        {"food_type": g.enum(g.FOOD_TYPE, "FOOD")},
        {"unknown_13": True},                         # retired since
        None,                                         # deleted since
    ])
    def test_changed_since_read_saves_nothing(self, flag, now):
        c, calls = make_client((1, 0, 0) if flag is not None else (0, 0, 0), soup())
        if now is None:
            del c.foods[5]
        else:
            c.foods[5].update(now)
        with pytest.raises(RuntimeError, match="recipe 5 changed since it was read"):
            c._save_food(soup(), flag)
        assert [m for m, _ in calls] == ["getFoodUsage"]

    def test_reread_comes_after_the_usage_check(self):
        c, _ = make_client((0, 0, 0), soup())
        c._save_food(soup(), None)
        assert c.reads == [5]

    def test_copy_retires_nothing(self):
        # "Edit a Copy" keeps the original, even when it is logged.
        c, calls = make_client(usage=(3, 0, 0))
        c._get_food_raw = lambda fid: recipe(5, 1, 1, 1)
        c._summary_after_save = lambda saved: {"food_source_id": saved["id"]}
        c.user_id = "42"
        c.copy_food(5)
        assert [m for m, _ in calls] == ["addFood"]

    def test_retire_request_matches_web_app_bytes(self):
        # retireFood as the web app sent it on 2026-12-26, nonce swapped for a placeholder.
        sent = g.encode_request(HEADER, "retireFood", [
            (g.STRING, "NONCE"), ("I", 90720524), ("I", 90720651)])
        assert sent == (
            "7|0|7|https://cronometer.com/cronometer/|" + HEADER + "|"
            "com.cronometer.shared.rpc.CronometerService|retireFood|"
            "java.lang.String/2004016611|I|NONCE|1|2|3|4|3|5|6|6|7|90720524|90720651|")

    def test_new_food_is_added_without_usage_check(self):
        c, calls = make_client()
        c._save_food(recipe(0, 1, 1, 1), None)
        assert [m for m, _ in calls] == ["addFood"]


def no_requests():
    """A client that fails the test on any Cronometer request."""
    c = CronometerClient.__new__(CronometerClient)
    c.user_id = "42"

    def fail(*a, **k):
        raise AssertionError("a request was made")

    c._food_rpc = c._get_food_raw = c.get_foods_raw = c.authenticate = fail
    return c


EGG = {"food_source_id": 1234, "grams": 1}


class TestArguments:
    """Bad arguments are refused before any request, as upstream's recipe
    tools did."""

    @pytest.mark.parametrize("kw", [
        {"name": ""}, {"name": "   "}, {"name": 5},
        {"servings": 0}, {"servings": -1}, {"servings": True}, {"servings": "2"},
        {"servings": math.nan}, {"servings": math.inf},
        {"ingredients": []}, {"ingredients": "1234"}, {"ingredients": ["1234"]},
        {"ingredients": [{"grams": 1}]},
        {"ingredients": [{"food_source_id": "1234", "grams": 1}]},
        {"ingredients": [{"food_source_id": True, "grams": 1}]},
        {"ingredients": [{"food_source_id": 0, "grams": 1}]},
        {"ingredients": [{"food_source_id": 1234, "grams": 0}]},
        {"ingredients": [{"food_source_id": 1234, "grams": -1}]},
        {"ingredients": [{"food_source_id": 1234, "grams": math.nan}]},
        {"ingredients": [{"food_source_id": 1234, "grams": True}]},
        {"ingredients": [{"food_source_id": 1234, "quantity": 0, "measure_id": 5}]},
        {"food_type": "SNACK"}, {"food_type": None},
    ])
    def test_create_recipe(self, kw):
        args = {"name": "x", "ingredients": [EGG], "servings": 2, **kw}
        with pytest.raises(ValueError):
            no_requests().create_custom_recipe(**args)

    @pytest.mark.parametrize("kw", [
        {},  # nothing to change
        {"name": ""}, {"name": 5}, {"servings": 0}, {"servings": True},
        {"ingredients": []}, {"ingredients": [{"food_source_id": 1234, "grams": -1}]},
        {"name": "x", "update_logged_entries": 1},
        {"name": "x", "update_logged_entries": "false"},
    ])
    def test_edit_recipe(self, kw):
        with pytest.raises(ValueError):
            no_requests().edit_custom_recipe(5, **kw)

    @pytest.mark.parametrize("kw", [
        {}, {"nutrients": {}}, {"name": " "},
        {"name": "x", "per_grams": 0}, {"name": "x", "update_logged_entries": 0},
    ])
    def test_edit_custom_food(self, kw):
        with pytest.raises(ValueError):
            no_requests().edit_custom_food(5, **kw)

    @pytest.mark.parametrize("fid", [0, -1, True, "5", 5.0, None])
    def test_ids(self, fid):
        c = no_requests()
        for call in (lambda: c.edit_custom_recipe(fid, name="x"),
                     lambda: c.edit_custom_food(fid, name="x"),
                     lambda: c.copy_food(fid),
                     lambda: c.delete_custom_food(fid)):
            with pytest.raises(ValueError):
                call()

    def test_copy_name_and_delete_flag(self):
        c = no_requests()
        with pytest.raises(ValueError):
            c.copy_food(5, name="  ")
        with pytest.raises(ValueError):
            c.delete_custom_food(5, delete_usages="yes")

    def test_advanced_info_alone_is_a_change(self):
        c, calls = make_client((0, 0, 0), soup())
        c._summary_after_save = lambda saved: saved
        c.edit_custom_recipe(5, advanced={"tags": ["Vegan"]})
        assert calls[-1][0] == "editFood"

    def test_name_is_trimmed(self):
        c, calls = make_client((0, 0, 0), soup())
        c._summary_after_save = lambda saved: saved
        saved = c.edit_custom_recipe(5, name="  Chili v2 ")
        assert cf.food_name(saved) == "Chili v2"
        assert calls[-1][0] == "editFood"

    def test_an_edit_keeps_what_it_does_not_change(self):
        stored = soup()
        stored["notes"] = "stir well"
        c, _ = make_client((0, 0, 0), stored)
        c._summary_after_save = lambda saved: saved
        saved = c.edit_custom_recipe(5, servings=4)
        assert saved["notes"] == "stir well"
        assert cf.items(saved["ingredients"]) == cf.items(stored["ingredients"])
        assert cf.serving_measure(saved)["weight"] == 4

    def test_reply_for_another_food_is_refused(self):
        c = CronometerClient.__new__(CronometerClient)
        c._rest = lambda *a, **k: MagicMock(json=lambda: {"id": 98, "foodType": "RECIPE"})
        with pytest.raises(ValueError, match="Asked for food 99.*food 98"):
            c._get_food_raw(99)

    def test_unreadable_usage_reply_saves_nothing(self):
        c, calls = make_client((0, 0, 0), soup())
        rpc = c._food_rpc
        c._food_rpc = lambda m, p: [] if m == "getFoodUsage" else rpc(m, p)
        with pytest.raises(RuntimeError, match="Could not read where food 5 is used"):
            c._save_food(soup(), None)
        assert [m for m, _ in calls] == []


class TestServerTools:
    def test_food_in_use_maps_to_needs_decision(self):
        client = MagicMock()
        client.edit_custom_recipe.side_effect = FoodInUseError(
            5, {"diary_servings": 2, "recipes": 0, "meals": 0, "retire_only": False})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.edit_recipe(5, name="x"))
        assert out["status"] == "needs_decision"
        assert out["usage"]["diary_servings"] == 2
        assert "update_logged_entries" in out["message"]

    def test_edit_result_names_the_replacement(self):
        client = MagicMock()
        client.edit_custom_recipe.return_value = {"food_source_id": 99, "name": "Soup"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.edit_recipe(5, name="x", update_logged_entries=False))
        assert (out["recipe_id"], out["replaced_recipe_id"], out["logged_entries_updated"]) == (99, 5, False)
        client.edit_custom_recipe.return_value = {"food_source_id": 5, "name": "Soup"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.edit_recipe(5, name="x"))
        assert (out["recipe_id"], out["logged_entries_updated"]) == (5, True)
        assert "replaced_recipe_id" not in out

    def test_delete_recipe_and_delete_custom_food_split_by_type(self):
        c = CronometerClient.__new__(CronometerClient)
        c.user_id = "42"
        food = recipe(5, 1, 1, 1)
        food["owner"] = 42
        c._get_food_raw = lambda fid: food
        with pytest.raises(ValueError, match="is a RECIPE, not a FOOD"):
            c.delete_custom_food(5, food_types=("FOOD",))
        food["food_type"] = g.enum(g.FOOD_TYPE, "FOOD")
        with pytest.raises(ValueError, match="is a FOOD, not a RECIPE or MEAL"):
            c.delete_custom_food(5, food_types=("RECIPE", "MEAL"))

    def test_edit_custom_food_reports_the_new_id(self):
        client = MagicMock()
        client.edit_custom_food.return_value = {"food_source_id": 99, "name": "Bar"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.edit_custom_food(5, name="Bar", update_logged_entries=False))
            assert (out["food_source_id"], out["replaced_food_source_id"],
                    out["logged_entries_updated"]) == (99, 5, False)
            client.edit_custom_food.return_value = {"food_source_id": 5, "name": "Bar"}
            out = json.loads(server.edit_custom_food(5, name="Bar"))
        assert out["logged_entries_updated"] and "replaced_food_source_id" not in out

    def test_list_custom_foods_lists_only_foods(self):
        client = MagicMock()
        client.list_custom_foods.return_value = [{"food_source_id": 1, "name": "A", "type": "FOOD"}]
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.list_custom_foods("a"))
        assert out["count"] == 1
        client.list_custom_foods.assert_called_once_with(("FOOD",), "a")

    @pytest.mark.parametrize("arg, types", [
        (None, ("RECIPE", "MEAL")), ("meal", ("MEAL",)), ("RECIPE", ("RECIPE",))])
    def test_list_recipes_lists_recipes_and_meals(self, arg, types):
        client = MagicMock()
        client.list_custom_foods.return_value = [{"food_source_id": 1, "name": "A", "type": "MEAL"}]
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.list_recipes(arg))
        assert out["recipes"] == client.list_custom_foods.return_value
        client.list_custom_foods.assert_called_once_with(types, None)

    def test_list_recipes_refuses_food(self):
        client = MagicMock()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.list_recipes("FOOD"))
        assert out["status"] == "error" and "RECIPE" in out["message"]
        client.list_custom_foods.assert_not_called()

    def test_client_list_filters_by_types(self):
        c = CronometerClient.__new__(CronometerClient)
        hits = [{"id": i, "name": n, "food_type": g.enum(g.FOOD_TYPE, t), "source": None}
                for i, n, t in ((1, "Soup", "RECIPE"), (2, "Lunch", "MEAL"), (3, "Bar", "FOOD"))]
        c._food_rpc = lambda *a: hits
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(cf, "items", lambda h: h)
            assert [f["food_source_id"] for f in c.list_custom_foods(("RECIPE", "MEAL"))] == [2, 1]
            assert [f["food_source_id"] for f in c.list_custom_foods("food")] == [3]
            assert [f["food_source_id"] for f in c.list_custom_foods()] == [3, 2, 1]

    def test_client_lists_newest_first(self):
        c = CronometerClient.__new__(CronometerClient)
        hits = [{"id": i, "name": "x", "food_type": g.enum(g.FOOD_TYPE, "FOOD"), "source": None}
                for i in (3, 9, 5)]
        c._food_rpc = lambda *a: hits
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(cf, "items", lambda h: h)
            assert [f["food_source_id"] for f in c.list_custom_foods()] == [9, 5, 3]

    def test_copy_custom_food_and_copy_recipe_split_by_type(self):
        c = CronometerClient.__new__(CronometerClient)
        c.user_id = "42"
        food = recipe(5, 1, 1, 1)
        c._get_food_raw = lambda fid: food
        with pytest.raises(ValueError, match="is a RECIPE, not a FOOD"):
            c.copy_food(5, food_types=("FOOD",))
        food["food_type"] = g.enum(g.FOOD_TYPE, "FOOD")
        with pytest.raises(ValueError, match="is a FOOD, not a RECIPE or MEAL"):
            c.copy_food(5, food_types=("RECIPE", "MEAL"))

    def test_copy_tools_pass_their_types(self):
        client = MagicMock()
        client.copy_food.return_value = {"food_source_id": 77, "name": "Soup (copy)"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "_get_client", lambda: client)
            out = json.loads(server.copy_recipe(5))
            assert out["recipe_id"] == 77
            client.copy_food.assert_called_with(5, None, ("RECIPE", "MEAL"))
            json.loads(server.copy_custom_food(6, "Bar 2"))
            client.copy_food.assert_called_with(6, "Bar 2", ("FOOD",))


class TestAdvancedInfo:
    def food(self):
        f = cf.new_recipe("Apple Pie", 123)
        f["tags"]["items"].append(g.GwtEnum(g.FOOD_TAG, 13))  # Keto: not editable
        return f

    def test_new_recipe_is_empty(self):
        s = cf.summarize_food(cf.new_recipe("X", 1), {}, 0)
        assert (s["category"], s["tags"], s["barcodes"], s["translations"]) == (None, [], [], [])

    def test_category_by_name_and_clear(self):
        f = self.food()
        cf.set_category(f, "meals, entrees, and sidedishes")
        assert f["unknown_3"] == 15 and cf.category_name(f) == "Meals, Entrees, and Sidedishes"
        cf.set_category(f, "Supplements")
        assert f["unknown_3"] == 24
        cf.set_category(f, "")
        assert f["unknown_3"] == 0 and cf.category_name(f) is None
        with pytest.raises(ValueError, match="unknown category"):
            cf.set_category(f, "Pies")

    def test_tags_replace_editable_keep_others(self):
        f = self.food()
        cf.set_tags(f, ["vegan", "Nuts", "Vegan"])
        assert cf.tag_names(f) == ["Vegan", "Nuts", "Keto"]
        cf.set_tags(f, [])
        assert cf.tag_names(f) == ["Keto"]
        with pytest.raises(ValueError, match="unknown tag"):
            cf.set_tags(f, ["Keto"])

    def test_barcodes(self):
        f = self.food()
        cf.set_barcodes(f, [" 0123456789012", "0123456789012", 89836195845])
        assert cf.barcodes(f) == ["0123456789012", "89836195845"]
        with pytest.raises(ValueError, match="digits"):
            cf.set_barcodes(f, ["12-34"])

    def test_translations_set_replace_remove(self):
        f = self.food()
        cf.set_translations(f, {"de": "Apfelkuchen", "fr": "Tarte aux pommes"})
        assert cf.translations(f) == [{"language": "de", "name": "Apfelkuchen"},
                                      {"language": "fr", "name": "Tarte aux pommes"}]
        de = cf.items(f["translations"])[1]
        de["id"] = 77
        cf.set_translations(f, {"de": "Apfeltorte", "fr": None})
        assert cf.translations(f) == [{"language": "de", "name": "Apfeltorte"}]
        assert cf.items(f["translations"])[1]["id"] == 77
        assert cf.food_name(f) == "Apple Pie"
        lang = cf.items(f["translations"])[1]["language"]
        assert lang["native_name"] == "Deutsch" and lang["flag_url"].endswith("/de.png")
        with pytest.raises(ValueError, match="name"):
            cf.set_translations(f, {"en": "Pie"})
        with pytest.raises(ValueError, match="unknown language"):
            cf.set_translations(f, {"nl": "Appeltaart"})

    def test_round_trip_through_codec(self):
        f = self.food()
        cf.set_advanced_info(f, barcodes=["5694230426041"], category="Sweets",
                             tags=["Vegetarian"], translations={"es": "Tarta de manzana"})
        back = g.decode_response(as_response(f))
        s = cf.summarize_food(back, {}, 0)
        assert s["category"] == "Sweets"
        assert s["tags"] == ["Vegetarian", "Keto"]
        assert s["barcodes"] == ["5694230426041"]
        assert s["translations"] == [{"language": "es", "name": "Tarta de manzana"}]

    def test_edit_custom_food_passes_advanced(self):
        c = CronometerClient.__new__(CronometerClient)
        c.user_id = "123"
        raw = cf.new_recipe("Bar", 123, "RECIPE")
        raw["food_type"] = g.enum(g.FOOD_TYPE, "FOOD")
        raw["id"] = 9
        c._get_food_raw = MagicMock(return_value=raw)
        c._save_food = MagicMock(side_effect=lambda food, upd: food)
        c._summary_after_save = lambda saved: cf.summarize_food(saved, {}, 0)
        out = c.edit_custom_food(9, advanced=dict(barcodes=None, category="Snacks",
                                                  tags=["Brand"], translations=None))
        assert out["category"] == "Snacks" and out["tags"] == ["Brand"]


class TestMeals:
    def test_new_meal_matches_web_create_meal(self):
        m = cf.new_recipe("Lunch", 5, "MEAL")
        assert cf.food_type(m) == "MEAL"
        assert [x["name"] for x in cf.measures(m)] == ["full recipe"]
        assert m["properties"]["entries"] == []
        assert m["label_type"].ordinal == 1  # web default: American 2016

    def test_meal_summary_has_no_recipe_only_fields(self):
        m = cf.new_recipe("Lunch", 5, "MEAL")
        s = cf.summarize_food(m, {}, 0)
        for k in ("servings", "cooked_weight_g", "original_weight_g", "nutrients_per_serving",
                  "notes", "category", "tags", "barcodes", "translations"):
            assert k not in s, k

    def test_create_meal_rejects_recipe_fields(self):
        c = CronometerClient.__new__(CronometerClient)
        with pytest.raises(ValueError, match="servings"):
            c.create_custom_recipe("M", [{"food_source_id": 1, "grams": 1}], servings=2, food_type="MEAL")
        with pytest.raises(ValueError, match="category"):
            c.create_custom_recipe("M", [{"food_source_id": 1, "grams": 1}], food_type="MEAL",
                            advanced=dict(category="Sweets"))

    def test_edit_meal_rejects_recipe_fields(self):
        c = CronometerClient.__new__(CronometerClient)
        raw = cf.new_recipe("M", 5, "MEAL")
        c._get_food_raw = MagicMock(return_value=raw)
        with pytest.raises(ValueError, match="cooked_weight_g"):
            c.edit_custom_recipe(1, cooked_weight_g=500)
        with pytest.raises(ValueError, match="notes"):
            c.edit_custom_recipe(1, notes="hi")


def test_encode_long_param():
    body = g.encode_request("H", "explodeRecipe", [(g.STRING, "n"), ("I", 7), ("J", "D80lp$")])
    assert body.endswith("|D80lp$|")
    assert g.encode_request("H", "m", [("J", 64)]).endswith("|BA|")
