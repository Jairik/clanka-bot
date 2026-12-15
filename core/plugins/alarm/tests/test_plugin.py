from __future__ import annotations

import json
import time

import pytest


def call(fn, args=None, **kw):
    out = fn(args if args is not None else {}, **kw)
    assert isinstance(out, str)
    return json.loads(out)


def ring_one(h, when="10m", **fields):
    alarm = h.add(when, **fields)
    h.tick(alarm["due"] - h.clock())
    return alarm


# --- timer_start --------------------------------------------------------------------------------


def test_timer_start_timer(plugin, harness):
    out = call(plugin.timer_start, {"when": "10m", "label": "pasta"})
    assert out["message"].startswith("Timer set for 7:00 AM today (in 10m)")
    assert out["set"]["label"] == "pasta" and out["set"]["kind"] == "timer"
    assert list(harness.service.book.alarms) == [out["set"]["id"]]


def test_timer_start_alarm(plugin, harness):
    out = call(plugin.timer_start, {"when": "tomorrow 6:45"})
    assert out["message"] == "Alarm set for 6:45 AM tomorrow (in 23h 55m)."


def test_timer_start_repeating(plugin, harness):
    out = call(plugin.timer_start, {"when": "7:30am", "repeat": "weekdays", "label": "wake", "debrief": False})
    assert out["message"] == "Alarm set weekdays; the next one rings 7:30 AM today (in 40m)."
    assert out["set"]["repeat_text"] == "weekdays"
    assert harness.service.book.alarms[out["set"]["id"]].debrief is False


def test_timer_start_errors_come_back_as_json(plugin):
    assert "Try a length" in call(plugin.timer_start, {"when": "banana"})["error"]
    assert "say when" in call(plugin.timer_start, {})["error"]
    assert "no sound named" in call(plugin.timer_start, {"when": "5m", "sound": "kazoo"})["error"]


def test_blank_optional_arguments_are_dropped(plugin, harness):
    out = call(plugin.timer_start, {"when": "5m", "label": "", "repeat": None, "sound": ""})
    assert "error" not in out


def test_timer_start_maps_sunrise_and_lights(plugin, harness):
    out = call(plugin.timer_start, {"when": "7:00am", "label": "wake", "sunrise_minutes": 20,
                                    "lights": "pulse", "debrief": False})
    assert "error" not in out
    assert out["set"]["lights"] == "pulse" and out["set"]["sunrise_minutes"] == 20
    alarm = harness.service.book.alarms[out["set"]["id"]]
    assert (alarm.lights, alarm.sunrise_minutes) == ("pulse", 20)


def test_tool_schemas_describe_sunrise_and_lights(plugin):
    start = plugin.TIMER_START["parameters"]["properties"]
    update = plugin.TIMER_UPDATE["parameters"]["properties"]
    for props in (start, update):
        assert props["lights"]["type"] == "string" and "pulse" in props["lights"]["description"]
        assert props["sunrise_minutes"]["type"] == "integer"
        assert props["sunrise_minutes"]["minimum"] == 0 and props["sunrise_minutes"]["maximum"] == 120
        assert "20" in props["sunrise_minutes"]["description"]
        assert "sunrise" in props["sunrise_minutes"]["description"].lower()
    assert "20-minute sunrise and pulsing lights" in plugin.TIMER_START["description"]
    assert start["lights"] == update["lights"] and start["sunrise_minutes"] == update["sunrise_minutes"]


# --- timer_list ---------------------------------------------------------------------------------


def test_timer_list_empty_and_populated(plugin, harness):
    out = call(plugin.timer_list)
    assert out["alarms"] == [] and out["ringing"] == [] and out["now"] == "6:50 AM"
    assert out["timezone"] == "America/New_York" and out["default_sound"] == "beep"
    alarm = harness.add("10m", label="pasta")
    out = call(plugin.timer_list)
    assert [a["id"] for a in out["alarms"]] == [alarm["id"]]
    assert out["alarms"][0]["remaining_text"] == "10m"
    ring_one(harness, "5m", label="oven")
    out = call(plugin.timer_list)
    assert [a["label"] for a in out["ringing"]] == ["oven"]
    assert out["recent"][0]["event"] == "rang"


# --- timer_dismiss ------------------------------------------------------------------------------


def test_dismiss_ringing(plugin, harness):
    alarm = ring_one(harness, "10m", label="pasta")
    out = call(plugin.timer_dismiss)
    assert out["message"] == "Alarm off."
    assert [a["id"] for a in out["dismissed"]] == [alarm["id"]]
    assert harness.ringing() == []


