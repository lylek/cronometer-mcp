"""MCP server for Cronometer nutrition data."""

import functools
import json
import logging
import os
import threading
from datetime import date, timedelta
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import custom_foods as cf
from . import diary as _diary
from . import nutrients as _nutrients
from . import targets as _tg
from .client import _BIOMETRIC_TYPES, CronometerClient, FoodInUseError
from .markdown import generate_food_log_md

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class _StrictMCPServer(MCPServer):
    """Refuse arguments a tool does not take.

    The SDK drops unknown arguments silently, so a misnamed one (say
    ``measure`` for ``measure_id``) would run the tool as if it were
    never given. Name them in an error instead.
    """

    async def call_tool(self, name, arguments, context=None):
        tool = self._tool_manager.get_tool(name)
        if tool is not None:
            allowed = set(tool.parameters.get("properties", {}))
            unknown = sorted(set(arguments or {}) - allowed)
            if unknown:
                raise ToolError(
                    f"{name} has no argument {', '.join(unknown)}; "
                    f"its arguments are: {', '.join(sorted(allowed)) or 'none'}")
        return await super().call_tool(name, arguments, context)


mcp = _StrictMCPServer(
    "cronometer",
    instructions=(
        "Cronometer MCP server for nutrition tracking. "
        "Provides access to detailed food logs, daily macro/micro summaries, "
        "exercise data, and biometrics from Cronometer Gold. "
        "Use get_food_log for individual food entries with full nutrition, "
        "get_daily_nutrition for daily macro totals, and get_micronutrients "
        "for detailed vitamin/mineral breakdowns. "
        "For one food's nutrition values use get_food_info (any food, not "
        "only custom ones); get_food_details lists only its serving sizes, "
        "for add_food_entry."
    ),
)

# CRONOMETER_READ_ONLY=1 leaves every tool that changes the Cronometer account
# unregistered, so a client never sees them. The credentials still have full
# access; this limits what the server exposes, not what the login can do.
READ_ONLY = os.environ.get("CRONOMETER_READ_ONLY", "").strip().lower() in (
    "1", "true", "yes",
)
if READ_ONLY:
    logger.info("Read-only mode: tools that change Cronometer data are disabled")


# MCP SDK 2 runs sync tools in worker threads, so parallel tool calls would
# share one client's session, nonce and login state at once. SDK 1 ran them
# inline, one at a time; keep that.
_client_lock = threading.Lock()


def _tool(fn):
    """Register a tool that runs while holding the client lock."""
    @functools.wraps(fn)
    def serialized(*args, **kwargs):
        with _client_lock:
            return fn(*args, **kwargs)
    return mcp.tool()(serialized)


def _write_tool(fn):
    """Register a tool that changes Cronometer data, unless read-only."""
    return fn if READ_ONLY else _tool(fn)


_client: CronometerClient | None = None


def _get_client() -> CronometerClient:
    global _client
    if _client is None:
        _client = CronometerClient()
    return _client


def _parse_date(d: str | None) -> date | None:
    if d is None:
        return None
    return date.fromisoformat(d)


# Non-nutrient metadata columns to exclude from nutrient extraction
_META_COLS = {
    "Day", "Date", "Time", "Group", "Food Name", "Amount", "Unit",
    "Category", "Completed",
}

# Macro columns (energy + macronutrients)
_MACRO_KEYWORDS = {
    "Energy", "Protein", "Carbs", "Fat", "Fiber", "Net Carbs",
    "Sugars", "Sugar Alcohol", "Starch", "Saturated", "Monounsaturated",
    "Polyunsaturated", "Trans-Fats", "Cholesterol", "Sodium", "Potassium",
    "Water", "Alcohol", "Caffeine", "Omega-3", "Omega-6",
}

# Amino acid columns
_AMINO_KEYWORDS = {
    "Cystine", "Histidine", "Isoleucine", "Leucine", "Lysine",
    "Methionine", "Phenylalanine", "Threonine", "Tryptophan",
    "Tyrosine", "Valine",
}


def _classify_column(col: str) -> str:
    """Classify a column as 'meta', 'macro', 'amino', or 'micro'."""
    if col in _META_COLS:
        return "meta"
    base = col.split("(")[0].strip()
    if base in _MACRO_KEYWORDS:
        return "macro"
    if base in _AMINO_KEYWORDS:
        return "amino"
    return "micro"


def _extract_nutrients(row: dict, category: str | None = None) -> dict:
    """Extract nutrient values from a row, optionally filtered by category."""
    result = {}
    for col, val in row.items():
        if _classify_column(col) == "meta":
            continue
        if category and _classify_column(col) != category:
            continue
        val = str(val).strip()
        if val:
            try:
                num = float(val)
                if num != 0.0:
                    result[col] = round(num, 2)
            except ValueError:
                pass
    return result


def _format_servings(rows: list[dict]) -> list[dict]:
    """Format servings export into a cleaner structure."""
    formatted = []
    for row in rows:
        entry = {
            "date": row.get("Day", ""),
            "time": row.get("Time", ""),
            "meal": row.get("Group", ""),
            "food": row.get("Food Name", ""),
            "amount": row.get("Amount", ""),
            "category": row.get("Category", ""),
            "macros": _extract_nutrients(row, "macro"),
            "micros": _extract_nutrients(row, "micro"),
        }
        formatted.append(entry)
    return formatted


def _nutrient_ids(nutrients: str | list[str | int] | None, default: str) -> set[int] | None:
    """A get_diary nutrients argument -> nutrient ids (None = all)."""
    from . import diary, nutrients as nu
    choice = default if nutrients is None else nutrients
    if isinstance(choice, str):
        key = choice.strip().lower()
        if key == "all":
            return None
        if key == "macros":
            return set(diary.MACRO_IDS)
        choice = [part for part in choice.split(",") if part.strip()]
    return {nu.resolve(str(k).strip(), prefer=set(diary.MACRO_IDS)) for k in choice}


def _split_nutrients(values: dict[str, float]) -> dict[str, dict[str, float]]:
    """Nutrient labels grouped as the export-based tools group them."""
    out: dict[str, dict[str, float]] = {"macros": {}, "amino_acids": {}, "micros": {}}
    names = {"macro": "macros", "amino": "amino_acids", "micro": "micros"}
    for label, v in values.items():
        out[names[_classify_column(label)]][label] = v
    return {k: v for k, v in out.items() if v}


