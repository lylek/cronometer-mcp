"""Tests for nutrient targets, profile/energy settings and per-day macro templates.

Request bodies marked "captured" were recorded from the Cronometer web app.
"""

import json
from datetime import date
from unittest.mock import MagicMock

import pytest

from cronometer_mcp import diary
from cronometer_mcp import gwt_foods as g
from cronometer_mcp import nutrients
from cronometer_mcp import server
from cronometer_mcp import targets as tg
from cronometer_mcp.client import CronometerClient

from tests.test_diary import user

HEADER = "B82D6F42004DB8749BB1C2080E1A4479"
NONCE = "d965ea1adac20e2b0fef7a426cdc825f"
UID = 6979138
_PRE = f"7|0|{{n}}|https://cronometer.com/cronometer/|{HEADER}|com.cronometer.shared.rpc.CronometerService|"


# --- codec --------------------------------------------------------------------


def test_set_target_matches_captured_request():
    body = g.encode_request(HEADER, "setTarget", [
        (g.STRING, NONCE), (g.TARGET, tg.target_obj(10011, None, None, True, False)), ("I", UID),
    ])
    assert body == (
        _PRE.format(n=8) + "setTarget|java.lang.String/2004016611|" + g.TARGET + "|I|"
        + NONCE + "|1|2|3|4|3|5|6|7|8|6|0|0|0|10011|1|6979138|"
    )


def test_target_bounds_are_boxed_doubles_and_round_trip():
    body = g.encode_request(HEADER, "setTarget", [
        (g.STRING, NONCE), (g.TARGET, tg.target_obj(307, 2000, 4000.5, True, True)), ("I", UID),
    ])
    assert g.DOUBLE in body
    method, (_, target, uid) = g.RequestDecoder(body).call()
    assert (method, uid) == ("setTarget", UID)
    assert (target["min"], target["max"], target["custom"], target["nutrient_id"]) == (
        2000, 4000.5, True, 307)


def test_set_user_preference_matches_captured_requests():
    def pref(key, value):
        return g.encode_request(HEADER, "setUserPreference", [
            (g.STRING, NONCE), ("I", UID), (g.STRING, key), (g.STRING, value),
        ])
    head = "setUserPreference|java.lang.String/2004016611|I|" + NONCE + "|"
    assert pref("heightInCM", "181") == (
        _PRE.format(n=9) + head + "heightInCM|181|1|2|3|4|4|5|6|5|5|7|6979138|8|9|"
    )
    # Choosing "Default" BMR sends a null value.
    assert pref("bmr", None) == (
        _PRE.format(n=8) + head + "bmr|1|2|3|4|4|5|6|5|5|7|6979138|8|0|"
    )


TEMPLATE_RESPONSE = (
    '//OK[0,22.0,3,6,6,0,137024,5,0,0,23.0,3,0,2026,11,9,4,0,51.0,3,0,2,1,'
    '["com.cronometer.shared.targets.models.MacroTargetTemplate/3691130822",'
    '"java.lang.Boolean/476441737","java.lang.Double/858496421",'
    '"com.cronometer.shared.entries.models.Day/782579793","java.lang.Integer/3438268394",'
    '"Light Training Day"],0,7]'
)


def test_macro_template_decodes():
    t = g.decode_response(TEMPLATE_RESPONSE)
    assert (t["name"], t["id"], t["macro_mode"]) == ("Light Training Day", 137024, 6)
    assert (t["protein"], t["carbs"], t["fat"], t["calories"]) == (22.0, 51.0, 23.0, None)
    assert t["unknown_0"] is False and t["day"]["day"] == 9
    assert tg.template_summary(t)["macro_units"] == "percent of energy"


def test_macro_template_round_trips():
    t = g.decode_response(TEMPLATE_RESPONSE)
    body = g.encode_request(HEADER, "updateDailyTargetTemplate", [
        (g.STRING, NONCE), ("I", UID), (g.MACRO_TARGET_TEMPLATE, t),
    ])
    method, (_, uid, again) = g.RequestDecoder(body).call()
    assert (method, uid) == ("updateDailyTargetTemplate", UID)
    assert again == t


