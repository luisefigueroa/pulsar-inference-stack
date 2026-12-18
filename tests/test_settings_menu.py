"""One-launch edits with local catalog fixtures and the Serve command doubles."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from model_library import catalog
from model_library.state import Store
from release_spec import launch_settings, serving
from scripts import settings_menu as editor
from scripts.terminal_format import TerminalWriter
from tests.test_cluster_menu import FORBIDDEN
from tests.test_launch_settings import cache, document, spec
from tests.test_serve_menu import HOME, NOTHING_RUNNING, ROOT, Harness, envelope, image_plan, prepare_plan, root_environment


def recipe():
    return spec("--max-model-len", "1024", "--max-num-seqs", "1", "--max-num-batched-tokens", "4",
                "--tool-call-parser", "example", "--enable-auto-tool-choice")


class Editor(unittest.TestCase):
    def setUp(self):
        self.selected = recipe()
        self.plan = {"spec_id": self.selected["spec_id"], "launch_controls": launch_settings.controls(self.selected),
                     "launch_defaults": dict(launch_settings.defaults(self.selected), api_port=8123,
                                             served_name="example/local")}

    def test_defaults_exact_units_and_only_supported_controls_on_narrow_screens(self):
        draft = {"context_tokens": 512, "kv_cache": cache(3544186880), "api_port": 8100, "prefix_caching": False}
        for width in (32, 44, 80):
            screens = []
            for colour in ("never", "always"):
                with mock.patch.dict(os.environ, PULSAR_COLOR=colour):
                    writer = TerminalWriter(width)
                    lines = []
                    for page in ("main", "advanced", "kv_cache", "tool_parser"):
                        for _, label, hint, *_ in editor.rows(self.plan, draft, page):
                            self.assertNotRegex(label, FORBIDDEN)
                            lines.extend(editor.card(writer, label, hint).split("\x1f"))
                    plain = re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(lines))
                    self.assertTrue(all(len(line) <= width for line in plain.splitlines()), plain)
                    screens.append(" ".join(plain.split()))
            self.assertEqual(*screens)
            for value in ("default 1,024 tokens", "this launch 512 tokens", "3,544,186,880 bytes",
                          "default automatic", "default 8123", "this launch 8100", "this launch off"):
                self.assertIn(value, screens[0])
            self.assertNotIn("Reasoning parser", screens[0])
            self.assertNotIn("Speculative decoding…", screens[0])
            self.assertIn("speculative decoding needs paired review", screens[0])

    def test_decoding_is_locked_without_a_pair_and_never_accepts_parameters(self):
        key = "speculative_decoding"
        self.plan["launch_defaults"][key] = "on"
        with self.assertRaisesRegex(ValueError, "locked"):
            editor.edit(self.plan, {}, key + ":1", "")
        with self.assertRaisesRegex(ValueError, "locked"):
            list(editor.rows(self.plan, {}, key))
        self.plan["launch_controls"] = {key: {"type": "mode", "choices": ["on", "off"]}}
        self.assertIn("open:advanced", [row[0] for row in editor.rows(self.plan, {}, "main")])
        self.assertEqual(list(editor.rows(self.plan, {}, "advanced"))[1:],
                         [("open:" + key, "Speculative decoding…", "default on")])
        self.assertEqual(list(editor.rows(self.plan, {}, key)),
                         [("back", "Back", ""), (key + ":0", "On", ""), (key + ":1", "Off", "")])
        draft = {}
        for action, text in ((key, "off"), (key, "5"), (key + ":1", "mtp"), (key + ":-1", ""),
                             (key + ":2", ""), ("draft_tokens", "5"), ("verification_alpha", "0.5")):
            with self.subTest(action=action, text=text), self.assertRaises(ValueError):
                editor.edit(self.plan, draft, action, text)
        self.assertEqual(draft, {})
        editor.edit(self.plan, draft, key + ":1", "")
        self.assertEqual(draft, {key: "off"})
        self.assertEqual(list(editor.rows(self.plan, draft, "advanced"))[1][2], "this launch off · default on")
        editor.edit(self.plan, draft, key + ":0", "")
        self.assertEqual(draft, {})

    def test_only_a_reviewed_context_unlocks_off_and_other_edits_can_restore_on(self):
        from release_spec import speculative_modes
        from scripts import serve_plan
        from tests.support.speculative_modes import on_spec, policy
        selected = on_spec()
        key = "speculative_decoding"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(speculative_modes, "ROOT", root))
        self.enterContext(mock.patch.dict(os.environ, PULSAR_RELEASES_ROOT="", PULSAR_OVERLAY_PATH=""))
        (root / "releases").mkdir()
        (root / "releases" / (selected["spec_id"] + ".json")).write_text(json.dumps(selected))
        (root / "policy").mkdir()
        (root / "policy/speculative-modes.json").write_text(json.dumps(policy(selected, {"context_tokens": 512})))
        plan = {"spec_id": selected["spec_id"], "blocked": []}
        row = {"serving_requirements": {"mutable_controls": True}}
        serve_plan.review_settings(plan, row, root, None, None, "a" * 64, from_home=True)
        self.assertEqual(plan["blocked"], [])
        self.assertEqual(plan["launch_defaults"][key], "on")
        draft = {"api_port": 8100}
        self.assertIs(editor.draft_plan(root, plan, draft), plan)
        self.assertNotIn(key, plan["launch_controls"])
        editor.edit(plan, draft, "context_tokens", "512")
        reviewed = editor.draft_plan(root, plan, draft)
        editor.edit(reviewed, draft, key + ":1", "")
        self.assertIn(key, editor.draft_plan(root, plan, draft)["launch_controls"])
        previous = Path(editor.review(root, plan, draft, root))
        with mock.patch.object(speculative_modes, "reviews_for", return_value={}):
            for edited in ({}, {"api_port": 8100}, {key: "off"}):
                revoked = editor.draft_plan(root, reviewed, edited)
                self.assertNotIn(key, revoked["launch_controls"])
                choices = list(editor.rows(revoked, edited, "advanced"))
                self.assertNotIn("open:" + key, [row[0] for row in choices])
                if key in edited:
                    self.assertIn(key + ":default", [row[0] for row in choices])
        editor.edit(reviewed, draft, "context_tokens", "256")
        conflict = editor.draft_plan(root, plan, draft)
        self.assertNotIn(key, conflict["launch_controls"])
        with self.assertRaisesRegex(ValueError, "speculative_decoding"):
            editor.review(root, plan, draft, root)
        self.assertEqual(draft, {"api_port": 8100, "context_tokens": 256, key: "off"})
        self.assertEqual(json.loads(previous.read_text()),
                         document(selected, api_port=8100, context_tokens=512, speculative_decoding="off"))
        choices = list(editor.rows(conflict, draft, "advanced"))
        self.assertNotIn("open:" + key, [row[0] for row in choices])
        restore = next(row for row in choices if row[1] == "Turn speculative decoding back on")
        self.assertIn("off lacks review", restore[2])
        editor.edit(conflict, draft, restore[0], "")
        self.assertEqual(draft, {"api_port": 8100, "context_tokens": 256})
        restored = Path(editor.review(root, plan, draft, root))
        self.assertEqual(json.loads(restored.read_text()), document(selected, api_port=8100, context_tokens=256))
        editor.edit(conflict, draft, "context_tokens", "2048")
        self.assertEqual(draft, {"api_port": 8100})

    def test_ready_launch_keeps_review_and_choices_together(self):
        from scripts import launch_review, release_consumer, serve_plan
        from scripts.terminal_format import screen_rows
        from tests.test_serve_plan import checked, Compose, NAMES, everything
        selected = serving.load_spec(ROOT / "releases" / (launch_settings.SHORT_SPEC + ".json"))
        site = release_consumer.overlay_for_spec(release_consumer.default_overlay(), selected)
        info = launch_review.review(selected, document(selected, api_port=8100), site, "a" * 64, NAMES.order)
        row = checked(spec_id=selected["spec_id"], home=HOME, local_state="ready")
        plan = Compose().plan(row, previews={"start": envelope({})})
        plan.update(launch_controls=info["launch_controls"], launch_settings=info, pending_checks=["preflight"],
                    review=serve_plan.review_identity(row, everything(row), NAMES))
        self.assertIn("preflight", serve_plan.render(plan, width=80))
        self.assertIn(("go", "Start model"), serve_plan.choices(plan))
        for width in (44, 80):
            brief = serve_plan.decision(plan, width=width)
            self.assertIn("8100", brief)
            self.assertIn("preflight", brief)
            self.assertIn(info["settings_id"][:12], brief)
            self.assertLessEqual(screen_rows(brief.rstrip(), width) + len(serve_plan.choices(plan)) + 3, 24, brief)

    def test_invalid_input_never_enters_the_draft(self):
        draft = {}
        for key, value in (("api_port", "65536"), ("kv_cache", "2GiB"), ("max_concurrency", "-1"),
                           ("context_tokens", "1025"), ("batch_tokens", "0"), ("served_name", "a\tb")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                editor.edit(self.plan, draft, key, value)
        self.assertEqual(draft, {})

    def test_missing_values_and_unsupported_controls_do_not_supply_numbers(self):
        selected = spec("--num-gpu-blocks-override", "128")
        plan = {"launch_controls": launch_settings.controls(selected), "launch_defaults": launch_settings.defaults(selected)}
        rows = {action: (label, hint, field) for action, label, hint, *field in editor.rows(plan, {}, "main")}
        self.assertNotIn("context_tokens", rows)
        self.assertNotIn("open:kv_cache", rows)
        self.assertEqual(rows["max_concurrency"][1], "engine default")
        self.assertEqual(rows["max_concurrency"][2][-1], "")

    def test_edited_review_is_private_and_combination_errors_leave_previous_review_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "releases").mkdir()
            (root / "releases" / (self.plan["spec_id"] + ".json")).write_text(json.dumps(self.selected))
            self.assertEqual(editor.review(root, self.plan, {}, root), "")
            draft = editor.edit(self.plan, {}, "kv_cache", "123456")
            previous = Path(editor.review(root, self.plan, draft, root))
            self.assertEqual(previous.stat().st_mode & 0o077, 0)
            editor.edit(self.plan, draft, "kv_cache:1", "")
            self.assertEqual(draft, {})
            editor.edit(self.plan, draft, "max_concurrency", "8")
            with self.assertRaisesRegex(ValueError, "max_concurrency"):
                editor.review(root, self.plan, draft, root)
            editor.edit(self.plan, draft, "batch_tokens", "32")
            current = Path(editor.review(root, self.plan, draft, root))
            self.assertNotEqual(previous, current)
            self.assertEqual(json.loads(previous.read_text()), document(self.selected, kv_cache=cache(123456)))
            self.assertEqual(json.loads(current.read_text()), document(self.selected, max_concurrency=8, batch_tokens=32))


OPEN = ["Change plan…", "Launch settings…"]


class ServeEditor(Harness):
    def setUp(self):
        super().setUp()
        self.selected = recipe()
        self.sid = self.selected["spec_id"]
        (self.root / "releases" / (self.sid + ".json")).write_text(json.dumps(self.selected))
        row = catalog.project(self.selected, Store(self.root / "state"), catalog_spec_ids={self.sid})
        self.entries(dict(row, home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("prepare-plan", envelope(dict(prepare_plan(("n0", "reuse")), spec_id=self.sid)))
        image = self.selected["source"]["image_repository"] + "@" + self.selected["recipe"]["image_digest"]
        self.fixture("image-plan", envelope(dict(image_plan((0, "ok")), model=self.sid, image=image)))
        self.fixture("start-plan", envelope({}))
        # Preserve the private input for comparison before Serve removes its temporary directory.
        binary = self.root / "pulsar"
        first, body = binary.read_text().split("\n", 1)
        binary.write_text(first + "\n" + r'''
previous=""
for word in "$@"; do
  if [ "$previous" = --settings-file ]; then cat "$word" >"$FIXTURES/edited.json"; fi
  previous=$word
done
''' + body)

    def serve(self, answers, *mode):
        self.answers = self.root / f"answers-{len(self.menus())}"
        result = self.run_menu(answers, *mode, "--selected-spec", self.sid, "--node", "n0",
                               PULSAR_MENU_PARENT="Home", COLUMNS="44", PULSAR_COLOR="never")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [])
        return result

    def test_combined_edits_cancel_reset_and_fresh_serve(self):
        result = self.serve([*OPEN, "API port…", "0", "API port…", "8100", "Context per request…", "512",
                             "Cache per GPU…", "Set bytes per GPU…", "123456", "Maximum concurrent requests…", "8",
                             "Review launch", "Advanced settings…", "Batch token budget…", "16",
                             "Tool parser…", "Off", "Automatic tool choice…", "Off", "Back", "Review launch",
                             *OPEN, "API port…", "8200", "Cancel", *OPEN, "Reset changes", "Review launch", "Cancel"])
        self.assertIn("65535", result.stderr)
        self.assertIn("max_concurrency", result.stderr)
        self.assertEqual(json.loads((self.fixtures / "edited.json").read_text()),
                         document(self.selected, api_port=8100, context_tokens=512, kv_cache=cache(123456),
                                  max_concurrency=8, batch_tokens=16, tool_parser={"enabled": False},
                                  automatic_tool_choice=False))
        self.serve(["Cancel"])
        starts = [line for line in self.commands() if line.startswith("start ")]
        self.assertEqual(["--settings-file" in line for line in starts], [False, True, False, False])
        self.assertFalse(any("--settings-file" in line for line in self.commands() if not line.startswith("start ")))
        self.assertEqual(list(self.root.glob("pulsar-serve.*")), [])
        self.assert_plain_choices()

    def test_cancel_and_explicit_defaults_leave_normal_serve_unchanged(self):
        self.serve([*OPEN, "Context per request…", "512", "esc",
                    *OPEN, "Context per request…", "1024", "Review launch", "Cancel"])
        self.assertFalse((self.fixtures / "edited.json").exists())
        self.assertEqual(sum(line.startswith("start ") for line in self.commands()), 2)

    def test_review_can_start_at_80_by_24_with_the_reviewed_id(self):
        from scripts import launch_review, release_consumer
        overlay = release_consumer.overlay_for_spec(release_consumer.default_overlay(), self.selected)
        topology = json.loads(self.topology.read_text())["topology_id"]
        review = launch_review.review(self.selected, document(self.selected, api_port=8100), overlay, topology, ["n0"])
        self.fixture("start-plan", envelope(dict(selected_spec_id=self.sid, spec_id=self.sid,
                                                launch_settings=review, settings_id=review["settings_id"],
                                                lifecycle_action="dry-run")), nth=2)
        self.fixture("start", rc=1)
        result = self.run_menu([*OPEN, "API port…", "8100", "Review launch", "Start model", "Back"],
                               "--selected-spec", self.sid, "--node", "n0", PULSAR_MENU_PARENT="Home",
                               COLUMNS="80", LINES="24", PULSAR_COLOR="never")
        starts = [line for line in self.ran() if line.startswith("start ")]
        self.assertEqual(len(starts), 1, result.stdout + result.stderr)
        self.assertIn("--settings-id " + review["settings_id"], starts[0])
        self.assertIn("--settings-file ", starts[0])

    def test_prepare_only_offers_no_launch_settings(self):
        self.serve(["Change plan…", "Back", "Cancel"], "--ready")
        self.assertNotIn("Launch settings…", self.menus()[1])
        self.assertFalse(any(line.startswith("start ") for line in self.commands()))


class BeforeStop(Harness):
    def check(self, args):
        # Only the planner is doubled here. The shared UI validates the complete command.
        return subprocess.run(["bash", "-c", r'''
set -eu
REPO_DIR=$PWD
. "$1"
shift
printf '%s\n' "$@" >"$FIXTURES/request"
python3() {
    [[ $1 = -m && $2 = scripts.serve_plan && $3 = before-stop ]] || return 1
    if [[ $* = *--preview-rc* ]]; then echo weights; else cat "$FIXTURES/request"; fi
}
spin() { shift; "$@"; }
check_start_before_stop plan
''', "_", str(ROOT / "scripts/ui.sh"), *args], env=root_environment(self.root),
                              cwd=self.root, capture_output=True, text=True, timeout=10)

    def test_only_start_rechecks_launch_settings(self):
        sid = "1" * 64
        settings = ["--settings-file", str(self.root / "launch settings.json"), "--settings-id", "a" * 64]
        for placement in ([], ["--node", "one"], ["--placement-nodes", "two,one"]):
            base = [sid, *placement]
            result = self.check([*base, *settings])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.commands()[-1], " ".join(["start", *base, *settings, "--dry-run", "--json"]))
            self.assertEqual((self.fixtures / "weights").read_text().splitlines()[-1], " ".join(base))

    def test_incomplete_or_unexpected_arguments_cannot_start_a_pre_stop_check(self):
        for extra in (["--settings-file", "file"], ["--settings-file", "file", "--settings-id", "a" * 64],
                      ["--settings-file", str(self.root), "--settings-id", "abc"],
                      ["--node", "one", "--replace"], ["--placement-nodes"]):
            with self.subTest(extra=extra):
                result = self.check(["1" * 64, *extra])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr, "")
        self.assertEqual(self.commands(), [])