def test_dismiss_by_id_or_label_when_ringing(plugin, harness):
    a = ring_one(harness, "10m", label="pasta")
    out = call(plugin.timer_dismiss, {"id": "PASTA"})
    assert [x["id"] for x in out["dismissed"]] == [a["id"]]


def test_dismiss_nothing_ringing(plugin, harness):
    assert call(plugin.timer_dismiss) == {"dismissed": [], "message": "Nothing is ringing."}


def test_dismiss_pending_one_off_cancels_it(plugin, harness):
    alarm = harness.add("30m", label="later")
    out = call(plugin.timer_dismiss, {"id": alarm["id"]})
    assert out["message"] == "Cancelled." and out["cancelled"]["id"] == alarm["id"]
    assert harness.service.book.alarms == {}


def test_dismiss_pending_repeating_alarm_skips_one_day(plugin, harness):
    alarm = harness.add("7:30am", repeat="weekdays", label="wake")
    out = call(plugin.timer_dismiss, {"id": "wake"})
    assert out["skipped"]["id"] == alarm["id"]
    assert out["message"].startswith("Skipped once; next ring")
    assert harness.service.book.alarms[alarm["id"]].due == alarm["due"] + 86400


def test_dismiss_unknown_id(plugin, harness):
    assert "no alarm or timer" in call(plugin.timer_dismiss, {"id": "ghost"})["error"]


def test_snooze_through_the_dismiss_tool(plugin, harness):
    alarm = ring_one(harness, "10m")
    out = call(plugin.timer_dismiss, {"snooze_minutes": 4})
    assert out["message"].startswith("Snoozed until") and out["snoozed"][0]["state"] == "snoozed"
    assert harness.service.book.alarms[alarm["id"]].due == harness.clock() + 240
    assert call(plugin.timer_dismiss, {"snooze": True}) == {"snoozed": [], "message": "Nothing is ringing."}


def test_dismiss_a_debrief_alarm_returns_the_text_for_hermes_to_say(plugin, harness):
    ring_one(harness, "7:00", label="wake")
    job = next(iter(harness.service.debriefs.jobs.values()))
    assert job.ready.wait(3)
    out = call(plugin.timer_dismiss)
    assert out["debrief"] == "Good morning. Sunny and 40 today."
    assert "Say the debrief" in out["message"]
    time.sleep(0.3)
    assert harness.say_calls == []                      # Hermes speaks it, not the daemon


# --- timer_update -------------------------------------------------------------------------------


def test_timer_update(plugin, harness):
    alarm = harness.add("7:30am", repeat="daily")
    assert call(plugin.timer_update, {"id": alarm["id"], "enabled": False})["updated"]["enabled"] is False
    assert call(plugin.timer_update, {"id": alarm["id"], "label": "gym", "sound": "chime"})["updated"]["label"] == "gym"
    moved = call(plugin.timer_update, {"id": alarm["id"], "lights": "rainbow", "sunrise_minutes": 15})["updated"]
    assert (moved["lights"], moved["sunrise_minutes"]) == ("rainbow", 15)
    moved = call(plugin.timer_update, {"id": alarm["id"], "when": "8am"})["updated"]
    assert moved["due_text"].startswith("8:00 AM")
    assert call(plugin.timer_update, {"id": "gym", "delete": True})["deleted"]["id"] == alarm["id"]
    assert harness.service.book.alarms == {}


def test_timer_update_errors(plugin, harness):
    assert call(plugin.timer_update, {}) == {"error": "id is required"}
    assert "no alarm or timer" in call(plugin.timer_update, {"id": "zzzz", "enabled": True})["error"]
    timer = harness.add("10m")
    assert "can't repeat" in call(plugin.timer_update, {"id": timer["id"], "repeat": "daily"})["error"]


# --- timer_sounds -------------------------------------------------------------------------------


def test_timer_sounds_list(plugin):
    out = call(plugin.timer_sounds, {"action": "list"})
    assert [s["name"] for s in out["sounds"]] == ["beep", "chime", "pulse"]
    assert set(out["sounds"][0]) == {"name", "builtin", "default", "duration_s"}
    assert call(plugin.timer_sounds, {}) == out                       # list is the default action


def test_timer_sounds_actions(plugin, harness, make_wav):
    assert "needs a url" in call(plugin.timer_sounds, {"action": "add"})["error"]
    assert "needs a sound name" in call(plugin.timer_sounds, {"action": "remove"})["error"]
    assert "unknown action" in call(plugin.timer_sounds, {"action": "dance", "name": "x"})["error"]
    assert call(plugin.timer_sounds, {"action": "set_default", "name": "chime"}) == {"default_sound": "chime"}
    assert call(plugin.timer_sounds, {"action": "test", "name": "pulse"}) == {"playing": "pulse"}
    assert harness.player.sessions[-1].key.startswith("test-")
    assert "no sound named" in call(plugin.timer_sounds, {"action": "set_default", "name": "ghost"})["error"]


