"""Tests for the operator-only lights scan CLI.

Bleak is faked: no adapter, BlueZ or nearby controller is touched. The CLI is
loaded by path because ``scripts/lights-scan.py`` is not an importable module.
The Compose line is checked against the service's own ``parse_devices`` so the
schema cannot drift.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "mcp"))

from lights.service import parse_devices

SPEC = importlib.util.spec_from_file_location(
    "lights_scan_cli", ROOT / "scripts" / "lights-scan.py"
)
assert SPEC is not None and SPEC.loader is not None
scan_cli = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = scan_cli
SPEC.loader.exec_module(scan_cli)


class FakeDevice:
    def __init__(self, address: str, name: str | None = None, rssi: int | None = None):
        self.address = address
        self.name = name
        self.rssi = rssi


class FakeAdvertisement:
    def __init__(self, local_name: str | None = None, rssi: int | None = None):
        self.local_name = local_name
        self.rssi = rssi


def two_devices():
    return {
        "AA:BB:CC:DD:EE:FF": (
            FakeDevice("AA:BB:CC:DD:EE:FF"),
            FakeAdvertisement("ELK-BLEDOM", -48),
        ),
        "11:22:33:44:55:66": (
            FakeDevice("11:22:33:44:55:66"),
            FakeAdvertisement("Desk Lamp", -67),
        ),
    }


def compose_value(output: str) -> str:
    for line in output.splitlines():
        if line.startswith(scan_cli.KEY + "="):
            return line.split("=", 1)[1]
    raise AssertionError(f"no {scan_cli.KEY} line in output:\n{output}")


def compose_devices(output: str) -> list[dict]:
    value = compose_value(output)
    assert value.startswith("'") and value.endswith("'"), value
    return json.loads(value[1:-1])


class Scripted:
    def __init__(self, answers: list[str]):
        self.answers = list(answers)
        self.prompts: list[str] = []

    def read(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


class ScanNormalizationTest(unittest.TestCase):
    def test_return_adv_mapping_is_sorted_by_signal(self):
        seen: dict = {}

        async def discover(**kwargs):
            seen.update(kwargs)
            return two_devices()

        rows = asyncio.run(scan_cli.scan(3.0, discover))
        self.assertEqual(seen, {"timeout": 3.0, "return_adv": True})
        self.assertEqual([row.name for row in rows], ["ELK-BLEDOM", "Desk Lamp"])
        self.assertEqual([row.rssi for row in rows], [-48, -67])
        self.assertEqual(
            [row.address for row in rows],
            ["AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"],
        )

    def test_plain_device_list_and_name_fallback(self):
        async def discover(**kwargs):
            return [FakeDevice("aa:bb:cc:dd:ee:ff", None, -60)]

        rows = asyncio.run(scan_cli.scan(2.0, discover))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].address, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(rows[0].name, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(rows[0].rssi, -60)
        self.assertEqual(rows[0].suggestion, "unknown")

    def test_duplicate_address_keeps_the_stronger_advertisement(self):
        async def discover(**kwargs):
            return [
                FakeDevice("AA:BB:CC:DD:EE:FF", "weak", -90),
                FakeDevice("aa:bb:cc:dd:ee:ff", "strong", -40),
            ]

        rows = asyncio.run(scan_cli.scan(2.0, discover))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "strong")
        self.assertEqual(rows[0].rssi, -40)


class SuggestionTest(unittest.TestCase):
    def test_name_hints_are_explicit_or_unknown(self):
        self.assertEqual(scan_cli.suggest("ELK-BLEDOM04"), "lotus")
        self.assertEqual(scan_cli.suggest("Lotus Lantern"), "lotus")
        self.assertEqual(scan_cli.suggest("HappyLighting"), "happy")
        self.assertEqual(scan_cli.suggest("Triones"), "happy")
        self.assertEqual(scan_cli.suggest("LEDBLE-1234"), "happy")
        self.assertEqual(scan_cli.suggest("Desk Lamp"), "unknown")
        self.assertEqual(scan_cli.suggest(""), "unknown")

    def test_a_hint_never_stands_in_for_an_explicit_protocol(self):
        async def discover(**kwargs):
            return two_devices()

        reader = Scripted(["1", ""])
        output: list[str] = []
        code = scan_cli.main(
            [],
            discover=discover,
            read=reader.read,
            emit=output.append,
        )
        self.assertEqual(code, 0)
        self.assertIn("Cancelled.", "\n".join(output))
        self.assertIn("suggested lotus", reader.prompts[1])
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", "\n".join(output))

    def test_format_lists_every_column(self):
        text = scan_cli.format_results(
            [
                scan_cli.Found("AA:BB:CC:DD:EE:FF", "ELK-BLEDOM", -40),
                scan_cli.Found("11:22:33:44:55:66", "Desk Lamp", None),
            ]
        )
        for heading in ("#", "NAME", "ADDRESS", "RSSI", "SUGGESTED"):
            self.assertIn(heading, text)
        self.assertIn("lotus", text)
        self.assertIn("unknown", text)
        self.assertIn("-40", text)
        self.assertIn("not proof", text)
        self.assertIn("No Bluetooth devices found", scan_cli.format_results([]))


class SelectionTest(unittest.TestCase):
    def test_numbers_are_zero_based_and_deduplicated(self):
        self.assertEqual(scan_cli.parse_selection("1, 3", 3), [0, 2])
        self.assertEqual(scan_cli.parse_selection("2,2", 3), [1])
        self.assertEqual(scan_cli.parse_selection("", 3), [])

    def test_out_of_range_and_text_are_rejected(self):
        for answer in ("0", "4", "one", "1,,x"):
            with self.assertRaises(ValueError):
                scan_cli.parse_selection(answer, 3)

    def test_confirmation_defaults_to_no(self):
        for answer in ("y", "Y", "yes", " YES "):
            self.assertTrue(scan_cli.confirmed(answer))
        for answer in ("", "n", "no", "sure"):
            self.assertFalse(scan_cli.confirmed(answer))

    def test_parser_bounds_the_scan(self):
        parser = scan_cli.build_parser()
        self.assertEqual(parser.parse_args([]).seconds, 8.0)
        self.assertEqual(parser.parse_args(["--seconds", "1"]).seconds, 1.0)
        self.assertEqual(parser.parse_args(["--seconds", "30"]).seconds, 30.0)
        for value in ("0", "31", "abc"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["--seconds", value])


class ComposeLineTest(unittest.TestCase):
    def test_line_is_single_quoted_and_escapes_apostrophes(self):
        devices = [
            {
                "address": "AA:BB:CC:DD:EE:FF",
                "name": "Desk's $HOME",
                "protocol": "lotus",
            }
        ]
        line = scan_cli.assignment(devices)
        self.assertTrue(line.startswith("CLANKA_LIGHTS_DEVICES='"))
        self.assertTrue(line.endswith("'"))
        payload = line.split("=", 1)[1][1:-1]
        self.assertNotIn("'", payload)
        self.assertIn("\\u0027", payload)
        self.assertIn("$HOME", payload)
        self.assertNotIn("\n", payload)
        self.assertEqual(json.loads(payload), devices)
        self.assertEqual(parse_devices(payload)[0].name, "Desk's $HOME")

    def test_write_replaces_only_the_saved_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "LIGHTS_MCP_TOKEN=secret\nCLANKA_LIGHTS_DEVICES=[old]\nTZ=UTC\n",
                encoding="utf-8",
            )
            path.chmod(0o640)
            line = scan_cli.assignment(
                [{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "happy"}]
            )
            scan_cli.write_assignment(path, line)
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                f"LIGHTS_MCP_TOKEN=secret\n{line}\nTZ=UTC\n",
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_appends_when_the_key_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("TZ=UTC\n", encoding="utf-8")
            line = scan_cli.assignment(
                [{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}]
            )
            scan_cli.write_assignment(path, line)
            self.assertEqual(
                path.read_text(encoding="utf-8"), f"TZ=UTC\n\n{line}\n"
            )

    def test_new_file_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            line = scan_cli.assignment(
                [{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}]
            )
            scan_cli.write_assignment(path, line)
            self.assertEqual(path.read_text(encoding="utf-8"), f"{line}\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class MainFlowTest(unittest.TestCase):
    def run_main(self, rows, answers, argv=None, read=None):
        output: list[str] = []
        reader = Scripted(answers)

        async def discover(**kwargs):
            return rows

        code = scan_cli.main(
            argv or [],
            discover=discover,
            read=read or reader.read,
            emit=output.append,
        )
        return code, "\n".join(output), reader.prompts

    def test_prints_compose_line_after_selection_and_confirmation(self):
        code, output, prompts = self.run_main(
            two_devices(), ["1,2", "lotus", "happy", "y"]
        )
        self.assertEqual(code, 0)
        self.assertIn("Selected: ELK-BLEDOM (lotus), Desk Lamp (happy)", output)
        self.assertEqual(
            compose_devices(output),
            [
                {
                    "address": "AA:BB:CC:DD:EE:FF",
                    "name": "ELK-BLEDOM",
                    "protocol": "lotus",
                },
                {
                    "address": "11:22:33:44:55:66",
                    "name": "Desk Lamp",
                    "protocol": "happy",
                },
            ],
        )
        self.assertIn("suggested lotus", prompts[1])
        self.assertIn("suggested unknown", prompts[2])
        self.assertIn("print the Compose line", prompts[3])
        self.assertEqual(parse_devices(compose_value(output)[1:-1])[1].protocol, "happy")

    def test_declining_confirmation_prints_nothing_to_paste(self):
        code, output, _ = self.run_main(two_devices(), ["1", "lotus", "n"])
        self.assertEqual(code, 0)
        self.assertIn("Not saved.", output)
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", output)

    def test_blank_selection_cancels(self):
        code, output, _ = self.run_main(two_devices(), [""])
        self.assertEqual(code, 0)
        self.assertIn("Cancelled.", output)
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", output)

    def test_bad_selection_re_prompts(self):
        code, output, prompts = self.run_main(
            two_devices(), ["9", "1", "lotus", "y"]
        )
        self.assertEqual(code, 0)
        self.assertIn("select numbers from 1 to 2", output)
        self.assertTrue(prompts[0].startswith("Selection:"))
        self.assertTrue(prompts[1].startswith("Selection:"))

    def test_bad_protocol_re_prompts_then_saves(self):
        code, output, _ = self.run_main(
            two_devices(), ["1", "green", "happy", "y"]
        )
        self.assertEqual(code, 0)
        self.assertIn("Type lotus, bledob (ELK-BLEDOB) or happy", output)
        self.assertEqual(compose_devices(output)[0]["protocol"], "happy")

    def test_blank_protocol_cancels(self):
        code, output, _ = self.run_main(two_devices(), ["1", ""])
        self.assertEqual(code, 0)
        self.assertIn("Cancelled.", output)
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", output)

    def test_end_of_input_cancels(self):
        code, output, _ = self.run_main(two_devices(), [])
        self.assertEqual(code, 0)
        self.assertIn("Cancelled.", output)

    def test_no_devices_fails_with_a_hint(self):
        code, output, _ = self.run_main({}, [])
        self.assertEqual(code, 1)
        self.assertIn("No Bluetooth devices found", output)

    def test_scan_only_never_prompts(self):
        def forbidden(prompt):
            raise AssertionError(f"unexpected prompt: {prompt}")

        code, output, _ = self.run_main(
            two_devices(), [], argv=["--scan-only"], read=forbidden
        )
        self.assertEqual(code, 0)
        self.assertIn("ELK-BLEDOM", output)

    def test_platform_identifier_is_refused_before_saving(self):
        rows = {
            "12345678-1234-5678-1234-567812345678": (
                FakeDevice("12345678-1234-5678-1234-567812345678", "Lamp"),
                FakeAdvertisement("Lamp", -50),
            )
        }
        code, output, _ = self.run_main(rows, ["1", "lotus", "y"])
        self.assertEqual(code, 1)
        self.assertIn("not a Bluetooth MAC address", output)
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", output)

    def test_file_write_requires_confirm_flag(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            scan_cli.main(["--save-to", ".env"])

    def test_advertisements_cannot_inject_terminal_controls(self):
        rows = two_devices()
        rows["AA:BB:CC:DD:EE:FF"][1].local_name = "ELK\n\x1b[2J"
        self.assertEqual(scan_cli.normalize(rows)[0].name, "ELK[2J")

    def test_save_to_updates_the_env_after_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("LIGHTS_MCP_TOKEN=secret\nTZ=UTC\n", encoding="utf-8")
            code, output, prompts = self.run_main(
                two_devices(),
                ["1", "lotus", "y"],
                argv=["--save-to", str(path), "--confirm"],
            )
            self.assertEqual(code, 0)
            self.assertIn(f"Updated {path}", output)
            self.assertIn(f"write {path}", prompts[-1])
            text = path.read_text(encoding="utf-8")
            self.assertIn("LIGHTS_MCP_TOKEN=secret\n", text)
            self.assertIn("TZ=UTC\n", text)
            self.assertEqual(
                compose_devices(text)[0]["name"], "ELK-BLEDOM"
            )
            self.assertNotIn(scan_cli.KEY + "=", output)

    def test_save_to_declined_leaves_the_file_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            before = "TZ=UTC\n"
            path.write_text(before, encoding="utf-8")
            code, _output, _ = self.run_main(
                two_devices(),
                ["1", "lotus", "n"],
                argv=["--save-to", str(path), "--confirm"],
            )
            self.assertEqual(code, 0)
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_schema_rejects_an_overlong_name(self):
        rows = {
            "AA:BB:CC:DD:EE:FF": (
                FakeDevice("AA:BB:CC:DD:EE:FF", "x" * 81),
                FakeAdvertisement("x" * 81, -50),
            )
        }
        code, output, _ = self.run_main(rows, ["1", "lotus", "y"])
        self.assertEqual(code, 1)
        self.assertIn("Cannot save: invalid light name.", output)
        self.assertNotIn("CLANKA_LIGHTS_DEVICES=", output)


if __name__ == "__main__":
    unittest.main()
