from __future__ import annotations

import pytest

from alarm_plugin.clanka_alarm.voice import MAX_WORDS, classify


@pytest.mark.parametrize("text", [
    "stop", "Stop", "STOP!", "Stop the alarm!", "turn it off", "turn the alarm off", "okay I'm up", "I'm awake",
    "Im up", "dismiss", "shut up", "shut it off", "enough", "silence", "i’m up", "alright I'm up",
    "  stop  ", "stop, stop, stop",
])
def test_stop_phrases(text):
    assert classify(text) == ("stop", None)


@pytest.mark.parametrize("text, minutes", [
    ("snooze", None),
    ("Snooze!", None),
    ("snooze 5 minutes", 5),
    ("snooze for 15 minutes please", 15),
    ("snooze 10 min", 10),
    ("ten more minutes", 10),
    ("10 more minutes", 10),
    ("five more minutes please", 5),
    ("a few more minutes", None),
    ("snooze for twenty minutes", 20),
])
def test_snooze_phrases(text, minutes):
    assert classify(text) == ("snooze", minutes)


@pytest.mark.parametrize("text, minutes", [("two more minutes", 2), ("twenty more minutes", 20),
                                           ("three more minutes", 3)])
def test_spelled_out_more_minutes(text, minutes):
    assert classify(text) == ("snooze", minutes)


def test_snooze_wins_over_stop_words():
    assert classify("stop and snooze 5 minutes") == ("snooze", 5)


@pytest.mark.parametrize("text", [
    "don't stop", "do not stop", "Don't turn it off", "keep ringing", "keep it going", "not yet", "never stop",
    "don't snooze", "I don't want to stop",
])
def test_negations_never_match(text):
    assert classify(text) is None


@pytest.mark.parametrize("text", ["what time is it", "what's the weather", "hello", "set a timer for 10 minutes",
                                  "", "   ", "!!!", "play some jazz"])
def test_unrelated_short_text(text):
    assert classify(text) is None


def test_word_limit():
    ok = " ".join(["stop"] + ["please"] * (MAX_WORDS - 1))
    assert len(ok.split()) == MAX_WORDS and classify(ok) == ("stop", None)
    assert classify(ok + " please") is None


def test_long_messages_are_ignored():
    assert classify("stop " + "x" * 200) is None
    assert classify("please could you possibly stop the alarm now because it is very loud in here") is None


@pytest.mark.parametrize("value", [None, 5, 3.2, ["stop"], {"text": "stop"}, b"stop", True])
def test_non_strings(value):
    assert classify(value) is None


@pytest.mark.parametrize("text", [
    "cancel my 3pm meeting", "turn off the kitchen light", "I'm off to work", "the coffee is off", "alright",
    "got it", "I can't stop thinking about work", "stop the music in the kitchen and play jazz",
])
def test_requests_for_hermes_are_not_ring_commands(text):
    assert classify(text) is None


@pytest.mark.parametrize("text, expected", [
    ("I am up", ("stop", None)), ("alarm off", ("stop", None)), ("turn off the alarm", ("stop", None)),
    ("snooze 5", ("snooze", 5)), ("snooze for 10", ("snooze", 10)), ("give me five more minutes", ("snooze", 5)),
])
def test_more_direct_commands(text, expected):
    assert classify(text) == expected
