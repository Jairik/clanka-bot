from __future__ import annotations

import json

import pytest

from alarm_plugin.clanka_alarm import cli


@pytest.fixture
def run(plugin, capsys):
    """Run ``alarm ARGS`` against the in-process daemon; returns (exit code, stdout, stderr)."""
    def go(*argv):
        code = cli.main(list(argv))
        out = capsys.readouterr()
        return code, out.out, out.err
    return go


def ring_one(h, when="10m", **fields):
    alarm = h.add(when, **fields)
    h.tick(alarm["due"] - h.clock())
    return alarm


def test_line_formats():
    base = {"id": "ab12", "state": "pending", "kind": "alarm", "due_text": "7:30 AM tomorrow", "remaining_text": "24h",
            "enabled": True}
    assert cli._line(base) == "[ab12]  7:30 AM tomorrow  in 24h"
    assert cli._line({**base, "days": [0, 1], "repeat_text": "Mon, Tue", "label": "wake", "sound": "chime",
                      "debrief": True, "enabled": False}) == \
        '[ab12]  7:30 AM tomorrow  in 24h  Mon, Tue  "wake"  sound=chime  debrief  (disabled)'
    assert cli._line({**base, "kind": "timer"}) == "[ab12]  7:30 AM tomorrow  timer 24h left"
    assert cli._line({**base, "state": "ringing", "ringing_for_s": 12}) == "[ab12]  RINGING 12s"
    assert cli._line({**base, "state": "snoozed"}) == "[ab12]  snoozed until 7:30 AM tomorrow  in 24h"
    assert cli._line({**base, "lights_effective": "pulse", "sunrise_effective": 20}) == \
        "[ab12]  7:30 AM tomorrow  in 24h  sunrise 20m, lights pulse"
    assert cli._line({**base, "lights": "none"}) == "[ab12]  7:30 AM tomorrow  in 24h  lights none"


def test_empty_list_is_the_default_command(run):
    assert run() == (0, "No alarms or timers.\n", "")
    assert run("list")[1] == "No alarms or timers.\n"


def test_timer_and_set_and_list(run, harness):
    code, out, _ = run("timer", "10", "pasta", "time")           # a bare number is minutes
    assert code == 0 and out.startswith("Set [") and '"pasta time"' in out
    code, out, _ = run("set", "7:30am", "-l", "wake", "-r", "weekdays", "-s", "chime", "--no-debrief")
    assert code == 0 and "weekdays" in out and "sound=chime" in out
    alarms = list(harness.service.book.alarms.values())
    assert sorted(a.label for a in alarms) == ["pasta time", "wake"]
    assert next(a for a in alarms if a.label == "wake").debrief is False
    listing = run("ls")[1].splitlines()
    assert len(listing) == 2 and listing[0].startswith("[")
    data = json.loads(run("list", "--json")[1])
    assert {a["label"] for a in data} == {"pasta time", "wake"}


def test_set_multiword_when(run, harness):
    assert run("set", "tomorrow", "6:45")[0] == 0
    assert next(iter(harness.service.book.alarms.values())).wall == "06:45"


def test_set_and_edit_lights_and_sunrise_flags(run, harness):
    code, out, _ = run("set", "7:30am", "-l", "wake", "--lights", "pulse", "--sunrise", "20")
    assert code == 0 and out.startswith("Set [")
    alarm = next(iter(harness.service.book.alarms.values()))
    assert (alarm.lights, alarm.sunrise_minutes) == ("pulse", 20)
    listing = run()[1]
    assert "sunrise 20m, lights pulse" in listing
    code, out, _ = run("edit", alarm.id, "--lights", "rainbow", "--sunrise", "10")
    assert code == 0 and "sunrise 10m, lights rainbow" in out
    assert (alarm.lights, alarm.sunrise_minutes) == ("rainbow", 10)
    assert run("edit", alarm.id, "--lights", "none")[0] == 0
    assert alarm.lights == "none"
    code, _, err = run("set", "10m", "--sunrise", "20")
    assert code == 1 and "sunrise" in err


def test_config_handles_lights_settings(run, sandbox):
    for key, value, expected in [
        ("lights_enabled", "false", False),
        ("alarm_lights", "rainbow", "rainbow"),
        ("timer_lights", "strobe", "strobe"),
        ("sunrise_minutes", "20", 20),
        ("lights_after", "preset:bedtime", "preset:bedtime"),
        ("lights_preconnect_seconds", "45", 45),
        ("lights_url", "http://127.0.0.1:9999", "http://127.0.0.1:9999"),
        ("lights_token_env", "MY_LIGHTS_TOKEN", "MY_LIGHTS_TOKEN"),
    ]:
        code, out, _ = run("config", key, value)
        assert code == 0 and out == f"{key} = {json.dumps(expected)}\n"
        assert run("config", key)[1] == json.dumps(expected) + "\n"
    code, _, err = run("config", "lights_after", "sometimes")
    assert code == 1 and "lights_after" in err
    code, _, err = run("config", "sunrise_minutes", "300")
    assert code == 1 and "between 0 and 120" in err


def test_bad_time_is_an_error_exit(run):
    code, out, err = run("set", "banana")
    assert code == 1 and out == "" and err.startswith("alarm: ") and "Try a length" in err


