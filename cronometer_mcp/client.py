"""Cronometer API client using the GWT-RPC protocol.

Authenticates via the web login flow, then exports nutrition data
(servings, daily summaries, exercises, biometrics, notes) as CSV.

NOTE: Cronometer has no public API. This client uses the same GWT-RPC
protocol as the web app. The GWT magic values (permutation hash, header)
may change when Cronometer deploys new builds. See README for details.
"""

import copy
import csv
import io
import json
import logging
import math
import os
import pickle
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from requests.cookies import CookieConflictError

from . import custom_foods as cf
from . import diary
from . import gwt_foods
from . import rest_foods
from . import targets as tg

logger = logging.getLogger(__name__)

# URLs
LOGIN_HTML_URL = "https://cronometer.com/login/"
LOGIN_API_URL = "https://cronometer.com/login"
GWT_BASE_URL = "https://cronometer.com/cronometer/app"
EXPORT_URL = "https://cronometer.com/export"

# Food search moved off GWT-RPC to a REST JSON API (observed 2026-08-19).
# The old findFoods RPC no longer exists: its FoodSearchTabSelection
# parameter type was removed from Cronometer's serialization policy, so
# calling it returns IncompatibleRemoteServiceException.
FOOD_SEARCH_URL = "https://cronometer.com/api/v3/user/{user_id}/food-search/string"
# Food details moved to REST too (observed 2026-12-05): the getFood RPC is gone
# from CronometerService and returns IncompatibleRemoteServiceException.
FOOD_URL = "https://cronometer.com/api/v3/food/{food_source_id}"
# Nutrient targets (read) and sex/birthday/pregnancy (write) are REST calls.
TARGETS_URL = "https://cronometer.com/api/v3/user/{user_id}/targets"
PROFILE_URL = "https://cronometer.com/api/v3/user/{user_id}/profile"
GWT_NOCACHE_JS_URL = "https://cronometer.com/cronometer/cronometer.nocache.js"
GWT_CACHE_JS_URL = "https://cronometer.com/cronometer/{permutation}.cache.js"

# Cronometer Gold exposes 8 diary group slots, settings keys DG01-DG08.
# Cronometer has a public request open to raise this; derive ranges from
# what is actually parsed rather than hardcoding 8 in more places.
DIARY_GROUP_SLOTS = 8

# GWT magic values — used as fallbacks if auto-discovery fails.
DEFAULT_GWT_CONTENT_TYPE = "text/x-gwt-rpc; charset=UTF-8"
DEFAULT_GWT_MODULE_BASE = "https://cronometer.com/cronometer/"
DEFAULT_GWT_PERMUTATION = "CBC38FBB0A1527BD5E68722DD9DABD27"
DEFAULT_GWT_HEADER = "76FC4464E20E53D16663AC9A96A486B3"

GWT_AUTHENTICATE = (
    "7|0|5|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "authenticate|java.lang.Integer/3438268394|"
    "1|2|3|4|1|5|5|-300|"
)

GWT_GENERATE_AUTH_TOKEN = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "generateAuthorizationToken|java.lang.String/2004016611|"
    "I|com.cronometer.shared.user.AuthScope/2065601159|"
    "{nonce}|1|2|3|4|4|5|6|6|7|8|{user_id}|3600|7|2|"
)

# DEAD: Cronometer removed the findFoods RPC (see FOOD_SEARCH_URL above).
# Kept for reference only - nothing calls this. Safe to delete.
GWT_FIND_FOODS = (
    "7|0|12|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "findFoods|java.lang.String/2004016611|"
    "I|[Lcom.cronometer.shared.foods.FoodSource;/3597302983|"
    "com.cronometer.shared.foods.FoodSearchTabSelection/1776179901|"
    "Z|{nonce}|{query}|"
    "com.cronometer.shared.foods.FoodSource/4236433762|"
    "1|2|3|4|8|5|5|6|7|6|5|8|9|10|11|{max_results}|7|1|12|0|0|0|8|0|0|"
)

GWT_REMOVE_SERVING = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "removeServing|java.lang.String/2004016611|"
    "J|I|{nonce}|1|2|3|4|3|5|6|7|8|{serving_id}|{user_id}|"
)

GWT_GET_ALL_MACRO_SCHEDULES = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getAllMacroSchedules|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_GET_DAILY_MACRO_TARGET_TEMPLATE = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getDailyMacroTargetTemplate|java.lang.String/2004016611|"
    "I|com.cronometer.shared.entries.models.Day/782579793|"
    "{nonce}|"
    "1|2|3|4|3|5|6|7|8|{user_id}|7|{day}|{month}|{year}|"
)

GWT_UPDATE_DAILY_TARGET_TEMPLATE = (
    "7|0|12|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "updateDailyTargetTemplate|java.lang.String/2004016611|"
    "I|com.cronometer.shared.targets.models.MacroTargetTemplate/3691130822|"
    "{nonce}|"
    "java.lang.Boolean/476441737|"
    "java.lang.Double/858496421|"
    "com.cronometer.shared.entries.models.Day/782579793|"
    "{template_name}|"
    "1|2|3|4|3|5|6|7|8|{user_id}|"
    "7|9|0|10|{carbs}|0|11|{day}|{month}|{year}|"
    "10|{calories}|10|{fat}|0|1|0|0|0|12|10|{protein}|0|"
)

GWT_GET_MACRO_TARGET_TEMPLATES = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getMacroTargetTemplates|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_SAVE_MACRO_SCHEDULE = (
    "7|0|9|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "saveMacroSchedule|java.lang.String/2004016611|"
    "I|com.cronometer.shared.targets.DayOfWeek/913617675|"
    "{nonce}|"
    "com.cronometer.shared.targets.DayOfWeek$DayOfWeekEnum/3974900421|"
    "1|2|3|4|4|5|6|7|6|8|{user_id}|7|9|{day_of_week}|{template_id}|"
)

GWT_DELETE_MACRO_TARGET_TEMPLATE = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "deleteMacroTargetTemplate|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|3|5|6|6|7|{user_id}|{template_id}|"
)

# --- Biometric GWT templates ---

GWT_GET_RECENT_BIOMETRICS = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getRecentBiometrics|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_REMOVE_MEASUREMENT = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "removeMeasurement|java.lang.String/2004016611|"
    "J|I|{nonce}|"
    "1|2|3|4|3|5|6|7|8|{biometric_id}|{user_id}|"
)

# add_biometric's metric types: (metric id, default unit). Values are stored
# in the unit given by the entry's unit_id (see get_metrics for each metric's units).
_BIOMETRIC_TYPES = {
    "weight": (1, "lbs"),
    "heart_rate": (3, "bpm"),
    "blood_glucose": (6, "mg/dL"),
    "body_fat": (8, "%"),
}

# --- Fasting GWT templates ---

GWT_GET_USER_FASTS = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getUserFasts|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_GET_USER_FASTS_FOR_RANGE = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getUserFastsForRange|java.lang.String/2004016611|"
    "I|com.cronometer.shared.entries.models.Day/782579793|"
    "{nonce}|"
    "1|2|3|4|4|5|6|7|7|8|{user_id}|"
    "7|{start_day}|{start_month}|{start_year}|"
    "7|{end_day}|{end_month}|{end_year}|"
)

GWT_GET_FASTING_STATS = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getFastingStats|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_DELETE_FAST = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "deleteFast|java.lang.String/2004016611|"
    "I|java.lang.Integer/3438268394|"
    "{nonce}|"
    "1|2|3|4|4|5|6|6|7|8|{user_id}|{fast_id}|0|"
)

GWT_CANCEL_FAST_KEEP_SERIES = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "cancelFastAndKeepSeries|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|3|5|6|6|7|{user_id}|{fast_id}|"
)

# --- Diary operations GWT templates ---

GWT_COPY_DAY = (
    "7|0|8|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "copyDay|java.lang.String/2004016611|"
    "I|com.cronometer.shared.entries.models.Day/782579793|"
    "{nonce}|"
    "1|2|3|4|4|5|6|7|7|8|{user_id}|"
    "7|{src_day}|{src_month}|{src_year}|"
    "7|{dst_day}|{dst_month}|{dst_year}|"
)

GWT_SET_DAY_COMPLETE = (
    "7|0|9|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "setDayComplete|java.lang.String/2004016611|"
    "I|com.cronometer.shared.entries.models.Day/782579793|"
    "java.lang.Boolean/476441737|"
    "{nonce}|"
    "1|2|3|4|4|5|6|7|8|9|{user_id}|"
    "7|{day}|{month}|{year}|{complete}|"
)

# --- Repeat item GWT templates ---

GWT_GET_REPEATED_ITEMS = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "getRepeatedItems|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|2|5|6|7|{user_id}|"
)

GWT_ADD_REPEAT_ITEM = (
    "7|0|11|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "addRepeatItem|java.lang.String/2004016611|"
    "I|com.cronometer.shared.repeatitems.RepeatItem/477684891|"
    "{nonce}|"
    "java.util.ArrayList/4159755760|"
    "java.lang.Integer/3438268394|"
    "{food_name}|"
    "1|2|3|4|3|5|6|7|8|{user_id}|7|{quantity}|"
    "9|{day_count}|{day_entries}|"
    "0|11|{diary_group}|0|{food_source_id}|{food_id}|0|"
)

GWT_DELETE_REPEAT_ITEM = (
    "7|0|7|https://cronometer.com/cronometer/|"
    "{gwt_header}|"
    "com.cronometer.shared.rpc.CronometerService|"
    "deleteRepeatItem|java.lang.String/2004016611|"
    "I|{nonce}|"
    "1|2|3|4|3|5|6|6|7|{user_id}|{repeat_item_id}|"
)


# US ordering (getAllMacroSchedules) to ISO ordering (saveMacroSchedule)
# getAllMacroSchedules: 0=Sun, 1=Mon, ..., 6=Sat
# saveMacroSchedule:   0=Mon, 1=Tue, ..., 6=Sun
_US_TO_ISO_DOW = {0: 6, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5}

EXPORT_TYPES = {
    "servings": "servings",
    "daily_summary": "dailySummary",
    "exercises": "exercises",
    "biometrics": "biometrics",
    "notes": "notes",
}


# (connect, read) seconds. Tool calls run one at a time (see server.py), so a
# request that never returns would otherwise block every other tool.
REQUEST_TIMEOUT = (10, 60)


class SessionExpiredError(RuntimeError):
    """Cronometer rejected the session (expired or logged out server-side)."""


class DiaryGroupsUnreadable(RuntimeError):
    """The response carries diary group settings that could not be parsed.

    Distinct from an account with no group settings: falling back to the
    default meals here could enable a disabled group or rename one.
    """


_USER_ID = object()  # placeholder in _food_rpc params


class FoodInUseError(RuntimeError):
    """A custom food is used elsewhere and the caller hasn't said how to save it."""

    def __init__(self, food_id: int, usage: dict):
        self.food_id = food_id
        self.usage = usage
        super().__init__(
            f"Food {food_id} is used in {usage['diary_servings']} diary serving(s), "
            f"{usage['recipes']} recipe(s) and {usage['meals']} meal(s). Pass "
            "update_logged_entries=True to change it everywhere (same id), or False "
            "to save the changes as a new copy and leave past entries alone."
        )


class _GwtReader:
    """Read a GWT-RPC //OK response object by object, the way GWT does.

    Tokens are consumed from the end. An object is a type ref (1-based into
    the string table) followed by its fields, a negative back-reference to an
    object already read, or a bare 0 for null. Only the types the macro target
    responses use are known; anything else raises rather than guessing.

    Position-based parsing broke on real data: an unset macro is a null, so
    "the first four floats" shifted or came up short (issue #5).
    """

    def __init__(self, raw: str):
        self.raw = raw
        if not raw.startswith("//OK[") or not raw.endswith(",0,7]"):
            self.fail("not a GWT-RPC success response")
        self.strings = CronometerClient._extract_gwt_string_table(raw)
        self.tokens = CronometerClient._tokenize_gwt_data(raw, self.strings)
        self.seen: list = []

    def fail(self, why: str):
        raise ValueError(f"Could not parse GWT response ({why}): {self.raw[:300]}")

    def next(self):
        if not self.tokens:
            self.fail("ran out of tokens")
        return self.tokens.pop()

    def string(self) -> str | None:
        ref = self.next()
        return self.strings[ref - 1] if ref else None

    def object(self):
        ref = self.next()
        if ref == 0:
            return None
        if ref < 0:
            return self.seen[-ref - 1]
        if not isinstance(ref, int) or ref > len(self.strings):
            self.fail(f"bad type ref {ref!r}")
        slot = len(self.seen)
        self.seen.append(None)
        self.seen[slot] = self._read(self.strings[ref - 1].split("/")[0])
        return self.seen[slot]

    def done(self) -> None:
        if self.tokens:
            self.fail(f"{len(self.tokens)} unread tokens")

    def _read(self, type_name: str):
        short = type_name.rsplit(".", 1)[-1]
        if type_name in ("java.lang.Boolean", "java.lang.Integer") or short.endswith("Enum"):
            return int(self.next())
        if type_name == "java.lang.Double":
            return float(self.next())
        if type_name == "java.util.ArrayList":
            return [self.object() for _ in range(self.next())]
        if short == "Day":
            day, month, year = self.next(), self.next(), self.next()
            return date(year, month, day)
        if short == "DayOfWeek":
            return self.object()
        if short == "MacroSchedule":
            return {"day_of_week": self.object(), "template": self.object()}
        if short == "MacroTargetTemplate":
            return self._macro_target_template()
        self.fail(f"unexpected type {type_name}")

    def _macro_target_template(self) -> dict:
        # Field order cross-checked against the saveMacroTargetTemplate payload
        # and five live templates. Unnamed fields are always null/0 in practice.
        self.object()                       # Boolean flag
        carbs = self.object()
        self.object()                       # Double, unused
        self.object()                       # Day (daily targets only)
        calories = self.object()
        fat = self.object()
        self.object()                       # Double, unused
        self.next()                         # int flag
        template_id = self.object()
        self.string()                       # program, e.g. "Rigorous"
        mode = self.next()                  # how protein/fat/carbs are given
        name = self.string()
        protein = self.object()
        self.object()                       # Double, unused
        return {
            "template_id": template_id or 0,
            "template_name": name or "",
            **macro_values(mode, protein, fat, carbs),
            "calories": calories,
        }


# A MacroTargetTemplate's mode: grams, or percent of the day's energy target
# (the web app's "Ratios"; its calories are then unset).
MACRO_UNITS = {0: "grams", 6: "percent_of_energy"}
_MACRO_SUFFIX = {"grams": "_g", "percent_of_energy": "_pct"}


def macro_values(mode, protein, fat, carbs) -> dict:
    """protein/fat/carbs keyed by their unit: protein_g in grams mode,
    protein_pct in ratio mode, and macro_units naming the unit."""
    units = MACRO_UNITS.get(mode, f"unknown mode {mode}")
    suffix = _MACRO_SUFFIX.get(units, "")
    return {"macro_units": units, "protein" + suffix: protein,
            "fat" + suffix: fat, "carbs" + suffix: carbs}


