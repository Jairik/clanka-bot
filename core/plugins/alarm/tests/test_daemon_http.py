from __future__ import annotations

import json
import threading
import time

import pytest

from alarm_plugin.clanka_alarm import daemon as daemon_mod
from alarm_plugin.clanka_alarm import settings as settings_mod

from alarm_plugin.clanka_alarm.timeparse import ZoneInfo

NY = ZoneInfo("America/New_York")


def ring_one(h, when="10m", **fields):
    """Add an alarm, move the fake clock to its due time and tick so it rings."""
    alarm = h.add(when, **fields)
    h.tick(alarm["due"] - h.clock())
    return alarm


# --- read-only endpoints ------------------------------------------------------------------------


def test_health(harness):
    status, body = harness.call("GET", "/api/health")
    assert status == 200 and body["ok"] is True and "version" in body


def test_state_shape(harness):
    status, state = harness.call("GET", "/api/state")
    assert status == 200
    assert state["timezone"] == "America/New_York"
    assert state["now_text"] == "6:50 AM"
    assert state["ringing"] == [] and state["alarms"] == []
    assert [s["name"] for s in state["sounds"]] == ["beep", "chime", "pulse"]
    assert state["player"]["backend"] == "fake"
    assert state["wake_watch"] is False


def test_web_page_and_assets(harness):
    status, body = harness.call("GET", "/")
    assert status == 200 and b"<html" in body.lower()
    assert harness.call("GET", "/manifest.webmanifest")[1]["name"] == "Alarms"
    assert harness.call("GET", "/icon.svg")[0] == 200
    for face in ("sans", "serif"):
        status, font = harness.call("GET", f"/hedvig-{face}.woff2")
        assert status == 200 and font[:4] == b"wOF2"
    assert harness.call("GET", "/nope")[0] == 404
    assert harness.call("GET", "/api/nope")[0] == 404


def test_sounds_and_settings_get(harness):
    assert [s["name"] for s in harness.call("GET", "/api/sounds")[1]["sounds"]] == ["beep", "chime", "pulse"]
    assert harness.call("GET", "/api/settings")[1]["settings"]["snooze_minutes"] == 9


# --- request guards -----------------------------------------------------------------------------


def test_write_without_the_client_header_is_forbidden(harness):
    status, body = harness.call("POST", "/api/alarms", {"when": "10m"}, client=False)
    assert status == 403 and "X-Alarm-Client" in body["error"]
    assert harness.service.book.alarms == {}


def test_cross_origin_write_is_forbidden(harness):
    status, body = harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"Origin": "http://evil.example"})
    assert status == 403
    assert harness.service.book.alarms == {}


def test_same_origin_and_null_origin_writes_are_allowed(harness):
    assert harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"Origin": harness.base})[0] == 201
    assert harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"Origin": "null"})[0] == 403
    assert harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"X-Alarm-Client": "yes"})[0] == 403


def test_cross_origin_on_a_different_port_is_forbidden(harness):
    status, _ = harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"Origin": "http://127.0.0.1:1"})
    assert status == 403


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8792", "127.0.0.1.evil.example", "evilts.net"])
def test_bad_host_header_is_forbidden_even_for_reads(harness, host):
    assert harness.call("GET", "/api/state", headers={"Host": host})[0] == 403
    assert harness.call("POST", "/api/alarms", {"when": "10m"}, headers={"Host": host})[0] == 403


@pytest.mark.parametrize("host", ["localhost", "localhost:8792", "127.0.0.1", "[::1]:8792", "pi.tail1234.ts.net"])
def test_good_host_headers(harness, host):
    assert harness.call("GET", "/api/health", headers={"Host": host})[0] == 200


def test_allowed_hosts_setting_extends_the_list(harness, write_settings):
    assert harness.call("GET", "/api/health", headers={"Host": "pi.home.lan"})[0] == 403
    write_settings(allowed_hosts=["pi.home.lan"])
    assert harness.call("GET", "/api/health", headers={"Host": "pi.home.lan"})[0] == 200


def test_malformed_bodies(harness):
    assert harness.call("POST", "/api/alarms", raw=b"{not json")[0] == 400
    status, body = harness.call("POST", "/api/alarms", raw=b"[1, 2]")
    assert status == 400 and "object" in body["error"]


# --- creating and changing alarms ---------------------------------------------------------------