def test_booleans_and_floats_box_in_object_fields():
    enc = g._Encoder()
    enc.object(True)
    enc.object(2.5)
    enc.object(3)
    assert enc.strings == [g.BOOLEAN, g.DOUBLE, g.INTEGER]
    assert enc.out == ["1", "1", "2", "2.5", "3", "3"]


# --- nutrients ----------------------------------------------------------------


@pytest.mark.parametrize("key,nid", [
    ("Sodium", 307), ("sodium", 307), ("B12", 418), ("cobalamin", 418),
    ("Net Carbs", -1205), ("Beta-Hydroxybutyrate", 10011), (306, 306), ("306", 306),
])
def test_resolve_nutrient(key, nid):
    assert nutrients.resolve(key) == nid


def test_ambiguous_nutrient_needs_preference():
    with pytest.raises(ValueError, match="ambiguous"):
        nutrients.resolve("Vitamin A")
    assert nutrients.resolve("Vitamin A", prefer={320, 307}) == 320


def test_unknown_nutrient():
    with pytest.raises(ValueError):
        nutrients.resolve("unobtainium")
    with pytest.raises(ValueError):
        nutrients.resolve(99999)


def test_summarize_target_names_and_units():
    row = tg.summarize_target({"id": 418, "min": 2.4, "max": None, "vis": True, "custom": False})
    assert row == {"nutrient_id": 418, "nutrient": "B12 (Cobalamin)", "unit": "µg",
                   "min": 2.4, "max": None, "visible": True, "custom": False}


# --- profile ------------------------------------------------------------------


def test_profile_summary_reports_energy_settings():
    u = user(weights=[(date(2026, 11, 5), 66.3791)], settings={"heightUnit": "Inches"})
    u["body_fat_history"] = {"points": {"items": [
        {"day": {"day": 25, "month": 7, "year": 2026}, "value": 12.2},
        {"day": {"day": 25, "month": 12, "year": 2026}, "value": 11.0},
    ]}}
    p = tg.profile_summary(u, date(2026, 11, 9))
    assert (p["sex"], p["age"], p["height_cm"]) == ("Male", 54, 180.0)
    assert (p["body_fat_percent"], p["body_fat_logged"]) == (12.2, "2026-07-25")
    e = p["energy"]
    assert (e["bmr_kcal"], e["bmr_source"]) == (1524, "Mifflin-St Jeor")
    assert (e["activity_level"], e["baseline_activity_kcal"]) == ("Sedentary", 305)
    assert e["custom_energy_target_kcal"] is None and e["include_exercise_in_energy_target"]


def test_profile_summary_custom_bmr_and_activity():
    u = user(settings={"bmr": "1600", "calories.activity": "-1",
                       "calories.activity.custom": "400",
                       "targets.custom.energy.target": "2500",
                       "targets.include.exercises": "false"})
    e = tg.profile_summary(u, date(2026, 11, 9))["energy"]
    assert (e["bmr_kcal"], e["bmr_source"]) == (1600, "custom")
    assert (e["activity_level"], e["activity_multiplier"], e["baseline_activity_kcal"]) == (
        "Custom", None, 400)
    assert e["custom_energy_target_kcal"] == 2500.0
    assert e["include_exercise_in_energy_target"] is False


def test_resolve_choices():
    assert tg.resolve_activity("very active") == 0.9
    assert tg.resolve_activity("None") == 0.0
    assert tg.resolve_sex("female") == "Female"
    with pytest.raises(ValueError):
        tg.resolve_activity("couch")
    with pytest.raises(ValueError):
        tg.resolve_reproductive_status("Menopausal")


# --- client -------------------------------------------------------------------


def _client():
    c = CronometerClient(username="t@t.com", password="pw")
    c._authenticated = True
    c.nonce = NONCE
    c.user_id = str(UID)
    c.gwt_header = HEADER
    c.session = MagicMock()
    return c


def test_update_profile_puts_json():
    c = _client()
    c.update_profile(date(1972, 4, 3), "Male", "Normal")
    method, url = c.session.request.call_args[0]
    assert (method, url) == ("PUT", f"https://cronometer.com/api/v3/user/{UID}/profile")
    assert c.session.request.call_args[1]["json"] == {
        "birthdate": "1972-04-03", "gender": "Male", "reproductiveStatus": "Normal"}


