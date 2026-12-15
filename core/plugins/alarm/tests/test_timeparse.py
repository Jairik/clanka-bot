from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from alarm_plugin.clanka_alarm import timeparse as tp

NY = ZoneInfo("America/New_York")
MON_10AM = datetime(2026, 12, 14, 10, 0, tzinfo=NY)  # a Monday


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=NY)


# --- durations ----------------------------------------------------------------------------------


@pytest.mark.parametrize("text, seconds", [
    ("10m", 600),
    ("10 minutes", 600),
    ("1h30m", 5400),
    ("1h 30m", 5400),
    ("1 hour and 30 minutes", 5400),
    ("an hour and a half", 5400),
    ("two and a half hours", 9000),
    ("half an hour", 1800),
    ("an hour", 3600),
    ("ninety seconds", 90),
    ("twenty-five minutes", 1500),
    ("in 2 hours", 7200),
    ("set a timer for 5 min", 300),
    ("1.5h", 5400),
    ("PT1H", 3600),
    ("pt1h30m", 5400),
    ("PT90S", 90),
    ("2 days", 172800),
])
def test_parse_duration_phrases(text, seconds):
    assert tp.parse_duration(text) == seconds


@pytest.mark.parametrize("text, seconds", [("a minute", 60), ("a quarter of an hour", 900), ("a second", 1)])
def test_leading_article_duration_phrases(text, seconds):
    assert tp.parse_duration(text) == seconds


def test_article_phrases_work_after_a_preposition():
    assert tp.parse_duration("in a minute") == 60
    assert tp.parse_duration("for a quarter of an hour") == 900


def test_bare_number_is_a_duration_only_with_bare_unit():
    assert tp.parse_duration("10") is None
    assert tp.parse_duration("10", bare_unit=60) == 600
    assert tp.parse_duration("1.5", bare_unit=60) == 90


@pytest.mark.parametrize("text", ["", "banana", "7:30am", "10 parsecs", "5 minutes of fame"])
def test_parse_duration_returns_none_for_non_durations(text):
    assert tp.parse_duration(text) is None


def test_parse_makes_a_timer_schedule():
    sched = tp.parse("10m", now=MON_10AM)
    assert sched.kind == "timer"
    assert sched.duration == 600
    assert sched.due == MON_10AM + timedelta(minutes=600 / 60)
    assert sched.wall is None and sched.days is None


def test_parse_bare_minutes_flag():
    assert tp.parse("10", now=MON_10AM, bare_unit=60).duration == 600


# --- clock times --------------------------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("7:30am", at(2026, 12, 15, 7, 30)),
    ("7:30 AM", at(2026, 12, 15, 7, 30)),
    ("7:30 a.m.", at(2026, 12, 15, 7, 30)),
    ("7am", at(2026, 12, 15, 7, 0)),
    ("19:00", at(2026, 12, 14, 19, 0)),
    ("07:30", at(2026, 12, 15, 7, 30)),          # leading zero = exact: the morning, even at 10:00
    ("noon", at(2026, 12, 14, 12, 0)),
    ("midnight", at(2026, 12, 15, 0, 0)),
    ("12am", at(2026, 12, 15, 0, 0)),
    ("12pm", at(2026, 12, 14, 12, 0)),
    ("tomorrow 6:45", at(2026, 12, 15, 6, 45)),
    ("tomorrow at 6:45am", at(2026, 12, 15, 6, 45)),
    ("tomorrow 6:45 pm", at(2026, 12, 15, 18, 45)),
    ("friday 8am", at(2026, 12, 18, 8, 0)),
    ("on friday at 8am", at(2026, 12, 18, 8, 0)),
    ("monday 11am", at(2026, 12, 14, 11, 0)),     # later today, not next week
    ("monday 9am", at(2026, 12, 21, 9, 0)),       # already passed today -> next week
    ("half past seven", at(2026, 12, 14, 19, 30)),
    ("quarter to seven", at(2026, 12, 14, 18, 45)),
    ("seven thirty pm", at(2026, 12, 14, 19, 30)),
    ("730pm", at(2026, 12, 14, 19, 30)),
    ("tonight 9", at(2026, 12, 14, 21, 0)),
    ("7 in the morning", at(2026, 12, 15, 7, 0)),
    ("2026-12-20 08:15", at(2026, 12, 20, 8, 15)),
])
def test_parse_clock_phrases(text, expected):
    sched = tp.parse(text, now=MON_10AM)
    assert sched.kind == "alarm"
    assert sched.due == expected
    assert sched.wall == expected.strftime("%H:%M")
    assert sched.days is None


@pytest.mark.parametrize("now, expected", [
    (at(2026, 12, 14, 14, 0), at(2026, 12, 14, 19, 30)),   # at 14:00 "7:30" is the evening
    (at(2026, 12, 14, 23, 0), at(2026, 12, 15, 7, 30)),    # at 23:00 it is tomorrow morning
    (at(2026, 12, 14, 5, 0), at(2026, 12, 14, 7, 30)),
])
def test_ambiguous_hour_takes_the_nearest_future(now, expected):
    assert tp.parse("7:30", now=now).due == expected


