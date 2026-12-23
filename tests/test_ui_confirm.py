"""Prompt behavior against the bundled Gum, without operator actions."""
import errno
import fcntl
import json
import os
from pathlib import Path
import platform
import pty
import re
import select
import shlex
import signal
import struct
import subprocess
import tempfile
import termios
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
GUM = ROOT / "third_party/gum/linux-arm64/gum"
# Escape sequences, removed to read a row's text.
ANSI_TEXT = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


class BundledGum(unittest.TestCase):
    def drive(self, script, keys, *, ready, args=(), columns=80, rows=24, then=()):
        """Run SCRIPT on a terminal, send KEYS once READY is drawn; return (exit, output).

        THEN is further (ready, keys) stages, each sent once its READY is drawn
        after the previous send: Gum reads a whole burst of input at once.
        A (rows, columns) pair in place of keys resizes the terminal.
        """
        stages = [(ready, keys), *then]
        self.assertTrue(GUM.is_file() and os.access(GUM, os.X_OK), "bundled Gum is unavailable")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("PULSAR_", "GUM_")) and key not in ("BASH_ENV", "ENV")}
        env.update(REPO_DIR=str(ROOT), GUM_BIN=str(GUM), TERM="xterm-256color",
                   COLUMNS=str(columns), LINES=str(rows), NO_COLOR="1")
        master, slave = pty.openpty()
        process = None
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
            process = subprocess.Popen(
                ["bash", "--noprofile", "--norc", "-c", script, "gum-test", *args],
                cwd=ROOT, env=env, stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True,
            )
            os.close(slave)
            slave = None
            output = b""
            pending = b""
            sent = 0
            since = 0
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if not select.select([master], [], [], .1)[0]:
                    if process.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:  # The child closed its terminal.
                        break
                    raise
                if not chunk:
                    break
                output += chunk
                pending += chunk
                # A PTY has no terminal emulator to answer Gum's background
                # color and cursor queries. Supply only those protocol replies.
                for query, reply in ((b"\x1b]11;?\x1b\\", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
                                     (b"\x1b[6n", b"\x1b[1;1R")):
                    if query in pending:
                        os.write(master, reply)
                        pending = pending.replace(query, b"")
                pending = pending[-64:]
                if sent < len(stages) and stages[sent][0] in output[since:]:
                    keys = stages[sent][1]
                    if isinstance(keys, tuple):
                        # This PTY is not the child's controlling terminal.
                        # Deliver the resize notification to its session too.
                        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", *keys, 0, 0))
                        os.killpg(process.pid, signal.SIGWINCH)
                    else:
                        os.write(master, keys)
                    sent += 1
                    since = len(output)
            text = output.decode(errors="replace")
            missing = stages[sent][0] if sent < len(stages) else None
            self.assertIsNone(missing, f"Gum did not display {missing!r}: {text!r}")
            try:
                code = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.fail(f"Gum did not finish after the test input: {text!r}")
            return code, text
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            if slave is not None:
                os.close(slave)
            os.close(master)


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumConfirmation(BundledGum):
    def confirm(self, keys, default=None, *, primitive="confirm"):
        script = '''
. "$REPO_DIR/scripts/ui.sh"
if confirm "Confirm fixture action?" "$@"; then
  printf '\\nACTION_CONFIRMED\\n'
else
  exit "$?"
fi
'''
        if primitive == "input":
            script = script.replace('confirm "Confirm fixture action?" "$@"', 'prompt_input "Confirm fixture action?"')
        elif primitive == "choose":
            script = script.replace('confirm "Confirm fixture action?" "$@"', 'choose_index "Confirm fixture action?" one two')
        return self.drive(script, keys, ready=b"Confirm fixture action?",
                          args=[] if default is None else [default])

    def assert_confirmation(self, keys, expected, default=None):
        code, output = self.confirm(keys, default)
        self.assertEqual(code, expected, output)
        self.assertEqual("ACTION_CONFIRMED" in output, expected == 0, output)

    def stop_review(self, keys, *, apply=(0,), preview=0, ready=b"machine-0", then=(), machines=()):
        from tests.test_catalog import stop_runner
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = stop_runner(root, apply=apply, preview=preview, machines=machines)
        code, output = self.drive('''
. "$REPO_DIR/scripts/ui.sh"
REPO_DIR="$1"
reviewed_stop stop "$2"
''', keys, ready=ready, args=[str(root), "a" * 64], rows=12, columns=44, then=then)
        return code, output, [json.loads(line) for line in log.read_text().splitlines()]

    def test_the_machine_picker_and_the_stop_question_both_default_to_cancellation(self):
        machines = ("machine-one", "machine-two")
        for key, status in ((b"\r", 1), (b"\x1b", 1), (b"\x03", 130)):
            code, output, calls = self.stop_review(key, machines=machines, ready=b"machine-two")
            self.assertEqual(code, status, output)
            self.assertEqual(calls, [["preview", "stop", "a" * 64]])
        for key, status in ((b"\r", 1), (b"y", 0)):
            code, output, calls = self.stop_review(b"\x1b[A\r", machines=machines, ready=b"machine-two",
                                                   then=[(b"Stop on machine-two?", key)])
            self.assertEqual(code, status, output)
            self.assertEqual(calls[1:], [] if status else [["apply", "0" * 63 + "2", "stop", "a" * 64]])
        code, output, calls = self.stop_review(b"", machines=machines[:1], ready=b"could not be reviewed")
        self.assertEqual(code, 3, output)
        self.assertEqual(calls, [["preview", "stop", "a" * 64]])

    def test_a_changed_stop_requires_a_new_decision_on_the_new_machine(self):
        code, output, calls = self.stop_review(b"y", apply=(3, 0), then=[(b"machine-1", b"\r")])
        self.assertEqual(code, 1, output)
        self.assertEqual(calls, [["preview", "stop", "a" * 64], ["apply", "0" * 64, "stop", "a" * 64],
                                 ["preview", "stop", "a" * 64]])
        code, output, calls = self.stop_review(b"y", apply=(3, 0), then=[(b"machine-1", b"y")])
        self.assertEqual(code, 0, output)
        self.assertEqual(calls[-1], ["apply", "0" * 63 + "1", "stop", "a" * 64])

    def test_an_incomplete_stop_preview_and_interrupts_never_apply(self):
        for keys, status in ((b"\r", 1), (b"\x1b", 1), (b"\x03", 130)):
            with self.subTest(keys=keys):
                code, output, calls = self.stop_review(keys)
                self.assertEqual(code, status, output)
                self.assertEqual(calls, [["preview", "stop", "a" * 64]])
        code, output, calls = self.stop_review(b"", preview=3, ready=b"could not be reviewed")
        self.assertEqual(code, 3, output)
        self.assertEqual(calls, [["preview", "stop", "a" * 64]])
        self.assertNotIn("Stop the service", output)

    def test_a_busy_lifecycle_lock_precedes_any_removal_and_never_retries(self):
        code, output, calls = self.stop_review(b"y", apply=(75,))
        self.assertEqual(code, 3, output)
        self.assertIn("Nothing was stopped.", output)
        self.assertEqual([c[0] for c in calls], ["preview", "apply"])

    def test_a_partial_stop_is_not_retried(self):
        code, output, calls = self.stop_review(b"y", apply=(1,))
        self.assertEqual(code, 2, output)
        self.assertEqual([c[0] for c in calls], ["preview", "apply"])

    def test_enter_declines_by_default(self):
        self.assert_confirmation(b"\r", 1)

    def test_enter_declines_explicit_no_default(self):
        self.assert_confirmation(b"\r", 1, "no")

    def test_enter_accepts_explicit_yes_default(self):
        self.assert_confirmation(b"\r", 0, "yes")

    def test_selecting_yes_overrides_no_default(self):
        self.assert_confirmation(b"\x1b[D\r", 0, "no")

    def test_selecting_no_overrides_yes_default(self):
        self.assert_confirmation(b"\x1b[C\r", 1, "yes")

    @staticmethod
    def marked(row):
        """The text of ROW drawn bold and underlined: the selected answer."""
        found, attributes = "", set()
        for match in re.finditer(r"\x1b\[([0-9;]*)m|([^\x1b]+)", row):
            if match.group(2) is None:
                attributes = set() if match.group(1) in ("", "0") else attributes | set(match.group(1).split(";"))
            elif {"1", "4"} <= attributes:
                found += match.group(2)
        return found.strip()

    def test_without_colour_the_selected_answer_is_marked_and_the_mark_moves(self):
        # Gum alone marks nothing without colour; ui.sh marks it bold and underlined.
        for setting in ("", "unset NO_COLOR; export PULSAR_COLOR=never"):
            for default, first in (("no", "No"), ("yes", "Yes")):
                with self.subTest(setting=setting or "NO_COLOR=1", default=default):
                    script = (f'{setting}\n. "$REPO_DIR/scripts/ui.sh"\nrc=0\n'
                              f'confirm "Proceed with the synthetic test?" {default} || rc=$?\necho "RC=$rc"\n')
                    move = b"\x1b[D" if default == "no" else b"\x1b[C"
                    code, output = self.drive(script, move, ready=b"y yes \xc2\xb7 n no",
                                              then=[(b"\x1b[0m", b"\r")])
                    rows = [row for row in re.split(r"\r\n|\x1b\[\d+A|\n", output) if "Yes" in ANSI_TEXT.sub("", row)
                            or "No" in ANSI_TEXT.sub("", row)]
                    rows = [row for row in rows if "Yes" in ANSI_TEXT.sub("", row) and "No" in ANSI_TEXT.sub("", row)
                            and "←" not in row]
                    self.assertEqual(self.marked(rows[0]), first, rows)
                    self.assertEqual(self.marked(rows[-1]), "Yes" if first == "No" else "No", rows)
                    # No colour reaches the screen; the key hint stays.
                    self.assertNotRegex(output, r"\x1b\[[0-9;]*(3[0-9]|4[0-9]|9[0-7])[0-9;]*m")
                    self.assertIn("←/→ move · enter choose · y yes · n no", ANSI_TEXT.sub("", output))
                    # Enter submits the marked answer: the one moved to.
                    self.assertIn("RC=0" if default == "no" else "RC=1", output)

    def test_without_colour_a_text_prompt_shows_its_example_apart_and_its_cursor(self):
        # Gum alone draws the placeholder like typed text and no cursor without colour.
        example = "/existing/absolute/directory"
        script = ('{setting}\n. "$REPO_DIR/scripts/ui.sh"\nrc=0\n'
                  f'out=$(prompt_input "Existing absolute directory:" "{example}") || rc=$?\n'
                  'printf "\\nRC=%s OUT=[%s]\\n" "$rc" "$out"\n')
        for setting in ("", "unset NO_COLOR; export PULSAR_COLOR=never"):
            for columns in (80, 60):
                for keys, expected in ((b"\r", "RC=1 OUT=[]"), (b"ab\r", "RC=0 OUT=[ab]"), (b"\x1b", "RC=1 OUT=[]")):
                    with self.subTest(setting=setting or "NO_COLOR=1", columns=columns, keys=keys):
                        code, output = self.drive(script.format(setting=setting), keys, ready=b"esc cancel",
                                                  columns=columns)
                        self.assertEqual(code, 0, output)
                        # Enter on an untouched prompt submits nothing: never the example.
                        self.assertIn(expected, output)
                        first = views(output, 24, columns)[0]
                        field = next(row for row in first if row.startswith(">"))
                        self.assertEqual(field, ">", first)  # the example is not in the field
                        self.assertIn(f"Example: {example}", first)
                        self.assertIn("enter submit · esc cancel", first)
                        # Typing goes where the reverse-video cursor block is.
                        self.assertRegex(output, r"> \x1b\[7m \x1b\[0m")
                        self.assertNotRegex(output, r"\x1b\[[0-9;]*(3[0-9]|4[0-9]|9[0-7])[0-9;]*m")
                        self.assertNotIn("not submitted", views(output, 24, columns)[-1])

    def test_a_short_window_drops_the_hint_before_the_scope_or_the_safe_answer(self):
        script = '. "$REPO_DIR/scripts/ui.sh"\nconfirm "$1" no'
        lines = ["Remove fixture/model from spark-2?", *["More detail"] * 6, "Keep originals and backup."]
        for color in (False, True):
            with self.subTest(color=color):
                setting = "unset NO_COLOR; export PULSAR_COLOR=always\n" if color else ""
                code, output = self.drive(setting + script, b"\r", ready=b"Yes", args=["\n".join(lines)],
                                          rows=12, columns=80)
                self.assertEqual(code, 1, output)
                screen = "\n".join(views(output, 12, 80)[0])
                for text in (lines[0], lines[-1], "Yes", "No"):
                    self.assertIn(text, screen)
                self.assertNotIn("y yes", screen)
                # Removing the top and bottom padding buys another two rows.
                full = [*lines, "Retain copies on spark-3.", "Recreate removed copies before Start."]
                code, output = self.drive(setting + script, b"\r", ready=b"Yes", args=["\n".join(full)], rows=12)
                self.assertEqual(code, 1, output)
                screen = "\n".join(views(output, 12, 80)[0])
                for text in (full[0], full[-1], "Yes", "No"):
                    self.assertIn(text, screen)
                code, output = self.drive(setting + script, b"", ready=b"Approval unavailable",
                                          args=["\n".join(full + ["One more consequence."])], rows=12)
                self.assertEqual(code, 1, output)
                self.assertNotIn("Yes", output)

    def test_a_question_with_a_terminal_control_cannot_approve_or_rewrite_the_screen(self):
        script = '. "$REPO_DIR/scripts/ui.sh"\nconfirm "$1" no'
        code, output = self.drive(script, b"", ready=b"Approval unavailable", args=["Erase \x1b[2J this?"])
        self.assertEqual(code, 1, output)
        self.assertNotIn("\x1b[2J", output)
        self.assertNotIn("Yes", output)

    def test_a_terminal_without_a_size_cannot_approve_a_decision(self):
        script = '. "$REPO_DIR/scripts/ui.sh"\nconfirm "Delete the fixture?" no'
        code, output = self.drive(script, b"", ready=b"Approval unavailable", columns=0, rows=0)
        self.assertEqual(code, 1, output)
        self.assertNotIn("Yes", output)

    def test_a_long_identifier_keeps_its_ending_and_a_resize_clears_yes(self):
        script = '. "$REPO_DIR/scripts/ui.sh"\nbefore=$(stty -g)\nrc=0\nconfirm "$1" no || rc=$?\n' \
                 'test "$before" = "$(stty -g)" || exit 2\nexit "$rc"'
        question = "Stop org/" + "a" * 48 + "-two on spark-3?"
        # Moving left unmarks No. Enter only after the redraw unmarks Yes.
        code, output = self.drive(script, b"\x1b[D", ready=b"y yes",
                                  args=[question], then=[(b" No ", (24, 32)), (b"    Yes ", b"\r")])
        self.assertEqual(code, 1, output)
        screen = " ".join("\n".join(views(output.rsplit("\x1b[?25l", 1)[-1], 24, 32)[0]).split())
        self.assertIn("-two on spark-3?", screen)

    def test_answer_shortcuts_override_default(self):
        for keys, expected, default in ((b"y", 0, "no"), (b"n", 1, "yes")):
            with self.subTest(keys=keys):
                self.assert_confirmation(keys, expected, default)

    def test_escape_does_not_accept_yes_default(self):
        self.assert_confirmation(b"\x1b", 1, "yes")

    def test_ctrl_c_preserves_interrupt_status(self):
        self.assert_confirmation(b"\x03", 130)

    def test_input_and_selection_preserve_escape_and_ctrl_c(self):
        for primitive in ("input", "choose"):
            for keys, expected in ((b"\x1b", 1), (b"\x03", 130)):
                with self.subTest(primitive=primitive, keys=keys):
                    code, output = self.confirm(keys, primitive=primitive)
                    self.assertEqual(code, expected, output)
                    self.assertNotIn("ACTION_CONFIRMED", output)

    def test_editable_field_preserves_prior_text_and_distinguishes_empty_from_escape(self):
        script = ('{setting}\n. "$REPO_DIR/scripts/ui.sh"\nrc=0\n'
                  'out=$(PULSAR_INPUT_ESC=back prompt_input "Revision" "main" "$START") || rc=$?\n'
                  'printf "\\nRC=%s OUT=[%s]\\n" "$rc" "$out"\n')
        for setting in ("", "unset NO_COLOR; export PULSAR_COLOR=always"):
            for start, keys, expected in (("stable", b"\r", "RC=0 OUT=[stable]"),
                                          ("", b"\r", "RC=0 OUT=[]"),
                                          ("stable", b"\x1b", "RC=1 OUT=[]"),
                                          ("stable", b"\x03", "RC=130 OUT=[]")):
                with self.subTest(setting=setting, start=start, keys=keys):
                    code, output = self.drive(script.format(setting=f"{setting}\nSTART={start}"), keys,
                                              ready=b"esc back", columns=32)
                    self.assertEqual(code, 0, output)
                    self.assertIn(expected, output)

    def test_input_keeps_the_submitted_value(self):
        code, output = self.confirm(b"fixture-value\r", primitive="input")
        self.assertEqual(code, 0, output)
        self.assertIn("fixture-value", output)
        self.assertIn("ACTION_CONFIRMED", output)



@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumMenu(BundledGum):
    """Every option on one page, whole labels, and selection by position."""
    SCRIPT = '''
. "$REPO_DIR/scripts/ui.sh"
if index=$(choose_index "Pick fixture option" "$@"); then printf '\\nPICKED=%s\\n' "$index"; else exit "$?"; fi
'''

    def choose(self, options, keys, *, ready="Pick fixture option", default=None, **terminal):
        script = self.SCRIPT if default is None else f"export PULSAR_CHOOSE_DEFAULT={default}" + self.SCRIPT
        return self.drive(script, keys, ready=ready.encode(), args=options, **terminal)

    def test_thirteen_options_fit_one_page_at_80_by_24(self):
        options = [f"Fixture option {number:02d}" for number in range(1, 14)]
        code, output = self.choose(options, b"\x1b", ready=options[-1])
        self.assertEqual(code, 1, output)
        for option in options:
            self.assertIn(option, output)
        self.assertNotIn("\u2022\u2022", output)  # Gum's page dots
        self.assertNotIn("1\tFixture", output)

    def test_labels_use_the_whole_row_after_the_cursor(self):
        for columns in (60, 80, 120):
            with self.subTest(columns=columns):
                label = f"W{columns}-".ljust(columns - 3, "x") + "Z"
                code, output = self.choose([label, "Back"], b"\x1b", ready=label, columns=columns)
                self.assertEqual(code, 1, output)

    def test_narrow_actions_remain_distinct_and_selectable_in_one_move(self):
        options = ["Download a model without a recipe…", "Register existing model files…", "Back"]
        code, output = self.choose(options, b"\x1b[B\r", columns=32)
        self.assertEqual(code, 0, output)
        first = " ".join("\n".join(views(output, 24, 32)[0]).split())
        self.assertIn("> Download a model without a recipe… Register existing model files… Back", first)
        self.assertIn("PICKED=1", output)

    def test_wrapping_a_plain_label_does_not_enable_colour_on_the_others(self):
        options = ["Download a model without a recipe…", "\x1b[35mKeep me plain\x1b[0m", "Back"]
        code, output = self.choose(options, b"\x1b[B\r", columns=32)
        self.assertEqual(code, 0, output)
        self.assertNotIn("\x1b[35m", output)
        self.assertIn("Keep me plain", output)
        self.assertIn("PICKED=1", output)

    def test_long_shared_prefixes_and_repeated_labels_keep_distinct_endings(self):
        first = "org/" + "a" * 40 + "-one"
        second = "org/" + "a" * 40 + "-two"
        options = [first, second, second, "Back"]
        for default, suffix in enumerate(("-one", "-two", "-two (2)")):
            with self.subTest(default=default):
                code, output = self.choose(options, b"\r", columns=32, default=default)
                self.assertEqual(code, 0, output)
                screen = views(output, 24, 32)[-2]
                endings = [line.strip() for line in screen if line.strip().endswith(("-one", "-two", "-two (2)"))]
                self.assertEqual(len(endings), 3, screen)
                self.assertTrue(endings[default].endswith(suffix), screen)
                self.assertIn(f"PICKED={default}", output)

    def test_a_choice_taller_than_a_page_keeps_its_action_and_distinguishing_end(self):
        prefix = "Remove " + "a" * 550
        options = [prefix + "-one", prefix + "-two", "Back"]
        for index, ending in enumerate(("-one", "-two")):
            with self.subTest(index=index):
                code, output = self.choose(options, b"\r", columns=80, rows=12, default=index)
                self.assertEqual(code, 0, output)
                screen = views(output, 12, 80)[-2]
                self.assertIn("Pick fixture option", screen)
                self.assertIn("> Remove", screen)
                self.assertIn("  …", screen)
                self.assertTrue(any(row.endswith(ending) for row in screen), screen)
                self.assertIn(f"PICKED={index}", output)

    def test_the_key_hint_names_esc(self):
        code, output = self.choose(["one", "two"], b"\x1b", ready="esc back")
        self.assertEqual(code, 1, output)
        self.assertIn("↑/↓ move · enter choose · esc back", output)
        self.assertNotIn("enter submit", output)

    def test_default_label_with_a_comma_is_selected(self):
        code, output = self.choose(["C", "A, B", "A"], b"\r", default=1)
        self.assertEqual(code, 0, output)
        self.assertIn("PICKED=1", output)

    def test_wrapped_machine_default_is_selected_on_enter(self):
        options = ["spark-1 · occupied\n  available", "spark-2 · idle\n  recommended", "Back"]
        code, output = self.choose(options, b"\r", ready="recommended", default=1, columns=44)
        self.assertEqual(code, 0, output)
        self.assertIn("PICKED=1", output)

    def test_repeated_labels_stay_distinct_and_selectable(self):
        code, output = self.choose(["Same", "Same", "Other"], b"\x1b[B\r", ready="Other")
        self.assertEqual(code, 0, output)
        self.assertIn("Same (2)", output)
        self.assertIn("PICKED=1", output)


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumLongTitle(BundledGum):
    """Gum cuts a header line wider than the terminal at its edge; choose_index
    wraps a long title between words so all of it shows above the hint."""
    MODEL = "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-FP8"
    TITLE = f"Which two neighbouring machines should serve {MODEL}?"
    SCRIPT = '''
. "$REPO_DIR/scripts/ui.sh"
if index=$(choose_index "$TITLE" "$@"); then printf '\\nPICKED=%s\\n' "$index"; else exit "$?"; fi
'''

    def choose(self, options, keys, *, columns, rows=24, then=(), title=None):
        script = f"export TITLE={shlex.quote(title or self.TITLE)}\n" + self.SCRIPT
        return self.drive(script, keys, ready=b"esc back", args=options, columns=columns, rows=rows, then=then)

    def title_rows(self, screen):
        """The screen's rows from the title down to the hint, joined."""
        start = next(index for index, line in enumerate(screen) if line.startswith("Which two"))
        end = next(index for index, line in enumerate(screen) if line.startswith("↑/↓ move"))
        return screen[start:end], screen[end]

    def test_only_deep_paths_offer_home_and_keep_the_selected_model(self):
        for path, result in (("", 0), ("Home › Models › Browse catalog", 0),
                             (f"Home › Models › Browse catalog › {self.MODEL}", 90),
                             (f"Home › Models › Browse catalog › {self.MODEL} › Compare catalog specs", 90)):
            with self.subTest(path=path):
                script = (f'export TITLE=Catalog _UI_MENU_PATH={shlex.quote(path)} _UI_KEEP_PARENT=1\n'
                          + self.SCRIPT)
                code, output = self.drive(script, b"\x1b[A\r", ready=b"esc back",
                                          args=("Show details", "Back"), columns=32)
                self.assertEqual(code, result, output)
                first = views(output, 24, 32)[0]
                if result == 90:
                    self.assertIn("  Home", first)
                    self.assertIn(self.MODEL, "".join(line.strip() for line in first))
                    self.assertNotIn("PICKED=", output)
                else:
                    self.assertNotIn("  Home", first)
                    self.assertIn("PICKED=1", output)

    def test_raw_gum_cuts_a_header_wider_than_the_terminal(self):
        # The cause, with Gum alone: the header's end is lost at the terminal's edge.
        script = f'printf "One\\nTwo\\n" | "$GUM_BIN" choose --header {shlex.quote(self.TITLE)}\n'
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.drive(script, b"\x1b", ready=b"Two", columns=columns)
                screen = views(output, 24, columns)[-2]
                header = next(line for line in screen if line.startswith("Which two"))
                self.assertEqual(len(header), columns)
                self.assertNotIn(self.MODEL + "?", "\n".join(screen))

    def test_the_title_wraps_between_words_and_shows_whole(self):
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.choose(["One", "Two", "Back"], b"\x1b", columns=columns)
                self.assertEqual(code, 1, output)
                screen = views(output, 24, columns)[-2]
                title, hint = self.title_rows(screen)
                self.assertEqual(" ".join(title), self.TITLE)
                self.assertTrue(all(len(line) <= columns for line in title), title)
                # The model name is not split: it is whole on one row.
                self.assertIn(self.MODEL + "?", title)
                self.assertEqual(hint, "↑/↓ move · enter choose · esc back")
                self.assertEqual(screen[screen.index(hint) + 1], "> One")

    def test_a_word_wider_than_the_terminal_gets_its_own_row_which_gum_cuts(self):
        # Not split: Gum cuts that one row at the edge, as it did; the words around it stay whole.
        word = "x" * 70
        code, output = self.choose(["One", "Back"], b"\x1b", columns=60, title=f"Pick {word} now")
        self.assertEqual(code, 1, output)
        screen = views(output, 24, 60)[-2]
        start = screen.index("Pick")
        self.assertEqual(screen[start:start + 4], ["Pick", word[:60], "now", "↑/↓ move · enter choose · esc back"])

    def test_a_long_question_and_input_header_show_whole(self):
        # Gum cuts these too; confirm draws its prompt one column in.
        text = f"Purge {self.MODEL}: delete 2 prepared copies on two nodes?"
        for name, call, ready in (("confirm", "confirm", b"y yes"), ("input", "prompt_input", b"here")):
            for columns in (80, 60):
                with self.subTest(prompt=name, columns=columns):
                    script = (f'. "$REPO_DIR/scripts/ui.sh"\nrc=0\n{call} {shlex.quote(text)} '
                              f'{"no" if call == "confirm" else "here"} || rc=$?\necho "RC=$rc"\n')
                    code, output = self.drive(script, b"\x1b", ready=ready, columns=columns)
                    self.assertIn("RC=1", output)
                    screen = views(output, 24, columns)[-2]
                    rows = [line.strip() for line in screen if line.strip()]
                    start = next(index for index, line in enumerate(rows) if line.startswith("Purge"))
                    shown = []
                    for line in rows[start:]:
                        shown.append(line)
                        if line.endswith("?"):
                            break
                    self.assertEqual(" ".join(shown), text)
                    self.assertTrue(all(len(line) <= columns for line in screen), screen)

    def test_a_long_list_under_a_wrapped_title_still_fits_and_scrolls(self):
        options = [f"Fixture option {number:02d}" for number in range(1, 31)]
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.choose(options, b"\x1b[A", columns=columns,
                                           then=[(b"Fixture option 30", b"\x1b")])
                self.assertEqual(code, 1, output)
                first, last = views(output, 24, columns)[0], views(output, 24, columns)[-2]
                for screen in (first, last):
                    title, hint = self.title_rows(screen)
                    self.assertEqual(" ".join(title), self.TITLE)
                    self.assertTrue(any(line.startswith("> ") for line in screen), screen)
                self.assertIn("> Fixture option 01", first)
                self.assertIn("> Fixture option 30", last)

    def test_cards_under_a_wrapped_title_keep_the_title_on_screen(self):
        options = [f"  fixture/model-{number:02d}\n    spec-{number:02d} · 3 nodes\n" for number in range(1, 13)]
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.choose(options + ["Back"], b"\x1b[B" * 5, columns=columns,
                                           then=[(b"> fixture/model-06", b"\x1b")])
                self.assertEqual(code, 1, output)
                shots = views(output, 24, columns)
                for screen in (shots[0], shots[-2]):
                    title, hint = self.title_rows(screen)
                    self.assertEqual(" ".join(title), self.TITLE)
                    self.assertTrue(any(line.startswith("> ") for line in screen), screen)


ESCAPE = re.compile(r"\x1b\[([?0-9;]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[^\[\]]")
# How scripts/ui.sh erases the line Gum prints after Esc.
ESC_LINE_ERASE = "\x1b[1A\r\x1b[2K"


def views(output, rows, columns):
    """What a ROWS by COLUMNS terminal shows as Gum draws OUTPUT: the screen
    when each view after the first starts, then the final screen. Enough of a
    terminal for Gum's inline renderer, which redraws in place after moving
    the cursor up to its view's first line; a line feed on the last row
    scrolls. Styles are dropped. The last view before Gum exits is [-2].
    The move up with which Pulsar erases the line Gum prints after Esc
    (scripts/ui.sh _ui_gum_esc_line) starts no view."""
    screen = [[" "] * columns for _ in range(rows)]
    row = column = 0
    shots = []

    def feed():
        nonlocal row
        if row == rows - 1:
            screen.pop(0)
            screen.append([" "] * columns)
        else:
            row += 1

    position = 0
    while position < len(output):
        match = ESCAPE.match(output, position)
        if match:
            position = match.end()
            params, final = match.group(1) or "", match.group(2)
            count = int(params) if params.isdigit() else 1
            if final == "A":
                if not output.startswith(ESC_LINE_ERASE, match.start()) \
                        or not output[:match.start()].endswith(("nothing selected\r\n", "not submitted\r\n")):
                    shots.append(["".join(line).rstrip() for line in screen])
                row = max(0, row - count)
            elif final == "B":
                row = min(rows - 1, row + count)
            elif final == "C":
                column = min(columns - 1, column + count)
            elif final == "D":
                column = max(0, column - count)
            elif final == "K":
                start, end = {"": (column, columns), "0": (column, columns), "1": (0, column + 1),
                              "2": (0, columns)}.get(params, (0, 0))
                screen[row][start:end] = [" "] * (end - start)
            elif final == "J" and params in ("", "0"):
                screen[row][column:] = [" "] * (columns - column)
                for line in screen[row + 1:]:
                    line[:] = [" "] * columns
            continue
        char = output[position]
        position += 1
        if char == "\r":
            column = 0
        elif char == "\n":
            feed()
        elif char >= " ":
            if column >= columns:
                column = 0
                feed()
            screen[row][column] = char
            column += 1
    shots.append(["".join(line).rstrip() for line in screen])
    return shots


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumCards(BundledGum):
    """Options of several lines, such as the catalog list's specs under their
    model's name: one cursor stop each, at the columns they were given."""
    SCRIPT = BundledGumMenu.SCRIPT
    HINT = "↑/↓ move · enter choose · esc back"
    CARDS = ["  \x1b[1mfixture/model\x1b[0m\n    aaaaaaaaaaaa · 3 nodes", "    bbbbbbbbbbbb · 1 node\n", "Back"]

    def choose(self, options, keys, *, ready, then=(), **terminal):
        return self.drive(self.SCRIPT, keys, ready=ready.encode(), args=options, then=then, **terminal)

    def test_down_moves_one_card_and_enter_returns_it(self):
        code, output = self.choose(self.CARDS, b"\x1b[B\r", ready="bbbbbbbbbbbb")
        self.assertEqual(code, 0, output)
        self.assertIn("PICKED=1", output)

    def test_card_lines_keep_their_columns_and_bold(self):
        code, output = self.choose(self.CARDS, b"\x1b", ready="bbbbbbbbbbbb")
        self.assertEqual(code, 1, output)
        screen = views(output, 24, 80)[-2]
        self.assertEqual(screen[:7], ["", "Pick fixture option", self.HINT, "> fixture/model",
                                      "    aaaaaaaaaaaa · 3 nodes",
                                      # The next card's first line, in the column of the line above.
                                      "    bbbbbbbbbbbb · 1 node", ""])
        self.assertEqual(screen[7], "  Back")
        # Gum keeps the model name's bold, also under NO_COLOR (drive sets it).
        self.assertRegex(output, r"\x1b\[1m[^\x1b]*fixture/model")

    def test_three_line_cards_page_with_the_title_on_screen(self):
        # With its wrapped part, the first card makes a page of six 19 lines,
        # one more than fits under the title on 24 rows when the list pages.
        options = ["  fixture/model-01\n    spec-01 · 3 nodes\n      partly running on 2 nodes (modified recipe)\n"]
        options += [f"  fixture/model-{number:02d}\n    spec-{number:02d} · 3 nodes\n" for number in range(2, 13)]
        code, output = self.choose(options + ["Back"], b"\x1b[B" * 5, ready="spec-01",
                                   then=[(b"> fixture/model-06", b"\x1b")])
        self.assertEqual(code, 1, output)
        shots = views(output, 24, 80)
        first, second = shots[0], shots[-2]
        for screen in (first, second):
            with self.subTest(screen="\n".join(screen)):
                self.assertEqual(screen[:3], ["", "Pick fixture option", self.HINT])
                self.assertTrue(any(line.strip().startswith("••") for line in screen))
        self.assertIn("> fixture/model-01", first)
        self.assertIn("  fixture/model-05", first)
        self.assertNotIn("  fixture/model-06", first)
        self.assertEqual(second[3], "> fixture/model-06")

    def test_the_next_page_starts_with_a_model_name(self):
        # Two pages of five would fit 24 rows, but page 2 would start with the
        # second spec of fixture/model-05, away from its model's name; three
        # pages of four keep the model together.
        options = ["  fixture/model-01\n    spec-01 · 3 nodes\n      partly running on 2 nodes (modified recipe)\n      candidate\n"]
        options += [f"  fixture/model-{number:02d}\n    spec-{number:02d} · 3 nodes\n" for number in range(2, 5)]
        options += ["  fixture/model-05\n    spec-05a · 3 nodes",
                    "    spec-05b · 1 node\n      partly running on 2 nodes (modified recipe)\n"]
        options += [f"  fixture/model-{number:02d}\n    spec-{number:02d} · 3 nodes\n" for number in range(6, 9)]
        code, output = self.choose(options + ["Back"], b"\x1b[B" * 4, ready="spec-01",
                                   then=[(b"> fixture/model-05", b"\x1b")])
        self.assertEqual(code, 1, output)
        shots = views(output, 24, 80)
        self.assertNotIn("  fixture/model-05", shots[0])
        self.assertEqual(shots[-2][:8], ["", "Pick fixture option", self.HINT, "> fixture/model-05",
                                         "    spec-05a · 3 nodes", "    spec-05b · 1 node",
                                         "      partly running on 2 nodes (modified recipe)", ""])


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumOutput(BundledGum):
    """Long read-only output opens in the pager; an outcome waits for Continue."""
    PAGE = '''
. "$REPO_DIR/scripts/ui.sh"
rc=0
page_output "" bash -c 'for i in $(seq 1 "$1"); do echo "fixture line $i"; done; exit "$2"' _ "$@" || rc=$?
printf '\\nPAGED=%s IN_PLACE=%s\\n' "$rc" "$PAGE_OUTPUT_IN_PLACE"
exit "$rc"
'''
    CONTINUE = '''
. "$REPO_DIR/scripts/ui.sh"
rc=0
wait_continue "Fixture outcome above" || rc=$?
printf '\\nCONTINUED=%s\\n' "$rc"
exit "$rc"
'''

    def page(self, lines, keys, status=0):
        return self.drive(self.PAGE, keys, ready=b"fixture line 1", args=[str(lines), str(status)])

    def test_long_output_opens_the_pager_until_q_or_esc(self):
        for keys in (b"q", b"\x1b"):
            with self.subTest(keys=keys):
                code, output = self.page(40, keys, status=3)
                self.assertEqual(code, 3, output)
                # The pager closed and took the output with it.
                self.assertIn("PAGED=3 IN_PLACE=0", output)
                self.assertIn("esc quit", output)
                self.assertIn("\x1b[?1049h", output)  # the pager's own screen

    def test_ctrl_c_in_the_pager_returns_130(self):
        code, output = self.page(40, b"\x03")
        self.assertEqual(code, 130, output)
        self.assertIn("PAGED=130", output)

    def test_a_page_keeps_terminal_styles_unless_they_are_off(self):
        # The capture is shown on this terminal: PULSAR_COLOR=always, unless
        # never; NO_COLOR (set by drive) still reaches the command.
        script = '''
{setting}
. "$REPO_DIR/scripts/ui.sh"
page_output "" bash -c 'for i in $(seq 1 12); do echo "color=${{PULSAR_COLOR-unset}} no_color=${{NO_COLOR-unset}} line $i"; done'
'''
        for setting, expected in (("", "color=always no_color=1"), ("export PULSAR_COLOR=never", "color=never no_color=1")):
            with self.subTest(setting=setting):
                code, output = self.drive(script.format(setting=setting), b"q", ready=b"line 1")
                self.assertEqual(code, 0, output)
                self.assertIn(expected, output)

    def test_a_menu_keeps_styles_for_output_it_captures(self):
        # On a terminal, menus style captured output unless styles are off; NO_COLOR still applies.
        script = '{setting}\n. "$REPO_DIR/scripts/ui.sh"\nui_keep_styles\necho "KEPT=${{PULSAR_COLOR-unset}} ${{NO_COLOR-unset}}"\n'
        for setting, expected in (("", "KEPT=always 1"), ("export PULSAR_COLOR=never", "KEPT=never 1"),
                                  ("export PULSAR_COLOR=off", "KEPT=off 1")):
            with self.subTest(setting=setting):
                code, output = self.drive(script.format(setting=setting), b"", ready=b"KEPT=")
                self.assertEqual(code, 0, output)
                self.assertIn(expected, output)
        # Off a terminal nothing changes.
        clean = {key: value for key, value in os.environ.items() if key != "PULSAR_COLOR"}
        piped = subprocess.run(["bash", "-c", script.format(setting="")], env={**clean, "REPO_DIR": str(ROOT)},
                               stdout=subprocess.PIPE, text=True, timeout=30)
        self.assertNotIn("KEPT=always", piped.stdout)

    def test_a_help_page_is_styled_in_the_pager(self):
        script = 'unset NO_COLOR\n. "$REPO_DIR/scripts/ui.sh"\npage_output "" "$REPO_DIR/pulsar" help terms\n'
        code, output = self.drive(script, b"q", ready=b"What the words mean")
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[?1049h", output)
        self.assertIn("\x1b[1;94mWhat the words mean\x1b[0m", output)
        self.assertIn("\x1b[1;94mspec\x1b[0m", output)

    def test_the_labels_page_is_styled_in_the_pager_at_44_columns(self):
        script = 'unset NO_COLOR\n. "$REPO_DIR/scripts/ui.sh"\npage_output "" "$REPO_DIR/pulsar" help labels\n'
        code, output = self.drive(script, b"q", ready=b"What the labels mean", columns=44)
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[?1049h", output)
        self.assertIn("\x1b[1;94mWhat the labels mean\x1b[0m", output)
        self.assertIn("\x1b[1;94mFiles\x1b[0m", output)

    def test_model_file_inventory_page_renders_the_executable_command_at_44_columns(self):
        fixture = Path(self.enterContext(tempfile.TemporaryDirectory())) / "files.json"
        fixture.write_text(json.dumps({
            "schema_version": 1, "kind": "pulsar-model-file-inventory",
            "observed_at": "2026-09-05T00:00:00Z", "snapshots": [], "issues": [],
            "nodes": [{"node_id": "fixture-node", "hostname": "fixture-node", "observed_at": None,
                       "status": "unknown", "error": "fixture node unavailable", "scopes": [],
                       "disks": [], "issues": [], "unidentified": [], "container_error": ""}],
        }))
        # The page as the menu shows it, with the storage budget under the nodes.
        budget = fixture.with_name("budget.json")
        budget.write_text(json.dumps({"schema_version": 1, "ok": True, "result": {
            "kind": "pulsar-storage-budget", "nodes": [{
                "node_id": "fixture-node", "available": 300 * 1024**3, "used": 50 * 1024**3,
                "total": 1000 * 1024**3, "reserve": 100 * 1024**3, "limit": 200 * 1024**3,
                "path": "/fixture/views"}]}}))
        script = ('. "$REPO_DIR/scripts/ui.sh"\n'
                  'page_output "" python3 -m model_library.file_inventory render --file "$1" --menu --budget "$2"\n')
        code, output = self.drive(script, b"q", ready=b"Model files and disk space",
                                  args=[str(fixture), str(budget)], columns=44)
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[?1049h", output)
        self.assertIn("esc quit", output)
        self.assertIn("Storage budget", output)

    def test_short_output_prints_without_the_pager(self):
        code, output = self.page(3, b"")
        self.assertEqual(code, 0, output)
        self.assertIn("fixture line 3", output)
        self.assertIn("PAGED=0 IN_PLACE=1", output)  # it stays on screen
        self.assertNotIn("esc quit", output)
        self.assertNotIn("\x1b[?1049h", output)

    def test_spin_hands_its_standard_input_to_the_command(self):
        # Why the menus' preview loops read their list on descriptor 3 and give
        # each preview /dev/null: Gum's spinner passes its stdin to the command,
        # so one that reads it (ssh to a remote node does) takes the rest of the
        # list. Gum itself reads none of it.
        script = ('. "$REPO_DIR/scripts/ui.sh"\n'
                  'printf "one\\ntwo\\n" | { spin "Fixture" bash -c "cat >/dev/null"; echo "LEFT=$(cat | tr -d "\\n")"; }\n'
                  'printf "one\\ntwo\\n" | { spin "Fixture" sleep 0.2; echo "KEPT=$(cat | tr -d "\\n")"; }\n'
                  'echo END\n')
        code, output = self.drive(script, b"", ready=b"END")
        self.assertEqual(code, 0, output)
        self.assertIn("LEFT=\r\n", output)
        self.assertIn("KEPT=onetwo", output)

    def test_continue_returns_on_enter_or_esc_and_keeps_ctrl_c(self):
        for keys, expected in ((b"\r", 0), (b"\x1b", 0), (b"\x03", 130)):
            with self.subTest(keys=keys):
                code, output = self.drive(self.CONTINUE, keys, ready=b"Fixture outcome above")
                self.assertEqual(code, expected, output)
                self.assertIn(f"CONTINUED={expected}", output)
                self.assertIn("Continue", output)


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumEscape(BundledGum):
    """Esc leaves no line of Gum's own on screen: Gum 0.17 prints "nothing selected"
    (choose) or "not submitted" (input) on stderr after it clears its menu."""
    PROMPTS = {
        "choose": ('choose_index "Pick" "One" "Two"', b"Two", "nothing selected"),
        "input": ('prompt_input "Name" "here"', b"Name", "not submitted"),
    }

    def run_prompt(self, prompt, keys, *, columns=80, before=""):
        call, ready, _ = self.PROMPTS[prompt]
        script = (f'{before}. "$REPO_DIR/scripts/ui.sh"\nprintf "line above the menu\\n"\nrc=0\n'
                  f'out=$({call}) || rc=$?\nprintf "AFTER rc=%s out=%s\\n" "$rc" "$out"\n')
        code, output = self.drive(script, keys, ready=ready, columns=columns)
        return code, output, views(output, 24, columns)[-1]

    def test_esc_leaves_no_gum_line_and_the_line_above_stays(self):
        for prompt, (_, _, message) in self.PROMPTS.items():
            for columns in (80, 60):
                with self.subTest(prompt=prompt, columns=columns):
                    code, output, lines = self.run_prompt(prompt, b"\x1b", columns=columns)
                    self.assertEqual(code, 0, output)
                    # Gum printed its line, and the screen no longer shows it.
                    self.assertIn(message, output)
                    self.assertNotIn(message, "\n".join(lines))
                    above = lines.index("line above the menu")
                    self.assertEqual(lines[above + 1], "AFTER rc=1 out=", lines)

    def test_ctrl_c_and_enter_are_unchanged(self):
        for prompt, keys, expected in (("choose", b"\x03", "AFTER rc=130 out="), ("choose", b"\r", "AFTER rc=0 out=0"),
                                       ("input", b"\x03", "AFTER rc=130 out="),
                                       ("input", b"abc\r", "AFTER rc=0 out=abc")):
            for columns in (80, 60):
                with self.subTest(prompt=prompt, keys=keys, columns=columns):
                    code, output, lines = self.run_prompt(prompt, keys, columns=columns)
                    self.assertEqual(code, 0, output)
                    self.assertNotIn(ESC_LINE_ERASE, output)
                    self.assertIn("line above the menu", lines)
                    self.assertIn(expected, lines)

    def gum_double(self, body):
        """A Gum double: --version says VERSION; anything else runs BODY."""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "gum"
        path.write_text(f'#!/usr/bin/env bash\nif [ "$1" = --version ]; then echo "gum version $VERSION"; '
                        f'exit 0; fi\n{body}\n')
        path.chmod(0o755)
        return path

    def test_only_a_gum_release_known_to_print_the_line_has_it_erased(self):
        # The bundled Gum behind a later version number: its line is left as it is.
        later = self.gum_double(f'exec "{GUM}" "$@"')
        code, output, lines = self.run_prompt("choose", b"\x1b", before=f"export GUM_BIN={later} VERSION=v0.18.0\n")
        self.assertEqual(code, 0, output)
        self.assertNotIn(ESC_LINE_ERASE, output)
        self.assertIn("nothing selected", lines)

    def test_real_gum_errors_and_output_off_a_terminal_are_kept(self):
        # Another error on a terminal: its line stays and nothing is erased.
        failing = self.gum_double('cat >/dev/null; echo "gum: error: unknown flag --bogus" >&2; exit 80')
        script = (f'export GUM_BIN={failing} VERSION=v0.17.0\n. "$REPO_DIR/scripts/ui.sh"\nprintf "line above\\n"\n'
                  'rc=0; choose_index "Pick" "One" "Two" || rc=$?; printf "AFTER rc=%s\\n" "$rc"\n')
        code, output = self.drive(script, b"", ready=b"AFTER rc=")
        lines = views(output, 24, 80)[-1]
        self.assertNotIn(ESC_LINE_ERASE, output)
        self.assertEqual(lines[lines.index("line above") + 1:][:2], ["gum: error: unknown flag --bogus", "AFTER rc=1"])
        # Off a terminal the line Gum printed is kept byte for byte.
        escaped = self.gum_double('cat >/dev/null; echo "nothing selected" >&2; exit 1')
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "stderr"
        with log.open("w") as stderr:
            result = subprocess.run(["bash", "-c", '. "$REPO_DIR/scripts/ui.sh"; choose_index "Pick" "One" "Two"'],
                                    env={**os.environ, "REPO_DIR": str(ROOT), "GUM_BIN": str(escaped),
                                         "VERSION": "v0.17.0", "PULSAR_FORCE_GUM": "1", "TERM": "xterm-256color"},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(log.read_text(), "nothing selected\n")


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumReview(BundledGum):
    """A storage question: No first, Yes only when chosen, and the full preview on request."""
    SCRIPT = '''
. "$REPO_DIR/scripts/ui.sh"
rc=0
confirm_or_review "Purge fixture/model: delete 1 prepared copy?" "Purge prepared copies" \\
  bash -c 'echo PREVIEW_RAN >>"$1"; for i in $(seq 1 40); do echo "full preview line $i"; done' _ "$PREVIEW_LOG" || rc=$?
printf '\\nREVIEWED=%s\\n' "$rc"
exit "$rc"
'''

    def review(self, keys, then=()):
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "preview.log"
        code, output = self.drive(f"export PREVIEW_LOG={log}" + self.SCRIPT, keys, ready=b"No, change nothing",
                                  then=then)
        return code, output, log.read_text().count("PREVIEW_RAN") if log.exists() else 0

    def test_the_question_prints_above_choices_with_no_selected_first(self):
        code, output, previews = self.review(b"\r")
        self.assertEqual((code, previews), (1, 0), output)
        self.assertIn("REVIEWED=1", output)
        self.assertLess(output.index("Purge fixture/model: delete 1 prepared copy?"), output.index("Yes, purge prepared copies"))
        for option in ("Yes, purge prepared copies", "Show full preview", "No, change nothing"):
            self.assertIn(option, output)

    def test_escape_declines_and_ctrl_c_keeps_130(self):
        for keys, expected in ((b"\x1b", 1), (b"\x03", 130)):
            with self.subTest(keys=keys):
                code, output, previews = self.review(keys)
                self.assertEqual((code, previews), (expected, 0), output)
                self.assertIn(f"REVIEWED={expected}", output)

    def test_only_choosing_yes_confirms(self):
        code, output, previews = self.review(b"\x1b[A\x1b[A\r")
        self.assertEqual((code, previews), (0, 0), output)
        self.assertIn("REVIEWED=0", output)

    def test_catalog_from_home_keeps_no_selected_after_showing_the_full_plan(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "preview.log"
        script = f"export PREVIEW_LOG={log} PULSAR_MENU_PARENT='Home › Models'" + self.SCRIPT
        code, output = self.drive(script, b"\x1b[A\r", ready=b"Show full plan",
                                  then=[(b"full preview line 1", b"q"), (b"No, change nothing", b"\r")])
        self.assertEqual(code, 1, output)
        self.assertEqual(log.read_text().splitlines(), ["PREVIEW_RAN"])
        self.assertGreaterEqual(output.count("Show full plan"), 2)
        self.assertIn("REVIEWED=1", output)

    def test_show_full_preview_opens_the_pager_and_asks_again(self):
        code, output, previews = self.review(b"\x1b[A\r", then=[(b"full preview line 1", b"q"),
                                                                    (b"No, change nothing", b"\x1b")])
        self.assertEqual((code, previews), (1, 1), output)
        self.assertIn("\x1b[?1049h", output)  # the pager's own screen
        self.assertIn("REVIEWED=1", output)
        # After the pager, Yes still confirms.
        code, output, previews = self.review(b"\x1b[A\r", then=[(b"full preview line 1", b"q"),
                                                                    (b"No, change nothing", b"\x1b[A\x1b[A\r")])
        self.assertEqual((code, previews), (0, 1), output)

    def test_the_full_decision_and_no_are_visible_again_after_the_pager_or_an_inline_preview(self):
        question = ("Remove serving copies of fixture/model on spark-2? Recover 85 GiB. "
                    "Keep the original files and backup. Backup verified yesterday.")
        for rows, columns in ((12, 80), (24, 32)):
            for page in (False, True):
                with self.subTest(rows=rows, columns=columns, page=page):
                    log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "preview.log"
                    script = f"export PREVIEW_LOG={log}" + self.SCRIPT.replace(
                        "Purge fixture/model: delete 1 prepared copy?", question)
                    if not page:
                        script = script.replace("seq 1 40", "seq 1 8")
                    stages = [(b"full preview line 1", b"q")] if page else []
                    code, output = self.drive(script, b"\x1b[A\r", ready=b"No, change nothing",
                                              then=[*stages, (b"No, change nothing", b"\r")], rows=rows, columns=columns)
                    self.assertEqual(code, 1, output)
                    self.assertEqual(log.read_text().splitlines(), ["PREVIEW_RAN"])
                    self.assertEqual("\x1b[?1049h" in output, page)
                    # Read only what is visible after the preview has closed.
                    drawn = output.rsplit("\x1b[?1049l" if page else "full preview line 8", 1)[-1]
                    screen = " ".join("\n".join(views(drawn, rows, columns)[-2]).split())
                    self.assertIn(question, screen)
                    self.assertIn("> No, change nothing", screen)

    def test_a_resize_after_selecting_yes_redraws_the_scope_on_no(self):
        code, output, previews = self.review(b"\x1b[A\x1b[A", then=[
            (b"> Yes,", (12, 80)), (b"> No, change nothing", b"\r")])
        self.assertEqual((code, previews), (1, 0), output)
        self.assertGreaterEqual(output.count("Purge fixture/model:"), 2)
        self.assertIn("> No, change nothing", views(output, 12, 80)[-2])

    def test_enter_queued_before_the_new_choices_cannot_move_the_default_to_yes(self):
        # A line feed received before Gum starts can otherwise act as Down.
        code, output, previews = self.review(b"\x1b[A\x1b[A", then=[
            (b"> Yes,", (12, 80)), (b"Purge fixture/model:", b"\r"), (b"No, change nothing", b"\r")])
        self.assertEqual((code, previews), (1, 0), output)
        self.assertIn("> No, change nothing", views(output, 12, 80)[-2])

    def test_an_oversized_scope_withholds_yes_but_keeps_the_preview_and_cancel(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "preview.log"
        script = f"export PREVIEW_LOG={log}" + self.SCRIPT.replace("Purge fixture/model:",
                                                                  "Long consequence\n" * 8 + "Purge fixture/model:")
        code, output = self.drive(script, b"\x1b[A\r", ready=b"No, change nothing", rows=12,
                                  then=[(b"full preview line 1", b"q"), (b"No, change nothing", b"\r")])
        self.assertEqual(code, 1, output)
        self.assertEqual(log.read_text().splitlines(), ["PREVIEW_RAN"])
        self.assertNotIn("Yes, purge", output)
        screen = "\n".join(views(output.rsplit("\x1b[?1049l", 1)[1], 12, 80)[-2])
        self.assertIn("Approval unavailable", screen)
        self.assertIn("> No, change nothing", screen)

    def test_ctrl_c_in_the_full_preview_returns_130(self):
        code, output, previews = self.review(b"\x1b[A\r", then=[(b"full preview line 1", b"\x03")])
        self.assertEqual((code, previews), (130, 1), output)
        self.assertIn("REVIEWED=130", output)



@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumIntentHome(BundledGum):
    """Home and the Cluster menu with real Gum over saved fixture records."""

    def fixture(self):
        from datetime import datetime, timezone
        from tests.test_setup_status import schema2_enrolled
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        topology = schema2_enrolled(3, hostnames=[f"fixture-node-{index + 1}" for index in range(3)])
        topology_id = topology["topology_id"]
        (root / "topology.json").write_text(json.dumps(topology))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (root / "changes.json").write_text(json.dumps({
            "schema_version": 1, "kind": "pulsar-cluster-changes", "topology_id": topology_id,
            "observed_at": now, "result": "changed", "issues": [], "found": [], "changed": [], "untrusted": [],
            "missing": [{"hostname": "fixture-node-3", "node_id": "node-2", "position": 2, "answered": False}]}))
        # Every record the menus read is the fixture's; nothing is read from or written to the checkout.
        return (f'export PULSAR_FORCE_MENU=1 CLUSTER_TOPOLOGY_FILE={root}/topology.json '
                f'PULSAR_CLUSTER_CHANGES_FILE={root}/changes.json '
                f'PULSAR_SERVICE_INVENTORY_FILE={root}/inventory.json PULSAR_STORAGE_BUDGET_FILE={root}/budget.json '
                f'PULSAR_MODEL_LIBRARY_DIR={root}/model-library PULSAR_COLD_ROOT=\n')

    def before_setup(self, document):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "topology.json"
        path.write_text(json.dumps(document))
        return (f'export PULSAR_FORCE_MENU=1 CLUSTER_TOPOLOGY_FILE={shlex.quote(str(path))} PULSAR_COLD_ROOT=\n'
                'exec "$REPO_DIR/scripts/home.sh"\n')

    def test_before_setup_the_primary_choice_fits_at_44_columns(self):
        from tests.test_setup_status import schema1
        for document, label, show_saved in ((schema1(2), "Complete SSH setup…", True),
                                            ({}, "Forget invalid cluster configuration…", False)):
            with self.subTest(label=label):
                code, output = self.drive(self.before_setup(document), b"\x1b",
                                          ready=b"Help and troubleshooting", columns=44)
                self.assertEqual(code, 0, output)
                _, title, menu = ANSI_TEXT.sub("", output).partition("Pulsar Inference Stack")
                self.assertTrue(title, output)
                self.assertIn(label, menu)
                self.assertIn("Browse catalog (read-only)…", menu)
                self.assertEqual("View saved cluster information" in menu, show_saved)

    def test_failed_setup_stays_visible_above_home_on_short_terminals(self):
        from tests.test_setup_status import schema1
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "scripts").symlink_to(ROOT / "scripts")
        pulsar = root / "pulsar"
        pulsar.write_text('#!/bin/sh\n[ "$*" = "topology setup" ] || exit 130\nexit 1\n')
        pulsar.chmod(0o755)
        topology = root / "topology.json"
        topology.write_text(json.dumps(schema1(2)))
        script = ('export PYTHONPATH="$REPO_DIR" PULSAR_COLD_ROOT=\n'
                  f'export CLUSTER_TOPOLOGY_FILE={shlex.quote(str(topology))}\n'
                  f'exec {shlex.quote(str(root / "scripts/home.sh"))}\n')
        for columns in (80, 44, 32):
            with self.subTest(columns=columns):
                code, output = self.drive(script, b"\r", ready=b"esc exit", columns=columns, rows=12,
                                          then=[(b"esc exit", b"\x1b")])
                self.assertEqual(code, 0, output)
                screen = " ".join("\n".join(views(output, 12, columns)[-2]).split())
                self.assertIn("✗ Setup step did not complete; details above", screen)
                self.assertIn("Membership saved · SSH setup incomplete", screen)
                self.assertIn("> Complete SSH setup…", screen)
                self.assertEqual(output.count("Setup step did not complete"), 1)

    def test_one_saved_machine_stays_visible_on_a_short_terminal(self):
        from tests.test_setup_status import schema1
        fixture = self.fixture()
        path = Path(re.search(r"CLUSTER_TOPOLOGY_FILE=([^ ]+)", fixture)[1])
        path.write_text(json.dumps(schema1(1)))
        before = path.read_bytes()
        down = b"\x1b[B"
        code, output = self.drive(fixture + 'exec "$REPO_DIR/scripts/home.sh"\n', down * 4 + b"\r",
                                  ready=b"esc exit", rows=12, then=[
                                      (b"Run diagnostics", down * 2 + b"\r"),
                                      (b"Show saved machines", b"\r"),
                                      (b"Control: 192.0.2.10", b"q"),
                                      (b"Show saved machines", b"\x1b"),
                                      (b"Run diagnostics", b"\x1b"),
                                      (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertIn("> Serve a model…", output)
        self.assertNotIn("Complete SSH setup…", output)
        self.assertEqual(before, path.read_bytes())
        _, opened, page = output.partition("\x1b[?1049h")
        self.assertTrue(opened, output)
        report = ANSI_TEXT.sub("", page.split("\x1b[?1049l", 1)[0])
        self.assertIn("rank-0 (position 0)", report)
        self.assertIn("Control: 192.0.2.10", report)

    def test_saved_machines_stay_visible_before_ssh_setup_on_a_short_terminal(self):
        from tests.test_setup_status import schema1
        code, output = self.drive(self.before_setup(schema1(2)), b"\x1b[B\x1b[B\r",
                                  ready=b"View saved cluster information", rows=12,
                                  then=[(b"Control: 192.0.2.10", b"q"),
                                        (b"View saved cluster information", b"\x1b")])
        self.assertEqual(code, 0, output)
        _, opened, page = output.partition("\x1b[?1049h")
        self.assertTrue(opened, output)
        report = ANSI_TEXT.sub("", page.split("\x1b[?1049l", 1)[0])
        self.assertIn("rank-0 (position 0)", report)
        self.assertIn("Control: 192.0.2.10", report)

    def test_saved_cluster_pager_esc_returns_home_and_ctrl_c_exits(self):
        from tests.test_setup_status import schema1
        for key, expected in ((b"\x1b", 0), (b"\x03", 130)):
            with self.subTest(key=key):
                then = [(b"Cluster topology: saved", key)]
                if expected == 0:
                    then.append((b"View saved cluster information", b"\x1b"))
                code, output = self.drive(self.before_setup(schema1(3)), b"\x1b[B\x1b[B\r",
                                          ready=b"View saved cluster information", columns=44, then=then)
                self.assertEqual(code, expected, output)
                self.assertIn("\x1b[?1049h", output)
                plain = ANSI_TEXT.sub("", output)
                self.assertIn("rank-2 (position 2)", plain)
                if expected == 0:
                    self.assertIn("> View saved cluster information", plain.rsplit("Pulsar Inference Stack", 1)[1])

    def test_home_draws_its_status_above_the_six_destinations_and_exit(self):
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.drive(self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n', b"\x1b",
                                          ready=b"Help and troubleshooting", columns=columns)
                self.assertEqual(code, 0, output)
                plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output)
                for text in ("Cluster    3 machines · 2 of 3 answered", "Services", "Storage", "Attention",
                             "fixture-node-3 did not answer", "Pulsar Inference Stack", "esc exit",
                             "Serve a model…", "Running services…", "Models…", "Storage…", "Cluster…", "Exit"):
                    self.assertIn(text, plain)

    def test_home_groups_choices_without_extra_cursor_stops_and_returns_to_models(self):
        session = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = (self.fixture() + f'export PULSAR_MENU_SESSION={shlex.quote(str(session))}\n'
                  'exec "$REPO_DIR/scripts/home.sh"\n')
        code, output = self.drive(script, b"\x1b[B\x1b[B\r", ready=b"esc exit",
                                  then=[(b"Checks files and disk space", b"\r"),
                                        ("Home › Models › Browse catalog".encode(), b"\x1b"),
                                        (b"Checks files and disk space", b"\x1b"),
                                        (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        screens = ["\n".join(screen) for screen in views(output, 24, 80)]
        self.assertIn("> Serve a model…\n  Running services…\n\n  Models…\n  Storage…\n\n"
                      "  Cluster…\n\n  Help and troubleshooting…\n\n  Exit", screens[0])
        models = [screen for screen in screens if "Home › Models" in screen]
        self.assertGreaterEqual(len(models), 2)
        for screen in (models[0], models[-1]):
            self.assertIn("> Browse catalog…\n  Models on this cluster…\n  Checks files and disk space", screen)
        self.assertIn("> Models…", screens[-2])
        self.assertFalse((session / "storage-request").exists())

    def test_home_from_a_recipe_skips_the_catalog_and_models_even_on_a_narrow_screen(self):
        for columns in (80, 32):
            with self.subTest(columns=columns):
                script = self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n'
                code, output = self.drive(script, b"\x1b[B" * 2 + b"\r", ready=b"esc exit",
                                          columns=columns, rows=32, then=[
                    (b"Checks files", b"\r"), (b"Browse catalog", b"\x1b[B\r"),
                    (b"Compare recipes", b"\x1b[A" * 3 + b"\r"), (b"esc exit", b"\x1b")])
                self.assertEqual(code, 0, output)
                screens = ["\n".join(screen) for screen in views(output, 32, columns)]
                recipe = next(view for view in screens if "> View recipe" in view)
                self.assertIn("  Back\n  Home", recipe)
                self.assertIn("Home › Models › Browse catalog › " if columns == 80 else "… › ", recipe)
                self.assertIn("Serve model…", recipe)
                self.assertIn("Prepare without starting…", recipe)
                self.assertIn("Diagnose startup problems…", recipe)
                self.assertIn("Verify files…", recipe)
                self.assertIn("Advanced operations…", recipe)
                self.assertNotIn("(read-only)", recipe)
                self.assertEqual(output.count("Checks files"), 1)
                self.assertEqual(sum("> View recipe" in view for view in screens), 1)
                self.assertIn("> Models…", screens[-2])

    def test_recipe_groups_keep_the_selected_spec_and_a_local_default(self):
        script = (self.fixture() + 'export PULSAR_MENU_PARENT="Home › Models" PULSAR_CATALOG_BROWSE=1\n'
                  'exec "$REPO_DIR/pulsar" models menu\n')
        code, output = self.drive(script, b"\r", ready=b"esc back", columns=80, rows=24,
                                  then=[(b"View recipe", b"\x1b"), (b"esc back", b"\x1b")])
        self.assertEqual(code, 0, output)
        frames = ["\n".join(view) for view in views(output, 24, 80)]
        catalog = next(frame for frame in frames if "Search by model name" in frame)
        self.assertIn("Showing all catalog specs\nFile information from saved observations", catalog)
        recipe = next(frame for frame in frames if "> View recipe" in frame)
        self.assertIn("Selected spec [", recipe)
        self.assertIn("esc back", recipe)
        self.assertIn("Prepare without starting…\n\n> View recipe", recipe)
        self.assertIn("Verify files…\n\n  Diagnose startup problems…", recipe)
        self.assertIn("Advanced operations…\n\n  Back\n  Home", recipe)

    def test_a_wrapped_recipe_title_keeps_the_spec_visible_before_and_after_moving(self):
        from tests.test_catalog_menu import row

        selected = row(model_id="org/" + "long-model-" * 5 + "release")
        # Only the saved catalog read is a double. Draw the real frame and menu.
        script = self.fixture() + r"""
export PULSAR_MENU_PARENT="Home › Models › Browse catalog" PULSAR_CATALOG_BROWSE=1
export PULSAR_CATALOG_OPEN_SPEC="$1" CATALOG_DOCUMENT="$2"
python3() {
  if [[ "$*" == "-m model_library.catalog show "* ]]; then
    printf '%s\n' "$CATALOG_DOCUMENT"
  else
    command python3 "$@"
  fi
}
export -f python3
exec bash scripts/model-storage.sh menu
"""
        for columns, rows in ((44, 24), (44, 21), (80, 18)):
            with self.subTest(columns=columns, rows=rows):
                code, output = self.drive(script, b"\x1b[B", ready=b"View recipe", columns=columns, rows=rows,
                                          args=(selected["spec_id"], json.dumps({"entries": [selected]})),
                                          then=[(b"> Published results", b"\x03")])
                self.assertEqual(code, 130, output)
                screens = ["\n".join(view) for view in views(output, rows, columns)]
                for choice in ("> View recipe", "> Published results"):
                    screen = next(view for view in screens if choice in view)
                    self.assertIn(f"Selected spec [{selected['spec_id'][:12]}]", screen)
                    self.assertIn("esc back", screen)
                    self.assertNotIn("Prepare without starting…\n\n", screen)
                if rows == 24:
                    self.assertIn("  Back\n  Home", screen)

    def test_a_short_or_narrow_recipe_keeps_the_spec_id_on_screen(self):
        for columns, rows in ((80, 12), (32, 24)):
            with self.subTest(columns=columns):
                script = (self.fixture() + 'export PULSAR_MENU_PARENT="Home › Models" PULSAR_CATALOG_BROWSE=1\n'
                          'exec "$REPO_DIR/pulsar" models menu\n')
                code, output = self.drive(script, b"\r", ready=b"esc back", columns=columns,
                                          rows=rows, then=[(b"View recipe", b"\x03")])
                self.assertEqual(code, 130, output)
                screen = "\n".join(views(output, rows, columns)[-1])
                self.assertRegex(screen, r"Selected spec \[[0-9a-f]{12}\]")
                self.assertIn("> View recipe", screen)
                self.assertNotIn("╭", screen)

    def test_short_catalog_reports_wait_for_dismissal_before_redrawing_the_recipe(self):
        import shutil
        from release_spec import serving
        from release_spec.tests.test_serving_guard import FIXTURES

        # Keep both reports below the normal eight-line pager threshold.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "scripts").mkdir()
        (root / "releases").mkdir()
        for name in ("pulsar", "scripts/model-storage.sh", "scripts/ui.sh",
                     "scripts/document_cli.py", "scripts/interrupt.sh"):
            shutil.copy2(ROOT / name, root / name)
        (root / "scripts/lib.sh").write_text(":\n")
        shutil.copytree(ROOT / "model_library", root / "model_library", ignore=shutil.ignore_patterns("__pycache__"))
        base = json.loads((FIXTURES / "spec.json").read_text())
        other = serving.apply_overrides(base, {"container": {"memory_limit_bytes": 1073741824}})
        for spec in (base, other):
            (root / "releases" / f"{spec['spec_id']}.json").write_text(json.dumps(spec))
        first, second = sorted((base["spec_id"], other["spec_id"]))
        script = ('export PYTHONPATH="$REPO_DIR" PULSAR_MENU_PARENT=Home PULSAR_COLD_ROOT=\n'
                  'export PULSAR_MODEL_LIBRARY_DIR="$1/state" CLUSTER_TOPOLOGY_FILE="$1/no-topology"\n'
                  'cd "$1" && exec bash scripts/model-storage.sh menu --read-only\n')
        for rows, choice, action in ((24, 2, b"Compare recipes"), (12, 1, b"Published results")):
            with self.subTest(rows=rows):
                stages = [(b"> View recipe", b"\x1b[B" * choice + b"\r")]
                if choice == 2:
                    stages.append((b"esc back", b"\r"))
                stages += [(b"navigate", b"q"), (b"> " + action, b"\x1b[B" * (3 - choice) + b"\r"),
                           (b"esc back", b"\x1b")]
                code, output = self.drive(script, b"\r", ready=b"esc back", rows=rows, args=(root,), then=stages)
                self.assertEqual(code, 0, output)
                report, returned = output.split("\x1b[?1049h", 1)[1].split("\x1b[?1049l", 1)
                if choice == 2:
                    # The pager wraps the last three characters of each full ID at 80 columns.
                    text = "".join(line.strip(" │") for line in report.splitlines())
                    self.assertIn(f"Selected spec: {first}", text)
                    self.assertIn(f"Compared with: {second}", text)
                    self.assertIn("recipe.container.memory_limit_bytes", report)
                else:
                    self.assertIn("None supplied.", report)
                self.assertIn(f"Selected spec [{first[:12]}]", returned)
                self.assertIn("Browse catalog (read-only)", returned)

    def test_a_narrow_comparison_keeps_the_model_and_returns_to_its_recipe(self):
        script = self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n'
        code, output = self.drive(script, b"\x1b[B" * 2 + b"\r", ready=b"esc exit", columns=32, rows=32, then=[
            (b"Checks files", b"\r"), (b"Browse catalog", b"\r"),
            (b"Compare recipes", b"\x1b[B" * 2 + b"\r"),
            (b"Compare recipes", b"\x1b"), (b"> Compare recipes", b"\x1b"),
            (b"Browse catalog", b"\x1b"), (b"Checks files", b"\x1b"), (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        screens = [" ".join("\n".join(screen).split()) for screen in views(output, 32, 32)]
        recipe = next(view for view in screens if "> View recipe" in view)
        model = recipe.split("… › ")[-1].split(" ↑")[0]
        self.assertIn("/", model)
        self.assertTrue(any(f"{model} › Compare recipes" in view for view in screens), screens)
        self.assertTrue(any("> Compare recipes" in view for view in screens))

    def test_home_from_advanced_operations_skips_the_recipe_catalog_and_models(self):
        script = self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n'
        code, output = self.drive(script, b"\x1b[B" * 2 + b"\r", ready=b"esc exit", rows=32, then=[
            (b"Checks files", b"\r"), (b"Browse catalog", b"\r"),
            (b"Compare recipes", b"\x1b[A" * 5 + b"\r"), (b"Launch options", b"\x1b[A\r"),
            (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertIn("Home › Models › Browse catalog", output)
        self.assertIn("› Advanced operations", output)
        self.assertEqual(output.count("Checks files"), 1)
        self.assertEqual(output.count("Compare recipes"), 1)
        self.assertIn("> Models…", views(output, 32, 80)[-2])

    def test_ctrl_c_in_a_nested_catalog_exits_the_session(self):
        script = self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n'
        code, output = self.drive(script, b"\x1b[B" * 2 + b"\r", ready=b"esc exit", then=[
            (b"Checks files", b"\r"), (b"Browse catalog", b"\r"),
            (b"Compare recipes", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertEqual(output.count("esc exit"), 1)

    def test_long_setup_action_wraps_above_the_catalog_at_32_columns(self):
        code, output = self.drive(self.before_setup({}), b"\x1b", ready=b"esc exit", columns=32)
        self.assertEqual(code, 0, output)
        screen = " ".join("\n".join(views(output, 24, 32)[-2]).split())
        self.assertIn("> Forget invalid cluster configuration… Browse catalog (read-only)…", screen)
        self.assertIn("Help and troubleshooting… Exit", screen)

    def test_home_summary_stays_visible_as_the_choices_page_on_a_short_terminal(self):
        for color in ("unset NO_COLOR", "export NO_COLOR=1"):
            with self.subTest(color=color):
                script = self.fixture() + color + '\nexec "$REPO_DIR/scripts/home.sh"\n'
                code, output = self.drive(script, b"\x1b[A", ready=b"Serve a model", rows=12,
                                          then=[(b"Exit", b"\r")])
                self.assertEqual(code, 0, output)
                screens = views(output, 12, 80)
                for screen, choice in ((screens[0], "> Serve a model…"), (screens[-2], "> Exit")):
                    text = "\n".join(screen)
                    for word in ("Cluster    2/3 answered", "ago", "Services   Not checked → Running services…",
                                 "Storage    Not checked → Storage…", "Pulsar Inference Stack", "esc exit", choice):
                        self.assertIn(word, text)

    def test_narrow_home_preserves_the_summary_and_exit_hint(self):
        code, output = self.drive(self.fixture() + 'exec "$REPO_DIR/scripts/home.sh"\n', b"\x1b",
                                  ready=b"Help and troubleshooting", columns=32)
        self.assertEqual(code, 0, output)
        screen = "\n".join(views(output, 24, 32)[-2])
        for word in ("Cluster    2/3 answered", "Services   ", "Storage    ", "Review detected changes…",
                     "Pulsar Inference Stack", "esc exit", "> Serve a model…", "  Exit"):
            self.assertIn(word, screen)

    def test_esc_from_a_submenu_and_home_leaves_the_status_and_frame_and_no_gum_line(self):
        # The updated summary follows the cluster report, even when nothing changed.
        for columns in (80, 60):
            with self.subTest(columns=columns):
                code, output = self.drive(self.fixture() + '"$REPO_DIR/scripts/home.sh"; echo "HOME rc=$?"\n',
                                          b"\x1b[B" * 4 + b"\r", ready=b"Help and troubleshooting",
                                          columns=columns, rows=60,
                                          then=[(b"Forget this cluster", b"\x1b"),
                                                (b"Help and troubleshooting", b"\x1b")])
                self.assertEqual(code, 0, output)
                self.assertEqual(output.count("nothing selected"), 2, output)
                lines = views(output, 60, columns)[-1]
                screen = "\n".join(lines)
                self.assertNotIn("nothing selected", screen)
                for text in ("Cluster    3 machines · 2 of 3 answered", "Attention",
                             "Nodes      3 · full mesh · fixture-node-1", "Changes    fixture-node-3 did not answer"):
                    self.assertIn(text, screen)
                self.assertEqual(screen.count("Cluster    3 machines"), 2)
                self.assertGreater(screen.rindex("Cluster    3 machines"), screen.index("Changes    fixture-node-3"))
                # Nothing extra after the last Esc: the next line is the shell's own.
                self.assertEqual([line for line in lines if line][-1], "HOME rc=0")

    def test_api_key_information_stays_readable_and_returns_to_settings(self):
        import shutil
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "scripts").mkdir()
        for name in ("ui.sh", "cluster-menu.sh", "menu-settings.sh", "interrupt.sh"):
            shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
        script = (self.fixture() + f'export PYTHONPATH={shlex.quote(str(ROOT))} PULSAR_MENU_PARENT=Home '
                  f'VLLM_API_KEY=fixture-redacted REPO_DIR={root}\nexec "$REPO_DIR/scripts/cluster-menu.sh"\n')
        for columns, rows in ((44, 24), (80, 12)):
            with self.subTest(columns=columns):
                code, output = self.drive(script, b"\x1b[B" * 4 + b"\r", ready=b"Run diagnostics",
                                          columns=columns, rows=rows, then=[
                                              (b"Archive location", b"\x1b[B\r"), (b"navigate", b"q"),
                                              (b"> API key information", b"\x03")])
                self.assertEqual(code, 130, output)
                report = output.split("\x1b[?1049h", 1)[1].split("\x1b[?1049l", 1)[0]
                self.assertIn("API key for future launches", report)
                self.assertIn("VLLM_API_KEY", report)
                self.assertNotIn("fixture-redacted", output)
                self.assertFalse((root / ".env").exists())

    def test_archive_settings_return_to_their_caller_or_go_home_without_writing(self):
        import shutil
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "scripts").mkdir()
        for name in ("ui.sh", "cluster-menu.sh", "menu-settings.sh", "configure-archive.sh", "interrupt.sh"):
            shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
        pulsar = root / "pulsar"
        pulsar.write_text('#!/usr/bin/env bash\necho "$*" >> "$REPO_DIR/log"\n'
                          '[ "$*" = "configure archive-root menu" ] || exit 3\n'
                          'exec "$REPO_DIR/scripts/configure-archive.sh" menu\n')
        pulsar.chmod(0o755)
        script = (self.fixture() + f'export PYTHONPATH={shlex.quote(str(ROOT))} PULSAR_MENU_PARENT=Home '
                  f'REPO_DIR={root} PULSAR_SETUP_ROOT={root}\nexec "$REPO_DIR/scripts/cluster-menu.sh"\n')
        for home in (False, True):
            with self.subTest(home=home):
                then = [(b"> Archive location", b"\r"), (b"> Set archive location", b"\x1b[A\r" if home else b"\x1b")]
                if not home:
                    then += [(b"> Archive location", b"\x1b"), (b"Forget this cluster", b"\x03")]
                code, output = self.drive(script, b"\x1b[B" * 4 + b"\r", ready=b"Forget this cluster",
                                          columns=110, rows=32, then=then)
                self.assertEqual(code, 90 if home else 130, output)
                self.assertIn("Home › Cluster › Settings › Archive storage", output)
                if not home:
                    self.assertIn("> Settings…", views(output, 32, 110)[-1])
                self.assertFalse((root / ".env").exists())
        self.assertEqual((root / "log").read_text().splitlines(), ["configure archive-root menu"] * 2)

    def test_the_cluster_menu_draws_its_frame_and_offers_review(self):
        code, output = self.drive(self.fixture() + 'exec "$REPO_DIR/scripts/cluster-menu.sh"\n', b"\x1b",
                                  ready=b"Forget this cluster")
        self.assertEqual(code, 0, output)
        plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output)
        for text in ("Nodes      3 · full mesh · fixture-node-1, fixture-node-2, fixture-node-3",
                     "Changes    fixture-node-3 did not answer", "Check cluster health", "Review detected changes…",
                     "Settings… (archive location, API key)", "Back"):
            self.assertIn(text, plain)


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumServe(BundledGum):
    """Serve a model… with real Gum in a scratch checkout of doubles (tests/test_serve_menu.build_root):
    every command the menu runs is the ./pulsar double over fixture records. Enter opens a fixture
    recipe's plan. All service commands run against the double."""

    def fixture(self):
        import shlex
        from tests.test_serve_menu import (OTHER_RUNNING, build_root, changes, root_environment,  # noqa: PLC0415
                                           NOW, catalog_document, utc)
        from tests.test_serve_plan import OTHER, envelope, image_plan, prepare_plan, start_blocked  # noqa: PLC0415
        from tests.test_catalog_menu import HOME, checked  # noqa: PLC0415
        from scripts import saved_observations as saved  # noqa: PLC0415
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        build_root(root, ("serve-menu.sh", "cluster-review.sh", "services-menu.sh", "why-not-start.sh"), gum=True)
        fixtures = root / "fixtures"
        (root / "catalog.json").write_text(json.dumps(catalog_document(
            checked(home=HOME, local_state="ready"),
            checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))))
        saved.save_changes(changes()[0], root / "cluster-changes.json", clock=lambda: utc(NOW))
        for key, document in (("inventory", OTHER_RUNNING),
                              ("prepare-plan", envelope(prepare_plan(("n0", "reuse"), ("n1", "reuse"),
                                                                     ("n2", "reuse")))),
                              ("image-plan", envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok")))),
                              ("start-plan", start_blocked("port_in_use"))):
            (fixtures / f"{key}.json").write_text(json.dumps(document))
        (fixtures / "start-plan.rc").write_text("1")
        exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in root_environment(root).items())
        return root, exports + f'exec bash {shlex.quote(str(root / "scripts/serve-menu.sh"))}\n'

    def test_enter_from_a_selected_recipe_cancels_without_opening_a_picker_or_changing_services(self):
        from tests.test_serve_plan import SPEC
        for mode in ("", " --ready"):
            with self.subTest(mode=mode):
                root, script = self.fixture()
                script = ('export PULSAR_MENU_PARENT="Home › Models › Browse catalog › org/model"\n'
                          + script.rstrip() + f"{mode} --selected-spec {SPEC}\n")
                code, output = self.drive(script, b"\r", ready=b"Cancel", columns=100, rows=36)
                self.assertEqual(code, 0, output)
                screen = views(output, 36, 100)[-2]
                self.assertIn("> Cancel", screen)
                self.assertNotIn("Search by model name", output)
                commands = (root / "pulsar.log").read_text().splitlines()
                self.assertTrue(all("--json" in line for line in commands), commands)
                self.assertEqual(f"start {SPEC} --dry-run --json" in commands, not mode)
                self.assertFalse(any(line.startswith("stop ") for line in commands))

    def test_enter_from_a_refused_start_never_retries_or_restarts_a_previous_service(self):
        from tests.test_serve_menu import NOTHING_RUNNING
        from tests.test_serve_plan import OTHER, SPEC, envelope
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                root, script = self.fixture()
                fixtures = root / "fixtures"
                if stopped:
                    (fixtures / "stop.inventory").write_text(json.dumps(NOTHING_RUNNING))
                else:
                    (fixtures / "inventory.json").write_text(json.dumps(NOTHING_RUNNING))
                    (fixtures / "start-plan.json").write_text(json.dumps(envelope({"checks": []})))
                    (fixtures / "start-plan.rc").write_text("0")
                (fixtures / "start.1.rc").write_text("1")
                (fixtures / "start.1.blockers").write_text(json.dumps({
                    "blocker": "memory_warning", "stage": "check", "message": "memory warning",
                    "detail": "spark-2 has 9 GiB free"}) + "\n")
                # The first two selections approve only the original plan in the fixture.
                code, output = self.drive(script, b"\r", ready=b"org/other",
                                          then=[(b"Go ahead", b"\x1b[B\r"), (b"with less free memory", b"\r")])
                self.assertEqual(code, 0, output)
                screen = views(output, 24, 80)[-2]
                self.assertIn("> Back", screen)
                self.assertIn("  Start org/model with less free memory than recommended", screen)
                self.assertEqual("  Start org/other again" in screen, stopped)
                commands = (root / "pulsar.log").read_text().splitlines()
                expected = [f"stop {OTHER}"] if stopped else []
                self.assertEqual([line for line in commands if "--json" not in line], [*expected, f"start {SPEC}"])

    def test_the_serve_list_draws_its_cards_at_80_by_24(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"\x1b", ready=b"running on spark-1")
        self.assertEqual(code, 0, output)
        screen = views(output, 24, 80)[-2]
        self.assertIn("Serve a model", screen)
        self.assertIn("↑/↓ move · enter choose · esc back", screen)
        self.assertIn("> org/model", screen)
        self.assertIn("    3 machines · ready to start (checked 2 hours ago)", screen)
        self.assertIn("  org/other", screen)
        self.assertIn("    3 machines · running on spark-1, spark-2, spark-3", screen)
        self.assertTrue(all(len(line) <= 80 for line in screen))
        # Only the inventory ran; nothing was approved.
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_filter_editing_reuses_inventory_and_preserves_the_selected_spec(self):
        from tests.test_serve_plan import OTHER
        root, script = self.fixture()
        code, output = self.drive("export PULSAR_MENU_PARENT=Home\n" + script,
                                  b"\x1b[A" * 3 + b"\r", ready=b"running on spark-1", columns=100, rows=36, then=[
            (b"esc cancel", b"OTHER\r"), (b"running on spark-1", b"\x1b[A" * 2 + b"\r"),
            (b"Any machine count", b"\x1b[B\r"), (b"running on spark-1", b"\r"), (b"> Cancel", b"\x1b"),
            (b"running on spark-1", b"\x1b[A\r"), (b"running on spark-1", b"\x03")])
        self.assertEqual(code, 130, output)
        screens = views(output, 36, 100)
        filtered = [screen for screen in screens if "  Filter by machine count… (3)" in screen]
        self.assertEqual(len(filtered), 2)
        for screen in filtered:
            self.assertIn("  Search by model name… (OTHER)", screen)
            self.assertIn("> org/other", screen)
            self.assertNotIn("  org/model", screen)
        self.assertIn("  org/model", screens[-1])
        self.assertIn("> org/other", screens[-1])
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), [
            "inventory --json", f"model prepare {OTHER} --plan --json", f"image stage {OTHER} --plan --json",
            f"start {OTHER} --dry-run --json"])

    def test_an_empty_search_can_be_cleared_and_interrupted_without_a_plan(self):
        root, script = self.fixture()
        code, output = self.drive("export PULSAR_MENU_PARENT=Home\n" + script,
                                  b"\x1b[A" * 3 + b"\r", ready=b"ready to start", rows=12, then=[
            (b"esc cancel", b"--none\r"), (b"no matching recipes", b"\r"),
            (b"ready to start", b"\x1b[A" * 3 + b"\r"), (b"esc cancel", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertIn("↑ to filters", output)
        self.assertIn("> Clear filters — no matching recipes", output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_diagnosis_wraps_words_inside_the_pager_at_32_columns(self):
        from tests.test_serve_plan import SPEC, start_blocked
        for style in ("never", "always"):
            with self.subTest(style=style):
                root, script = self.fixture()
                (root / "fixtures/start-plan.json").write_text(json.dumps(start_blocked("node_unreachable")))
                script = (f'unset NO_COLOR; export PULSAR_COLOR={style} PULSAR_MENU_PARENT="Home › Models"\n'
                          + script.replace("/serve-menu.sh", "/why-not-start.sh").rstrip() + f" --selected-spec {SPEC}\n")
                code, output = self.drive(script, b"q", ready=b"navigate", columns=32, rows=24,
                                          then=[(b"esc back", b"\r")])
                self.assertEqual(code, 0, output)
                page = " ".join(ANSI_TEXT.sub("", output).replace("│", " ").split())
                self.assertIn("did not answer over SSH", page)
                self.assertIn("Check SSH identities compares the recorded identities with the machines that answer", page)
                self.assertEqual((root / "pulsar.log").read_text().splitlines(), [f"start {SPEC} --dry-run --json"])

    def test_a_short_diagnosis_opens_before_the_recovery_menu_on_a_short_terminal(self):
        from tests.test_serve_plan import SPEC, start_blocked
        root, script = self.fixture()
        (root / "fixtures/start-plan.json").write_text(json.dumps(start_blocked("node_unreachable")))
        script = ('export PULSAR_MENU_PARENT="Home › Models"\n'
                  + script.replace("/serve-menu.sh", "/why-not-start.sh").rstrip() + f" --selected-spec {SPEC}\n")
        code, output = self.drive(script, b"q", ready=b"navigate", columns=80, rows=12, then=[(b"> Back", b"\r")])
        self.assertEqual(code, 0, output)
        self.assertIn("did not answer over SSH", ANSI_TEXT.sub("", output))
        self.assertIn("Check SSH identities", output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), [f"start {SPEC} --dry-run --json"])

    def test_diagnosis_reviews_its_exact_recipe_then_returns_to_the_same_card(self):
        from tests.test_serve_plan import OTHER
        root, script = self.fixture()
        script = ('export PULSAR_MENU_PARENT="Home › Help and troubleshooting"\n'
                  + script.replace("/serve-menu.sh", "/why-not-start.sh"))
        code, output = self.drive(script, b"\x1b[B\r", ready=b"3 machines", columns=110, rows=40, then=[
            (b"> Back", b"\x1b[A" * 2 + b"\r"), (b"> Cancel", b"\x1b"),
            (b"> Back", b"\x1b[A\r"), (b"> Back", b"\r"), (b"3 machines", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertIn("Home › Help and troubleshooting › Diagnose startup problems › org/other › Serve model", output)
        self.assertIn("Previous result. Choose Check again", ANSI_TEXT.sub("", output))
        self.assertEqual([line for screen in views(output, 40, 110) for line in screen if line.startswith("> ")],
                         ["> org/model", "> Back", "> Cancel", "> Back", "> Back", "> org/other"])
        dry_run = f"start {OTHER} --dry-run --json"
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), [
            dry_run, "inventory --json", f"model prepare {OTHER} --plan --json",
            f"image stage {OTHER} --plan --json", dry_run, dry_run])
        self.assertNotIn("  Home", next(frame for frame in views(output, 40, 110) if "> Cancel" in frame))

    def test_comparison_returns_to_details_then_cancel_then_the_selected_recipe(self):
        root, script = self.fixture()
        code, output = self.drive("export PULSAR_MENU_PARENT=Home\n" + script,
                                  b"\x1b[B\r", ready=b"running on spark-1", columns=100, rows=36, then=[
            (b"> Cancel", b"\x1b[A" * 2 + b"\r"), (b"> Recipe details", b"\x1b[B" * 2 + b"\r"),
            (b"3 machines", b"\x1b"), (b"> Compare with another recipe", b"\x1b"),
            (b"> Cancel", b"\x1b"), (b"running on spark-1", b"\x03")])
        self.assertEqual(code, 130, output)
        screens = views(output, 36, 100)
        self.assertIn("Home › Serve a model › org/other › Details › Compare with another recipe", output)
        # Ctrl+C leaves the last menu visible. Esc would erase it.
        self.assertEqual([line for screen in screens for line in screen if line.startswith("> ")],
                         ["> org/model", "> Cancel", "> Recipe details", "> org/model",
                          "> Compare with another recipe", "> Cancel", "> org/other"])
        for screen in screens:
            if "> Cancel" in screen:
                self.assertNotIn("  Home", screen)
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertTrue(all("--json" in line for line in commands), commands)
        self.assertEqual(commands.count("inventory --json"), 1)

    def test_home_from_an_unavailable_inventory_never_requests_a_retry(self):
        root, script = self.fixture()
        (root / "fixtures/inventory.json").write_text("null")
        (root / "fixtures/inventory.rc").write_text("1")
        script = ('export PULSAR_MENU_PARENT="Home › Help and troubleshooting › Diagnosis"\n'
                  + script.replace("/serve-menu.sh", "/services-menu.sh"))
        code, output = self.drive(script, b"\x1b[B\r", ready=b"> Back")
        self.assertEqual(code, 90, output)
        self.assertIn("  Home", views(output, 24, 80)[0])
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_enter_declines_individual_and_global_stops_from_the_list(self):
        from tests.test_catalog import stop_runner
        from tests.test_services_menu import inventory, service, SPEC
        for all_services in (False, True):
            with self.subTest(all_services=all_services):
                root, script = self.fixture()
                log = stop_runner(root)
                (root / "fixtures/inventory.json").write_text(json.dumps(inventory(service(SPEC))))
                script = "export PULSAR_MENU_PARENT=Home\n" + script.replace("/serve-menu.sh", "/services-menu.sh")
                stop = b"\x1b[A" * 2 + b"\r"
                then = [] if all_services else [(b"Stop service", stop)]
                then.append((b"machine-0", b"\r"))
                if not all_services:
                    then.append((b"> Stop service", b"\x1b"))
                then.append((b"Stop all services", b"\x03"))
                code, output = self.drive(script, stop if all_services else b"\r", ready=b"Stop all services",
                                          columns=80, rows=24, then=then)
                self.assertEqual(code, 130, output)
                self.assertIn("> org/model running on", output)
                preview = json.loads(log.read_text())
                if all_services:
                    self.assertEqual(preview, ["preview", "stop-all"])
                else:
                    self.assertEqual(preview, ["preview", "--reference", preview[2], "stop", SPEC])
                    self.assertEqual(json.loads((root / "stop-selection.json").read_text()),
                                     json.loads((root / "fixtures/inventory.json").read_text()))
                self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_one_line_of_logs_stays_visible_until_the_operator_returns(self):
        from tests.test_services_menu import inventory, service
        from tests.test_serve_plan import SPEC
        root, script = self.fixture()
        selected = service(SPEC, keys=("head",))
        selected["ranks"][0].update(rank="single", container_id="d" * 64)
        (root / "fixtures/inventory.json").write_text(json.dumps(inventory(selected)))
        (root / "fixtures/logs.json").write_text("One line of output\n")
        script = "export PULSAR_MENU_PARENT=Home\n" + script.replace("/serve-menu.sh", "/services-menu.sh")
        code, out = self.drive(script, b"\r", ready=b"esc back", columns=80, rows=12, then=[
            (b"esc back", b"\r"), (b"navigate", b"q"), (b"esc back", b"\x03")])
        self.assertEqual(code, 130, out)
        self.assertIn("One line of output", ANSI_TEXT.sub("", out))
        self.assertIn("> View logs", views(out, 12, 80)[-1])
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json", f"logs {SPEC}"])

    def test_a_short_service_screen_keeps_both_recipe_ids_and_can_reopen_the_report(self):
        from tests.test_services_menu import inventory, service
        from tests.test_serve_plan import SPEC
        effective = "e" * 64
        for columns, rows in ((80, 12), (32, 24)):
            with self.subTest(columns=columns, rows=rows):
                root, script = self.fixture()
                document = inventory(dict(service(SPEC, matches=False), selected_spec_id=SPEC, spec_id=effective))
                (root / "fixtures/inventory.json").write_text(json.dumps(document))
                script = "export PULSAR_MENU_PARENT=Home\n" + script.replace("/serve-menu.sh", "/services-menu.sh")
                code, out = self.drive(script, b"\r", ready=b"esc back", columns=columns, rows=rows, then=[
                    (b"esc back", b"\x1b[A\r"), (b"navigate", b"q"), (b"esc back", b"\x1b"), (b"esc back", b"\x03")])
                self.assertEqual(code, 130, out)
                screen = " ".join(" ".join(views(out, rows, columns)[1]).split())
                self.assertIn(f"Modified recipe · selected [{SPEC[:12]}] · effective [{effective[:12]}]", screen)
                self.assertIn("Show report again", screen)
                self.assertIn("> View logs", screen)
                self.assertIn("Published", out)
                self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_switch_returns_to_the_same_service_then_the_same_list_item(self):
        from tests.test_services_menu import inventory, service
        from tests.test_serve_plan import SPEC, OTHER
        root, script = self.fixture()
        (root / "fixtures/inventory.json").write_text(json.dumps(inventory(service(SPEC), service(OTHER, port=8010))))
        script = "export PULSAR_MENU_PARENT=Home\n" + script.replace("/serve-menu.sh", "/services-menu.sh")
        code, output = self.drive(script, b"\x1b[B\r", ready=b"Stop all services", columns=100, rows=36, then=[
            (b"> View logs", b"\x1b[B" * 5 + b"\r"), (b"3 machines", b"\x1b"),
            (b"> Switch to another model", b"\x1b"), (b"Stop all services", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertIn("Home › Running services › org/other › Switch to another model", output)
        screens = views(output, 36, 100)
        self.assertIn("> Switch to another model…", screens[-2])
        self.assertIn("> org/other running on spark-1, spark-2, spark-3 · port 8010", screens[-1])
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])

    def test_plan_approval_cannot_also_approve_the_stop(self):
        from tests.test_catalog import stop_runner
        from tests.test_serve_plan import OTHER
        for action in ("switch", "restart"):
            with self.subTest(action=action):
                root, script = self.fixture()
                log = stop_runner(root)
                option = "--switch-from" if action == "switch" else "--restart"
                script = f"export PULSAR_MENU_PARENT=Home\n{script.rstrip()} {option} {OTHER}\n"
                steps = [(b"running on spark-1", b"\r")] if action == "switch" else []
                label = b"Switch model" if action == "switch" else b"Restart service"
                steps.extend([(label, b"\x1b[B\r"), (b"machine-0", b"\r"), (b"> Back", b"\r")])
                code, output = self.drive(script, steps[0][1], ready=steps[0][0], then=steps[1:],
                                          columns=120, rows=40)
                self.assertEqual(code, 0, output)
                self.assertIn("Stop cancelled.", output)
                call = json.loads(log.read_text())
                self.assertEqual(call[:2], ["preview", "--reference"])
                self.assertEqual(call[-2:], [action, OTHER])
                self.assertTrue(all("--json" in cmd for cmd in (root / "pulsar.log").read_text().splitlines()))

    def test_a_short_switch_keeps_both_services_after_each_review_and_enter_cancels(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"\r", ready=b"running on spark-1", rows=12, then=[
            (b"Pulsar will:", b"q"), (b"> Cancel", b"\x1b[A\r"),
            (b"Pulsar will:", b"q"), (b"> Cancel", b"\r"), (b"running on spark-1", b"\x03")])
        self.assertEqual(code, 130, output)
        decisions = output.split("\x1b[?1049l")[1:]
        self.assertEqual(len(decisions), 2)
        for decision in decisions:
            screen = " ".join("\n".join(views(decision, 12, 80)[0]).split())
            for label in ("Serve org/model on spark-1, spark-2 and spark-3",
                          "Stop org/other on spark-1, spark-2 and spark-3", "model files are kept",
                          "Start the service", "without a key", "stopped services stay down",
                          "Step 2 is an estimate", "> Cancel", "Go ahead", "Show full plan"):
                self.assertIn(label, screen)
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertTrue(all("--json" in line for line in commands), commands)
        self.assertEqual(sum(line.startswith("start ") for line in commands), 1)

    def test_shrinking_on_go_ahead_keeps_details_instead_of_approving_a_switch(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"\r", ready=b"running on spark-1", rows=12, then=[
            (b"Pulsar will:", b"q"), (b"> Cancel", b"\x1b[B"), (b"> Go ahead", (12, 44)),
            (b"Approval unavailable", b""), (b"> Cancel", b"\x1b[B\r"),
            (b"Recipe details", b"\x1b"), (b"Pulsar will:", b"q"),
            (b"Approval unavailable", b""), (b"> Cancel", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertIn("Recipe details", output)
        screen = "\n".join(views(output.rsplit("\x1b[?1049l", 1)[1], 12, 44)[0])
        for label in ("Approval unavailable", "> Cancel", "Details", "Show full plan"):
            self.assertIn(label, screen)
        self.assertNotIn("Go ahead", screen)
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertTrue(all("--json" in line for line in commands), commands)
        self.assertEqual(sum(line.startswith("start ") for line in commands), 1)

    def test_a_short_blocked_plan_preserves_the_reason_and_details(self):
        from tests.test_serve_plan import start_blocked
        root, script = self.fixture()
        (root / "fixtures" / "start-plan.json").write_text(json.dumps(start_blocked("prerequisite_failed")))
        code, output = self.drive(script, b"\r", ready=b"running on spark-1", rows=12, then=[
            (b"Planned steps:", b"q"), (b"> Cancel", b"\x1b[B\r"), (b"Recipe details", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertNotIn("Pulsar will:", output)
        screen = "\n".join(views(output.rsplit("\x1b[?1049l", 1)[1], 12, 80)[0])
        for label in ("Serve org/model", "Blocked: prerequisite_failed found.", "> Cancel", "Details", "Show full plan"):
            self.assertIn(label, screen)
        self.assertNotIn("Go ahead", screen)
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertTrue(all("--json" in line for line in commands), commands)

    def test_a_long_plan_keeps_change_and_details_and_withholds_both_ways_to_run(self):
        from tests.test_serve_menu import NeedsEverything, root_environment
        harness = NeedsEverything()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        root = harness.root
        (root / "scripts" / "ui.sh").write_text((ROOT / "scripts" / "ui.sh").read_text())
        exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in root_environment(root).items())
        script = exports + f'exec bash {shlex.quote(str(root / "scripts/serve-menu.sh"))}\n'
        code, output = self.drive(script, b"\r", ready=b"running on spark-1", rows=12, then=[
            (b"Pulsar will:", b"q"), (b"> Cancel", b"\x1b[B\r"), (b"Change the plan", b"\x03")])
        self.assertEqual(code, 130, output)
        screen = "\n".join(views(output.rsplit("\x1b[?1049l", 1)[1], 12, 80)[0])
        for label in ("Approval unavailable", "> Cancel", "Change…", "Details", "Show full plan"):
            self.assertIn(label, screen)
        self.assertNotIn("Go ahead", screen)
        self.assertNotIn("Get it ready", screen)
        self.assertEqual(harness.ran(), [])

    def test_the_stop_before_a_cluster_change_keeps_the_service_visible_at_cancel(self):
        from scripts import saved_observations as saved
        from tests.test_serve_menu import OTHER_RUNNING, changes, NOW, utc
        root, script = self.fixture()
        saved.save_changes(changes(missing=["n2"])[0], root / "cluster-changes.json", clock=lambda: utc(NOW))
        (root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        code, output = self.drive(script, b"q", ready=b"navigate", rows=12, then=[
            (b"Stop the running", b"\x1b[A\r"), (b"Pulsar will:", b"q"), (b"> Cancel", b"\r")])
        self.assertEqual(code, 0, output)
        screen = "\n".join(views(output.rsplit("\x1b[?1049l", 1)[1], 12, 80)[0])
        for label in ("Stop org/other on spark-1, spark-2, spark-3", "model files are kept",
                      "without the missing machines", "SSH fingerprints", "Stopped services stay down",
                      "> Cancel", "Show full plan"):
            self.assertIn(label, screen)
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertTrue(all("--json" in line for line in commands), commands)

    def test_a_plan_prints_above_its_choices_with_the_cursor_on_cancel_at_80_by_24(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"\r", ready=b"running on spark-1",
                                  then=[(b"Details", b"\x1b"), (b"running on spark-1", b"\x1b")])
        self.assertEqual(code, 0, output)
        plan = next(shot for shot in views(output, 24, 80) if "> Cancel" in shot)
        text = "\n".join(plan)
        for line in ("Serve org/model on spark-1, spark-2 and spark-3", "Pulsar will:",
                     "  1. Stop org/other on spark-1, spark-2 and spark-3. Its model files are kept.",
                     "> Cancel", "  Go ahead", "  Details"):
            self.assertIn(line, plan, text)
        # The plan is printed in place, above the choices, not in the pager.
        self.assertNotIn("\x1b[?1049h", output)
        self.assertLess(plan.index("Pulsar will:"), plan.index("> Cancel"))
        self.assertTrue(all(len(line) <= 80 for line in plan))
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertFalse([line for line in commands if "--json" not in line], commands)

    def test_how_to_connect_keeps_the_request_copyable_on_a_narrow_screen(self):
        from scripts import connect_card
        from tests.test_catalog_menu import checked
        from tests.test_service_verification import Scenario, inventory
        case = Scenario()
        self.addCleanup(case.doCleanups)
        case.setUp()
        cluster = case.cluster
        spec, plan, _ = case.service(1, [0])
        entry = checked(spec_id=spec["spec_id"], geometry={"nodes": 1, "tp": 1, "pp": 1})
        root, script = self.fixture()
        (root / "catalog.json").write_text(json.dumps({"entries": [entry]}))
        (root / "fixtures/inventory.json").write_text(json.dumps(inventory(cluster)))
        (root / "topology.json").write_text(json.dumps(cluster.topology))
        before = "export PULSAR_MENU_PARENT=Home PULSAR_MODEL_LIBRARY_DIR=" + shlex.quote(str(cluster.store.root))
        script = script.replace("/serve-menu.sh", "/services-menu.sh").replace("exec bash ", before + "\nexec bash ")
        code, output = self.drive(script, b"\r", ready=b"esc back", columns=44, rows=24, then=[
            (b"esc back", b"\x1b[B\r"), (b"Continue", b"\r"), (b"esc back", b"\x03")])
        self.assertEqual(code, 130, output)
        card = connect_card.card(dict(plan, api_url=f"http://127.0.0.1:{plan['port']}"))
        request = "\n".join(card[card.index("First request:"):])
        self.assertIn(request, ANSI_TEXT.sub("", output).replace("\r", ""))
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"] * 2)

    def test_running_services_draws_its_card_above_its_choices_at_80_by_24(self):
        import shlex
        from tests.test_serve_menu import build_root, root_environment  # noqa: PLC0415
        from tests.test_services_menu import inventory, service  # noqa: PLC0415
        from tests.test_serve_plan import SPEC  # noqa: PLC0415
        from tests.test_catalog_menu import HOME, checked  # noqa: PLC0415
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        build_root(root, ("services-menu.sh", "serve-menu.sh", "connect_card.py"), gum=True)
        (root / "catalog.json").write_text(json.dumps({"entries": [checked(home=HOME, local_state="ready")]}))
        container = {"service_id": "vllm-port80", "conf": None, "state": "running", "ownership": "unknown",
                     "container_name": "vllm-port80", "ranks": [{"rank": "0", "node": "head"}]}
        (root / "fixtures/inventory.json").write_text(json.dumps(
            inventory(service(SPEC), container, gpu=(("head", 9216),), unobserved=())))
        exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in root_environment(root).items())
        for columns in (80, 60):
            with self.subTest(columns=columns):
                (root / "pulsar.log").unlink(missing_ok=True)
                code, output = self.drive(exports + f'exec bash {shlex.quote(str(root / "scripts/services-menu.sh"))}\n',
                                          b"\x1b", ready=b"Stop every service", columns=columns)
                self.assertEqual(code, 0, output)
                screen = views(output, 24, columns)[-2]
                text = "\n".join(screen)
                for line in ("Seen      by the service inventory less than a minute ago",
                             "Health    not checked here; choose Check it now", "Running services",
                             "> Check it now", "  Stop every service…", "  Back"):
                    self.assertIn(line, screen, text)
                # The whole card stays on screen above its choices.
                self.assertTrue(any(line.startswith("org/model running on") for line in screen), text)
                self.assertTrue(all(len(line) <= columns for line in screen))
                self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["inventory --json"])


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "aarch64",
                     "the bundled Gum requires Linux arm64")
class BundledGumModels(BundledGum):
    """Models and disk space… with real Gum over fixture records and the ./pulsar double: Esc leaves
    every screen, so nothing is approved."""

    def fixture(self, *, session=False):
        from tests.test_models_page import budget, files, purge_preview, ready_model, recipe  # noqa: PLC0415
        from model_library.state import now
        from tests.test_serve_menu import build_root, root_environment  # noqa: PLC0415
        from tests.test_serve_plan import envelope  # noqa: PLC0415
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        menus = ("models-menu.sh", "serve-menu.sh")
        if session:
            menus += ("home.sh", "storage_overview.py", "menu_session.py", "setup_status.py")
        build_root(root, menus, gum=True)
        (root / "catalog.json").write_text(json.dumps({"entries": [recipe()]}))
        current_files = dict(files([ready_model()]), observed_at=now())
        for key, document in (("files", envelope(current_files)), ("budget", envelope(budget())),
                              ("purge-plan", purge_preview(("n0", "release-binding"), ("n1", "remove-copy"),
                                                           ("n2", "remove-copy")))):
            (root / "fixtures" / f"{key}.json").write_text(json.dumps(document))
        exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in root_environment(root).items())
        if session:
            from tests.test_setup_status import schema2_enrolled
            topology = schema2_enrolled(3, hostnames=["spark-1", "spark-2", "spark-3"])
            (root / "topology.json").write_text(json.dumps(topology))
            return root, exports + f'exec python3 {shlex.quote(str(root / "scripts/menu_session.py"))}\n'
        return root, exports + f'exec bash {shlex.quote(str(root / "scripts/models-menu.sh"))}\n'

    def test_storage_arrows_open_actions_and_return_without_any_management_key_or_new_scan(self):
        for down in (b"\x1bOB", b"\x1b[B"):
            with self.subTest(down=down):
                root, script = self.fixture(session=True)
                code, output = self.drive(script, b"\x1b[B" * 3 + b"\r", ready=b"esc exit", columns=120, rows=40, then=[
                    (b"Disk usage by machine", down * 2 + b"\r"), (b"> Remove org/model", b"\x1b"),
                    (b"> Free up space", b"q"), (b"esc exit", b"\x1b")])
                self.assertEqual(code, 0, output)
                titles = [line[line.index("Home › Storage"):].strip() for line in ANSI_TEXT.sub("", output).splitlines()
                          if "Home › Storage" in line]
                self.assertEqual(titles, ["Home › Storage", "Home › Storage › Free up space", "Home › Storage"])
                self.assertIn("> Storage…", ANSI_TEXT.sub("", output).rsplit("Pulsar Inference Stack", 1)[1])
                self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                                 ["model files --json", "model budget --json"])
                self.assertEqual(list(root.glob("pulsar-menu-*")), [])

    def test_browsing_in_a_new_session_and_after_storage_never_adds_a_machine_request(self):
        for prior in (False, True):
            with self.subTest(storage=prior):
                root, script = self.fixture(session=True)
                (root / "scripts/model-storage.sh").write_text((ROOT / "scripts/model-storage.sh").read_text())
                (root / "scripts/lib.sh").write_text(":\n")
                # One fixture entry serves both list and show. Use the real catalog menu with the command double.
                python = root / "bin/python3"
                python.write_text(python.read_text().replace("list) exec cat", "list|show) exec cat"))
                pulsar = root / "pulsar"
                pulsar.write_text(pulsar.read_text().replace(
                    '  "models list"|', '  "models menu") PULSAR_CATALOG_READ=pulsar exec bash '
                    '"$(dirname "$0")/scripts/model-storage.sh" menu ;;\n  "models list"|'))
                stages = [(b"esc exit", b"\x1b[B" * 3 + b"\r"), (b"Disk usage by machine", b"\r"),
                          (b"Capacity", b"q"), (b"File inventory", b"q")] if prior else []
                stages += [(b"esc exit", (b"\x1b[A" if prior else b"\x1b[B" * 2) + b"\r"),
                           (b"Checks files", b"\r"), (b"Search by model name", b"\r"),
                           (b"> View recipe", b"\x1b"), (b"Check running services", b"\x1b"),
                           (b"Checks files", b"\x1b"), (b"esc exit", b"\x1b")]
                code, output = self.drive(script, stages[0][1], ready=stages[0][0], then=stages[1:], columns=110, rows=42)
                self.assertEqual(code, 0, output)
                log = root / "pulsar.log"
                self.assertEqual(log.read_text().splitlines() if log.exists() else [],
                                 ["model files --json", "model budget --json"] if prior else [])
                self.assertEqual(list(root.glob("pulsar-menu-*")), [])

    def test_storage_details_and_back_when_the_shared_cache_is_unavailable(self):
        root, script = self.fixture(session=True)
        unusable = root / "no-cache"
        unusable.touch()
        script = script.replace("exec python3", f"export PULSAR_MODEL_LIBRARY_DIR={shlex.quote(str(unusable))}\nexec python3")
        code, output = self.drive(script, b"\x1b[B" * 3 + b"\r", ready=b"esc exit", columns=80, rows=24, then=[
            (b"Disk usage by machine", b"\r"), (b"Capacity", b"q"), (b"File inventory", b"q"), (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertIn("Direct check", output)
        self.assertIn("Used or reserved", output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["model files --json", "model budget --json"])
        self.assertEqual(list(root.glob("pulsar-menu-*")), [])

    def test_storage_falls_back_if_the_collector_can_open_the_lock_but_cannot_publish(self):
        root, script = self.fixture(session=True)
        overview = root / "scripts/storage_overview.py"
        overview.write_text(overview.read_text().replace("        atomic_json(cache.directory /",
                                                       '        raise OSError("cannot publish")\n'
                                                       '        atomic_json(cache.directory /'))
        code, output = self.drive(script, b"\x1b[B" * 3 + b"\r", ready=b"esc exit", columns=80, rows=24, then=[
            (b"Direct check", b"\r"), (b"Capacity", b"q"), (b"File inventory", b"q"), (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                         ["model files --json", "model files --json", "model budget --json"])
        self.assertEqual(list(root.glob("pulsar-menu-*")), [])

    def test_archives_without_a_location_default_to_back_and_preserve_the_storage_selection(self):
        root, script = self.fixture(session=True)
        code, output = self.drive(script, b"\x1b[B" * 3 + b"\r", ready=b"esc exit", columns=120, rows=40, then=[
            (b"Disk usage by machine", b"\x1b[B" * 4 + b"\r"),
            (b"Set archive location", b"\r"), (b"Disk usage by machine", b"q"), (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        plain = ANSI_TEXT.sub("", output)
        self.assertIn("> Back", plain)
        self.assertIn("> Archives", plain)
        self.assertNotIn("Verify backups", plain)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["model files --json", "model budget --json"])
        self.assertFalse((root / ".env").exists())

    def test_home_from_archive_verification_skips_archives_and_the_overview(self):
        root, script = self.fixture(session=True)
        archive = root / "archive"
        archive.mkdir()
        script = script.replace("exec python3 ", f"export PULSAR_COLD_ROOT={shlex.quote(str(archive))}\nexec python3 ")
        code, output = self.drive(script, b"\x1b[B" * 3 + b"\r", ready=b"esc exit", columns=120, rows=40, then=[
            (b"Disk usage by machine", b"\x1b[B" * 4 + b"\r"),
            (b"Verify backups", b"\x1b[B" * 2 + b"\r"), (b"> Back", b"\x1b[A\r"), (b"esc exit", b"\x1b")])
        self.assertEqual(code, 0, output)
        after = ANSI_TEXT.sub("", output).split("Home › Storage › Archives › Verify backups", 1)[1]
        self.assertNotIn("Home › Storage", after)
        self.assertIn("> Storage…", after)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["model files --json", "model budget --json"])
        self.assertEqual(list(root.glob("pulsar-menu-*")), [])

    def test_cancel_restores_the_serving_copies_then_free_up_space(self):
        from tests.test_serve_plan import SPEC
        root, script = self.fixture()
        script = 'export PULSAR_MENU_PARENT="Home › Models"\n' + script
        code, output = self.drive(script, b"\x1b[B" * 4 + b"\r", ready=b"Look again", rows=32, then=[
            (b"> Remove org/model", b"\x1b[B\r"), (b"> Cancel", b"\x1b"),
            (b"> Remove org/model from spark-2 and spark-3", b"\x1b"), (b"> Free up space", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertIn("Home › Models › Models and disk space › Free up space", output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                         ["model files --json", "model budget --json", f"model purge {SPEC} --plan --json"])

    def test_the_page_draws_room_and_models_above_its_choices_on_a_short_terminal(self):
        root, script = self.fixture()
        # 25 rows: the page's 11, a blank line, the 8 labels and Gum's five.
        for columns in (80, 60):
            with self.subTest(columns=columns):
                (root / "pulsar.log").unlink(missing_ok=True)
                code, output = self.drive(script, b"\x1b", ready=b"Look again", columns=columns, rows=25)
                self.assertEqual(code, 0, output)
                screen = views(output, 25, columns)[-2]
                text = "\n".join(screen)
                # These rows do not hold the page and each choice's second line, so the labels stand alone.
                for line in ("Models and disk space · checked less than a minute ago", "Models and disk space",
                             "> Download a model that has no recipe yet…", "  Keep a model on the cluster…",
                             "  Free up space…", "  Back"):
                    self.assertIn(line, screen, text)
                self.assertNotIn("    files and hashes only, to one node", screen, text)
                self.assertTrue(any(line.startswith("Room      spark-1  2.00 TiB free") for line in screen), text)
                self.assertTrue(any(line.startswith("Models    org/model · 212 GiB") for line in screen), text)
                self.assertNotIn("\x1b[?1049h", output)
                self.assertTrue(all(len(line) <= columns for line in screen))
                self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                                 ["model files --json", "model budget --json"])

    def test_with_room_each_choice_has_its_second_line_and_a_blank_line_ends_each_group(self):
        root, script = self.fixture()
        for columns, rows in ((80, 40), (60, 40), (44, 46)):  # 44 columns: 21 page rows, 17 of choices
            with self.subTest(columns=columns):
                code, output = self.drive(script, b"\x1b", ready=b"Look again", columns=columns, rows=rows)
                self.assertEqual(code, 0, output)
                screen = views(output, rows, columns)[-2]
                text = "\n".join(screen)
                menu = screen[screen.index("↑/↓ move · enter choose · esc back") + 1:]
                menu = menu[:menu.index("  Back") + 1]
                self.assertEqual(menu, ["> Download a model that has no recipe yet…",
                                        "    files and hashes only, to one node",
                                        "  Get a model with a recipe ready to serve…",
                                        "    files, copies and image; nothing starts",
                                        "  Move a model to another node…",
                                        "    copies, checks, then frees the old node",
                                        "",
                                        "  Keep a model on the cluster…",
                                        "    Free up space never removes it",
                                        "",
                                        "  Free up space…",
                                        "    remove a model's files or move them",
                                        "",
                                        "  Record model files found on the nodes…",
                                        "    files Pulsar has no record of",
                                        "  Look again (checks nodes now)",
                                        "  Back"], text)
                # The page stays on screen above its choices.
                self.assertTrue(any(line.startswith("Room      spark-1  2.00 TiB free") for line in screen), text)
                self.assertTrue(all(len(line) <= columns for line in screen))
                # Without colour a label is bold and its second line is plain: the two differ by
                # more than their place.
                self.assertIn("\x1b[1mDownload a model that has no recipe yet…\x1b[0m", output)
                self.assertIn("\x1b[1mBack\x1b[0m", output)
                self.assertNotIn("\x1b[1m    files and hashes only", output)
                self.assertNotIn("\x1b[1mfiles and hashes only", output)

    def test_a_choice_with_a_second_line_is_one_cursor_stop(self):
        root, script = self.fixture()
        # Four moves down from the first choice reach Free up space…, the fifth choice.
        code, output = self.drive(script, b"\x1b[B\x1b[B\x1b[B\x1b[B\r", ready=b"Look again", rows=40,
                                  then=[(b"> Remove org/model from the cluster", b"\x1b"),
                                        (b"Look again", b"\x1b")])
        self.assertEqual(code, 0, output)
        self.assertTrue(any("What can go, largest gain first:" in shot for shot in views(output, 40, 80)), output)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(), ["model files --json", "model budget --json"])

    def test_move_a_model_asks_the_node_in_plain_words_and_its_plan_starts_on_cancel(self):
        from tests.test_models_page import G, OTHER, OTHER_FILES, entry, files, home, ready_model, recipe  # noqa: PLC0415
        from tests.test_serve_plan import envelope  # noqa: PLC0415
        root, script = self.fixture()
        (root / "catalog.json").write_text(json.dumps({"entries": [
            recipe(), recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]}))
        (root / "fixtures" / "files.json").write_text(json.dumps(envelope(files([
            ready_model(), entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER])]))))
        (root / "fixtures" / "move-plan.json").write_text(json.dumps(envelope({
            "kind": "pulsar-home-move-plan", "source_node": "n0", "destination_node": "n1",
            "snapshot_manifest_id": OTHER_FILES,
            "transfer_route": "direct-ssh-roce"})))
        for columns in (80, 60):
            with self.subTest(columns=columns):
                (root / "pulsar.log").unlink(missing_ok=True)
                code, output = self.drive(script, b"\x1b[B\x1b[B\r", ready=b"Look again", columns=columns, rows=30,
                                          then=[(b"> Move org/other from spark-1", b"\r"),
                                                (b"Which machine should keep the files?", b"\r"),
                                                (b"> Cancel", b"\x1b"), (b"> Move org/other from spark-1", b"\x1b"),
                                                (b"Look again", b"\x1b")])
                self.assertEqual(code, 0, output)
                shots = views(output, 30, columns)
                page = next(shot for shot in shots if "> Move org/other from spark-1" in shot)
                self.assertIn("Move a model to another node", page)
                self.assertTrue(any(line.startswith("  org/model (212 GiB) stays on spark-1: its copies") for line in page),
                                "\n".join(page))
                asked = next(shot for shot in shots if "Which machine should keep the files?" in shot)
                self.assertIn("> spark-2 (1.80 TiB free after its reserve)", asked, "\n".join(asked))
                self.assertIn("  spark-3 (1.80 TiB free after its reserve)", asked)
                plan = next(shot for shot in shots if "> Cancel" in shot)
                self.assertIn("Pulsar will:", plan, "\n".join(plan))
                self.assertIn("Move the model files of org/other from spark-1 to spark-2 (60.0 GiB).",
                              " ".join(" ".join(plan).split()))
                self.assertTrue(all(len(line) <= columns for shot in shots for line in shot))
                # Only the scan and the one preview ran; the cancel ran nothing.
                self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                                 ["model files --json", "model budget --json",
                                  f"model move {OTHER} --node spark-2 --plan --json"])

    def download_screens(self, columns):
        """Download a model that has no recipe yet…, typed and then cancelled: (root, exit, output)."""
        from tests.test_models_menu import NEW, acquire_plan  # noqa: PLC0415
        root, script = self.fixture()
        (root / "fixtures" / "acquire-plan.json").write_text(json.dumps(acquire_plan()))
        # 30 rows: the page stays above its choices, so the menu is drawn at once.
        code, output = self.drive(script, b"\r", ready=b"Look again", columns=columns, rows=30,
                                  then=[(b"Which model on Hugging Face?", NEW.encode() + b"\r"),
                                        (b"Which commit, branch or tag", b"main\r"),
                                        (b"Which machine should keep the files?", b"\x1b[B\r"),
                                        (b"> Cancel", b"\x1b"), (b"Look again", b"\x1b")])
        return root, code, output

    def test_a_path_wrapping_over_many_rows_goes_to_the_viewer_before_approval(self):
        # The path is a single, copyable command argument. Physical lines
        # alone would put Yes on a page that has lost the reviewed model.
        script = r'''
. "$REPO_DIR/scripts/ui.sh"
review_plan "Download a model" 2 "Cancel" "Download 212 GiB to spark-2" python3 -c '
import sys
print("Download org/model at commit abcdef012345 to spark-2")
if "--brief" in sys.argv:
    print("Save its manifest.")
else:
    print("/fixture/" + "a" * 488 + "/files.json")
print("Nothing starts.")'
echo "CHOICE=$PLAN_CHOICE"
'''
        for keys, index in ((b"\r", 0), (b"\x1b[B\r", 1)):
            with self.subTest(index=index):
                code, output = self.drive(script, b"q", ready=b"navigate", columns=80, rows=12,
                                          then=[(b"> Cancel", keys)])
                self.assertEqual(code, 0, output)
                self.assertIn(f"CHOICE={index}", output)
                screen = views(output.rsplit("\x1b[?1049l", 1)[1], 12, 80)[0]
                self.assertIn("Download org/model at commit abcdef012345 to spark-2", screen)
                self.assertIn("Save its manifest.", screen)
                self.assertIn("> Cancel", screen)

    def test_a_short_download_decision_keeps_the_revision_and_node_after_the_preview(self):
        from tests.test_models_menu import NEW, DownloadWithoutARecipe, acquire_plan
        root, script = self.fixture()
        (root / "fixtures" / "acquire-plan.json").write_text(json.dumps(acquire_plan()))
        code, output = self.drive(script, b"q", ready=b"navigate", columns=80, rows=12, then=[
            (b"Download a model", b"\r"), (b"Which model on Hugging Face?", NEW.encode() + b"\r"),
            (b"Which commit, branch or tag", b"main\r"), (b"Which machine should keep the files?", b"\x1b[B\r"),
            (b"Pulsar will:", b"q"), (b"> Cancel", b"\r"), (b"navigate", b"\x03")])
        self.assertEqual(code, 130, output)
        screen = next(view for view in views(output, 12, 80) if "> Cancel" in view)
        text = " ".join("\n".join(screen).split())
        for label in (f"Download {NEW} at commit cccccccccccc to spark-2", "212 GiB", "Save a new manifest.",
                      "Nothing is prepared for serving and nothing starts.", "> Cancel", "Show full plan"):
            self.assertIn(label, text)
        self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                         ["model files --json", "model budget --json", DownloadWithoutARecipe.PLAN])
        self.assertFalse((root / ".pulsar" / "manifests").exists())

    def test_a_download_without_a_recipe_asks_in_plain_words_and_starts_on_cancel(self):
        from tests.test_models_menu import COMMIT, NEW  # noqa: PLC0415
        for columns in (80, 60):
            with self.subTest(columns=columns):
                root, code, output = self.download_screens(columns)
                self.assertEqual(code, 0, output)
                shots = views(output, 30, columns)
                asked = "\n".join(line for shot in shots for line in shot)
                # Without colour the example is said above the field, never drawn in it.
                for line in ("Which model on Hugging Face?", "Example: ORG/NAME", "Example: main",
                             "Which machine should keep the files?", "> spark-1"):
                    self.assertIn(line, asked)
                plan = next(shot for shot in shots if "> Cancel" in shot)
                text = "\n".join(plan)
                self.assertIn("  Download 212 GiB to spark-2", plan, text)
                self.assertIn("Pulsar will:", plan, text)
                self.assertTrue(any(line.startswith(f"  1. Download {NEW} at commit cccccccccccc") for line in plan), text)
                self.assertIn("Nothing is prepared for serving and nothing starts.", " ".join(text.split()))
                self.assertNotIn("\x1b[?1049h", output)
                # Only the preview ran, with what was typed; the cancel ran nothing.
                self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                                 ["model files --json", "model budget --json",
                                  f"model acquire --model-id {NEW} --model-commit main --node spark-2 --plan --json"])
                self.assertFalse((root / ".pulsar").exists())
                self.assertNotIn(COMMIT + " --yes", output)

    def test_removal_keeps_its_scope_and_cancel_after_each_full_preview(self):
        from tests.test_serve_plan import SPEC
        for columns, rows in ((80, 12), (32, 24)):
            with self.subTest(columns=columns, rows=rows):
                root, script = self.fixture()
                code, output = self.drive(script, b"q", ready=b"navigate", rows=rows, columns=columns, then=[
                    (b"Download a model", b"\x1b[B" * 4 + b"\r"), (b"What can go", b"q"),
                    (b"> Remove org/model", b"\r"), (b"Pulsar will:", b"q"),
                    (b"> Cancel", b"\x1b[B\x1b[B\r"), (b"Pulsar will:", b"q"),
                    (b"> Cancel", b"\r"), (b"What can go", b"\x03")])
                self.assertEqual(code, 130, output)
                decisions = [part.split("\x1b[?1049h", 1)[0] for part in output.split("\x1b[?1049l")
                             if "> Cancel" in part]
                self.assertEqual(len(decisions), 2)
                for decision in decisions:
                    # Check the first visible view, before moving the cursor.
                    screen = " ".join("\n".join(views(decision, rows, columns)[0]).split())
                    for label in ("Remove org/model from the cluster", "spark-2 and spark-3 (424 GiB)",
                                  "home of the model files on spark-1 (212 GiB)", "no verified archive",
                                  "downloading it again", "No archive is deleted", "> Cancel", "Show full plan"):
                        self.assertIn(label, screen)
                self.assertEqual((root / "pulsar.log").read_text().splitlines(),
                                 ["model files --json", "model budget --json", f"model purge {SPEC} --plan --json"])

    def test_shrinking_a_removal_on_go_ahead_allows_only_cancel_and_full_review(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"q", ready=b"navigate", rows=12, then=[
            (b"Download a model", b"\x1b[B" * 4 + b"\r"), (b"What can go", b"q"),
            (b"> Remove org/model", b"\r"), (b"Pulsar will:", b"q"),
            (b"> Cancel", b"\x1b[B"), (b"> Go ahead", (12, 44)), (b"> Cancel", b"\x03")])
        self.assertEqual(code, 130, output)
        self.assertIn("Approval unavailable", output)
        drawn = output[output.rindex("Approval unavailable"):]
        screen = views(drawn, 12, 44)[0]
        self.assertIn("> Cancel", screen)
        self.assertIn("  Show full plan", screen)
        self.assertNotIn("Go ahead", drawn)
        self.assertTrue(all("--json" in command for command in (root / "pulsar.log").read_text().splitlines()))

    def test_a_free_up_space_plan_prints_above_its_choices_with_the_cursor_on_cancel(self):
        root, script = self.fixture()
        code, output = self.drive(script, b"\x1b[B\x1b[B\x1b[B\x1b[B\r", ready=b"Look again", rows=30,
                                  then=[(b"> Remove org/model from the cluster", b"\x1b[B\r"), (b"> Cancel", b"\x1b"),
                                        (b"> Remove org/model from the cluster", b"\x1b"),
                                        (b"> Download a model", b"\x1b")])
        self.assertEqual(code, 0, output)
        plan = next(shot for shot in views(output, 30, 80) if "> Cancel" in shot)
        text = "\n".join(plan)
        for line in ("Remove org/model from spark-2 and spark-3", "Pulsar will:", "> Cancel", "  Go ahead"):
            self.assertIn(line, plan, text)
        self.assertLess(plan.index("Pulsar will:"), plan.index("> Cancel"))
        self.assertTrue(all(len(line) <= 80 for line in plan))
        commands = (root / "pulsar.log").read_text().splitlines()
        self.assertFalse([line for line in commands if "--json" not in line], commands)


if __name__ == "__main__":
    unittest.main()
