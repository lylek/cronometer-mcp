# cronometer-mcp

<!-- mcp-name: io.github.cphoskins/cronometer -->

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server that provides access to your [Cronometer](https://cronometer.com/) nutrition data. Pull detailed food logs, daily macro/micro summaries, manage diary entries, custom recipes, fasting, biometrics, and recurring foods — all from Claude, Cursor, or any MCP-compatible client.

**Requires a Cronometer Gold account** (or any paid tier that supports web login).

## Features

- **Food log** — individual food entries with full macro and micronutrient breakdown
- **Daily nutrition** — daily calorie, protein, carb, fat, and fiber totals
- **Micronutrients** — detailed vitamin/mineral breakdown with period averages
- **Diary management** — add/remove food entries, copy entire days, mark days complete
- **Recurring foods** — create, list, and delete repeat items that auto-log on selected days
- **Custom foods, recipes and meals** — list, inspect (with nested recipes), create, edit, copy and delete
- **Exercise, biometrics and energy expenditure** — exercises (tracker activity vs workouts), daily biometrics incl. Garmin sleep/HRV, and the Diary page's BMR / baseline / tracker / exercise / TEF breakdown, read without using CSV export quota
- **Macro targets** — read/write daily targets, apply a saved template to one day, create templates, set weekly schedules
- **Nutrient targets & profile** — read and edit every nutrient target (min, max, visibility, custom vs default), sex, birthday, pregnancy status, height, BMR, activity level, TEF, weight goal (goal weight and rate), custom energy target, and the default macro targets (ratios or fixed amounts, net or total carbs)
- **Fasting** — view history and stats, cancel or delete fasts
- **Biometrics** — log and remove weight, blood glucose, heart rate, body fat
- **Raw CSV export** — servings, daily summary, exercises, biometrics, or notes
- **Sync to disk** — download JSON exports and generate a markdown food log

## Quick Start

### 1. Install

```bash
pip install cronometer-mcp
```

Or install from source:

```bash
git clone https://github.com/cphoskins/cronometer-mcp.git
cd cronometer-mcp
pip install -e .
```

### 2. Set credentials

```bash
export CRONOMETER_USERNAME="your@email.com"
export CRONOMETER_PASSWORD="your-password"
```

Or add them to a `.env` file in your project root (if your MCP client supports it).

### 3. Configure your MCP client

#### Claude Code (`.mcp.json`)

```json
{
  "mcpServers": {
    "cronometer": {
      "command": "cronometer-mcp",
      "env": {
        "CRONOMETER_USERNAME": "your@email.com",
        "CRONOMETER_PASSWORD": "your-password"
      }
    }
  }
}
```

#### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "cronometer": {
      "command": "cronometer-mcp",
      "env": {
        "CRONOMETER_USERNAME": "your@email.com",
        "CRONOMETER_PASSWORD": "your-password"
      }
    }
  }
}
```

If you installed from source with `pip install -e .`, you can also use the full Python path:

```json
{
  "command": "/path/to/venv/bin/python",
  "args": ["-m", "cronometer_mcp.server"]
}
```

### Read-only mode

Set `CRONOMETER_READ_ONLY=1` (also accepts `true` or `yes`) in the server's `env` to expose only the
read tools. The 32 tools that change your Cronometer account are not registered at all, so the
client never sees them: adding, editing or removing food entries, notes, biometrics, custom foods,
recipes and meals; macro and nutrient targets, schedules and templates; profile and weight goal;
fasts; diary and recipe order; copy day, mark day complete, and repeat items. `sync_cronometer` stays available;
it only writes files on your machine.

This limits what the server offers, not what your credentials can do. Cronometer has no read-only
login, so the password in `env` still has full access to the account.

### Remote access (streamable HTTP)

By default the server talks to its client over stdio. To run it on another machine or in a
container, set `CRONOMETER_TRANSPORT=streamable-http` and it serves the MCP endpoint at
`http://<host>:<port>/mcp` instead.

| Variable | Default | Meaning |
|---|---|---|
| `CRONOMETER_TRANSPORT` | `stdio` | `stdio` or `streamable-http` |
| `CRONOMETER_HOST` | `127.0.0.1` | Interface to bind. Use `0.0.0.0` inside a container. |
| `CRONOMETER_PORT` | `8000` | TCP port, 1 to 65535 |
| `CRONOMETER_ALLOWED_HOSTS` | unset | Comma-separated `Host` header values clients may use, as `host:port` or `host:*`. Set it whenever the bind host is not loopback. |

In Docker, against the published package, reachable as `your-server` on your network:

```bash
docker run --rm -p 8000:8000 \
  -e CRONOMETER_USERNAME=your@email.com \
  -e CRONOMETER_PASSWORD=your-password \
  -e CRONOMETER_TRANSPORT=streamable-http \
  -e CRONOMETER_HOST=0.0.0.0 \
  -e CRONOMETER_ALLOWED_HOSTS=your-server:8000 \
  python:3.12-slim sh -c "pip install -q cronometer-mcp && cronometer-mcp"
```

`CRONOMETER_ALLOWED_HOSTS` matters: the MCP SDK checks `Host` and `Origin` headers on its own only
when bound to loopback. On any other bind it accepts every `Host`, which lets a web page you happen
to open on the same network reach the server through DNS rebinding. With the allowlist set,
requests whose `Host` or `Origin` is not on it get `421` or `403`. Without it the server logs a
warning at startup and runs anyway.

Then point the client at the URL. Claude Code (`.mcp.json`):

```json
{
  "mcpServers": {
    "cronometer": {
      "type": "http",
      "url": "http://your-server:8000/mcp"
    }
  }
}
```

The endpoint has no authentication. Anyone who can reach the port can read and change the
Cronometer account whose credentials the server holds. Keep it bound to `127.0.0.1`, or put it on
a network only you can reach (a VPN or Tailscale keeps strangers out; it does not stop the DNS
rebinding case above, so set the allowlist as well) or behind a reverse proxy that authenticates.
Adding `CRONOMETER_READ_ONLY=1` narrows what a remote client can do, with the same caveat as above:
the credentials themselves keep full access.

## Available Tools

### Food Log & Nutrition

`get_diary` and `get_diary_nutrition` read the diary live, as the Diary page does. The
other tools here read Cronometer's CSV export, which is rationed per account (HTTP 429 for
hours once exceeded) and has no entry ids.

| Tool | Description |
|------|-------------|
| `get_diary` | Every food, exercise, biometric and note for a date range, in display order, with the ids other tools take (serving, food, note, biometric), amounts and nutrients, plus daily totals |
| `get_diary_nutrition` | Daily totals of the 60 nutrients Cronometer reports (or any you name), with averages over the days with food logged |
| `get_food_log` | Individual food entries with macros + micros for a date range (CSV export) |
| `get_daily_nutrition` | Daily macro totals (calories, protein, carbs, fat, fiber) (CSV export) |
| `get_micronutrients` | Detailed vitamin/mineral breakdown with period averages (CSV export) |
| `export_raw_csv` | Raw CSV export for any data type (servings, exercises, biometrics, etc.) |

### Food Search & Diary Management

| Tool | Description |
|------|-------------|
| `search_foods` | Search the Cronometer food database |
| `list_diary_groups` | List this account's diary groups and the values `diary_group` accepts |
| `get_food_details` | Get a food's serving sizes: measure IDs and gram weights. Takes one ID or a list of up to 100 |
| `add_food_entry` | Log a food, recipe or meal by grams, or by quantity of a serving size ("6.5 oz", "1 full recipe", "0.5 capsule"), stored as the website does. Optionally with a time of day |
| `remove_food_entry` | Remove a food entry from the diary |
| `set_entry_time` | Set, change or clear the time on a logged food or biometric |
| `explode_diary_entry` | Replace a logged meal or recipe with one diary entry per item, like the Diary's "Explode" |
| `get_diary_order` | A day's entries (foods, exercises, biometrics, notes) group by group, in display order, with entry ids |
| `reorder_diary_entries` | Rearrange a diary group's entries, or move entries into it from another group |
| `copy_day` | Copy all diary entries from one date to another |
| `set_day_complete` | Mark a diary day as complete or incomplete |
| `get_notes` | Diary notes for a date range, with note ids, groups and times |
| `add_note` | Add a note to a diary group, optionally with a time of day |
| `edit_note` | Change a note's text or time |
| `remove_note` | Delete a diary note |

### Custom Foods, Recipes & Meals