@_tool
def get_diary(start_date: str | None = None, end_date: str | None = None,
              nutrients: str | list[str] | None = None) -> str:
    """The diary as the Diary page shows it, read live from Cronometer: every
    food, exercise, biometric and note, group by group in display order, with
    the ids other tools take, and each day's nutrient totals. Prefer this to
    get_food_log: it is current, has ids, and doesn't use the rationed CSV
    export.

    Foods include serving_id (remove_food_entry, explode_diary_entry),
    food_source_id (get_food_details, get_food_info, add_food_entry),
    food_type (FOOD, RECIPE or MEAL), quantity, measure, grams and
    nutrients. Every entry has entry_id (reorder_diary_entries);
    notes have note_id and biometrics biometric_id.

    Args:
        start_date: YYYY-MM-DD (default today).
        end_date: YYYY-MM-DD (default start_date); up to 62 days.
        nutrients: "macros" (default: energy, protein, carbs, net carbs,
            fiber, sugars, fat, saturated fat), "all" (the 60 nutrients
            Cronometer's reports total), or a list of names or ids
            ("Vitamin D", "sodium", 208).
    """
    try:
        ids = _nutrient_ids(nutrients, "macros")
        start = _parse_date(start_date) or date.today()
        end = _parse_date(end_date) or start
        days = _get_client().get_diary(start, end, ids)
        return json.dumps({"status": "success", "days": days}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_diary_nutrition(start_date: str | None = None, end_date: str | None = None,
                        nutrients: str | list[str] | None = None) -> str:
    """Daily nutrient totals (macros, amino acids, vitamins and minerals),
    computed live from the diary like the Diary page, with averages over the
    days that have food logged. Prefer this to get_daily_nutrition and
    get_micronutrients: it is current and doesn't use the rationed CSV export.

    Args:
        start_date: YYYY-MM-DD (default 6 days before end_date).
        end_date: YYYY-MM-DD (default today); up to 62 days.
        nutrients: "all" (default: the 60 nutrients Cronometer's reports
            total), "macros", or a list of names or ids ("Vitamin D", 208).
    """
    try:
        ids = _nutrient_ids(nutrients, "all")
        end = _parse_date(end_date) or date.today()
        start = _parse_date(start_date) or (end - timedelta(days=6))
        days = _get_client().get_diary_nutrition(start, end, ids)
        logged = [d for d in days if d["foods_logged"]]
        sums: dict[str, float] = {}
        for d in logged:
            for k, v in d["totals"].items():
                sums[k] = sums.get(k, 0.0) + v
        averages = {k: round(v / len(logged), 2) for k, v in sums.items()} if logged else {}
        return json.dumps({
            "status": "success",
            "date_range": {"start": str(start), "end": str(end)},
            "days": [{"date": d["date"], "foods_logged": d["foods_logged"],
                      **_split_nutrients(d["totals"])} for d in days],
            "averages": {"days_with_food": len(logged), **_split_nutrients(averages)},
        }, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_food_log(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get detailed food log with individual food entries and full nutrition.

    Legacy: reads Cronometer's CSV export, which is rationed (HTTP 429 for
    hours once exceeded) and has no ids. Prefer get_diary.

    Args:
        start_date: Start date as YYYY-MM-DD (defaults to today).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        start = _parse_date(start_date)
        end = _parse_date(end_date)
        rows = client.get_food_log(start, end)
        formatted = _format_servings(rows)

        # Group by date
        by_date: dict[str, list] = {}
        for entry in formatted:
            d = entry["date"]
            by_date.setdefault(d, []).append(entry)

        return json.dumps({
            "status": "success",
            "date_range": {
                "start": start_date or str(date.today()),
                "end": end_date or str(date.today()),
            },
            "total_entries": len(formatted),
            "days": {
                d: {
                    "entries": entries,
                    "total_calories": round(sum(
                        e["macros"].get("Energy (kcal)", 0) for e in entries
                    ), 1),
                    "total_protein": round(sum(
                        e["macros"].get("Protein (g)", 0) for e in entries
                    ), 1),
                    "total_carbs": round(sum(
                        e["macros"].get("Carbs (g)", 0) for e in entries
                    ), 1),
                    "total_fat": round(sum(
                        e["macros"].get("Fat (g)", 0) for e in entries
                    ), 1),
                }
                for d, entries in by_date.items()
            },
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_daily_nutrition(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get daily nutrition summary with macro totals per day.

    Returns calorie, protein, carb, fat, and fiber totals for each day.
    Legacy: reads Cronometer's CSV export, which is rationed (HTTP 429 for
    hours once exceeded). Prefer get_diary_nutrition.
    Use this for quick daily overviews and trend analysis.

    Args:
        start_date: Start date as YYYY-MM-DD (defaults to 7 days ago).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        start = _parse_date(start_date) or (date.today() - timedelta(days=7))
        end = _parse_date(end_date)
        rows = client.get_daily_summary(start, end)

        summaries = []
        for row in rows:
            summaries.append({
                "date": row.get("Date", ""),
                "macros": _extract_nutrients(row, "macro"),
                "micros": _extract_nutrients(row, "micro"),
            })

        return json.dumps({
            "status": "success",
            "date_range": {
                "start": str(start),
                "end": str(end or date.today()),
            },
            "days": summaries,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_micronutrients(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get detailed micronutrient breakdown for meal planning.

    Shows vitamins, minerals, and other micronutrients per day with
    period averages. Use this to identify nutrient gaps and plan meals.
    Legacy: reads Cronometer's CSV export, which is rationed (HTTP 429 for
    hours once exceeded). Prefer get_diary_nutrition.

    Args:
        start_date: Start date as YYYY-MM-DD (defaults to 7 days ago).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        start = _parse_date(start_date) or (date.today() - timedelta(days=7))
        end = _parse_date(end_date)
        rows = client.get_daily_summary(start, end)

        days = []
        for row in rows:
            micros = _extract_nutrients(row, "micro")
            if micros:
                days.append({
                    "date": row.get("Date", ""),
                    "micronutrients": micros,
                })

        # Compute averages across the range
        averages = {}
        if days:
            all_keys = set()
            for d in days:
                all_keys.update(d["micronutrients"].keys())
            for key in sorted(all_keys):
                vals = [
                    d["micronutrients"][key]
                    for d in days
                    if key in d["micronutrients"]
                    and isinstance(d["micronutrients"][key], (int, float))
                ]
                if vals:
                    averages[key] = round(sum(vals) / len(vals), 2)

        return json.dumps({
            "status": "success",
            "date_range": {
                "start": str(start),
                "end": str(end or date.today()),
            },
            "daily_breakdown": days,
            "period_averages": averages,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def export_raw_csv(
    export_type: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Export raw CSV data from Cronometer for any data type.

    Useful when you need the full unprocessed export.

    Args:
        export_type: One of 'servings', 'daily_summary', 'exercises',
                    'biometrics', 'notes'.
        start_date: Start date as YYYY-MM-DD (defaults to today).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        start = _parse_date(start_date)
        end = _parse_date(end_date)
        raw = client.export_raw(export_type, start, end)
        if len(raw) > 50000:
            return json.dumps({
                "status": "success",
                "truncated": True,
                "total_chars": len(raw),
                "data": raw[:50000] + "\n... (truncated)",
            })
        return json.dumps({"status": "success", "data": raw})
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


# Legacy fallback only. Diary group slots are user-configurable, so these
# names are correct for a default account and wrong for a customized one.
# _resolve_diary_group() consults the account's real groups instead.
_DIARY_GROUP_MAP: dict[str, int] = {
    "breakfast": 1,
    "lunch": 2,
    "dinner": 3,
    "snacks": 4,
}


def _default_group_name() -> str:
    """The canonical meal name for the current time of day."""
    from datetime import datetime

    hour = datetime.now().hour
    if hour < 11:
        return "breakfast"
    elif hour < 16:
        return "lunch"
    elif hour < 21:
        return "dinner"
    return "snacks"


def _format_groups(groups: list[dict]) -> str:
    """Render the account's groups for an error message."""
    return ", ".join(
        f"{g['wire_index']}={g['name']!r}" + ("" if g["enabled"] else " (disabled)")
        for g in groups
    )


def _resolve_diary_group(client, diary_group) -> tuple[int | None, str | None]:
    """Resolve a diary_group argument to a wire index.

    Accepts a group name (case-insensitive, matched against the account's own
    group names) or a 0-based wire index. Returns ``(wire_index, None)`` on
    success or ``(None, error_message)`` on failure.

    Never falls back to a default when a name fails to match: silently logging
    food into the wrong meal is worse than an error, and is the defect this
    resolver exists to fix. Cronometer itself accepts out-of-range indices
    without complaint and the resulting entries are unreachable, so every
    check here has to happen client-side.
    """
    groups = client.diary_groups

    if diary_group is None or (isinstance(diary_group, str) and not diary_group.strip()):
        wanted = _default_group_name()
        match = next(
            (g for g in groups if g["enabled"] and g["name"].strip().lower() == wanted),
            None,
        )
        if match is None:
            return None, (
                f"No enabled diary group named '{wanted}' on this account, so the "
                f"time-of-day default cannot be applied. Pass diary_group "
                f"explicitly. Your groups: {_format_groups(groups)}"
            )
        return match["wire_index"], None

    # Explicit wire index
    raw = str(diary_group).strip()
    if raw.lstrip("-").isdigit():
        idx = int(raw)
        match = next((g for g in groups if g["wire_index"] == idx), None)
        if match is None:
            return None, (
                f"diary_group {idx} is out of range. Your groups: "
                f"{_format_groups(groups)}"
            )
        if not match["enabled"]:
            return None, (
                f"Diary group {idx} ({match['name']!r}) is not enabled on this "
                f"account. Enable it in Cronometer settings first. Your groups: "
                f"{_format_groups(groups)}"
            )
        return idx, None

    # Name match against the account's own group names
    key = raw.lower()
    match = next((g for g in groups if g["name"].strip().lower() == key), None)
    if match is None:
        return None, (
            f"No diary group named {raw!r} on this account. Your groups: "
            f"{_format_groups(groups)}"
        )
    if not match["enabled"]:
        return None, (
            f"Diary group {match['name']!r} is not enabled on this account. "
            f"Enable it in Cronometer settings first. Your groups: "
            f"{_format_groups(groups)}"
        )
    return match["wire_index"], None


@_tool
def list_diary_groups() -> str:
    """List this account's diary groups, with the values add_food_entry accepts.

    Diary group names are user-configured in Cronometer, so they are NOT
    always Breakfast/Lunch/Dinner/Snacks. Call this before assuming a name
    exists — an account may rename any slot or enable extra ones.

    Returns each group's wire_index (the 0-based value add_food_entry takes),
    its name, and whether it is enabled. Only enabled groups can be written to.
    """
    try:
        client = _get_client()
        groups = client.diary_groups
        return json.dumps({
            "status": "success",
            "count": len(groups),
            "groups": [
                {
                    "wire_index": g["wire_index"],
                    "name": g["name"],
                    "enabled": g["enabled"],
                }
                for g in groups
            ],
            "note": (
                "Pass either the name or the wire_index as diary_group. "
                "Disabled groups are rejected."
            ),
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def search_foods(query: str) -> str:
    """Search Cronometer's food database by name.

    Returns matching foods with their IDs and source information needed
    to add a serving (food_source_id; food_id is its default serving size).

    To log a result, pass its food_source_id to add_food_entry (food_id is
    not needed); get_food_details lists its serving sizes.

    Args:
        query: Food name or keyword to search for (e.g. "eggs", "chicken breast").
    """
    try:
        client = _get_client()
        foods = client.find_foods(query)
        return json.dumps(
            {
                "status": "success",
                "query": query,
                "count": len(foods),
                "foods": foods,
            },
            indent=2,
        )
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


MAX_BULK_FOODS = 100


def _food_id_list(food_source_id: int | list[int]) -> list[int] | None:
    """None for a single id; otherwise the ids, deduplicated, checked against the cap."""
    if not isinstance(food_source_id, list):
        return None
    ids = list(dict.fromkeys(int(i) for i in food_source_id))
    if not ids:
        raise ValueError("food_source_id is an empty list")
    if len(ids) > MAX_BULK_FOODS:
        raise ValueError(f"At most {MAX_BULK_FOODS} foods per call (got {len(ids)})")
    return ids


def _food_details(food_source_id: int, food: dict) -> dict:
    return {
        "food_source_id": food_source_id,
        "name": cf.food_name(food),
        "default_measure_id": food["measures"]["default_measure_id"],
        "measures": [
            {"measure_id": m["measure_id"], "description": m["name"],
             "weight_grams": m["grams"]}
            for m in cf.describe_measures(food)
        ],
    }


@_tool
def get_food_details(food_source_id: int | list[int]) -> str:
    """List a food's serving sizes, for logging it. Returns no nutrients.

    Returns the food's name, its default_measure_id and every serving size
    with its measure_id, name and gram weight (null for label units such as
    "tablet" that have no weight). Use this after search_foods to pick a
    serving size for add_food_entry. For nutrition values or ingredients,
    use get_food_info.

    Pass a list of ids (up to 100) to look up several foods in one call; the
    result then has "foods" (one entry per food found, in the order given)
    and "not_found" (ids with no food).

    Args:
        food_source_id: Food source ID from search_foods or get_diary, or a
                        list of them.
    """
    try:
        client = _get_client()
        ids = _food_id_list(food_source_id)
        if ids is None:
            food = client._get_food_raw(food_source_id)
            output = {"status": "success", **_food_details(food_source_id, food)}
        else:
            got = client.get_foods_raw(ids)
            output = {
                "status": "success",
                "count": sum(i in got for i in ids),
                "foods": [_food_details(i, got[i]) for i in ids if i in got],
                "not_found": [i for i in ids if i not in got],
            }
        return json.dumps(output, indent=2, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def delete_recipe(recipe_id: int, delete_usages: bool = False) -> str:
    """Delete one of your custom recipes or meals.

    Refuses anything that is not a recipe or meal of yours: use
    delete_custom_food for custom foods. If it is logged in the diary (a
    retired one still backs its past entries) or used in other recipes or meals,
    this returns "needs_decision" and deletes nothing. delete_usages=True
    deletes it anyway, and Cronometer removes those diary servings and
    ingredient rows as well: confirm with the user first.

    Args:
        recipe_id: The recipe's or meal's id (food_source_id).
        delete_usages: Also delete everywhere it is used.
    """
    try:
        result = _get_client().delete_custom_food(recipe_id, delete_usages, ("RECIPE", "MEAL"))
        return json.dumps({"status": "success", "recipe_id": recipe_id, "deleted": result},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def add_food_entry(
    food_source_id: int,
    date: str,
    weight_grams: float | None = None,
    quantity: float | None = None,
    measure_id: int | None = None,
    diary_group: str | int | None = None,
    food_id: int | None = None,
    time: str | None = None,
) -> str:
    """Log a food, recipe or meal to the Cronometer diary, at the end of
    its diary group (or in time order, if given a time).

    Give weight_grams, or quantity with an optional measure_id:
      - weight_grams=150: 150 g of it (recipes and meals too).
      - quantity=2, measure_id=<id of "tbsp">: two of that serving size.
        get_food_details lists each serving size's measure_id and grams.
      - quantity=1 for a recipe or meal: one "full recipe" (the whole meal).
      - quantity alone for a plain food: that many of its default serving.
      - weight_grams with a measure_id: that many grams, shown in that unit
        (20.25 g with "tbsp" shows as 1.5 tbsp).
    Giving both weight_grams and quantity is allowed only if they agree.

    Args:
        food_source_id: The food, recipe or meal (food_source_id from
            search_foods, list_custom_foods or list_recipes).
        date: Date to log the entry as YYYY-MM-DD (e.g. "2026-03-04").
        weight_grams: Amount in grams.
        quantity: Number of servings of the measure_id.
        measure_id: The serving size, by its measure_id from get_food_details.
            Serving sizes are chosen by id only, never by name (names can
            repeat). 0 or omitted = grams, or the default serving for a
            quantity.
        diary_group: Diary group name (case-insensitive) or 0-based index.
                     Names are user-configured and are not always
                     Breakfast/Lunch/Dinner/Snacks — call list_diary_groups to
                     see this account's groups. Defaults to a time-of-day
                     choice among enabled groups if omitted.
        food_id: Ignored; search_foods' food_id is not needed (kept so older
            calls still work).
        time: Optional time of day, HH:MM (24-hour). The entry goes before
            the first entry in its group with a later time. diary_group still
            defaults by the current time, not by this one.
    """
    try:
        at = _parse_time(time) if time else None
        client = _get_client()
        group_int, group_err = _resolve_diary_group(client, diary_group)
        if group_err is not None:
            return json.dumps({"status": "error", "message": group_err})
        if quantity == 0:
            quantity = None  # older callers sent 0 for "not given"
        if not measure_id and weight_grams is not None and quantity == weight_grams:
            quantity = None  # older callers echoed the grams as quantity
        from datetime import date as date_type
        result = client.add_serving(
            food_source_id=food_source_id,
            day=date_type.fromisoformat(date),
            diary_group=group_int,
            grams=weight_grams,
            quantity=quantity,
            measure_id=measure_id or None,
            at=at,
        )
        result["time"] = time
        return json.dumps({
            "status": "success",
            "entry": result,
            "note": "Use the serving_id to remove this entry with remove_food_entry if needed.",
        }, indent=2, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def remove_food_entry(serving_id: str) -> str:
    """Remove a food entry from the Cronometer diary.

    Args:
        serving_id: The serving ID returned by add_food_entry (e.g. "D80lp$").
    """
    try:
        client = _get_client()
        client.remove_serving(serving_id)
        return json.dumps({
            "status": "success",
            "serving_id": serving_id,
            "message": "Serving removed from diary.",
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def explode_diary_entry(serving_id: str) -> str:
    """Explode a logged meal or recipe: replace its diary entry with one
    entry per item, as the Diary's right-click "Explode" does. The items
    keep their amounts (scaled to the amount logged) and diary group.

    Args:
        serving_id: The entry's id: the serving_id from add_food_entry or
            the entry_id from get_diary_order.
    """
    try:
        _get_client().explode_serving(serving_id)
        return json.dumps({"status": "success", "serving_id": serving_id,
                           "message": "Entry exploded into its items."})
    except Exception as e:
        return _error(e)


@_tool
def get_diary_order(target_date: str | None = None) -> str:
    """A day's diary entries group by group, in the order the Diary page
    shows them: foods, exercises, biometrics and notes, each with its
    position in its group and entry_id (for reorder_diary_entries).

    Args:
        target_date: YYYY-MM-DD (default today).
    """
    try:
        day = _parse_date(target_date) or date.today()
        groups = _get_client().get_diary_order(day)
        return json.dumps({"status": "success", "date": str(day), "groups": groups},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def set_entry_time(entry_date: str, entry_id: str, time: str | None = None,
                   clear_time: bool = False) -> str:
    """Set, change or clear the time on a food or biometric already in the
    diary. This doesn't re-sort the group; use reorder_diary_entries to move
    the entry. For notes, use edit_note.

    Args:
        entry_date: The entry's date, YYYY-MM-DD.
        entry_id: From get_diary or get_diary_order (same as serving_id or
            biometric_id).
        time: New time, HH:MM (24-hour).
        clear_time: True to remove the entry's time.
    """
    try:
        if bool(time) == clear_time:
            raise ValueError("give time or clear_time (not both)")
        at = None if clear_time else _parse_time(time)
        entry = _get_client().set_entry_time(date.fromisoformat(entry_date), entry_id, at)
        t = entry.get("time")
        return json.dumps({
            "status": "success", "date": entry_date, "entry_id": entry_id,
            "time": f"{t['hour']:02d}:{t['minute']:02d}" if t else None,
        }, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def reorder_diary_entries(target_date: str, diary_group: str | int, order: list[str | int]) -> str:
    """Rearrange the entries in one diary group, as dragging them on the
    Diary page does. Can also move entries into this group from another.

    Args:
        target_date: YYYY-MM-DD.
        diary_group: The group to rearrange: its name or wire_index
            (see list_diary_groups).
        order: Every entry of the group once, in the new order: its entry_id
            (from get_diary_order) or its current 1-based position in the
            group. For example [2, 1, 3] swaps the first two. Include the
            entry_id of an entry from another group to move it here.
    """
    try:
        day = _parse_date(target_date)
        client = _get_client()
        slot, err = _resolve_diary_group(client, diary_group)
        if err:
            raise ValueError(err)
        n = client.reorder_diary_group(day, slot, order)
        if not n:
            return json.dumps({"status": "success",
                               "message": "The entries are already in that order."})
        groups = client.get_diary_order(day)
        return json.dumps({"status": "success", "entries_renumbered": n, "date": str(day),
                           "groups": groups}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_macro_targets(
    target_date: str | None = None,
) -> str:
    """Get current daily macro targets from Cronometer.

    Returns the effective macro targets (protein, fat, carbs, calories)
    and the template name for a specific date or all days of the week.
    A macro with no target set in Cronometer is null. For a date, "source"
    says where the targets come from: "day" (set for that day in the Daily
    Target Editor), "weekly_schedule", or "none" (no template applies).

    macro_units says how protein, fat and carbs are given: "grams"
    (protein_g, fat_g, carbs_g) or "percent_of_energy" (protein_pct,
    fat_pct, carbs_pct: shares of the day's energy target, the web app's
    "Ratios"; calories is then null because the energy target applies).
    For a date in percent_of_energy, "grams" gives them in grams of that
    day's energy target, computed as the Diary does: the target before
    activity plus the day's expenditure above BMR and baseline activity.
    It rises during the day as exercise, tracker activity and food (its
    thermic effect) are logged.

    Args:
        target_date: Date as YYYY-MM-DD to get targets for (defaults to today).
                     Pass "all" to get the full weekly schedule.
    """
    try:
        client = _get_client()

        if target_date == "all":
            schedules = client.get_all_macro_schedules()
            return json.dumps({
                "status": "success",
                "type": "weekly_schedule",
                "schedules": schedules,
            }, indent=2)

        day = _parse_date(target_date) or date.today()
        targets = client.get_daily_macro_targets(day)
        out = {
            "status": "success",
            "type": "daily_targets",
            "date": target_date or str(date.today()),
            "targets": targets,
        }
        if targets.get("macro_units") == "percent_of_energy":
            burned = client.get_energy_expenditure(day, day)["days"][0]["burned_kcal"]
            energy = _tg.day_energy_target(client.get_user(), day, burned)
            out["grams"] = {**_tg.macro_grams(targets, energy["energy_target_kcal"]), **energy}
        return json.dumps(out, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def set_macro_targets(
    protein_grams: float | None = None,
    fat_grams: float | None = None,
    carbs_grams: float | None = None,
    calories: float | None = None,
    target_date: str | None = None,
    template_name: str | None = None,
) -> str:
    """Update daily macro targets in Cronometer.

    Reads current targets first, then updates only the provided values.
    Omitted values remain unchanged. The result is always a grams template:
    if the day's targets are percentages (macro_units "percent_of_energy"),
    give protein, fat and carbs to replace them.

    Args:
        protein_grams: Protein target in grams.
        fat_grams: Fat target in grams.
        carbs_grams: Net carbs target in grams.
        calories: Calorie target in kcal.
        target_date: Date as YYYY-MM-DD (defaults to today).
        template_name: Template name (defaults to "Custom Targets").
    """
    try:
        from datetime import date as date_type

        client = _get_client()
        day = date_type.fromisoformat(target_date) if target_date else date.today()

        # Read current targets to preserve unchanged values
        current = client.get_daily_macro_targets(day)

        # In ratio mode the current values are percentages; copying them
        # into a grams template would turn 17% protein into 17 g.
        if current.get("macro_units", "grams") != "grams" and None in (
                protein_grams, fat_grams, carbs_grams):
            return json.dumps({
                "status": "error",
                "message": (
                    f"The targets for {day} are in {current.get('macro_units')}, "
                    "not grams, so omitted values can't be kept. Pass "
                    "protein_grams, fat_grams and carbs_grams (and calories) "
                    "to replace them with gram targets."
                ),
                "current": current,
            }, indent=2)

        new_protein = protein_grams if protein_grams is not None else current["protein_g"]
        new_fat = fat_grams if fat_grams is not None else current["fat_g"]
        new_carbs = carbs_grams if carbs_grams is not None else current["carbs_g"]
        new_calories = calories if calories is not None else current["calories"]
        name = template_name or "Custom Targets"

        # A macro with no target in Cronometer reads as None. Writing it back
        # would mean inventing a value, so ask for it instead.
        unset = [
            label for label, value in (
                ("protein_grams", new_protein), ("fat_grams", new_fat),
                ("carbs_grams", new_carbs), ("calories", new_calories),
            ) if value is None
        ]
        if unset:
            return json.dumps({
                "status": "error",
                "message": (
                    f"No current target for {', '.join(unset)} on {day}; "
                    "pass explicit values for them."
                ),
                "current": current,
            }, indent=2)

        client.update_daily_targets(
            day=day,
            protein_g=new_protein,
            fat_g=new_fat,
            carbs_g=new_carbs,
            calories=new_calories,
            template_name=name,
        )

        # Read back to confirm
        updated = client.get_daily_macro_targets(day)
        return json.dumps({
            "status": "success",
            "date": str(day),
            "previous": current,
            "updated": updated,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


_DOW_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday",
              "Thursday", "Friday", "Saturday"]


@_write_tool
def set_weekly_macro_schedule(
    template_name: str,
    days: str = "all",
) -> str:
    """Set the recurring weekly macro schedule by assigning a template to days.

    This updates the DEFAULT schedule that applies to all future dates,
    not just a specific date override.

    First finds the template by name (from existing saved templates or
    from a recently created per-date template), then assigns it to the
    specified days of the week.

    Args:
        template_name: Name of a saved macro target template
                       (e.g. "Retatrutide GI-Optimized", "Keto Rigorous").
        days: Comma-separated day names or "all" (default).
              E.g. "Monday,Wednesday,Friday" or "all".
    """
    try:
        client = _get_client()

        # Get available templates
        templates = client.get_macro_target_templates()
        template_map = {t["template_name"]: t for t in templates}

        if template_name not in template_map:
            return json.dumps({
                "status": "error",
                "message": f"Template '{template_name}' not found.",
                "available_templates": [t["template_name"] for t in templates],
            }, indent=2)

        template_id = template_map[template_name]["template_id"]

        # Parse which days to update
        if days.strip().lower() == "all":
            target_days = list(range(7))  # 0=Sun through 6=Sat (US ordering)
        else:
            day_name_map = {name.lower(): i for i, name in enumerate(_DOW_NAMES)}
            target_days = []
            for d in days.split(","):
                d = d.strip().lower()
                if d in day_name_map:
                    target_days.append(day_name_map[d])
                else:
                    return json.dumps({
                        "status": "error",
                        "message": f"Invalid day name: '{d}'",
                        "valid_days": _DOW_NAMES,
                    }, indent=2)

        # Apply template to each day
        results = []
        for dow in target_days:
            client.save_macro_schedule(dow, template_id)
            results.append({
                "day": _DOW_NAMES[dow],
                "template_name": template_name,
                "template_id": template_id,
            })

        # Read back the full schedule to confirm
        updated_schedule = client.get_all_macro_schedules()

        return json.dumps({
            "status": "success",
            "days_updated": results,
            "current_schedule": updated_schedule,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def list_macro_templates() -> str:
    """List all saved macro target templates in Cronometer.

    Returns template names, IDs, and their macro values. macro_units says
    whether a template gives grams (protein_g, fat_g, carbs_g) or shares of
    the day's energy target (protein_pct, fat_pct, carbs_pct).
    Use this to find the template_name for set_weekly_macro_schedule.
    """
    try:
        client = _get_client()
        templates = client.get_macro_target_templates()
        return json.dumps({
            "status": "success",
            "count": len(templates),
            "templates": templates,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def create_macro_template(
    template_name: str,
    protein_grams: float,
    fat_grams: float,
    carbs_grams: float,
    calories: float,
    assign_to_all_days: bool = False,
) -> str:
    """Create a new saved macro target template in Cronometer.

    Optionally assigns it to all days of the week as the recurring default.

    Args:
        template_name: Name for the new template (e.g. "Retatrutide GI-Optimized").
        protein_grams: Protein target in grams.
        fat_grams: Fat target in grams.
        carbs_grams: Net carbs target in grams.
        calories: Calorie target in kcal.
        assign_to_all_days: If True, also set this as the recurring weekly
                            schedule for all 7 days (default False).
    """
    try:
        client = _get_client()

        # Check if template already exists
        existing = client.get_macro_target_templates()
        for t in existing:
            if t["template_name"] == template_name:
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"Template '{template_name}' already exists "
                        f"(id={t['template_id']}). Use set_weekly_macro_schedule "
                        "to assign it to days."
                    ),
                    "existing_template": t,
                }, indent=2)

        # Create the template
        template_id = client.save_macro_target_template(
            template_name=template_name,
            protein_g=protein_grams,
            fat_g=fat_grams,
            carbs_g=carbs_grams,
            calories=calories,
        )

        result = {
            "status": "success",
            "template_name": template_name,
            "template_id": template_id,
            "macros": {
                "protein_g": protein_grams,
                "fat_g": fat_grams,
                "carbs_g": carbs_grams,
                "calories": calories,
            },
        }

        # Optionally assign to all days
        if assign_to_all_days and template_id:
            for dow in range(7):
                client.save_macro_schedule(dow, template_id)
            schedule = client.get_all_macro_schedules()
            result["weekly_schedule_updated"] = True
            result["current_schedule"] = schedule

        return json.dumps(result, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_fasting_history(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get fasting history from Cronometer.

    Returns all fasts (or fasts within a date range) with their status,
    names, recurrence rules, and timestamps.

    Args:
        start_date: Start date as YYYY-MM-DD (omit for all history).
        end_date: End date as YYYY-MM-DD (omit for all history).
    """
    try:
        client = _get_client()

        if start_date and end_date:
            start = _parse_date(start_date)
            end = _parse_date(end_date)
            fasts = client.get_user_fasts_for_range(start, end)
        else:
            fasts = client.get_user_fasts()

        active = [f for f in fasts if f.get("is_active")]
        completed = [f for f in fasts if not f.get("is_active")]

        return json.dumps({
            "status": "success",
            "total_fasts": len(fasts),
            "active_fasts": len(active),
            "completed_fasts": len(completed),
            "fasts": fasts,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_fasting_stats() -> str:
    """Get aggregate fasting statistics from Cronometer.

    Returns total fasting hours, longest fast, 7-fast average,
    and completed fast count.
    """
    try:
        client = _get_client()
        stats = client.get_fasting_stats()
        return json.dumps({
            "status": "success",
            "stats": stats,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def delete_fast(fast_id: int) -> str:
    """Delete a fast entry from Cronometer.

    Use get_fasting_history first to find the fast_id.

    Args:
        fast_id: The fast ID to delete.
    """
    try:
        client = _get_client()
        client.delete_fast(fast_id)
        return json.dumps({
            "status": "success",
            "fast_id": fast_id,
            "message": "Fast deleted.",
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def cancel_active_fast(fast_id: int) -> str:
    """Cancel an active (in-progress) fast while preserving the recurring schedule.

    Use get_fasting_history to find active fasts (is_active=true).

    Args:
        fast_id: The fast ID of the active fast to cancel.
    """
    try:
        client = _get_client()
        client.cancel_fast_keep_series(fast_id)
        return json.dumps({
            "status": "success",
            "fast_id": fast_id,
            "message": "Active fast cancelled. Recurring schedule preserved.",
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_recent_biometrics() -> str:
    """Get the most recently logged biometric entries from Cronometer.

    Returns recent values for weight, blood glucose, blood pressure,
    heart rate, body fat, and other tracked biometrics.
    """
    try:
        client = _get_client()
        biometrics = client.get_recent_biometrics()
        return json.dumps({
            "status": "success",
            "count": len(biometrics),
            "biometrics": biometrics,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def add_biometric(
    metric_type: str,
    value: float,
    entry_date: str,
    unit: str | None = None,
    diary_group: str | int | None = None,
    time: str | None = None,
) -> str:
    """Add a biometric entry to Cronometer, at the end of a diary group (or
    in time order, if given a time).

    Args:
        metric_type: One of 'weight', 'blood_glucose', 'heart_rate', 'body_fat'.
        value: The value, in `unit`.
        entry_date: Date as YYYY-MM-DD.
        unit: Weight: "lbs" (default), "kg" or "st". Blood glucose: "mg/dL"
            (default) or "mmol/L". Heart rate: "bpm". Body fat: "%".
        diary_group: Diary group name or wire_index (see list_diary_groups);
            defaults to the first group (Uncategorized on most accounts).
        time: Optional time of day, HH:MM (24-hour).
    """
    try:
        at = _parse_time(time) if time else None
        client = _get_client()
        day = date.fromisoformat(entry_date)
        group = 0
        if diary_group is not None:
            group, err = _resolve_diary_group(client, diary_group)
            if err:
                raise ValueError(err)
        biometric_id = client.add_biometric(
            metric_type=metric_type, value=value, day=day, unit=unit, diary_group=group,
            at=at,
        )
        return json.dumps({
            "status": "success",
            "metric_type": metric_type,
            "value": value,
            "unit": unit or _BIOMETRIC_TYPES[metric_type][1],
            "date": entry_date,
            "time": time,
            "biometric_id": biometric_id,
            "note": "Use biometric_id with remove_biometric to delete this entry.",
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def remove_biometric(biometric_id: str) -> str:
    """Remove a biometric entry from Cronometer.

    Use get_recent_biometrics to find biometric_id values.

    Args:
        biometric_id: The biometric entry ID (e.g. "BXW0DA").
    """
    try:
        client = _get_client()
        client.remove_biometric(biometric_id)
        return json.dumps({
            "status": "success",
            "biometric_id": biometric_id,
            "message": "Biometric entry removed.",
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


def _parse_time(time: str) -> tuple[int, int]:
    """ "HH:MM" (24-hour) -> (hour, minute)."""
    try:
        hour, minute = (int(x) for x in time.strip().split(":"))
    except ValueError:
        raise ValueError(f"time must be HH:MM (24-hour), got {time!r}") from None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"time must be HH:MM (24-hour), got {time!r}")
    return hour, minute


@_tool
def get_notes(start_date: str | None = None, end_date: str | None = None) -> str:
    """Diary notes for a date range, with the note_id that edit_note and
    remove_note take, the diary group, the time (if any) and the text.

    Args:
        start_date: YYYY-MM-DD (default today).
        end_date: YYYY-MM-DD (default start_date).
    """
    try:
        start = _parse_date(start_date) or date.today()
        end = _parse_date(end_date) or start
        notes = _get_client().list_notes(start, end)
        return json.dumps({"status": "success", "count": len(notes), "notes": notes},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def add_note(entry_date: str, text: str, diary_group: str | int | None = None,
             time: str | None = None) -> str:
    """Add a note to the diary, at the end of a diary group, as the Diary
    page's Note button does.

    Args:
        entry_date: YYYY-MM-DD.
        text: The note.
        diary_group: Diary group name or wire_index (see list_diary_groups);
            defaults to the meal for the current time of day.
        time: Optional time of day, HH:MM (24-hour), shown beside the note.
    """
    try:
        client = _get_client()
        day = date.fromisoformat(entry_date)
        at = _parse_time(time) if time else None
        group, err = _resolve_diary_group(client, diary_group)
        if err:
            raise ValueError(err)
        note_id = client.add_note(day, text, diary_group=group, at=at)
        return json.dumps({
            "status": "success", "date": entry_date, "note_id": note_id,
            "diary_group": next((g["name"] for g in client.diary_groups
                                 if g["wire_index"] == group), group),
            "time": time, "text": text,
        }, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def edit_note(entry_date: str, note_id: str, text: str | None = None,
              time: str | None = None, clear_time: bool = False) -> str:
    """Change a diary note's text or time. To move it to another group,
    use reorder_diary_entries.

    Args:
        entry_date: The note's date, YYYY-MM-DD.
        note_id: From get_notes or get_diary_order.
        text: New text (omit to keep).
        time: New time, HH:MM (24-hour) (omit to keep).
        clear_time: True to remove the note's time.
    """
    try:
        if time and clear_time:
            raise ValueError("give time or clear_time, not both")
        if text is None and not time and not clear_time:
            raise ValueError("nothing to change: give text, time or clear_time")
        at = None if clear_time else (_parse_time(time) if time else False)
        note = _get_client().edit_note(date.fromisoformat(entry_date), note_id,
                                       text=text, at=at)
        t = note.get("time")
        return json.dumps({
            "status": "success", "date": entry_date, "note_id": note_id,
            "time": f"{t['hour']:02d}:{t['minute']:02d}" if t else None,
            "text": note["text"],
        }, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def remove_note(entry_date: str, note_id: str) -> str:
    """Delete a diary note.

    Args:
        entry_date: The note's date, YYYY-MM-DD.
        note_id: From get_notes or get_diary_order.
    """
    try:
        note = _get_client().remove_note(date.fromisoformat(entry_date), note_id)
        return json.dumps({"status": "success", "date": entry_date, "note_id": note_id,
                           "removed_text": note["text"]}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


def _get_data_dir() -> Path:
    """Get the data directory for sync output.

    Uses CRONOMETER_DATA_DIR env var if set, otherwise defaults to
    ~/.local/share/cronometer-mcp/.
    """
    env_dir = os.environ.get("CRONOMETER_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "share" / "cronometer-mcp"


@_tool
def sync_cronometer(
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 14,
    diet_label: str | None = None,
) -> str:
    """Download Cronometer data and save locally as JSON + food-log.md.

    Downloads servings and daily summary data, saves JSON exports,
    and regenerates food-log.md.
    Uses Cronometer's CSV export, which is rationed (HTTP 429 for hours once
    exceeded); to read the diary, use get_diary or get_diary_nutrition.

    Output directory defaults to ~/.local/share/cronometer-mcp/ but can
    be overridden with the CRONOMETER_DATA_DIR environment variable.

    Args:
        start_date: Start date as YYYY-MM-DD (defaults to `days` ago).
        end_date: End date as YYYY-MM-DD (defaults to today).
        days: Number of days to look back if start_date not specified (default 14).
        diet_label: Optional diet label for the markdown header (e.g., "Keto Rigorous").
    """
    try:
        client = _get_client()

        end = _parse_date(end_date) or date.today()
        start = _parse_date(start_date) or (end - timedelta(days=days))

        # Download both exports
        servings = client.get_food_log(start, end)
        daily_summary = client.get_daily_summary(start, end)

        # Save to data directory
        data_dir = _get_data_dir()
        exports_dir = data_dir / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)

        servings_path = exports_dir / f"servings_{start}_{end}.json"
        servings_path.write_text(json.dumps(servings, indent=2))

        summary_path = exports_dir / f"daily_summary_{start}_{end}.json"
        summary_path.write_text(json.dumps(daily_summary, indent=2))

        # Also save a "latest" copy for easy access
        latest_servings = exports_dir / "servings_latest.json"
        latest_servings.write_text(json.dumps(servings, indent=2))

        latest_summary = exports_dir / "daily_summary_latest.json"
        latest_summary.write_text(json.dumps(daily_summary, indent=2))

        # Generate food-log.md
        food_log_path = data_dir / "food-log.md"
        md_content = generate_food_log_md(
            servings, daily_summary, start, end, diet_label=diet_label,
        )
        food_log_path.write_text(md_content)

        return json.dumps({
            "status": "success",
            "date_range": {"start": str(start), "end": str(end)},
            "servings_count": len(servings),
            "days_count": len(daily_summary),
            "files_saved": [
                str(servings_path),
                str(summary_path),
                str(latest_servings),
                str(latest_summary),
                str(food_log_path),
            ],
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def copy_day(source_date: str, destination_date: str) -> str:
    """Copy all diary entries from one date to another.

    Server-side operation that copies ALL entries (food, exercise,
    notes, biometrics) from source to destination. Additive — does
    not remove existing entries on the destination date.

    Args:
        source_date: Date to copy FROM as YYYY-MM-DD.
        destination_date: Date to copy TO as YYYY-MM-DD.
    """
    try:
        from datetime import date as date_type
        src = date_type.fromisoformat(source_date)
        dst = date_type.fromisoformat(destination_date)
        client = _get_client()
        client.copy_day(src, dst)
        return json.dumps({
            "status": "success",
            "message": f"Copied all entries from {source_date} to {destination_date}.",
            "source_date": source_date,
            "destination_date": destination_date,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def set_day_complete(date: str, complete: bool = True) -> str:
    """Mark a diary day as complete or incomplete.

    Args:
        date: Date to mark as YYYY-MM-DD.
        complete: True to mark complete, False to mark incomplete.
    """
    try:
        from datetime import date as date_type
        day = date_type.fromisoformat(date)
        client = _get_client()
        client.set_day_complete(day, complete)
        status = "complete" if complete else "incomplete"
        return json.dumps({
            "status": "success",
            "message": f"Marked {date} as {status}.",
            "date": date,
            "complete": complete,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def get_repeated_items() -> str:
    """List all recurring food entries.

    Returns all repeat items configured in Cronometer, including
    their food name, quantity, measure, diary group, and which
    days of the week they repeat on.
    """
    try:
        client = _get_client()
        items = client.get_repeated_items()
        return json.dumps({
            "status": "success",
            "count": len(items),
            "items": items,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def add_repeat_item(
    food_id: int,
    food_source_id: int,
    quantity: float,
    food_name: str,
    diary_group: str | int | None = None,
    days_of_week: str = "all",
) -> str:
    """Add a recurring food entry that auto-logs on selected days.

    Quantity is in default servings for the food (e.g., for coffee where
    the default serving is 1 cup, quantity=12 means 12 cups).

    Use search_foods to find food_id and food_source_id.

    Args:
        food_id: Numeric food ID from search_foods results.
        food_source_id: Food source ID from search_foods results.
        quantity: Number of default servings.
        food_name: Display name for the food.
        diary_group: Diary group name (case-insensitive) or 0-based index.
                     Names are user-configured — call list_diary_groups to see
                     this account's groups. Defaults to a time-of-day choice
                     among enabled groups if omitted.
        days_of_week: Comma-separated day numbers (0=Sun, 1=Mon, ..., 6=Sat),
                      or "all" for every day (default), or "weekdays", or "weekends".
    """
    try:
        client = _get_client()
        group_int, group_err = _resolve_diary_group(client, diary_group)
        if group_err is not None:
            return json.dumps({"status": "error", "message": group_err})

        # Parse days_of_week
        days_str = days_of_week.strip().lower()
        if days_str == "all":
            days = [0, 1, 2, 3, 4, 5, 6]
        elif days_str == "weekdays":
            days = [1, 2, 3, 4, 5]
        elif days_str == "weekends":
            days = [0, 6]
        else:
            days = [int(d.strip()) for d in days_of_week.split(",")]

        client.add_repeat_item(
            food_source_id=food_source_id,
            food_id=food_id,
            quantity=quantity,
            food_name=food_name,
            diary_group=group_int,
            days_of_week=days,
        )
        day_names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        day_labels = [day_names[d] for d in days]
        return json.dumps({
            "status": "success",
            "message": f"Added '{food_name}' as recurring entry.",
            "food_name": food_name,
            "diary_group": diary_group,
            "days": day_labels,
            "quantity": quantity,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_write_tool
def delete_repeat_item(repeat_item_id: int) -> str:
    """Delete a recurring food entry.

    Use get_repeated_items to find the repeat_item_id.

    Args:
        repeat_item_id: The ID of the repeat item to delete.
    """
    try:
        client = _get_client()
        client.delete_repeat_item(repeat_item_id)
        return json.dumps({
            "status": "success",
            "message": f"Deleted repeat item {repeat_item_id}.",
            "repeat_item_id": repeat_item_id,
        }, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


# --- custom foods, recipes and meals ------------------------------------------

def _error(e: Exception) -> str:
    if isinstance(e, FoodInUseError):
        return json.dumps({
            "status": "needs_decision",
            "food_source_id": e.food_id,
            "usage": e.usage,
            "message": str(e),
        }, indent=2)
    return json.dumps({"status": "error", "message": f"{type(e).__name__}: {e}"})


@_tool
def list_custom_foods(query: str | None = None) -> str:
    """List your own custom foods, newest first (recipes and meals:
    list_recipes).

    Args:
        query: Optional case-insensitive text to match in the name.
    """
    try:
        foods = _get_client().list_custom_foods(("FOOD",), query)
        return json.dumps({"status": "success", "count": len(foods), "foods": foods}, indent=2)
    except Exception as e:
        return _error(e)


@_tool
def list_recipes(recipe_type: str | None = None, query: str | None = None) -> str:
    """List your own recipes and meals, newest first.

    Args:
        recipe_type: Optional filter: "RECIPE" or "MEAL" (default: both).
        query: Optional case-insensitive text to match in the name.
    """
    try:
        types = ("RECIPE", "MEAL")
        if recipe_type is not None:
            if recipe_type.upper() not in types:
                raise ValueError(f'recipe_type must be "RECIPE" or "MEAL", not {recipe_type!r}')
            types = (recipe_type.upper(),)
        recipes = _get_client().list_custom_foods(types, query)
        return json.dumps({"status": "success", "count": len(recipes), "recipes": recipes},
                          indent=2)
    except Exception as e:
        return _error(e)


@_tool
def get_food_info(food_source_id: int | list[int], depth: int = 1,
                  all_nutrients: bool = False) -> str:
    """Show what's in a food, recipe or meal: nutrition values, serving
    sizes and ingredients. Use this for any question about a food's nutrition.

    Works for any food id: database foods as well as the user's own foods,
    recipes and meals. Returns nutrients per 100 g for plain foods; recipes
    also give them for the whole recipe and per serving. Common nutrients
    only, unless all_nutrients is set. Lists every serving size (measure_id,
    name, grams) and, for recipes and meals, each ingredient's quantity,
    measure, grams and calories. Also shows the Advanced Info: category,
    tags, barcodes and translations (names in other languages; the English
    one is "name").

    Pass a list of ids (up to 100) to show several foods in one call; the
    result then has "foods" (in the order given) and "not_found" instead of
    "food".

    Args:
        food_source_id: Food id (from search_foods, list_custom_foods,
                        list_recipes or get_diary), or a list of them.
        depth: Levels of nested recipes to expand inline (0 = just name them).
        all_nutrients: Include every nutrient (unnamed ones keyed by
                       Cronometer nutrient id), not just the common ones.
    """
    try:
        ids = _food_id_list(food_source_id)
        if ids is not None:
            foods, missing = _get_client().get_foods_info(ids, depth, all_nutrients)
            return json.dumps({"status": "success", "count": len(foods), "foods": foods,
                               "not_found": missing}, indent=2, ensure_ascii=False)
        food = _get_client().get_food_info(food_source_id, depth, all_nutrients)
        return json.dumps({"status": "success", "food": food}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_exercise_log(start_date: str | None = None, end_date: str | None = None) -> str:
    """List exercise entries, including those synced from fitness trackers.

    Reads the diary directly, so it does not use up CSV export quota. Each
    entry has its minutes, calories burned (positive), source ("Garmin",
    "manual"...), any tracker metadata, and a kind:
    - "tracker_activity": a tracker's all-day burn, e.g. "Daily Activity
      (Garmin)". Cronometer counts it as Tracker Activity and subtracts it
      from baseline activity.
    - "exercise": workouts and manual entries (Cronometer's Exercise line).

    Args:
        start_date: First day, YYYY-MM-DD (defaults to today).
        end_date: Last day, YYYY-MM-DD (defaults to start_date). At most 62 days.
    """
    try:
        rows = _get_client().get_exercises(_parse_date(start_date), _parse_date(end_date))
        return json.dumps({"status": "success", "count": len(rows), "exercises": rows},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_daily_biometrics(start_date: str | None = None, end_date: str | None = None) -> str:
    """List biometric entries per day, including tracker imports.

    Covers weight, heart rate, HRV, sleep (with stage breakdown), sleep
    score, Body Battery, respiration rate and anything else logged. Values
    are in the metric's base unit (kg, bpm, ms, hours...). Overnight
    sampled metrics include sample statistics.

    Args:
        start_date: First day, YYYY-MM-DD (defaults to today).
        end_date: Last day, YYYY-MM-DD (defaults to start_date). At most 62 days.
    """
    try:
        rows = _get_client().get_daily_biometrics(_parse_date(start_date), _parse_date(end_date))
        return json.dumps({"status": "success", "count": len(rows), "biometrics": rows},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_energy_expenditure(start_date: str | None = None, end_date: str | None = None) -> str:
    """Daily Energy Expenditure breakdown, as on the web Diary page.

    Cronometer computes this in the browser; this repeats its calculation:
    - bmr: the profile's custom BMR, else Mifflin-St Jeor from sex, age,
      height and the last weight logged on or before the day.
    - baseline_activity: BMR x activity level (Sedentary 0.2 ... Very
      Active 0.9). adjusted_baseline_activity scales it by
      (960 - exercise minutes) / 960, then subtracts tracker activity
      (floored at 0).
    - tracker_activity: all-day tracker burn (e.g. Daily Activity (Garmin)).
    - exercise: workouts and manual exercise entries.
    - thermic_effect_of_food (if enabled): 25% of protein kcal, 7.5% of
      net-carb kcal, 1.5% of fat kcal, 16% of alcohol kcal.
    burned_kcal is their sum; balance_kcal = consumed - burned. The profile
    inputs used are returned too.

    Args:
        start_date: First day, YYYY-MM-DD (defaults to today).
        end_date: Last day, YYYY-MM-DD (defaults to start_date). At most 62 days.
    """
    try:
        res = _get_client().get_energy_expenditure(_parse_date(start_date), _parse_date(end_date))
        return json.dumps({"status": "success", **res}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


# --- Targets + Profile ---------------------------------------------------------

_KEEP = object()


def _amount(v):
    """A tool amount argument: None keeps the current value, "none" clears it."""
    if v is None:
        return _KEEP
    if isinstance(v, str):
        if v.strip().lower() in ("none", "null", ""):
            return None
        return float(v)
    return float(v)


def _pref_num(v: float) -> str:
    """A number as the web client writes it into a preference ("181", "0.375")."""
    v = float(v)
    return str(int(v)) if v.is_integer() else repr(v)


@_tool
def get_nutrient_targets(nutrients: list[str] | None = None, visible_only: bool = False) -> str:
    """Nutrient targets from Targets + Profile (min = Daily Target, max = Maximum).

    Each row: nutrient_id, nutrient name, unit, min, max, visible, and custom
    (false = Cronometer's default for your profile; true = your own values).
    Energy (208) is computed from the energy settings, see get_profile.

    Args:
        nutrients: Only these nutrients, by name ("Vitamin D", "sodium") or id.
            Omit for all targets.
        visible_only: Only the nutrients shown in the Diary.
    """
    try:
        rows = [_tg.summarize_target(t) for t in _get_client().get_nutrient_targets()]
        if nutrients:
            have = {r["nutrient_id"] for r in rows}
            want = {_nutrients.resolve(n, prefer=have) for n in nutrients}
            rows = [r for r in rows if r["nutrient_id"] in want]
        if visible_only:
            rows = [r for r in rows if r["visible"]]
        return json.dumps({"status": "success", "count": len(rows), "targets": rows},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def set_nutrient_target(
    nutrient: str,
    min_amount: float | str | None = None,
    max_amount: float | str | None = None,
    visible: bool | None = None,
    use_default: bool = False,
) -> str:
    """Edit one nutrient target, like the Edit Target dialog on Targets + Profile.

    Setting min_amount or max_amount makes the target custom; the other bound
    keeps its current value. use_default=True switches back to Cronometer's
    default for your profile. Amounts are in the nutrient's unit (see
    get_nutrient_targets).

    Args:
        nutrient: Name ("Sodium", "B12") or nutrient id. Where a name is
            ambiguous, the id that already has a target is used.
        min_amount: Daily target; "none" removes it.
        max_amount: Maximum threshold; "none" removes it.
        visible: Show or hide the nutrient in the Diary.
        use_default: Go back to the default target (no min/max with this).
    """
    try:
        client = _get_client()
        rows = {t["id"]: t for t in client.get_nutrient_targets()}
        nid = _nutrients.resolve(nutrient, prefer=set(rows))
        cur = rows.get(nid, {"id": nid, "min": None, "max": None, "vis": False, "custom": False})
        new_min, new_max = _amount(min_amount), _amount(max_amount)
        bounds = new_min is not _KEEP or new_max is not _KEEP
        if use_default and bounds:
            raise ValueError("use_default can't be combined with min_amount/max_amount")
        lo = cur.get("min") if new_min is _KEEP else new_min
        hi = cur.get("max") if new_max is _KEEP else new_max
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"min_amount {lo} is above max_amount {hi}")
        custom = False if use_default else (True if bounds else bool(cur.get("custom")))
        vis = bool(cur.get("vis")) if visible is None else visible
        before = _tg.summarize_target(cur)
        if (lo, hi, vis, custom) == (cur.get("min"), cur.get("max"), bool(cur.get("vis")),
                                     bool(cur.get("custom"))):
            return json.dumps({"status": "success", "message": "No change.", "target": before},
                              indent=2, ensure_ascii=False)
        client.set_nutrient_target(_tg.target_obj(nid, lo, hi, vis, custom))
        if use_default:
            client.init_targets()  # recompute the default min/max
        after = next((_tg.summarize_target(t) for t in client.get_nutrient_targets()
                      if t["id"] == nid), None)
        return json.dumps({"status": "success", "previous": before, "updated": after},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_profile() -> str:
    """Profile, weight goal and energy settings from Targets + Profile.

    Sex, birthday, age, pregnancy/lactation status, height, current weight and
    body fat (latest logged); the weight goal (goal weight, rate, the energy
    target it gives and a forecast date); and the energy settings: BMR (custom or
    Mifflin-St Jeor), activity level and its baseline kcal, thermic effect of
    food, tracker activity, and any custom energy target.
    """
    try:
        user = _get_client().get_user()
        return json.dumps({"status": "success", "profile": _tg.profile_summary(user)},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def update_profile(
    sex: str | None = None,
    birthday: str | None = None,
    reproductive_status: str | None = None,
    height_cm: float | None = None,
    bmr: float | str | None = None,
    activity_level: str | None = None,
    custom_activity_kcal: float | None = None,
    thermic_effect_of_food: bool | None = None,
    custom_energy_target: float | str | None = None,
    add_expenditure_above_baseline: bool | None = None,
) -> str:
    """Change profile and energy settings on Targets + Profile. Only the
    arguments given change. Default nutrient targets are recomputed after a
    change to sex, birthday, pregnancy status or height, as the website does.

    Weight and body fat are biometrics: log them with add_biometric.

    Args:
        sex: "Male" or "Female".
        birthday: YYYY-MM-DD.
        reproductive_status: "Normal", "Pregnant" or "Lactating" (Female only).
        height_cm: Height in centimeters.
        bmr: A custom BMR in kcal, or "default" for Mifflin-St Jeor.
        activity_level: Baseline activity: "None", "Sedentary",
            "Lightly Active", "Moderately Active" or "Very Active".
        custom_activity_kcal: A custom baseline activity in kcal/day instead
            of a level.
        thermic_effect_of_food: Count TEF in energy burned.
        custom_energy_target: A fixed daily energy target in kcal (turns off
            the weight-goal target and add_expenditure_above_baseline), or
            "off" to go back to the weight-goal target.
        add_expenditure_above_baseline: Add energy burned above baseline
            activity (exercise, tracker activity) to the energy target.
    """
    try:
        client = _get_client()
        user = client.get_user()
        before = _tg.profile_summary(user)
        if activity_level is not None and custom_activity_kcal is not None:
            raise ValueError("give activity_level or custom_activity_kcal, not both")

        prefs: list[tuple[str, str | None]] = []
        if height_cm is not None:
            if not 50 <= height_cm <= 275:
                raise ValueError(f"height_cm {height_cm} is out of range")
            prefs.append((_tg.HEIGHT_CM, _pref_num(height_cm)))
        if bmr is not None:
            if isinstance(bmr, str) and bmr.strip().lower() == "default":
                prefs.append((_tg.BMR, None))
            else:
                prefs.append((_tg.BMR, _pref_num(round(float(bmr)))))
        if activity_level is not None:
            prefs += [(_tg.ACTIVITY, _pref_num(_tg.resolve_activity(activity_level))),
                      (_tg.ACTIVITY_CUSTOM, "0")]
        if custom_activity_kcal is not None:
            prefs += [(_tg.ACTIVITY, _pref_num(_tg.CUSTOM_ACTIVITY)),
                      (_tg.ACTIVITY_CUSTOM, _pref_num(custom_activity_kcal))]
        if thermic_effect_of_food is not None:
            prefs.append((_tg.TEF, "true" if thermic_effect_of_food else "false"))
        if custom_energy_target is not None:
            if isinstance(custom_energy_target, str) and custom_energy_target.strip().lower() == "off":
                prefs += [(_tg.INCLUDE_EXERCISE, "true"), (_tg.CUSTOM_ENERGY, None),
                          (_tg.CUSTOM_ENERGY_MAX, None)]
            else:
                kcal = _pref_num(float(custom_energy_target))
                prefs += [(_tg.INCLUDE_EXERCISE, "false"), (_tg.CUSTOM_ENERGY, kcal),
                          (_tg.CUSTOM_ENERGY_MAX, kcal)]
        if add_expenditure_above_baseline is not None:
            prefs = [kv for kv in prefs if kv[0] != _tg.INCLUDE_EXERCISE]
            prefs.append((_tg.INCLUDE_EXERCISE,
                          "true" if add_expenditure_above_baseline else "false"))

        rest_change = any(v is not None for v in (sex, birthday, reproductive_status))
        if rest_change:
            new_sex = _tg.resolve_sex(sex) if sex else before["sex"]
            status = (_tg.resolve_reproductive_status(reproductive_status)
                      if reproductive_status else before["reproductive_status"] or "Normal")
            if new_sex == "Male" and status != "Normal":
                if reproductive_status:
                    raise ValueError("reproductive_status other than Normal needs sex Female")
                status = "Normal"
            bday = date.fromisoformat(birthday) if birthday else date.fromisoformat(before["birthday"])
            client.update_profile(bday, new_sex, status)
        for key, value in prefs:
            client.set_preference(key, value)
        if rest_change or height_cm is not None:
            client.init_targets()
        if not rest_change and not prefs:
            return json.dumps({"status": "success", "message": "Nothing to change.",
                               "profile": before}, indent=2, ensure_ascii=False)
        after = _tg.profile_summary(client.get_user())
        return json.dumps({"status": "success", "previous": before, "updated": after},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_tool
def get_macro_settings() -> str:
    """Default macro targets from Macro & Energy Targets on Targets + Profile.

    These apply on days with no macro template (from the Daily Target Editor
    or the weekly schedule; see get_macro_targets). Returns the mode (Fixed
    Targets, Ratios or Keto Calculator), the ratio percentages, the fixed
    gram amounts (net and total carbs are kept separately; the one matching
    track_carbs_as is used), whether carbs are tracked as net or total, which
    nutrients are subtracted from total carbs to give net carbs, and whether
    energy burned above baseline activity is added to the energy target.

    keto_calculator gives the Keto Calculator's program and settings, and the
    protein, carb and fat targets they work out to today (on a day with no
    exercise), with the lean body mass and energy target behind them.
    """
    try:
        user = _get_client().get_user()
        return json.dumps({"status": "success",
                           "macro_settings": _tg.macro_settings_summary(user)},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def update_macro_settings(
    mode: str | None = None,
    protein_percent: float | None = None,
    carbs_percent: float | None = None,
    fat_percent: float | None = None,
    protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    track_carbs_as: str | None = None,
    net_carbs_subtract: list[str] | None = None,
    keto_program: str | None = None,
    keto_protein_g_per_kg: float | None = None,
    keto_carb_limit_g: float | None = None,
    keto_exercise_carb_bonus: bool | None = None,
) -> str:
    """Change the default macro targets in Macro & Energy Targets on
    Targets + Profile. Only the arguments given change. These apply on days
    with no macro template; to change one day use set_macro_targets or
    apply_macro_template.

    Args:
        mode: "ratios", "fixed" (Fixed Targets) or "keto" (Keto Calculator).
        protein_percent, carbs_percent, fat_percent: Ratios, as percent of
            energy. Give all three; they must add up to 100.
        protein_g, carbs_g, fat_g: Fixed Targets in grams. carbs_g sets net
            or total carbs, whichever is tracked (after track_carbs_as).
        track_carbs_as: "net" or "total". Net and total carbs keep separate
            fixed amounts, so switching uses the other stored amount unless
            carbs_g is given too.
        net_carbs_subtract: Which of "fiber", "sugar_alcohols", "allulose"
            and "fructose" to subtract from total carbs to give net carbs
            (the full list; [] subtracts none).
        keto_program: The Keto Calculator program: "Rigorous" (1 g protein
            per kg lean body mass, 20 g carbs),
            "Moderate" (1.5 g/kg, 40 g, plus 1 g carbs per 50 kcal of
            exercise), "Relaxed" (2.5 g/kg, 50 g, plus the exercise bonus) or
            "Custom". Fat fills the rest of the energy target.
        keto_protein_g_per_kg, keto_carb_limit_g, keto_exercise_carb_bonus:
            The Custom program's protein (g per kg of lean body mass), carb
            limit (g) and exercise carb bonus. Only for the Custom program.
    """
    try:
        client = _get_client()
        user = client.get_user()
        before = _tg.macro_settings_summary(user)
        settings = _diary.settings(user)
        prefs: list[tuple[str, str]] = []

        if mode is not None:
            want = {"ratios": 6, "ratio": 6, "fixed": 0, "fixed targets": 0, "keto": 5,
                    "keto calculator": 5}.get(mode.strip().lower())
            if want is None:
                raise ValueError(f"mode must be 'ratios', 'fixed' or 'keto', not {mode!r}")
            prefs.append((_tg.MACRO_MODE, str(want)))

        ratios = (protein_percent, carbs_percent, fat_percent)
        if any(v is not None for v in ratios):
            if any(v is None for v in ratios):
                raise ValueError("give protein_percent, carbs_percent and fat_percent together")
            if any(v < 0 for v in ratios) or abs(sum(ratios) - 100) > 0.1:
                raise ValueError(f"ratios must be positive and add up to 100, not {sum(ratios):g}")
            for key, v in zip(_tg.RATIO_KEYS.values(), ratios):
                prefs.append((key, _pref_num(v)))

        net = before["track_carbs_as"] == "net"
        if track_carbs_as is not None:
            t = track_carbs_as.strip().lower()
            if t not in ("net", "total"):
                raise ValueError(f"track_carbs_as must be 'net' or 'total', not {track_carbs_as!r}")
            net = t == "net"
            prefs.append((_tg.NET_CARBS, "true" if net else "false"))

        carbs_key = _tg.FIXED_KEYS["net_carbs" if net else "total_carbs"]
        for key, v in ((_tg.FIXED_KEYS["protein"], protein_g), (carbs_key, carbs_g),
                       (_tg.FIXED_KEYS["fat"], fat_g)):
            if v is not None:
                if not 0 <= v <= 2000:
                    raise ValueError(f"{v:g} g is out of range")
                prefs += [(key, _pref_num(v)), (key + ".max", _pref_num(v))]

        if net_carbs_subtract is not None:
            names = {n.strip().lower().replace(" ", "_") for n in net_carbs_subtract}
            unknown = names - set(_tg.NET_CARB_EXCLUSIONS)
            if unknown:
                raise ValueError(f"unknown nutrients {sorted(unknown)}; use "
                                 f"{list(_tg.NET_CARB_EXCLUSIONS)}")
            for name, (key, _) in _tg.NET_CARB_EXCLUSIONS.items():
                prefs.append((key, "false" if name in names else "true"))

        program = settings.get(_tg.KETO_PROGRAM) or _tg.KETO_DEFAULT
        if keto_program is not None:
            program = _tg.resolve_keto_program(keto_program)
            prefs.append((_tg.KETO_PROGRAM, program))
        custom = (keto_protein_g_per_kg, keto_carb_limit_g, keto_exercise_carb_bonus)
        if any(v is not None for v in custom):
            if program != _tg.KETO_CUSTOM:
                raise ValueError(f"the keto program is {program}; custom protein, carbs and "
                                 "bonus apply only with keto_program='Custom'")
            if keto_protein_g_per_kg is not None:
                if not 0 < keto_protein_g_per_kg <= 10:
                    raise ValueError(f"{keto_protein_g_per_kg:g} g/kg is out of range")
                prefs.append((_tg.KETO_PROTEIN, _pref_num(keto_protein_g_per_kg)))
            if keto_carb_limit_g is not None:
                if not 0 <= keto_carb_limit_g <= 2000:
                    raise ValueError(f"{keto_carb_limit_g:g} g is out of range")
                prefs.append((_tg.KETO_CARBS, _pref_num(keto_carb_limit_g)))
            if keto_exercise_carb_bonus is not None:
                prefs.append((_tg.KETO_BONUS, "true" if keto_exercise_carb_bonus else "false"))

        changes = [(k, v) for k, v in prefs if settings.get(k) != v]
        if not changes:
            return json.dumps({"status": "success", "message": "Nothing to change.",
                               "macro_settings": before}, indent=2, ensure_ascii=False)
        for key, value in changes:
            client.set_preference(key, value)
        after = _tg.macro_settings_summary(client.get_user())
        return json.dumps({"status": "success", "previous": before, "updated": after},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def set_weight_goal(
    goal_weight: float | None = None,
    rate_per_week: float | None = None,
    units: str = "lb",
    maintain: bool = False,
    acknowledge_low_energy_warning: bool = False,
) -> str:
    """Set the weight goal on Targets + Profile (the website's "Fixed Goal
    Plan"), which sets the energy target: BMR + baseline activity + about
    500 kcal/day per lb/week to gain (minus to lose).

    The goal weight decides whether you lose or gain; rate_per_week is the
    pace, up to 2 lb or 1 kg a week. (The website offers steps of 0.25 lb or
    0.125 kg, but any rate works.) The weight goal has no effect while a
    custom energy target is set (turn it off with
    update_profile(custom_energy_target="off")).

    The website reviews weight-loss rates against your baseline expenditure
    (BMR + baseline activity): a rate it rates NOT_RECOMMENDED, which would
    leave a low energy target, is refused unless
    acknowledge_low_energy_warning is true, which is then recorded as on the
    website. CAUTIOUS rates are saved with a note. The result's rate_review
    gives the rating.

    Args:
        goal_weight: The goal weight, in `units`.
        rate_per_week: How fast to get there, a positive amount in `units`
            per week. Omit to keep the current rate.
        units: "lb" or "kg", for both goal_weight and rate_per_week.
        maintain: Maintain the current weight (clears the goal weight and rate).
        acknowledge_low_energy_warning: Confirm a weight-loss rate the website
            would warn is not recommended for your energy needs.
    """
    try:
        unit = units.strip().lower().rstrip("s")
        if unit in ("lb", "pound"):
            to_kg, rate_to_lb, max_lb = _tg.LB_KG, 1.0, _tg.MAX_RATE_LB
        elif unit in ("kg", "kilogram"):
            to_kg, rate_to_lb, max_lb = 1.0, _tg.LB_PER_KG, _tg.MAX_RATE_KG * _tg.LB_PER_KG
        else:
            raise ValueError(f"units must be 'lb' or 'kg', not {units!r}")
        if maintain and (goal_weight is not None or rate_per_week is not None):
            raise ValueError("give maintain=True or a goal weight/rate, not both")
        if not maintain and goal_weight is None and rate_per_week is None:
            raise ValueError("give goal_weight, rate_per_week, or maintain=True")

        client = _get_client()
        user = client.get_user()
        before = _tg.weight_goal_summary(user)
        if before["replaced_by"] == "Guided Goal Plan":
            raise ValueError("a Guided Goal Plan is active; change it on the website")
        if before["replaced_by"] == "custom energy target" and not maintain:
            raise ValueError("a custom energy target is set, so a weight goal would have no "
                             "effect; turn it off first with "
                             'update_profile(custom_energy_target="off")')
        current = _tg.current_weight_kg(user)
        if maintain:
            rate, goal_kg = 0.0, None
        else:
            prev_goal = None if before["rate_lb_per_week"] == 0 else _tg.goal_weight_kg(user)
            goal = goal_weight * to_kg if goal_weight is not None else prev_goal
            if goal is None:
                raise ValueError("no goal weight is set; give goal_weight too")
            if not 20 <= goal <= 400:
                raise ValueError(f"goal weight {goal_weight} {units} is out of range")
            rate_lb = None if rate_per_week is None else rate_per_week * rate_to_lb
            rate, goal_kg = _tg.resolve_goal(current, goal, rate_lb, before["rate_lb_per_week"],
                                             max_lb)
        review = _tg.review_rate(user, rate)
        if review == "NOT_RECOMMENDED" and not acknowledge_low_energy_warning:
            raise ValueError(
                f"losing {-rate:g} lb/week would leave an energy target of "
                f"{_tg.baseline_expenditure(user) + _tg.rate_kcal(rate)} kcal, which Cronometer "
                "warns is in a lower energy range where meeting nutrient needs takes more care. "
                "Choose a slower rate, or set acknowledge_low_energy_warning=true to go ahead.")
        saved_goal = _tg.goal_weight_kg(user)
        if rate == before["rate_lb_per_week"] and (
                saved_goal is None if goal_kg is None
                else saved_goal is not None and abs(goal_kg - saved_goal) < 0.005):
            return json.dumps({"status": "success", "message": "Nothing to change.",
                               "weight_goal": before}, indent=2, ensure_ascii=False)
        client.set_preference(_tg.WEIGHT_GOAL_RATE, _pref_num(rate))
        client.set_preference(_tg.GOAL_WEIGHT_KG, None if goal_kg is None else _pref_num(goal_kg))
        if review == "NOT_RECOMMENDED" and not before["low_rate_warning_acknowledged"]:
            client.set_preference(_tg.AGGRESSIVE_RATE_ACK, "true")
        after = _tg.weight_goal_summary(client.get_user())
        out = {"status": "success", "previous": before, "updated": after}
        if review == "CAUTIOUS":
            out["note"] = ("Cronometer notes this rate makes a larger gap between energy intake "
                           "and expenditure; a slower rate may be easier to sustain.")
        return json.dumps(out, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def apply_macro_template(template_name: str, target_date: str | None = None) -> str:
    """Use a saved macro template for one day (the Daily Target Editor's
    "Choose a Template for today"). Only that day changes; the weekly
    schedule is untouched. For one-off custom macros use set_macro_targets.

    Args:
        template_name: A saved template's name (see list_macro_templates).
        target_date: YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        day = _parse_date(target_date) or date.today()
        templates = client.get_macro_templates_raw()
        match = [t for t in templates if (t.get("name") or "").lower() == template_name.lower()]
        if not match:
            names = [t.get("name") for t in templates]
            raise ValueError(f"no template named {template_name!r}; have {names}")
        before = client.get_daily_macro_targets(day)
        client.apply_macro_template(day, match[0])
        after = client.get_daily_macro_targets(day)
        return json.dumps({"status": "success", "date": str(day),
                           "template": _tg.template_summary(match[0]),
                           "previous": before, "updated": after}, indent=2)
    except Exception as e:
        return _error(e)


def _edit_result(recipe_id: int, food: dict) -> dict:
    """edit_recipe's result, with the keys upstream's edit_recipe returned."""
    out = {"status": "success", "recipe_id": food["food_source_id"],
           "logged_entries_updated": food["food_source_id"] == recipe_id}
    if food["food_source_id"] != recipe_id:
        out["replaced_recipe_id"] = recipe_id
    out["food"] = food
    return out


@_write_tool
def create_recipe(
    name: str,
    ingredients: list[dict],
    servings: float = 1.0,
    notes: str = "",
    food_type: str = "RECIPE",
    cooked_weight_g: float | None = None,
    barcodes: list[str] | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    translations: dict[str, str | None] | None = None,
) -> str:
    """Create a custom recipe or meal. Cronometer computes its nutrients.

    Args:
        name: Recipe name.
        ingredients: Ingredient list (see below).
        servings: Servings per recipe.
        notes: Free-text notes.
        food_type: "RECIPE" (default) or "MEAL". A meal, like the web
                   app's Custom Meals, has only a name and items: servings,
                   notes, cooked_weight_g and the Advanced Info fields are
                   recipe-only.
        cooked_weight_g: Optional Cooked Recipe Weight: the finished weight
                         after cooking (e.g. moisture loss). It replaces the
                         ingredient total as the recipe's weight, so per-gram
                         and per-serving values follow it.
        barcodes: Advanced Info barcodes (UPC/EAN digits), the whole list;
                  [] removes them all.
        category: Advanced Info category, one of: Baby Foods, Baked Products,
                  Beef Products, Beverages, Breakfast Cereals, Cereal Grains
                  and Pasta, Dairy and Egg Products, Ethnic Foods, Fast Foods,
                  Fats and Oils, Finfish and Shellfish Products, Fruits and
                  Fruit Juices, "Lamb, Veal, and Game Products", Legumes and
                  Legume Products, "Meals, Entrees, and Sidedishes", Nut and
                  Seed Products, Pork Products, Poultry Products, Restaurant
                  Foods, Sausages and Luncheon Meats, Snacks, "Soups, Sauces,
                  and Gravies", Spices and Herbs, Supplements, Sweets,
                  Vegetables and Vegetable Products. "" clears it.
        tags: Advanced Info tags, the whole list, from: Whole, Brand,
              Restaurant, Supplement, Seafood, Vegetarian, Vegan, Dairy, Nuts.
              [] removes them.
        translations: Names in other languages by code (fr, es, de, it, pl,
                      pt), e.g. {"de": "Apfelkuchen"}; a null or "" value
                      removes that language. Others are left as they are.

    Each ingredient is an object:
        {"food_source_id": <id from search_foods, list_custom_foods or list_recipes>,
         "grams": <weight>}  or
        {"food_source_id": ..., "quantity": <number>, "measure_id": <id>}
    "measure_id" picks the serving size; get_food_details / get_food_info
    list each food's measure_ids. Serving sizes are chosen by id only, not
    by name. Without one, plain foods use grams ("g"), recipes and meals
    "full recipe". Recipes and meals can be ingredients (nesting). To keep
    an existing ingredient row when editing, include its "ingredient_id".
    An ingredient row from get_food_info can be passed back as shown (its
    "measure" name must then match its measure_id); when changing its
    amount, drop "grams" (or "quantity"), since the two must agree.
    """
    try:
        food = _get_client().create_custom_recipe(
            name, ingredients, servings, notes, food_type, cooked_weight_g,
            advanced=dict(barcodes=barcodes, category=category, tags=tags, translations=translations),
        )
        return json.dumps({"status": "success", "recipe_id": food["food_source_id"], "food": food},
                          indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def edit_recipe(
    recipe_id: int,
    name: str | None = None,
    notes: str | None = None,
    servings: float | None = None,
    ingredients: list[dict] | None = None,
    update_logged_entries: bool | None = None,
    cooked_weight_g: float | None = None,
    barcodes: list[str] | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    translations: dict[str, str | None] | None = None,
) -> str:
    """Edit a custom recipe or meal. Omitted fields are left unchanged.
    For a meal only name and ingredients apply (its items).

    If the recipe is already logged in the diary or used in other recipes or
    meals, this returns status "needs_decision" with the usage counts and
    changes nothing. Ask the user, then call again with update_logged_entries:
    True changes the recipe in place (past diary entries change too); False
    saves the edit as a new recipe with a new id (recipe_id in the result;
    use it from now on) and retires the old one, which past entries keep
    using, as the website does when you answer "No". To copy a recipe on
    purpose, keeping the original, use copy_recipe.

    A retired recipe can't be edited: edit its replacement. If the recipe
    was changed elsewhere (say, on the website) after this call read it,
    nothing is saved; call again to edit the current version.

    Args:
        recipe_id: Recipe or meal id (its food_source_id).
        name: New name.
        notes: New notes.
        servings: New servings per recipe.
        ingredients: Replacement ingredient list, the whole list (get the
                     current one with get_food_info first).
        update_logged_entries: See above. Only needed when the recipe is in use.
        cooked_weight_g: Set the Cooked Recipe Weight (finished weight after
                         cooking); 0 clears it so the ingredient total applies.
                         get_food_info shows original_weight_g (ingredient
                         total), cooked_weight_g and the effective
                         total_weight_g.
        barcodes: Advanced Info barcodes (UPC/EAN digits), the whole list;
                  [] removes them all.
        category: Advanced Info category, one of: Baby Foods, Baked Products,
                  Beef Products, Beverages, Breakfast Cereals, Cereal Grains
                  and Pasta, Dairy and Egg Products, Ethnic Foods, Fast Foods,
                  Fats and Oils, Finfish and Shellfish Products, Fruits and
                  Fruit Juices, "Lamb, Veal, and Game Products", Legumes and
                  Legume Products, "Meals, Entrees, and Sidedishes", Nut and
                  Seed Products, Pork Products, Poultry Products, Restaurant
                  Foods, Sausages and Luncheon Meats, Snacks, "Soups, Sauces,
                  and Gravies", Spices and Herbs, Supplements, Sweets,
                  Vegetables and Vegetable Products. "" clears it.
        tags: Advanced Info tags, the whole list, from: Whole, Brand,
              Restaurant, Supplement, Seafood, Vegetarian, Vegan, Dairy, Nuts.
              [] removes them.
        translations: Names in other languages by code (fr, es, de, it, pl,
                      pt), e.g. {"de": "Apfelkuchen"}; a null or "" value
                      removes that language. Others are left as they are.

    Each ingredient is an object:
        {"food_source_id": <id from search_foods, list_custom_foods or list_recipes>,
         "grams": <weight>}  or
        {"food_source_id": ..., "quantity": <number>, "measure_id": <id>}
    "measure_id" picks the serving size; get_food_details / get_food_info
    list each food's measure_ids. Serving sizes are chosen by id only, not
    by name. Without one, plain foods use grams ("g"), recipes and meals
    "full recipe". Recipes and meals can be ingredients (nesting). To keep
    an existing ingredient row when editing, include its "ingredient_id".
    An ingredient row from get_food_info can be passed back as shown (its
    "measure" name must then match its measure_id); when changing its
    amount, drop "grams" (or "quantity"), since the two must agree.
    """
    try:
        food = _get_client().edit_custom_recipe(
            recipe_id, name, notes, servings, ingredients, update_logged_entries,
            cooked_weight_g, advanced=dict(barcodes=barcodes, category=category, tags=tags, translations=translations),
        )
        return json.dumps(_edit_result(recipe_id, food), indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def reorder_recipe_ingredients(food_source_id: int, order: list[str | int],
                               update_logged_entries: bool | None = None) -> str:
    """Put a custom recipe's or meal's ingredients in a new order (the
    website can only add new ingredients at the end).

    Cronometer lists ingredients in the order their rows were created, so
    the ingredients are saved again as new rows in the new order: they get
    new ingredient_ids, while amounts, measures and nutrients stay the same
    (the mobile app does the same).

    As with edit_recipe, a recipe already logged or used in other
    recipes returns status "needs_decision" and changes nothing until you
    ask the user and call again with update_logged_entries: True reorders it
    in place; False saves the reordered recipe as a new one with a new id.

    Args:
        food_source_id: The recipe's id.
        order: Every ingredient once, in the new order: its ingredient_id
            (from get_food_info) or its current 1-based position. For
            example [3, 1, 2] moves the third ingredient to the top.
        update_logged_entries: See above. Only needed when the recipe is in use.
    """
    try:
        food = _get_client().reorder_recipe_ingredients(food_source_id, order,
                                                        update_logged_entries)
        if food is None:
            return json.dumps({"status": "success",
                               "message": "The ingredients are already in that order."})
        return json.dumps({"status": "success", "food": food}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def edit_custom_food(
    food_source_id: int,
    name: str | None = None,
    notes: str | None = None,
    nutrients: dict[str, float] | None = None,
    per_grams: float = 100.0,
    measures: list[dict] | None = None,
    update_logged_entries: bool | None = None,
    barcodes: list[str] | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    translations: dict[str, str | None] | None = None,
) -> str:
    """Edit one of your custom (non-recipe) foods. Omitted fields are unchanged.

    The same "needs_decision" / update_logged_entries rule as edit_recipe
    applies when the food is in use: False saves the edit as a new food
    (food_source_id in the result; use it from now on) and retires the old
    one, which past entries keep using.

    Args:
        food_source_id: Custom food id.
        name: New name.
        notes: New notes.
        nutrients: Amounts to set, keyed by name (energy_kcal, protein_g,
                   fat_g, carbs_g, fiber_g, sugars_g, saturated_fat_g,
                   trans_fat_g, monounsaturated_fat_g, polyunsaturated_fat_g,
                   cholesterol_mg, sodium_mg, potassium_mg, calcium_mg, iron_mg,
                   magnesium_mg, phosphorus_mg, zinc_mg, vitamin_c_mg, water_g,
                   caffeine_mg, alcohol_g) or by Cronometer nutrient id. Values
                   are for per_grams grams of food; others stay as they are.
        per_grams: Weight the nutrient values describe (e.g. one serving's
                   grams from the label). Default 100.
        measures: Replacement serving sizes, the whole list:
                  [{"name": "bar", "grams": 51}, {"name": "Tbsp", "quantity": 2,
                  "grams": 30}]. Same-named sizes keep their ids.
        update_logged_entries: Only needed when the food is in use.
        barcodes: Advanced Info barcodes (UPC/EAN digits), the whole list;
                  [] removes them all.
        category: Advanced Info category, one of: Baby Foods, Baked Products,
                  Beef Products, Beverages, Breakfast Cereals, Cereal Grains
                  and Pasta, Dairy and Egg Products, Ethnic Foods, Fast Foods,
                  Fats and Oils, Finfish and Shellfish Products, Fruits and
                  Fruit Juices, "Lamb, Veal, and Game Products", Legumes and
                  Legume Products, "Meals, Entrees, and Sidedishes", Nut and
                  Seed Products, Pork Products, Poultry Products, Restaurant
                  Foods, Sausages and Luncheon Meats, Snacks, "Soups, Sauces,
                  and Gravies", Spices and Herbs, Supplements, Sweets,
                  Vegetables and Vegetable Products. "" clears it.
        tags: Advanced Info tags, the whole list, from: Whole, Brand,
              Restaurant, Supplement, Seafood, Vegetarian, Vegan, Dairy, Nuts.
              [] removes them.
        translations: Names in other languages by code (fr, es, de, it, pl,
                      pt), e.g. {"de": "Apfelkuchen"}; a null or "" value
                      removes that language. Others are left as they are.
    """
    try:
        food = _get_client().edit_custom_food(
            food_source_id, name, notes, nutrients, per_grams, measures, update_logged_entries,
            advanced=dict(barcodes=barcodes, category=category, tags=tags, translations=translations),
        )
        new_id = food["food_source_id"]
        out = {"status": "success", "food_source_id": new_id,
               "logged_entries_updated": new_id == food_source_id}
        if new_id != food_source_id:
            out["replaced_food_source_id"] = food_source_id
        out["food"] = food
        return json.dumps(out, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def copy_custom_food(food_source_id: int, name: str | None = None) -> str:
    """Copy a food (yours or from the database) to a new custom food with a
    new id. Recipes and meals: copy_recipe.

    Args:
        food_source_id: Food to copy.
        name: Name for the copy (default: original name + " (copy)").
    """
    try:
        food = _get_client().copy_food(food_source_id, name, ("FOOD",))
        return json.dumps({"status": "success", "food": food}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def copy_recipe(recipe_id: int, name: str | None = None) -> str:
    """Copy a recipe or meal to a new one with a new id, keeping the
    original (the website's "Edit a Copy"; nothing is retired).

    Args:
        recipe_id: Recipe or meal to copy (its food_source_id).
        name: Name for the copy (default: original name + " (copy)").
    """
    try:
        food = _get_client().copy_food(recipe_id, name, ("RECIPE", "MEAL"))
        return json.dumps({"status": "success", "recipe_id": food.get("food_source_id"),
                           "food": food}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)


@_write_tool
def delete_custom_food(food_source_id: int, delete_usages: bool = False) -> str:
    """Delete one of your custom foods (recipes and meals: delete_recipe).

    If it is logged in the diary or used in recipes/meals, this returns
    "needs_decision" and deletes nothing. delete_usages=True deletes it anyway,
    and Cronometer removes those diary servings and ingredient rows as well:
    confirm with the user first.

    Args:
        food_source_id: Item to delete.
        delete_usages: Also delete everywhere it is used.
    """
    try:
        result = _get_client().delete_custom_food(food_source_id, delete_usages, ("FOOD",))
        return json.dumps({"status": "success", "deleted": result}, indent=2, ensure_ascii=False)
    except Exception as e:
        return _error(e)



def main():
    # CRONOMETER_TRANSPORT=streamable-http serves http://HOST:PORT/mcp instead
    # of stdio. There is no authentication: whoever can reach the port acts
    # as the account in the environment, so the default host stays local.
    transport = os.environ.get("CRONOMETER_TRANSPORT", "").strip().lower() or "stdio"
    if transport == "stdio":
        mcp.run(transport="stdio")
        return
    if transport != "streamable-http":
        logger.error("CRONOMETER_TRANSPORT must be 'stdio' or 'streamable-http', got %r", transport)
        raise SystemExit(2)
    host = os.environ.get("CRONOMETER_HOST", "").strip() or "127.0.0.1"
    port_raw = os.environ.get("CRONOMETER_PORT", "").strip() or "8000"
    try:
        port = int(port_raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        logger.error("CRONOMETER_PORT must be an integer from 1 to 65535, got %r", port_raw)
        raise SystemExit(2)
    # The SDK validates Host and Origin headers (DNS rebinding protection) on
    # its own only for loopback binds. Anywhere else it accepts any Host, so
    # CRONOMETER_ALLOWED_HOSTS names the values clients may send, as
    # "host:port" or "host:*", comma separated.
    kwargs = {}
    allowed = [h.strip() for h in os.environ.get("CRONOMETER_ALLOWED_HOSTS", "").split(",")
               if h.strip()]
    if allowed:
        from mcp.server.transport_security import TransportSecuritySettings
        kwargs["transport_security"] = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed,
            allowed_origins=[f"{scheme}://{h}" for h in allowed for scheme in ("http", "https")],
        )
    elif host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "Binding %s with no CRONOMETER_ALLOWED_HOSTS: any Host header is accepted, "
            "so a web page on the same network can reach this server (DNS rebinding)", host,
        )
    url_host = f"[{host}]" if ":" in host else host
    logger.info("Serving streamable HTTP at http://%s:%d/mcp", url_host, port)
    mcp.run(transport="streamable-http", host=host, port=port, **kwargs)


if __name__ == "__main__":
    main()