def test_daily_macro_targets_fall_back_to_weekly_schedule():
    c = _client()
    c._gwt_post = MagicMock(return_value="//OK[0,[],0,7]")
    c.get_all_macro_schedules = MagicMock(return_value=[
        {"day_of_week": 2, "protein_g": 17.0, "fat_g": 23.0, "calories": None,
         "carbs_g": 60.0, "template_name": "Moderate Training Day", "template_id": 1},
    ])
    tue = c.get_daily_macro_targets(date(2026, 11, 10))
    assert tue["template_name"] == "Moderate Training Day"
    assert tue["source"] == "weekly_schedule"
    mon = c.get_daily_macro_targets(date(2026, 11, 16))
    assert mon["source"] == "none" and mon["template_name"] is None


def test_apply_macro_template_sends_template_with_day():
    c = _client()
    c._gwt_post = MagicMock(return_value='//OK[1,2,1,["x.ResponseEvent/1","Success"],0,7]')
    t = g.decode_response(TEMPLATE_RESPONSE)
    c.apply_macro_template(date(2026, 11, 10), t)
    method, (_, uid, sent) = g.RequestDecoder(c._gwt_post.call_args[0][0]).call()
    assert (method, uid, sent["id"], sent["name"]) == (
        "updateDailyTargetTemplate", UID, 137024, "Light Training Day")
    assert (sent["day"]["day"], sent["day"]["month"], sent["day"]["year"]) == (10, 11, 2026)
    assert t["day"]["day"] == 9  # the caller's template is not modified
    c._gwt_post.return_value = "//EX[2,1,[\"x.Exception/1\",\"boom\"],0,7]"
    with pytest.raises(RuntimeError):
        c.apply_macro_template(date(2026, 11, 10), t)


# --- tools --------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    c = MagicMock()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    return c


def _sent_target(client):
    return client.set_nutrient_target.call_args[0][0]


def test_set_nutrient_target_min_keeps_max_and_marks_custom(client):
    rows = [{"id": 307, "min": 1500.0, "max": 2300.0, "vis": True, "custom": False}]
    client.get_nutrient_targets.side_effect = [rows, [dict(rows[0], min=2000.0, custom=True)]]
    out = json.loads(server.set_nutrient_target("sodium", min_amount=2000))
    assert out["status"] == "success"
    t = _sent_target(client)
    assert (t["min"], t["max"], t["custom"], t["visible"]) == (2000.0, 2300.0, True, True)
    client.init_targets.assert_not_called()


def test_set_nutrient_target_clear_max_and_default(client):
    rows = [{"id": 313, "min": 1000.0, "max": 2000.0, "vis": False, "custom": True}]
    client.get_nutrient_targets.return_value = rows
    server.set_nutrient_target("fluoride", max_amount="none")
    assert _sent_target(client)["max"] is None
    server.set_nutrient_target("fluoride", use_default=True)
    assert _sent_target(client)["custom"] is False
    client.init_targets.assert_called_once()


def test_set_nutrient_target_rejects_bad_input(client):
    client.get_nutrient_targets.return_value = []
    out = json.loads(server.set_nutrient_target("sodium", min_amount=5, max_amount=1))
    assert out["status"] == "error"
    out = json.loads(server.set_nutrient_target("sodium", min_amount=5, use_default=True))
    assert out["status"] == "error"
    client.set_nutrient_target.assert_not_called()


def test_set_nutrient_target_no_change(client):
    client.get_nutrient_targets.return_value = [
        {"id": 307, "min": 1500.0, "max": 2300.0, "vis": True, "custom": False}]
    out = json.loads(server.set_nutrient_target("sodium", visible=True))
    assert out["message"] == "No change."
    client.set_nutrient_target.assert_not_called()


def test_get_nutrient_targets_filters(client):
    client.get_nutrient_targets.return_value = [
        {"id": 307, "min": 1500.0, "max": 2300.0, "vis": True, "custom": False},
        {"id": 313, "min": 4000.0, "max": 10000.0, "vis": False, "custom": False},
    ]
    out = json.loads(server.get_nutrient_targets(visible_only=True))
    assert [t["nutrient"] for t in out["targets"]] == ["Sodium"]
    out = json.loads(server.get_nutrient_targets(nutrients=["fluoride"]))
    assert [t["nutrient_id"] for t in out["targets"]] == [313]


