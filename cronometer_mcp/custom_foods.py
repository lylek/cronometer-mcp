"""Custom foods, recipes and meals on top of the gwt_foods codec.

How Cronometer stores these (verified against the live web app and every
recipe in a real account):

- Recipes and meals are the same ``Food`` object, ``food_type`` RECIPE or MEAL.
  Meals are just recipes that the diary can "explode" back into parts.
- A measure is either gram-based or recipe-relative (``measure_type`` 3).
  A gram-based measure's ``weight`` is the grams in ``quantity`` of the unit
  (``2 Tbsp`` -> 30 g). A recipe-relative one's ``weight`` is how many of the
  unit make the whole recipe (``g`` holds the total weight, ``Serving`` the
  servings, ``full recipe`` is 1).
- Plain foods, and older or "advanced serving size" recipes, use gram-based
  measures and store nutrients per 100 g. Recipes made by the current editor
  use recipe-relative measures and store nutrients for the whole recipe.
- An ingredient's ``amount`` is a count of its ``measure_id`` unit when that
  measure is recipe-relative (1.0 "Serving" is one serving), and grams
  otherwise, whatever unit ``measure_id`` displays (51.0 with "cup" is 51 g).
- Measure types 1 and 2 are label servings with no known weight, stored with
  a stand-in weight (usually 100 "grams") so nutrients scale. Totals
  still work; the server leaves these out of a recipe's weight, and so do we.
- The server recomputes a recipe's nutrients and total weight from its
  ingredients on save, so callers only send ingredients. A ``cooked_weight``
  property (the web app's Cooked Recipe Weight) replaces the ingredient total
  as the recipe's weight, e.g. for moisture lost in cooking. The server applies
  it on save and falls back to the ingredient total when it is removed.
"""

from __future__ import annotations

import copy
import math

from . import gwt_foods as g

RECIPE_TYPES = ("RECIPE", "MEAL")
RECIPE_RELATIVE = 3  # Measure$Type ordinals
UNWEIGHED = (1, 2)  # label servings with no known weight; their weight is a stand-in

# Cronometer nutrient ids follow USDA SR numbering; these are the ones worth
# naming in summaries. Everything is still available by id.
NUTRIENT_NAMES = {
    208: "energy_kcal",
    203: "protein_g",
    204: "fat_g",
    205: "carbs_g",
    291: "fiber_g",
    269: "sugars_g",
    606: "saturated_fat_g",
    605: "trans_fat_g",
    645: "monounsaturated_fat_g",
    646: "polyunsaturated_fat_g",
    601: "cholesterol_mg",
    307: "sodium_mg",
    306: "potassium_mg",
    301: "calcium_mg",
    303: "iron_mg",
    304: "magnesium_mg",
    305: "phosphorus_mg",
    309: "zinc_mg",
    401: "vitamin_c_mg",
    255: "water_g",
    262: "caffeine_mg",
    221: "alcohol_g",
}
NUTRIENT_IDS = {name: nid for nid, name in NUTRIENT_NAMES.items()}

_ENGLISH = {
    "$class": g.LANGUAGE,
    "code": "en",
    "name": "English",
    "flag_url": "https://cdn1.cronometer.com/media/flags/us.png",
    "native_name": "English",
}


def items(coll) -> list:
    return coll["items"] if coll else []


def food_type(food: dict) -> str:
    return food["food_type"].name if food.get("food_type") else "FOOD"


def is_recipe(food: dict) -> bool:
    return food_type(food) in RECIPE_TYPES


def food_name(food: dict) -> str:
    trans = items(food.get("translations"))
    for t in trans:
        if t["language"] and t["language"].get("code") == "en":
            return t["name"]
    return trans[0]["name"] if trans else ""


def is_retired(food: dict) -> bool:
    """Retired: an edit was saved as a new food, and past entries keep this
    one (REST's "retired" flag, which the codec calls unknown_13)."""
    return bool(food.get("unknown_13"))


def check_positive(value, what: str) -> float:
    """A positive, finite number (not a bool or a string)."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{what} must be a positive number, not {value!r}")
    return float(value)


def check_id(value, what: str) -> int:
    """A food id: a positive whole number (not a bool or a string)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} must be a positive whole number, not {value!r}")
    return value