MACRO_KEYS = ("macro_units", "protein_g", "fat_g", "carbs_g",
              "protein_pct", "fat_pct", "carbs_pct", "protein", "fat", "carbs")


def macro_fields(template: dict) -> dict:
    """The macro keys present in a parsed template, in a stable order."""
    return {k: template[k] for k in MACRO_KEYS if k in template}


class CronometerClient:
    """Client for the Cronometer GWT-RPC API.

    Credentials are read from CRONOMETER_USERNAME and CRONOMETER_PASSWORD
    environment variables, or can be passed directly.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        gwt_permutation: str | None = None,
        gwt_header: str | None = None,
    ):
        self.username = username or os.environ.get("CRONOMETER_USERNAME", "")
        self.password = password or os.environ.get("CRONOMETER_PASSWORD", "")
        self.gwt_permutation = gwt_permutation or DEFAULT_GWT_PERMUTATION
        self.gwt_header = gwt_header or DEFAULT_GWT_HEADER

        if not self.username or not self.password:
            raise ValueError(
                "Cronometer credentials required. Set CRONOMETER_USERNAME and "
                "CRONOMETER_PASSWORD environment variables, or pass them directly."
            )

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "cronometer-mcp/0.1"})
        self.nonce: str | None = None
        self.user_id: str | None = None
        self._authenticated = False
        self._diary_groups: list[dict] | None = None
        self._cookie_path = Path(
            os.environ.get("CRONOMETER_DATA_DIR", Path.home() / ".local" / "share" / "cronometer-mcp")
        ) / ".session_cookies"

    def _get_anticsrf(self) -> str:
        """Step 1: Fetch the login page and extract the anti-CSRF token."""
        resp = self.session.get(LOGIN_HTML_URL, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        match = re.search(r'name="anticsrf"\s+value="([^"]+)"', resp.text)
        if not match:
            raise RuntimeError("Could not find anti-CSRF token on login page")
        return match.group(1)

    def _login(self, anticsrf: str) -> None:
        """Step 2: POST credentials to the login endpoint."""
        resp = self.session.post(
            LOGIN_API_URL,
            data={
                "anticsrf": anticsrf,
                "username": self.username,
                "password": self.password,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        result = resp.json()
        if result.get("error"):
            raise RuntimeError(f"Login failed: {result['error']}")
        if not (result.get("success") or result.get("redirect")):
            raise RuntimeError(f"Login failed: unexpected response {result}")

        # Extract sesnonce cookie
        self.nonce = self._cookie_value("sesnonce")
        if not self.nonce:
            raise RuntimeError("Login succeeded but no sesnonce cookie received")
        logger.info("Login successful")

    def _discover_gwt_hashes(self) -> None:
        """Discover current GWT permutation and header hashes.

        Fetches the GWT bootstrap JS to get the permutation hash, then
        fetches the compiled cache.js to extract the serialization policy
        hash (GWT header) for the 'app' endpoint.

        Falls back to the hardcoded defaults if discovery fails.
        """
        try:
            # Step 1: Get permutation hash from nocache.js
            resp = self.session.get(GWT_NOCACHE_JS_URL, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            perm_match = re.search(r"='([A-F0-9]{32})'", resp.text)
            if not perm_match:
                logger.warning("Could not extract permutation hash; using default")
                return
            permutation = perm_match.group(1)

            # Step 2: Get GWT header from the compiled cache.js
            cache_url = GWT_CACHE_JS_URL.replace("{permutation}", permutation)
            resp = self.session.get(cache_url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            # The 'app' endpoint hash appears as: 'app','<32-HEX>'
            header_match = re.search(
                r"'app','([A-F0-9]{32})'", resp.text
            )
            if not header_match:
                logger.warning(
                    "Could not extract GWT header from cache.js; using default"
                )
                # Still update permutation even if header extraction fails
                self.gwt_permutation = permutation
                return

            self.gwt_permutation = permutation
            self.gwt_header = header_match.group(1)
            logger.info(
                "GWT hashes discovered: permutation=%s, header=%s",
                self.gwt_permutation,
                self.gwt_header,
            )
        except Exception:
            logger.warning(
                "GWT hash discovery failed; using defaults", exc_info=True
            )

    def _gwt_authenticate(self) -> None:
        """Step 3: GWT authentication to get user ID."""
        body = GWT_AUTHENTICATE.replace("{gwt_header}", self.gwt_header)
        resp = self.session.post(
            GWT_BASE_URL,
            data=body,
            headers={
                "content-type": DEFAULT_GWT_CONTENT_TYPE,
                "x-gwt-module-base": DEFAULT_GWT_MODULE_BASE,
                "x-gwt-permutation": self.gwt_permutation,
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()

        match = re.search(r"OK\[(\d+),", resp.text)
        if not match:
            raise RuntimeError(
                f"GWT authenticate failed to extract user ID. "
                f"Response: {resp.text[:200]}"
            )
        self.user_id = match.group(1)

        # The settings map in this same response carries the user's diary
        # groups. Parse it here so the fresh-login path costs no extra call.
        # Unreadable groups must not fail the login: leave them unfetched so
        # diary_groups re-fetches and raises on first use.
        try:
            self._diary_groups = self._parse_diary_groups(resp.text)
        except DiaryGroupsUnreadable:
            logger.warning("Diary group settings unreadable", exc_info=True)
            self._diary_groups = None

        # Update nonce from cookies
        new_nonce = self._cookie_value("sesnonce")
        if new_nonce:
            self.nonce = new_nonce
        logger.info("GWT auth successful, user_id=%s", self.user_id)

    def _generate_auth_token(self) -> str:
        """Step 4: Generate a short-lived auth token for export requests."""
        body = GWT_GENERATE_AUTH_TOKEN.replace("{gwt_header}", self.gwt_header)
        body = body.replace("{nonce}", self.nonce or "")
        body = body.replace("{user_id}", self.user_id or "")

        resp = self.session.post(
            GWT_BASE_URL,
            data=body,
            headers={
                "content-type": DEFAULT_GWT_CONTENT_TYPE,
                "x-gwt-module-base": DEFAULT_GWT_MODULE_BASE,
                "x-gwt-permutation": self.gwt_permutation,
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()

        # A dead session still returns HTTP 200, with a GWT exception payload:
        #   //EX[2,1,["...NotLoggedInException/844385496","Invalid or expired
        #   session"],0,7]
        # The regex below would happily extract the exception class name as the
        # "token", so _restore_session() would treat a dead session as valid and
        # every later export would 403. Reject //EX before parsing.
        if resp.text.lstrip().startswith("//EX"):
            raise SessionExpiredError(
                f"Session rejected while generating auth token: {resp.text[:200]}"
            )

        match = re.search(r'"([^"]+)"', resp.text)
        if not match:
            raise RuntimeError(
                f"Failed to extract auth token. Response: {resp.text[:200]}"
            )
        token = match.group(1)
        logger.info("Auth token generated")
        return token

    def _cookie_value(self, name: str) -> str | None:
        """Read a cookie, tolerating duplicates.

        _save_session() flattens the jar with get_dict(), which drops the
        domain, so _restore_session() re-adds cookies with domain "". Once the
        server then sets its own domain-scoped copy, the jar holds two cookies
        of the same name and requests' cookies.get() raises
        CookieConflictError.

        That mattered: the raise aborted the session-nonce refresh, leaving a
        stale nonce behind, and every later GWT call failed with
        NotLoggedInException. Prefer the most recently set value.
        """
        try:
            value = self.session.cookies.get(name)
        except CookieConflictError:
            value = None
        if value is not None:
            return value
        values = [c.value for c in self.session.cookies if c.name == name]
        return values[-1] if values else None

    def _save_session(self) -> None:
        """Persist session cookies and auth state to disk."""
        self._cookie_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "cookies": self.session.cookies.get_dict(),
            "nonce": self.nonce,
            "user_id": self.user_id,
            "gwt_permutation": self.gwt_permutation,
            "gwt_header": self.gwt_header,
        }
        self._cookie_path.write_bytes(pickle.dumps(data))
        logger.debug("Session saved to %s", self._cookie_path)

    def _restore_session(self) -> bool:
        """Try to restore a previous session from disk. Returns True if valid."""
        if not self._cookie_path.exists():
            return False
        try:
            data = pickle.loads(self._cookie_path.read_bytes())
            for k, v in data["cookies"].items():
                self.session.cookies.set(k, v)
            self.nonce = data["nonce"]
            self.user_id = data["user_id"]
            self.gwt_permutation = data.get("gwt_permutation", self.gwt_permutation)
            self.gwt_header = data.get("gwt_header", self.gwt_header)
            # Validate with a lightweight GWT call (generateAuthToken)
            self._discover_gwt_hashes()
            token = self._generate_auth_token()
            if token:
                logger.info("Restored saved session")
                return True
        except Exception:
            pass

        self._discard_session()
        return False

    def _discard_session(self) -> None:
        """Forget a dead session: cookies, auth state and the saved pickle.

        Drop the dead cookies as well as the pickle. Leaving them on the
        session poisons the fresh login that follows: Cronometer serves
        /login/ differently to a request carrying a stale session cookie, and
        the anti-CSRF token is missing from that variant.
        """
        self.session.cookies.clear()
        self.nonce = None
        self.user_id = None
        self._diary_groups = None
        self._cookie_path.unlink(missing_ok=True)

    def _reauthenticate(self) -> None:
        """Replace a session that died mid-process with a fresh login.

        authenticate() caches success for the life of the process, so without
        this a session expiring server-side breaks every call until restart.
        """
        logger.info("Session expired; logging in again")
        self._authenticated = False
        self._discard_session()
        self.authenticate()

    def authenticate(self) -> None:
        """Full authentication flow: discover hashes, login, GWT auth."""
        if self._authenticated:
            return
        if self._restore_session():
            self._authenticated = True
            return
        self._discover_gwt_hashes()
        anticsrf = self._get_anticsrf()
        self._login(anticsrf)
        self._gwt_authenticate()
        self._authenticated = True
        self._save_session()

    def export_raw(
        self,
        export_type: str,
        start: date | None = None,
        end: date | None = None,
    ) -> str:
        """Export raw CSV data from Cronometer.

        Args:
            export_type: One of 'servings', 'daily_summary', 'exercises',
                        'biometrics', 'notes'.
            start: Start date (defaults to today).
            end: End date (defaults to today).

        Returns:
            Raw CSV text.
        """
        self.authenticate()
        try:
            token = self._generate_auth_token()
        except SessionExpiredError:
            self._reauthenticate()
            token = self._generate_auth_token()

        if start is None:
            start = date.today()
        if end is None:
            end = date.today()

        generate_value = EXPORT_TYPES.get(export_type, export_type)

        resp = self.session.get(
            EXPORT_URL,
            params={
                "nonce": token,
                "generate": generate_value,
                "start": start.strftime("%Y-%m-%d"),
                "end": end.strftime("%Y-%m-%d"),
            },
            headers={
                "sec-fetch-dest": "document",
                "sec-fetch-mode": "navigate",
                "sec-fetch-site": "same-origin",
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        # The CSV is UTF-8, but requests decodes text/* without a charset as ISO-8859-1.
        resp.encoding = "utf-8"
        return resp.text

    def export_parsed(
        self,
        export_type: str,
        start: date | None = None,
        end: date | None = None,
    ) -> list[dict]:
        """Export and parse CSV data into a list of dicts.

        Args:
            export_type: One of 'servings', 'daily_summary', 'exercises',
                        'biometrics', 'notes'.
            start: Start date (defaults to today).
            end: End date (defaults to today).

        Returns:
            List of dicts, one per CSV row.
        """
        raw = self.export_raw(export_type, start, end)
        reader = csv.DictReader(io.StringIO(raw))
        return list(reader)

    def _gwt_post(self, body: str) -> str:
        """POST a GWT-RPC payload and return the raw response text.

        Raises RuntimeError if the response does not start with '//OK'.
        A NotLoggedInException triggers one fresh login and one retry. Callers
        bake self.nonce into the body, so the retry swaps in the new nonce;
        resending the dead one would just be rejected again. The nonce is its
        own pipe-delimited field, so match it whole: user text (a template
        name, say) may not be rewritten.
        """
        sent_nonce = self.nonce
        for attempt in range(2):
            resp = self.session.post(
                GWT_BASE_URL,
                data=body,
                headers={
                    "content-type": DEFAULT_GWT_CONTENT_TYPE,
                    "x-gwt-module-base": DEFAULT_GWT_MODULE_BASE,
                    "x-gwt-permutation": self.gwt_permutation,
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            if resp.text.startswith("//OK"):
                return resp.text
            if attempt or "NotLoggedInException" not in resp.text:
                break
            self._reauthenticate()
            if sent_nonce:
                body = body.replace(f"|{sent_nonce}|", f"|{self.nonce}|", 1)
        raise RuntimeError(
            f"GWT-RPC call failed. Response: {resp.text[:300]}"
        )

    @staticmethod
    def _parse_find_foods(raw: str) -> list[dict]:
        """DEAD: parser for the removed findFoods RPC. Nothing calls this.

        Retained only because it documents the GWT string-table decoding
        approach. Food search now goes through FOOD_SEARCH_URL.
        """
        """Parse a GWT-RPC findFoods response into structured food records.

        The GWT-RPC wire format encodes all strings in a string table at the
        end of the response; the data section contains integer tokens that
        reference that table by 1-based index.  Each SearchHit occupies a
        fixed-width slot in the token stream:

            score, flags, name_ref, food_id, measure_desc_ref, locale_ref,
            food_source_id, popularity, keywords_ref, <SearchHit type ref>

        We locate every occurrence of the SearchHit type-index value in the
        token list and read the nine tokens that precede it.

        Args:
            raw: Raw ``//OK[...]`` GWT-RPC response string.

        Returns:
            List of dicts with keys ``food_id``, ``food_source_id``, ``name``,
            ``measure_desc``, and ``score``.  Returns an empty list when the
            response contains no results or cannot be parsed.

        Raises:
            ValueError: If the response does not match the expected GWT-RPC
                        envelope format.

        Example::

            results = CronometerClient._parse_find_foods(raw_gwt_response)
            # [{"food_id": 1072102, "food_source_id": 464674,
            #   "name": "Egg, whole, cooked, hard-boiled",
            #   "measure_desc": "1 large - 50g", "score": 100}, ...]
        """
        raw = raw.strip()
        if not raw.startswith("//OK["):
            raise ValueError(
                f"Unexpected GWT-RPC response format: {raw[:100]!r}"
            )

        # The response ends with ],0,7] — the ']' closes the embedded string
        # table array, then ',0,7]' closes the outer //OK[ envelope.
        closing = ",0,7]"
        if not raw.endswith(closing):
            raise ValueError(
                f"Response does not end with expected closing ',0,7]': "
                f"{raw[-40:]!r}"
            )

        # Locate the string table JSON array by scanning backwards from the
        # ']' that closes it (immediately before ',0,7]').
        # Must skip brackets inside quoted strings (e.g. Java array type
        # descriptors like "[Lcom.cronometer...").
        st_close = len(raw) - len(closing) - 1  # index of ']' closing str table
        depth = 1
        pos = st_close - 1
        in_string = False
        while pos >= 0 and depth > 0:
            ch = raw[pos]
            if ch == '"' and (pos == 0 or raw[pos - 1] != "\\"):
                in_string = not in_string
            elif not in_string:
                if ch == "]":
                    depth += 1
                elif ch == "[":
                    depth -= 1
            pos -= 1
        st_open = pos + 1  # index of '[' opening the string table

        string_table: list[str] = json.loads(raw[st_open : st_close + 1])

        # Find the 1-based indices of key classes in the string table.
        searchhit_type_idx: int | None = None
        foodsource_type_idx: int | None = None
        foodtype_type_idx: int | None = None
        for idx, entry in enumerate(string_table):
            # Skip Java array type descriptors (e.g. "[Lcom.cronometer...;/...")
            # — we only want the actual class, not the array-of-class type.
            if entry.startswith("["):
                continue
            if "SearchHit" in entry and searchhit_type_idx is None:
                searchhit_type_idx = idx + 1  # GWT uses 1-based references
            elif "FoodSource" in entry and foodsource_type_idx is None:
                foodsource_type_idx = idx + 1
            elif "FoodType" in entry and foodtype_type_idx is None:
                foodtype_type_idx = idx + 1

        if searchhit_type_idx is None:
            # No SearchHit class in the string table → zero results.
            return []

        # Helper: resolve a 1-based string table reference to its string value.
        def _resolve(ref: int) -> str | None:
            if 1 <= ref <= len(string_table):
                return string_table[ref - 1]
            return None

        # Tokenise the data section (between '//OK[' and the string table).
        # All tokens in a findFoods data section are plain integers.
        # '//OK[' is 5 characters, so data starts at index 5.
        data_section = raw[5:st_open].rstrip(",")
        if not data_section:
            return []

        tokens: list[int] = []
        for part in data_section.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                tokens.append(int(part))
            except ValueError:
                # Unexpected non-integer token; insert a sentinel that will
                # never match a valid type index so scanning continues safely.
                tokens.append(-(10 ** 9))

        # Scan for SearchHit type-index occurrences.
        # Each hit has exactly 9 fields before the type ref:
        #
        #   i-9  score          (relevance, e.g. 1918)
        #   i-8  flags          (always 0)
        #   i-7  name_ref       (1-based string table index)
        #   i-6  food_id        (raw integer, e.g. 1072101)
        #   i-5  measure_desc_ref (1-based string table index)
        #   i-4  locale_ref     (1-based string table index, e.g. → "en")
        #   i-3  food_source_id (raw integer, e.g. 464674)
        #   i-2  popularity     (usage count, not returned to caller)
        #   i-1  keywords_ref   (1-based string table index, not returned)
        #   i    <SearchHit type ref>
        #
        # FoodSource/FoodType enum data appears in separate token blocks
        # between SearchHit records, NOT immediately after the type ref.
        results: list[dict] = []
        for i, token in enumerate(tokens):
            if token != searchhit_type_idx:
                continue
            if i < 9:
                continue

            score = tokens[i - 9]
            # tokens[i - 8] is flags (always 0; not validated here)
            name_ref = tokens[i - 7]
            food_id = tokens[i - 6]
            measure_desc_ref = tokens[i - 5]
            # tokens[i - 4] is locale_ref (not returned)
            food_source_id = tokens[i - 3]
            # tokens[i - 2] is popularity (not returned)
            # tokens[i - 1] is keywords_ref (not returned)

            name = _resolve(name_ref)
            if name is None:
                continue
            # Skip refs that resolve to GWT class descriptors (e.g.
            # "com.cronometer...", "java.util...", "[Lcom...") — indicates a
            # false positive where a stray integer matched the type index.
            if "/" in name and ("." in name.split("/")[0]):
                continue

            measure_desc = _resolve(measure_desc_ref) or ""

            results.append(
                {
                    "food_id": food_id,
                    "food_source_id": food_source_id,
                    "name": name,
                    "measure_desc": measure_desc,
                    "score": score,
                }
            )

        return results

    def find_foods(self, query: str, max_results: int = 50) -> list[dict]:
        """Search Cronometer's food database via the REST food-search API.

        Backed by FOOD_SEARCH_URL, not GWT-RPC: Cronometer removed the findFoods
        RPC, so the old pipe-delimited path can no longer work.

        Args:
            query: Search term.  The Cronometer web app uppercases queries
                   before sending; this method does the same automatically.
            max_results: Maximum number of results to return (default 50).
                         The web app uses 50 for typeahead, 250 for a full
                         search.

        Returns:
            List of dicts, each with keys:

            - ``food_id`` (int): Numeric food identifier. Pass to add_serving.
            - ``food_source_id`` (int): Source database identifier. Pass to
              add_serving and get_food.
            - ``name`` (str): Food name as stored in Cronometer.
            - ``measure_desc`` (str): Default measure description
              (e.g. ``"1 large - 50g"``).
            - ``score`` (int): Relevance score from the search engine.
            - ``source`` (str): Origin database (``NCCDB``, ``USDA``, ``CRDB``,
              ``FDCBranded``, ...). Useful for picking a canonical entry when
              several databases carry the same food.
            - ``type`` (str): ``FOOD``, ``RECIPE`` or similar.

            Unlike the old RPC, this returns both ids, so a follow-up get_food()
            call is no longer needed just to resolve food_id.
        """
        self.authenticate()  # sets user_id, which the URL needs
        hits = self._rest_get_json(
            FOOD_SEARCH_URL.format(user_id=self.user_id),
            params={
                "query": query.upper(),
                "maxResults": max_results,
                "sources": "All",
                "categoryId": 0,
                "selectedTab": "ALL",
                "type": "All",
            },
        )
        return [self._map_search_hit(hit) for hit in hits]

    def _rest_get_json(self, url: str, params: dict | None = None):
        """GET a cookie-authenticated REST endpoint and return its JSON.

        Logs in again once on 401/403 or on a 200 that is not JSON (an
        expired session can land on the login page after a redirect).
        """
        self.authenticate()
        for attempt in range(2):
            resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code in (401, 403) and not attempt:
                self._reauthenticate()
                continue
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError:
                if not attempt:
                    self._reauthenticate()
                    continue
                raise RuntimeError(
                    f"Cronometer response from {url} is not JSON, even after "
                    f"logging in again (landed on {getattr(resp, 'url', url)})."
                ) from None

    @staticmethod
    def _map_search_hit(hit: dict) -> dict:
        """Map one REST food-search hit onto the find_foods() contract.

        Careful with the id fields: the REST payload's ``measureId`` is what the
        rest of this client calls ``food_id``, and its ``id`` is
        ``food_source_id``. Verified against a known food (Safe Catch tuna =
        food_source_id 24272784 / food_id 66395420). Taking ``measureId`` to be
        a measure id would silently produce unusable diary entries.
        """
        return {
            "food_id": hit.get("measureId"),
            "food_source_id": hit.get("id"),
            "name": hit.get("name", ""),
            "measure_desc": hit.get("measureDisplayName", ""),
            "score": hit.get("score", 0),
            "source": hit.get("source", ""),
            "type": hit.get("type", ""),
        }

    # ------------------------------------------------------------------
    # Diary groups
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_diary_groups(raw: str) -> list[dict]:
        """Extract the user's diary groups from an authenticate() response.

        Cronometer Gold exposes 8 diary group slots. They arrive as settings
        keys ``DG01``-``DG08`` (display names) alongside ``DG01ON``-``DG08ON``
        (optional enable flags), inside the settings map the authenticate call
        returns. An omitted enable flag leaves the named slot enabled.

        The wire ``diary_group`` value used by updateDiary is **0-based** over
        those slots, so ``DG01`` is wire index 0. On a default account the four
        standard meals occupy DG02-DG05, which is why the legacy hardcoded map
        (breakfast=1 ... snacks=4) was correct.

        Encoding note: the settings map is a flat ``type_ref, string_ref``
        stream in which **the value precedes its key**. So for a key token at
        position ``p``, the value is the string token at ``p - 2``. Do not try
        to read the value *after* the key, and do not rely on the two strings
        being adjacent in the string table — that holds only for values unique
        to one key, and breaks for the shared "true"/"false" flag values.

        Returns:
            List of dicts ordered by wire index, each with ``wire_index``
            (int), ``settings_key`` (str), ``name`` (str) and ``enabled``
            (bool). Empty list if the response carries no DG keys.

        Raises:
            DiaryGroupsUnreadable: DG keys are present but cannot be read.
        """
        dg_keys = [
            f"DG{slot:02d}{suffix}"
            for slot in range(1, DIARY_GROUP_SLOTS + 1)
            for suffix in ("", "ON")
        ]
        try:
            table = CronometerClient._extract_gwt_string_table(raw)
        except Exception:
            if '"DG0' in raw:
                raise DiaryGroupsUnreadable("string table unreadable")
            return []
        if not table:
            return []

        ref_of = {s: str(i + 1) for i, s in enumerate(table)}
        if not any(k in ref_of for k in dg_keys):
            return []
        body = raw[: raw.rindex('["')]
        tokens = [tok for tok in body.split(",") if tok.strip()]

        string_type = next(
            (ref_of[s] for s in table if s.startswith("java.lang.String/")), None
        )
        if string_type is None:
            raise DiaryGroupsUnreadable("no java.lang.String type in the response")

        positions: dict[str, list[int]] = {}
        for pos, tok in enumerate(tokens):
            positions.setdefault(tok, []).append(pos)

        def occurrences(key: str) -> list[int]:
            return positions.get(ref_of.get(key, ""), [])

        def is_entry_key(pos: int) -> bool:
            # A [String, value, String, key] settings entry.
            return (
                pos >= 3
                and tokens[pos - 1] == string_type
                and tokens[pos - 3] == string_type
                and tokens[pos - 2].isdigit()
            )

        # Settings entries are four tokens wide, so every real key sits at the
        # same position mod 4. A value that happens to equal a DG key (a group
        # renamed "DG06") also looks like an entry key, but two tokens off that
        # phase. Take the phase most DG keys agree on; a tie is unreadable.
        phases = Counter(
            pos % 4 for k in dg_keys for pos in occurrences(k) if is_entry_key(pos)
        ).most_common(2)
        if not phases or (len(phases) == 2 and phases[0][1] == phases[1][1]):
            raise DiaryGroupsUnreadable("settings entry phase undecidable")
        phase = phases[0][0]

        def lookup(key: str) -> tuple[set[str | None], bool]:
            """The key's settings values, and whether any occurrence is unexplained."""
            values: set[str | None] = set()
            unexplained = False
            for pos in occurrences(key):
                if pos % 4 == phase and is_entry_key(pos):
                    i = int(tokens[pos - 2])
                    values.add(table[i - 1] if 0 < i <= len(table) else None)
                elif not (pos % 4 == (phase + 2) % 4 and tokens[pos - 1] == string_type):
                    unexplained = True  # not another entry's value either
            return values, unexplained

        groups = []
        for slot in range(1, DIARY_GROUP_SLOTS + 1):
            key = f"DG{slot:02d}"
            names, _ = lookup(key)
            if len(names) != 1 or None in names:
                continue
            flags, unexplained = lookup(f"{key}ON")
            groups.append({
                "wire_index": slot - 1,
                "settings_key": key,
                "name": names.pop(),
                # Only a flag missing from the response means enabled; one that
                # is unreadable or conflicting stays disabled (fail closed).
                "enabled": flags == {"true"} or (not flags and not unexplained),
            })
        if not groups:
            raise DiaryGroupsUnreadable("DG settings present but no group parsed")
        return groups

    def _fetch_diary_groups(self) -> list[dict]:
        """Re-issue authenticate() purely to read the settings map."""
        body = GWT_AUTHENTICATE.replace("{gwt_header}", self.gwt_header)
        # Through _gwt_post so a dead session is re-established; parsed
        # directly, its //EX payload reads as "no groups" and the account's
        # custom groups silently fall back to the defaults.
        raw = self._gwt_post(body)

        # This call rotates the session nonce server-side. Without picking the
        # new one up, self.nonce goes stale and the next GWT write fails with
        # NotLoggedInException even though the session is perfectly alive.
        new_nonce = self._cookie_value("sesnonce")
        if new_nonce:
            self.nonce = new_nonce

        return self._parse_diary_groups(raw)

    @property
    def diary_groups(self) -> list[dict]:
        """The user's diary groups, ordered by wire index.

        Populated from the authenticate response, which the client already
        receives on login — no extra round-trip on the fresh-login path. A
        restored session fetches lazily on first access, so callers that never
        touch diary groups never pay for it.

        Falls back to the four default meals at wire 1-4 only when the
        response carries no DG settings at all. DG settings that are present
        but unreadable raise DiaryGroupsUnreadable instead (not cached, so the
        next access retries): the defaults could enable a disabled group. A failed fetch (timeout, dead session) is
        not a parse regression: it raises and is retried on the next access,
        since the defaults would send writes to the wrong group on an account
        with custom groups.
        """
        self.authenticate()
        if self._diary_groups is None:
            self._diary_groups = self._fetch_diary_groups()
        if not self._diary_groups:
            return [
                {"wire_index": i, "settings_key": f"DG{i + 1:02d}",
                 "name": n, "enabled": True}
                for i, n in enumerate(
                    ["Breakfast", "Lunch", "Dinner", "Snacks"], start=1
                )
            ]
        return self._diary_groups

    def get_food(self, food_source_id: int) -> dict:
        """Get detailed food information including available measures.

        Backed by FOOD_URL, not GWT-RPC: Cronometer removed the getFood RPC.

        Args:
            food_source_id: Food source ID from find_foods results.

        Returns:
            Dict with keys:

            - ``food_source_id`` (int): Echo of the input.
            - ``measures`` (list[dict]): Available serving measures, each with:
              - ``measure_id`` (int): Cronometer's REST measure id. Not for
                add_serving: these ids exceed the 16 bits add_serving keeps,
                so pass measure_id=0 there with this measure's weight_grams.
              - ``description`` (str): Measure name (e.g. ``"large"``).
              - ``weight_grams`` (float): Weight in grams for this measure.

            Derived measures are left out, as the GWT parser did before.
        """
        food = self._rest_get_json(FOOD_URL.format(food_source_id=food_source_id))
        measures = food.get("measures") if isinstance(food, dict) else None
        if not isinstance(measures, list):
            raise ValueError(f"Food {food_source_id}: no measures list in response")
        result = []
        for m in measures:
            if not isinstance(m, dict):
                raise ValueError(f"Food {food_source_id}: malformed measure {m!r}")
            if m.get("derived"):
                continue
            mid, grams = m.get("id"), m.get("value")
            if (not isinstance(mid, int) or not isinstance(grams, (int, float))
                    or isinstance(mid, bool) or isinstance(grams, bool)):
                raise ValueError(
                    f"Food {food_source_id}: malformed measure (id={mid!r}, value={grams!r})"
                )
            result.append({
                "measure_id": mid,
                "description": m.get("name") or "",
                "weight_grams": round(grams, 2),
            })
        return {"food_source_id": food_source_id, "measures": result}

    def add_serving(
        self,
        food_source_id: int,
        day: date,
        diary_group: int = 1,
        grams: float | None = None,
        quantity: float | None = None,
        measure_id: int | None = None,
        at: tuple[int, int] | None = None,
    ) -> dict:
        """Log a food, recipe or meal to the diary, as the web app does.

        Give ``grams``, or ``quantity`` with an optional ``measure_id`` (from
        get_food_details), or both if they agree. Without one, grams
        use the food's "g"; a quantity counts "full recipe" for recipes and
        meals and the food's default serving size otherwise. Amounts are
        stored like recipe ingredients (custom_foods.build_ingredient).
        ``at`` is an optional (hour, minute); see diary.new_position for
        where the entry goes in its group.

        Returns the new entry's serving_id and a description of what was
        logged.
        """
        if grams is None and quantity is None:
            raise ValueError("give grams, or quantity (with an optional measure_id)")
        food = self._get_food_raw(food_source_id)
        if quantity is not None and not measure_id and not cf.is_recipe(food):
            default = food["measures"]["default_measure_id"]
            measure_id = default if any(m["id"] == default for m in cf.measures(food)) else None
        spec = {"grams": grams, "quantity": quantity, "measure_id": measure_id}
        ing = cf.build_ingredient({k: v for k, v in spec.items() if v is not None}, food)
        m = next((x for x in cf.measures(food) if x["id"] == ing["measure_id"]), None)

        current = diary.group_layout(self.get_day_info(day)).get(diary_group, [])
        time_obj, offset = self._entry_time(day, at)
        position = diary.new_position(current, time_obj)
        serving = {
            "$class": gwt_foods.SERVING, "day": diary.day_obj(day),
            "unknown_1": True, "unknown_2": True, "tz_offset": offset,
            "order": (diary_group << 16) | position, "time": time_obj,
            "owner": int(self.user_id), "amount": ing["amount"],
            "food_id": int(food["id"]), "id": "A",
            "measure_id": ing["measure_id"], "translation_id": 0,
        }
        change = {"$class": gwt_foods.SINGLETON_LIST, "item": {
            "$class": gwt_foods.ADD_ENTRY_CHANGE,
            "unknown_0": True, "unknown_1": True, "entry": serving}}
        body = gwt_foods.encode_request(self.gwt_header, "updateDiary", [
            (gwt_foods.STRING, self.nonce), ("I", int(self.user_id)),
            ("java.util.List", change),
        ])
        raw = self._gwt_post(body)
        # The result echoes the saved Serving, last field first:
        # //OK[0,<measure_id>,"<serving id>",<food id>,<amount>,...]
        found = re.match(r'//OK\[-?\d+,-?\d+,"([^"]+)",(\d+),', raw)
        if not found:
            raise RuntimeError(f"updateDiary returned unexpected response: {raw[:300]}")

        grams_logged, _, mname, qty = cf.ingredient_contribution(ing, food)
        return {
            "serving_id": found.group(1),
            "food_source_id": int(found.group(2)),
            "name": cf.food_name(food),
            "quantity": round(qty, 4) if qty is not None else None,
            "measure": mname or (m["name"] if m else None),
            "grams": round(grams_logged, 2) if grams_logged is not None else None,
        }

    def explode_serving(self, serving_id: str) -> None:
        """Replace a logged recipe or meal with one diary entry per item, as
        the Diary's "Explode" menu item does (explodeRecipe)."""
        self.authenticate()
        body = gwt_foods.encode_request(self.gwt_header, "explodeRecipe", [
            (gwt_foods.STRING, self.nonce), ("I", int(self.user_id)), ("J", serving_id),
        ])
        raw = self._gwt_post(body)
        if not raw.startswith("//OK"):
            raise RuntimeError(f"explodeRecipe failed: {raw[:200]}")

    def remove_serving(self, serving_id: str) -> bool:
        """Remove a serving entry from the Cronometer diary.

        Args:
            serving_id: Opaque diary entry identifier returned by add_serving
                        (e.g. "D80lp$").

        Returns:
            True on success.

        Raises:
            RuntimeError: If the server returns an error or an unexpected
                          response format.
        """
        self.authenticate()
        body = (
            GWT_REMOVE_SERVING
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{serving_id}", serving_id)
        )
        raw = self._gwt_post(body)
        # Success response: //OK[[],0,7]
        if "//OK" not in raw:
            raise RuntimeError(f"removeServing returned unexpected response: {raw[:200]}")
        logger.info("Removed serving %s", serving_id)
        return True

    # ------------------------------------------------------------------
    # Recipes
    # ------------------------------------------------------------------

    def get_food_log(
        self,
        start: date | None = None,
        end: date | None = None,
    ) -> list[dict]:
        """Get detailed food log (servings) for a date range."""
        return self.export_parsed("servings", start, end)

    def get_daily_summary(
        self,
        start: date | None = None,
        end: date | None = None,
    ) -> list[dict]:
        """Get daily nutrition summary for a date range."""
        return self.export_parsed("daily_summary", start, end)

    # ── Macro target methods ──────────────────────────────────────────

    @staticmethod
    def _extract_gwt_string_table(raw: str) -> list[str]:
        """Extract the string table from a GWT-RPC //OK[...] response."""
        closing = ",0,7]"
        st_close = len(raw) - len(closing) - 1
        depth, pos, in_str = 1, st_close - 1, False
        while pos >= 0 and depth > 0:
            ch = raw[pos]
            if ch == '"' and (pos == 0 or raw[pos - 1] != "\\"):
                in_str = not in_str
            elif not in_str:
                if ch == "]":
                    depth += 1
                elif ch == "[":
                    depth -= 1
            pos -= 1
        st_open = pos + 1
        return json.loads(raw[st_open : st_close + 1])

    @staticmethod
    def _tokenize_gwt_data(raw: str, string_table: list[str]) -> list:
        """Tokenize the data section of a GWT-RPC response.

        Returns a list of int, float, or str tokens.
        """
        # Find the string table position to extract data before it
        closing = ",0,7]"
        st_close = len(raw) - len(closing) - 1
        depth, pos, in_str = 1, st_close - 1, False
        while pos >= 0 and depth > 0:
            ch = raw[pos]
            if ch == '"' and (pos == 0 or raw[pos - 1] != "\\"):
                in_str = not in_str
            elif not in_str:
                if ch == "]":
                    depth += 1
                elif ch == "[":
                    depth -= 1
            pos -= 1
        st_open = pos + 1

        data_section = raw[5:st_open].rstrip(",")
        if not data_section:
            return []

        tokens: list = []
        for part in data_section.split(","):
            part = part.strip()
            if not part:
                continue
            if part.startswith('"') and part.endswith('"'):
                tokens.append(part.strip('"'))
                continue
            try:
                tokens.append(float(part) if "." in part else int(part))
            except ValueError:
                tokens.append(None)
        return tokens

    @staticmethod
    def _parse_macro_target_template(raw: str) -> dict:
        """Parse a GWT-RPC response containing a single MacroTargetTemplate.

        Works for both getDailyMacroTargetTemplate and getMacroTargetTemplate
        responses.

        Returns:
            Dict with keys: protein_g, fat_g, calories, carbs_g, template_name.
            A macro with no target set in Cronometer is None, not 0.

        Raises:
            ValueError: If the response does not decode as a template.
        """
        reader = _GwtReader(raw)
        template = reader.object()
        reader.done()
        if not isinstance(template, dict):
            reader.fail("expected a MacroTargetTemplate")
        return {
            **macro_fields(template),
            "calories": template["calories"],
            "template_name": template["template_name"],
        }

    @staticmethod
    def _parse_all_macro_schedules(raw: str) -> list[dict]:
        """Parse a GWT-RPC getAllMacroSchedules response.

        Returns a list of 7 dicts (one per day of week), each with:
        day_of_week (0=Sun..6=Sat), protein_g, fat_g, calories, carbs_g,
        template_name, template_id.

        A macro with no target set in Cronometer is None, not 0.

        Raises:
            ValueError: If the response does not decode as a schedule list.
        """
        _DOW_NAMES = [
            "Sunday", "Monday", "Tuesday", "Wednesday",
            "Thursday", "Friday", "Saturday",
        ]

        reader = _GwtReader(raw)
        entries = reader.object()
        reader.done()
        if not isinstance(entries, list):
            reader.fail("expected a list of MacroSchedule")

        schedules = []
        for entry in entries:
            dow = entry["day_of_week"]
            template = entry["template"] or {}
            schedules.append({
                "day_of_week": dow,
                "day_name": _DOW_NAMES[dow] if 0 <= dow < 7 else f"Day {dow}",
                **(macro_fields(template) if template else
                   {"protein_g": None, "fat_g": None, "carbs_g": None}),
                "calories": template.get("calories"),
                "template_name": template.get("template_name", ""),
                "template_id": template.get("template_id", 0),
            })

        schedules.sort(key=lambda x: x["day_of_week"])
        return schedules

    def get_all_macro_schedules(self) -> list[dict]:
        """Get the weekly macro target schedule (all 7 days).

        Returns:
            List of 7 dicts, one per day of week, each containing:
            - day_of_week (int): 0=Sunday through 6=Saturday
            - day_name (str): Human-readable day name
            - protein_g (float): Protein target in grams
            - fat_g (float): Fat target in grams
            - calories (float): Calorie target
            - carbs_g (float): Net carbs target in grams
            - template_name (str): Name of the assigned template
            - template_id (int): Template ID (0 for custom)
        """
        self.authenticate()
        body = (
            GWT_GET_ALL_MACRO_SCHEDULES
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_all_macro_schedules(raw)

    def get_daily_macro_targets(self, day: date | None = None) -> dict:
        """Get the effective macro targets for a specific date.

        Args:
            day: Target date (defaults to today).

        Returns:
            Dict with keys: protein_g, fat_g, calories, carbs_g,
            template_name.
        """
        self.authenticate()
        if day is None:
            day = date.today()
        body = (
            GWT_GET_DAILY_MACRO_TARGET_TEMPLATE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{day}", str(day.day))
            .replace("{month}", str(day.month))
            .replace("{year}", str(day.year))
        )
        raw = self._gwt_post(body)
        if raw.startswith("//OK") and gwt_foods.decode_response(raw) is None:
            # Nothing pinned to this day: it follows the weekly schedule.
            return self._scheduled_targets(day)
        return {**self._parse_macro_target_template(raw), "source": "day"}

    def _scheduled_targets(self, day: date) -> dict:
        dow = (day.weekday() + 1) % 7  # schedules count from Sunday = 0
        for s in self.get_all_macro_schedules():
            if s["day_of_week"] == dow:
                out = {k: s[k] for k in ("protein_g", "fat_g", "calories", "carbs_g",
                                         "template_name")}
                return {**out, "source": "weekly_schedule"}
        # No template for this weekday: the profile's own macro settings apply.
        return {"protein_g": None, "fat_g": None, "calories": None, "carbs_g": None,
                "template_name": None, "source": "none"}

    def update_daily_targets(
        self,
        day: date,
        protein_g: float,
        fat_g: float,
        carbs_g: float,
        calories: float,
        template_name: str = "Custom Targets",
    ) -> bool:
        """Update macro targets for a specific date.

        Args:
            day: Target date.
            protein_g: Protein target in grams.
            fat_g: Fat target in grams.
            carbs_g: Net carbs target in grams.
            calories: Calorie target.
            template_name: Template name (default "Custom Targets").

        Returns:
            True on success.
        """
        self.authenticate()

        # Format numeric values: integers as int, otherwise float
        def _fmt(v: float) -> str:
            return str(int(v)) if v == int(v) else str(v)

        body = (
            GWT_UPDATE_DAILY_TARGET_TEMPLATE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{template_name}", template_name)
            .replace("{day}", str(day.day))
            .replace("{month}", str(day.month))
            .replace("{year}", str(day.year))
            .replace("{protein}", _fmt(protein_g))
            .replace("{fat}", _fmt(fat_g))
            .replace("{carbs}", _fmt(carbs_g))
            .replace("{calories}", _fmt(calories))
        )
        raw = self._gwt_post(body)
        # Success: //OK[1,2,1,["...ResponseEvent...","Success"],0,7]
        if "Success" in raw:
            logger.info(
                "Updated daily targets for %s: protein=%.1fg, fat=%.1fg, "
                "carbs=%.1fg, calories=%.0f",
                day, protein_g, fat_g, carbs_g, calories,
            )
            return True
        raise RuntimeError(
            f"updateDailyTargetTemplate failed: {raw[:300]}"
        )

    def get_macro_target_templates(self) -> list[dict]:
        """Get all saved macro target templates.

        Returns:
            List of dicts with keys: template_id, template_name,
            protein_g, fat_g, calories, carbs_g.
        """
        self.authenticate()
        body = (
            GWT_GET_MACRO_TARGET_TEMPLATES
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_macro_target_templates(raw)

    @staticmethod
    def _parse_macro_target_templates(raw: str) -> list[dict]:
        """Parse getMacroTargetTemplates GWT response.

        Returns list of template dicts with id, name, and macro values.
        A macro with no target set in Cronometer is None, not 0.

        Raises:
            ValueError: If the response does not decode as a template list.
        """
        reader = _GwtReader(raw)
        templates = reader.object()
        reader.done()
        if not isinstance(templates, list):
            reader.fail("expected a list of MacroTargetTemplate")
        return templates

    def save_macro_schedule(
        self,
        day_of_week_us: int,
        template_id: int,
    ) -> bool:
        """Assign a macro template to a day of the week in the schedule.

        Args:
            day_of_week_us: Day of week in US ordering (0=Sunday, 6=Saturday).
            template_id: Template ID from get_macro_target_templates().
                         Use 0 for the default profile targets.

        Returns:
            True on success.
        """
        self.authenticate()

        # Convert US ordering (0=Sun) to ISO ordering (0=Mon) for the API
        iso_dow = _US_TO_ISO_DOW[day_of_week_us]

        body = (
            GWT_SAVE_MACRO_SCHEDULE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{day_of_week}", str(iso_dow))
            .replace("{template_id}", str(template_id))
        )
        raw = self._gwt_post(body)
        if "//OK" in raw:
            logger.info(
                "Set macro schedule: day_of_week=%d (US) -> %d (ISO), "
                "template_id=%d",
                day_of_week_us, iso_dow, template_id,
            )
            return True
        raise RuntimeError(
            f"saveMacroSchedule failed: {raw[:300]}"
        )

    def save_macro_target_template(
        self,
        template_name: str,
        protein_g: float,
        fat_g: float,
        carbs_g: float,
        calories: float,
    ) -> int:
        """Create a new saved macro target template.

        Args:
            template_name: Name for the template.
            protein_g: Protein target in grams.
            fat_g: Fat target in grams.
            carbs_g: Net carbs target in grams.
            calories: Calorie target.

        Returns:
            The template_id assigned by the server.
        """
        self.authenticate()

        def _fmt(v: float) -> str:
            return str(int(v)) if v == int(v) else str(v)

        # Build the GWT-RPC payload dynamically because the fat field
        # uses object back-references when fat == carbs (GWT optimization).
        # String table positions (1-indexed):
        #  1=module, 2=gwt_header, 3=service, 4=method, 5=String type,
        #  6=I type, 7=MacroTargetTemplate type, 8=nonce, 9=Boolean type,
        #  10=Double type, 11=Integer type, 12=Rigorous, 13=template_name
        carbs_str = _fmt(carbs_g)
        fat_str = _fmt(fat_g)
        cal_str = _fmt(calories)
        protein_str = _fmt(protein_g)

        if fat_g == carbs_g:
            # Fat equals carbs: use back-reference -3 (refers to
            # the Double object at position 3 in the object stream)
            fat_token = "-3"
        else:
            # Fat differs: encode explicitly
            fat_token = f"10|{fat_str}"

        # The data section encodes the MacroTargetTemplate fields.
        # Field order: boolean, carbs, fat, null, calories,
        #   [extra fields], template_id(0=new), program("Rigorous"),
        #   null, template_name, protein, [trailing ref]
        #
        # When fat==carbs, trailing back-refs like -6 refer to
        # Double(calories). When fat!=carbs, the object positions
        # shift so we use explicit values instead.
        if fat_g == carbs_g:
            data = (
                f"8|{self.user_id}|"
                f"7|9|0|10|{carbs_str}|-3|0|10|{cal_str}|-3|-3|0|"
                f"11|0|12|0|13|10|{protein_str}|-6|"
            )
        else:
            data = (
                f"8|{self.user_id}|"
                f"7|9|0|10|{carbs_str}|10|{fat_str}|0|10|{cal_str}|"
                f"10|{fat_str}|10|{fat_str}|0|"
                f"11|0|12|0|13|10|{protein_str}|10|{cal_str}|"
            )

        header = (
            "7|0|13|https://cronometer.com/cronometer/|"
            f"{self.gwt_header}|"
            "com.cronometer.shared.rpc.CronometerService|"
            "saveMacroTargetTemplate|java.lang.String/2004016611|"
            "I|com.cronometer.shared.targets.models.MacroTargetTemplate/"
            "3691130822|"
            f"{self.nonce or ''}|"
            "java.lang.Boolean/476441737|"
            "java.lang.Double/858496421|"
            "java.lang.Integer/3438268394|"
            "Rigorous|"
            f"{template_name}|"
            "1|2|3|4|3|5|6|7|"
        )

        body = header + data
        raw = self._gwt_post(body)

        if "//OK" not in raw:
            raise RuntimeError(
                f"saveMacroTargetTemplate failed: {raw[:300]}"
            )

        logger.info(
            "Created macro target template '%s': protein=%.1fg, "
            "fat=%.1fg, carbs=%.1fg, calories=%.0f",
            template_name, protein_g, fat_g, carbs_g, calories,
        )

        # Fetch templates to get the server-assigned template_id
        templates = self.get_macro_target_templates()
        for t in templates:
            if t["template_name"] == template_name:
                return t["template_id"]

        # Template was created but not found — return 0 as fallback
        logger.warning(
            "Template '%s' created but not found in template list",
            template_name,
        )
        return 0

    def delete_macro_target_template(self, template_id: int) -> bool:
        """Delete a saved macro target template.

        Args:
            template_id: Template ID to delete.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_DELETE_MACRO_TARGET_TEMPLATE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{template_id}", str(template_id))
        )
        raw = self._gwt_post(body)
        if "//OK" in raw:
            logger.info("Deleted macro target template: id=%d", template_id)
            return True
        raise RuntimeError(
            f"deleteMacroTargetTemplate failed: {raw[:300]}"
        )

    # --- Fasting methods ---

    def get_user_fasts(self) -> list[dict]:
        """Get all fasting history.

        Returns:
            List of fast dicts with keys: fast_id, recurrence_id, name,
            recurrence_rule, start_ts, end_ts, notes, is_active.
        """
        self.authenticate()
        body = (
            GWT_GET_USER_FASTS
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_fasts(raw)

    def get_user_fasts_for_range(
        self, start: date, end: date,
    ) -> list[dict]:
        """Get fasts for a specific date range.

        Args:
            start: Start date.
            end: End date.

        Returns:
            List of fast dicts.
        """
        self.authenticate()
        body = (
            GWT_GET_USER_FASTS_FOR_RANGE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{start_day}", str(start.day))
            .replace("{start_month}", str(start.month))
            .replace("{start_year}", str(start.year))
            .replace("{end_day}", str(end.day))
            .replace("{end_month}", str(end.month))
            .replace("{end_year}", str(end.year))
        )
        raw = self._gwt_post(body)
        return self._parse_fasts(raw)

    def get_fasting_stats(self) -> dict:
        """Get aggregate fasting statistics.

        Returns:
            Dict with keys: total_hours, longest_fast_hours,
            seven_fast_avg_hours, completed_count.
        """
        self.authenticate()
        body = (
            GWT_GET_FASTING_STATS
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_fasting_stats(raw)

    def delete_fast(self, fast_id: int) -> bool:
        """Delete a fast entry.

        Args:
            fast_id: Fast ID to delete.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_DELETE_FAST
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{fast_id}", str(fast_id))
        )
        raw = self._gwt_post(body)
        if "//OK" in raw:
            logger.info("Deleted fast: id=%d", fast_id)
            return True
        raise RuntimeError(f"deleteFast failed: {raw[:300]}")

    def cancel_fast_keep_series(self, fast_id: int) -> bool:
        """Cancel an active fast while preserving the recurring schedule.

        Args:
            fast_id: The recurrence/fast ID of the active fast.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_CANCEL_FAST_KEEP_SERIES
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{fast_id}", str(fast_id))
        )
        raw = self._gwt_post(body)
        if "//OK" in raw:
            logger.info("Cancelled fast (kept series): id=%d", fast_id)
            return True
        raise RuntimeError(
            f"cancelFastAndKeepSeries failed: {raw[:300]}"
        )

    @staticmethod
    def _parse_fasting_stats(raw: str) -> dict:
        """Parse getFastingStats GWT response.

        Response format:
        //OK[{totalHours},{longestFast},{sevenFastAvg},{completedCount},
             1,[...string table...],0,7]
        """
        if not raw.startswith("//OK["):
            return {}

        string_table = CronometerClient._extract_gwt_string_table(raw)
        tokens = CronometerClient._tokenize_gwt_data(raw, string_table)

        floats = [t for t in tokens if isinstance(t, float)]
        ints = [t for t in tokens if isinstance(t, int)]

        result = {
            "total_hours": 0.0,
            "longest_fast_hours": 0.0,
            "seven_fast_avg_hours": 0.0,
            "completed_count": 0,
        }

        if len(floats) >= 3:
            result["total_hours"] = round(floats[0], 1)
            result["longest_fast_hours"] = round(floats[1], 1)
            result["seven_fast_avg_hours"] = round(floats[2], 1)

        # completed_count is typically the first large-ish int
        # (after string table refs which are small)
        for val in ints:
            if val > len(string_table) and val < 100000:
                result["completed_count"] = val
                break

        return result

    @staticmethod
    def _parse_fasts(raw: str) -> list[dict]:
        """Parse getUserFasts or getUserFastsForRange GWT response.

        Extracts Fast objects from the GWT-RPC response. Each Fast has:
        - fast_id (int)
        - recurrence_id (int)
        - name (str)
        - recurrence_rule (str, e.g. "FREQ=WEEKLY")
        - start_ts (str, base62 timestamp)
        - end_ts (str, base62 timestamp or "0")
        - is_active (bool, True if end_ts is "0" or empty)
        """
        if not raw.startswith("//OK["):
            return []

        string_table = CronometerClient._extract_gwt_string_table(raw)
        tokens = CronometerClient._tokenize_gwt_data(raw, string_table)

        # Find the Fast type in string table
        fast_type_idx = None
        for idx, entry in enumerate(string_table):
            if "fasting.Fast/" in entry and "[L" not in entry:
                fast_type_idx = idx + 1
                break

        if fast_type_idx is None:
            return []

        # Find FastingRecurrance type
        recurrence_type_idx = None
        for idx, entry in enumerate(string_table):
            if "FastingRecurrance/" in entry:
                recurrence_type_idx = idx + 1
                break

        # Extract meaningful strings (fast names, recurrence rules, notes)
        meaningful_strings = {}
        for idx, entry in enumerate(string_table):
            if (
                not entry.startswith("com.")
                and not entry.startswith("java.")
                and not entry.startswith("[")
            ):
                meaningful_strings[idx + 1] = entry
                meaningful_strings[-(idx + 1)] = entry

        # Find the first Fast type ref to determine block size
        first_fast_pos = None
        for i, token in enumerate(tokens):
            if token == fast_type_idx:
                first_fast_pos = i
                break

        if first_fast_pos is None:
            return []

        block_size = first_fast_pos + 1

        # Extract blocks
        fasts = []
        block_idx = 0
        while True:
            start = block_idx * block_size
            end = start + block_size
            if end > len(tokens):
                break

            block = tokens[start:end]

            # Extract strings from this block (fast name, recurrence rule,
            # notes). Strings are referenced by string table index.
            block_strings = []
            for t in block:
                if isinstance(t, str):
                    block_strings.append(t)
                elif isinstance(t, int) and t in meaningful_strings:
                    block_strings.append(meaningful_strings[t])
                elif isinstance(t, int) and t < 0 and t in meaningful_strings:
                    block_strings.append(meaningful_strings[t])

            # Extract large ints (fast_id, recurrence_id)
            large_ints = [
                t for t in block
                if isinstance(t, int)
                and abs(t) > len(string_table)
                and abs(t) < 10**9
            ]

            # Extract quoted strings (base62 timestamps)
            quoted_strings = [t for t in block if isinstance(t, str)]

            # Build fast dict
            fast = {
                "fast_id": large_ints[0] if len(large_ints) >= 1 else 0,
                "recurrence_id": large_ints[1] if len(large_ints) >= 2 else 0,
                "name": "",
                "recurrence_rule": "",
                "start_ts": "",
                "end_ts": "",
                "is_active": False,
            }

            # Assign strings heuristically
            for s in block_strings:
                if s.startswith("FREQ="):
                    fast["recurrence_rule"] = s
                elif any(c.isalpha() and c.isupper() for c in s) and len(s) < 10 and s != "0":
                    # Likely a base62 timestamp
                    if not fast["start_ts"]:
                        fast["start_ts"] = s
                    else:
                        fast["end_ts"] = s
                elif len(s) > 3:
                    # Likely a name or note
                    if not fast["name"]:
                        fast["name"] = s
                    # Additional strings could be notes

            # Timestamps from quoted strings in the block
            for s in quoted_strings:
                if s and s != "0" and len(s) >= 5:
                    if not fast["start_ts"]:
                        fast["start_ts"] = s
                    elif not fast["end_ts"]:
                        fast["end_ts"] = s

            fast["is_active"] = fast["end_ts"] in ("", "0")

            if fast["fast_id"] or fast["name"]:
                fasts.append(fast)

            block_idx += 1

        return fasts

    # --- Biometric methods ---

    def get_recent_biometrics(self) -> list[dict]:
        """Get the most recently logged biometric entries.

        Returns:
            List of dicts with keys: biometric_id, metric_id, value,
            date, metric_name (if available).
        """
        self.authenticate()
        body = (
            GWT_GET_RECENT_BIOMETRICS
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_recent_biometrics(raw)

    def add_biometric(
        self,
        metric_type: str,
        value: float,
        day: date,
        unit: str | None = None,
        diary_group: int = 0,
        at: tuple[int, int] | None = None,
    ) -> str:
        """Add a biometric entry to a diary group.

        Args:
            metric_type: One of 'weight', 'blood_glucose', 'heart_rate', 'body_fat'.
            value: The value, in ``unit``.
            day: Date for the entry.
            unit: A unit name the metric accepts (e.g. "lbs", "kg", "st" for
                weight; "mg/dL" or "mmol/L" for blood glucose). Defaults to
                lbs, mg/dL, bpm or %.
            diary_group: Diary group slot (0 = the first group).
            at: Optional (hour, minute); see diary.new_position for where the
                entry goes in its group.

        Returns:
            The biometric entry ID (string).
        """
        if metric_type not in _BIOMETRIC_TYPES:
            raise ValueError(
                f"Unknown metric_type '{metric_type}'. "
                f"Supported: {list(_BIOMETRIC_TYPES.keys())}"
            )
        metric_id, default_unit = _BIOMETRIC_TYPES[metric_type]
        units = self.get_metrics()[metric_id]["units"]
        want = (unit or default_unit).strip().lower()
        unit_id = next((uid for uid, name, factor in units
                        if name.lower() == want and factor), None)
        if unit_id is None:
            raise ValueError(f"{metric_type} takes units "
                             f"{[name for _, name, factor in units if factor]}, not {unit!r}")
        group = diary.group_layout(self.get_day_info(day)).get(diary_group, [])
        time_obj, offset = self._entry_time(day, at)
        biometric = {
            "$class": gwt_foods.BIOMETRIC, "value": float(value), "day": diary.day_obj(day),
            "external_id": None, "id": "A", "metadata": None, "metric_id": metric_id,
            "tz_offset": offset,
            "order": (diary_group << 16) | diary.new_position(group, time_obj),
            "sample_stats": None, "unknown_9": None, "unknown_10": None, "source": None,
            "time": time_obj, "unit_id": unit_id, "owner": int(self.user_id),
        }
        self.authenticate()
        body = gwt_foods.encode_request(self.gwt_header, "addBiometric", [
            (gwt_foods.STRING, self.nonce), (gwt_foods.BIOMETRIC, biometric),
            ("I", int(self.user_id)),
        ])
        raw = self._gwt_post(body)
        # The reply is the new id, a bare GWT long: //OK["BXW0DA",[],0,7]
        match = re.match(r'//OK\["([A-Za-z0-9$_]+)"', raw)
        if not match:
            raise RuntimeError(f"addBiometric failed: {raw[:300]}")
        biometric_id = match.group(1)
        logger.info("Added biometric: type=%s, value=%s, date=%s, id=%s",
                    metric_type, value, day, biometric_id)
        return biometric_id

    def remove_biometric(self, biometric_id: str) -> bool:
        """Remove a biometric entry.

        Args:
            biometric_id: The biometric entry ID (e.g. "BXW0DA").

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_REMOVE_MEASUREMENT
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{biometric_id}", biometric_id)
        )
        raw = self._gwt_post(body)
        if "//OK" in raw:
            logger.info("Removed biometric: id=%s", biometric_id)
            return True
        raise RuntimeError(f"removeMeasurement failed: {raw[:300]}")

    # --- entry times -----------------------------------------------------------

    @staticmethod
    def _entry_time(day: date, at: tuple[int, int] | None) -> tuple[dict | None, int | None]:
        """A diary entry's time and tz_offset (minutes from UTC, this
        computer's zone on that day) for an "HH:MM" given as (hour, minute);
        the web app leaves both unset for a new entry with no time."""
        if at is None:
            return None, None
        hour, minute = at
        local = datetime(day.year, day.month, day.day, hour, minute).astimezone()
        offset = int(local.utcoffset().total_seconds() // 60)
        return {"$class": gwt_foods.TIME, "hour": hour, "minute": minute, "second": 0}, offset

    def set_entry_time(self, day: date, entry_id: str, at: tuple[int, int] | None) -> dict:
        """Set or clear (``at`` None) the time on a logged food or biometric,
        as the Diary's time editor does: it sends the whole entry back with
        only the time changed. Its position doesn't change (entries that
        share a position show in time order), nor does a tz_offset it already
        has. Returns the entry as sent."""
        entry = next((e for e in diary.entries(self.get_day_info(day))
                      if e["id"] == entry_id), None)
        if entry is None:
            raise ValueError(f"no entry {entry_id!r} on {day.isoformat()}")
        kind = gwt_foods.short_class(entry)
        method = {"Serving": "editServing", "Biometric": "editBiometric"}.get(kind)
        if method is None:
            hint = "; use edit_note for notes" if kind == "Note" else ""
            raise ValueError(f"{entry_id!r} is a {kind}; only foods and biometrics "
                             f"can have their time set{hint}")
        entry["time"], offset = self._entry_time(day, at)
        if entry.get("tz_offset") is None:
            entry["tz_offset"] = offset
        self._food_rpc(method, [(entry["$class"], entry), ("I", _USER_ID)])
        return entry

    # --- diary notes -----------------------------------------------------------

    def get_notes(self, day: date) -> list[dict]:
        """A day's diary notes, as decoded Note objects."""
        return [e for e in diary.entries(self.get_day_info(day))
                if gwt_foods.short_class(e) == "Note"]

    def _find_note(self, day: date, note_id: str) -> dict:
        note = next((n for n in self.get_notes(day) if n["id"] == note_id), None)
        if note is None:
            raise ValueError(f"no note {note_id!r} on {day.isoformat()}")
        return note

    def add_note(self, day: date, text: str, diary_group: int = 0,
                 at: tuple[int, int] | None = None) -> str:
        """Add a note at the end of a diary group, as the web app's Add Note
        dialog does (addNote). ``at`` is an optional (hour, minute).

        Returns the new note's id.
        """
        if not text.strip():
            raise ValueError("a note needs some text")
        group = diary.group_layout(self.get_day_info(day)).get(diary_group, [])
        position = max(((e.get("order") or 0) & 0xFFFF for e in group), default=0) + 1
        time_obj, offset = self._entry_time(day, at)
        note = {
            "$class": gwt_foods.NOTE, "day": diary.day_obj(day), "id": "A",
            "unknown_2": None, "tz_offset": offset,
            "order": (diary_group << 16) | position, "text": text,
            "time": time_obj, "owner": int(self.user_id),
        }
        body = gwt_foods.encode_request(self.gwt_header, "addNote", [
            (gwt_foods.STRING, self.nonce), (gwt_foods.NOTE, note), ("I", int(self.user_id)),
        ])
        raw = self._gwt_post(body)
        # The reply is the new id, a bare GWT long: //OK["CZa_p",[],0,7]
        match = re.match(r'//OK\["([A-Za-z0-9$_]+)"', raw)
        if not match:
            raise RuntimeError(f"addNote failed: {raw[:300]}")
        return match.group(1)

    def edit_note(self, day: date, note_id: str, text: str | None = None,
                  at: tuple[int, int] | None | bool = False) -> dict:
        """Change a note's text and/or time (editNote). ``at`` is an
        (hour, minute), None to clear the time, or False to leave it."""
        note = self._find_note(day, note_id)
        if text is not None:
            if not text.strip():
                raise ValueError("a note needs some text")
            note["text"] = text
        if at is not False:
            note["time"], note["tz_offset"] = self._entry_time(day, at)
        self._food_rpc("editNote", [(gwt_foods.NOTE, note), ("I", _USER_ID)])
        return note

    def remove_note(self, day: date, note_id: str) -> dict:
        """Delete a diary note (removeNote). Checks the note is on ``day``
        first: the server reports success for any id. Returns the note."""
        note = self._find_note(day, note_id)
        self._food_rpc("removeNote", [("J", note_id), ("I", _USER_ID)])
        return note

    def list_notes(self, start: date | None = None, end: date | None = None) -> list[dict]:
        """Diary notes per day, with id, group, time and text."""
        start = start or date.today()
        end = end or start
        if end < start:
            raise ValueError("end date is before start date")
        n = (end - start).days + 1
        if n <= self.MAX_DIARY_DAYS:
            days = self._days(start, end)
        else:
            # The notes export finds the days with notes in one request, so
            # a long range costs one diary fetch per day that has notes. The
            # export is rationed, so short ranges read the diary directly.
            days = sorted({date.fromisoformat(r["Day"])
                           for r in self.export_parsed("notes", start, end)})
        names = {g["wire_index"]: g["name"] for g in self.diary_groups}
        out = []
        for d in days:
            for n in sorted(self.get_notes(d), key=diary.display_key):
                t = n.get("time")
                out.append({
                    "date": d.isoformat(), "note_id": n["id"],
                    "diary_group": names.get((n.get("order") or 0) >> 16),
                    "time": f"{t['hour']:02d}:{t['minute']:02d}" if t else None,
                    "text": n["text"],
                })
        return out

    def _parse_recent_biometrics(self, raw: str) -> list[dict]:
        """Parse getRecentBiometrics GWT response.

        Returns list of biometric entries with id, metric_id, value, date.
        """
        if not raw.startswith("//OK["):
            return []

        string_table = CronometerClient._extract_gwt_string_table(raw)
        tokens = CronometerClient._tokenize_gwt_data(raw, string_table)

        # Find the Biometric type in string table
        bio_type_idx = None
        for idx, entry in enumerate(string_table):
            if "biometrics.Biometric/" in entry and "[L" not in entry:
                bio_type_idx = idx + 1
                break

        if bio_type_idx is None:
            return []

        # Find Day type
        day_type_idx = None
        for idx, entry in enumerate(string_table):
            if "models.Day/" in entry:
                day_type_idx = idx + 1
                break

        # Find first Biometric type ref to determine block size
        first_bio_pos = None
        for i, token in enumerate(tokens):
            if token == bio_type_idx:
                first_bio_pos = i
                break

        if first_bio_pos is None:
            return []

        block_size = first_bio_pos + 1

        # Extract meaningful strings (biometric IDs, composite JSON, etc.)
        meaningful_strings = {}
        for idx, entry in enumerate(string_table):
            if (
                not entry.startswith("com.")
                and not entry.startswith("java.")
                and not entry.startswith("[")
            ):
                meaningful_strings[idx + 1] = entry
                meaningful_strings[-(idx + 1)] = entry

        biometrics = []
        block_idx = 0
        while True:
            start = block_idx * block_size
            end = start + block_size
            if end > len(tokens):
                break

            block = tokens[start:end]

            # Extract floats (biometric value)
            floats = [t for t in block if isinstance(t, float)]

            # Extract strings (biometric ID, composite JSON)
            block_strings = []
            for t in block:
                if isinstance(t, str):
                    block_strings.append(t)
                elif isinstance(t, int) and t in meaningful_strings:
                    block_strings.append(meaningful_strings[t])

            # Extract large ints (metric_id, user_id, flags)
            large_ints = [
                t for t in block
                if isinstance(t, int)
                and abs(t) > len(string_table)
            ]

            # Build entry
            entry = {
                "biometric_id": "",
                "value": floats[0] if floats else 0.0,
                "metric_id": 0,
                "date": "",
            }

            # Biometric IDs are short alphanumeric strings (6-8 chars)
            for s in block_strings:
                if (
                    len(s) >= 4 and len(s) <= 12
                    and s.isalnum()
                    and not s.startswith("com")
                ):
                    entry["biometric_id"] = s
                elif s.startswith("{"):
                    # Composite JSON (blood pressure, etc.)
                    entry["composite"] = s

            # Extract date: look for 3 consecutive small ints that
            # could be day/month/year
            for i in range(len(block) - 2):
                if (
                    isinstance(block[i], int)
                    and isinstance(block[i + 1], int)
                    and isinstance(block[i + 2], int)
                    and 1 <= block[i] <= 31
                    and 1 <= block[i + 1] <= 12
                    and 2020 <= block[i + 2] <= 2030
                ):
                    entry["date"] = (
                        f"{block[i + 2]:04d}-{block[i + 1]:02d}-"
                        f"{block[i]:02d}"
                    )
                    break

            # metric_id is typically in the large_ints
            for val in large_ints:
                if val < 100000 and val != int(self.user_id or 0):
                    entry["metric_id"] = val
                    break

            if entry["biometric_id"] or entry["value"]:
                biometrics.append(entry)

            block_idx += 1

        return biometrics

    # ── Diary operations ──────────────────────────────────────────────

    def copy_day(self, src: date, dst: date) -> bool:
        """Copy all diary entries from one date to another.

        This is a server-side operation that copies ALL entries
        (food, exercise, notes, biometrics) from src to dst. It is
        additive — existing entries on dst are not removed.

        Args:
            src: Source date to copy from.
            dst: Destination date to copy to.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_COPY_DAY
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{src_day}", str(src.day))
            .replace("{src_month}", str(src.month))
            .replace("{src_year}", str(src.year))
            .replace("{dst_day}", str(dst.day))
            .replace("{dst_month}", str(dst.month))
            .replace("{dst_year}", str(dst.year))
        )
        raw = self._gwt_post(body)
        if not raw.startswith("//OK"):
            raise RuntimeError(f"copyDay failed: {raw[:300]}")
        return True

    def set_day_complete(self, day: date, complete: bool = True) -> bool:
        """Mark a diary day as complete or incomplete.

        Args:
            day: The date to mark.
            complete: True to mark complete, False to mark incomplete.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_SET_DAY_COMPLETE
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{day}", str(day.day))
            .replace("{month}", str(day.month))
            .replace("{year}", str(day.year))
            .replace("{complete}", "1" if complete else "0")
        )
        raw = self._gwt_post(body)
        if not raw.startswith("//OK"):
            raise RuntimeError(f"setDayComplete failed: {raw[:300]}")
        return True

    # ── Repeat item methods ───────────────────────────────────────────

    def get_repeated_items(self) -> list[dict]:
        """Get all recurring food entries.

        Returns:
            List of repeat item dicts with keys: repeat_item_id,
            food_name, food_source_id, measure_id, quantity,
            diary_group, days_of_week.
        """
        self.authenticate()
        body = (
            GWT_GET_REPEATED_ITEMS
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
        )
        raw = self._gwt_post(body)
        return self._parse_repeated_items(raw)

    def add_repeat_item(
        self,
        food_source_id: int,
        food_id: int,
        quantity: float,
        food_name: str,
        diary_group: int = 1,
        days_of_week: list[int] | None = None,
    ) -> bool:
        """Add a recurring food entry.

        Args:
            food_source_id: Food source ID from search_foods.
            food_id: Food ID from search_foods.
            quantity: Number of default servings (e.g., 12 cups of coffee).
            food_name: Display name for the food.
            diary_group: Meal slot — 1=Breakfast, 2=Lunch, 3=Dinner, 4=Snacks.
            days_of_week: List of days (0=Sun, 1=Mon, ..., 6=Sat).
                          Defaults to all 7 days.

        Returns:
            True on success.
        """
        self.authenticate()

        if days_of_week is None:
            days_of_week = [0, 1, 2, 3, 4, 5, 6]

        # Build day entries: "10|{day}" for each day, joined by "|"
        day_entries = "|".join(f"10|{d}" for d in days_of_week)

        # Format quantity as float-like string for GWT
        qty_str = str(int(quantity)) if quantity == int(quantity) else str(quantity)

        body = (
            GWT_ADD_REPEAT_ITEM
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{food_name}", food_name)
            .replace("{diary_group}", str(diary_group))
            .replace("{day_count}", str(len(days_of_week)))
            .replace("{day_entries}", day_entries)
            .replace("{quantity}", qty_str)
            .replace("{food_source_id}", str(food_source_id))
            .replace("{food_id}", str(food_id))
        )
        raw = self._gwt_post(body)
        if not raw.startswith("//OK"):
            raise RuntimeError(f"addRepeatItem failed: {raw[:300]}")
        return True

    def delete_repeat_item(self, repeat_item_id: int) -> bool:
        """Delete a recurring food entry.

        Args:
            repeat_item_id: The ID of the repeat item to delete.

        Returns:
            True on success.
        """
        self.authenticate()
        body = (
            GWT_DELETE_REPEAT_ITEM
            .replace("{gwt_header}", self.gwt_header)
            .replace("{nonce}", self.nonce or "")
            .replace("{user_id}", self.user_id or "")
            .replace("{repeat_item_id}", str(repeat_item_id))
        )
        raw = self._gwt_post(body)
        if not raw.startswith("//OK"):
            raise RuntimeError(f"deleteRepeatItem failed: {raw[:300]}")
        return True

    @staticmethod
    def _parse_repeated_items(raw: str) -> list[dict]:
        """Parse a GWT-RPC getRepeatedItems response.

        GWT writes the data section in reverse, so it is read back to front.
        Per response: ArrayList ref, item count, then for each RepeatItem:

            RepeatItem ref, quantity (float), flag, day_count,
            day_count x (Integer ref, day value),
            unknown, food_name ref, flag,
            repeat_item_id, food_source_id, food_id, trailing

        Two real responses confirm the layout::

            coffee: 12.0, 1, 7 days[0-6], 0, name, 0, 658545, 5828,   16104
            wasa:    3.0, 1, 1 day  [1],  0, name, 1, 658384, 461776, 1055762

        and coffee's 5828 / 16104 match that food's ids from food search.

        The previous implementation guessed positions by scanning for "large
        ints", which left repeat_item_id as 0 on every item and so made
        delete_repeat_item unable to target anything.
        """
        if not raw.startswith("//OK"):
            return []

        try:
            string_table = CronometerClient._extract_gwt_string_table(raw)
        except Exception:
            return []

        st_open = raw.rindex('["')
        data_section = raw[5:st_open].rstrip(",")
        if not data_section:
            return []

        tokens: list = []
        for part in data_section.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                tokens.append(float(part) if "." in part else int(part))
            except ValueError:
                tokens.append(None)

        rev = tokens[::-1]

        def name_at(ref) -> str:
            if isinstance(ref, int) and 0 < ref <= len(string_table):
                return string_table[ref - 1]
            return ""

        items: list[dict] = []
        try:
            i = 1                       # skip the ArrayList type ref
            count = rev[i]; i += 1
            if not isinstance(count, int) or count < 0:
                return []
            for _ in range(count):
                i += 1                  # RepeatItem type ref
                quantity = rev[i]; i += 1
                i += 1                  # flag
                day_count = rev[i]; i += 1
                days: list = []
                for _ in range(day_count):
                    tok = rev[i]
                    if isinstance(tok, int) and tok < 0:
                        # GWT back-reference to an already-serialized Integer.
                        # One token, not a (type ref, value) pair. Resolving it
                        # would mean reproducing GWT's object table; the value
                        # is reported as None rather than guessed. Getting the
                        # token count right is what matters, since miscounting
                        # here desynchronises every later field in the item.
                        days.append(None); i += 1
                    else:
                        i += 1          # Integer type ref
                        days.append(rev[i]); i += 1
                i += 1                  # unknown
                food_name = name_at(rev[i]); i += 1
                # The addRepeatItem payload carries diary_group in this slot,
                # but the response does NOT echo it back. Two live experiments:
                # sent wire 2, read 1; sent wire 4, read 1. It is 1 for every
                # item created through the API and 0 for one created in the
                # Cronometer UI, so it behaves like a flag, not a group. Not
                # reported rather than reported wrong.
                i += 1
                repeat_item_id = rev[i]; i += 1
                food_source_id = rev[i]; i += 1
                food_id = rev[i]; i += 1
                i += 1                  # trailing
                items.append({
                    "repeat_item_id": repeat_item_id,
                    "food_name": food_name,
                    "food_source_id": food_source_id,
                    "food_id": food_id,
                    "quantity": quantity,
                    "days_of_week": days,
                })
        except (IndexError, TypeError):
            return items

        return items

    # --- custom foods, recipes and meals -----------------------------------
    #
    # Built on gwt_foods (object codec) and custom_foods (model rules); see
    # those modules for how Cronometer stores recipes. All ids here are Food
    # ids, the number search_foods calls food_source_id.

    def _food_rpc(self, method: str, params: list):
        """Call a CronometerService method whose first parameter is the nonce.

        Pass ``_USER_ID`` for the user id: it is only known after login.
        """
        self.authenticate()
        params = [(t, int(self.user_id) if v is _USER_ID else v) for t, v in params]
        body = gwt_foods.encode_request(
            self.gwt_header, method, [(gwt_foods.STRING, self.nonce)] + params
        )
        return gwt_foods.decode_response(self._gwt_post(body))

    def _rest(self, method: str, url: str, **kw) -> requests.Response:
        """A REST call on the logged-in session, re-authenticating once on 401/403."""
        self.authenticate()
        for attempt in range(2):
            resp = self.session.request(
                method, url.format(user_id=self.user_id), timeout=REQUEST_TIMEOUT, **kw
            )
            if resp.status_code in (401, 403) and not attempt:
                self._reauthenticate()
                continue
            resp.raise_for_status()
            return resp
        raise AssertionError("unreachable")

    def list_custom_foods(self, food_type: str | tuple[str, ...] | None = None,
                          query: str | None = None) -> list[dict]:
        """List the account's own foods, recipes and meals (newest first).

        Args:
            food_type: Optional filter: "FOOD", "RECIPE" or "MEAL", or a
                tuple of them.
            query: Optional case-insensitive substring to match in the name.
        """
        if isinstance(food_type, str):
            food_type = (food_type,)
        wanted = {t.upper() for t in food_type} if food_type else None
        hits = self._food_rpc("findMyFoods", [("I", _USER_ID)])
        out = []
        for h in cf.items(hits):
            ftype = h["food_type"].name if h["food_type"] else None
            if wanted and ftype not in wanted:
                continue
            if query and query.lower() not in (h["name"] or "").lower():
                continue
            out.append({
                "food_source_id": h["id"],
                "name": h["name"],
                "type": ftype,
                "source": h["source"].name if h["source"] else None,
            })
        # Cronometer sends them oldest first; ids grow with each new food.
        out.sort(key=lambda f: f["food_source_id"], reverse=True)
        return out

    def get_foods_raw(self, food_ids: list[int]) -> dict[int, dict]:
        """Fetch full Food objects (any source) by id, as decoded GWT dicts."""
        ids = list(dict.fromkeys(int(i) for i in food_ids))
        out: dict[int, dict] = {}
        # Read over REST (Cronometer removed getAllFood), 25 ids per call.
        for start in range(0, len(ids), 25):
            res = self._rest(
                "GET", rest_foods.FOOD_BATCH_URL, headers=rest_foods.HEADERS,
                params={"ids": ",".join(map(str, ids[start:start + 25]))},
            ).json()
            for j in res.get("foods") or []:
                if j:
                    out[j["id"]] = rest_foods.food_from_rest(j)
        return out

    def _get_food_raw(self, food_id: int) -> dict:
        # Read over REST: Cronometer removed the getFood RPC.
        try:
            j = self._rest("GET", rest_foods.FOOD_URL.replace("{food_id}", str(int(food_id))),
                           headers=rest_foods.HEADERS).json()
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (400, 404):
                raise ValueError(f"No food with id {food_id}") from None
            raise
        if not j:
            raise ValueError(f"No food with id {food_id}")
        if j.get("id") != int(food_id):
            raise ValueError(f"Asked for food {food_id}, but Cronometer answered "
                             f"with food {j.get('id')!r}")
        return rest_foods.food_from_rest(j)

    def _load_children(self, foods: list[dict], depth: int) -> dict[int, dict]:
        """Fetch ingredient foods, following nested recipes ``depth`` levels down."""
        children: dict[int, dict] = {}
        level = foods
        for _ in range(depth + 1):
            want = {
                ing["food_id"] for f in level for ing in cf.items(f.get("ingredients"))
                if ing["food_id"] not in children
            }
            if not want:
                break
            got = self.get_foods_raw(sorted(want))
            children.update(got)
            level = [f for f in got.values() if cf.is_recipe(f)]
        return children

    def get_food_info(self, food_id: int, depth: int = 1, all_nutrients: bool = False) -> dict:
        """Describe a food, recipe or meal, with ingredients for recipes.

        Args:
            food_id: Food id (food_source_id).
            depth: How many levels of nested recipes to expand (0 = names only).
            all_nutrients: Include every nutrient by id, not just the common ones.
        """
        food = self._get_food_raw(food_id)
        children = self._load_children([food], depth)
        return cf.summarize_food(food, children, depth, all_nutrients)

    def get_foods_info(self, food_ids: list[int], depth: int = 1,
                       all_nutrients: bool = False) -> tuple[list[dict], list[int]]:
        """get_food_info for several foods, fetched in bulk.

        The foods, then each level of ingredients, take one batch REST read
        per 25 ids. Returns (summaries in the order asked, ids with no food).
        """
        ids = list(dict.fromkeys(int(i) for i in food_ids))
        got = self.get_foods_raw(ids)
        foods = [got[i] for i in ids if i in got]
        children = self._load_children(foods, depth)
        return ([cf.summarize_food(f, children, depth, all_nutrients) for f in foods],
                [i for i in ids if i not in got])

    def _build_ingredients(self, specs: list[dict], existing: list[dict]) -> list[dict]:
        cf.check_ingredient_specs(specs)
        by_row = {ing["id"]: ing for ing in existing}
        foods = self.get_foods_raw([s["food_source_id"] for s in specs])
        out = []
        for spec in specs:
            child = foods.get(int(spec["food_source_id"]))
            if child is None:
                raise ValueError(f"No food with id {spec['food_source_id']}")
            if spec.get("ingredient_id") and spec["ingredient_id"] not in by_row:
                raise ValueError(f"No ingredient row {spec['ingredient_id']!r} in this recipe")
            out.append(cf.build_ingredient(spec, child, by_row.get(spec.get("ingredient_id"))))
        return out

    def food_usage(self, food_id: int) -> dict:
        """Where a food is used: diary servings, recipes and meals."""
        usage = self._food_rpc("getFoodUsage", [("I", _USER_ID), ("I", int(food_id))])
        keys = ("diary_servings", "recipes", "meals", "retire_only")
        if not (isinstance(usage, dict) and all(k in usage for k in keys)):
            # Unreadable: it may be in use, so nothing is saved or deleted.
            raise RuntimeError(f"Could not read where food {food_id} is used, "
                               "so nothing was changed")
        return {k: usage[k] for k in keys}

    def _save_food(self, food: dict, update_logged_entries: bool | None) -> dict:
        """Save a Food the way the web app does and return the saved object.

        New foods go through addFood. An existing food that is in use needs
        the caller's choice, as the web app's "Update old entries?" prompt
        does: True edits it in place, False saves a copy under a new id.
        """
        if food["id"]:
            if cf.is_retired(food):
                kind, lister = _kind(cf.food_type(food))
                raise ValueError(
                    f"{kind} {food['id']} is retired: an edit was saved as a new {kind}, "
                    f"and past entries keep this one. Edit the new one (see {lister}).")
            usage = self.food_usage(food["id"])
            used = usage["diary_servings"] or usage["recipes"] or usage["meals"]
            if used and update_logged_entries is None:
                raise FoodInUseError(food["id"], usage)
            self._check_unchanged(food)
            if not used or update_logged_entries:
                return self._food_rpc("editFood", [("I", _USER_ID), (gwt_foods.FOOD, food)])
            # The web app's "No": save the edit as a new food, then retire the
            # old one, pointing at its replacement; past entries keep the old
            # one. Seen for a recipe (2026-12-26), a meal and a custom food
            # (2026-12-27).
            replaces = (food["id"], cf.food_type(food))
            food = copy_for_new(food)
        else:
            replaces = None
        saved = self._food_rpc("addFood", [
            ("I", _USER_ID), (gwt_foods.FOOD, food), (gwt_foods.INGREDIENT_SUBSTITUTIONS, None),
        ])
        new_id = saved.get("id") if isinstance(saved, dict) else None
        if replaces:
            self._retire_replaced(*replaces, new_id, food)
        elif not new_id:
            raise RuntimeError(
                f"Saved {cf.food_name(food)!r}, but Cronometer's reply had no id; "
                f"find it with {_kind(cf.food_type(food))[1]}.")
        return saved

    def _check_unchanged(self, food: dict) -> None:
        """Read the food again just before saving it, and refuse if it changed
        since it was read (an edit on the website, say), so this save doesn't
        undo that one."""
        kind = _kind(cf.food_type(food))[0]
        try:
            now = self._get_food_raw(food["id"])
        except ValueError as e:
            now, why = None, str(e)
        else:
            why = None
        if now is not None and (now.get("version") != food.get("version")
                                or cf.food_type(now) != cf.food_type(food)
                                or cf.is_retired(now)):
            why = "it was saved again in the meantime"
        if why:
            raise RuntimeError(
                f"{kind} {food['id']} changed since it was read ({why}), so nothing was "
                "saved. Read it again and redo the edit.")

    def _retire_replaced(self, old_id: int, ftype: str, new_id, food: dict) -> None:
        """Retire a food, recipe or meal whose edit was saved as new_id, as the
        web app does.

        Only after new_id reads back as the ``food`` just saved (same type,
        owner, name, ingredients and serving sizes, not retired): a wrong id
        would retire some other food.
        """
        kind, lister = _kind(ftype)
        name = cf.food_name(food)
        got = None
        if isinstance(new_id, int) and new_id != old_id:
            try:
                got = self._get_food_raw(new_id)
            except Exception as e:  # noqa: BLE001 - unconfirmed, so nothing is retired
                logger.warning("Could not read new %s %s: %s", kind, new_id, e)
        try:
            same = got is not None and (
                got["id"] == new_id and cf.food_type(got) == ftype
                and str(got.get("owner")) == str(self.user_id)
                and cf.food_name(got) == name and not cf.is_retired(got)
                and cf.saved_content(got) == cf.saved_content(food))
        except Exception as e:  # noqa: BLE001 - unreadable, so unconfirmed
            logger.warning("Could not compare new %s %s: %s", kind, new_id, e)
            same = False
        if not same:
            raise RuntimeError(
                f"Saved the edit as a new {kind} named {name!r} but could not confirm "
                f"its id, so {kind} {old_id} was not retired. Find the new one with "
                f"{lister}, and delete one of the two.")
        try:
            self._food_rpc("retireFood", [("I", int(old_id)), ("I", new_id)])
        except Exception as e:
            raise RuntimeError(
                f"Saved the edit as new {kind} {new_id}, but retiring {kind} {old_id} "
                f"failed ({e}); it may or may not be retired. Check it with "
                f"get_food_info before retrying.") from e

    def _summary_after_save(self, saved: dict) -> dict:
        children = self._load_children([saved], 0)
        return cf.summarize_food(saved, children, 0)

    def create_custom_recipe(
        self,
        name: str,
        ingredients: list[dict],
        servings: float = 1.0,
        notes: str = "",
        food_type: str = "RECIPE",
        cooked_weight_g: float | None = None,
        advanced: dict | None = None,
    ) -> dict:
        """Create a custom recipe or meal. See custom_foods.build_ingredient for specs.

        ``advanced`` holds Advanced Info: barcodes, category, tags, translations
        (see custom_foods.set_advanced_info).
        """
        if not isinstance(food_type, str) or food_type.upper() not in cf.RECIPE_TYPES:
            raise ValueError("food_type must be RECIPE or MEAL")
        name = cf.check_name(name)
        cf.check_positive(servings, "servings")
        if food_type.upper() == "MEAL":
            _check_meal_fields(servings=None if servings == 1 else servings,
                               notes=notes or None, cooked_weight_g=cooked_weight_g,
                               **(advanced or {}))
        cf.check_ingredient_specs(ingredients)
        self.authenticate()
        food = cf.new_recipe(name, int(self.user_id), food_type.upper(), servings, notes)
        if cooked_weight_g:
            cf.set_cooked_weight(food, cooked_weight_g)
        cf.set_advanced_info(food, **(advanced or {}))
        food["ingredients"]["items"] = self._build_ingredients(ingredients, [])
        return self._summary_after_save(self._save_food(food, None))

    def edit_custom_recipe(
        self,
        food_id: int,
        name: str | None = None,
        notes: str | None = None,
        servings: float | None = None,
        ingredients: list[dict] | None = None,
        update_logged_entries: bool | None = None,
        cooked_weight_g: float | None = None,
        advanced: dict | None = None,
    ) -> dict:
        """Change a custom recipe or meal. ``ingredients`` replaces the whole list.

        Ingredient specs that carry an existing ``ingredient_id`` keep that row.
        ``cooked_weight_g`` sets the Cooked Recipe Weight; 0 clears it.
        Raises FoodInUseError if the recipe is used and update_logged_entries is None.
        """
        cf.check_id(food_id, "recipe_id")
        _check_flag(update_logged_entries)
        _check_changes(name=name, notes=notes, servings=servings, ingredients=ingredients,
                       cooked_weight_g=cooked_weight_g, **(advanced or {}))
        if name is not None:
            name = cf.check_name(name)
        if servings is not None:
            cf.check_positive(servings, "servings")
        if ingredients is not None:
            cf.check_ingredient_specs(ingredients)
        food = self._get_food_raw(food_id)
        if not cf.is_recipe(food):
            raise ValueError(f"{food_id} is a {cf.food_type(food)}, not a recipe or meal")
        if cf.food_type(food) == "MEAL":
            _check_meal_fields(servings=servings, notes=notes or None,
                               cooked_weight_g=cooked_weight_g, **(advanced or {}))
        if name is not None:
            cf.set_food_name(food, name)
        if notes is not None:
            food["notes"] = notes
        if servings is not None:
            cf.set_servings(food, servings)
        if cooked_weight_g is not None:
            cf.set_cooked_weight(food, cooked_weight_g or None)
        cf.set_advanced_info(food, **(advanced or {}))
        if ingredients is not None:
            food["ingredients"]["items"] = self._build_ingredients(
                ingredients, cf.items(food["ingredients"])
            )
        return self._summary_after_save(self._save_food(food, update_logged_entries))

    def reorder_recipe_ingredients(self, food_id: int, order: list,
                                   update_logged_entries: bool | None = None) -> dict | None:
        """Put a recipe's ingredients in a new order; None if already in it.

        ``order`` lists every ingredient once, by ingredient_id or by its
        1-based position. The server keeps ingredient rows in the order they
        were created, so the rows are saved again as new rows in the new
        order (with new ingredient_ids); amounts and measures are unchanged.
        The mobile app does the same. As with any edit, a recipe in use needs
        ``update_logged_entries`` (else FoodInUseError).
        """
        cf.check_id(food_id, "food_source_id")
        _check_flag(update_logged_entries)
        food = self._get_food_raw(food_id)
        if not cf.is_recipe(food):
            raise ValueError(f"{food_id} is a {cf.food_type(food)}, not a recipe or meal")
        rows = cf.items(food["ingredients"])
        new = cf.reorder_ingredients(rows, order)
        if [r["id"] for r in new] == [r["id"] for r in rows]:
            return None
        food["ingredients"]["items"] = [dict(copy.deepcopy(r), id="A") for r in new]
        return self._summary_after_save(self._save_food(food, update_logged_entries))

    def edit_custom_food(
        self,
        food_id: int,
        name: str | None = None,
        notes: str | None = None,
        nutrients: dict | None = None,
        per_grams: float = 100.0,
        measures: list[dict] | None = None,
        update_logged_entries: bool | None = None,
        advanced: dict | None = None,
    ) -> dict:
        """Change a custom (non-recipe) food.

        Args:
            nutrients: {nutrient id or name: amount} for ``per_grams`` grams.
                Unlisted nutrients are left as they are.
            measures: Replacement serving sizes, [{name, grams, quantity=1}].
        """
        cf.check_id(food_id, "food_source_id")
        _check_flag(update_logged_entries)
        _check_changes(name=name, notes=notes, nutrients=nutrients or None,
                       measures=measures, **(advanced or {}))
        if name is not None:
            name = cf.check_name(name)
        cf.check_positive(per_grams, "per_grams")
        food = self._get_food_raw(food_id)
        if cf.is_recipe(food):
            raise ValueError(f"{food_id} is a {cf.food_type(food)}; use edit_recipe")
        if food.get("owner") != int(self.user_id):
            raise ValueError(f"{food_id} is not one of your custom foods")
        if name is not None:
            cf.set_food_name(food, name)
        if notes is not None:
            food["notes"] = notes
        if nutrients:
            cf.set_nutrients(food, nutrients, per_grams)
        if measures is not None:
            cf.set_food_measures(food, measures)
        cf.set_advanced_info(food, **(advanced or {}))
        return self._summary_after_save(self._save_food(food, update_logged_entries))

    def copy_food(self, food_id: int, name: str | None = None,
                  food_types: tuple[str, ...] | None = None) -> dict:
        """Save a copy of a food, recipe or meal under a new id (only
        ``food_types``, if given)."""
        cf.check_id(food_id, "food_source_id")
        if name is not None:
            name = cf.check_name(name)
        food = self._get_food_raw(food_id)
        if food_types and cf.food_type(food) not in food_types:
            raise ValueError(f"{food_id} is a {cf.food_type(food)}, not a "
                             f"{' or '.join(food_types)}")
        food = copy_for_new(food)
        food["owner"] = int(self.user_id)
        cf.set_food_name(food, name or f"{cf.food_name(food)} (copy)")
        return self._summary_after_save(self._save_food(food, None))

    def delete_custom_food(self, food_id: int, delete_usages: bool = False,
                           food_types: tuple[str, ...] | None = None) -> dict:
        """Delete a custom food, recipe or meal (only ``food_types``, if given).

        Refuses if it is used anywhere unless delete_usages is True, in which
        case Cronometer deletes those diary servings and ingredient rows too.
        """
        cf.check_id(food_id, "food_source_id")
        if not isinstance(delete_usages, bool):
            raise ValueError(f"delete_usages must be true or false, not {delete_usages!r}")
        food = self._get_food_raw(food_id)
        if food.get("owner") != int(self.user_id):
            raise ValueError(f"{food_id} is not one of your custom foods")
        if food_types and cf.food_type(food) not in food_types:
            raise ValueError(f"{food_id} is a {cf.food_type(food)}, not a "
                             f"{' or '.join(food_types)}")
        usage = self.food_usage(food_id)
        if (usage["diary_servings"] or usage["recipes"] or usage["meals"]) and not delete_usages:
            raise FoodInUseError(food_id, usage)
        self._food_rpc("deleteFood", [("I", int(food_id))])
        return {"food_source_id": food_id, "name": cf.food_name(food), "usage": usage}

    # ── Diary days: exercises, biometrics, energy expenditure ────────────

    MAX_DIARY_DAYS = 62

    def get_user(self) -> dict:
        """The logged-in User (profile, settings, weight history), decoded.

        Re-issues authenticate(), which is what the web app does on every
        page load; it is the only call that returns the profile.
        """
        self.authenticate()
        body = GWT_AUTHENTICATE.replace("{gwt_header}", self.gwt_header)
        raw = self._gwt_post(body)
        new_nonce = self._cookie_value("sesnonce")  # this call rotates the nonce
        if new_nonce:
            self.nonce = new_nonce
        self._diary_groups = self._parse_diary_groups(raw) or self._diary_groups
        return gwt_foods.decode_response(raw)

    def get_day_info(self, day: date) -> dict:
        """Everything logged on one day (getDayInfo), as decoded GWT dicts."""
        return self._food_rpc("getDayInfo", [(gwt_foods.DAY, diary.day_obj(day)), ("I", _USER_ID)])

    def _days(self, start: date | None, end: date | None) -> list[date]:
        start = start or date.today()
        end = end or start
        if end < start:
            raise ValueError("end date is before start date")
        n = (end - start).days + 1
        if n > self.MAX_DIARY_DAYS:
            raise ValueError(f"date range too long ({n} days; max {self.MAX_DIARY_DAYS})")
        return [start + timedelta(days=i) for i in range(n)]

    def _group_names(self) -> dict[int, str]:
        return {grp["wire_index"]: grp["name"] for grp in self.diary_groups}

    def get_exercises(self, start: date | None = None, end: date | None = None) -> list[dict]:
        """Exercise entries (workouts, manual entries and tracker activity)."""
        out = []
        for d in self._days(start, end):
            info = self.get_day_info(d)
            groups = self._group_names()
            out += [diary.summarize_exercise(e, groups) for e in diary.entries(info, "Exercise")]
        return out

    def get_diary_order(self, day: date) -> list[dict]:
        """A day's diary groups with their entries in display order."""
        info = self.get_day_info(day)
        layout = diary.group_layout(info)
        food_ids = [e["food_id"] for rows in layout.values() for e in rows
                    if gwt_foods.short_class(e) == "Serving"]
        foods = self.get_foods_raw(food_ids) if food_ids else {}
        metrics = self.get_metrics() if any(
            "Biometric" in gwt_foods.short_class(e) for rows in layout.values() for e in rows
        ) else {}
        names = self._group_names()
        return [{
            "diary_group": names.get(slot, f"group {slot}"),
            "wire_index": slot,
            "entries": [{
                "position": i,
                "entry_id": e["id"],
                "kind": gwt_foods.short_class(e).replace("SleepBiometric", "Biometric"),
                "description": diary.entry_label(e, foods, metrics),
                "time": diary.fmt_time(e.get("time")),
            } for i, e in enumerate(rows, 1)],
        } for slot, rows in sorted(layout.items())]

    def reorder_diary_group(self, day: date, slot: int, order: list) -> int:
        """Reorder one diary group (see diary.reorder_group); returns how
        many entries changed."""
        changed = diary.reorder_group(self.get_day_info(day), slot, order)
        if changed:
            self._food_rpc("updateOrders", [
                ("java.util.List", {"$class": gwt_foods.ARRAY_LIST, "items": changed}),
                ("I", _USER_ID),
            ])
        return len(changed)

    def get_metrics(self) -> dict[int, dict]:
        """Biometric metric catalog: id -> {name, units: [(unit_id, name, factor)]}."""
        if getattr(self, "_metrics", None) is None:
            res = self._food_rpc("getMetrics", [("I", _USER_ID)])
            self._metrics = {
                m["id"]: {"name": m["name"],
                          "units": [(u["id"], u["name"], u["factor"]) for u in cf.items(m["units"])]}
                for m in cf.items(res)
            }
        return self._metrics

    def get_daily_biometrics(self, start: date | None = None, end: date | None = None) -> list[dict]:
        """Biometric entries per day, including tracker imports (sleep, HRV...)."""
        metrics = self.get_metrics()
        out = []
        for d in self._days(start, end):
            info = self.get_day_info(d)
            for e in diary.entries(info):
                if gwt_foods.short_class(e) not in ("Biometric", "SleepBiometric"):
                    continue
                out.append(diary.summarize_biometric(e, metrics))
        return out

    def get_diary(self, start: date | None = None, end: date | None = None,
                  nutrient_ids: set[int] | None = None) -> list[dict]:
        """The diary as the Diary page shows it, read live (getDayInfo), not
        from the rationed CSV export. Per day: every entry (foods, exercises,
        biometrics, notes) in display order with its ids, and the day's food
        nutrient totals. ``nutrient_ids`` picks the nutrients; None = all."""
        days = self._days(start, end)
        infos = {d: diary.entries(self.get_day_info(d)) for d in days}
        foods = self.get_foods_raw(sorted({e["food_id"] for es in infos.values() for e in es
                                           if gwt_foods.short_class(e) == "Serving"}))
        metrics = self.get_metrics() if any("Biometric" in gwt_foods.short_class(e)
                                            for es in infos.values() for e in es) else {}
        groups = {g["wire_index"]: g["name"] for g in self.diary_groups}
        user_id = int(self.user_id)
        out = []
        for d in days:
            ordered = sorted(infos[d], key=diary.display_key)
            out.append({
                "date": d.isoformat(),
                "entries": [diary.summarize_entry(e, foods, metrics, groups, user_id, nutrient_ids)
                            for e in ordered],
                "totals": diary.pick_nutrients(diary.food_totals(ordered, foods), nutrient_ids),
            })
        return out

    def get_diary_nutrition(self, start: date | None = None, end: date | None = None,
                            nutrient_ids: set[int] | None = None) -> list[dict]:
        """Each day's consumed nutrient totals, read live from the diary."""
        days = self._days(start, end)
        infos = {d: diary.entries(self.get_day_info(d), "Serving") for d in days}
        foods = self.get_foods_raw(sorted({e["food_id"] for es in infos.values() for e in es}))
        return [{"date": d.isoformat(), "foods_logged": len(infos[d]),
                 "totals": diary.pick_nutrients(diary.food_totals(infos[d], foods), nutrient_ids)}
                for d in days]

    def get_energy_expenditure(self, start: date | None = None, end: date | None = None) -> dict:
        """The Diary page's Energy Expenditure breakdown, per day."""
        days = self._days(start, end)
        user = self.get_user()
        foods: dict[int, dict] = {}
        out = []
        for d in days:
            info = self.get_day_info(d)
            day_entries = diary.entries(info)
            need = {e["food_id"] for e in day_entries
                    if gwt_foods.short_class(e) == "Serving" and e["food_id"] not in foods}
            if need:
                foods.update(self.get_foods_raw(sorted(need)))
            totals = diary.day_totals(day_entries, foods)
            out.append(diary.energy_expenditure(totals, user, d))
        return {"profile": diary.profile(user, days[-1]), "days": out}

    # --- targets and profile (see targets.py) ---------------------------------

    def get_nutrient_targets(self) -> list[dict]:
        """Raw target rows: [{id, min, max, vis, custom}] (REST)."""
        return self._rest("GET", TARGETS_URL).json()

    def set_nutrient_target(self, target: dict) -> None:
        """Save one nutrient target (a GWT Target from targets.target_obj)."""
        self._food_rpc("setTarget", [(gwt_foods.TARGET, target), ("I", _USER_ID)])

    def init_targets(self) -> None:
        """Recompute default (non-custom) targets from the profile, as the web
        app does after any profile change."""
        self._food_rpc("initTargets", [("I", _USER_ID)])

    def set_preference(self, key: str, value: str | None) -> None:
        """Set a user preference; None removes it."""
        self._food_rpc("setUserPreference", [
            ("I", _USER_ID), (gwt_foods.STRING, key), (gwt_foods.STRING, value),
        ])

    def update_profile(self, birthday: date, sex: str, reproductive_status: str) -> None:
        """Save sex, birthday and pregnancy/lactation status. Call
        init_targets() afterwards so the DRI defaults follow."""
        self._rest("PUT", PROFILE_URL, json={
            "birthdate": birthday.isoformat(),
            "gender": sex,
            "reproductiveStatus": reproductive_status,
        })

    def get_macro_templates_raw(self) -> list[dict]:
        """Saved macro target templates as GWT MacroTargetTemplate dicts."""
        res = self._food_rpc("getMacroTargetTemplates", [("I", _USER_ID)])
        return cf.items(res)

    def get_day_macro_template(self, day: date) -> dict | None:
        """The macro template pinned to a day, or None if the day follows the
        weekly schedule."""
        return self._food_rpc("getDailyMacroTargetTemplate",
                              [("I", _USER_ID), (gwt_foods.DAY, diary.day_obj(day))])

    def apply_macro_template(self, day: date, template: dict) -> None:
        """Use a saved template for one day (the Daily Target Editor's
        "Choose a Template" option): the template, with the day set, is sent
        to updateDailyTargetTemplate."""
        self.authenticate()
        t = dict(template, day=diary.day_obj(day))
        body = gwt_foods.encode_request(self.gwt_header, "updateDailyTargetTemplate", [
            (gwt_foods.STRING, self.nonce), ("I", int(self.user_id)),
            (gwt_foods.MACRO_TARGET_TEMPLATE, t),
        ])
        raw = self._gwt_post(body)
        # Success: //OK[1,2,1,["...ResponseEvent...","Success"],0,7]
        if "Success" not in raw:
            raise RuntimeError(f"updateDailyTargetTemplate failed: {raw[:300]}")