def test_post_alarm_valid(harness):
    status, body = harness.call("POST", "/api/alarms", {"when": "10m", "label": "pasta"})
    assert status == 201
    alarm = body["alarm"]
    assert alarm["label"] == "pasta" and alarm["kind"] == "timer" and alarm["remaining_s"] == 600
    assert harness.service.book.alarms[alarm["id"]].label == "pasta"
    assert harness.call("GET", "/api/state")[1]["alarms"][0]["id"] == alarm["id"]


def test_post_alarm_accepts_alternate_when_keys_and_repeat(harness):
    alarm = harness.call("POST", "/api/alarms", {"at": "7:30am", "repeat": "weekdays"})[1]["alarm"]
    assert alarm["days"] == [0, 1, 2, 3, 4] and alarm["wall"] == "07:30" and alarm["repeat_text"] == "weekdays"
    alarm = harness.call("POST", "/api/alarms", {"duration": "1h"})[1]["alarm"]
    assert alarm["remaining_s"] == 3600


def test_bare_minutes_flag(harness):
    assert harness.call("POST", "/api/alarms", {"when": "10", "bare_minutes": True})[1]["alarm"]["remaining_s"] == 600


@pytest.mark.parametrize("body, text", [
    ({"when": "banana"}, "Try a length"),
    ({"when": "25:00"}, "not a valid time"),
    ({"when": "0 minutes"}, "above zero"),
    ({"when": "40 days"}, "30 days"),
    ({}, "say when"),
    ({"when": "10m", "volume": 999}, "volume"),
    ({"when": "10m", "sound": "nope"}, "no sound named 'nope'"),
    ({"when": "10m", "repeat": "blursday"}, "repeat rule"),
])
def test_post_alarm_invalid_returns_400_with_the_reason(harness, body, text):
    status, payload = harness.call("POST", "/api/alarms", body)
    assert status == 400
    assert text in payload["error"]
    assert harness.service.book.alarms == {}


def test_enable_disable_flow(harness):
    alarm = harness.add("7:30am", repeat="daily")
    status, body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"enabled": False})
    assert status == 200 and body["alarm"]["enabled"] is False
    assert harness.call("GET", "/api/state")[1]["alarms"][0]["enabled"] is False
    assert harness.call("POST", f"/api/alarms/{alarm['id']}", {"enabled": True})[1]["alarm"]["enabled"] is True


def test_update_label_sound_debrief(harness):
    alarm = harness.add("10m")
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"label": "tea", "sound": "chime", "debrief": True})[1]
    assert (body["alarm"]["label"], body["alarm"]["sound"], body["alarm"]["debrief"]) == ("tea", "chime", True)
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"sound": ""})[1]
    assert body["alarm"]["sound"] is None


def test_update_when_moves_the_alarm(harness):
    alarm = harness.add("10m")
    moved = harness.call("POST", f"/api/alarms/{alarm['id']}", {"when": "8:15am"})[1]["alarm"]
    assert moved["wall"] == "08:15" and moved["kind"] == "alarm"


def test_unknown_alarm_is_a_400(harness):
    status, body = harness.call("POST", "/api/alarms/zzzz", {"enabled": False})
    assert status == 400 and "no alarm or timer" in body["error"]


def test_delete_via_post_and_via_delete(harness):
    first, second = harness.add("10m"), harness.add("20m")
    status, body = harness.call("POST", f"/api/alarms/{first['id']}", {"delete": True})
    assert status == 200 and body["deleted"]["id"] == first["id"]
    status, body = harness.call("DELETE", f"/api/alarms/{second['id']}")
    assert status == 200 and body["deleted"]["id"] == second["id"]
    assert harness.service.book.alarms == {}
    assert harness.call("DELETE", "/api/alarms/")[0] == 404


def test_skip_next(harness):
    alarm = harness.add("7:00", repeat="weekdays")
    due = alarm["due"]
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"skip_next": True})[1]["alarm"]
    assert body["due"] - due == 86400
    one_off = harness.add("10m")
    status, err = harness.call("POST", f"/api/alarms/{one_off['id']}", {"skip_next": True})
    assert status == 400 and "repeating" in err["error"]