def check_name(name) -> str:
    """A food name with the surrounding spaces taken off; never empty."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"name must be non-empty text, not {name!r}")
    return name.strip()


def check_ingredient_specs(specs) -> None:
    """Refuse a malformed ingredient list before any request is made.

    build_ingredient checks the rest once the ingredient foods are read.
    """
    if not isinstance(specs, list) or not specs:
        raise ValueError("a recipe needs at least one ingredient")
    for n, spec in enumerate(specs, 1):
        if not isinstance(spec, dict):
            raise ValueError(f"ingredient {n} must be an object with food_source_id "
                             f"and grams or quantity, not {spec!r}")
        if "food_source_id" not in spec:
            raise ValueError(f"ingredient {n} has no food_source_id")
        check_id(spec["food_source_id"], f"ingredient {n}'s food_source_id")
        for key in ("grams", "quantity"):
            if spec.get(key) is not None:
                check_positive(spec[key], f"ingredient {n}'s {key}")


def saved_content(food: dict) -> tuple:
    """What a save must keep, to tell a new copy from some other food:
    ingredients in order, and the measures we set (the server adds "g" and
    derived measures itself, so those are left out)."""
    ings = tuple((i["food_id"], round(float(i["amount"]), 6), i["measure_id"])
                 for i in items(food.get("ingredients")))
    ms = sorted((m["name"], round(float(m["quantity"]), 6), round(float(m["weight"]), 6))
                for m in measures(food)
                if m["name"] != "g" and m.get("$class") != g.DERIVED_MEASURE)
    return ings, tuple(ms)


def set_food_name(food: dict, name: str) -> None:
    trans = items(food.get("translations"))
    for t in trans:
        if t["language"] and t["language"].get("code") == "en":
            t["name"] = name
            return
    if trans:
        trans[0]["name"] = name
        return
    food["translations"] = {"$class": g.ARRAY_LIST, "items": [
        {"$class": g.TRANSLATION, "language": copy.deepcopy(_ENGLISH), "name": name, "id": 0},
    ]}



# ── Advanced Info: category, tags, barcodes, translations ───────────────

# Food.unknown_3 holds the category id (0 = none), as in the web app's list.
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

# The tags the web app's food editor offers (FoodTag ordinals 0-8). Other
# FoodTag values exist but only Cronometer sets them; they are kept as is.
EDITABLE_TAGS = ["Whole", "Brand", "Restaurant", "Supplement", "Seafood",
                 "Vegetarian", "Vegan", "Dairy", "Nuts"]

# The languages the web app offers for translations.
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


def category_name(food: dict) -> str | None:
    cid = food.get("unknown_3") or 0
    return CATEGORIES[cid - 1] if 1 <= cid <= len(CATEGORIES) else None


def set_category(food: dict, category: str | int | None) -> None:
    """Set the category by name (case-insensitive) or id; "" / 0 / None clears it."""
    if category in (None, "", 0):
        food["unknown_3"] = 0
        return
    if isinstance(category, int):
        if not 1 <= category <= len(CATEGORIES):
            raise ValueError(f"category id must be 1-{len(CATEGORIES)}")
        food["unknown_3"] = category
        return
    want = str(category).strip().lower()
    for i, name in enumerate(CATEGORIES, 1):
        if name.lower() == want:
            food["unknown_3"] = i
            return
    raise ValueError(f"unknown category {category!r}; choose one of: {', '.join(CATEGORIES)}")


def tag_names(food: dict) -> list[str]:
    return sorted((t.name or str(t.ordinal) for t in items(food.get("tags"))),
                  key=lambda n: (n not in EDITABLE_TAGS,
                                 EDITABLE_TAGS.index(n) if n in EDITABLE_TAGS else 0, n))


def set_tags(food: dict, tags: list[str]) -> None:
    """Replace the editable tags; tags only Cronometer sets are kept."""
    lookup = {t.lower(): t for t in EDITABLE_TAGS}
    chosen = []
    for t in tags:
        name = lookup.get(str(t).strip().lower())
        if name is None:
            raise ValueError(f"unknown tag {t!r}; choose from: {', '.join(EDITABLE_TAGS)}")
        if name not in chosen:
            chosen.append(name)
    kept = [t for t in items(food.get("tags"))
            if t.ordinal >= len(EDITABLE_TAGS)]
    food["tags"] = {"$class": g.HASH_SET, "items": kept + [
        g.GwtEnum(g.FOOD_TAG, EDITABLE_TAGS.index(n)) for n in chosen]}


def barcodes(food: dict) -> list[str]:
    return [str(b) for b in items(food.get("barcodes"))]


def set_barcodes(food: dict, codes: list[str]) -> None:
    clean = []
    for c in codes:
        c = str(c).strip()
        if not c.isdigit():
            raise ValueError(f"barcode {c!r} must be digits only (UPC/EAN)")
        if c not in clean:
            clean.append(c)
    food["barcodes"] = {"$class": g.ARRAY_LIST, "items": clean}


def _primary_translation(trans: list[dict]) -> dict | None:
    for t in trans:
        if t["language"] and t["language"].get("code") == "en":
            return t
    return trans[0] if trans else None


def translations(food: dict) -> list[dict]:
    """Names in other languages: every translation except the one used as the name."""
    trans = items(food.get("translations"))
    primary = _primary_translation(trans)
    return [{"language": (t["language"] or {}).get("code"), "name": t["name"]}
            for t in trans if t is not primary]


def set_translations(food: dict, names: dict[str, str | None]) -> None:
    """Set or remove names by language code, e.g. {"de": "Apfel", "fr": None}.

    English is the food's name (set it with ``name``). Setting a language
    replaces every extra name in it; None or "" removes them.
    """
    trans = items(food.get("translations"))
    primary = _primary_translation(trans)
    for code, name in names.items():
        code = str(code).strip().lower()
        if code not in LANGUAGES:
            raise ValueError(f"unknown language {code!r}; choose from: {', '.join(LANGUAGES)}")
        if code == "en":
            raise ValueError("the English name is the food's name; set it with name")
        rest = [t for t in trans if t is primary or (t["language"] or {}).get("code") != code]
        if name:
            old = next((t for t in trans if t is not primary
                        and (t["language"] or {}).get("code") == code), None)
            rest.append({"$class": g.TRANSLATION, "language": _language(code),
                         "name": str(name), "id": old["id"] if old else 0})
        trans = rest
    food["translations"] = {"$class": g.ARRAY_LIST, "items": trans}


def set_advanced_info(food: dict, *, barcodes: list[str] | None = None,
                      category: str | int | None = None,
                      tags: list[str] | None = None,
                      translations: dict[str, str | None] | None = None) -> None:
    """Apply the Advanced Info fields that are not None (category "" clears)."""
    if barcodes is not None:
        set_barcodes(food, barcodes)
    if category is not None:
        set_category(food, category)
    if tags is not None:
        set_tags(food, tags)
    if translations is not None:
        set_translations(food, translations)

def measures(food: dict) -> list[dict]:
    return items(food["measures"]["measures"]) if food.get("measures") else []


def find_measure(food: dict, name: str) -> dict | None:
    for m in measures(food):
        if m["name"] == name:
            return m
    return None


def is_unweighed(m: dict | None) -> bool:
    return bool(m and m.get("measure_type")) and m["measure_type"].ordinal in UNWEIGHED


def is_relative(m: dict) -> bool:
    return bool(m.get("measure_type")) and m["measure_type"].ordinal == RECIPE_RELATIVE


def whole_recipe_basis(food: dict) -> bool:
    """True if nutrients are stored for the whole recipe, not per 100 g."""
    return any(is_relative(m) for m in measures(food))


def nutrient_values(food: dict) -> dict[int, float]:
    nm = food.get("nutrients")
    if not nm or not nm.get("values"):
        return {}
    return {k: v["amount"] for k, v in nm["values"]["entries"] if v is not None}


def total_weight_g(food: dict) -> float | None:
    """A recipe's total (or cooked) weight; None for plain foods."""
    if not is_recipe(food):
        return None
    if whole_recipe_basis(food):
        m = find_measure(food, "g")
        return m["weight"] if m and is_relative(m) else None
    m = find_measure(food, "full recipe")
    return m["weight"] / m["quantity"] if m and m["quantity"] else None