def test_timer_sounds_add_refuses_private_urls(plugin):
    out = call(plugin.timer_sounds, {"action": "add", "url": "http://10.0.0.5/x.mp3"})
    assert "refused" in out["error"]


# --- daemon down --------------------------------------------------------------------------------


@pytest.fixture
def down(plugin, closed_port_url, monkeypatch):
    monkeypatch.setenv("CLANKA_ALARM_URL", closed_port_url)
    return plugin


@pytest.mark.parametrize("tool, args", [("timer_start", {"when": "5m"}), ("timer_list", {}), ("timer_dismiss", {}),
                                        ("timer_update", {"id": "x"}), ("timer_sounds", {"action": "list"})])
def test_tools_report_a_stopped_daemon_as_json(down, tool, args):
    out = call(getattr(down, tool), args)
    assert "alarm daemon isn't running" in out["error"]


def test_handlers_swallow_unexpected_exceptions(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "Client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("kaboom")))
    assert "kaboom" in call(plugin.timer_list)["error"]


def test_handlers_accept_extra_hermes_kwargs(plugin):
    assert "alarms" in call(plugin.timer_list, {}, task_id="t1", session_id="s")
    assert "alarms" in json.loads(plugin.timer_list(None))


# --- pre_llm_call hook --------------------------------------------------------------------------


def test_hook_ignores_everything_when_nothing_rings(plugin, harness):
    harness.add("10m")
    assert plugin.on_pre_llm_call(user_message="stop") is None
    assert plugin.on_pre_llm_call(user_message="snooze 5 minutes") is None


def test_hook_stops_a_ringing_alarm(plugin, harness):
    ring_one(harness, "10m")
    out = plugin.on_pre_llm_call(session_id="s", user_message="Stop the alarm!", platform="telegram")
    assert out == {"action": "block", "message": "Alarm off."}
    assert harness.ringing() == []
    assert harness.service.book.history[-1]["source"] == "chat:telegram"


def test_hook_snoozes_with_minutes(plugin, harness):
    alarm = ring_one(harness, "10m")
    out = plugin.on_pre_llm_call(user_message="snooze 5 minutes")
    assert out["action"] == "block" and out["message"].startswith("Snoozed until")
    assert harness.service.book.alarms[alarm["id"]].due == harness.clock() + 300


def test_hook_snooze_without_minutes_uses_the_default(plugin, harness):
    alarm = ring_one(harness, "10m")
    plugin.on_pre_llm_call(user_message="snooze")
    assert harness.service.book.alarms[alarm["id"]].due == harness.clock() + 9 * 60


@pytest.mark.parametrize("message", ["what time is it", "don't stop", "keep ringing", "",
                                     "please could you stop the alarm for me now because it is really loud here",
                                     None, 42, ["stop"]])
def test_hook_leaves_other_messages_alone_while_ringing(plugin, harness, message):
    ring_one(harness, "10m")
    assert plugin.on_pre_llm_call(user_message=message) is None
    assert len(harness.ringing()) == 1


def test_hook_with_a_debrief_alarm_says_the_debrief_on_the_speaker(plugin, harness):
    ring_one(harness, "7:00", label="wake")
    next(iter(harness.service.debriefs.jobs.values())).ready.wait(3)
    out = plugin.on_pre_llm_call(user_message="okay I'm up")
    assert out == {"action": "block", "message": "Alarm off. Here's your debrief."}
    assert harness.wait_say(5)
    assert harness.say_calls == ["Good morning. Sunny and 40 today."]


def test_hook_fails_open_when_the_daemon_is_down(down):
    assert down.on_pre_llm_call(user_message="stop") is None
    assert down.on_pre_llm_call(user_message="snooze 5 minutes") is None


def test_hook_never_raises(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "Client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("kaboom")))
    assert plugin.on_pre_llm_call(user_message="stop") is None


def test_hook_does_not_call_the_daemon_for_unrelated_text(plugin, closed_port_url, monkeypatch):
    monkeypatch.setattr(plugin, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("daemon contacted")))
    assert plugin.on_pre_llm_call(user_message="what's the weather") is None


# --- /alarm slash command -----------------------------------------------------------------------


def test_slash_set_parses_the_label(plugin, harness):
    out = plugin.slash_command("set 6:30am wake up")
    assert out.startswith("Set [") and '"wake up"' in out
    alarm = next(iter(harness.service.book.alarms.values()))
    assert (alarm.label, alarm.wall) == ("wake up", "06:30")


@pytest.mark.parametrize("args, when_wall, label", [
    ("set tomorrow 6:45 gym time", "06:45", "gym time"),
    ("set 7am every weekday wake up", "07:00", "wake up"),
    ("set 19:00", "19:00", ""),
    ("set friday 8am dentist", "08:00", "dentist"),
])
def test_slash_set_variants(plugin, harness, args, when_wall, label):
    assert plugin.slash_command(args).startswith("Set [")
    alarm = next(iter(harness.service.book.alarms.values()))
    assert (alarm.wall, alarm.label) == (when_wall, label)


def test_slash_set_with_a_bad_time(plugin, harness):
    out = plugin.slash_command("set gibberish")
    assert out.startswith("alarm: ") and harness.service.book.alarms == {}


def test_slash_timer_uses_bare_minutes(plugin, harness):
    assert plugin.slash_command("timer 10 pasta time").startswith("Set [")
    alarm = next(iter(harness.service.book.alarms.values()))
    assert (alarm.duration, alarm.label) == (600, "pasta time")


def test_slash_list_stop_snooze_cancel_sounds(plugin, harness):
    assert plugin.slash_command("") == "No alarms or timers."
    assert plugin.slash_command("stop") == "Nothing is ringing."
    assert plugin.slash_command("snooze") == "Nothing is ringing."
    alarm = ring_one(harness, "10m", label="pasta")
    assert "RINGING" in plugin.slash_command("list")
    assert plugin.slash_command("snooze 3").startswith("Snoozed until")
    assert harness.service.book.alarms[alarm["id"]].due == harness.clock() + 180
    harness.tick(180)
    assert plugin.slash_command("stop") == "Stopped pasta"
    other = harness.add("20m")
    assert plugin.slash_command(f"cancel {other['id']}").startswith("Deleted [")
    assert plugin.slash_command("sounds") == "*beep, chime, pulse"


def test_slash_help_for_unknown_or_incomplete_commands(plugin):
    assert plugin.slash_command("frobnicate").startswith("/alarm [list")
    assert plugin.slash_command("set").startswith("/alarm [list")
    assert plugin.slash_command("cancel").startswith("/alarm [list")


def test_slash_reports_a_stopped_daemon(down):
    assert down.slash_command("list").startswith("alarm: the alarm daemon isn't running")


def test_slash_snooze_out_of_range(plugin, harness):
    ring_one(harness, "10m")
    assert plugin.slash_command("snooze 999").startswith("alarm: ")


# --- registration -------------------------------------------------------------------------------


class FakeCtx:
    def __init__(self):
        self.tools, self.hooks, self.commands, self.cli = [], [], [], []

    def register_tool(self, **kw):
        self.tools.append(kw)

    def register_hook(self, name, fn):
        self.hooks.append((name, fn))

    def register_command(self, name, **kw):
        self.commands.append((name, kw))

    def register_cli_command(self, **kw):
        self.cli.append(kw)


def test_register(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    assert [t["name"] for t in ctx.tools] == ["timer_start", "timer_list", "timer_dismiss", "timer_update",
                                              "timer_sounds"]
    assert {t["toolset"] for t in ctx.tools} == {"alarm"}
    for tool in ctx.tools:
        assert tool["schema"]["name"] == tool["name"]
        props = tool["schema"]["parameters"]["properties"]
        assert set(tool["schema"]["parameters"]["required"]) <= set(props)
        assert tool["schema"]["description"] and callable(tool["handler"]) and tool["emoji"]
    assert ctx.hooks == [("pre_llm_call", plugin.on_pre_llm_call)]
    assert len(ctx.commands) == 1
    name, kw = ctx.commands[0]
    assert name == "alarm" and kw["busy_policy"] == "dispatch" and kw["handler"] is plugin.slash_command
    assert len(ctx.cli) == 1
    cli = ctx.cli[0]
    assert cli["name"] == "alarm" and callable(cli["setup_fn"]) and callable(cli["handler_fn"])


def test_registered_required_arguments(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    required = {t["name"]: t["schema"]["parameters"]["required"] for t in ctx.tools}
    assert required == {"timer_start": ["when"], "timer_list": [], "timer_dismiss": [], "timer_update": ["id"],
                        "timer_sounds": ["action"]}


def test_cli_setup_builds_a_parser_and_handler_exits_with_its_code(plugin, monkeypatch, harness):
    import argparse
    ctx = FakeCtx()
    plugin.register(ctx)
    parser = ctx.cli[0]["setup_fn"](argparse.ArgumentParser(prog="hermes alarm"))
    args = parser.parse_args(["timer", "10m", "pasta"])
    with pytest.raises(SystemExit) as exc:
        ctx.cli[0]["handler_fn"](args)
    assert exc.value.code == 0
    assert next(iter(harness.service.book.alarms.values())).label == "pasta"