def test_changing_the_repeat_rule(harness):
    alarm = harness.add("7:30am", repeat="daily")
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"repeat": "weekends"})[1]["alarm"]
    assert body["days"] == [5, 6] and body["wall"] == "07:30"
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"repeat": "once"})[1]["alarm"]
    assert body["days"] is None
    timer = harness.add("10m")
    status, err = harness.call("POST", f"/api/alarms/{timer['id']}", {"repeat": "daily"})
    assert status == 400 and "can't repeat" in err["error"]


def test_adding_a_repeat_to_a_noon_alarm_keeps_noon(harness):
    alarm = harness.add("noon")
    assert alarm["wall"] == "12:00"
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"repeat": "daily"})[1]["alarm"]
    assert body["wall"] == "12:00"


def test_changing_the_repeat_of_a_10am_alarm_keeps_10am(harness):
    alarm = harness.add("10am")
    body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"repeat": "daily"})[1]["alarm"]
    assert body["wall"] == "10:00"


# --- ringing, snooze, dismiss -------------------------------------------------------------------


def test_ringing_alarm_drives_the_player(harness):
    alarm = ring_one(harness, "10m", label="pasta")
    state = harness.call("GET", "/api/state")[1]
    assert [a["id"] for a in state["ringing"]] == [alarm["id"]]
    session = harness.player.sessions[-1]
    assert session.key == harness.service.book.alarms[alarm["id"]].ring_id
    assert session.label == "pasta" and session.announce == "pasta timer is done."
    assert session.path.name == "beep.wav" and session.volume == 100


def test_the_player_is_only_rung_once_per_ring(harness):
    ring_one(harness)
    harness.tick(1)
    harness.tick(1)
    assert len(harness.player.sessions) == 1


def test_snooze_then_rering_then_dismiss(harness):
    alarm = ring_one(harness, "10m", label="pasta")
    status, body = harness.call("POST", "/api/snooze", {"minutes": 5, "source": "test"})
    assert status == 200 and [a["state"] for a in body["snoozed"]] == ["snoozed"]
    assert harness.player.sessions[-1] is None and harness.ringing() == []
    harness.tick(299)
    assert harness.ringing() == []
    harness.tick(1)
    assert [a["id"] for a in harness.ringing()] == [alarm["id"]]
    assert harness.player.sessions[-1] is not None
    status, body = harness.call("POST", "/api/dismiss", {"source": "test"})
    assert status == 200 and [a["id"] for a in body["dismissed"]] == [alarm["id"]]
    assert body["debrief"] is None and body["debrief_pending"] is False
    assert harness.player.sessions[-1] is None
    assert harness.ringing() == [] and harness.service.book.alarms == {}
    assert [h["event"] for h in harness.service.book.history] == ["rang", "snoozed", "rang", "dismissed"]


def test_snooze_defaults_and_validation(harness):
    ring_one(harness)
    status, err = harness.call("POST", "/api/snooze", {"minutes": 0})
    assert status == 400 and "snooze" in err["error"]
    assert harness.call("POST", "/api/snooze", {"minutes": 500})[0] == 400
    body = harness.call("POST", "/api/snooze", {})[1]
    assert body["snoozed"][0]["remaining_s"] == 9 * 60


def test_dismiss_and_snooze_with_nothing_ringing(harness):
    harness.add("10m")
    assert harness.call("POST", "/api/dismiss", {})[1] == {"dismissed": [], "debrief": None, "debrief_pending": False}
    assert harness.call("POST", "/api/snooze", {})[1] == {"snoozed": []}


def test_dismiss_is_idempotent_over_http(harness):
    ring_one(harness)
    assert len(harness.call("POST", "/api/dismiss", {})[1]["dismissed"]) == 1
    assert harness.call("POST", "/api/dismiss", {})[1]["dismissed"] == []


def test_stale_ring_id_over_http_does_not_dismiss_a_new_ring(harness):
    alarm = ring_one(harness, "10m")
    old = harness.service.book.alarms[alarm["id"]].ring_id
    harness.call("POST", "/api/snooze", {"minutes": 1})
    harness.tick(60)
    assert harness.call("POST", "/api/dismiss", {"ring_ids": [old]})[1]["dismissed"] == []
    assert len(harness.ringing()) == 1


def test_dismiss_by_label_and_unknown_id(harness):
    ring_one(harness, "10m", label="pasta")
    status, err = harness.call("POST", "/api/dismiss", {"ids": ["nope"]})
    assert status == 400 and "no alarm" in err["error"]
    assert len(harness.call("POST", "/api/dismiss", {"ids": ["pasta"]})[1]["dismissed"]) == 1