def _prefs(client):
    return [c.args for c in client.set_preference.call_args_list]


def test_update_profile_energy_preferences(client):
    client.get_user.return_value = user()
    server.update_profile(bmr=1600.4, custom_activity_kcal=400, thermic_effect_of_food=False)
    assert _prefs(client) == [("bmr", "1600"), ("calories.activity", "-1"),
                              ("calories.activity.custom", "400"),
                              ("use.thermic.effect.food", "false")]
    client.update_profile.assert_not_called()
    client.init_targets.assert_not_called()


def test_update_profile_custom_energy_target_on_and_off(client):
    client.get_user.return_value = user()
    server.update_profile(custom_energy_target=2500)
    assert _prefs(client) == [("targets.include.exercises", "false"),
                              ("targets.custom.energy.target", "2500"),
                              ("targets.custom.energy.target.max", "2500")]
    client.set_preference.reset_mock()
    server.update_profile(custom_energy_target="off", bmr="default", activity_level="Lightly Active")
    assert _prefs(client) == [("bmr", None), ("calories.activity", "0.375"),
                              ("calories.activity.custom", "0"),
                              ("targets.include.exercises", "true"),
                              ("targets.custom.energy.target", None),
                              ("targets.custom.energy.target.max", None)]


def test_update_profile_sex_birthday_height_refresh_targets(client):
    client.get_user.return_value = user(sex="Female", repro="Pregnant")
    server.update_profile(birthday="1980-01-02", height_cm=170)
    client.update_profile.assert_called_once_with(date(1980, 1, 2), "Female", "Pregnant")
    assert _prefs(client) == [("heightInCM", "170")]
    client.init_targets.assert_called_once()


def test_update_profile_male_cannot_be_pregnant(client):
    client.get_user.return_value = user()
    out = json.loads(server.update_profile(reproductive_status="Pregnant"))
    assert out["status"] == "error"
    client.update_profile.assert_not_called()
    # Switching to Male resets the status.
    client.get_user.return_value = user(sex="Female", repro="Lactating")
    server.update_profile(sex="male")
    client.update_profile.assert_called_once_with(date(1972, 4, 3), "Male", "Normal")


def test_apply_macro_template_tool(client):
    client.get_macro_templates_raw.return_value = [g.decode_response(TEMPLATE_RESPONSE)]
    client.get_daily_macro_targets.return_value = {"template_name": "Light Training Day"}
    out = json.loads(server.apply_macro_template("light training day", "2026-11-10"))
    assert out["status"] == "success"
    day, template = client.apply_macro_template.call_args[0]
    assert day == date(2026, 11, 10) and template["id"] == 137024
    out = json.loads(server.apply_macro_template("Rest Day"))
    assert out["status"] == "error" and "Light Training Day" in out["message"]


# --- weight goal ----------------------------------------------------------------

WEIGHT = 66.37910687200001  # 146.34 lb


def _goal_user(**settings):
    return user(weights=[(date(2026, 11, 5), WEIGHT)], settings=settings)


def test_rate_kcal_matches_website():
    # Energy targets the website showed at 1829 kcal maintenance.
    assert [1829 + tg.rate_kcal(-r) for r in (0.25, 0.5, 0.75, 2)] == [1704, 1580, 1455, 831]
    assert tg.rate_kcal(0.5) == 249


def test_weight_goal_summary_maintain():
    w = tg.weight_goal_summary(_goal_user(weightGoal="0"), date(2026, 11, 10))
    assert (w["goal"], w["energy_target_kcal"], w["forecast_date"]) == ("Maintain Weight", 1829, None)
    assert w["goal_weight_lb"] == w["current_weight_lb"] == 146.34
    assert w["in_effect"] and w["replaced_by"] is None


def test_weight_goal_summary_matches_website_forecast():
    u = _goal_user(weightGoal="-0.25", wgkg="63.5029")
    w = tg.weight_goal_summary(u, date(2026, 11, 10))
    assert (w["goal"], w["goal_weight_lb"], w["rate_kg_per_week"]) == ("Lose Weight", 140.0, -0.113)
    assert (w["energy_target_kcal"], w["forecast_date"]) == (1704, "2027-05-07")
    u = _goal_user(weightGoal="-2", wgkg="63.5029")
    assert tg.weight_goal_summary(u, date(2026, 11, 10))["forecast_date"] == "2026-12-02"


