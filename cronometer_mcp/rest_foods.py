"""Read foods over REST and turn them into GWT Food dicts.

In December 2026 Cronometer removed the getFood and getAllFood RPCs. The web
app now reads foods from ``GET /api/v3/food/{id}`` and
``GET /api/v3/food/batch?ids=1,2,3`` (header ``Accept-Food-Version: 1``) and
converts the JSON into its own Food model before showing or saving it. Edits
still go back over GWT-RPC (editFood) with the whole Food, so
``food_from_rest`` builds the same dict ``gwt_foods`` would have decoded from
getFood. It follows the web app's converter field for field (in the compiled
client: the FoodRequester JSON reader), including its defaults for things the
JSON leaves out.
"""

from __future__ import annotations

import re

from . import gwt_foods as g

FOOD_URL = "https://cronometer.com/api/v3/food/{food_id}"
FOOD_BATCH_URL = "https://cronometer.com/api/v3/food/batch"
HEADERS = {"Accept-Food-Version": "1"}

# Enum names as the JSON spells them, in GWT ordinal order.
MEASURE_TYPES = ["Weight", "Volume", "Atomic", "Recipe"]
NUTRIENT_TYPES = ["PRIMARY", "ALTERNATIVE", "CALCULATED", "MANUAL_ENTRY", "FORMULATION"]
LABEL_TYPES = ["AMERICAN", "AMERICAN_2016", "EU", "AUSTRALIA_NZ", "CANADIAN"]

# Food categories by id (1-based). The JSON names them by their enum constant,
# the label in capitals with "_" for spaces and punctuation.
CATEGORIES = [
    "Baby Foods", "Baked Products", "Beef Products", "Beverages",
    "Breakfast Cereals", "Cereal Grains and Pasta", "Dairy and Egg Products",
    "Ethnic Foods", "Fast Foods", "Fats and Oils",
    "Finfish and Shellfish Products", "Fruits and Fruit Juices",
    "Lamb, Veal, and Game Products", "Legumes and Legume Products",
    "Meals, Entrees, and Sidedishes", "Nut and Seed Products", "Pork Products",
    "Poultry Products", "Restaurant Foods", "Sausages and Luncheon Meats",
    "Snacks", "Soups, Sauces, and Gravies", "Spices and Herbs", "Supplements",
    "Sweets", "Vegetables and Vegetable Products",
]

# The web app's languages: code -> (name, native name, flag).
LANGUAGES = {
    "en": ("English", "English", "us"),
    "fr": ("French", "Fran\u00e7ais", "fr"),
    "es": ("Spanish", "Espa\u00f1ol", "es"),
    "de": ("German", "Deutsch", "de"),
    "it": ("Italian", "Italiano", "it"),
    "pl": ("Polish", "J\u0119zyk Polski", "pl"),
    "pt": ("Portuguese", "Portugu\u00eas", "pt"),
}


def _language(code: str) -> dict:
    name, native, flag = LANGUAGES[code]
    return {"$class": g.LANGUAGE, "code": code, "name": name,
            "flag_url": f"https://cdn1.cronometer.com/media/flags/{flag}.png",
            "native_name": native}


def _category_id(name: str | None) -> int:
    """JSON category enum name ("NUT_AND_SEED_PRODUCTS") -> Food category id."""
    if not name:
        return 0
    for i, label in enumerate(CATEGORIES, 1):
        if re.sub(r"[^A-Z]+", "_", label.upper()) == name:
            return i
    raise ValueError(f"unknown food category {name!r}")


def _enum(sig: str, names: list[str], name: str) -> g.GwtEnum:
    try:
        return g.GwtEnum(sig, names.index(name))
    except ValueError:
        raise ValueError(f"unknown {sig.rsplit('.', 1)[-1]} {name!r}") from None


def _measure(m: dict, food_id: int) -> dict:
    mtype = m["type"]
    weight = m["value"]
    if mtype == "Recipe" and weight <= 0:
        weight = 1.0
    entries = []
    for t in m.get("translations") or []:
        loc = {"$class": g.LOCALIZATION, "value": t["locale"]}
        entries.append((loc, {"$class": g.MEASURE_TRANSLATION, "language": loc,
                              "unknown_1": m["id"],
                              "id": g.long_to_gwt(int(t["translationId"])),
                              "name": t["name"]}))
    return {
        "$class": g.DERIVED_MEASURE if m.get("derived") else g.MEASURE,
        "quantity": float(m["amount"]),
        "unknown_1": bool(m.get("derivable")),
        "food_id": food_id,
        "unknown_3": bool(m.get("hidden")),
        "id": m["id"],
        "unknown_5": None if m.get("ml") is None else float(m["ml"]),
        "name": m["name"],
        "translations": {"$class": g.HASH_MAP, "entries": entries},
        "measure_type": _enum(g.MEASURE_TYPE, MEASURE_TYPES, mtype),
        "weight": float(weight),
    }