def test_exact_forms_are_not_ambiguous_at_14_00():
    now = at(2026, 12, 14, 14, 0)
    assert tp.parse("07:30", now=now).due == at(2026, 12, 15, 7, 30)
    assert tp.parse("7:30am", now=now).due == at(2026, 12, 15, 7, 30)
    assert tp.parse("19:30", now=now).due == at(2026, 12, 14, 19, 30)


def test_time_equal_to_now_rolls_to_tomorrow():
    assert tp.parse("10:00", now=MON_10AM).due > MON_10AM
    assert tp.parse("10:00am", now=MON_10AM).due == at(2026, 12, 15, 10, 0)


def test_today_in_the_past_is_an_error():
    with pytest.raises(tp.ParseError, match="already passed"):
        tp.parse("today 6am", now=MON_10AM)


def test_iso_datetime_in_the_past_is_an_error():
    with pytest.raises(tp.ParseError, match="past"):
        tp.parse("2026-12-01 08:00", now=MON_10AM)


# --- errors -------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["25:00", "13pm", "0pm", "7:60", "0 minutes", "40 days", "banana", "", "   ",
                                  "31 days", "99"])
def test_parse_rejects_bad_input(text):
    with pytest.raises(tp.ParseError):
        tp.parse(text, now=MON_10AM)


def test_error_message_for_a_bad_clock_hints_at_valid_forms():
    with pytest.raises(tp.ParseError, match="Try a length like"):
        tp.parse("banana", now=MON_10AM)


def test_duration_limits():
    assert tp.parse("30 days", now=MON_10AM).duration == 30 * 86400
    with pytest.raises(tp.ParseError, match="30 days"):
        tp.parse("30 days 1 second", now=MON_10AM)
    with pytest.raises(tp.ParseError, match="above zero"):
        tp.parse("PT0S", now=MON_10AM)


def test_a_duration_cannot_repeat():
    with pytest.raises(tp.ParseError):
        tp.parse("10m", repeat="daily", now=MON_10AM)


# --- repeat rules -------------------------------------------------------------------------------


@pytest.mark.parametrize("rule, days", [
    ("daily", (0, 1, 2, 3, 4, 5, 6)),
    ("every day", (0, 1, 2, 3, 4, 5, 6)),
    ("weekdays", (0, 1, 2, 3, 4)),
    ("every weekday", (0, 1, 2, 3, 4)),
    ("weekends", (5, 6)),
    ("mon,wed,fri", (0, 2, 4)),
    ("Mon, Wed and Fri", (0, 2, 4)),
    ("mon-fri", (0, 1, 2, 3, 4)),
    ("monday to friday", (0, 1, 2, 3, 4)),
    ("sat to sun", (5, 6)),
    ("sat-sun", (5, 6)),
    ("fri-mon", (0, 4, 5, 6)),                  # wraps over the weekend
    ("sun-tue", (0, 1, 6)),
    ("tuesdays", (1,)),
    ("thu", (3,)),
])
def test_parse_days(rule, days):
    assert tp.parse_days(rule) == days


@pytest.mark.parametrize("rule", [None, "", "once", "never", "no"])
def test_parse_days_one_off(rule):
    assert tp.parse_days(rule) is None


@pytest.mark.parametrize("rule", ["blursday", "mon-xyz", "sometimes"])
def test_parse_days_rejects_unknown(rule):
    with pytest.raises(tp.ParseError):
        tp.parse_days(rule)


@pytest.mark.parametrize("text, rest, days", [
    ("7:30 every weekday", "7:30", (0, 1, 2, 3, 4)),
    ("6:30 mon-fri", "6:30", (0, 1, 2, 3, 4)),
    ("7am daily", "7am", tuple(range(7))),
    ("every day 7am", "7am", tuple(range(7))),
    ("8am on weekends", "8am", (5, 6)),
    ("7am mon,wed,fri", "7am", (0, 2, 4)),
    ("7am mondays", "7am", (0,)),
    ("9pm sat to sun", "9pm", (5, 6)),
])
def test_split_repeat_extracts_the_rule(text, rest, days):
    assert tp.split_repeat(text) == (rest, days)


@pytest.mark.parametrize("text", ["friday 8am", "8am friday", "on monday 7am", "7:30am", "tomorrow 7am",
                                  "10m", "2 days"])
def test_split_repeat_leaves_one_off_phrases_alone(text):
    rest, days = tp.split_repeat(text)
    assert days is None
    assert rest == text.lower()


def test_parse_with_embedded_repeat():
    sched = tp.parse("7:30 every weekday", now=MON_10AM)
    assert sched.kind == "alarm"
    assert sched.days == (0, 1, 2, 3, 4)
    assert sched.wall == "07:30"                       # a repeating bare hour means the morning
    assert sched.due == at(2026, 12, 15, 7, 30)


def test_parse_with_repeat_argument():
    sched = tp.parse("6:30 pm", repeat="weekends", now=MON_10AM)
    assert (sched.days, sched.wall) == ((5, 6), "18:30")
    assert sched.due == at(2026, 12, 19, 18, 30)