def test_weight_goal_replaced_by_custom_energy_or_guided_plan():
    w = tg.weight_goal_summary(_goal_user(**{"targets.custom.energy.target": "2500"}))
    assert (w["in_effect"], w["replaced_by"]) == (False, "custom energy target")
    w = tg.weight_goal_summary(_goal_user(**{"active.weight.goal": "{}"}))
    assert w["replaced_by"] == "Guided Goal Plan"


def test_resolve_goal():
    lose = 140 * tg.LB_KG
    assert tg.resolve_goal(WEIGHT, lose, 0.25, 0) == (-0.25, round(lose, 4))
    assert tg.resolve_goal(WEIGHT, 70, None, -0.5) == (0.5, 70)  # keeps pace, flips direction
    assert tg.resolve_goal(WEIGHT, WEIGHT + 0.001, 1, 0) == (0.0, None)
    for rate, current in ((None, 0), (0, 0), (-1, 0), (2.5, 0)):
        with pytest.raises(ValueError):
            tg.resolve_goal(WEIGHT, lose, rate, current)


def test_set_weight_goal_writes_rate_and_goal(client):
    client.get_user.return_value = _goal_user(weightGoal="0")
    out = json.loads(server.set_weight_goal(goal_weight=140, rate_per_week=0.25))
    assert out["status"] == "success"
    assert _prefs(client) == [("weightGoal", "-0.25"), ("wgkg", "63.5029")]


def test_set_weight_goal_kg_and_rate_only(client):
    client.get_user.return_value = _goal_user(weightGoal="-0.25", wgkg="63.5029")
    server.set_weight_goal(rate_per_week=0.5)
    assert _prefs(client) == [("weightGoal", "-0.5"), ("wgkg", "63.5029")]
    client.set_preference.reset_mock()
    server.set_weight_goal(goal_weight=70, rate_per_week=0.5, units="kg")
    assert _prefs(client) == [("weightGoal", "1.10231"), ("wgkg", "70")]


def test_set_weight_goal_maintain_and_no_change(client):
    client.get_user.return_value = _goal_user(weightGoal="-0.25", wgkg="63.5029")
    server.set_weight_goal(maintain=True)
    assert _prefs(client) == [("weightGoal", "0"), ("wgkg", None)]
    client.set_preference.reset_mock()
    client.get_user.return_value = _goal_user(weightGoal="0")
    out = json.loads(server.set_weight_goal(maintain=True))
    assert out["message"] == "Nothing to change."
    client.set_preference.assert_not_called()


@pytest.mark.parametrize("settings,kw", [
    ({"targets.custom.energy.target": "2500"}, dict(goal_weight=140, rate_per_week=0.5)),
    ({"active.weight.goal": "{}"}, dict(maintain=True)),
    ({"weightGoal": "0"}, dict(goal_weight=140)),            # no rate to keep
    ({"weightGoal": "0"}, dict(rate_per_week=0.5)),          # no goal weight
    ({"weightGoal": "0"}, dict(goal_weight=140, rate_per_week=3)),
    ({"weightGoal": "0"}, dict(goal_weight=140, units="stone")),
    ({"weightGoal": "0"}, dict(maintain=True, goal_weight=140)),
    ({"weightGoal": "0"}, dict()),
])
def test_set_weight_goal_rejects(client, settings, kw):
    client.get_user.return_value = _goal_user(**settings)
    assert json.loads(server.set_weight_goal(**kw))["status"] == "error"
    client.set_preference.assert_not_called()


# --- goal-rate review -------------------------------------------------------------


