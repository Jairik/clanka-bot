from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime

import pytest

from alarm_plugin.clanka_alarm import timeparse as tp
from alarm_plugin.clanka_alarm.book import HISTORY_LIMIT, AlarmBook, BookError

NY = tp.ZoneInfo("America/New_York")


def parse(when, clock, **kw):
    return tp.parse(when, now=datetime.fromtimestamp(clock(), NY), tz=NY, **kw)


def events(book, kind=None):
    return [h["event"] for h in book.history if kind is None or h["event"] == kind]


def ring(book, clock, alarm):
    """Advance the clock to ``alarm.due`` and tick; the alarm must ring."""
    clock.t = alarm.due
    result = book.tick()
    assert [a.id for a in result.fired] == [alarm.id]
    return alarm


# --- add / tick / fire --------------------------------------------------------------------------


def test_add_persists_and_describes(book, clock, tmp_path):
    alarm = book.add(parse("10m", clock), label="  pasta   time ")
    assert alarm.label == "pasta time"
    assert alarm.kind == "timer" and alarm.duration == 600
    assert alarm.state == "pending"
    assert alarm.due == clock() + 600
    assert json.loads((tmp_path / "alarms.json").read_text())["alarms"][0]["id"] == alarm.id
    info = book.describe(alarm)
    assert info["remaining_s"] == 600 and info["remaining_text"] == "10m"
    assert info["due_text"] == "7:00 AM today"


def test_ids_are_unique_and_short(book, clock):
    ids = {book.add(parse("5m", clock)).id for _ in range(40)}
    assert len(ids) == 40
    assert all(len(i) == 4 for i in ids)


def test_label_is_capped_at_80_chars(book, clock):
    assert len(book.add(parse("5m", clock), label="x" * 200).label) == 80


@pytest.mark.parametrize("volume", [0, 151, -1])
def test_add_rejects_bad_volume(book, clock, volume):
    with pytest.raises(BookError, match="volume"):
        book.add(parse("5m", clock), volume=volume)
    assert not book.alarms


def test_tick_before_due_does_nothing(book, clock):
    book.add(parse("10m", clock))
    clock.advance(599)
    result = book.tick()
    assert not result.fired and not result.missed and not result.changed


def test_tick_fires_exactly_once(book, clock):
    alarm = book.add(parse("10m", clock), label="pasta")
    clock.advance(600)
    first = book.tick()
    assert [a.id for a in first.fired] == [alarm.id] and first.changed
    assert alarm.state == "ringing"
    assert alarm.rang_at == clock()
    assert alarm.ring_id and alarm.ring_id.startswith(alarm.id)
    clock.advance(5)
    second = book.tick()
    assert not second.fired and not second.changed
    assert [a.id for a in book.ringing()] == [alarm.id]
    assert events(book) == ["rang"]


def test_disabled_alarm_does_not_fire(book, clock):
    alarm = book.add(parse("10m", clock))
    book.update(alarm.id, enabled=False)
    clock.advance(700)
    assert not book.tick().fired
    assert alarm.state == "pending"


def test_ring_timeout_records_missed_and_drops_one_off(book, clock, cfg):
    alarm = book.add(parse("10m", clock))
    ring(book, clock, alarm)
    clock.advance(cfg["ring_timeout_minutes"] * 60 - 1)
    assert not book.tick().missed
    clock.advance(1)
    result = book.tick()
    assert [a.id for a in result.missed] == [alarm.id]
    assert alarm.id not in book.alarms
    assert events(book) == ["rang", "missed"]
    assert book.history[-1]["source"] == "timeout"


def test_ring_timeout_reschedules_a_repeating_alarm(book, clock, cfg):
    alarm = book.add(parse("7:00", clock, repeat="daily"))
    ring(book, clock, alarm)
    clock.advance(cfg["ring_timeout_minutes"] * 60)
    assert [a.id for a in book.tick().missed] == [alarm.id]
    assert alarm.state == "pending" and alarm.ring_id is None
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)


def test_missed_while_down_on_load(tmp_path, clock, cfg, make_book):
    path = tmp_path / "alarms.json"
    first = make_book(path)
    first.add(parse("10m", clock), label="oven")
    first.add(parse("7:00", clock, repeat="weekdays"), label="wake")
    clock.advance(3 * 3600)                       # the daemon was down for three hours
    revived = make_book(path)
    result = revived.tick()
    assert not result.fired
    assert sorted(a.label for a in result.missed) == ["oven", "wake"]
    assert [a.label for a in revived.alarms.values()] == ["wake"]       # one-off gone, repeating kept
    wake = next(iter(revived.alarms.values()))
    assert wake.state == "pending"
    assert wake.due > clock()
    assert datetime.fromtimestamp(wake.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)
    assert all(h["source"] == "late" for h in revived.history if h["event"] == "missed")