def cooked_weight_g(food: dict) -> float | None:
    props = food.get("properties")
    for k, v in (props["entries"] if props else []):
        if k == "cooked_weight":
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def set_cooked_weight(food: dict, grams: float | None) -> None:
    """Set the Cooked Recipe Weight, or clear it with None."""
    if grams is not None and grams <= 0:
        raise ValueError("cooked weight must be positive")
    if food.get("properties") is None:
        food["properties"] = {"$class": g.HASH_MAP, "entries": []}
    entries = [(k, v) for k, v in food["properties"]["entries"] if k != "cooked_weight"]
    if grams is not None:
        entries.insert(0, ("cooked_weight", f"{float(grams):g}"))
    food["properties"]["entries"] = entries


def grams_per_unit(food: dict, m: dict) -> float | None:
    if is_relative(m):
        # A recipe-relative measure is a share of the recipe: "weight" of them
        # make the whole recipe, and an amount counts them. "quantity" (the
        # web app's "#") is only part of the label: 0.25 "cup" with 6 per
        # recipe is six 1/4 cups, and an amount of 4 is four 1/4 cups.
        total = total_weight_g(food)
        return total / m["weight"] if total and m["weight"] else None
    return m["weight"] / m["quantity"] if m["quantity"] else None


def measure_label(m: dict | None) -> str | None:
    """A measure's name with its "#" when that isn't 1, e.g. "0.25 cup"."""
    if m is None:
        return None
    if is_relative(m) and m["quantity"] not in (None, 1.0):
        return f"{m['quantity']:g} {m['name']}"
    return m["name"]