@pytest.mark.parametrize("baseline,sex,rate,expect", [
    (1819, "Male", -0.5, "SAFE"),               # what the website showed: tier 3
    (1819, "Male", -0.75, "NOT_RECOMMENDED"),
    (1600, "Male", -0.25, "NOT_RECOMMENDED"),   # tier 1: any loss
    (2050, "Male", -1, "CAUTIOUS"),             # tier 5
    (2050, "Male", -1.25, "NOT_RECOMMENDED"),
    (2200, "Male", -1.25, "CAUTIOUS"),          # tier 6
    (2200, "Male", -1.5, "NOT_RECOMMENDED"),
    (1830, "Female", -1.25, "CAUTIOUS"),        # female thresholds are lower
    (1300, "Female", 2, "SAFE"),                # gains are never reviewed
])
def test_rate_review(baseline, sex, rate, expect):
    assert tg.rate_review(baseline, sex, rate) == expect


def test_weight_goal_summary_reports_review():
    w = tg.weight_goal_summary(_goal_user(weightGoal="-1", wgkg="60"), date(2026, 11, 10))
    assert (w["rate_review"], w["low_rate_warning_acknowledged"]) == ("NOT_RECOMMENDED", False)


def test_set_weight_goal_needs_acknowledgement_for_low_energy_rates(client):
    client.get_user.return_value = _goal_user(weightGoal="0")
    out = json.loads(server.set_weight_goal(goal_weight=140, rate_per_week=1))
    assert out["status"] == "error" and "acknowledge_low_energy_warning" in out["message"]
    client.set_preference.assert_not_called()
    server.set_weight_goal(goal_weight=140, rate_per_week=1, acknowledge_low_energy_warning=True)
    assert _prefs(client) == [("weightGoal", "-1"), ("wgkg", "63.5029"),
                              ("weight.goal.aggressive.rate.ack", "true")]


def test_set_weight_goal_kg_maximum_is_one_kg(client):
    client.get_user.return_value = _goal_user(weightGoal="0")
    out = json.loads(server.set_weight_goal(goal_weight=80, rate_per_week=1, units="kg"))
    assert out["status"] == "success"
    assert _prefs(client)[0] == ("weightGoal", "2.20462")
    out = json.loads(server.set_weight_goal(goal_weight=80, rate_per_week=1.1, units="kg"))
    assert out["status"] == "error"


# --- macro settings -----------------------------------------------------------------

MACRO_PREFS = {
    "macroIndex": "0", "macroProtein": "16", "macroCarbs": "60", "macroLipids": "20",
    "targets.fixed.protein": "135", "targets.fixed.protein.max": "135",
    "targets.fixed.total.carbs": "300", "targets.fixed.total.carbs.max": "300",
    "targets.fixed.net.carbs": "270", "targets.fixed.net.carbs.max": "270",
    "targets.fixed.fats": "70", "targets.fixed.fats.max": "70",
    "targets.macros.netcarbs": "false", "targets.macros.fiber": "false",
    "targets.macros.sugaralcohol": "true", "targets.macros.allulose": "true",
    "targets.macros.fructose": "true", "targets.include.exercises": "true",
    "enable.macro.scheduler": "true",
}


def test_macro_settings_summary():
    m = tg.macro_settings_summary(user(settings=MACRO_PREFS))
    assert m["mode"] == "Fixed Targets"
    assert m["ratios_percent"] == {"protein": 16.67, "carbs": 62.5, "fat": 20.83}
    assert m["fixed_targets_g"] == {"protein": 135, "net_carbs": 270, "total_carbs": 300, "fat": 70}
    assert (m["track_carbs_as"], m["net_carbs_subtract"]) == ("total", ["fiber"])
    assert m["add_expenditure_above_baseline"] is True
    assert m["applies_to"].startswith("days with no template")


def test_macro_settings_defaults():
    m = tg.macro_settings_summary(user(settings={}))
    assert (m["mode"], m["track_carbs_as"], m["net_carbs_subtract"]) == (
        "Fixed Targets", "net", ["fiber", "sugar_alcohols"])
    assert m["applies_to"] == "every day"


def test_update_macro_settings_ratios_mode(client):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    out = json.loads(server.update_macro_settings(mode="ratios", protein_percent=25,
                                                  carbs_percent=50, fat_percent=25))
    assert out["status"] == "success"
    assert _prefs(client) == [("macroIndex", "6"), ("macroProtein", "25"),
                              ("macroCarbs", "50"), ("macroLipids", "25")]