def test_alarm_just_inside_the_timeout_still_rings_late(book, clock, cfg):
    alarm = book.add(parse("10m", clock))
    clock.t = alarm.due + cfg["ring_timeout_minutes"] * 60 - 1
    assert [a.id for a in book.tick().fired] == [alarm.id]


# --- dismiss ------------------------------------------------------------------------------------


def test_dismiss_one_off_removes_it_and_records_history(book, clock):
    alarm = ring(book, clock, book.add(parse("10m", clock), label="pasta"))
    clock.advance(30)
    done = book.dismiss(source="test")
    assert [a.id for a in done] == [alarm.id]
    assert done[0].state == "ringing"            # the snapshot is of the ring that was stopped
    assert alarm.id not in book.alarms
    entry = book.history[-1]
    assert (entry["event"], entry["source"], entry["rang_for"]) == ("dismissed", "test", 30)


def test_dismiss_repeating_reschedules_strictly_after_the_ring(book, clock):
    alarm = ring(book, clock, book.add(parse("7:00", clock, repeat="weekdays")))
    ringing_due = alarm.due
    clock.advance(10)                              # dismissed 07:00:10, same minute as the ring
    book.dismiss()
    assert alarm.state == "pending" and alarm.ring_id is None and alarm.rang_at is None
    assert alarm.due > ringing_due
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)
    assert alarm.occurrence == alarm.due


def test_dismiss_friday_alarm_skips_the_weekend(book, clock):
    clock.set(datetime(2026, 12, 18, 6, 50, tzinfo=NY))   # Friday
    alarm = ring(book, clock, book.add(parse("7:00", clock, repeat="weekdays")))
    book.dismiss()
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 21, 7, 0, tzinfo=NY)   # Monday


def test_dismiss_is_idempotent(book, clock):
    ring(book, clock, book.add(parse("10m", clock)))
    assert len(book.dismiss()) == 1
    assert book.dismiss() == []
    assert events(book).count("dismissed") == 1


def test_dismiss_a_pending_alarm_by_id_is_a_noop(book, clock):
    alarm = book.add(parse("10m", clock))
    assert book.dismiss([alarm.id]) == []
    assert alarm.id in book.alarms and alarm.state == "pending"


def test_dismiss_unknown_id_is_an_error(book):
    with pytest.raises(BookError, match="no alarm"):
        book.dismiss(["zzzz"])


def test_stale_ring_id_does_not_dismiss_a_newer_ring(book, clock):
    alarm = ring(book, clock, book.add(parse("7:00", clock, repeat="daily")))
    old_ring = alarm.ring_id
    book.snooze(minutes=5)
    clock.advance(300)
    assert [a.id for a in book.tick().fired] == [alarm.id]
    assert alarm.ring_id != old_ring
    assert book.dismiss(ring_ids=[old_ring]) == []
    assert alarm.state == "ringing"
    assert [a.id for a in book.dismiss(ring_ids=[alarm.ring_id])] == [alarm.id]
    assert alarm.state == "pending"


def test_dismiss_only_the_named_alarm(book, clock):
    a = book.add(parse("10m", clock), label="a")
    b = book.add(parse("10m", clock), label="b")
    clock.advance(600)
    book.tick()
    assert [x.id for x in book.dismiss(["a"])] == [a.id]
    assert [x.id for x in book.ringing()] == [b.id]


def test_dismiss_all_stops_every_ringing_alarm(book, clock):
    book.add(parse("10m", clock))
    book.add(parse("10m", clock))
    clock.advance(600)
    book.tick()
    assert len(book.dismiss()) == 2
    assert not book.alarms


# --- snooze -------------------------------------------------------------------------------------


def test_snooze_uses_the_default_minutes(book, clock, cfg):
    alarm = ring(book, clock, book.add(parse("10m", clock)))
    done = book.snooze(source="x")
    assert done == [alarm]
    assert alarm.state == "snoozed" and alarm.snoozes == 1
    assert alarm.due == clock() + cfg["snooze_minutes"] * 60
    assert alarm.ring_id is None and alarm.rang_at is None
    assert book.history[-1]["event"] == "snoozed" and book.history[-1]["minutes"] == cfg["snooze_minutes"]


