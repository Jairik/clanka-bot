"""The Hermes skills the plugin seeds (install.sh copies each skills/<name>/SKILL.md once)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "skills"
SEEDS = sorted(SKILLS.glob("*/SKILL.md"))


def frontmatter(path: Path) -> dict[str, str]:
    head = path.read_text().split("---")[1]
    return dict(re.findall(r"^(\w+):\s*(.+)$", head, flags=re.M))


def test_both_skills_ship():
    assert {p.parent.name for p in SEEDS} >= {"morning-debrief", "wake-routines"}


@pytest.mark.parametrize("seed", SEEDS, ids=lambda p: p.parent.name)
def test_seed_frontmatter_names_its_directory(seed):
    meta = frontmatter(seed)
    assert meta["name"] == seed.parent.name
    assert len(meta["description"].strip('"')) > 20


def test_wake_routines_uses_the_real_tool_fields():
    """The skill steers Hermes to the alarm fields; they must exist in the tool schemas."""
    import alarm_plugin as plugin
    text = (SKILLS / "wake-routines" / "SKILL.md").read_text()
    start = plugin.TIMER_START["parameters"]["properties"]
    update = plugin.TIMER_UPDATE["parameters"]["properties"]
    for field in ("sunrise_minutes", "lights", "repeat", "label"):
        assert field in text and field in start and field in update
    for schema in (plugin.TIMER_START, plugin.TIMER_UPDATE, plugin.TIMER_LIST, plugin.TIMER_DISMISS):
        assert schema["name"] in text
    assert "systemd timer" in text and "Never script" in text