def test_update_macro_settings_fixed_and_carb_tracking(client):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    server.update_macro_settings(protein_g=140, carbs_g=250, track_carbs_as="net",
                                 net_carbs_subtract=["fiber", "sugar alcohols"])
    assert _prefs(client) == [
        ("targets.macros.netcarbs", "true"),
        ("targets.fixed.protein", "140"), ("targets.fixed.protein.max", "140"),
        ("targets.fixed.net.carbs", "250"), ("targets.fixed.net.carbs.max", "250"),
        ("targets.macros.sugaralcohol", "false"),
    ]


def test_update_macro_settings_no_change(client):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    out = json.loads(server.update_macro_settings(mode="fixed", fat_g=70,
                                                  net_carbs_subtract=["fiber"]))
    assert out["message"] == "Nothing to change."
    client.set_preference.assert_not_called()


# 70 kg, 180 cm man with no body fat logged: the estimate gives 60.75 kg lean mass.
KETO = {"macroIndex": "5", "targets.custom.energy.target": "2000"}


def test_keto_summary_default_program():
    k = tg.macro_settings_summary(user(settings=KETO))["keto_calculator"]
    assert (k["program"], k["protein_g_per_kg_lean_mass"], k["carb_limit_g"],
            k["exercise_carb_bonus"]) == ("Moderate", 1.5, 40, True)
    assert (k["lean_body_mass_kg"], k["body_fat_source"]) == (60.8, "estimated from height and weight")
    # protein 1.5 x 60.75 = 91; fat = (2000 - (91 + 40) x 4) / 9
    assert k["targets_g"] == {"protein": 91, "carbs": 40, "fat": 164.0}
    assert k["energy_target_kcal"] == 2000


def test_keto_summary_keto_fast_replaces_energy_target():
    k = tg.keto_summary(user(settings={**KETO, "macro.keto.level": "Keto Fast"}))
    # 3.5 kcal per lb of lean mass
    assert k["energy_target_kcal"] == 469
    assert k["targets_g"] == {"protein": 30, "carbs": 10, "fat": 34.3}
    assert k["exercise_carb_bonus"] is False


def test_keto_summary_custom_and_pregnancy():
    prefs = {**KETO, "macro.keto.level": "Custom", "macro.keto.protein": "2",
             "macro.keto.carb": "25", "macro.keto.bonus": "false"}
    k = tg.keto_summary(user(settings=prefs, sex="Female", repro="Pregnant"))
    # women's estimate adds 3% body fat: lean mass 58.65 kg; pregnancy adds 25 g protein
    assert k["lean_body_mass_kg"] == 58.6
    assert (k["program"], k["exercise_carb_bonus"]) == ("Custom", False)
    assert k["targets_g"]["protein"] == 142  # 2 x 58.65 + 25
    assert k["targets_g"]["carbs"] == 25


def test_keto_summary_logged_body_fat():
    u = user(settings=KETO)
    u["body_fat_history"] = {"points": {"items": [
        {"day": diary.day_obj(date(2026, 1, 1)), "value": 20.0}]}}
    k = tg.keto_summary(u, date(2026, 2, 1))
    assert (k["body_fat_percent"], k["body_fat_source"]) == (20.0, "logged 2026-01-01")
    assert k["lean_body_mass_kg"] == 56.0
    assert k["targets_g"]["protein"] == 84


@pytest.mark.parametrize("name,want", [("relaxed", "Relaxed"), ("CUSTOM", "Custom"),
                                       ("Moderate", "Moderate")])
def test_resolve_keto_program(name, want):
    assert tg.resolve_keto_program(name) == want


def test_update_macro_settings_keto_program(client):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    server.update_macro_settings(mode="keto", keto_program="rigorous")
    assert _prefs(client) == [("macroIndex", "5"), ("macro.keto.level", "Rigorous")]


def test_update_macro_settings_keto_custom(client):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    server.update_macro_settings(keto_program="custom", keto_protein_g_per_kg=1.2,
                                 keto_carb_limit_g=30, keto_exercise_carb_bonus=False)
    assert _prefs(client) == [("macro.keto.level", "Custom"), ("macro.keto.protein", "1.2"),
                              ("macro.keto.carb", "30"), ("macro.keto.bonus", "false")]