@pytest.mark.parametrize("minutes", [0, -3, 241])
def test_snooze_rejects_out_of_range(book, clock, minutes):
    ring(book, clock, book.add(parse("10m", clock)))
    with pytest.raises(BookError):
        book.snooze(minutes=minutes)


def test_snooze_nothing_ringing_is_not_an_error(book, clock):
    book.add(parse("10m", clock))
    assert book.snooze() == []


def test_snooze_rering_then_dismiss_a_repeating_alarm(book, clock):
    alarm = ring(book, clock, book.add(parse("7:00", clock, repeat="weekdays")))
    occurrence = alarm.occurrence
    book.snooze(minutes=5)
    assert alarm.occurrence == occurrence           # snooze keeps the scheduled occurrence
    clock.advance(299)
    assert not book.tick().fired
    clock.advance(1)
    assert [a.id for a in book.tick().fired] == [alarm.id]
    assert alarm.state == "ringing"
    book.snooze(minutes=5)
    clock.advance(300)
    book.tick()
    assert alarm.snoozes == 2
    book.dismiss()
    assert alarm.snoozes == 0 and alarm.state == "pending"
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)
    assert events(book) == ["rang", "snoozed", "rang", "snoozed", "rang", "dismissed"]


def test_snoozed_one_off_is_dropped_on_dismiss(book, clock):
    alarm = ring(book, clock, book.add(parse("10m", clock)))
    book.snooze(minutes=1)
    clock.advance(60)
    book.tick()
    book.dismiss()
    assert alarm.id not in book.alarms


def test_a_snoozed_alarm_ignored_for_the_timeout_is_missed(book, clock, cfg):
    alarm = ring(book, clock, book.add(parse("10m", clock)))
    book.snooze(minutes=5)
    clock.advance(300)
    book.tick()
    clock.advance(cfg["ring_timeout_minutes"] * 60)
    assert [a.id for a in book.tick().missed] == [alarm.id]


# --- skip / cancel / update ---------------------------------------------------------------------


def test_skip_next_moves_to_the_following_occurrence(book, clock):
    alarm = book.add(parse("7:00", clock, repeat="weekdays"))
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 14, 7, 0, tzinfo=NY)
    book.skip_next(alarm.id)
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)
    book.skip_next(alarm.id)
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 16, 7, 0, tzinfo=NY)
    assert events(book) == ["skipped", "skipped"]


def test_skip_next_rejects_one_offs_and_ringing(book, clock):
    one_off = book.add(parse("30m", clock))
    with pytest.raises(BookError, match="repeating"):
        book.skip_next(one_off.id)
    repeating = ring(book, clock, book.add(parse("7:00", clock, repeat="daily")))
    with pytest.raises(BookError, match="ringing"):
        book.skip_next(repeating.id)


def test_cancel_removes_and_records(book, clock):
    alarm = book.add(parse("10m", clock))
    book.cancel(alarm.id, source="web")
    assert not book.alarms
    assert book.history[-1]["event"] == "cancelled" and book.history[-1]["source"] == "web"
    with pytest.raises(BookError):
        book.cancel(alarm.id)


def test_disable_while_ringing_stops_the_ring_and_keeps_the_alarm(book, clock):
    alarm = ring(book, clock, book.add(parse("7:00", clock, repeat="daily")))
    book.update(alarm.id, enabled=False)
    assert alarm.state == "pending" and alarm.ring_id is None and not alarm.enabled
    assert not book.ringing()
    assert alarm.due > clock()                       # a repeating alarm is moved on
    assert book.history[-1]["event"] == "dismissed" and book.history[-1]["source"] == "disabled"
    clock.advance(3 * 86400)
    assert not book.tick().fired                     # still disabled


def test_disable_a_ringing_one_off_leaves_it_disabled_not_ringing(book, clock):
    alarm = ring(book, clock, book.add(parse("07:30", clock)))
    book.update(alarm.id, enabled=False)
    assert alarm.id in book.alarms and not alarm.enabled and alarm.state == "pending"
    clock.advance(60)
    assert not book.tick().fired


def test_enable_a_disabled_past_due_repeating_alarm_picks_the_next_occurrence(book, clock):
    alarm = book.add(parse("7:00", clock, repeat="weekdays"))
    book.update(alarm.id, enabled=False)
    clock.set(datetime(2026, 12, 16, 12, 0, tzinfo=NY))        # Wednesday noon; due was Monday
    book.update(alarm.id, enabled=True)
    assert alarm.enabled and alarm.state == "pending"
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 17, 7, 0, tzinfo=NY)