def recipe_fraction_per_gram(food: dict) -> float | None:
    """Multiplier from grams eaten to the stored nutrient values."""
    if whole_recipe_basis(food):
        total = total_weight_g(food)
        return 1.0 / total if total else None
    return 0.01


RECIPE_ONLY = ("g", "full recipe")  # measures every recipe has; not serving sizes


def serving_mode(food: dict) -> str:
    """The recipe editor's Serving Sizes mode.

    Serving Based recipes store recipe-relative measures and nutrients for the
    whole recipe; Weight Based (and older) recipes store gram measures and
    nutrients per 100 g.
    """
    return "serving_based" if whole_recipe_basis(food) else "weight_based"


def _serving_size_measures(food: dict) -> list[dict]:
    relative = whole_recipe_basis(food)
    return [m for m in measures(food)
            if m["name"] not in RECIPE_ONLY and is_relative(m) == relative]


def serving_measure(food: dict) -> dict | None:
    """The recipe's serving size if it has exactly one, else None.

    The author names it ("serving", "Sandwich", "2 Tbsp", ...), so it is found
    by role, not by name: a serving size is any measure besides "g" and "full
    recipe". With Advanced Serving Sizes there can be several, names can repeat,
    and there is no single serving; serving_sizes lists them all.
    """
    sizes = _serving_size_measures(food)
    return sizes[0] if len(sizes) == 1 else None


def _serving_size_grams(food: dict, m: dict) -> float | None:
    """Grams in one serving of this size ("#" of the named unit)."""
    if is_relative(m):
        return grams_per_unit(food, m)
    return None if is_unweighed(m) else m["weight"]


def serving_sizes(food: dict) -> list[dict]:
    """A recipe's serving sizes as the recipe editor shows them, plus the column
    the other mode would show.

    Each has "#" and a name ("2" "Tbsp"). Serving Based recipes store
    servings per recipe (0.25 "cup", 6 per recipe: six 1/4 cups); Weight Based
    ones store grams per serving. Label units with no known weight have
    neither grams nor a count.
    """
    total = total_weight_g(food)
    out = []
    for m in _serving_size_measures(food):
        grams = _serving_size_grams(food, m)
        if is_relative(m):
            per_recipe = m["weight"] or None
        else:
            per_recipe = total / grams if total and grams else None
        out.append({
            "measure_id": m["id"],
            "number": m["quantity"],
            "name": m["name"],
            "servings_per_recipe": round(per_recipe, 3) if per_recipe else None,
            "grams": round(grams, 3) if grams else None,
        })
    return out


def servings(food: dict) -> float | None:
    """Servings per recipe when there is exactly one serving size, 1 when there
    is none, and None when there are several (see serving_sizes)."""
    sizes = serving_sizes(food)
    if not sizes:
        return 1.0
    return sizes[0]["servings_per_recipe"] if len(sizes) == 1 else None