| Tool | Description |
|------|-------------|
| `list_custom_foods` | List your custom foods (filter by name) |
| `list_recipes` | List your recipes and meals (filter by type or name) |
| `get_food_info` | Show nutrients, serving sizes, ingredients (expanding nested recipes) and Advanced Info: category, tags, barcodes, translations. Takes one ID or a list of up to 100 |
| `create_recipe` | Create a recipe or meal from ingredients; Cronometer computes nutrients. Can set cooked weight, category, tags, barcodes and translations (recipes only: a meal, as on the website, has just a name and items) |
| `edit_recipe` | Rename, change servings/notes/cooked weight/category/tags/barcodes/translations, or replace a recipe's or meal's ingredients |
| `reorder_recipe_ingredients` | Put a recipe's or meal's ingredients in a new order (the website only adds at the end) |
| `edit_custom_food` | Change a custom food's name, notes, nutrients, serving sizes, category, tags, barcodes or translations |
| `copy_custom_food` | Copy a food to a new custom food with a new id |
| `copy_recipe` | Copy a recipe or meal to a new one with a new id |
| `delete_custom_food` | Delete a custom food |
| `delete_recipe` | Delete a custom recipe or meal |

Editing an item that is already in your diary (or inside another recipe or
meal) returns `"status": "needs_decision"` and changes nothing. Call again with
`update_logged_entries=true` to change it in place, past entries included, or
`false` to save the edit as a new item with a new id and retire the old one,
which past entries keep using, matching Cronometer's "Update old entries?"
prompt.

### Exercise, Biometrics & Energy Expenditure

| Tool | Description |
|------|-------------|
| `get_exercise_log` | Exercise entries per day, each marked `tracker_activity` (e.g. Daily Activity (Garmin)) or `exercise` |
| `get_daily_biometrics` | Biometrics per day, including tracker imports (sleep stages, HRV, Body Battery...) |
| `get_energy_expenditure` | BMR, baseline and adjusted baseline activity, tracker activity, exercise and TEF per day, plus consumed and balance |

These read the diary day by day (up to 62 days per call) rather than through
CSV exports. Cronometer computes the energy breakdown in the browser; this
server repeats that calculation from your profile, settings and diary.

### Recurring Foods (Repeat Items)

| Tool | Description |
|------|-------------|
| `get_repeated_items` | List all recurring food entries |
| `add_repeat_item` | Add a recurring food entry that auto-logs on selected days |
| `delete_repeat_item` | Delete a recurring food entry |

### Macro Targets & Templates

| Tool | Description |
|------|-------------|
| `get_macro_targets` | Get daily macro targets (or full weekly schedule with `target_date="all"`); `source` says whether they're set for that day or come from the weekly schedule |
| `set_macro_targets` | Update daily macro targets (partial updates supported) |
| `apply_macro_template` | Use a saved template for one day (Daily Target Editor) |
| `list_macro_templates` | List all saved macro target templates |
| `create_macro_template` | Create a new saved macro target template |
| `set_weekly_macro_schedule` | Assign a template to days of the week as the recurring default |

### Nutrient Targets & Profile

| Tool | Description |
|------|-------------|
| `get_nutrient_targets` | Every nutrient target with name, unit, min, max, visibility and whether it's custom |
| `set_nutrient_target` | Set a nutrient's min/max (making it custom), show/hide it, or go back to the default |
| `get_profile` | Sex, birthday, pregnancy status, height, weight, body fat, weight goal, BMR, activity level, TEF and energy target settings |
| `update_profile` | Change any of the above except the weight goal and macro settings, plus whether energy burned above baseline is added to the energy target (weight and body fat are logged with `add_biometric`) |
| `set_weight_goal` | Set a goal weight and weekly rate (lb or kg), or maintain; returns the energy target and forecast date it gives. Weight-loss rates Cronometer rates not recommended for your energy needs need `acknowledge_low_energy_warning` |
| `get_macro_settings` | Default macro targets: Ratios, Fixed Targets or Keto Calculator, the ratios and gram amounts, the keto program and the targets it gives, net or total carb tracking and what net carbs subtract |
| `update_macro_settings` | Change any of those |

Nutrients can be named ("Vitamin D", "sodium", "B12") or given by id. After a
change to sex, birthday, pregnancy status or height, the default targets are
recomputed, as the website does.

### Fasting

| Tool | Description |
|------|-------------|
| `get_fasting_history` | View all fasts or fasts within a date range |
| `get_fasting_stats` | Aggregate fasting statistics (total hours, longest, averages) |
| `cancel_active_fast` | Cancel an in-progress fast while preserving the recurring schedule |
| `delete_fast` | Delete a fast entry |

### Biometrics

| Tool | Description |
|------|-------------|
| `get_recent_biometrics` | Get recently logged biometric entries |
| `add_biometric` | Log weight (lbs, kg or st), blood glucose (mg/dL or mmol/L), heart rate (bpm), or body fat (%), optionally into a chosen diary group and with a time of day |
| `remove_biometric` | Remove a biometric entry |

### Sync