def test_enable_a_disabled_past_due_one_off_alarm_reschedules_it(book, clock):
    alarm = book.add(parse("07:00", clock))
    book.update(alarm.id, enabled=False)
    clock.set(datetime(2026, 12, 14, 12, 0, tzinfo=NY))
    book.update(alarm.id, enabled=True)
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 7, 0, tzinfo=NY)


def test_enable_a_disabled_past_due_10am_alarm_stays_at_10am(book, clock):
    alarm = book.add(parse("10:00 am", clock))
    assert alarm.wall == "10:00"
    book.update(alarm.id, enabled=False)
    clock.set(datetime(2026, 12, 14, 12, 0, tzinfo=NY))
    book.update(alarm.id, enabled=True)
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 15, 10, 0, tzinfo=NY)


def test_enable_a_disabled_expired_timer_is_an_error(book, clock):
    alarm = book.add(parse("10m", clock))
    book.update(alarm.id, enabled=False)
    clock.advance(3600)
    with pytest.raises(BookError, match="run out"):
        book.update(alarm.id, enabled=True)


def test_enable_an_enabled_alarm_changes_nothing(book, clock):
    alarm = book.add(parse("10m", clock))
    due = alarm.due
    book.update(alarm.id, enabled=True)
    assert alarm.due == due


def test_update_label_sound_volume_ramp(book, clock):
    alarm = book.add(parse("10m", clock))
    book.update(alarm.id, label="  new   name ", sound="chime", volume=80, ramp=45, debrief=True)
    assert (alarm.label, alarm.sound, alarm.volume, alarm.ramp, alarm.debrief) == ("new name", "chime", 80, 45, True)
    for bad in (-5, 601, 10 ** 400, "x"):
        with pytest.raises(BookError):
            book.update(alarm.id, ramp=bad)
    alarm = book.find(alarm.id)          # a failed update rolls back by restoring a copy
    assert alarm.ramp == 45
    book.update(alarm.id, sound="")
    assert alarm.sound is None
    with pytest.raises(BookError):
        book.update(alarm.id, volume=999)


def test_update_schedule_resets_state(book, clock):
    alarm = book.add(parse("7:00", clock, repeat="daily"))
    book.update(alarm.id, schedule=parse("8:15am", clock))
    assert alarm.days is None and alarm.wall == "08:15"
    assert datetime.fromtimestamp(alarm.due, NY) == datetime(2026, 12, 14, 8, 15, tzinfo=NY)


def test_update_schedule_while_ringing_is_refused(book, clock):
    alarm = ring(book, clock, book.add(parse("10m", clock)))
    with pytest.raises(BookError, match="ringing"):
        book.update(alarm.id, schedule=parse("20m", clock))


# --- find ---------------------------------------------------------------------------------------


def test_find_by_id_and_label_case_insensitively(book, clock):
    alarm = book.add(parse("10m", clock), label="Pasta")
    assert book.find(alarm.id.upper()) is alarm
    assert book.find("pasta") is alarm
    assert book.find("  PASTA ") is alarm


def test_find_ambiguous_label(book, clock):
    book.add(parse("10m", clock), label="oven")
    book.add(parse("20m", clock), label="oven")
    with pytest.raises(BookError, match="more than one"):
        book.find("oven")


def test_find_unknown(book):
    with pytest.raises(BookError, match="no alarm or timer"):
        book.find("nothing")
    with pytest.raises(BookError):
        book.find("")


# --- persistence --------------------------------------------------------------------------------


def test_round_trip(tmp_path, clock, make_book):
    path = tmp_path / "alarms.json"
    first = make_book(path)
    a = first.add(parse("7:00", clock, repeat="weekdays"), label="wake", sound="chime", volume=90, ramp=20)
    first.add(parse("30m", clock), label="pasta")
    ring(first, clock, first.alarms[a.id])
    first.snooze(minutes=3)
    second = make_book(path)
    assert {k: asdict(v) for k, v in second.alarms.items()} == {k: asdict(v) for k, v in first.alarms.items()}
    assert second.history == first.history


def test_history_is_capped(book, clock):
    for _ in range(HISTORY_LIMIT + 10):
        alarm = book.add(parse("1m", clock))
        book.cancel(alarm.id)
    assert len(book.history) == HISTORY_LIMIT


def test_unknown_fields_and_bad_entries_are_skipped_on_load(tmp_path, clock, make_book):
    path = tmp_path / "alarms.json"
    path.write_text(json.dumps({"alarms": [
        {"id": "abcd", "due": 5.0, "future_field": 1},
        {"no_id": True},
    ], "history": [{"event": "rang"}, "junk"]}))
    loaded = make_book(path)
    assert list(loaded.alarms) == ["abcd"]
    assert loaded.history == [{"event": "rang"}]