def _kind(ftype: str) -> tuple[str, str]:
    """What to call a food type in messages, and the tool that lists it."""
    kind = {"RECIPE": "recipe", "MEAL": "meal"}.get(ftype, "food")
    return kind, "list_custom_foods" if kind == "food" else "list_recipes"


def _check_flag(update_logged_entries) -> None:
    if update_logged_entries is not None and not isinstance(update_logged_entries, bool):
        raise ValueError("update_logged_entries must be true, false or left out, "
                         f"not {update_logged_entries!r}")


def _check_changes(**changes) -> None:
    """Refuse an edit that changes nothing: saving it anyway could still
    copy and retire a logged food."""
    if all(v is None for v in changes.values()):
        raise ValueError("nothing to change: give at least one field to edit")


def _check_meal_fields(**fields) -> None:
    """Meals have only a name and items, as in the web app's meal editor."""
    bad = [k for k, v in fields.items() if v is not None]
    if bad:
        raise ValueError(f"meals don't have {', '.join(bad)} (only a name and items); "
                         "use a recipe for those")


def copy_for_new(food: dict) -> dict:
    """A deep copy of ``food`` that addFood will save as a new food.

    The web app only zeroes the id; the server assigns fresh measure and
    ingredient rows.
    """
    new = copy.deepcopy(food)
    new["id"] = 0
    return new