def test_dismiss_rejects_a_bad_debrief_mode(harness):
    status, err = harness.call("POST", "/api/dismiss", {"debrief": "shout"})
    assert status == 400 and "speak, return or none" in err["error"]


def test_dismissing_a_repeating_alarm_keeps_it(harness):
    alarm = harness.add("7:00", repeat="daily")
    harness.tick(alarm["due"] - harness.clock())
    harness.call("POST", "/api/dismiss", {"debrief": "none"})
    after = harness.call("GET", "/api/state")[1]["alarms"][0]
    assert after["id"] == alarm["id"] and after["due"] == alarm["due"] + 86400


def test_deleting_a_ringing_alarm_silences_the_player(harness):
    alarm = ring_one(harness)
    assert harness.call("POST", f"/api/alarms/{alarm['id']}", {"delete": True})[0] == 200
    assert harness.player.sessions[-1] is None


def test_disabling_a_ringing_alarm_silences_the_player(harness):
    alarm = ring_one(harness, "7:00", repeat="daily")
    harness.call("POST", f"/api/alarms/{alarm['id']}", {"enabled": False})
    assert harness.player.sessions[-1] is None and harness.ringing() == []


def test_ring_timeout_silences_the_player(harness):
    ring_one(harness)
    harness.tick(20 * 60)
    assert harness.ringing() == [] and harness.player.sessions[-1] is None
    assert [h["event"] for h in harness.service.book.history][-1] == "missed"


def test_two_alarms_ringing_play_the_oldest_first(harness):
    a = harness.add("10m", label="a")
    b = harness.add("10m", label="b")
    harness.tick(600)
    assert len(harness.ringing()) == 2
    assert len(harness.player.sessions) == 1
    first = harness.player.sessions[0]
    harness.call("POST", "/api/dismiss", {"ids": [first.label]})
    assert harness.player.sessions[-1].label != first.label and harness.player.sessions[-1] is not None
    assert {a["id"], b["id"]} >= {x["id"] for x in harness.ringing()}


def test_pause_endpoint(harness):
    assert harness.call("POST", "/api/pause", {"seconds": 5})[1] == {"paused_for": 0}
    ring_one(harness)
    assert harness.call("POST", "/api/pause", {"seconds": 5})[1] == {"paused_for": 5.0}
    assert harness.call("POST", "/api/pause", {"seconds": 9999})[1] == {"paused_for": 120.0}
    assert harness.player.pauses == [5.0, 120.0]


def test_wake_callback_pauses_only_while_ringing(harness):
    harness.service._on_wake()
    assert harness.player.pauses == []
    ring_one(harness)
    harness.service._on_wake()
    assert harness.player.pauses == [12.0]


def test_test_sound_endpoint(harness):
    status, body = harness.call("POST", "/api/test", {"sound": "chime"})
    assert status == 200 and body == {"playing": "chime"}
    session = harness.player.sessions[-1]
    assert session.key.startswith("test-") and session.loops == 1
    assert harness.call("POST", "/api/test", {"stop": True})[1] == {"stopped": True}
    assert harness.player.sessions[-1] is None
    assert harness.call("POST", "/api/test", {"sound": "nope"})[0] == 400
    ring_one(harness)
    status, err = harness.call("POST", "/api/test", {})
    assert status == 400 and "ringing" in err["error"]


def test_a_preview_is_not_cancelled_by_the_scheduler(harness):
    harness.call("POST", "/api/test", {})
    harness.tick(1)
    assert harness.player.sessions[-1] is not None and harness.player.current_key().startswith("test-")


# --- debrief ------------------------------------------------------------------------------------


def ring_debrief_alarm(h, **fields):
    alarm = h.add("7:00", label="wake", **fields)
    assert alarm["debrief"] is True
    h.tick(alarm["due"] - h.clock())
    job = h.service.debriefs.jobs[h.service.debrief_key(h.service.book.alarms[alarm["id"]])]
    assert job.ready.wait(3)
    return alarm


