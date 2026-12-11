#!/usr/bin/env python3
"""Compose-parity tests for scripts/lib/dotenv.sh.

The library is shell, so each case runs `dotenv_value` through bash. When the
Docker Compose v2 plugin is available, the same `.env` + process environment is
also resolved by `docker compose config --environment` and the values are
compared, so a parser drift is caught against the real implementation and not
only against this suite's expectations.

Standard library only.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOTENV = REPO_ROOT / "scripts" / "lib" / "dotenv.sh"

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", "/tmp"),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
}


def dotenv_value(env_path, key, environ=None):
    """Return dotenv_value FILE KEY, with only the given process environment."""
    env = dict(BASE_ENV)
    if environ:
        env.update(environ)
    result = subprocess.run(
        [
            "bash",
            "-c",
            '. "$1"; dotenv_value "$2" "$3"',
            "dotenv-test",
            str(DOTENV),
            str(env_path),
            key,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"dotenv_value {key} failed ({result.returncode}): {result.stderr}"
        )
    return result.stdout


def compose_available():
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "version 1." not in result.stdout


class DotenvValueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dotenv-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env_path = self.tmp / ".env"

    def write(self, text):
        self.env_path.write_text(text, encoding="utf-8")

    def assertValue(self, text, key, expected, environ=None):
        self.write(text)
        self.assertEqual(dotenv_value(self.env_path, key, environ), expected)

    # `$$` is Compose's literal-dollar escape. The following text must not be
    # interpolated again: "abc$$DEF" is abc$DEF even when DEF is exported.
    def test_dollar_escape_in_double_quotes(self):
        self.assertValue('A="abc$$DEF"\n', "A", "abc$DEF", {"DEF": "interpolated"})

    def test_dollar_escape_unquoted(self):
        self.assertValue("B=pre$$post\n", "B", "pre$post", {"post": "interpolated"})

    def test_dollar_escape_is_one_dollar_per_pair(self):
        self.assertValue("C=$$$$\n", "C", "$$")

    def test_dollar_escape_leaves_braces_literal(self):
        self.assertValue('E="$${NOT_A_VAR}"\n', "E", "${NOT_A_VAR}", {"NOT_A_VAR": "x"})

    def test_single_quoted_dollar_escape_is_literal(self):
        self.assertValue("D='abc$$DEF'\n", "D", "abc$$DEF")

    # Compose gives the process environment precedence over an earlier
    # assignment in the same .env while interpolating a later value.
    def test_process_environment_wins_over_an_earlier_assignment(self):
        text = "F1=from-dotenv\nF2=${F1}\nF3=$F1\n"
        self.assertValue(text, "F2", "from-process", {"F1": "from-process"})
        self.write(text)
        self.assertEqual(
            dotenv_value(self.env_path, "F3", {"F1": "from-process"}),
            "from-process",
        )

    def test_earlier_assignment_is_the_fallback_when_unset(self):
        self.assertValue("G1=file-value\nG2=${G1}-tail\n", "G2", "file-value-tail")

    def test_defaults(self):
        text = (
            "H1=${DOTENV_MISSING:-fallback}\n"
            "H2=${DOTENV_MISSING-fallback2}\n"
            "H3=${DOTENV_EMPTY:-fallback3}\n"
            "H4=${DOTENV_EMPTY-fallback4}\n"
        )
        self.write(text)
        env = {"DOTENV_EMPTY": ""}
        self.assertEqual(dotenv_value(self.env_path, "H1", env), "fallback")
        self.assertEqual(dotenv_value(self.env_path, "H2", env), "fallback2")
        self.assertEqual(dotenv_value(self.env_path, "H3", env), "fallback3")
        self.assertEqual(dotenv_value(self.env_path, "H4", env), "")

    def test_inline_comments(self):
        text = (
            "I1=plain # trailing comment\n"
            "I2=\"a # not a comment\" # comment\n"
            "I3='single # literal'\n"
            "I4=a#b\n"
        )
        self.write(text)
        self.assertEqual(dotenv_value(self.env_path, "I1"), "plain")
        self.assertEqual(dotenv_value(self.env_path, "I2"), "a # not a comment")
        self.assertEqual(dotenv_value(self.env_path, "I3"), "single # literal")
        self.assertEqual(dotenv_value(self.env_path, "I4"), "a#b")

    def test_double_quote_escapes(self):
        text = 'J1="line\\tbreak"\nJ2="a \\$5 \\$HOME"\n'
        self.write(text)
        self.assertEqual(dotenv_value(self.env_path, "J1"), "line\tbreak")
        self.assertEqual(dotenv_value(self.env_path, "J2"), "a $5 $HOME")

    def test_last_assignment_wins(self):
        self.assertValue("K1=first\nK1=second\n", "K1", "second")

    def test_missing_key_prints_nothing(self):
        self.assertValue("L1=value\n", "L_MISSING", "")

    def test_export_prefix_and_spacing(self):
        self.assertValue("  export   M1 =  spaced \n", "M1", "spaced")


@unittest.skipUnless(compose_available(), "docker compose v2 is not available")
class ComposeParityTest(unittest.TestCase):
    # A representative file: dollar escapes, quoted values, inline comments,
    # defaults, earlier-file references, and a process-environment override.
    ENV_TEXT = """\
