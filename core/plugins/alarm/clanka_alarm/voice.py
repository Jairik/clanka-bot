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

_STOP = re.compile(
    r"\b(stop|dismiss|cancel|end|kill|silence|quiet|enough|shut (?:it |that )?(?:off|up)|turn (?:it |that |the \w+ )?off"
    r"|switch (?:it |that )?off|off|i'?m (?:up|awake)|awake|got it|alright|all right)\b"
)
_SNOOZE = re.compile(r"\bsnooze\b|\b(?:\d+|a few|few|" + "|".join(_NUMBERS) + r") more minutes?\b")
_NEGATION = re.compile(r"\b(?:don'?t|do not|never|not yet|keep)\b")
_MINUTES = re.compile(r"\b(\d{1,3}|" + "|".join(_NUMBERS) + r")\s*(?:more\s*)?(?:min|mins|minute|minutes)\b")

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
    if _SNOOZE.search(t):
        match = _MINUTES.search(t)
        minutes = None
        if match:
            raw = match.group(1)
            minutes = int(raw) if raw.isdigit() else _NUMBERS.get(raw)
        return "snooze", minutes
    if _STOP.search(t):
        return "stop", None
    return None