def test_friday_8am_is_not_a_repeat():
    sched = tp.parse("friday 8am", now=MON_10AM)
    assert sched.days is None
    assert sched.due == at(2026, 12, 18, 8, 0)


def test_repeat_today_if_still_ahead():
    sched = tp.parse("11:30", repeat="daily", now=MON_10AM)
    assert sched.due == at(2026, 12, 14, 11, 30)       # 11:30 (morning) is still ahead of 10:00


# --- next_occurrence ----------------------------------------------------------------------------


def test_next_occurrence_walks_a_week_of_weekdays():
    after = at(2026, 12, 14, 8, 0)                       # Monday, after 07:30
    seen = []
    for _ in range(7):
        after = tp.next_occurrence("07:30", (0, 1, 2, 3, 4), after)
        seen.append(after)
    assert [d.strftime("%a %H:%M") for d in seen] == [
        "Tue 07:30", "Wed 07:30", "Thu 07:30", "Fri 07:30", "Mon 07:30", "Tue 07:30", "Wed 07:30"]


def test_next_occurrence_is_strictly_after():
    exactly = at(2026, 12, 14, 7, 30)
    assert tp.next_occurrence("07:30", tuple(range(7)), exactly) == at(2026, 12, 15, 7, 30)
    assert tp.next_occurrence("07:30", tuple(range(7)), exactly - timedelta(seconds=1)) == exactly


def test_next_occurrence_single_weekday_is_a_week_away():
    assert tp.next_occurrence("07:30", (0,), at(2026, 12, 14, 7, 30)) == at(2026, 12, 21, 7, 30)


# --- DST ----------------------------------------------------------------------------------------


def test_spring_forward_gap_moves_forward_by_the_gap():
    now = at(2027, 3, 13, 12, 0)
    sched = tp.parse("02:30", now=now)
    assert sched.due.replace(tzinfo=None) == datetime(2027, 3, 14, 3, 30)
    assert sched.due.utcoffset() == timedelta(hours=-4)
    assert sched.due.timestamp() == datetime(2027, 3, 14, 7, 30, tzinfo=timezone.utc).timestamp()


def test_spring_forward_gap_iso_form():
    sched = tp.parse("2027-03-14 02:30", now=at(2027, 3, 13, 12, 0))
    assert sched.due.replace(tzinfo=None) == datetime(2027, 3, 14, 3, 30)


def test_repeating_alarm_in_the_gap_keeps_its_wall_time_on_other_days():
    sat = at(2027, 3, 13, 12, 0)
    first = tp.next_occurrence("02:30", tuple(range(7)), sat)
    assert first.replace(tzinfo=None) == datetime(2027, 3, 14, 3, 30)
    second = tp.next_occurrence("02:30", tuple(range(7)), first)
    assert second.replace(tzinfo=None) == datetime(2027, 3, 15, 2, 30)


def test_fall_back_repeated_hour_uses_first_occurrence():
    now = at(2026, 10, 31, 12, 0)
    sched = tp.parse("01:30", now=now)
    assert sched.due.replace(tzinfo=None) == datetime(2026, 11, 1, 1, 30)
    assert sched.due.utcoffset() == timedelta(hours=-4)  # EDT, the first 01:30
    assert sched.due.timestamp() == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).timestamp()


def test_a_duration_across_fall_back_is_real_elapsed_time():
    now = at(2026, 10, 31, 23, 0)
    sched = tp.parse("5h", now=now)
    # Same-zone aware subtraction is wall-clock math; compare real elapsed seconds.
    assert sched.due.timestamp() - now.timestamp() == 5 * 3600


# --- zone and formatting ------------------------------------------------------------------------


def test_local_tz_uses_the_configured_name():
    assert tp.local_tz("Europe/Paris").key == "Europe/Paris"
    assert tp.zone_name(tp.local_tz("America/New_York")) == "America/New_York"


def test_local_tz_ignores_garbage_names():
    assert tp.local_tz("Not/AZone") is not None


@pytest.mark.parametrize("seconds, text", [(0, "0s"), (45, "45s"), (600, "10m"), (5400, "1h 30m"),
                                           (90061, "1d 1h 1m"), (-5, "0s")])
def test_fmt_duration(seconds, text):
    assert tp.fmt_duration(seconds) == text


@pytest.mark.parametrize("days, text", [(None, "once"), ((), "once"), (tuple(range(7)), "daily"),
                                        ((4, 0, 1, 2, 3), "weekdays"), ((5, 6), "weekends"),
                                        ((0, 2, 4), "Mon, Wed, Fri")])
def test_fmt_days(days, text):
    assert tp.fmt_days(days) == text


def test_fmt_due_relative_wording():
    now = at(2026, 12, 14, 10, 0)
    assert tp.fmt_due(at(2026, 12, 14, 19, 5), now) == "7:05 PM today"
    assert tp.fmt_due(at(2026, 12, 15, 7, 0), now) == "7:00 AM tomorrow"
    assert tp.fmt_due(at(2026, 12, 18, 8, 0), now) == "8:00 AM Fri"
    assert tp.fmt_due(at(2027, 1, 20, 8, 0), now) == "8:00 AM Jan 20"