BASE=dotenv-base
A="abc$$DEF"
B=pre$$post
C=$$$$
D='abc$$DEF'
E="$${NOT_A_VAR}"
F1=from-dotenv
F2=${F1}
F3=$F1
G1=file-value
G2=${G1}-tail
H1=${DOTENV_MISSING:-fallback}
H2=${DOTENV_MISSING-fallback2}
H3=${DOTENV_EMPTY:-fallback3}
H4=${DOTENV_EMPTY-fallback4}
I1=plain # trailing comment
I2="a # not a comment" # comment
I3='single # literal'
I4=a#b
J1="line\\tbreak"
J2="a \\$5 \\$HOME"
K1=first
K1=second
ML_DQ="spotify,
lights"
ML_SQ='hermes,
lights'
P=${BASE}
"""

    KEYS = [
        "A",
        "B",
        "C",
        "D",
        "E",
        "F1",
        "F2",
        "F3",
        "G1",
        "G2",
        "H1",
        "H2",
        "H3",
        "H4",
        "I1",
        "I2",
        "I3",
        "I4",
        "J1",
        "J2",
        "K1",
        "ML_DQ",
        "ML_SQ",
        "P",
    ]

    PROCESS_ENV = {
        "DEF": "interpolated",
        "F1": "from-process",
        "DOTENV_EMPTY": "",
    }

    def compose_environment(self, directory):
        lines = ["services:", "  probe:", "    image: alpine", "    environment:"]
        for key in self.KEYS:
            lines.append(f'      {key}: "${{{key}:-__unset__}}"')
        (directory / "docker-compose.yml").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        (directory / ".env").write_text(self.ENV_TEXT, encoding="utf-8")
        env = dict(BASE_ENV)
        env.update(self.PROCESS_ENV)
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--project-directory",
                str(directory),
                "config",
                "--environment",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise AssertionError(f"docker compose config failed: {result.stderr}")
        values = {}
        current_key = None
        for line in result.stdout.splitlines():
            if "=" in line and line.split("=", 1)[0].replace("_", "").isalnum() and not line[0].isdigit():
                key, _, value = line.partition("=")
                values[key] = value
                current_key = key
            elif current_key is not None:
                values[current_key] += "\n" + line
        return values

    def test_every_key_matches_docker_compose(self):
        directory = Path(
            tempfile.mkdtemp(prefix="dotenv-compose-")
        )
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        compose = self.compose_environment(directory)
        env_path = directory / ".env"
        for key in self.KEYS:
            # Callers prefer the process environment for the key itself, which
            # is Compose's final value too.
            expected = self.PROCESS_ENV.get(key)
            if expected is None:
                expected = dotenv_value(env_path, key, self.PROCESS_ENV)
            with self.subTest(key=key):
                self.assertEqual(compose.get(key), expected)


if __name__ == "__main__":
    unittest.main()
