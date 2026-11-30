"""Times on diary entries: add with a time, and set or clear one later."""

import json
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from cronometer_mcp import diary, gwt_foods, server
from cronometer_mcp.client import CronometerClient

DAY = date(2000, 1, 1)


def at(hour, minute=0):
    return {"$class": gwt_foods.TIME, "hour": hour, "minute": minute, "second": 0}


def entry(eid, pos, time=None, cls=gwt_foods.SERVING, tz=None, group=2):
    return {"$class": cls, "id": eid, "order": group << 16 | pos, "time": time, "tz_offset": tz}


def day_info(*rows):
    return {"entries": {"$class": gwt_foods.ARRAY_LIST, "items": list(rows)}}


class TestPosition:
    GROUP = [entry("A", 1, at(8)), entry("B", 2, at(12))]

    @pytest.mark.parametrize("time,want", [
        (None, 3), (at(13), 3), (at(12), 3), (at(10), 1), (at(8), 1), (at(7), 0),
    ])
    def test_before_the_first_later_entry(self, time, want):
        assert diary.new_position(self.GROUP, time) == want

    def test_empty_group(self):
        assert diary.new_position([], at(8)) == diary.new_position([], None) == 1

    def test_before_an_entry_already_at_position_0(self):
        assert diary.new_position([entry("A", 0, at(8))], at(7)) == 0

    def test_among_tied_positions(self):
        """8:00 and 10:00 share position 1; 9:00 must still land between them."""
        rows = [entry("A", 1, at(8)), entry("B", 1, at(10))]
        rows.append(entry("C", diary.new_position(rows, at(9)), at(9)))
        assert [e["id"] for e in diary.group_layout(day_info(*rows))[2]] == ["A", "C", "B"]

    def test_tied_positions_show_untimed_first_then_by_time(self):
        rows = [entry("late", 1, at(12)), entry("none", 1), entry("early", 1, at(8))]
        assert [e["id"] for e in diary.group_layout(day_info(*rows))[2]] == ["none", "early", "late"]


class TestSetEntryTime:
    def _client(self, *rows):
        c = CronometerClient(username="t@x.com", password="pw")
        c._authenticated = True
        c.user_id = "42"
        c.get_day_info = MagicMock(return_value=day_info(*rows))
        c._food_rpc = MagicMock()
        return c

    def _sent(self, c):
        method, params = c._food_rpc.call_args.args
        return method, params[0]

    @pytest.mark.parametrize("cls,method", [
        (gwt_foods.SERVING, "editServing"), (gwt_foods.BIOMETRIC, "editBiometric"),
    ])
    def test_sends_the_entry_back_with_the_time(self, cls, method):
        c = self._client(entry("A", 3, cls=cls))
        c.set_entry_time(DAY, "A", (14, 30))
        name, (declared, sent) = self._sent(c)
        assert (name, declared) == (method, cls)
        assert (sent["id"], sent["order"], sent["time"]) == ("A", 2 << 16 | 3, at(14, 30))
        assert isinstance(sent["tz_offset"], int)

    def test_keeps_the_offset_the_entry_has(self):
        c = self._client(entry("A", 1, at(8), tz=60))
        c.set_entry_time(DAY, "A", (9, 0))
        assert self._sent(c)[1][1]["tz_offset"] == 60

    def test_clear(self):
        c = self._client(entry("A", 1, at(8), tz=60))
        c.set_entry_time(DAY, "A", None)
        assert self._sent(c)[1][1]["time"] is None

    @pytest.mark.parametrize("eid,msg", [("Z", "no entry 'Z'"), ("N", "edit_note"), ("X", "Exercise")])
    def test_other_entries_are_refused(self, eid, msg):
        c = self._client(entry("N", 1, cls=gwt_foods.NOTE), entry("X", 2, cls=gwt_foods.EXERCISE))
        with pytest.raises(ValueError, match=msg):
            c.set_entry_time(DAY, eid, (9, 0))
        c._food_rpc.assert_not_called()


class TestTools:
    @pytest.mark.parametrize("kw", [{}, {"time": "08:00", "clear_time": True}, {"time": "noon"}])
    def test_set_rejects_bad_arguments(self, kw):
        with patch.object(server, "_get_client") as get:
            assert json.loads(server.set_entry_time("2000-01-01", "A", **kw))["status"] == "error"
        get.return_value.set_entry_time.assert_not_called()

    def test_set_and_clear(self):
        with patch.object(server, "_get_client") as get:
            get.return_value.set_entry_time.side_effect = lambda d, i, t: {"time": t and at(*t)}
            assert json.loads(server.set_entry_time("2000-01-01", "A", "7:05"))["time"] == "07:05"
            assert json.loads(server.set_entry_time("2000-01-01", "A", clear_time=True))["time"] is None

    def test_adds_pass_the_time(self):
        with patch.object(server, "_get_client") as get, \
                patch.object(server, "_resolve_diary_group", return_value=(2, None)):
            get.return_value.add_serving.return_value = {"serving_id": "S"}
            get.return_value.add_biometric.return_value = "B"
            out = json.loads(server.add_food_entry(1, "2000-01-01", weight_grams=28, time="14:30"))
            assert out["entry"]["time"] == "14:30"
            server.add_biometric("weight", 150, "2000-01-01", time="06:15")
        assert get.return_value.add_serving.call_args.kwargs["at"] == (14, 30)
        assert get.return_value.add_biometric.call_args.kwargs["at"] == (6, 15)

    def test_bad_time_logs_nothing(self):
        with patch.object(server, "_get_client") as get:
            out = json.loads(server.add_food_entry(1, "2000-01-01", weight_grams=28, time="2:30 PM"))
        assert out["status"] == "error" and "HH:MM" in out["message"]
        get.return_value.add_serving.assert_not_called()