def summarize_nutrients(values: dict[int, float], scale: float = 1.0,
                        all_nutrients: bool = False) -> dict:
    if all_nutrients:
        return {NUTRIENT_NAMES.get(k, str(k)): round(v * scale, 4) for k, v in sorted(values.items())}
    return {name: round(values[nid] * scale, 3) for nid, name in NUTRIENT_NAMES.items()
            if nid in values}


def describe_measures(food: dict) -> list[dict]:
    out = []
    for m in measures(food):
        gpu = None if is_unweighed(m) else grams_per_unit(food, m)
        out.append({
            "measure_id": m["id"],
            "name": m["name"],
            "grams": round(gpu, 3) if gpu is not None else None,
        })
    return out


def ingredient_measure(ing: dict, child: dict) -> dict | None:
    return next((m for m in measures(child) if m["id"] == ing["measure_id"]), None)


def ingredient_grams(ing: dict, child: dict) -> float | None:
    m = ingredient_measure(ing, child)
    if m is not None and is_relative(m):
        gpu = grams_per_unit(child, m)
        return ing["amount"] * gpu if gpu is not None else None
    return ing["amount"]


def ingredient_contribution(ing: dict, child: dict | None) -> tuple[float | None, float | None, str | None, float | None]:
    """(grams, kcal, measure name, quantity in that measure) for an ingredient."""
    if child is None:
        return None, None, None, None
    m = ingredient_measure(ing, child)
    grams = ingredient_grams(ing, child)
    if m is not None and is_relative(m):
        qty = ing["amount"]
    else:
        gpu = grams_per_unit(child, m) if m else None
        qty = grams / gpu if gpu else None
    per_gram = recipe_fraction_per_gram(child)
    kcal = nutrient_values(child).get(208)
    contrib = kcal * grams * per_gram if None not in (kcal, grams, per_gram) else None
    if is_unweighed(m):
        grams = None  # stand-in weight, not real grams
    return grams, contrib, measure_label(m), qty


def summarize_food(food: dict, children: dict[int, dict], depth: int,
                   all_nutrients: bool = False) -> dict:
    """Readable view of a food/recipe/meal. ``children`` maps id -> Food."""
    ftype = food_type(food)
    values = nutrient_values(food)
    out = {
        "food_source_id": food["id"],
        "name": food_name(food),
        "type": ftype,
        "source": food.get("source"),
        "notes": food.get("notes") or "",
    }
    if ftype in RECIPE_TYPES:
        total = total_weight_g(food)
        n = servings(food)
        whole = 1.0 if whole_recipe_basis(food) else (total / 100.0 if total else None)
        rows = [summarize_ingredient(ing, children, 0, False) for ing in items(food.get("ingredients"))]
        known = [r["grams"] for r in rows if r["name"] is not None]
        out["servings"] = n
        if ftype == "RECIPE":
            props = food.get("properties")
            flag = dict(props["entries"] if props else []).get("advancedServingSize")
            out["serving_mode"] = serving_mode(food)
            out["advanced_serving_sizes"] = {"true": True, "false": False}.get(flag)
            out["serving_sizes"] = serving_sizes(food)
        out["total_weight_g"] = total
        out["cooked_weight_g"] = cooked_weight_g(food)
        # Sum of weighed ingredients, as the server computes it; label servings
        # with no known weight are left out. None if an ingredient is missing.
        out["original_weight_g"] = (
            round(sum(x for x in known if x is not None), 3)
            if rows and len(known) == len(rows) else None
        )
        if whole is not None:
            out["nutrients_whole_recipe"] = summarize_nutrients(values, whole, all_nutrients)
            if n:
                out["nutrients_per_serving"] = summarize_nutrients(values, whole / n, all_nutrients)
        if not whole_recipe_basis(food):
            out["nutrients_per_100g"] = summarize_nutrients(values, 1.0, all_nutrients)
    else:
        out["nutrients_per_100g"] = summarize_nutrients(values, 1.0, all_nutrients)
    if ftype == "MEAL":
        # The web app's meal editor has only a name and items: no servings,
        # cooked weight, notes or Advanced Info.
        for k in ("servings", "cooked_weight_g", "original_weight_g", "nutrients_per_serving"):
            out.pop(k, None)
        if "nutrients_whole_recipe" in out:
            out["nutrients_whole_meal"] = out.pop("nutrients_whole_recipe")
        if not out["notes"]:
            out.pop("notes")
    out["measures"] = describe_measures(food)
    if ftype != "MEAL":
        out["category"] = category_name(food)
        out["tags"] = tag_names(food)
        out["barcodes"] = barcodes(food)
        out["translations"] = translations(food)
    if ftype in RECIPE_TYPES or items(food.get("ingredients")):
        out["ingredients"] = [
            summarize_ingredient(ing, children, depth, all_nutrients)
            for ing in items(food.get("ingredients"))
        ]
    return out


