"""Recognise "stop the alarm" / "snooze" in a short utterance, so ringing stops without a model call.

Used by the plugin's ``pre_llm_call`` hook, and only consulted while something
is ringing, so a false match costs at most one early dismissal. Long messages
and negations ("don't stop") never match.
"""

from __future__ import annotations

import re
from typing import Optional

_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
            "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30}

_N = r"(\d{1,3}|" + "|".join(_NUMBERS) + r")"
_THING = r"(?: (?:the|that|this|my))?(?: (?:alarm|alarms|timer|timers|it|that|noise|sound|music|ringing))?"
# Whole-clause commands only: "turn off the kitchen light" or "cancel my 3pm meeting" is a request
# for Hermes, not a reason to swallow the turn.
_STOP = re.compile(
    r"^(?:(?:stop|dismiss|silence|kill|end|quiet|enough|cancel)" + _THING
    + r"|(?:turn|switch|shut)(?: (?:the|that|this|my))?(?: (?:alarm|timer|it|that|music|sound))? off"
    + r"|(?:turn|switch|shut) off" + _THING
    + r"|shut up|(?:alarm|timer|it) off|off|that'?s enough"
    + r"|(?:i'?m|im|i am) (?:up|awake))$"
)
_SNOOZE = re.compile(
    r"^(?:snooze" + _THING + r"(?: (?:for )?" + _N + r"(?: more)?(?: (?:min|mins|minute|minutes))?)?"
    + r"|(?:give me )?(?:" + _N + r"|a few|few) more (?:min|mins|minute|minutes))$"
)
_NEGATION = re.compile(r"\b(?:don'?t|do not|doesn'?t|can'?t|cannot|won'?t|never|not|keep)\b")
_FILLER = {"ok", "okay", "please", "hermes", "hey", "just", "now", "thanks", "thank", "you", "yes", "yeah",
           "alright", "oh", "um", "uh", "so", "right"}

MAX_WORDS = 10


def classify(text: object) -> Optional[tuple[str, Optional[int]]]:
    """``("stop", None)``, ``("snooze", minutes|None)`` or ``None`` when ``text`` is not a ring command."""
    if not isinstance(text, str):
        return None
    t = text.strip().lower().replace("’", "'")
    if not t or len(t) > 120:
        return None
    t = re.sub(r"[^\w' ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t.split()) > MAX_WORDS or _NEGATION.search(t):
        return None
    t = t.replace("all right", "alright")
    results = []
    for clause in re.split(r"\b(?:and|then)\b", t):
        words = [w for w in clause.split() if w not in _FILLER]
        words = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]  # "stop stop stop"
        if not words:
            continue
        clause = " ".join(words)
        snooze = _SNOOZE.match(clause)
        if snooze:
            raw = next((g for g in snooze.groups() if g), None)
            results.append(("snooze", (int(raw) if raw.isdigit() else _NUMBERS.get(raw)) if raw else None))
        elif _STOP.match(clause):
            results.append(("stop", None))
        else:
            return None   # one clause that isn't a ring command means the message is about something else
    if not results:
        return None
    return next((r for r in results if r[0] == "snooze"), results[0])