@pytest.mark.parametrize("kw", [
    dict(mode="paleo"),
    dict(keto_program="carnivore"),
    dict(keto_program="keto fast"),  # only for Mercola study members
    dict(keto_carb_limit_g=30),  # saved program is Moderate, not Custom
    dict(keto_program="moderate", keto_protein_g_per_kg=1.2),
    dict(keto_program="custom", keto_protein_g_per_kg=0),
    dict(protein_percent=30, carbs_percent=40),
    dict(protein_percent=30, carbs_percent=40, fat_percent=20),
    dict(track_carbs_as="gross"),
    dict(net_carbs_subtract=["starch"]),
    dict(fat_g=-5),
])
def test_update_macro_settings_rejects(client, kw):
    client.get_user.return_value = user(settings=MACRO_PREFS)
    assert json.loads(server.update_macro_settings(**kw))["status"] == "error"
    client.set_preference.assert_not_called()


def test_update_profile_add_expenditure_above_baseline(client):
    client.get_user.return_value = user()
    server.update_profile(custom_energy_target=2500, add_expenditure_above_baseline=True)
    assert _prefs(client) == [("targets.custom.energy.target", "2500"),
                              ("targets.custom.energy.target.max", "2500"),
                              ("targets.include.exercises", "true")]


# The Diary's energy target, as the web app showed it on three days: the
# target before activity plus the expenditure above BMR + baseline activity.
@pytest.mark.parametrize("day, weight_day, weight, burned, shown", [
    (date(2026, 12, 13), date(2026, 12, 13), 65.129, 2671.8, 2921),  # food logged: TEF counts
    (date(2026, 12, 25), date(2026, 12, 17), 64.949, 1912.5, 2162),
    (date(2026, 12, 26), date(2026, 12, 17), 64.949, 2449.5, 2699),
])
def test_day_energy_target_matches_the_diary(day, weight_day, weight, burned, shown):
    u = user(weights=[(weight_day, weight)], settings={"weightGoal": "0.5"})
    assert tg.day_energy_target(u, day, burned)["energy_target_kcal"] == shown


def test_day_energy_target_without_activity_or_with_the_switch_off():
    u = user(weights=[(date(2026, 12, 17), 64.949)], settings={"weightGoal": "0.5"})
    quiet = tg.day_energy_target(u, date(2026, 12, 26), 1700.0)
    assert (quiet["energy_target_kcal"], quiet["added_for_activity_kcal"]) == (2060, 0.0)
    off = user(weights=[(date(2026, 12, 17), 64.949)],
               settings={"weightGoal": "0.5", "targets.include.exercises": "false"})
    assert tg.day_energy_target(off, date(2026, 12, 26), 2449.5)["energy_target_kcal"] == 2060


def test_macro_grams_match_the_diary():
    # Moderate Training Day (17/60/23 %) at 2699 kcal showed 114.7 / 404.9 / 69.0 g.
    pct = {"protein_pct": 17.0, "carbs_pct": 60.0, "fat_pct": 23.0}
    assert tg.macro_grams(pct, 2699) == {"protein_g": 114.7, "carbs_g": 404.9, "fat_g": 69.0}


def test_get_macro_targets_adds_grams_on_a_ratio_day(monkeypatch):
    c = MagicMock()
    c.get_daily_macro_targets.return_value = {
        "macro_units": "percent_of_energy", "protein_pct": 17.0, "fat_pct": 23.0,
        "carbs_pct": 60.0, "calories": None, "template_name": "Moderate Training Day",
        "source": "day"}
    c.get_energy_expenditure.return_value = {"days": [{"burned_kcal": 2449.5}]}
    c.get_user.return_value = user(weights=[(date(2026, 12, 17), 64.949)],
                                   settings={"weightGoal": "0.5"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(server.get_macro_targets("2026-12-26"))
    assert out["grams"] == {"protein_g": 114.7, "carbs_g": 404.9, "fat_g": 69.0,
                            "energy_target_kcal": 2699, "before_activity_kcal": 2060,
                            "added_for_activity_kcal": 638.1}
    c.get_daily_macro_targets.return_value = {"macro_units": "grams", "protein_g": 100.0,
                                              "fat_g": 70.0, "carbs_g": 250.0}
    assert "grams" not in json.loads(server.get_macro_targets("2026-12-26"))