def summarize_ingredient(ing: dict, children: dict[int, dict], depth: int,
                         all_nutrients: bool) -> dict:
    child = children.get(ing["food_id"])
    grams, kcal, mname, qty = ingredient_contribution(ing, child)
    row = {
        "ingredient_id": ing["id"],
        "food_source_id": ing["food_id"],
        "name": food_name(child) if child else None,
        "type": food_type(child) if child else None,
        "quantity": round(qty, 4) if qty is not None else None,
        "measure": mname,
        "measure_id": ing["measure_id"],
        "grams": round(grams, 3) if grams is not None else None,
        "energy_kcal": round(kcal, 2) if kcal is not None else None,
    }
    if child and is_recipe(child) and depth > 0:
        row["recipe"] = summarize_food(child, children, depth - 1, all_nutrients)
    return row


SPEC_KEYS = ("food_source_id", "ingredient_id", "grams", "quantity", "measure_id")
# Shown by get_food_info for each ingredient; accepted back but never used.
DISPLAY_KEYS = ("name", "type", "measure", "energy_kcal", "recipe")


def build_ingredient(spec: dict, child: dict, existing: dict | None = None) -> dict:
    """Turn a caller's ingredient spec into an Ingredient for ``child``.

    spec keys: ``food_source_id``; then ``grams``, or ``quantity`` with an
    optional ``measure_id`` (a serving size, as get_food_details or
    get_food_info lists them). Without a measure_id, plain foods use grams
    and recipes use "full recipe". Cronometer itself stores only the id.

    An ingredient row as get_food_info shows it can be passed back as is:
    its display-only keys are ignored, except that ``measure`` (the
    serving size's name) must match ``measure_id``; and ``quantity`` and
    ``grams`` must agree (then quantity is used). Any other key is
    refused rather than ignored.
    """
    name = food_name(child)
    unknown = sorted(set(spec) - set(SPEC_KEYS) - set(DISPLAY_KEYS))
    if unknown:
        raise ValueError(f"ingredient {name!r}: unknown key(s) {', '.join(unknown)}; "
                         f"use {', '.join(SPEC_KEYS)}")
    grams = spec.get("grams")
    quantity = spec.get("quantity")
    recipe = is_recipe(child)
    if grams is None and quantity is None:
        raise ValueError(f"ingredient {name!r}: give grams or quantity")

    def options() -> str:
        return ", ".join(f"{x['id']} ({measure_label(x)})" for x in measures(child))

    mid = spec.get("measure_id")
    m = None
    if mid not in (None, 0, "0", ""):
        m = next((x for x in measures(child) if str(x["id"]) == str(mid).strip()), None)
        if m is None:
            raise ValueError(f"ingredient {name!r} has no measure_id {mid!r}; its measure_ids: {options()}")
    label = spec.get("measure")
    if label is not None:
        if m is None:
            raise ValueError(f"ingredient {name!r}: choose the serving size by measure_id, not by "
                             f"name ({label!r}); its measure_ids: {options()}")
        names = {(m["name"] or "").strip().lower(), (measure_label(m) or "").strip().lower()}
        if str(label).strip().lower() not in names:
            raise ValueError(f"ingredient {name!r}: measure {label!r} is not measure_id {mid} "
                             f"({measure_label(m)}); give only measure_id")
    if m is None:
        default = "g" if (grams is not None and quantity is None) or not recipe else "full recipe"
        m = find_measure(child, default) or find_measure(child, "full recipe")
        if m is None:
            m = next((x for x in measures(child) if x["id"] == child["measures"]["default_measure_id"]), None)
        if m is None and measures(child):
            m = measures(child)[0]

    if grams is not None and quantity is not None:
        # Both given, as get_food_info shows a row: use quantity, if they agree.
        gpu = grams_per_unit(child, m) if m else None
        implied = float(quantity) * gpu if gpu else None
        if implied is None or abs(implied - float(grams)) > max(0.01, 0.002 * implied):
            raise ValueError(
                f"ingredient {name!r}: quantity {quantity} {measure_label(m) or ''} is "
                f"{'an unknown weight' if implied is None else f'{implied:g} g'}, but grams "
                f"is {grams}; give only the one you mean")
        grams = None

    if m is not None and is_relative(m):
        # Recipe-relative measures store a count of the unit.
        if grams is not None:
            gpu = grams_per_unit(child, m)
            if not gpu:
                raise ValueError(f"recipe {name!r} has no total weight; use quantity")
            amount = float(grams) / gpu
        else:
            amount = float(quantity)
    elif grams is not None:
        if is_unweighed(m):
            raise ValueError(f"{name!r} has no gram weight (its serving sizes are "
                             "label units); give quantity and measure instead")
        amount = float(grams)
    else:
        gpu = grams_per_unit(child, m) if m else None
        if not gpu:
            raise ValueError(f"ingredient {name!r}: measure has no weight; use grams")
        amount = float(quantity) * gpu

    ing = copy.deepcopy(existing) if existing else {
        "$class": g.INGREDIENT, "id": "A", "unknown_4": 0,
    }
    ing.update({"amount": amount, "food_id": child["id"], "measure_id": m["id"] if m else 0})
    return ing