def _ingredient(i: dict) -> dict:
    return {
        "$class": g.INGREDIENT,
        "amount": float(i["value"]),
        "food_id": i["foodId"],
        "id": g.long_to_gwt(int(i["id"])),
        "measure_id": i["measureId"],
        "unknown_4": i.get("translationId") or 0,
    }


def food_from_rest(j: dict) -> dict:
    """A REST food (Accept-Food-Version 1) as a GWT Food dict."""
    if j.get("foodType"):
        ftype = j["foodType"]
    elif j.get("meal"):
        ftype = "MEAL"
    elif j.get("ingredients") is not None:
        ftype = "RECIPE"
    else:
        ftype = "FOOD"
    if ftype not in ("FOOD", "RECIPE", "MEAL"):
        raise ValueError(f"food {j.get('id')} is a {ftype}; only foods, recipes "
                         "and meals are supported")
    fid = j["id"]

    ingredients = None
    if j.get("ingredients") is not None:
        ingredients = [_ingredient(i) for i in j["ingredients"]]
    elif ftype != "FOOD":
        ingredients = []

    translations = []
    for t in j.get("translations") or []:
        if t.get("languageCode") in LANGUAGES:
            translations.append({"$class": g.TRANSLATION,
                                 "language": _language(t["languageCode"]),
                                 "name": t["name"], "id": t["translationId"]})
    if not translations:
        translations.append({"$class": g.TRANSLATION, "language": _language("en"),
                             "name": (j.get("name") or "").strip(), "id": 0})

    tags = None
    if j.get("foodTags"):
        tags = {"$class": g.HASH_SET,
                "items": [g.enum(g.FOOD_TAG, t) for t in j["foodTags"]]}

    nutrients = [
        (n["id"], {"$class": g.NUTRIENT, "amount": float(n["amount"]),
                   "nutrient_id": n["id"],
                   "nutrient_type": _enum(g.NUTRIENT_TYPE, NUTRIENT_TYPES, n["type"])})
        for n in j.get("nutrients") or []
    ]

    measures = [_measure(m, fid) for m in j.get("measures") or []]
    default = j.get("defaultMeasureId") or 0
    if not any(m["id"] == default for m in measures):
        default = 0

    props = [(k, str(v)) for k, v in (j.get("properties") or {}).items() if v is not None]

    return {
        "$class": g.FOOD,
        "unknown_0": int(j.get("alternateId") or 0),
        "unknown_1": False,
        "barcodes": None if j.get("barcodes") is None else
                    {"$class": g.ARRAY_LIST, "items": list(j["barcodes"])},
        "unknown_3": _category_id(j.get("category")),
        "notes": j.get("comments") or "",
        "unknown_5": int(j.get("duplicateOf") or 0),
        "id": fid,
        "ingredients": None if ingredients is None else
                       {"$class": g.ARRAY_LIST, "items": ingredients},
        "label_type": _enum(g.NUTRITION_LABEL_TYPE, LABEL_TYPES, j["labelType"]),
        "version": g.long_to_gwt(int(j.get("lastModified") or 0)),
        "measures": {"$class": g.FOOD_MEASURES, "default_measure_id": default,
                     "measures": {"$class": g.ARRAY_LIST, "items": measures}},
        "nutrients": {"$class": g.NUTRIENT_MAP,
                      "filter": g.GwtEnum(g.NUTRIENT_FILTER, 0),
                      "values": {"$class": g.HASH_MAP, "entries": nutrients}},
        "properties": {"$class": g.HASH_MAP, "entries": props},
        "unknown_13": bool(j.get("retired")),
        "source": j.get("sourceReference"),
        "tags": tags,
        "translations": {"$class": g.ARRAY_LIST, "items": translations},
        "food_type": g.enum(g.FOOD_TYPE, ftype),
        "owner": j.get("owner") or 0,
    }