def test_debrief_speak_says_the_agent_text_exactly_once(harness):
    ring_debrief_alarm(harness)
    status, body = harness.call("POST", "/api/dismiss", {"debrief": "speak"})
    assert status == 200 and body["debrief"] is None and body["debrief_pending"] is True
    assert harness.wait_say(5)
    time.sleep(0.3)
    assert harness.say_calls == ["Good morning. Sunny and 40 today."]
    assert len(harness.ask_calls) == 1
    assert harness.sleeps == [2.5]                      # the pause that lets the alarm stream close first
    assert "America/New_York" in harness.ask_calls[0]


def test_debrief_speak_is_the_default_mode(harness):
    ring_debrief_alarm(harness)
    harness.call("POST", "/api/dismiss", {})
    assert harness.wait_say(5)


def test_debrief_return_gives_the_text_and_does_not_speak(harness):
    ring_debrief_alarm(harness)
    status, body = harness.call("POST", "/api/dismiss", {"debrief": "return", "wait": 5})
    assert status == 200
    assert body["debrief"] == "Good morning. Sunny and 40 today."
    assert body["debrief_pending"] is False
    time.sleep(0.4)
    assert harness.say_calls == []


def test_debrief_return_then_a_second_dismiss_gives_nothing(harness):
    ring_debrief_alarm(harness)
    harness.call("POST", "/api/dismiss", {"debrief": "return", "wait": 5})
    again = harness.call("POST", "/api/dismiss", {"debrief": "return", "wait": 5})[1]
    assert again["dismissed"] == [] and again["debrief"] is None
    time.sleep(0.3)
    assert harness.say_calls == []


def test_debrief_none_stays_silent(harness):
    ring_debrief_alarm(harness)
    body = harness.call("POST", "/api/dismiss", {"debrief": "none"})[1]
    assert body["debrief"] is None and body["debrief_pending"] is False
    time.sleep(0.4)
    assert harness.say_calls == []


def test_debrief_falls_back_to_a_local_sentence_when_ask_raises(harness):
    harness.ask_error = RuntimeError("hermes is down")
    ring_debrief_alarm(harness)
    body = harness.call("POST", "/api/dismiss", {"debrief": "return", "wait": 5})[1]
    assert body["debrief"] == "Good morning. It's 7:00 AM on Monday, December 14."
    assert harness.service.debriefs.last["source"] == "fallback"


def test_debrief_speak_fallback_when_ask_raises(harness):
    harness.ask_error = RuntimeError("hermes is down")
    ring_debrief_alarm(harness)
    harness.call("POST", "/api/dismiss", {"debrief": "speak"})
    assert harness.wait_say(5)
    assert harness.say_calls == ["Good morning. It's 7:00 AM on Monday, December 14."]


def test_alarms_without_debrief_never_ask(harness):
    ring_one(harness, "10m")
    harness.call("POST", "/api/dismiss", {})
    time.sleep(0.3)
    assert harness.ask_calls == [] and harness.say_calls == []


def test_debrief_is_prepared_ahead_of_the_alarm(harness):
    alarm = harness.add("7:00", label="wake")
    harness.tick(0)
    assert harness.ask_calls == []                      # 10 minutes out, lead is 3
    harness.tick(alarm["due"] - harness.clock() - 170)
    key = harness.service.debrief_key(harness.service.book.alarms[alarm["id"]])
    assert harness.service.debriefs.jobs[key].ready.wait(3)
    assert len(harness.ask_calls) == 1
    harness.tick(170)
    assert len(harness.ask_calls) == 1                  # ringing reuses the prepared job


def test_two_debrief_alarms_dismissed_together_speak_once(harness):
    harness.add("7:00", label="one")
    harness.add("7:00", label="two")
    harness.tick(600)
    for job in list(harness.service.debriefs.jobs.values()):
        assert job.ready.wait(3)
    harness.call("POST", "/api/dismiss", {"debrief": "speak"})
    assert harness.wait_say(5)
    time.sleep(0.3)
    assert len(harness.say_calls) == 1


def test_debrief_now_endpoint(harness):
    status, body = harness.call("POST", "/api/debrief", {"speak": True})
    assert status == 200 and body == {"text": "Good morning. Sunny and 40 today.", "source": "agent"}
    assert harness.wait_say(5)
    assert harness.say_calls == ["Good morning. Sunny and 40 today."]


# --- sounds -------------------------------------------------------------------------------------


