"""Static T-05 access policy tests.

No Docker, tailnet, Pi or credential is involved. These pin the checked-in
owner/denial fixture and the core's provider/search/workspace pins so the
operator runbooks and the Compose policy cannot drift silently. The runtime
half is scripts/tests/t05_access_test.sh.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "deploy" / "tailscale" / "hermes-core.hujson"
CORE_CONFIG = ROOT / "core" / "config.yaml"
ACCESS_RUNBOOK = ROOT / "docs" / "runbooks" / "hermes-access.md"
CREDENTIAL_RUNBOOK = ROOT / "docs" / "runbooks" / "hermes-credentials.md"


def _parse_yaml_scalar(raw: str):
    """Parse a scalar or empty-list value from core/config.yaml without PyYAML."""
    value = raw.strip()
    if value == "[]":
        return []
    if value == "{}":
        return {}
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    if value == "true":
        return True
    if value == "false":
        return False
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


def _strip_yaml_comment(line: str) -> str:
    """Strip an unquoted trailing # comment from a single YAML line."""
    in_quote = None
    escaped = False
    for index, char in enumerate(line):
        if in_quote:
            if escaped:
                escaped = False
            elif char == "\\" and in_quote == '"':
                escaped = True
            elif char == in_quote:
                in_quote = None
        elif char in {'"', "'"}:
            in_quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def load_simple_yaml(path: Path) -> dict:
    """Parse the nested mapping structure of core/config.yaml using stdlib only."""
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()
        if ":" not in stripped:
            raise ValueError(f"{path}:{lineno}: unsupported YAML line: {raw_line!r}")
        key, _, rest = stripped.partition(":")
        key = key.strip().strip('"').strip("'")
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if rest.strip() == "":
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_yaml_scalar(rest)
    return root


def load_hujson(path: Path) -> dict:
    """Parse the small JSON-with-comments policy fixture without new deps."""
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        out = []
        in_string = False
        escaped = False
        index = 0
        while index < len(line):
            char = line[index]
            if in_string:
                out.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
                out.append(char)
            elif char == "/" and index + 1 < len(line) and line[index + 1] == "/":
                break
            else:
                out.append(char)
            index += 1
        lines.append("".join(out))
    text = re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))
    return json.loads(text)


class TailnetPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_hujson(POLICY)

    def test_grants_are_owner_only_on_webapp_and_api(self) -> None:
        self.assertEqual(set(self.policy["hosts"]), {"pi"})
        grants = self.policy["grants"]
        self.assertEqual(len(grants), 1, "keep the owner grant explicit")
        grant = grants[0]
        self.assertEqual(grant["src"], ["owner@example.com"])
        self.assertEqual(grant["dst"], ["pi"])
        self.assertEqual(set(grant["ip"]), {"tcp:8443", "tcp:8444"})

    def test_tests_assert_owner_accept_and_non_owner_denial(self) -> None:
        tests = self.policy["tests"]
        accepts = {t["src"]: set(t["accept"]) for t in tests if "accept" in t}
        denies = {t["src"]: set(t["deny"]) for t in tests if "deny" in t}

        self.assertEqual(accepts["owner@example.com"], {"pi:8443", "pi:8444"})
        non_owner = [src for src in denies if src != "owner@example.com"]
        self.assertTrue(non_owner, "add a non-owner denial identity or tagged device")
        for src in non_owner:
            self.assertEqual(denies[src], {"pi:8443", "pi:8444"}, src)

    def test_fixture_has_no_wildcard_or_funnel_route(self) -> None:
        serialized = json.dumps(self.policy)
        self.assertNotIn('"*"', serialized)
        self.assertNotIn("funnel", self.policy)
        self.assertNotIn("tcp:0", serialized)

    def test_operator_runbook_covers_denial_and_restore(self) -> None:
        access = ACCESS_RUNBOOK.read_text(encoding="utf-8")
        credentials = CREDENTIAL_RUNBOOK.read_text(encoding="utf-8")
        self.assertIn("tailscale funnel", access)
        self.assertIn("deny", access)
        self.assertIn("backup", credentials.lower())
        self.assertIn("restore", credentials.lower())


class CoreConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_simple_yaml(CORE_CONFIG)

    def test_provider_is_zero_retention_only(self) -> None:
        self.assertEqual(self.config["model"]["provider"], "opencode-go")
        self.assertEqual(self.config["model"]["default"], "deepseek-v4.1-flash")
        self.assertEqual(self.config["fallback_providers"], [])
        for task, settings in self.config["auxiliary"].items():
            self.assertEqual(settings.get("provider"), "opencode-go", task)

    def test_search_stays_on_searxng_and_extract_uses_local_firecrawl(self) -> None:
        web = self.config["web"]
        self.assertEqual(web["search_backend"], "searxng")
        self.assertEqual(web["extract_backend"], "firecrawl")
        self.assertFalse(web["keyless_fallback"])
        self.assertFalse(web["keyless_rescue"])

    def test_terminal_and_webapp_boundaries(self) -> None:
        self.assertEqual(self.config["terminal"]["backend"], "local")
        self.assertEqual(self.config["terminal"]["cwd"], "/workspace")
        self.assertTrue(self.config["webapp"]["enabled"])
        self.assertEqual(self.config["webapp"]["port"], 9120)
        self.assertEqual(self.config["webapp"]["public_url"], "")
        self.assertTrue(self.config["gateway"]["api_server"]["enabled"])
        self.assertEqual(self.config["gateway"]["api_server"]["port"], 8642)


if __name__ == "__main__":
    unittest.main()
