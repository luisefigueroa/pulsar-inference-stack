"""Screens across the menus share one style map (scripts/terminal_format.py):
status words, error labels, outcomes, cards and blocker lines are styled only
for a terminal or PULSAR_COLOR=always, and always strip to their plain text."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import connect_card, menu_outcome, start_blockers

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def environment(**values):
    clean = {key: value for key, value in os.environ.items()
             if key not in ("PULSAR_COLOR", "NO_COLOR", "PULSAR_ACCENT", "PULSAR_VERBOSE")}
    return {**clean, "TERM": "xterm-256color", **values}


def bash(script, **values):
    """SCRIPT with scripts/lib.sh loaded; output is captured, not a terminal."""
    return subprocess.run(["bash", "-c", f'. "{ROOT}/scripts/lib.sh"\n{script}'], env=environment(**values),
                          text=True, capture_output=True, timeout=60)


def printed(function, *args, **values):
    out = io.StringIO()
    with mock.patch.dict(os.environ, environment(**values), clear=True), contextlib.redirect_stdout(out):
        function(*args)
    return out.getvalue()


class BashStatusWords(unittest.TestCase):
    def test_status_words_take_the_shared_map_and_others_stay_plain(self):
        script = ('status_line "FAIL  port      8000 is in use"\nstatus_line "PASS  recipe    parsed"\n'
                  'status_line "READY"\nprint_hanging "WARN  memory    " "close to the floor"\n'
                  'print_hanging "  Next      " "./pulsar doctor"')
        styled = bash(script, PULSAR_COLOR="always").stdout
        plain = bash(script).stdout
        self.assertEqual(ANSI.sub("", styled), plain)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\x1b[1;31mFAIL\x1b[0m  port      8000 is in use\n", styled)
        self.assertIn("\nPASS  recipe    parsed\n", styled)
        self.assertIn("\x1b[1;32mREADY\x1b[0m\n", styled)
        self.assertIn("\x1b[33mWARN\x1b[0m  memory    close to the floor\n", styled)
        self.assertIn("  Next      ./pulsar doctor\n", styled)
        # NO_COLOR keeps bold; never prints nothing extra.
        self.assertIn("\x1b[1mFAIL\x1b[0m", bash(script, PULSAR_COLOR="always", NO_COLOR="1").stdout)
        self.assertEqual(bash(script, PULSAR_COLOR="never").stdout, plain)

    def test_captured_error_and_warning_lines_stay_plain(self):
        # Callers parse captured stderr (lib.sh strips "error: "), even under always.
        result = bash('warn "close to the floor"\nerror_line "the port is in use"', PULSAR_COLOR="always")
        self.assertEqual(result.stderr, "warning: close to the floor\nerror: the port is in use\n")


class Outcomes(unittest.TestCase):
    def test_the_outcome_glyph_takes_the_pass_or_fail_style(self):
        for status, expected in ((0, "\x1b[1;32m✓\x1b[0m Prepare finished for spec x in 3s\n"),
                                 (1, "\x1b[1;31m✗\x1b[0m Prepare was refused or failed for spec x.\n")):
            args = ["--action", "prepare", "--label", "Prepare", "--subject", "spec x", "--status", str(status),
                    "--elapsed", "3s"]
            with self.subTest(status=status):
                styled = printed(menu_outcome.main, args, PULSAR_COLOR="always")
                self.assertTrue(styled.startswith(expected), styled)
                self.assertEqual(ANSI.sub("", styled), printed(menu_outcome.main, args))


class Cards(unittest.TestCase):
    def test_the_connect_card_styles_its_title_and_request(self):
        result = {"state": "running", "api_url": "http://192.0.2.10:8000", "served_name": "org/model",
                  "api_auth": False}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            path.write_text(json.dumps(result))
            styled = printed(connect_card.main, ["--result", str(path)], PULSAR_COLOR="always")
            plain = printed(connect_card.main, ["--result", str(path)])
        self.assertEqual(ANSI.sub("", styled), plain)
        self.assertIn("\n\x1b[1;94mConnect\x1b[0m\n  API:    http://192.0.2.10:8000/v1\n", styled)
        self.assertIn("\x1b[1;94mFirst request:\x1b[0m\n\x1b[36mcurl --fail-with-body", styled)


class DecisionRows(unittest.TestCase):
    def test_styles_do_not_count_but_wrapped_literals_and_wide_names_do(self):
        from scripts.terminal_format import screen_rows
        self.assertEqual(screen_rows("\x1b[1m12345\x1b[0m\n\nok", 5), 3)
        self.assertEqual(screen_rows("/" + "a" * 160, 80), 3)
        self.assertEqual(screen_rows("1234界1234", 5), 3)
        with self.assertRaises(ValueError):
            screen_rows("one\x1b[2Jtwo", 80)


class SameAsCommands(unittest.TestCase):
    """A command under Same as pastes as it is shown at every width."""

    SPEC = "ab" * 32
    LONG = f"./pulsar image stage {SPEC} --placement-nodes node-a,node-b,node-c --pull --yes"

    def test_a_command_that_fits_is_one_line_as_before(self):
        from scripts.terminal_format import command_lines
        command = "./pulsar start abababababab --node node-a --dry-run"
        self.assertEqual(command_lines(command, 80, "Same as: ", "  "), [f"Same as: {command}"])

    def test_a_long_command_breaks_between_arguments_and_keeps_each_option_with_its_value(self):
        from scripts.terminal_format import command_lines
        for width in (32, 44, 60, 80):
            with self.subTest(width=width):
                lines = command_lines(self.LONG, width, "  ", "    ")
                self.assertGreater(len(lines), 1)
                self.assertTrue(all(line.endswith(" \\") for line in lines[:-1]), lines)
                self.assertFalse(lines[-1].endswith("\\"), lines)
                # Joined again it is the same command, word for word.
                joined = " ".join(line.strip().removesuffix(" \\") for line in lines)
                self.assertEqual(joined, self.LONG)
                # No line starts with a value whose option ends the line before.
                self.assertTrue(any(line.strip().startswith("--placement-nodes node-a,") for line in lines), lines)
                self.assertFalse(any(line.endswith("--placement-nodes \\") for line in lines), lines)
                # Only an argument (or option and value) wider than the line by
                # itself makes a line overflow, and it is then alone on its line.
                whole = (self.SPEC, "--placement-nodes node-a,node-b,node-c")
                self.assertTrue(all(len(line) <= width or line.strip().removesuffix(" \\") in whole
                                    for line in lines), lines)
        self.assertEqual(command_lines(self.LONG, 60, "  ", "    "),
                         ["  ./pulsar image stage \\", f"    {self.SPEC} \\",
                          "    --placement-nodes node-a,node-b,node-c --pull --yes"])
        # A "#" is part of its argument, not the start of a comment.
        self.assertEqual(command_lines("./pulsar start abababababab --label a#b --node node-a", 40, "  ", "    "),
                         ["  ./pulsar start abababababab \\", "    --label a#b --node node-a"])
        # shlex.join writes /mnt/Bob's models as adjacent quoted parts: they stay one argument.
        argv = ["./pulsar", "model", "move", "abababababab", "--to", "/mnt/Bob's models", "--yes"]
        lines = command_lines(shlex.join(argv), 40, "  ", "    ")
        self.assertEqual(lines, ["  ./pulsar model move abababababab \\",
                                 "    --to '/mnt/Bob'\"'\"'s models' --yes"])
        self.assertEqual(shlex.split(" ".join(line.removesuffix(" \\") for line in lines)), argv)

    def test_pager_width_keeps_a_machine_argument_together_on_a_32_column_terminal(self):
        from scripts.terminal_format import TerminalWriter
        self.assertEqual(TerminalWriter(width=28).width, 32)
        argv = ["./pulsar", "start", "abababababab", "--node", "spark-1", "--dry-run"]
        for style in ("always", "never"):
            result = subprocess.run([sys.executable, "-m", "scripts.terminal_format", "--same-as", shlex.join(argv)],
                                    cwd=ROOT, text=True, capture_output=True, timeout=60,
                                    env=environment(COLUMNS="28", PULSAR_COLOR=style))
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = ANSI.sub("", result.stdout).splitlines()
            self.assertTrue(all(len(line) <= 28 for line in lines), lines)
            self.assertTrue(all(line.endswith(" \\") for line in lines[:-1]))
            text = " ".join(line.removesuffix(" \\") for line in lines)
            self.assertEqual(shlex.split(text.removeprefix("Same as: ")), argv)

    def test_the_shell_menus_print_it_the_same_way_styled_or_plain(self):
        command = "./pulsar start abababababab --placement-nodes node-a,node-b,node-c,node-d --dry-run"
        run = lambda **values: subprocess.run(  # noqa: E731
            [sys.executable, "-m", "scripts.terminal_format", "--same-as", command], cwd=ROOT, text=True,
            capture_output=True, env=environment(COLUMNS="48", **values), timeout=60)
        plain = run().stdout
        self.assertEqual(plain, "Same as: ./pulsar start abababababab \\\n"
                                "  --placement-nodes node-a,node-b,node-c,node-d \\\n  --dry-run\n")
        styled = run(PULSAR_COLOR="always").stdout
        self.assertEqual(ANSI.sub("", styled), plain)
        self.assertIn("\x1b[", styled)


class ParsedOutput(unittest.TestCase):
    """Menus run under PULSAR_COLOR=always, and model-storage.sh parses these
    outputs (prefixes such as header and next, labels split at " — "), so
    they never carry escape codes, except in the catalog list's model names."""

    def cards(self, **values):
        from model_library import catalog_menu as menu
        from tests.test_catalog_menu import HOME, checked, row
        entries = [row(), checked(spec_id="cd" * 32, local_state="ready", home=HOME),
                   checked(spec_id="ef" * 32, model_id="org/" + "other-model-" * 4, local_state="missing")]
        out = io.StringIO()
        with mock.patch.dict(os.environ, environment(COLUMNS="44", **values), clear=True), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"entries": entries}))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(menu.main(["cards"]), 0)
        return out.getvalue()

    def test_catalog_cards_style_only_the_model_name(self):
        plain = self.cards()
        self.assertNotIn("\x1b", plain)
        self.assertEqual(self.cards(PULSAR_COLOR="never"), plain)
        for values in ({"PULSAR_COLOR": "always"}, {"PULSAR_COLOR": "always", "NO_COLOR": "1"}):
            with self.subTest(**values):
                styled = self.cards(**values)
                self.assertEqual(ANSI.sub("", styled), plain)
                for line in styled.splitlines():
                    if "\x1b" in line:
                        # The choice role, bold with and without color; the
                        # leading spaces stay plain for the cursor gutter.
                        self.assertRegex(line, r"^heading\t  \x1b\[1m[^\x1b]+\x1b\[0m$")
                self.assertEqual(styled.count("\x1b[1m"), 2)

    def test_catalog_menu_protocol_output_stays_plain(self):
        from model_library import catalog_menu as menu
        from tests.test_catalog_menu import HOME, checked
        state = checked(local_state="ready", home=HOME)
        cases = {
            "view": (["view", "--spec-id", state["spec_id"], "--archive-location", "configured"], [state]),
            "confirm": (["confirm", "--spec-id", state["spec_id"], "--action", "start"], [state]),
        }
        for name, (args, entries) in cases.items():
            with self.subTest(command=name):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, environment(PULSAR_COLOR="always", COLUMNS="80"), clear=True), \
                        mock.patch("sys.stdin", io.StringIO(json.dumps({"entries": entries}))), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(menu.main(args), 0)
                self.assertTrue(out.getvalue().strip(), name)
                self.assertNotIn("\x1b", out.getvalue() + err.getvalue())


class BlockerLines(unittest.TestCase):
    def test_a_blocker_line_marks_its_word_and_next_command(self):
        record = start_blockers.blocker("port_in_use", spec="a" * 64, node="rank-1", rank=0, detail="8000")
        plain = start_blockers.human(record)
        with mock.patch.dict(os.environ, environment(PULSAR_COLOR="always"), clear=True):
            styled = start_blockers.styled_human(record)
        self.assertEqual(ANSI.sub("", styled), plain)
        self.assertTrue(styled.startswith("\x1b[1;31mBLOCKED\x1b[0m port_in_use: "), styled)
        if record.get("fix"):
            self.assertIn(f" Next: \x1b[36m{record['fix']}\x1b[0m", styled)
        with mock.patch.dict(os.environ, environment(), clear=True):
            self.assertEqual(start_blockers.styled_human(record), plain)


if __name__ == "__main__":
    unittest.main()