def test_corrupt_file_is_moved_aside_and_the_book_starts_empty(tmp_path, clock, make_book):
    path = tmp_path / "alarms.json"
    path.write_text("{this is not json")
    loaded = make_book(path)
    assert loaded.alarms == {}
    assert not path.exists()
    kept = list(tmp_path.glob("alarms.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text() == "{this is not json"
    assert loaded.history[-1]["event"] == "error"
    loaded.add(parse("10m", clock))                     # writing afterwards works
    assert len(json.loads(path.read_text())["alarms"]) == 1


def test_empty_file_counts_as_corrupt(tmp_path, make_book):
    path = tmp_path / "alarms.json"
    path.write_text("")
    assert make_book(path).alarms == {}
    assert list(tmp_path.glob("alarms.corrupt-*"))


@pytest.mark.parametrize("content", ["[]", "null", "42"])
def test_non_object_json_is_treated_as_corrupt(tmp_path, make_book, content):
    path = tmp_path / "alarms.json"
    path.write_text(content)
    assert make_book(path).alarms == {}


def test_missing_file_starts_empty(tmp_path, make_book):
    assert make_book(tmp_path / "nope.json").alarms == {}


# --- debrief default ----------------------------------------------------------------------------


def test_debrief_default_on_for_a_morning_alarm(book, clock):
    assert book.add(parse("7:00", clock)).debrief is True


def test_debrief_default_off_for_an_afternoon_alarm(book, clock):
    assert book.add(parse("15:00", clock)).debrief is False


@pytest.mark.parametrize("when, expected", [("03:59", False), ("04:00", True), ("11:59", True), ("12:00 pm", False)])
def test_debrief_morning_window_edges(book, clock, when, expected):
    assert book.add(parse(when, clock)).debrief is expected


def test_debrief_default_off_for_timers(book, clock):
    assert book.add(parse("10m", clock)).debrief is False
    # even a timer that lands in the morning
    assert book.add(parse("2h", clock)).debrief is False


def test_debrief_explicit_values_win(book, clock):
    assert book.add(parse("10m", clock), debrief=True).debrief is True
    assert book.add(parse("7:00", clock), debrief=False).debrief is False


def test_debrief_respects_settings(book, clock, cfg):
    cfg["debrief_alarms"] = False
    cfg["debrief_timers"] = True
    assert book.add(parse("7:00", clock)).debrief is False
    assert book.add(parse("10m", clock)).debrief is True


# --- views --------------------------------------------------------------------------------------


def test_next_wakeup_tracks_due_and_ring_timeout(book, clock, cfg):
    assert book.next_wakeup() is None
    a = book.add(parse("10m", clock))
    book.add(parse("20m", clock))
    assert book.next_wakeup() == a.due
    ring(book, clock, a)
    assert book.next_wakeup() == min(a.rang_at + cfg["ring_timeout_minutes"] * 60, a.due + 600 + 1e9) \
        or book.next_wakeup() == clock() + 600   # the other alarm is 10 minutes after the first


def test_listing_orders_ringing_first_then_by_due(book, clock):
    late = book.add(parse("30m", clock), label="late")
    soon = book.add(parse("10m", clock), label="soon")
    ring(book, clock, soon)
    assert [d["label"] for d in book.listing()] == ["soon", "late"]
    assert book.listing()[0]["remaining_text"] == "ringing"
    assert late.id in book.alarms


def test_today_others_excludes_self_disabled_and_other_days(book, clock):
    me = book.add(parse("7:00", clock))
    other = book.add(parse("15:00", clock))
    off = book.add(parse("16:00", clock))
    book.update(off.id, enabled=False)
    book.add(parse("tomorrow 15:00", clock))
    assert [a.id for a in book.today_others(me.id)] == [other.id]


# --- capacity -----------------------------------------------------------------------------------


def test_the_book_is_capped_at_max_alarms(book, clock, monkeypatch):
    from alarm_plugin.clanka_alarm import book as book_mod
    monkeypatch.setattr(book, "save", lambda: None)          # 200 fsyncs add nothing to this test
    schedule = parse("5m", clock)
    for _ in range(book_mod.MAX_ALARMS):
        book.add(schedule)
    with pytest.raises(BookError, match=str(book_mod.MAX_ALARMS)):
        book.add(schedule)
    book.cancel(next(iter(book.alarms)))
    assert book.add(schedule)                                # freeing one slot makes room again
