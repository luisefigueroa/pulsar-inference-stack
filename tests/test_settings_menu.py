"""One-launch edits with local catalog fixtures and the Serve command doubles."""
import io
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


class FlareEditor(Harness):
    def setUp(self):
        from scripts import serve_plan
        from tests.test_serving_requirements import Requirements
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, PULSAR_RELEASES_ROOT="", PULSAR_OVERLAY_PATH=""))
        fixture = Requirements()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        ring, self.names, self.live, self.row, self.prepare = fixture.grant_preview()
        self.topology.write_text(json.dumps(ring.topology))
        self.selected = fixture.spec
        self.sid = self.selected["spec_id"]
        self.topology_id = self.live["topology_id"]
        (self.root / "releases" / (self.sid + ".json")).write_text(json.dumps(self.selected))
        self.plan = self.compose()
        self.assertFalse(self.plan["blocked"])
        self.assertIn("go", dict(serve_plan.choices(self.plan)))

    def compose(self, path=None, preview=None, *, from_home=True):
        from scripts import serve_plan
        plan = serve_plan.compose(self.row, [self.row], names=self.names, inventory=self.live,
                                  previews={"prepare": envelope(self.prepare), "start": preview})
        plan.update(review=serve_plan.review_identity(self.row, [self.row], self.names),
                    membership={"id": self.topology_id})
        serve_plan.review_settings(plan, self.row, self.root, path, preview, self.topology_id, from_home=from_home)
        return plan

    def preview(self, draft):
        from scripts import launch_review
        entry = launch_review.site_entry(self.selected, self.root)
        info = launch_review.review(self.selected, document(self.selected, **draft), entry, self.topology_id,
                                    self.names.order, 29800, api_auth=True)
        return envelope(dict(selected_spec_id=self.sid, spec_id=info["effective_spec_id"],
                             api_port=info["resolved"]["api_port"], lifecycle_action="dry-run",
                             settings_id=info["settings_id"], launch_settings=info))

    def test_cache_modes_and_numeric_units_follow_the_controls(self):
        draft = {}
        main = {action: title for action, title, *_ in editor.rows(self.plan, draft, "main")}
        self.assertEqual(set(main), {"cancel", "max_concurrency", "open:kv_cache", "api_port", "reset", "review"})
        self.assertEqual(main["open:kv_cache"], "Shared cache…")
        actions = {title: action for action, title, *_ in editor.rows(self.plan, draft, "kv_cache")}
        self.assertNotIn("Set bytes per GPU…", actions)
        for mode in ("context", "concurrency", "memory"):
            editor.edit(self.plan, draft, actions[f"Use {mode} mode"], "")
            self.assertEqual(draft, {} if mode == "memory" else {"kv_cache": {"mode": mode}})
        for key, text in (("kv_cache", "0"), ("kv_cache", "2147483648"), ("kv_cache", "2GiB"),
                          ("kv_cache:-1", ""), ("kv_cache:2", "123"), ("max_concurrency", "33"),
                          ("served_name", "alias"), ("context_tokens", "1024"), ("api_port", "65536"),
                          ("api_port", "29800")):
            with self.subTest(key=key, text=text), self.assertRaises(ValueError):
                editor.edit(self.plan, draft, key, text)
        self.assertEqual(draft, {})
        editor.edit(self.plan, draft, actions["Set shared tokens…"], "8192")
        self.assertEqual(draft, {"kv_cache": {"mode": "shared_tokens", "tokens": 8192}})
        _, _, hint, header, current = list(editor.rows(self.plan, draft, "kv_cache"))[-1]
        self.assertIn("draft storage", hint)
        self.assertIn("tokens", header)
        self.assertEqual(current, "8192")
        editor.edit(self.plan, draft, actions["Use default"], "")
        self.assertEqual(draft, {})

    def test_review_binds_start_and_keeps_grants_separate(self):
        from scripts import serve_plan, serve_recovery
        draft = {"max_concurrency": 8, "kv_cache": {"mode": "shared_tokens", "tokens": 8192}, "api_port": 8100}
        path = editor.review(self.root, self.plan, draft, self.root)
        preview = self.preview(draft)
        with mock.patch.dict(os.environ, MASTER_PORT="8100"):
            plan = self.compose(path, preview)
        self.assertEqual(plan["launch_settings"], preview["result"]["launch_settings"])
        self.assertNotIn("preview_only", plan["launch_settings"])
        self.assertEqual(set(dict(serve_plan.choices(plan))), {"cancel", "go", "ready", "change", "details"})
        prepare, start = plan["steps"]
        self.assertTrue(prepare["authority"])
        self.assertEqual(len(prepare["facts"]["flare_grants"]), 2)
        self.assertNotIn("--settings-file", prepare["command"])
        ready = serve_plan.prepare_only(plan)
        self.assertEqual(ready["steps"], [prepare])
        self.assertNotIn("launch_settings", ready)
        command = [self.sid, "--settings-file", path, "--settings-id", preview["result"]["settings_id"]]
        self.assertEqual(start["command"], ["./pulsar", "start", *command])
        self.assertEqual(serve_recovery.reviewed_start(plan, [], root=self.root), command)
        for render in (serve_plan.render, serve_plan.decision):
            for width in (32, 44, 80):
                screen = render(plan, width=width)
                self.assertTrue(all(len(line) <= width for line in screen.splitlines()), screen)
                text = " ".join(screen.split())
                for part in ("Shared cache", "8,192 tokens", "8100", "private API key", "10001"):
                    self.assertIn(part, text)
                for part in ("preview only", "Cache per GPU", "without a key", "No API key required"):
                    self.assertNotIn(part, text)

    def test_legacy_preview_cannot_run_any_step(self):
        from scripts import serve_plan
        draft = {"api_port": 8100}
        preview = self.preview(draft)
        preview["result"]["preview_only"] = True
        plan = self.compose(editor.review(self.root, self.plan, draft, self.root), preview)
        self.assertIn("preview only", " ".join(plan["blocked"]))
        self.assertEqual(set(dict(serve_plan.choices(plan))), {"cancel", "change", "details"})
        with self.assertRaises(ValueError):
            serve_plan.prepare_only(plan)
        saved = self.root / "preview.json"
        saved.write_text(json.dumps(plan))
        for args in (["steps"], ["command", "--step", "0"], ["command", "--step", "1"], ["stop-request"]):
            with mock.patch("sys.stderr", io.StringIO()) as error, mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(serve_plan.main([*args, "--repo-root", str(self.root), "--plan", str(saved)]), 2)
                self.assertIn("No step can run", error.getvalue())
                self.assertEqual(out.getvalue(), "")

    def test_missing_or_untrusted_preview_never_restores_runnable_defaults(self):
        from scripts import serve_plan
        draft = {"api_port": 8100}
        path = editor.review(self.root, self.plan, draft, self.root)
        bad = self.preview(draft)
        bad["result"]["launch_settings"]["api_auth"] = False
        wrong_port = self.preview(draft)
        wrong_port["result"]["api_port"] = 8000
        for preview in (None, bad, wrong_port, self.preview({"api_port": 8123})):
            plan = self.compose(path, preview)
            self.assertTrue(plan["blocked"])
            self.assertNotIn("launch_settings", plan)
            self.assertEqual(set(dict(serve_plan.choices(plan))), {"cancel", "change", "details"})

    def test_default_launch_rejects_a_stale_or_incompatible_preview(self):
        from scripts import serve_plan
        for preview in (envelope(dict(lifecycle_action="dry-run", preview_only=True)),
                        envelope(dict(lifecycle_action="start")), envelope(dict(api_port=8000.0)),
                        envelope(dict(api_port=8100)), self.preview({"api_port": 8123})):
            plan = self.compose(preview=preview)
            self.assertTrue(plan["preview_only"])
            self.assertTrue(plan["blocked"])
            self.assertFalse({"go", "ready"} & dict(serve_plan.choices(plan)).keys())
        self.row["serving_requirements"]["mutable_controls"] = []
        plan = self.compose()
        self.assertTrue(plan["blocked"])
        self.assertNotIn("go", dict(serve_plan.choices(plan)))

    def test_flare_stop_needs_separate_review_and_busy_ports_block_the_entire_plan(self):
        from scripts import serve_plan
        from tests.test_ring_saved_readers import KEYS
        from tests.test_serve_plan import start_blocked
        from tests.test_services_menu import service
        self.live["services"] = [service("1" * 64, keys=KEYS)]
        draft = {"api_port": 8100}
        path = editor.review(self.root, self.plan, draft, self.root)
        for settings, preview in ((None, envelope({})), (path, self.preview(draft))):
            plan = self.compose(settings, preview)
            self.assertEqual([step["kind"] for step in plan["steps"]], ["prepare", "stop", "start"])
            self.assertTrue(plan["steps"][1]["authority"])
            self.assertNotIn("--settings-file", plan["steps"][1]["command"])
            self.assertNotIn("--replace", plan["steps"][2]["command"])
            unreviewed = self.compose(settings, preview, from_home=False)
            self.assertIn("Serve from Home", " ".join(unreviewed["blocked"]))
            refused = start_blocked("port_in_use")
            refused["error"].update(preview["result"])
            busy = self.compose(settings, refused)
            self.assertIn("A port is busy", " ".join(busy["blocked"]))
            self.assertIn("API port 8000 → 8100" if settings else "Blocked",
                          " ".join(serve_plan.render(busy, width=44).split()))
            for blocked in (unreviewed, busy):
                self.assertFalse({"go", "ready"} & dict(serve_plan.choices(blocked)).keys())

    def test_site_port_is_reviewed_and_invalidated_by_a_change_even_without_an_editor_file(self):
        from scripts import release_consumer, serve_plan, serve_recovery
        overlay = release_consumer.default_overlay()
        overlay["defaults"]["port"] = 8100
        path = self.root / release_consumer.OVERLAY_FILENAME
        path.write_text(json.dumps(overlay))
        reviewed = self.compose(preview=envelope(dict(api_port=8100)))
        self.assertFalse(reviewed["blocked"])
        self.assertIn("go", dict(serve_plan.choices(reviewed)))
        self.assertEqual(serve_recovery.reviewed_start(reviewed, [], root=self.root), [self.sid])
        for render in (serve_plan.render, serve_plan.decision):
            self.assertIn("API port 8100", render(reviewed, width=44))
        overlay["defaults"]["port"] = 29800
        path.write_text(json.dumps(overlay))
        with self.assertRaisesRegex(ValueError, "site settings changed"):
            serve_recovery.reviewed_start(reviewed, [], root=self.root)
        blocked = self.compose()
        self.assertIn("rendezvous port", " ".join(blocked["blocked"]))
        self.assertFalse({"go", "ready"} & dict(serve_plan.choices(blocked)).keys())

    def test_selected_nondefault_cache_can_start_without_an_editor_file(self):
        from scripts import serve_plan
        extended, _ = launch_settings.resolve(self.selected, document(self.selected, kv_cache={"mode": "context"}))
        sid = extended["spec_id"]
        (self.root / "releases" / (sid + ".json")).write_text(json.dumps(extended))
        row = catalog.project(extended, Store(self.root / "state"), catalog_spec_ids={sid})
        plan = serve_plan.compose(row, [row], names=self.names, inventory=self.live)
        self.assertTrue(row["start_supported"])
        self.assertIsNone(row["start_unsupported_reason"])
        serve_plan.review_settings(plan, row, self.root, None, None, self.topology_id, from_home=True)
        self.assertFalse(plan["blocked"])
        self.assertIn("go", dict(serve_plan.choices(plan)))
        self.assertIn("Shared cache context mode", serve_plan.render(plan, width=44))
        self.assertEqual(plan["steps"][-1]["command"], ["./pulsar", "start", sid])

    def prepare_menu(self):
        from tests.test_serve_menu import changes
        record, minutes, kept = changes()
        self.save_changes(dict(record, topology_id=self.topology_id), minutes, kept)
        self.entries(self.row)
        self.inventory(self.live)
        self.fixture("prepare-plan", envelope(self.prepare))
        image = image_plan(*[(i, "ok") for i in range(4)])
        image.update(model=self.sid, image=self.selected["source"]["image_repository"] + "@" + self.row["image"]["digest"],
                     mode="pull-exact-digest", topology_id=self.topology_id, preview=True, state="ok",
                     selected_spec_id=self.sid, effective_spec_id=self.sid, target_ranks=[])
        self.fixture("image-plan", envelope(image))
        self.fixture("start-plan", envelope({}))
        preview = self.preview({"kv_cache": {"mode": "shared_tokens", "tokens": 8192}, "api_port": 8100})
        self.fixture("start-plan", preview, nth=2)
        return preview["result"]["settings_id"]

    def test_serve_runs_the_reviewed_settings_only_after_a_separate_grant(self):
        review = self.prepare_menu()
        self.fixture("start", rc=1)
        result = self.run_menu([*OPEN, "Shared cache…", "Set shared tokens…", "8192", "API port…", "8100",
                                "Review launch", "Start model", "Grant read access", "Back"],
                               "--selected-spec", self.sid, PULSAR_MENU_PARENT="Home", COLUMNS="44", PULSAR_COLOR="never")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn(["Review Flare permissions", "Cancel", "Grant read access"], self.menus())
        self.assertEqual(len(self.ran()), 2, result.stdout + result.stderr)
        prepare, start = self.ran()
        self.assertEqual(prepare, f"model prepare {self.sid} --grant-flare-access --yes")
        self.assertRegex(start, rf"^start {self.sid} --settings-file .+ --settings-id {review}$")

    def test_serve_can_preview_shared_tokens_then_reset_before_any_action(self):
        self.prepare_menu()
        result = self.run_menu([*OPEN, "Shared cache…", "Set shared tokens…", "8192", "API port…", "8100",
                                "Review launch", *OPEN, "Reset changes", "Review launch", "Cancel"],
                               "--selected-spec", self.sid, PULSAR_MENU_PARENT="Home", COLUMNS="44", PULSAR_COLOR="never")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Shared cache", [menu[0] for menu in self.menus()])
        self.assertIn("8,192 tokens", " ".join(result.stdout.split()))
        self.assertNotIn("preview only", " ".join(result.stdout.split()))
        self.assertIn("Start model", self.menus()[-1])
        self.assertEqual(sum("Start model" in menu for menu in self.menus()), 3)
        self.assertEqual(self.ran(), [])
        starts = [line for line in self.commands() if line.startswith("start ")]
        self.assertEqual(["--settings-file" in line for line in starts], [False, True, False])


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