def test_upload_a_small_wav(harness, make_wav):
    status, body = harness.call("PUT", "/api/sounds/upload?name=Rooster&filename=r.wav", raw=make_wav(0.5))
    assert status == 201
    assert body["sound"]["name"] == "rooster" and body["sound"]["file"] == "rooster.wav"
    listed = harness.call("GET", "/api/sounds")[1]["sounds"]
    assert "rooster" in [s["name"] for s in listed]
    assert harness.call("POST", "/api/alarms", {"when": "10m", "sound": "rooster"})[0] == 201


def test_upload_name_defaults_to_the_filename_and_duplicates_need_replace(harness, make_wav):
    assert harness.call("PUT", "/api/sounds/upload?filename=door%20bell.wav", raw=make_wav())[1]["sound"]["name"] == "door-bell"
    status, err = harness.call("PUT", "/api/sounds/upload?filename=door%20bell.wav", raw=make_wav())
    assert status == 400 and "exists" in err["error"]
    assert harness.call("PUT", "/api/sounds/upload?filename=door%20bell.wav&replace=1", raw=make_wav())[0] == 201


def test_upload_rejects_non_audio_and_builtin_names(harness, make_wav):
    status, err = harness.call("PUT", "/api/sounds/upload?name=x", raw=b"just some text, not audio")
    assert status == 400 and "audio" in err["error"]
    status, err = harness.call("PUT", "/api/sounds/upload?name=beep", raw=make_wav())
    assert status == 400 and "built-in" in err["error"]
    assert harness.call("PUT", "/api/elsewhere", raw=b"x")[0] == 404


def test_upload_needs_the_client_header(harness, make_wav):
    assert harness.call("PUT", "/api/sounds/upload?name=x", raw=make_wav(), client=False)[0] == 403


def test_set_default_and_delete_a_sound(harness, make_wav):
    harness.call("PUT", "/api/sounds/upload?name=bell", raw=make_wav())
    assert harness.call("POST", "/api/sounds/bell", {"default": True})[1] == {"default_sound": "bell"}
    assert settings_mod.load()["default_sound"] == "bell"
    assert harness.call("POST", "/api/sounds/bell", {"delete": True})[1] == {"deleted": "bell"}
    assert settings_mod.load()["default_sound"] == "beep"       # deleting the default resets it
    assert harness.call("POST", "/api/sounds/ghost", {"default": True})[0] == 400
    assert harness.call("POST", "/api/sounds/ghost", {})[0] == 400
    assert harness.call("POST", "/api/sounds/beep", {"delete": True})[0] == 400


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/x.mp3", "http://10.0.0.5/x.mp3", "http://[::ffff:127.0.0.1]/x.mp3",
                                 "http://169.254.169.254/x.mp3", "ftp://example.com/x.mp3"])
def test_sound_url_downloads_to_private_hosts_are_refused(harness, url):
    status, err = harness.call("POST", "/api/sounds", {"url": url})
    assert status == 400 and err["error"]
    assert [s for s in harness.call("GET", "/api/sounds")[1]["sounds"] if not s["builtin"]] == []


def test_sound_url_required(harness):
    status, err = harness.call("POST", "/api/sounds", {})
    assert status == 400 and "url is required" in err["error"]


def test_concurrent_downloads_and_uploads_are_capped_at_two(harness, make_wav):
    held = [daemon_mod._UPLOADS.acquire(blocking=False) for _ in range(2)]
    try:
        assert all(held)
        status, err = harness.call("POST", "/api/sounds", {"url": "http://8.8.8.8/x.mp3"})
        assert status == 429 and "in progress" in err["error"]
    finally:
        for _ in held:
            daemon_mod._UPLOADS.release()
    assert harness.call("PUT", "/api/sounds/upload?name=ok", raw=make_wav())[0] == 201     # slots are free again


# --- settings -----------------------------------------------------------------------------------


def test_settings_post_accepts_remote_keys(harness):
    status, body = harness.call("POST", "/api/settings", {"snooze_minutes": 5, "volume": "120", "announce_label": "off"})
    assert status == 200
    assert body["settings"]["snooze_minutes"] == 5 and body["settings"]["volume"] == 120
    assert body["settings"]["announce_label"] is False
    assert harness.call("GET", "/api/settings")[1]["settings"]["snooze_minutes"] == 5
    assert json.loads((harness.service.data / "settings.json").read_text())["volume"] == 120