def reorder_ingredients(rows: list[dict], order: list) -> list[dict]:
    """The ingredient rows in a new order. ``order`` names every row once, by
    ingredient_id (a string) or 1-based position (an int)."""
    by_id = {r["id"]: r for r in rows}
    picked = []
    for key in order:
        if isinstance(key, bool):
            raise ValueError(f"bad ingredient {key!r}")
        if isinstance(key, int) or (isinstance(key, str) and key.isdigit()
                                    and key not in by_id):
            pos = int(key)
            if not 1 <= pos <= len(rows):
                raise ValueError(f"no ingredient at position {pos}; the recipe has {len(rows)}")
            picked.append(rows[pos - 1])
        elif key in by_id:
            picked.append(by_id[key])
        else:
            raise ValueError(f"no ingredient with ingredient_id {key!r}")
    ids = [r["id"] for r in picked]
    if len(set(ids)) != len(ids):
        raise ValueError("an ingredient is listed twice")
    if len(picked) != len(rows):
        raise ValueError(f"list all {len(rows)} ingredients in their new order "
                         f"(got {len(picked)})")
    return picked


def recipe_measure(name: str, weight: float) -> dict:
    return {
        "$class": g.MEASURE, "quantity": 1.0, "unknown_1": False, "food_id": 0,
        "unknown_3": False, "id": 0, "unknown_5": None, "name": name,
        "translations": {"$class": g.HASH_MAP, "entries": []},
        "measure_type": g.GwtEnum(g.MEASURE_TYPE, 3), "weight": float(weight),
    }


def food_measure(name: str, quantity: float, grams: float, food_id: int) -> dict:
    return {
        "$class": g.MEASURE, "quantity": float(quantity), "unknown_1": False,
        "food_id": food_id, "unknown_3": False, "id": 0, "unknown_5": None,
        "name": name, "translations": {"$class": g.HASH_MAP, "entries": []},
        "measure_type": g.GwtEnum(g.MEASURE_TYPE, 0), "weight": float(grams),
    }