| Tool | Description |
|------|-------------|
| `sync_cronometer` | Download JSON exports + generate food-log.md to disk |

### Tool Parameters

All date parameters use `YYYY-MM-DD` format. Most tools default to today or the last 7 days when dates are omitted.

Key parameter patterns:
- `diary_group` — a diary group **name** (case-insensitive) or a **0-based index**.
  Cronometer Gold gives every account 8 diary group slots and lets you rename and
  enable them freely, so the names are account-specific and are *not* always
  Breakfast/Lunch/Dinner/Snacks. Call `list_diary_groups` to see yours. On an
  untouched account the four standard meals are indices `1`–`4` (index `0` is a
  slot that ships disabled). Unknown names, disabled groups, and out-of-range
  indices are rejected rather than silently defaulting — Cronometer itself
  accepts a bad index without complaint and the entry becomes unreachable.
- `days_of_week` — `"all"`, `"weekdays"`, `"weekends"`, or comma-separated day numbers (`0`=Sun through `6`=Sat)
- `add_food_entry` — give `weight_grams`, or `quantity` with an optional `measure_id` (from `get_food_details`; serving sizes are chosen by id, not by name). A quantity without a measure_id means "full recipe" for recipes and meals and the default serving for foods
- `target_date` — pass `"all"` on `get_macro_targets` to get the full weekly schedule

### Sync Output

The `sync_cronometer` tool saves files to `~/.local/share/cronometer-mcp/` by default. Override with the `CRONOMETER_DATA_DIR` environment variable:

```bash
export CRONOMETER_DATA_DIR="/path/to/your/project/data/cronometer"
```

Output files:
- `exports/servings_{start}_{end}.json`
- `exports/daily_summary_{start}_{end}.json`
- `exports/servings_latest.json`
- `exports/daily_summary_latest.json`
- `food-log.md`

## How It Works

Cronometer does not have a public API for individual users. This server uses the same GWT-RPC (Google Web Toolkit Remote Procedure Call) protocol that the Cronometer web app uses internally:

1. Fetches the login page to get an anti-CSRF token
2. POSTs credentials to authenticate
3. Calls GWT-RPC `authenticate` to get a user ID
4. Calls GWT-RPC `generateAuthorizationToken` for short-lived export tokens
5. Downloads CSV exports using the token
6. Calls GWT-RPC methods directly for diary edits, fasting, biometrics, macro targets, and repeat items

Session cookies are persisted to `~/.local/share/cronometer-mcp/.session_cookies` so that subsequent invocations reuse the session without re-authenticating (Cronometer has aggressive login rate limiting).

### GWT Magic Values

The GWT protocol uses a permutation hash and header value that are baked into each Cronometer web deploy. These values are hardcoded in the client and **may break when Cronometer pushes a new build**.

Current values (as of February 2026):
- Permutation: `7B121DC5483BF272B1BC1916DA9FA963`
- Header: `2D6A926E3729946302DC68073CB0D550`

If authentication starts failing with GWT errors, these values likely need updating. You can find the current values by:

1. Opening Cronometer in your browser
2. Going to Developer Tools → Network tab
3. Looking for requests to `cronometer.com/cronometer/app`
4. Checking the `x-gwt-permutation` header and the payload structure

You can override them via the `CronometerClient` constructor:

```python
from cronometer_mcp import CronometerClient

client = CronometerClient(
    gwt_permutation="NEW_PERMUTATION_HASH",
    gwt_header="NEW_HEADER_VALUE",
)
```

## Python API

You can also use the client directly in Python:

```python
from datetime import date, timedelta
from cronometer_mcp import CronometerClient

client = CronometerClient()  # reads from env vars

# Get today's food log
foods = client.get_food_log()

# Get last 7 days of daily summaries
start = date.today() - timedelta(days=7)
summaries = client.get_daily_summary(start)

# Raw CSV export
csv_text = client.export_raw("exercises", start, date.today())

# Copy a day's diary entries
client.copy_day(date(2026, 3, 1), date(2026, 3, 8))

# Add a recurring food entry (every weekday)
client.add_repeat_item(
    food_source_id=12345,
    measure_id=0,        # universal gram-based measure
    quantity=200,
    food_name="Oatmeal",
    diary_group=1,       # 0-based wire index; 1 == Breakfast on a default account
    days_of_week=[1, 2, 3, 4, 5],
)

# Diary groups are user-configured - check what this account actually has
for g in client.diary_groups:
    print(g["wire_index"], g["name"], g["enabled"])

# Log a biometric
client.add_biometric("weight", 218.5, date.today())
```

## License

MIT