@pytest.mark.parametrize("body, text", [
    ({"speak_command": ["curl", "evil"]}, "only be changed on the Pi"),
    ({"api_url": "http://evil.example"}, "only be changed on the Pi"),
    ({"wake_log": "/etc/shadow"}, "only be changed on the Pi"),
    ({"host": "0.0.0.0"}, "only be changed on the Pi"),
    ({"timezone": "UTC"}, "only be changed on the Pi"),
    ({"debrief_prompt": "x"}, "only be changed on the Pi"),
    ({"bogus": 1}, "unknown setting"),
    ({"volume": 200}, "between 1 and 150"),
    ({"volume": 0}, "between 1 and 150"),
    ({"snooze_minutes": 0}, "between 1 and 120"),
    ({"ring_timeout_minutes": 999}, "between 1 and 240"),
    ({"volume": "loud"}, "could not convert"),
    ({"announce_label": "maybe"}, "true or false"),
    ({"volume": None}, "bad request"),
])
def test_settings_post_validation(harness, body, text):
    before = (harness.service.data / "settings.json").read_text()
    status, err = harness.call("POST", "/api/settings", body)
    assert status == 400 and text in err["error"]
    assert (harness.service.data / "settings.json").read_text() == before


def test_a_rejected_batch_changes_nothing(harness):
    before = (harness.service.data / "settings.json").read_text()
    assert harness.call("POST", "/api/settings", {"volume": 90, "speak_command": ["x"]})[0] == 400
    assert (harness.service.data / "settings.json").read_text() == before


def test_settings_changes_apply_to_the_next_ring(harness):
    harness.call("POST", "/api/settings", {"volume": 70, "start_volume": 10})
    ring_one(harness)
    assert harness.player.sessions[-1].volume == 70


# --- scheduler thread ---------------------------------------------------------------------------


def test_run_scheduler_rings_without_manual_ticks(harness, monkeypatch):
    monkeypatch.setattr(harness.service, "wait_for_clock", lambda *a, **k: None)
    alarm = harness.add("1m")
    thread = threading.Thread(target=harness.service.run_scheduler, daemon=True)
    thread.start()
    try:
        with harness.service.cond:
            harness.clock.advance(61)
            harness.service.cond.notify_all()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not harness.service.book.ringing():
            time.sleep(0.01)
        assert [a.id for a in harness.service.book.ringing()] == [alarm["id"]]
    finally:
        harness.service.stopping.set()
        harness.service.notify()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_a_bad_alarm_does_not_stop_the_scheduler(harness, monkeypatch):
    monkeypatch.setattr(harness.service, "wait_for_clock", lambda *a, **k: None)
    calls = []
    real = harness.service._tick_locked

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bad alarm")
        real()

    monkeypatch.setattr(harness.service, "_tick_locked", flaky)
    harness.add("1m")
    thread = threading.Thread(target=harness.service.run_scheduler, daemon=True)
    thread.start()
    try:
        harness.clock.advance(61)
        harness.service.notify()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not harness.service.book.ringing():
            harness.service.notify()
            time.sleep(0.02)
        assert harness.service.book.ringing() and len(calls) >= 2
    finally:
        harness.service.stopping.set()
        harness.service.notify()
        thread.join(timeout=2)


def test_startup_state_survives_a_restart(harness, sandbox, clock, fake_player):
    harness.add("7:00", repeat="weekdays", label="wake")
    again = daemon_mod.AlarmService(clock=clock, player=fake_player, ask=lambda p, c: "x", say=lambda t, c: None,
                                    watch_wake=False)
    assert [a.label for a in again.book.alarms.values()] == ["wake"]
    again.shutdown()


def test_an_alarm_can_set_its_own_fade_in_start(harness):
    harness.call("POST", "/api/settings", {"start_volume": 30})
    ring_one(harness, start_volume=5, ramp=8)
    s = harness.player.sessions[-1]
    assert (s.start_volume, s.ramp) == (5, 8.0)


def test_fade_in_defaults_are_25_percent_over_3_seconds(harness):
    ring_one(harness)
    s = harness.player.sessions[-1]
    assert (s.start_volume, s.volume, s.ramp) == (25, 100, 3.0)


def test_debrief_prompt_names_the_configured_skill(harness, write_settings):
    write_settings(debrief_skill="my-brief")
    status, body = harness.call("POST", "/api/debrief", {})
    assert status == 200
    assert "`my-brief` skill" in harness.ask_calls[-1] and "morning-debrief" not in harness.ask_calls[-1]