def new_recipe(name: str, owner: int, ftype: str = "RECIPE", servings: float = 1.0,
               notes: str = "") -> dict:
    """A blank recipe or meal shaped like the web app's "Create Recipe" /
    "Create Meal" save. A meal has only the "full recipe" measure and no
    recipe settings; the server adds the "g" measure for both."""
    if ftype == "MEAL":
        food = new_recipe(name, owner, "RECIPE", 1.0, notes)
        food["food_type"] = g.enum(g.FOOD_TYPE, "MEAL")
        food["measures"]["measures"]["items"] = [recipe_measure("full recipe", 1.0)]
        food["properties"]["entries"] = []
        return food
    return {
        "$class": g.FOOD, "unknown_0": 0, "unknown_1": False,
        "barcodes": {"$class": g.ARRAY_LIST, "items": []},
        "unknown_3": 0, "notes": notes, "unknown_5": 0, "id": 0,
        "ingredients": {"$class": g.ARRAY_LIST, "items": []},
        "label_type": g.GwtEnum(g.NUTRITION_LABEL_TYPE, 1), "version": "A",
        "measures": {"$class": g.FOOD_MEASURES, "default_measure_id": 0, "measures": {
            "$class": g.ARRAY_LIST, "items": [
                recipe_measure("full recipe", 1.0),
                recipe_measure("Serving", servings),
                recipe_measure("g", 0.0),  # server fills in the real total
            ]}},
        "nutrients": {"$class": g.NUTRIENT_MAP,
                      "filter": g.GwtEnum(g.NUTRIENT_FILTER, 0),
                      "values": {"$class": g.HASH_MAP, "entries": []}},
        "properties": {"$class": g.HASH_MAP, "entries": [("advancedServingSize", "false")]},
        "unknown_13": False, "source": "Custom",
        "tags": {"$class": g.HASH_SET, "items": []},
        "translations": {"$class": g.ARRAY_LIST, "items": [
            {"$class": g.TRANSLATION, "language": copy.deepcopy(_ENGLISH), "name": name, "id": 0},
        ]},
        "food_type": g.enum(g.FOOD_TYPE, ftype), "owner": owner,
    }


def set_servings(food: dict, count: float) -> None:
    """Set servings per recipe on the recipe's only serving size, adding one if
    it has none. Several serving sizes are left for the website to edit."""
    if count <= 0:
        raise ValueError("servings must be positive")
    if len(_serving_size_measures(food)) > 1:
        names = ", ".join(repr(x["name"]) for x in _serving_size_measures(food))
        raise ValueError(f"recipe has several serving sizes ({names}); edit them on the website")
    m = serving_measure(food)
    if whole_recipe_basis(food):
        if m is None:
            food["measures"]["measures"]["items"].append(recipe_measure("Serving", count))
        else:
            m["weight"] = float(count)
        return
    total = total_weight_g(food)
    if not total:
        raise ValueError("recipe has no total weight to divide into servings")
    if m is None:
        food["measures"]["measures"]["items"].append(food_measure("Serving", 1.0, total / count, food["id"]))
    else:
        m["weight"] = total / count  # grams in "#" of the unit


def set_nutrients(food: dict, nutrients: dict, per_grams: float = 100.0) -> None:
    """Set nutrient amounts on a plain food. Keys are ids or NUTRIENT_NAMES names."""
    if is_recipe(food):
        raise ValueError("recipe nutrients come from ingredients; edit those instead")
    if per_grams <= 0:
        raise ValueError("per_grams must be positive")
    entries = food["nutrients"]["values"]["entries"]
    by_id = {k: v for k, v in entries}
    ntype = next((v["nutrient_type"] for _, v in entries if v), g.GwtEnum(g.NUTRIENT_TYPE, 0))
    for key, amount in nutrients.items():
        nid = resolve_nutrient_id(key)
        value = float(amount) * 100.0 / per_grams
        if nid in by_id and by_id[nid] is not None:
            by_id[nid]["amount"] = value
        else:
            n = {"$class": g.NUTRIENT, "amount": value, "nutrient_id": nid, "nutrient_type": ntype}
            entries.append((nid, n))
            by_id[nid] = n


def resolve_nutrient_id(key) -> int:
    if isinstance(key, int):
        return key
    s = str(key).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    if s in NUTRIENT_IDS:
        return NUTRIENT_IDS[s]
    raise ValueError(f"unknown nutrient {key!r}; use an id or one of {sorted(NUTRIENT_IDS)}")


def set_food_measures(food: dict, specs: list[dict]) -> None:
    """Replace a plain food's measures; same-named measures keep their ids."""
    if is_recipe(food):
        raise ValueError("use servings for recipes")
    old = {m["name"]: m for m in measures(food)}
    new = []
    for s in specs:
        name, grams = s["name"], float(s["grams"])
        qty = float(s.get("quantity", 1.0))
        m = old.get(name) or food_measure(name, qty, grams, food["id"])
        m["quantity"], m["weight"] = qty, grams
        new.append(m)
    food["measures"]["measures"]["items"] = new
    if food["measures"]["default_measure_id"] not in {m["id"] for m in new}:
        food["measures"]["default_measure_id"] = 0