def test_stop_and_snooze(run, harness):
    assert run("stop")[1] == "Nothing was ringing.\n"
    assert run("snooze")[1] == "Nothing was ringing.\n"
    alarm = ring_one(harness, "10m", label="pasta")
    code, out, _ = run("snooze", "-m", "2")
    assert code == 0 and out.startswith("Snoozed [")
    assert harness.service.book.alarms[alarm["id"]].due == harness.clock() + 120
    harness.tick(120)
    code, out, _ = run("stop", "--no-debrief")
    assert (code, out) == (0, "Stopped pasta\n")
    assert harness.service.book.alarms == {}


def test_cancel_skip_enable_disable_edit(run, harness):
    repeating = harness.add("7:30am", repeat="daily")
    one_off = harness.add("30m")
    assert run("disable", repeating["id"])[1].endswith("(disabled)\n")
    assert "(disabled)" not in run("enable", repeating["id"])[1]
    due = harness.service.book.alarms[repeating["id"]].due
    run("skip", repeating["id"])
    assert harness.service.book.alarms[repeating["id"]].due == due + 86400
    assert run("edit", repeating["id"], "-l", "gym", "--when", "9am")[0] == 0
    assert harness.service.book.alarms[repeating["id"]].label == "gym"
    assert run("rm", one_off["id"])[1].startswith("Deleted [")
    code, _, err = run("cancel", "ghost")
    assert code == 1 and "no alarm or timer" in err
    code, _, err = run("skip", harness.add("5m")["id"])
    assert code == 1 and "repeating" in err


def test_status(run, harness):
    out = run("status")[1]
    assert "ringing: nothing" in out and "next:    none" in out and "zone:    America/New_York" in out
    ring_one(harness, "10m", label="pasta")
    harness.add("1h", label="later")
    out = run("status")[1]
    assert "ringing: " in out and "pasta" in out and "later" in out
    assert json.loads(run("status", "--json")[1])["ringing"][0]["label"] == "pasta"


def test_sounds_list_add_default_test_remove(run, harness, make_wav, tmp_path):
    out = run("sounds")[1]
    assert "* beep" in out and "chime" in out and "built-in" in out
    wav = tmp_path / "rooster.wav"
    wav.write_bytes(make_wav(0.5))
    code, out, _ = run("sounds", "add", str(wav))
    assert code == 0 and out.startswith("Added sound rooster")
    assert "rooster.wav" in run("sounds", "list")[1]
    assert run("sounds", "add", str(wav))[0] == 1                    # duplicate
    assert run("sounds", "add", str(wav), "--replace", "-n", "cock")[0] == 0
    assert run("sounds", "default", "rooster")[1] == "Default sound: rooster\n"
    assert run("sounds", "test", "chime")[1].startswith("Playing chime once")
    assert harness.player.sessions[-1].key.startswith("test-")
    assert run("sounds", "stop")[0] == 0 and harness.player.sessions[-1] is None
    assert run("sounds", "rm", "rooster")[1] == "Removed rooster\n"
    code, _, err = run("sounds", "add", str(tmp_path / "missing.wav"))
    assert code == 1 and "no such file" in err
    code, _, err = run("sounds", "add")
    assert code == 1 and "needs a URL or file" in err


def test_sounds_add_url_to_a_private_host_is_refused(run):
    code, _, err = run("sounds", "add", "http://127.0.0.1:1/x.mp3")
    assert code == 1 and "refused" in err


def test_config_reads_and_writes_the_file_directly(run, harness, sandbox):
    assert run("config", "snooze_minutes")[1] == "9\n"
    code, out, _ = run("config", "snooze_minutes", "12")
    assert (code, out) == (0, "snooze_minutes = 12\n")
    assert json.loads((sandbox.data / "settings.json").read_text())["snooze_minutes"] == 12
    assert run("config", "speak_command", "my-say", "fast")[1] == 'speak_command = ["my-say", "fast"]\n'
    code, _, err = run("config", "volume", "999")
    assert code == 1 and "between 1 and 150" in err
    code, _, err = run("config", "nonsense")
    assert code == 1 and "unknown setting" in err
    listing = run("config")[1]
    assert "snooze_minutes = 12" in listing and listing.count("\n") >= 20


def test_config_works_with_the_daemon_down(down_cli, sandbox):
    code, out, _ = down_cli("config", "gap_seconds", "1.2")
    assert (code, out) == (0, "gap_seconds = 1.2\n")
    assert down_cli("config", "gap_seconds")[1] == "1.2\n"


def test_url(run, sandbox):
    code, out, _ = run("url")
    assert code == 0 and out.startswith("local:   http://127.0.0.1:8792/")


@pytest.fixture
def down_cli(closed_port_url, monkeypatch, capsys):
    monkeypatch.setenv("CLANKA_ALARM_URL", closed_port_url)

    def go(*argv):
        code = cli.main(list(argv))
        out = capsys.readouterr()
        return code, out.out, out.err
    return go


def test_daemon_down_exits_2_with_a_hint(down_cli):
    for argv in (("list",), ("stop",), ("set", "10m"), ("sounds",)):
        code, out, err = down_cli(*argv)
        assert code == 2 and out == "" and "alarm daemon isn't running" in err
