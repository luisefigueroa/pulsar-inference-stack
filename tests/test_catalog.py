"""Saved catalog views remain distinct from live verification and serving."""
import copy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.catalog import archive_fact, argument_groups, combined_observation, entries, render, age_seconds
from model_library.node_names import NodeNames
from model_library.state import Store, view_key
from model_library.integrity import StorageError
from release_spec import pretty_json_bytes
from scripts.terminal_format import TerminalWriter
from tests.support.contract_output import assert_document_kind


def stop_runner(root, *, apply=(0,), preview=0, machines=()):
    """Install a double for the lifecycle action, keeping the real menu review."""
    script = root / "scripts/stop-reviewed.sh"
    script.parent.mkdir(exist_ok=True)
    log = root / "reviews"
    script.write_text('''#!/usr/bin/env python3
from pathlib import Path
import json, sys
log = Path(__file__).resolve().parents[1] / "reviews"
index = log.read_text().count('"apply"') if log.exists() else 0
with log.open("a") as stream:
    print(json.dumps(sys.argv[1:]), file=stream)
if sys.argv[1] == "preview":
    if sys.argv[2] in ("--reference", "--blocked-plan"):
        (log.parent / "stop-selection.json").write_bytes(Path(sys.argv[3]).read_bytes())
    if PREVIEW:
        sys.exit(PREVIEW)
    if MACHINES:
        print("machines", sys.argv[-1][:12], sep="\\t")
        for number, host in enumerate(MACHINES, 1):
            print(format(number, "064x"), f"fixture:{number}", host, f"Stop on {host}? Model files are kept.", sep="\\t")
        sys.exit(0)
    print(format(index, "064x"))
    print(f"Stop the service on machine-{index}? Model files, pins and archives are kept.")
    sys.exit(0)
sys.exit(APPLY[index])
'''.replace("PREVIEW", str(preview)).replace("APPLY", repr(apply)).replace("MACHINES", repr(machines)))
    script.chmod(0o700)
    return log


class Catalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"; self.repo.mkdir()
        self.store = Store(self.root / "state")
        self.now = datetime(2026, 9, 5, 1, tzinfo=timezone.utc)

    def add_spec(self, guarded=False, historical=False, speculative=False):
        from release_spec.tests.test_serving_guard import FIXTURES, guarded as with_guard
        if historical:
            # A schema-1 record: readable and stoppable, never started.
            helper = runpy.run_path(str(ROOT / "tests/test_release_contribution.py"))["make_contribution"]
            spec, _, _, _ = helper(self.root / "fixture")
        elif speculative:
            # A schema-3 spec requiring the target and a draft snapshot.
            from tests.test_container_runtime import fixture
            spec = fixture(speculative=True)[0]
        else:
            # A schema-2 spec; guarded adds a serving guard to recipe.container.
            spec = json.loads((FIXTURES / "spec.json").read_text())
            if guarded:
                spec = with_guard(spec)
        (self.repo / "releases").mkdir(exist_ok=True)
        (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        return spec

    def observe(self, spec, **fields):
        self.store.put("observations", spec["spec_id"], {"schema_version": 1,
            "kind": "pulsar-saved-observation", "spec_id": spec["spec_id"],
            "checked_at": "2026-09-05T00:00:00Z", **fields})

    def show(self, rows, *, details=False, width=80, location="configured", names=None):
        output = io.StringIO()
        render(rows, details=details, writer=TerminalWriter(width=width, stream=output),
               names=names or NodeNames({"node-a": "spark-1"}), location=location, now=self.now)
        return output.getvalue()

    def test_empty_catalog_does_not_create_state(self):
        self.assertEqual(entries(self.repo, self.store), [])
        self.assertFalse(self.store.root.exists())
        output = io.StringIO(); render([], writer=TerminalWriter(stream=output))
        self.assertIn("catalog is empty", output.getvalue())
        self.assertIn("Specs appear when the maintainer publishes them under releases/.", output.getvalue())

    def test_catalog_spec_without_files_stays_unknown(self):
        self.add_spec()
        with patch("subprocess.run", side_effect=AssertionError("catalog must not probe")):
            row = entries(self.repo, self.store, now=self.now)[0]
        self.assertEqual(row["local_state"], "unknown")
        self.assertEqual(row["archive_state"], "unknown")
        self.assertIsNone(row["checked_at"])
        self.assertFalse(self.store.root.exists())

    def test_blocker_text_names_the_snapshot_once_and_each_rank_with_its_node(self):
        from model_library.catalog import blocker_text
        from model_library.node_names import NodeNames
        names = NodeNames({"node-a": "spark-1", "node-b": "spark-2"})
        row = {"snapshots": {"target": {"snapshot_manifest_id": "m-target"},
                             "draft": {"snapshot_manifest_id": "m-draft"}},
               "prepared_copies": [{"rank": 0, "node_id": "node-a", "snapshot_manifest_id": "m-target"},
                                   {"rank": 0, "node_id": "node-b", "snapshot_manifest_id": "m-draft"}]}
        message = "required prepared copy is missing or placement changed"
        self.assertEqual(blocker_text(f"target: required snapshot target: rank 0: {message}", row, names),
                         f"target snapshot · rank 0 (copy recorded on spark-1): {message}")
        self.assertEqual(blocker_text(f"draft: required snapshot draft: rank 0: {message}", row, names),
                         f"draft snapshot · rank 0 (copy recorded on spark-2): {message}")
        # A rank without a copy record is not given a guessed node.
        self.assertEqual(blocker_text(f"target: required snapshot target: rank 1: {message}", row, names),
                         f"target snapshot · rank 1 (no recorded copy): {message}")
        # Schema-2 blockers name the snapshot once, without the aggregate label.
        schema2 = {"prepared_copies": [{"rank": 0, "node_id": "node-a"}]}
        self.assertEqual(blocker_text(f"required snapshot target: rank 0: {message}", schema2, names),
                         f"target snapshot · rank 0 (copy recorded on spark-1): {message}")
        self.assertEqual(blocker_text("node-a: files missing", row, names), "spark-1: files missing")
        self.assertEqual(blocker_text("files missing", row, names), "files missing")

    def test_models_and_bare_status_show_the_same_list(self):
        import pty
        env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "CLUSTER_", "GUM"))}
        env.update(COLUMNS="80", PULSAR_MODEL_LIBRARY_DIR=str(self.store.root), TERM="dumb",
                   PYTHONDONTWRITEBYTECODE="1")
        listed = subprocess.run([str(ROOT / "pulsar"), "models", "list"], env=env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        # status without a spec: the same list, then how to check one spec live.
        status = subprocess.run([str(ROOT / "pulsar"), "status"], env=env, text=True, capture_output=True, timeout=60)
        self.assertEqual(status.stdout, listed.stdout + "\nSelect a spec for a live check: ./pulsar status <spec_id>\n")
        # On a terminal without Gum, pulsar models shows the list instead of refusing.
        primary, secondary = pty.openpty()
        try:
            browse = subprocess.run([str(ROOT / "pulsar"), "models"], env=env, stdin=secondary, text=True,
                                    capture_output=True, timeout=60)
        finally:
            os.close(primary); os.close(secondary)
        self.assertEqual(browse.returncode, 0, browse.stderr)
        self.assertEqual(browse.stdout, listed.stdout)
        self.assertEqual(browse.stderr, "warning: the catalog menu needs Gum on this terminal; showing pulsar models list\n")

    def test_models_list_and_show_print_the_document_the_contract_names(self):
        spec = self.add_spec()
        env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "CLUSTER_", "GUM"))}
        env.update(PULSAR_MODEL_LIBRARY_DIR=str(self.store.root), PULSAR_DOCKER="/bin/false", PULSAR_SSH="/bin/false",
                   PYTHONDONTWRITEBYTECODE="1")
        # A fixture catalog and an empty fixture store; the command reads nothing else.
        roots = ["--repo-root", str(self.repo), "--state-root", str(self.store.root)]

        def models(*args):
            return subprocess.run([str(ROOT / "pulsar"), "models", *args, "--json", *roots], env=env, text=True,
                                  capture_output=True, timeout=60)
        for operation, args in (("models.list", ["list"]), ("models.show", ["show", spec["spec_id"]])):
            with self.subTest(operation=operation):
                result = models(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                document = json.loads(result.stdout)
                assert_document_kind(self, operation, document)
                self.assertEqual([row["spec_id"] for row in document["entries"]], [spec["spec_id"]])
        # A spec the catalog does not hold: an error line and exit 2, and no document.
        absent = models("show", "f" * 64)
        self.assertEqual((absent.returncode, absent.stdout), (2, ""), absent.stderr)
        self.assertIn("error", absent.stderr)
        self.assertFalse(self.store.root.exists())

    def test_copy_records_show_when_they_were_verified(self):
        from model_library.catalog import blocker_text, _details
        from model_library.node_names import NodeNames
        from scripts.terminal_format import TerminalWriter
        names = NodeNames({"node-a": "spark-1"})
        now = datetime(2026, 10, 12, tzinfo=timezone.utc)
        copy = {"rank": 0, "node_id": "node-a", "path": "/copies/rank-0", "pinned": False,
                "verified_at": "2026-10-10T00:00:00Z"}
        row = {"prepared_copies": [copy]}
        message = "required prepared copy is missing or placement changed"
        # A copy's age can be weighed against the check's age.
        self.assertEqual(blocker_text(f"required snapshot target: rank 0: {message}", row, names, now),
                         f"target snapshot · rank 0 (copy recorded on spark-1, verified 2 days ago): {message}")
        # An unreadable time is left out rather than guessed.
        row = {"prepared_copies": [{**copy, "verified_at": "not a time"}]}
        self.assertEqual(blocker_text(f"required snapshot target: rank 0: {message}", row, names, now),
                         f"target snapshot · rank 0 (copy recorded on spark-1): {message}")
        out = io.StringIO()
        detail = {"spec_id": "a" * 64, "snapshot_revision": "b" * 40, "snapshot_manifest_id": "c" * 64,
                  "image": {"digest": "sha256:" + "d" * 64}, "engine_args": [],
                  "home": {"node_id": "node-a", "path": "/homes/model", "verified_at": "2026-10-11T00:00:00Z"},
                  "prepared_copies": [copy]}
        _details(TerminalWriter(width=80, stream=out), detail, names, 13, now)
        self.assertIn("Home         spark-1 · verified 1 day ago", out.getvalue())
        self.assertIn("rank 0  spark-1 · not pinned · verified 2 days ago", out.getvalue())

    def test_snapshot_blockers_survive_json_key_reordering(self):
        from tests.test_container_runtime import fixture
        spec = fixture(speculative=True)[0]
        (self.repo / 'releases').mkdir()
        (self.repo / 'releases' / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        members = {name: {'local_state': 'missing', 'archive_state': 'unknown',
                          'prepared': {'verified': 0, 'required': 1}, 'blockers': ['files missing']}
                   for name in ('target', 'draft')}
        aggregate = combined_observation(members)
        reordered = json.loads(json.dumps(members, sort_keys=True))
        self.assertEqual(list(reordered), ['draft', 'target'])
        self.assertEqual(combined_observation(reordered), aggregate)
        # Accept either historical order; persistence sorts only object keys.
        for blockers in (aggregate['blockers'], list(reversed(aggregate['blockers']))):
            with self.subTest(blockers=blockers):
                self.observe(spec, **{**aggregate, 'blockers': blockers})
                path = self.store.root / 'observations' / f"{spec['spec_id']}.json"
                original = path.read_bytes()
                row, = entries(self.repo, self.store, now=self.now)
                self.assertEqual(row['local_state'], 'missing')
                self.assertEqual(row['blockers'], blockers)
                self.assertEqual(path.read_bytes(), original)
        for changes in ({'local_state': 'ready'}, {'prepared': {'verified': 2, 'required': 2}},
                        {'blockers': aggregate['blockers'][:-1]},
                        {'blockers': aggregate['blockers'] + [aggregate['blockers'][0]]},
                        {'blockers': ['different blocker']}, {'blockers': [None]}):
            with self.subTest(changes=changes):
                self.observe(spec, **{**aggregate, **changes})
                with self.assertRaisesRegex(StorageError, 'saved aggregate disagrees'):
                    entries(self.repo, self.store, now=self.now)

    def test_nullable_state_and_review_are_visible_without_gating(self):
        spec = self.add_spec()
        spec["state"] = None
        spec["review"] = None
        (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(
            pretty_json_bytes(spec))
        row = entries(self.repo, self.store, now=self.now)[0]
        self.assertIsNone(row["state"])
        self.assertIsNone(row["review"])
        # Unset metadata adds no rows; set metadata is shown as written.
        for details in (False, True):
            text = self.show([row], details=details)
            self.assertNotIn("not specified", text)
            self.assertNotRegex(text, r"(?m)^  (State|Review) ")
        spec["state"] = "released"
        spec["review"] = {"status": "validated", "reviewer": "example-reviewer",
                          "reviewed_at": "2026-09-03T00:00:00Z"}
        (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        text = self.show(entries(self.repo, self.store, now=self.now))
        self.assertRegex(text, r"(?m)^  State +released \(maintainer label, not a test result\)$")
        self.assertRegex(text, r"(?m)^  Review +validated$")

    def test_explicit_missing_differs_from_unknown(self):
        spec = self.add_spec()
        self.observe(spec, local_state="missing", archive_state="missing", blockers=["No home was found."])
        row = entries(self.repo, self.store, now=self.now)[0]
        self.assertEqual(row["local_state"], "missing")
        self.assertEqual(row["archive_state"], "missing")
        self.assertEqual(row["observation_age_seconds"], 3600)
        self.assertEqual(row["blockers"], ["No home was found."])

    def test_prepared_observation_is_not_live_service_status(self):
        spec = self.add_spec()
        self.observe(spec, local_state="ready", archive_state="verified")
        row = entries(self.repo, self.store, now=self.now)[0]
        text = self.show([row])
        self.assertRegex(text, r"(?m)^  Files +prepared on every serving node \(checked 1 hour ago\)$")
        self.assertTrue(" ".join(text.split()).endswith("start rechecks everything."), text)
        self.assertNotIn("running", text)
        self.assertNotIn("running", row)

    def test_known_home_and_archive_do_not_imply_current_health(self):
        spec = self.add_spec(historical=True); manifest = spec["identity"]["snapshot_manifest"]["manifest_id"]
        home = {"schema_version": 1, "kind": "pulsar-home", "snapshot_manifest_id": manifest,
            "node_id": "node-a", "hub_path": "/nonexistent/home", "path": "/nonexistent/home/snapshot",
            "verification": {"snapshot_manifest_id": manifest}, "verified_at": "2026-09-05T00:00:00Z"}
        self.store.put("homes", manifest, home)
        view = {**home, "kind": "pulsar-prepared-view", "spec_id": spec["spec_id"],
            "topology_id": "c" * 64, "rank": 0, "pinned": True, "is_home_view": True}
        self.store.put("views", view_key(spec["spec_id"], "node-a"), view)
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest,
            "verified": True, "verified_at": "2026-09-04T01:00:00Z"})
        row = entries(self.repo, self.store, now=self.now)[0]
        self.assertEqual(row["local_state"], "unknown")
        self.assertEqual(row["archive_state"], "unknown")
        self.assertTrue(row["prepared_copies"][0]["pinned"])
        self.assertEqual(row["archive_age_seconds"], 86400)

    def put_view(self, spec_id, node_id, rank, manifest, home_view=False):
        """A validated prepared-copy record of SPEC_ID for MANIFEST on NODE_ID."""
        hub = f"/fixture/{node_id}/{spec_id[:8]}-{manifest[:8]}"
        record = {"schema_version": 1, "kind": "pulsar-prepared-view", "snapshot_manifest_id": manifest,
                  "node_id": node_id, "hub_path": hub, "path": hub + "/snapshot",
                  "verification": {"snapshot_manifest_id": manifest}, "verified_at": "2026-09-05T00:00:00Z",
                  "spec_id": spec_id, "topology_id": "c" * 64, "rank": rank, "pinned": False,
                  "is_home_view": home_view}
        self.store.put("views", view_key(spec_id, node_id, manifest), record)
        return record

    def test_other_specs_prepared_copies_of_the_same_snapshot_are_listed_apart(self):
        from release_spec.serving import identity_fields
        spec = self.add_spec()
        manifest = identity_fields(spec)["snapshot_manifest"]["manifest_id"]
        own = self.put_view(spec["spec_id"], "node-a", 0, manifest, home_view=True)
        # Another spec's copies of this snapshot, saved out of order, and of another snapshot.
        later = self.put_view("f" * 64, "node-a", 0, manifest)
        first_b = self.put_view("0" * 64, "node-b", 1, manifest)
        first_a = self.put_view("0" * 64, "node-a", 1, manifest)
        first_rank0 = self.put_view("0" * 64, "node-c", 0, manifest)
        self.put_view("f" * 64, "node-b", 0, "9" * 64)
        with patch("subprocess.run", side_effect=AssertionError("catalog must not probe")):
            row = entries(self.repo, self.store, now=self.now)[0]
        self.assertEqual(row["prepared_copies"], [own])
        self.assertEqual(row["other_specs_prepared_copies"], [first_rank0, first_a, first_b, later])
        # Neither other spec is published under releases/.
        self.assertEqual(row["other_prepared_specs_in_catalog"], [])
        # The spec's own record of another snapshot is still refused.
        self.put_view(spec["spec_id"], "node-b", 0, "9" * 64)
        with self.assertRaisesRegex(StorageError, "prepared-copy record differs"):
            entries(self.repo, self.store, now=self.now)

    def test_other_specs_in_the_catalog_are_told_from_specs_outside_it(self):
        from model_library.catalog import project
        from release_spec.serving import identity_fields
        spec, guarded = self.add_spec(), self.add_spec(guarded=True)
        manifest = identity_fields(spec)["snapshot_manifest"]["manifest_id"]
        self.assertEqual(identity_fields(guarded)["snapshot_manifest"]["manifest_id"], manifest)
        # A catalog spec and two specs started from spec files outside releases/.
        self.put_view(guarded["spec_id"], "node-a", 0, manifest)
        self.put_view("0" * 64, "node-b", 0, manifest)
        self.put_view("f" * 64, "node-c", 0, manifest)
        rows = {row["spec_id"]: row for row in entries(self.repo, self.store, now=self.now)}
        self.assertEqual(rows[spec["spec_id"]]["other_prepared_specs_in_catalog"], [guarded["spec_id"]])
        self.assertEqual(rows[guarded["spec_id"]]["other_prepared_specs_in_catalog"], [])
        self.assertEqual(len(rows[spec["spec_id"]]["other_specs_prepared_copies"]), 3)
        # One selected spec is still judged against the whole catalog.
        selected = entries(self.repo, self.store, spec_id=spec["spec_id"], now=self.now)[0]
        self.assertEqual(selected["other_prepared_specs_in_catalog"], [guarded["spec_id"]])
        # Without the catalog's spec IDs, membership is unknown, not absent.
        self.assertIsNone(project(spec, self.store, now=self.now)["other_prepared_specs_in_catalog"])
        self.assertEqual(project(spec, self.store, now=self.now, catalog_spec_ids={"f" * 64, "0" * 64, spec["spec_id"]})
                         ["other_prepared_specs_in_catalog"], ["0" * 64, "f" * 64])

    def test_other_specs_copies_of_any_required_snapshot_are_listed(self):
        from release_spec.serving import required_snapshots
        spec = self.add_spec(speculative=True)
        manifests = {name: model["snapshot_manifest"]["manifest_id"]
                     for name, model in required_snapshots(spec).items()}
        target = self.put_view("0" * 64, "node-a", 0, manifests["target"])
        draft = self.put_view("0" * 64, "node-b", 0, manifests["draft"])
        self.put_view("0" * 64, "node-c", 0, "9" * 64)
        row = entries(self.repo, self.store, now=self.now)[0]
        self.assertEqual(row["prepared_copies"], [])
        self.assertEqual(row["other_specs_prepared_copies"], [target, draft])
        self.assertEqual([member["prepared_copies"] for member in row["snapshots"].values()], [[], []])
        # JSON readers of the catalog get the field too.
        output = io.StringIO()
        from model_library import catalog
        with patch("sys.stdout", output):
            self.assertEqual(catalog.main(["show", spec["spec_id"], "--json", "--repo-root", str(self.repo),
                                           "--state-root", str(self.store.root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["entries"][0]["other_specs_prepared_copies"], [target, draft])

    def test_withdrawal_reason_visible_without_hiding_recipe(self):
        spec = self.add_spec()
        spec["review"] = {"status": "withdrawn", "reviewer": "example-reviewer",
                          "reviewed_at": "2026-09-03T00:00:00Z", "reason": "Later testing found inconsistent answers."}
        (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        rows = entries(self.repo, self.store)
        self.assertEqual(len(rows), 1)
        output = io.StringIO(); render(rows, writer=TerminalWriter(stream=output))
        self.assertIn("Later testing found inconsistent answers", output.getvalue())
        self.assertIn("Exact serving remains possible", output.getvalue())

    def test_historical_spec_stays_listed_and_says_start_is_unsupported(self):
        spec = self.add_spec(historical=True)
        row = entries(self.repo, self.store)[0]
        self.assertEqual((row["start_supported"], row["start_unsupported_reason"]), (False, "historical_spec"))
        self.assertRegex(self.show([row]), r"(?m)^  Start +not supported by this Stack \(historical schema-1 spec\)$")
        self.assertEqual(row["spec_id"], spec["spec_id"])

    def test_guarded_spec_stays_listed_and_says_start_is_unsupported(self):
        ordinary = self.add_spec()
        guarded = self.add_spec(guarded=True)
        with patch("subprocess.run", side_effect=AssertionError("catalog must not probe")):
            rows = {row["spec_id"]: row for row in entries(self.repo, self.store, now=self.now)}
        self.assertEqual(set(rows), {ordinary["spec_id"], guarded["spec_id"]})
        self.assertIs(rows[ordinary["spec_id"]]["start_supported"], True)
        self.assertIsNone(rows[ordinary["spec_id"]]["start_unsupported_reason"])
        self.assertIs(rows[guarded["spec_id"]]["start_supported"], False)
        self.assertEqual(rows[guarded["spec_id"]]["start_unsupported_reason"], "guard_unsupported")
        for details in (False, True):
            text = self.show([rows[guarded["spec_id"]]], details=details)
            self.assertRegex(text, r"(?m)^  Start +not supported by this Stack \(serving guard\)$")
            text = self.show([rows[ordinary["spec_id"]]], details=details)
            self.assertNotIn("not supported by this Stack", text)

    def test_withdrawn_guarded_spec_does_not_claim_serving_remains_possible(self):
        spec = self.add_spec(guarded=True)
        spec["review"] = {"status": "withdrawn", "reviewer": "example-reviewer",
                          "reviewed_at": "2026-09-03T00:00:00Z", "reason": "Superseded."}
        (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        output = io.StringIO()
        render(entries(self.repo, self.store), writer=TerminalWriter(stream=output))
        self.assertIn("Withdrawn recipes are not recommended.", output.getvalue())
        self.assertNotIn("Exact serving remains possible", output.getvalue())

    def test_corrupt_observation_does_not_look_ready(self):
        spec = self.add_spec()
        self.observe(spec, local_state="magic-ready")
        with self.assertRaisesRegex(StorageError, "preparation state"):
            entries(self.repo, self.store)

    def test_archive_presence_does_not_claim_full_verification(self):
        spec = self.add_spec()
        self.observe(spec, local_state="unknown", archive_state="present")
        text = self.show(entries(self.repo, self.store, now=self.now))
        self.assertRegex(text, r"(?m)^  Archive +present at last check, not verified$")
        self.assertNotIn("Last archive verification", text)

    def test_one_archive_line_reconciles_the_check_with_the_verification_record(self):
        # The contradictions this replaces: "Archive unknown" beside a saved
        # verification, and "present; verify before restore" beside a newer one.
        spec = self.add_spec(); manifest = spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest, "verified": True,
                                              "verified_at": "2026-08-17T01:00:00Z"})
        text = self.show(entries(self.repo, self.store, now=self.now))
        self.assertRegex(text, r"(?m)^  Archive +verified 19 days ago$")
        self.assertEqual(text.count("Archive"), 1)
        self.observe(spec, local_state="ready", archive_state="missing")
        text = self.show(entries(self.repo, self.store, now=self.now))
        self.assertRegex(text, r"(?m)^  Archive +not found at last check \(verified 19 days ago before that\)$")
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest, "verified": True,
                                              "verified_at": "2026-09-04T12:00:00Z"})
        self.observe(spec, local_state="ready", archive_state="present")
        text = self.show(entries(self.repo, self.store, now=self.now))
        self.assertRegex(text, r"(?m)^  Archive +verified 13 hours ago$")

    def test_archive_fact_table(self):
        hour, day = 3600, 86400
        record = {"verified_at": "fixture"}
        # (check state, checked, check age, record, record age) -> wording
        table = [
            (("unknown", False, None, None, None), "not checked yet"),
            (("unknown", False, None, record, 19 * day), "verified 19 days ago"),
            (("unknown", True, 2 * hour, None, None), "unknown (checked 2 hours ago)"),
            (("unknown", True, 2 * hour, record, 19 * day), "verified 19 days ago"),
            (("verified", True, 13 * hour, record, 13 * hour), "verified 13 hours ago"),
            (("verified", True, 13 * hour, record, 3 * day), "verified 13 hours ago"),
            (("verified", True, 13 * hour, None, None), "verified 13 hours ago"),
            (("present", True, 2 * hour, None, None), "present at last check, not verified"),
            (("present", True, 2 * hour, record, 13 * hour), "verified 13 hours ago"),
            (("present", True, 2 * day, record, 13 * hour), "verified 13 hours ago"),
            (("missing", True, 2 * hour, None, None), "not found at last check"),
            (("missing", True, 2 * hour, record, 19 * day), "not found at last check (verified 19 days ago before that)"),
            (("missing", True, 2 * day, record, 13 * hour), "verified 13 hours ago"),
            (("unavailable", True, 2 * hour, None, None), "unavailable at last check"),
            (("unavailable", True, 2 * hour, record, 19 * day),
             "unavailable at last check (verified 19 days ago before that)"),
            (("unavailable", True, 2 * day, record, 13 * hour), "verified 13 hours ago"),
            (("not-configured", True, 2 * hour, None, None), "archive location not configured at last check"),
            (("not-configured", True, 2 * hour, record, 19 * day),
             "archive location not configured at last check (verified 19 days ago before that)"),
            (("not-configured", True, 2 * day, record, 13 * hour), "verified 13 hours ago"),
        ]
        for (state, checked, check_age, saved, saved_age), wording in table:
            with self.subTest(state=state, checked=checked, record=saved is not None, check_age=check_age):
                self.assertEqual(archive_fact(state, check_age, saved, saved_age, checked=checked)[2], wording)

    def test_future_observation_age_is_unknown(self):
        self.assertIsNone(age_seconds("2027-01-01T00:00:00Z", self.now))

    def test_unknown_or_equal_archive_times_do_not_claim_an_order(self):
        for check_age, record_age in ((None, 3600), (3600, None), (None, None), (3600, 3600)):
            with self.subTest(check_age=check_age, record_age=record_age):
                kind, _, wording = archive_fact("missing", check_age, {"verified": True}, record_age)
                self.assertEqual(kind, "missing")
                self.assertIn("order relative to check unknown", wording)
                self.assertNotIn("before that", wording)

    def put_home(self, spec, node="node-a"):
        manifest = spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        self.store.put("homes", manifest, {"schema_version": 1, "kind": "pulsar-home",
            "snapshot_manifest_id": manifest, "node_id": node, "hub_path": "/nonexistent/home",
            "path": "/nonexistent/home/snapshot", "verification": {"snapshot_manifest_id": manifest},
            "verified_at": "2026-09-05T00:00:00Z"})
        return manifest

    def test_list_leads_with_state_and_fits_80_and_44_columns(self):
        spec = self.add_spec()
        self.put_home(spec)
        for width in (80, 44):
            text = self.show(entries(self.repo, self.store, now=self.now), width=width)
            lines = text.splitlines()
            self.assertTrue(all(len(line) <= width for line in lines), text)
            # The block leads with the model and spec, then saved state; one caveat ends the view.
            self.assertTrue(lines[0].startswith("example/model"), text)
            self.assertIn(f"spec {spec['spec_id'][:12]}", text)
            self.assertRegex(text, r"(?m)^  Recipe +1 node · tensor parallel 1$")
            self.assertRegex(text, r"(?m)^  Files +not checked yet$")
            self.assertRegex(text, r"(?m)^  Archive +not checked yet$")
            self.assertEqual(" ".join(text.split("\n\n")[-1].split()),
                             "Saved records. ./pulsar models check SPEC refreshes them; start rechecks everything.")
            for retired in ("not specified", "choose Check now", "node(s)", "Home record", "Copy records",
                            "Last archive verification", "Files / archive"):
                self.assertNotIn(retired, text)

    def test_details_keep_flags_with_values_and_the_digest_whole(self):
        spec = self.add_spec()
        self.put_home(spec)
        pairs = [(flag, value) for flag, value in zip(spec["recipe"]["engine_args"], spec["recipe"]["engine_args"][1:])
                 if flag.startswith("--") and not value.startswith("--")]
        self.assertTrue(pairs)
        for width in (80, 44):
            text = self.show(entries(self.repo, self.store, now=self.now), details=True, width=width)
            lines = text.splitlines()
            self.assertIn("    " + spec["recipe"]["image_digest"], lines)
            for flag, value in pairs:
                line = next(line for line in lines if re.search(rf"(^| ){re.escape(flag)}( |$)", line))
                # The value starts on the flag's line; only an overlong value breaks later.
                self.assertIn(f"{flag} {shlex.quote(value)[:10]}", line, text)
            self.assertRegex(text, r"(?m)^  Home +spark-1 · verified \d+ hours? ago$")
            self.assertIn("/nonexistent/home/snapshot", text)
            self.assertRegex(text, r"(?m)^  Prepared copies +none recorded$")

    def test_argument_groups_pair_flags_with_values(self):
        self.assertEqual(argument_groups(["--max-model-len", "8192", "--enforce-eager", "--seed", "-1",
                                          "--speculative-config", '{"method": "mtp"}', "--x=y", "plain"]),
                         ["--max-model-len 8192", "--enforce-eager", "--seed -1",
                          "--speculative-config '{\"method\": \"mtp\"}'", "--x=y", "plain"])

    @classmethod
    def help_text(cls, *command):
        cache = cls.__dict__.get("_help", None)
        if cache is None:
            cache = cls._help = {}
        if command not in cache:
            env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "CLUSTER_"))}
            result = subprocess.run([str(ROOT / "pulsar"), *command, "--help"], env={**env, "COLUMNS": "100"},
                                    stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=60)
            assert result.returncode == 0, result.stderr
            cache[command] = result.stdout
        return cache[command]

    def suggested(self, text):
        lines = text.splitlines()
        start = next((index for index, line in enumerate(lines) if line.startswith("  Suggested ")), None)
        if start is None:
            return None
        command = [lines[start][len("  Suggested"):].strip()]
        while command[-1].endswith(" \\"):
            start += 1
            command.append(lines[start].strip())
        return "\n".join(command)

    def assert_pasteable(self, command):
        syntax = subprocess.run(["bash", "-n"], input=command, text=True, capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        tokens = shlex.split(command.replace("\\\n", " "))
        self.assertEqual(tokens[0], "./pulsar")
        # models check forwards to the model check operation and its options.
        help_command = ("model",) if tokens[1] in ("model", "models") else (tokens[1],)
        for flag in (token for token in tokens if token.startswith("--")):
            self.assertIn(flag, self.help_text(*help_command), (command, help_command))
        return tokens

    def assert_suggestion(self, expected, location="configured"):
        for details in (False, True):
            for width in (80, 44):
                text = self.show(entries(self.repo, self.store, now=self.now), details=details,
                                 width=width, location=location)
                command = self.suggested(text)
                if expected is None:
                    self.assertIsNone(command, text)
                    continue
                self.assertIsNotNone(command, text)
                self.assertEqual(self.assert_pasteable(command), expected, text)

    def test_suggested_command_is_the_menu_step_as_a_pasteable_command(self):
        spec = self.add_spec(); prefix = spec["spec_id"][:12]
        manifest = self.put_home(spec)
        # Never checked, or checked too long ago: check the node the saved home names.
        self.assert_suggestion(["./pulsar", "models", "check", prefix, "--node", "spark-1"])
        self.observe(spec, local_state="missing", archive_state="present", checked_at="2026-09-01T00:00:00Z")
        self.assert_suggestion(["./pulsar", "models", "check", prefix, "--node", "spark-1"])
        # Start rechecks prepared files, so an old check that found them prepared still leads to Start.
        self.observe(spec, local_state="ready", archive_state="present", checked_at="2026-09-01T00:00:00Z")
        self.assert_suggestion(["./pulsar", "start", prefix, "--node", "spark-1"])
        self.observe(spec, local_state="changed", archive_state="present")
        self.assert_suggestion(["./pulsar", "model", "prepare", prefix, "--node", "spark-1", "--yes"])
        self.observe(spec, local_state="ready", archive_state="present")
        self.assert_suggestion(["./pulsar", "start", prefix, "--node", "spark-1"])
        # No home and no record naming a node: the command's default destination.
        self.store.remove("homes", manifest)
        self.observe(spec, local_state="missing", archive_state="not-configured")
        acquire = ["./pulsar", "model", "acquire", prefix, "--yes"]
        self.assert_suggestion(acquire, location="not-configured")
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest, "verified": True,
                                              "verified_at": "2026-09-05T00:30:00Z"})
        self.assert_suggestion(["./pulsar", "model", "restore", prefix, "--yes"])
        self.assert_suggestion(acquire, location="disabled")

    def test_archive_check_and_suggested_command_agree(self):
        spec = self.add_spec()
        manifest = spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest, "verified": True,
                                              "verified_at": "2026-08-17T01:00:00Z"})
        for state in ("missing", "unavailable"):
            with self.subTest(state=state):
                self.observe(spec, local_state="missing", archive_state=state)
                self.assert_suggestion(["./pulsar", "model", "acquire", spec["spec_id"][:12], "--yes"])
        self.store.put("archives", manifest, {"snapshot_manifest_id": manifest, "verified": True,
                                              "verified_at": "2026-09-05T00:30:00Z"})
        self.assert_suggestion(["./pulsar", "model", "restore", spec["spec_id"][:12], "--yes"])

    def test_a_guarded_spec_gets_no_suggestion_toward_start(self):
        spec = self.add_spec(guarded=True)
        self.put_home(spec)
        self.assert_suggestion(["./pulsar", "models", "check", spec["spec_id"][:12], "--node", "spark-1"])
        for state in ("ready", "changed", "missing"):
            self.observe(spec, local_state=state, archive_state="present")
            self.assert_suggestion(None)

    def test_narrow_details_and_help_do_not_overflow(self):
        spec = self.add_spec()
        self.observe(spec, local_state="ready", archive_state="verified", blockers=["A long explanatory message is wrapped so an operator can read it at a narrow terminal width."])
        digest = spec["recipe"]["image_digest"]
        for width in (80, 44):
            text = self.show(entries(self.repo, self.store, now=self.now), details=True, width=width)
            # The image digest is the one identifier printed whole, past the width.
            lines = [line for line in text.splitlines() if line != "    " + digest]
            self.assertTrue(all(len(line) <= width for line in lines), text)
        result = subprocess.run([str(ROOT / "pulsar"), "help"], env={**os.environ, "COLUMNS": "44"},
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(len(line) <= 44 for line in result.stdout.splitlines()), result.stdout)

    # Scripted operator shell: parameterized doubles for the UI, topology and
    # every operation. No Docker, SSH, topology discovery or model files.
    UI = r'''
require_gum() { :; }
ui_keep_styles() { :; }
emit_frame() { cat; }
# FIXTURE_ROWS and FIXTURE_COLUMNS set the terminal's size; unset, it is unknown.
_ui_terminal_rows() { [ -n "${FIXTURE_ROWS:-}" ] && echo "$FIXTURE_ROWS"; }
_ui_terminal_columns() { [ -n "${FIXTURE_COLUMNS:-}" ] && echo "$FIXTURE_COLUMNS"; }
spin() { shift; "$@"; }
# The pager and the Continue hold are recorded where menus are; CONTINUE_RC=130
# answers every hold with Ctrl-C.
page_output() { printf '[page] %s | %s\n\n' "$1" "${*:2}" >>"$CHOICES_LOG"; shift; "$@"; }
wait_continue() { printf '[continue] %s\n\n' "${1:-}" >>"$CHOICES_LOG"; [ "${CONTINUE_RC:-0}" != 130 ] || return 130; }
_pop() { local n; n=$(cat "$1.n" 2>/dev/null || echo 0); echo $((n + 1)) >"$1.n"; sed -n "$((n + 1))p" "$1"; }
# A card, an option of several lines, is logged and answered as one line: its
# lines without styles or surrounding spaces, empty ones left out, joined by " | ".
_one_line() {
  case "$1" in
    *$'\n'*) printf '%s\n' "$1" | sed -e 's/\x1b\[[0-9;]*m//g' -e 's/^ *//' -e 's/ *$//' -e '/^$/d' \
               | awk 'NR > 1 { printf " | " } { printf "%s", $0 } END { print "" }' ;;
    *) printf '%s\n' "$1" ;;
  esac
}
choose_index() {
  local header="$1" answer i=0 option; shift
  local -a shown=()
  for option in "$@"; do shown+=("$(_one_line "$option")"); done
  set -- "${shown[@]}"
  { printf '%s\n' "$header" "$@"; printf '\n'; } >>"$CHOICES_LOG"
  # Where the cursor starts, kept apart so the menu blocks above stay exact.
  printf '%s\t%s\n' "$header" "${PULSAR_CHOOSE_DEFAULT:-}" >>"$CHOICES_LOG.defaults"
  answer=$(_pop "$MENU_ANSWERS")
  case "$answer" in
    "") return 99 ;;
    "<esc>") return 1 ;;
    "<ctrl-c>") return 130 ;;
    "<enter>") echo "${PULSAR_CHOOSE_DEFAULT:-0}"; return 0 ;;
    "#"*) echo "${answer#\#}"; return 0 ;;
  esac
  # An answer names a choice with or without the effect after " — ".
  for option in "$@"; do
    [ "$option" != "$answer" ] && [ "${option%% — *}" != "$answer" ] || { echo "$i"; return 0; }
    i=$((i + 1))
  done
  echo "MISSING OPTION: $answer" >>"$CHOICES_LOG"; return 99
}
confirm() {
  printf '%s\n' "$1" >>"$CONFIRM_LOG"
  case "$(_pop "$MENU_CONFIRMS")" in
    yes) return 0 ;;
    "<ctrl-c>") return 130 ;;
    "<enter>") [ "${2:-no}" = yes ] ;;
    *) return 1 ;;
  esac
}
confirm_or_review() { confirm "$1"; }
''' + "".join(re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", (ROOT / "scripts/ui.sh").read_text(), re.S | re.M).group(0)
             for name in ("elapsed_text", "report_outcome"))
    ACTION = """#!/usr/bin/env python3
import json,os,sys
open(os.environ["ACTION_LOG"],"a").write(json.dumps([os.path.basename(sys.argv[0])]+sys.argv[1:])+"\\n")
rc = int(os.environ.get("ACTION_RC", "0"))
if os.path.basename(sys.argv[0]) == "pulsar":
    fixture = json.loads(os.environ["LAUNCH_FIXTURE"])
    if sys.argv[1] == "start":
        mode = "dry" if "--dry-run" in sys.argv else ("accept" if "--accept-memory-warn" in sys.argv else "start")
        rc = fixture.get(mode + "_rc", 0)
        if fixture.get(mode + "_rc_sequence"):
            # Successive starts of this mode exit with these statuses in turn; the last repeats.
            counter = os.environ["ACTION_LOG"] + "." + mode + ".n"
            index = int(open(counter).read()) if os.path.exists(counter) else 0
            open(counter, "w").write(str(index + 1))
            sequence = fixture[mode + "_rc_sequence"]
            rc = sequence[min(index, len(sequence) - 1)]
        if os.environ.get("PULSAR_START_BLOCKERS_FILE"):
            with open(os.environ["PULSAR_START_BLOCKERS_FILE"], "w") as stream:
                # A blocker is a code, or a record such as {"blocker": ..., "stage": "launch"}.
                for code in fixture.get("blockers", []):
                    record = code if isinstance(code, dict) else {"blocker": code}
                    stream.write(json.dumps({"field": "blocker", "stage": "check", **record}) + "\\n")
        checks = fixture.get(mode + "_checks", fixture.get("checks"))
        if os.environ.get("PULSAR_START_CHECKS_FILE") and checks:
            # Recorded as start does: the expected checks, then one record per check run.
            with open(os.environ["PULSAR_START_CHECKS_FILE"], "w") as stream:
                stream.write(json.dumps({"expected": checks["expected"]}) + "\\n")
                for check, outcome in checks["ran"]:
                    stream.write(json.dumps({"id": check, "outcome": outcome, "node": None, "message": ""}) + "\\n")
    elif sys.argv[1:3] == ["image", "stage"] and "--plan" in sys.argv:
        state = fixture.get("image_state", "missing")
        indices = ([fixture["nodes"].index(sys.argv[sys.argv.index("--node") + 1])] if "--node" in sys.argv
                   else list(range(len(fixture["nodes"]))))
        plan = {"schema_version": 1, "kind": "pulsar-image-check", "operation": "stage-image",
                "model": sys.argv[3], "image": fixture["image"], "nodes": len(indices),
                "mode": "pull-exact-digest" if "--pull" in sys.argv else "stream-from-controller",
                "ranks": [{"rank": rank, "topology_index": index, "state": state}
                          for rank, index in enumerate(indices)]}
        print(json.dumps({"schema_version": 1, "ok": True, "result": plan, **fixture.get("image_envelope", {})}))
        rc = fixture.get("plan_rc", 0)
    elif sys.argv[1:3] == ["image", "stage"]:
        rc = fixture.get("stage_rc", 0)
    elif sys.argv[1] == "inventory":
        # Once down.sh has run, INVENTORY_FIXTURE_AFTER_STOP (when set) is what runs.
        after = os.environ.get("INVENTORY_FIXTURE_AFTER_STOP")
        stopped = after is not None and any(json.loads(line)[0] == "down.sh"
                                            for line in open(os.environ["ACTION_LOG"]))
        print(after if stopped else os.environ.get("INVENTORY_FIXTURE", ""))
        rc = int(os.environ.get("INVENTORY_RC", "0"))
    elif sys.argv[1:3] == ["model", "files"] and "--json" in sys.argv:
        print(os.environ["FILES_FIXTURE"])
        rc = int(os.environ.get("FILES_RC", "0"))
    elif sys.argv[1:3] == ["model", "budget"] and "--json" in sys.argv:
        print(os.environ.get("BUDGET_FIXTURE", ""))
        rc = int(os.environ.get("BUDGET_RC", "0"))
elif os.environ.get("ACTION_RC_SEQUENCE") and "--yes" in sys.argv:
    # Successive confirmed storage operations exit with these statuses in turn.
    counter = os.environ["ACTION_LOG"] + ".n"
    index = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(index + 1))
    rc = int(os.environ["ACTION_RC_SEQUENCE"].split(",")[index])
elif sys.argv[1] in ("acquire", "restore") and "--yes" in sys.argv and os.environ.get("RECORD_HOME") and rc == 0:
    # As the real operations do after verifying the files: record the home.
    from model_library.state import Store
    manifest = os.environ["RECORD_HOME"]
    Store(os.environ["PULSAR_MODEL_LIBRARY_DIR"]).put("homes", manifest, {
        "schema_version": 1, "kind": "pulsar-home", "snapshot_manifest_id": manifest, "node_id": "fixture-node",
        "hub_path": "/nonexistent/home", "path": "/nonexistent/home/snapshot",
        "verification": {"snapshot_manifest_id": manifest}, "verified_at": "2026-09-05T00:00:00Z"})
elif "--plan" in sys.argv:
    print(open(os.environ["PLAN_FILE"]).read())
    rc = int(os.environ.get("PLAN_RC", str(rc)))
elif sys.argv[1] == "check":
    rc = int(os.environ.get("CHECK_RC", str(rc)))
    observation = json.loads(os.environ["CHECK_OBSERVATION"])
    if observation is not None:
        from model_library.state import Store, now
        spec = sys.argv[2]
        Store(os.environ["PULSAR_MODEL_LIBRARY_DIR"]).put("observations", spec, {
            "schema_version": 1, "kind": "pulsar-saved-observation", "spec_id": spec,
            "checked_at": now(), **observation})
        print(json.dumps({"spec_id": spec, "observation": observation}))
if os.environ.get("ACTION_SIGNAL_PARENT") == "1" and "--plan" not in sys.argv:
    # Only the fixture's waiting Bash process receives this test signal.
    import signal
    os.kill(os.getppid(), signal.SIGINT)
raise SystemExit(rc)
"""

    def run_menu(self, answers, confirms=(), plan=None, action_rc=0, archive_root="/fixture/archive", guarded=False,
                 with_home=False, observation=None, check_observation=None, check_rc=None, launch=None, review=None,
                 menu_args=(), additional_specs=(), empty_catalog=False, plan_rc=None, interrupt_parent=False,
                 inventory=None, inventory_rc=0, env_extra=None, speculative=False, home_node="node-a",
                 entry=("model-storage.sh", "menu"), nodes=None):
        spec = self.add_spec(guarded=guarded, speculative=speculative)
        if review is not None:
            spec["review"] = review
            (self.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))
        if with_home:
            self.put_home(spec, node=home_node)
        if observation is not None:
            self.observe(spec, **{"checked_at": datetime.now(timezone.utc).isoformat(), **observation})
        for extra in additional_specs:
            (self.repo / "releases" / f"{extra['spec_id']}.json").write_bytes(pretty_json_bytes(extra))
        shell_root = self.root / "shell"; scripts = shell_root / "scripts"; scripts.mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts/model-storage.sh", scripts / "model-storage.sh")
        shutil.copyfile(ROOT / "scripts/interrupt.sh", scripts / "interrupt.sh")
        for name in ("with-connect-card.sh", "connect_card.py", "service-check.sh"):
            shutil.copy(ROOT / "scripts" / name, scripts / name)
        nodes = nodes or {"fixture-node": "fixture-host"}
        (scripts / "lib.sh").write_text(
            f'PULSAR_MODEL_LIBRARY_DIR="{self.store.root}"\n'
            'require_cluster_nodes() { CLUSTER_TOPOLOGY_ID=fixture-topology; '
            f'CLUSTER_NODE_IDS=({shlex.join(nodes)}); CLUSTER_NODE_HOSTNAMES=({shlex.join(nodes.values())}); }}\n'
            'human_node_name() { printf "%s\\n" "${CLUSTER_NODE_HOSTNAMES[$1]}"; }\n')
        (scripts / "ui.sh").write_text(self.UI)
        for name in ("model-library.sh", "status.sh", "up.sh", "down.sh", "serve-menu.sh", "why-not-start.sh"):
            (scripts / name).write_text(self.ACTION); (scripts / name).chmod(0o700)
        (shell_root / "pulsar").write_text(self.ACTION)
        (shell_root / "pulsar").chmod(0o700)
        files = {name: self.root / name for name in ("answers", "confirms", "choices.log", "confirm.log", "action.log", "plan.json")}
        files["answers"].write_text("\n".join(answers) + "\n")
        files["confirms"].write_text("\n".join(confirms) + "\n")
        files["plan.json"].write_text(json.dumps(plan or {"kind": "pulsar-restore-plan", "selected_node": "fixture-node"}))
        env = dict(os.environ, PYTHONPATH=str(ROOT), PULSAR_MODEL_LIBRARY_DIR=str(self.store.root),
                   CLUSTER_TOPOLOGY_FILE=str(self.root / "no-topology.json"),
                   MENU_ANSWERS=str(files["answers"]), MENU_CONFIRMS=str(files["confirms"]),
                   CHOICES_LOG=str(files["choices.log"]), CONFIRM_LOG=str(files["confirm.log"]),
                   ACTION_LOG=str(files["action.log"]), PLAN_FILE=str(files["plan.json"]), ACTION_RC=str(action_rc),
                   PLAN_RC=str(action_rc if plan_rc is None else plan_rc),
                   ACTION_SIGNAL_PARENT="1" if interrupt_parent else "0",
                   CHECK_OBSERVATION=json.dumps(check_observation),
                   CHECK_RC=str(action_rc if check_rc is None else check_rc),
                   LAUNCH_FIXTURE=json.dumps({"nodes": list(nodes), "image": spec["source"]["image_repository"] + "@"
                                              + spec["recipe"]["image_digest"], **(launch or {})}),
                   INVENTORY_RC=str(inventory_rc),
                   INVENTORY_FIXTURE=inventory(spec["spec_id"]) if callable(inventory) else (inventory or ""))
        if callable(env_extra):
            env.update(env_extra(spec["spec_id"]))
        env.pop("PULSAR_COLD_ROOT", None)
        if archive_root is not None:
            env["PULSAR_COLD_ROOT"] = archive_root
        if empty_catalog:
            (shell_root / "releases").mkdir()
        else:
            shutil.copytree(self.repo / "releases", shell_root / "releases")
        # The catalog reads the fixture releases root through a tiny python3 launcher.
        binary = self.root / "bin"; binary.mkdir()
        python = binary / "python3"
        python.write_text('#!/usr/bin/env bash\nif [ "${1:-}" = -m ] && [ "${2:-}" = model_library.catalog ]; then shift 2; exec '+sys.executable+' -m model_library.catalog --repo-root '+str(shell_root)+' "$@"; fi\nexec '+sys.executable+' "$@"\n')
        python.chmod(0o700); env["PATH"] = str(binary) + os.pathsep + os.environ["PATH"]
        result = subprocess.run(["bash", str(scripts / entry[0]), entry[1], *menu_args], env=env, text=True, capture_output=True)
        log = files["action.log"]
        actions = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        choices = files["choices.log"].read_text()
        self.assertNotIn("MISSING OPTION", choices)
        confirm_log = files["confirm.log"]
        return spec["spec_id"], result, actions, choices, confirm_log.read_text() if confirm_log.exists() else ""

    def browse(self, answers, **kwargs):
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        extra = kwargs.pop("env_extra", None)
        return self.run_menu(answers, env_extra=lambda spec: {
            "PULSAR_MENU_PARENT": "Home › Models", "PULSAR_CATALOG_BROWSE": "1",
            **(extra(spec) if extra else {})}, **kwargs)

    def start_membership(self, spec):
        from tests.test_serve_menu import topology
        saved = topology()
        saved["nodes"][0].update(hostname="fixture-host", node_id="fixture-node")
        path = self.root / "saved.json"
        path.write_text(json.dumps(saved))
        saved["nodes"][0]["hostname"] = "renamed"
        changed = self.root / "changed.json"
        changed.write_text(json.dumps(saved))
        return {"CLUSTER_TOPOLOGY_FILE": str(path), "CHANGED_MEMBERSHIP": str(changed),
                "EXPECTED_TOPOLOGY": saved["topology_id"]}

    def browse_start(self):
        self.ACTION = self.ACTION.replace("raise SystemExit(rc)", """
if sys.argv[1] == "start":
    assert os.environ["_PULSAR_SERVE_TOPOLOGY"] == os.environ["EXPECTED_TOPOLOGY"]
    print("Checked reviewed membership")
raise SystemExit(rc)
""")
        spec, result, actions, _, questions = self.browse(
            ["<enter>", "Advanced operations…", "Start only…", "fixture-host", "Back", "Back", "Back"],
            confirms=["yes", "yes"], env_extra=self.start_membership,
            launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("Checked reviewed membership"), len(actions))
        return spec, result, actions, questions

    def catalog_failure_logs(self, receipt, *, diagnostics=False):
        self.ACTION = self.ACTION.replace("raise SystemExit(rc)", """
if sys.argv[1] == "start" and os.environ.get("_PULSAR_START_IDS_OUT") and fixture.get("receipt"):
    with open(os.environ["_PULSAR_START_IDS_OUT"], "x") as stream:
        print(fixture["receipt"], file=stream)
if sys.argv[1] == "logs":
    print("Log targets", os.environ.get("_PULSAR_LOG_CONTAINERS", "none"))
raise SystemExit(rc)
""")
        steps = ["Run checks with full diagnostics"] if diagnostics else []
        blockers = [{"blocker": "container_exited", "stage": "launch"}]
        if diagnostics:
            # Offer both routes together to exercise a diagnostic refresh inside the same recovery menu.
            blockers.append("preflight_failed")
        spec, result, actions, _, _ = self.browse(
            ["<enter>", "Advanced operations…", "Start only…", "fixture-host", *steps, "Service logs",
             "Back", "Back", "Back", "Back"],
            confirms=["yes"], env_extra=self.start_membership,
            launch={"start_rc": 1, "dry_rc": 1, "receipt": receipt, "blockers": blockers})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(actions[0], ["pulsar", "start", spec, "--node", "fixture-node"])
        return spec, result, actions[1:]

    def test_catalog_recovery_logs_keep_the_ids_of_the_failed_start(self):
        spec, result, reads = self.catalog_failure_logs("a" * 64)
        self.assertEqual(reads, [["pulsar", "logs", spec]])
        self.assertIn("Log targets " + "a" * 64, result.stdout)

    def test_catalog_diagnostics_cannot_discard_the_failed_launch_log_targets(self):
        spec, result, reads = self.catalog_failure_logs("a" * 64, diagnostics=True)
        self.assertEqual(reads, [["pulsar", "start", spec, "--node", "fixture-node", "--dry-run", "--verbose"],
                                 ["pulsar", "logs", spec]])
        self.assertIn("Log targets " + "a" * 64, result.stdout)

    def test_catalog_recovery_without_a_receipt_never_reads_spec_wide_logs(self):
        _, result, reads = self.catalog_failure_logs(None)
        self.assertEqual(reads, [])
        self.assertIn("Running services", " ".join(result.stdout.split()))

    def test_catalog_recovery_refuses_a_receipt_with_an_extra_container(self):
        _, result, reads = self.catalog_failure_logs("a" * 64 + "\n" + "b" * 64)
        self.assertEqual(reads, [])
        self.assertIn("Running services", " ".join(result.stdout.split()))

    def test_catalog_start_checks_the_same_membership_for_the_memory_retry(self):
        spec, _, actions, questions = self.browse_start()
        command = ["pulsar", "start", spec, "--node", "fixture-node"]
        self.assertEqual(actions, [command, command + ["--accept-memory-warn"]])
        self.assertEqual(len(questions.splitlines()), 2)

    def test_a_machine_changed_during_catalog_start_confirmation_cannot_start(self):
        self.UI = self.UI.replace("confirm() {\n", """confirm() {
  cat "$CHANGED_MEMBERSHIP" >"$CLUSTER_TOPOLOGY_FILE"
""")
        _, result, actions, _ = self.browse_start()
        self.assertEqual(actions, [])
        self.assertIn("serving machines changed", result.stderr)

    def test_a_machine_changed_during_catalog_memory_confirmation_cannot_retry(self):
        self.UI = self.UI.replace("confirm() {\n", """confirm() {
  if [[ $1 = *"reduced free-memory"* ]]; then cat "$CHANGED_MEMBERSHIP" >"$CLUSTER_TOPOLOGY_FILE"; fi
""")
        spec, result, actions, _ = self.browse_start()
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"]])
        self.assertIn("serving machines changed", result.stderr)

    def test_catalog_heading_distinguishes_saved_results_from_a_filtered_list(self):
        self.UI += '\nprompt_input() { _pop "$MENU_ANSWERS"; }\n'
        _, result, actions, choices, questions = self.browse(
            ["Search by model name…", "EXAMPLE/", "Back"],
            env_extra=lambda _: {"FIXTURE_ROWS": "24", "FIXTURE_COLUMNS": "80"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Showing all catalog specs"), 1)
        self.assertEqual(result.stdout.count("Showing matching catalog specs"), 1)
        self.assertEqual(result.stdout.count("File information from saved observations"), 2)
        self.assertIn("Search by model name… (EXAMPLE/)", choices)
        self.assertEqual((actions, questions), ([], ""))

    def test_browse_submenus_are_local_and_offer_all_eligible_actions_in_plain_words(self):
        from tests.test_cluster_menu import FORBIDDEN
        from model_library.catalog_menu import BROWSE_LABELS
        _, result, actions, choices, questions = self.browse([
            "<enter>", "View recipe", "Published results", "Compare recipes…", "Verify files…", "Back",
            "Advanced operations…", "Launch options…", "Back", "Storage and archive…", "Back", "Back",
            "Back", "Back"], with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertIn("Check running services\nCheck model files on machines\nStatus labels\nBack", choices)
        self.assertIn("Serve model…\nPrepare without starting…\nView recipe\nPublished results\nCompare recipes…\n"
                      "Verify files…\nDiagnose startup problems…\nAdvanced operations…\nBack", choices)
        for label in BROWSE_LABELS.values():
            self.assertIn("\n" + label + "\n", choices)
        for block in choices.split("\n\n"):
            if block.split("\n")[0] in ("Selected recipe", "Verify files", "Advanced operations",
                                        "Launch options", "Storage and archive"):
                self.assertIsNone(FORBIDDEN.search(block), block)

    def test_verification_from_browse_uses_the_recorded_placement_and_refuses_incomplete_inventory(self):
        _, result, actions, choices, questions = self.browse([
            "<enter>", "Advanced operations…", "Verify running service", "<enter>", "Back", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
        self.assertNotIn("Which machine runs the service?", choices)
        self.assertIn("Verification incomplete", result.stdout)
        self.assertEqual(questions, "")

    def test_verification_keeps_another_recipes_live_status(self):
        from release_spec.tests.test_serving_guard import FIXTURES, guarded
        extra = guarded(json.loads((FIXTURES / "spec.json").read_text()))
        spec, result, actions, _, _ = self.browse([
            "#3", "Advanced operations…", "Live status", "<enter>", "Back",
            "#4", "Advanced operations…", "Verify running service", "<enter>", "Back",
            "#3", "Back", "Back"], additional_specs=(extra,))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["status.sh", min(spec, extra["spec_id"])], ["pulsar", "inventory", "--json"]])
        self.assertIn("Verification incomplete", result.stdout)
        last = " ".join(result.stdout.split()).rpartition("Running?")[2]
        self.assertTrue(last.startswith(" a service exists (Live status,"), last)

    def test_catalog_shortcuts_pass_the_full_spec_and_restore_the_action(self):
        spec, result, actions, _, questions = self.browse([
            "<enter>", "Serve model…", "Prepare without starting…", "Diagnose startup problems…", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["serve-menu.sh", "--selected-spec", spec],
                                   ["serve-menu.sh", "--ready", "--selected-spec", spec],
                                   ["why-not-start.sh", "--selected-spec", spec]])
        self.assertEqual(self.cursor("Selected recipe"), ["2", "0", "1", "6"])
        self.assertEqual(self.cursor("Select a catalog spec"), ["3", "3"])
        self.assertEqual(questions, "")

    def test_an_interrupted_guide_leaves_both_recipe_and_catalog(self):
        spec, result, actions, _, _ = self.browse(["<enter>", "Serve model…"], action_rc=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(actions, [["serve-menu.sh", "--selected-spec", spec]])
        self.assertEqual(self.cursor("Select a catalog spec"), ["3"])

    def test_guarded_recipe_keeps_only_eligible_advanced_actions(self):
        _, result, actions, choices, _ = self.browse(["<enter>", "Advanced operations…", "Back", "Back", "Back"],
                                                    guarded=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in ("Serve model…", "Prepare without starting…", "Diagnose startup problems…"):
            self.assertNotIn(label, choices)
        self.assertIn("Download files", choices)
        self.assertEqual(actions, [])

    def test_checking_services_and_files_is_explicit_and_browsing_does_not_repeat_it(self):
        _, result, actions, _, questions = self.browse(
            ["Check running services", "Check model files on machines", "Back", "#3", "Back", "Back"],
            inventory=self.live_inventory(), env_extra=self.file_inventory(with_model=False))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(questions, "")
        # Three filter controls precede the recipe. Back restored the file check.
        self.assertEqual(self.cursor("Select a catalog spec"), ["3", "4", "5", "3"])
        self.assertEqual(actions, [["pulsar", "inventory", "--json"], ["pulsar", "model", "files", "--json"],
                                   ["pulsar", "model", "budget", "--json"]])

    def test_file_checks_use_the_selected_recipe_and_backup_verification_names_all_archives(self):
        spec, result, actions, choices, questions = self.browse([
            "<enter>", "Verify files…", "Check model files", "fixture-host",
            "Verify files…", "Full file audit (hashes every file and can take many minutes)", "fixture-host",
            "Verify files…", "Verify backup (all declared archives)", "Back", "Back"], with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(questions, "")
        self.assertIn("Hashing every prepared file", choices)
        self.assertEqual(actions, [
            ["model-library.sh", "check", spec, "--node", "fixture-node", "--json"],
            ["pulsar", "model", "info", spec, "--full", "--node", "fixture-node"],
            ["model-library.sh", "archive", "verify", spec],
        ])

    def test_browse_failed_backup_record_can_leave_files_and_needs_a_fresh_check(self):
        spec, result, actions, choices, _ = self.browse(
            ["<enter>", "Advanced operations…", "Storage and archive…", "Create backup…",
             "Verify files…", "Back", "Back", "Back"],
            confirms=["yes"], action_rc=1, plan_rc=0, with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = " ".join(result.stdout.split())
        self.assertIn("The backup may already exist. Use Verify files → Verify backup (all declared archives)", report)
        self.assertIn("inspect current files before retrying", report)
        self.assertNotIn("nothing changed", report)
        self.assertIn("Verify backup (all declared archives)", choices)
        create = ["model-library.sh", "archive", "create", spec]
        self.assertEqual(actions, [create + ["--plan", "--json"], create + ["--yes"]])

    def test_browse_rejected_backup_before_action_reports_nothing_changed(self):
        _, rejected, _, _, _ = self.browse(
            ["<enter>", "Advanced operations…", "Storage and archive…", "Create backup…",
             "Back", "Back", "Back"],
            confirms=["yes"], action_rc=2, plan_rc=0, with_home=True)
        self.assertEqual(rejected.returncode, 0, rejected.stderr)
        rejected_report = " ".join(rejected.stdout.split())
        self.assertIn("rejected before it ran", rejected_report)
        self.assertIn("nothing changed", rejected_report)
        self.assertNotIn("The backup may already exist", rejected_report)

    def test_browse_interrupted_restore_directs_the_operator_to_the_available_check(self):
        spec, result, actions, choices, _ = self.browse(
            ["<enter>", "Advanced operations…", "Restore files…", "fixture-host",
             "Verify files…", "Back", "Back", "Back"],
            confirms=["yes"], action_rc=130, plan_rc=0, with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = " ".join(result.stdout.split())
        self.assertIn("Use Verify files → Check model files to inspect current files before retrying.", report)
        self.assertNotIn("Use Check now", report)
        self.assertIn("Check model files", choices)
        self.assertEqual([command[1:3] for command in actions], [["restore", spec], ["restore", spec]])

    def test_browse_applies_only_the_reviewed_file_set_after_explicit_confirmation(self):
        # Record whether the operation received the fingerprint of this exact preview.
        self.ACTION = self.ACTION.replace("raise SystemExit(rc)", """
if "--yes" in sys.argv:
    from model_library.menu_review import fingerprint
    with open(os.environ["PLAN_FILE"]) as stream:
        document = json.load(stream)
    if os.environ.get("_PULSAR_STORAGE_REVIEW") == fingerprint(sys.argv[1], sys.argv[2], document):
        print("Matched the storage review")
raise SystemExit(rc)
""")
        choose = ["Advanced operations…", "Restore files…",
                  "draft · example/model @ " + "e" * 40 + " · no original location recorded", "fixture-host"]
        spec, result, actions, choices, questions = self.browse(
            ["<enter>", *choose, "Back", *choose, "Back", "Back", "Back"],
            confirms=["<enter>", "yes"], with_home=True, speculative=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        restore = ["model-library.sh", "restore", spec, "--snapshot", "draft", "--node", "fixture-node"]
        self.assertEqual(actions, [restore + ["--plan", "--json"]] * 2 + [restore + ["--yes"]])
        self.assertEqual(questions.count(f"Spec [{spec[:12]}] · draft · example/model @ " + "e" * 40), 2)
        self.assertNotIn("target", questions)
        self.assertEqual(result.stdout.count("Matched the storage review"), 1)
        self.assertIn("Nothing changed.", result.stdout)

    def test_browse_removal_runs_only_after_confirming_the_original_files(self):
        plan = {"kind": "pulsar-home-removal-plan", "eligible": True, "blockers": [],
                "home": {"node_id": "fixture-node"}}
        spec, result, actions, _, questions = self.browse(
            ["<enter>", "Advanced operations…", "Storage and archive…", "Remove original files…",
             "Back", "Back", "Back", "Back"], confirms=["yes"], with_home=True, plan=plan, archive_root="")
        self.assertEqual(result.returncode, 0, result.stderr)
        remove = ["model-library.sh", "remove", spec]
        self.assertEqual(actions, [remove + ["--plan", "--json"], remove + ["--yes"]])
        self.assertIn(f"Spec [{spec[:12]}] · example/model @ " + "a" * 40, questions)
        self.assertIn("originals on fixture-node", questions)
        self.assertIn("Recovery requires a usable archive or an available download source.", questions)

    def test_browse_restores_only_the_selected_file_set_and_keeps_its_revision_visible(self):
        spec, result, actions, choices, questions = self.browse([
            "<enter>", "Advanced operations…", "Restore files…",
            "draft · example/model @ " + "e" * 40 + " · no original location recorded", "fixture-host",
            "Back", "Back", "Back"], confirms=["no"], with_home=True, speculative=True,
            env_extra=lambda _: {"FIXTURE_COLUMNS": "44"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Select a required file set\ndraft · example/model @ " + "e" * 40, choices)
        self.assertIn(f"Spec [{spec[:12]}] · draft · example/model @ " + "e" * 40, questions)
        self.assertNotIn("target", questions)
        self.assertEqual(actions, [["model-library.sh", "restore", spec, "--snapshot", "draft", "--node",
                                    "fixture-node", "--plan", "--json"]])

    def test_file_scan_cannot_offer_other_originals_for_a_draft_without_a_home(self):
        spec = self.add_spec(speculative=True)
        self.put_home(spec)
        draft = entries(self.repo, self.store, now=self.now)[0]["snapshots"]["draft"]
        scan = self.file_inventory(manifest=draft["snapshot_manifest_id"])

        def draft_files(value):
            data = json.loads(scan(value)["FILES_FIXTURE"])
            entry = data["result"]["snapshots"][0]
            entry["model_commit"] = draft["model_commit"]
            entry["catalog_specs"][0]["snapshot"] = "draft"
            entry["locations"][0].update(kind="prepared", registered_home=False)
            return {"FILES_FIXTURE": json.dumps(data)}

        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "#0", "Back", "Back", "Back"],
            with_home=True, speculative=True, env_extra=draft_files)
        self.assertEqual(result.returncode, 0, result.stderr)
        labels = choices.split("Free disk space from this spec\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(labels, ["Stop service…", "Remove protection…", "Remove serving copies…", "Back"])
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")

    def test_interrupted_file_choices_never_offer_cleanup(self):
        self.UI += """
file_inventory() {
    python3 -m model_library.file_inventory "$@" || return $?
    if [[ $1 = recipes ]]; then return 130; fi
}
"""
        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "#0"], env_extra=self.file_inventory(extra_specs=1))
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Select associated spec", choices)
        self.assertNotIn("Free disk space from this spec", choices)
        self.assertEqual(questions, "")
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])

    def test_file_inventory_exposes_refresh_and_shared_cleanup_in_plain_words(self):
        from tests.test_cluster_menu import FORBIDDEN
        spec = self.add_spec()
        manifest = self.put_home(spec)
        scan = self.file_inventory(manifest=manifest, extra_specs=1)
        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "Refresh inventory", "#0", "#1", "Back", "Back", "Back", "Back"],
            env_extra=scan, with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]] * 2)
        self.assertEqual(questions, "")
        self.assertIn("File inventory\n[" + manifest[:12] + "] example/model", choices)
        self.assertIn("Refresh inventory\nBack", choices)
        self.assertEqual(self.cursor("Select associated spec"), ["", "1"])
        labels = choices.split("Free disk space from this spec\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(labels, ["Stop service…", "Remove protection…", "Remove serving copies…",
                                  "Remove original files…", "Back"])
        for label in [*labels, "Refresh inventory", "Select associated spec"]:
            self.assertIsNone(FORBIDDEN.search(label), label)

    def test_file_inventory_keeps_the_selected_file_set_or_moves_to_back_after_refresh(self):
        def snapshots(spec):
            data = json.loads(self.file_inventory(unregistered=True)(spec)["FILES_FIXTURE"])
            first = data["result"]["snapshots"][0]
            second = dict(first, snapshot_manifest_id="c" * 63 + "d")
            scans = {}
            for key, entries in (("FILES_FIXTURE", [first, second]), ("MOVED", [second, first]), ("GONE", [first])):
                data["result"]["snapshots"] = entries
                scans[key] = json.dumps(data)
            return scans

        self.UI += """
spin() {
  shift
  "$@" || return $?
  if [[ $2 = model && $3 = files ]]; then FILES_FIXTURE=$MOVED; MOVED=$GONE; fi
}
"""
        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "#1", "Refresh inventory", "Refresh inventory", "<enter>", "Back"],
            env_extra=snapshots)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cursor("File inventory"), ["0", "1", "0", "2"])
        self.assertEqual(choices.count("--snapshot "), 1)
        self.assertIn("--snapshot " + "c" * 63 + "d", choices)
        self.assertEqual(questions, "")
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]] * 3)

    def test_browse_opens_a_blocked_purge_preview_with_only_a_pending_path(self):
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": False, "views": [], "blockers": ["pinned"]},
                "incomplete_preparations": [{"node_id": "fixture-node", "stage": "/fixture/staging"}]}
        _, result, actions, choices, questions = self.browse([
            "<enter>", "Advanced operations…", "Storage and archive…", "Remove serving copies…", "Show full plan",
            "Back", "Back", "Back", "Back", "Back"], confirms=["yes"], with_home=True, plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Blocked plan\nShow full plan", choices)
        self.assertIn("The plan is blocked; nothing changed.", result.stdout)
        self.assertIn("/fixture/staging", result.stdout)
        self.assertEqual(questions, "")
        self.assertEqual([action[-2:] for action in actions], [["--plan", "--json"]])

    def test_blocked_removal_opens_inventory_and_defaults_to_back_after_return(self):
        from release_spec.tests.test_serving_guard import FIXTURES
        from tests.test_cluster_menu import FORBIDDEN
        spec = json.loads((FIXTURES / "spec.json").read_text())["spec_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "managed", "state": "running", "spec_id": spec})
        _, result, actions, choices, questions = self.browse(
            ["<enter>", "Advanced operations…", "Storage and archive…", "Remove serving copies…",
             "Detailed inventory…", "<enter>", "Back", "Back", "Back", "Back"], plan=plan, with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        labels = self.blocked_menu(choices)
        self.assertEqual(labels, ["Show full plan", f"Stop conflicting service… example/model ({spec[:12]})",
                                  "Detailed inventory…", "Back"])
        self.assertIsNone(FORBIDDEN.search("\n".join(labels).replace(spec[:12], "")))
        self.assertEqual(choices.count("Blocked plan\n"), 2)
        self.assertEqual(questions, "")
        self.assertEqual(actions, [["model-library.sh", "purge", spec, "--plan", "--json"],
                                   ["pulsar", "inventory", "menu"]])

    def blocked_cleanup_from_service(self, visit):
        spec = self.add_spec()["spec_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "managed", "state": "running", "spec_id": spec})

        def opened(spec_id):
            captured = self.root / "captured-inventory.json"
            captured.write_text(self.live_inventory()(spec_id))
            return {"PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured), "COLUMNS": "120"}

        answers = ["Advanced operations…", "Storage and archive…", "Remove serving copies…"]
        if visit:
            answers.append("Detailed inventory…")
        _, result, actions, _, questions = self.browse(
            [*answers, "<enter>", "Back", "Back", "Back"], env_extra=opened, plan=plan, with_home=True)
        expected = [["model-library.sh", "purge", spec, "--plan", "--json"]]
        if visit:
            expected.append(["pulsar", "inventory", "menu"])
        self.assertEqual(actions, expected)
        self.assertEqual(questions, "")
        return result

    def test_blocked_cleanup_forgets_the_service_capture_after_visiting_inventory(self):
        result = self.blocked_cleanup_from_service(True)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("running on fixture-remote", result.stdout)
        latest = result.stdout.rsplit("Running?", 1)[-1]
        self.assertIn("not checked here", latest)
        self.assertNotIn("running on fixture-remote", latest)

    def test_closing_a_blocked_preview_alone_keeps_the_service_capture(self):
        result = self.blocked_cleanup_from_service(False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("running on fixture-remote", result.stdout.rsplit("Running?", 1)[-1])

    def test_inventory_visit_from_blocked_cleanup_rechecks_files_before_reopening_the_list(self):
        recipe = self.add_spec()
        manifest = self.put_home(recipe)
        spec = recipe["spec_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "managed", "state": "running", "spec_id": spec})
        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "#0", "Remove serving copies…", "Detailed inventory…",
             "<enter>", "Back", "Back"], plan=plan, env_extra=self.file_inventory(manifest=manifest), with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        read = [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]]
        self.assertEqual(actions, [*read, ["model-library.sh", "purge", spec, "--plan", "--json"],
                                   ["pulsar", "inventory", "menu"], *read])
        self.assertEqual(choices.count("Free disk space from this spec\n"), 1)
        self.assertEqual(questions, "")

    def test_browse_recovery_opens_manage_machines_and_does_not_restart_by_default(self):
        from model_library.catalog_menu import BROWSE_RECOVERY
        from tests.test_cluster_menu import FORBIDDEN
        for label in BROWSE_RECOVERY.values():
            self.assertIsNone(FORBIDDEN.search(label), label)
        self.ACTION = self.ACTION.replace("raise SystemExit(rc)", """
if sys.argv[1:] == ["topology", "menu"]:
    print("manage", os.environ.get("_PULSAR_MANAGE_MACHINES"), os.environ.get("PULSAR_MENU_PARENT"))
raise SystemExit(rc)
""")
        spec, result, actions, choices, questions = self.browse(
            ["<enter>", "Advanced operations…", "Start only…", "fixture-host", "Manage machines…",
             "<enter>", "Back", "Back"], confirms=["yes"], env_extra=self.start_membership,
            launch={"start_rc": 1, "blockers": ["topology_incomplete", "node_unreachable", "docker_unavailable"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(choices.count("Manage machines…\nCheck machines and network\nRun diagnostics\nBack\n"), 2)
        self.assertIn("manage 1 Home › Models › Browse catalog › example/model › Advanced operations › Recovery",
                      result.stdout)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"], ["pulsar", "topology", "menu"]])
        self.assertEqual(len(questions.splitlines()), 1)

    def test_browse_refuses_clearance_without_a_manifest_even_for_a_single_file_set(self):
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "views": [], "actions": []},
                "incomplete_preparations": [{"node_id": "fixture-node", "stage": "/fixture/staging"}]}
        _, result, actions, _, questions = self.browse([
            "<enter>", "Advanced operations…", "Storage and archive…", "Remove serving copies…",
            "Back", "Back", "Back", "Back"], confirms=["yes"], with_home=True, plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no file set ID", result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual([action[-2:] for action in actions], [["--plan", "--json"]])

    def test_browse_will_not_approve_another_file_set(self):
        _, result, actions, _, questions = self.browse([
            "<enter>", "Advanced operations…", "Restore files…", "<enter>", "fixture-host",
            "Back", "Back", "Back"], confirms=["yes"], with_home=True, speculative=True,
            plan={"snapshot_manifest_id": "0" * 64})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("different file set", result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual([action[-2:] for action in actions], [["--plan", "--json"]])

    def test_read_only_always_withholds_live_operations(self):
        _, result, actions, choices, _ = self.browse(["<enter>", "Back", "Back"], menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertNotIn("Check running services", choices)
        self.assertNotIn("Verify files", choices)
        self.assertNotIn("Advanced operations", choices)

    def test_filters_and_selected_recipe_survive_comparison_before_and_after_setup(self):
        from release_spec.tests.test_serving_guard import FIXTURES, guarded
        extra = guarded(json.loads((FIXTURES / "spec.json").read_text()))
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI + '\nprompt_input() { _pop "$MENU_ANSWERS"; }\n'
        for configured in (False, True):
            with self.subTest(configured=configured):
                self.setUp()
                suffix = "" if configured else " (read-only)"
                context = {"PULSAR_MENU_PARENT": "Home"}
                if configured:
                    context.update(PULSAR_MENU_PARENT="Home › Models", PULSAR_CATALOG_BROWSE="1")
                spec, result, actions, choices, questions = self.run_menu(
                    ["Search by model name…", "EXAMPLE/", "Filter by machine count…", "1 machine", "#4",
                     "View recipe", "Compare recipes…", "#0", "Back", "Back"],
                    menu_args=() if configured else ("--read-only",), env_extra=lambda _: context,
                    additional_specs=(extra,))
                self.assertEqual(result.returncode, 0, result.stderr)
                first, second = sorted([spec, extra["spec_id"]])
                releases = self.root / "shell/releases"
                self.assertEqual(actions, [["pulsar", "spec", "compare", "--before", str(releases / f"{second}.json"),
                                            "--after", str(releases / f"{first}.json")]])
                self.assertEqual(questions, "")
                self.assertEqual(self.cursor("Select a catalog spec" + suffix), ["3", "3", "3", "4"])
                self.assertIn(f"model_library.catalog show {second}", choices)
                last = choices.rsplit("Select a catalog spec" + suffix + "\n", 1)[1]
                self.assertIn("Search by model name… (EXAMPLE/)\nFilter by machine count… (1)", last)
                self.assertIn("Status labels\nBack", last)
                self.assertIn("1 machine", last.split("Clear filters\n", 1)[1])
                self.assertNotIn("1 node", choices)
                if configured:
                    self.assertIn("Check running services", last)
                else:
                    self.assertNotIn("Check running services", choices)
                    self.assertNotIn("Check model files", choices)
                    self.assertEqual(choices.count("Selected recipe (read-only)\nView recipe\nPublished results\n"
                                                   "Compare recipes…\nBack\n"), 3)

    def test_search_filter_and_clear_in_the_saved_catalog_make_no_machine_requests(self):
        self.UI = ((ROOT / "scripts/ui.sh").read_text() + self.UI
                   + '\nprompt_input() { _pop "$MENU_ANSWERS"; }\n')
        spec, result, actions, choices, questions = self.run_menu(
            ["Search by model name…", "EXAMPLE/", "Filter by machine count…", "1 machine", "<enter>",
             "View recipe", "Back", "Search by model name… (EXAMPLE/)", "--none", "<enter>", "Back"],
            menu_args=("--read-only",), env_extra=lambda _: {"PULSAR_MENU_PARENT": "Home › Models"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"model_library.catalog show {spec}", choices)
        self.assertEqual(choices.count("Search by model name… (EXAMPLE/)\nFilter by machine count… (1)"), 2)
        self.assertIn("Clear filters — no matching recipes", choices)
        self.assertEqual(self.cursor("Select a catalog spec (read-only)"), ["3", "3", "3", "3", "2", "3"])
        self.assertIn("Search by model name…\nFilter by machine count…\nClear filters\n",
                      choices.rsplit("Select a catalog spec (read-only)\n", 1)[1])
        self.assertEqual((actions, questions), ([], ""))

    def test_return_from_a_recipe_selects_its_id_after_an_earlier_entry_arrives(self):
        from release_spec.tests.test_serving_guard import FIXTURES, guarded
        plain = json.loads((FIXTURES / "spec.json").read_text())
        first, chosen = sorted((plain, guarded(plain)), key=lambda spec: spec["spec_id"])
        # The filter controls share the real UI. The double still answers the prompts.
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        # Add another recipe for the same model while reading the selected recipe.
        addition = self.root / f"{first['spec_id']}.json"
        addition.write_bytes(pretty_json_bytes(first))
        self.UI += '''
emit_frame() {
  cat
  if [ ! -e "$REPO_DIR/releases/${ADDITION##*/}" ]; then cp "$ADDITION" "$REPO_DIR/releases/"; fi
}
'''
        spec, result, actions, choices, questions = self.run_menu(
            ["<enter>", "Published results", "<esc>", "<enter>", "View recipe", "Back", "Back"],
            menu_args=("--read-only",), guarded=chosen["spec_id"] != plain["spec_id"],
            env_extra=lambda _: {"PULSAR_MENU_PARENT": "Home › Models", "ADDITION": str(addition)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(spec, chosen["spec_id"])
        self.assertIn(f"model_library.catalog show {spec}", choices)
        self.assertNotIn(f"model_library.catalog show {first['spec_id']}", choices)
        defaults = (self.root / "choices.log.defaults").read_text().splitlines()
        # Three filter controls precede the recipes.
        self.assertIn("Select a catalog spec (read-only)\t3", defaults)
        self.assertIn("Select a catalog spec (read-only)\t4", defaults)
        self.assertIn("Selected recipe (read-only)\t1", defaults)
        self.assertEqual((actions, questions), ([], ""))

    def test_read_only_catalog_opens_saved_details_without_operations(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Show details", "Published results", "Back", "Back"], archive_root=None, menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertIn(spec, result.stdout)
        self.assertIn("Image", result.stdout)
        self.assertIn("Arguments", result.stdout)
        self.assertIn("Saved records:", result.stdout)
        self.assertIn("Catalog spec (read-only)\nShow details\nPublished results\nCompare catalog specs\nBack\n", choices)
        self.assertIn("None supplied.", result.stdout)
        self.assertEqual(choices.count("Select a catalog spec (read-only)\n"), 2)
        self.assertNotIn("Choose one operation", choices)
        self.assertFalse(self.store.root.exists())
        self.assertIn(f"[page]  | python3 -m model_library.catalog show {spec}\n", choices)
        self.assertIn(f"[page]  | python3 -m model_library.catalog results {spec}\n", choices)
        self.assertNotIn("[continue]", choices)

    def test_the_spec_list_ends_with_the_labels_legend_in_both_modes(self):
        for menu_args in ((), ("--read-only",)):
            with self.subTest(menu_args=menu_args):
                self.setUp()
                _, result, actions, choices, _ = self.run_menu(["What the labels mean", "Back"], archive_root=None,
                                                               menu_args=menu_args)
                self.assertEqual(result.returncode, 0, result.stderr)
                # The legend reads the docs only: its page is the one command run.
                self.assertEqual(actions, [["pulsar", "help", "labels"]])
                block = choices.split("Select a catalog spec", 1)[1].split("\n\n", 1)[0].splitlines()
                self.assertEqual(block[-2:], ["What the labels mean", "Back"])
                self.assertIn("/pulsar help labels\n", choices.split("[page]  | ", 1)[1])

    def test_read_only_frames_leave_out_the_check_hint(self):
        _, result, _, _, _ = self.run_menu(["#0", "Back", "Back"], archive_root=None, menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = " ".join(result.stdout.split())
        self.assertIn("Files not checked yet", shown)
        self.assertNotIn("choose Check now", shown)

    def test_catalog_comparison_uses_only_the_two_selected_published_specs(self):
        from release_spec.tests.test_serving_guard import FIXTURES, guarded
        extra = guarded(json.loads((FIXTURES / "spec.json").read_text()))
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Compare catalog specs", "#0", "Back", "Back"],
            menu_args=("--read-only",), additional_specs=(extra,))
        self.assertEqual(result.returncode, 0, result.stderr)
        before, after = sorted([spec, extra["spec_id"]])
        releases = self.root / "shell/releases"
        self.assertEqual(actions, [["pulsar", "spec", "compare", "--before", str(releases / f"{before}.json"),
                                   "--after", str(releases / f"{after}.json")]])
        self.assertEqual(questions, "")
        self.assertEqual(choices.count("Catalog spec (read-only)\n"), 2)
        self.assertIn(f"Selected spec: {before}", result.stdout)

    def test_single_catalog_spec_has_a_clear_comparison_return(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Compare catalog specs", "Back", "Back"], menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertIn("No other catalog spec supports comparison", result.stdout)
        self.assertEqual(choices.count("Catalog spec (read-only)\n"), 2)

    @staticmethod
    def budget(rc=0):
        """A model budget --json double: one node with 150 GiB left to copy."""
        G = 1024**3
        node = {"node_id": "fixture-node", "available": 300 * G, "used": 50 * G, "total": 1000 * G,
                "reserve": 100 * G, "limit": 200 * G, "path": "/fixture/views"}
        envelope = ({"schema_version": 1, "ok": True, "result": {"kind": "pulsar-storage-budget", "nodes": [node]}}
                    if rc == 0 else {"schema_version": 1, "ok": False,
                                     "error": {"code": "prerequisite_failed", "message": "node storage is unobservable"}})
        return lambda _: {"BUDGET_FIXTURE": json.dumps(envelope), "BUDGET_RC": str(rc)}

    @staticmethod
    def file_inventory(with_model=True, unregistered=False, unavailable=False, extra_specs=0, manifest="c" * 64):
        def environment(spec):
            node = {"node_id": "fixture-node", "hostname": "fixture-host",
                    "observed_at": None if unavailable else "2026-09-05T00:00:00Z",
                    "status": "unknown" if unavailable else "observed",
                    "error": "node unavailable" if unavailable else "",
                    "scopes": [{"path": "/fixture/homes", "kind": "home", "status": "observed"}],
                    "disks": [] if unavailable else [{"path": "/fixture/homes", "available": 150 * 1024**3}],
                    "issues": [], "unidentified": [], "container_error": ""}
            location = {"node_id": "fixture-node", "kind": "home", "hub_path": "/fixture/home",
                        "state": "unknown" if unavailable else "present", "registered_home": not unregistered,
                        "bindings": [], "bindings_observed": not unavailable, "pinned": False, "shared": False,
                        "container_references": None if unavailable else []}
            others = [chr(ord("d") + number) * 64 for number in range(extra_specs)]
            entry = {"snapshot_manifest_id": manifest, "model_id": "example/model", "model_commit": "a" * 40,
                     "payload_bytes": 1024, "locations": [location], "archive": None,
                     "catalog_specs": [] if unregistered else [{"spec_id": value, "snapshot": "target",
                                                                "model_id": "example/model"}
                                                               for value in (spec, *others)],
                     "cleanup_spec_ids": [] if unregistered else [spec, *others]}
            document = {"schema_version": 1, "kind": "pulsar-model-file-inventory",
                        "observed_at": "2026-09-05T00:00:00Z", "nodes": [node],
                        "snapshots": [entry] if with_model else [], "issues": []}
            return {"FILES_FIXTURE": json.dumps({"ok": True, "result": document})}
        return environment

    # R5: the storage budget is on the files page, not in each spec's Storage and archive menu.
    def test_the_files_page_shows_the_storage_budget_under_the_nodes(self):
        both = lambda spec: {**self.file_inventory()(spec), **self.budget()(spec)}
        _, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "Back", "Back"], env_extra=both)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")
        flat = " ".join(result.stdout.split())
        self.assertIn("Storage budget Node Disk free Reserve Pulsar files Can still copy "
                      "fixture-host 300 GiB 100 GiB 50.0 GiB 150 GiB", flat)
        # The budget follows the node block and comes before the model table.
        self.assertLess(flat.index("Free space"), flat.index("Storage budget"))
        self.assertLess(flat.index("Storage budget"), flat.index("Model snapshot"))
        self.assertNotIn("not observed;", flat)
        self.assertIn("Model files and disk space\nexample/model @ aaaaaaaa\nRefresh (checks nodes now)\nBack\n",
                      choices)
        self.setUp()
        storage = self.run_menu(["#0", "Storage and archive…", "Back", "Back", "Back"])[3]
        self.assertNotIn("Storage budget", storage)
        self.assertNotIn("disk headroom", storage)

    def test_a_failed_budget_keeps_the_files_page_and_says_why(self):
        both = lambda spec: {**self.file_inventory()(spec), **self.budget(rc=1)(spec)}
        _, result, actions, _, _ = self.run_menu(
            ["Model files and disk space (checks nodes now)", "Back", "Back"], env_extra=both)
        self.assertEqual(result.returncode, 0, result.stderr)
        flat = " ".join(result.stdout.split())
        self.assertIn("Storage budget not observed; node storage is unobservable", flat)
        self.assertIn("model @aaaaaaaa 1.00 KiB home", flat)

    def test_empty_catalog_still_offers_model_file_discovery(self):
        _, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "Back", "Back"], empty_catalog=True,
            env_extra=self.file_inventory(with_model=False))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")
        self.assertIn("150 GiB", " ".join(result.stdout.split()))
        self.assertIn("No model files were found in Pulsar's folders", " ".join(result.stdout.split()))
        self.assertIn("Model files and disk space\nRefresh (checks nodes now)\nBack\n", choices)

    def test_file_inventory_titles_keep_the_distinguishing_ids_used_by_the_picker(self):
        spec = self.add_spec()
        manifest = self.put_home(spec)

        # Both pairs have the same usual 12-character prefix.
        def sibling(value):
            return value[:12] + ("0" if value[12] != "0" else "1") + value[13:]

        def inventory(spec_id):
            scan = self.file_inventory(manifest=manifest, extra_specs=1)(spec_id)
            data = json.loads(scan["FILES_FIXTURE"])
            first = data["result"]["snapshots"][0]
            first["catalog_specs"][1]["spec_id"] = first["cleanup_spec_ids"][1] = sibling(spec_id)
            data["result"]["snapshots"].append(dict(first, snapshot_manifest_id=sibling(manifest)))
            return {"FILES_FIXTURE": json.dumps(data)}

        # The fixture normally records menu labels only. Capture the path Gum uses as the title.
        self.UI = self.UI.replace(
            '  local header=', '  echo "${_UI_MENU_PATH:-}" >> "$CHOICES_LOG.paths"\n  local header=')
        position = sorted([spec["spec_id"], sibling(spec["spec_id"])]).index(spec["spec_id"])
        _, result, actions, choices, questions = self.browse(
            ["Check model files on machines", "#1", "Back", "#0", f"#{position}", "Back", "Back", "Back", "Back"],
            env_extra=inventory, with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = (self.root / "choices.log.paths").read_text().splitlines()
        for value in (manifest, sibling(manifest)):
            self.assertIn("--snapshot " + value, choices)
            self.assertTrue(any(f"File set [{value[:13]}] › Select associated spec" in p for p in paths), paths)
        self.assertTrue(any(f"example/model [{spec['spec_id'][:13]}] › Free disk space" in p for p in paths), paths)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")

    def test_model_files_opens_registered_recipes_existing_cleanup_previews(self):
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [], "views": [],
                         "actions": [{"rank": 0, "node_id": "fixture-node", "action": "remove-copy",
                                      "retained_bindings": 0}]}, "incomplete_preparations": []}
        spec, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "Purge prepared copies", "Back", "Back", "Back"],
            with_home=True, plan=plan, confirms=["no"], env_extra=self.file_inventory())
        self.assertEqual(result.returncode, 0, result.stderr)
        files, budget = ["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]
        self.assertEqual(actions, [files, budget, ["model-library.sh", "purge", spec, "--plan", "--json"],
                                   files, budget])
        block = choices.split("Free disk space from this spec\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual([label.split(" — ")[0] for label in block],
                         ["Stop", "Unpin prepared copies", "Purge prepared copies", "Remove home", "Back"])
        self.assertIn("Purge", questions)
        self.assertIn("Nothing changed.", result.stdout)

    def test_uncataloged_discovery_is_visible_but_offers_no_cleanup(self):
        # No spec uses the files, so the page is the whole answer: no empty chooser follows it.
        _, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "Back", "Back"],
            empty_catalog=True, env_extra=self.file_inventory(unregistered=True))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")
        self.assertIn("— view only", choices)
        self.assertNotIn("inspect only", choices)
        self.assertNotIn("Clean up through which spec?", choices)
        self.assertNotIn("Model snapshot\nBack\n", choices)
        self.assertEqual(choices.splitlines().count("Model files and disk space"), 2)
        self.assertIn("No catalog spec uses these files, so Pulsar has no cleanup for them. "
                      "Nothing was changed.", " ".join(result.stdout.split()))
        # The overview page names the menu choice; the snapshot page does not.
        pages = [line for line in choices.splitlines() if line.startswith("[page]") and "file_inventory render" in line]
        self.assertEqual([("--snapshot" in line, "--menu" in line) for line in pages],
                         [(False, True), (True, False), (False, True)])

    def test_back_from_cleanup_restores_the_chosen_spec_without_probing_again(self):
        # Load menu_position from the real UI. The double still owns the answers.
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        inventory = self.file_inventory(extra_specs=1)
        spec, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "#1", "Back", "Back", "Back", "Back"],
            with_home=True, env_extra=lambda value: dict(inventory(value), PULSAR_MENU_PARENT="Home › Advanced"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Spec [{spec[:12]}]", choices)
        self.assertIn("Free disk space from this spec\n", choices)
        self.assertEqual(self.cursor("Clean up through which spec?"), ["", "1"])
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")

    def shared_cleanup(self, confirm):
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [], "views": [],
                         "actions": [{"rank": 0, "node_id": "fixture-node", "action": "remove-copy",
                                      "retained_bindings": 0}]}, "incomplete_preparations": []}
        inventory = self.file_inventory(extra_specs=1)
        spec, result, actions, _, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "#1", "Purge prepared copies",
             "Back", "Back", "Back", "Back"], with_home=True, plan=plan, confirms=[confirm],
            env_extra=lambda value: dict(inventory(value), PULSAR_MENU_PARENT="Home › Advanced"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Purge", questions)
        return spec, actions

    def test_declining_cleanup_keeps_the_shared_spec_and_the_file_scan(self):
        spec, actions = self.shared_cleanup("no")
        self.assertEqual(self.cursor("Clean up through which spec?"), ["", "1"])
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"],
                                   ["pulsar", "model", "budget", "--json"],
                                   ["model-library.sh", "purge", spec, "--plan", "--json"]])

    def test_cleanup_that_ran_refreshes_both_files_and_budget(self):
        spec, actions = self.shared_cleanup("yes")
        scan = [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]]
        self.assertEqual(self.cursor("Clean up through which spec?"), [""])
        self.assertEqual(actions, [*scan, ["model-library.sh", "purge", spec, "--plan", "--json"],
                                   ["model-library.sh", "purge", spec, "--yes"], *scan])

    def test_back_from_a_catalog_machine_returns_before_any_operation(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Check now (suggested)", "Back", "Back", "Back"], with_home=True,
            env_extra=lambda _: {"PULSAR_MENU_PARENT": "Home › Advanced"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Which machine's files should be checked?\nfixture-host\nBack\n", choices)
        self.assertEqual((actions, questions), ([], ""))

    def test_files_that_two_specs_share_ask_which_spec_to_clean_up_through(self):
        _, result, actions, choices, questions = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "Back", "Back", "Back"],
            env_extra=self.file_inventory(extra_specs=1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])
        self.assertEqual(questions, "")
        block = choices.split("Clean up through which spec?\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(len(block), 3, block)
        self.assertTrue(all(label.startswith("Spec [") and label.endswith(" — target") for label in block[:2]), block)
        self.assertEqual(block[2], "Back")
        self.assertNotIn("Cleanup recipe", choices)

    # R8a: after a records loss, the catalog's own Model files scan sees the
    # recipe's home on a node. Download, whose plan registers such a folder
    # without fetching anything, comes before Restore, which copies.
    def test_files_the_scan_found_lead_to_download_on_their_machine(self):
        def scan(spec_id):
            release = json.loads((self.repo / "releases" / f"{spec_id}.json").read_text())
            manifest = release["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
            return self.file_inventory(unregistered=True, manifest=manifest)(spec_id)
        plan = {"kind": "pulsar-acquisition-plan", "action": "reuse", "selected_node": "fixture-node",
                "home": {"node_id": "fixture-node"}}
        # Check now reads homes from records only, so even with no saved check
        # the scan's files lead to Download.
        saved = {"local_state": "missing", "archive_state": "verified", "blockers": []}
        for observation, before in ((saved, "Next Restore"), (None, "Next Check now — no saved check")):
            with self.subTest(saved_check=observation is not None):
                self.setUp()
                # The frame names machines from the saved topology, which run_menu points here.
                (self.root / "no-topology.json").write_text(json.dumps(
                    {"nodes": [{"node_id": "fixture-node", "hostname": "fixture-host"}]}))
                spec, result, actions, choices, questions = self.run_menu(
                    ["#0", "Back", "Model files and disk space (checks nodes now)", "Back", "#0",
                     "Download (suggested)", "#0", "Back", "Back"],
                    observation=observation, plan=plan, confirms=["no"], env_extra=scan)
                self.assertEqual(result.returncode, 0, result.stderr)
                frames = " ".join(result.stdout.split()).split(f"[{spec[:12]}]")
                # Before the scan, the saved records; after it, the files found on the node.
                self.assertIn(before, frames[1])
                self.assertNotIn("files found", frames[1])
                self.assertIn("files found on fixture-host, not in Pulsar's records; Download checks them",
                              frames[-1])
                self.assertIn("Next Download — files found on fixture-host but not in Pulsar's records; "
                              "Download checks them before fetching anything", frames[-1])
                self.assertIn("Which machine should hold the model files?\n"
                              "fixture-host — files found here, not in Pulsar's records\n\n", choices)
                self.assertEqual(self.cursor("Which machine should hold the model files?"), ["0"])
                self.assertEqual(actions, [["pulsar", "model", "files", "--json"],
                                           ["pulsar", "model", "budget", "--json"],
                                           ["model-library.sh", "acquire", spec, "--node", "fixture-node", "--plan",
                                            "--json"]])
                self.assertIn("Nothing is downloaded.", questions)
                self.assertIn("Nothing changed.", result.stdout)

    def test_a_failed_scan_leaves_the_suggestion_and_question_unchanged(self):
        spec, result, actions, choices, _ = self.run_menu(
            ["Model files and disk space (checks nodes now)", "#0", "Download", "#0", "Back", "Back"],
            observation={"local_state": "missing", "archive_state": "verified", "blockers": []},
            confirms=["no"], env_extra=lambda _: {
                "FILES_FIXTURE": json.dumps({"schema_version": 1, "ok": False,
                                             "error": {"code": "prerequisite_failed", "message": "no topology"}}),
                "FILES_RC": "2"})
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = " ".join(result.stdout.split())
        self.assertIn("Next Restore", shown)
        self.assertNotIn("files found", shown + choices)
        self.assertIn("Which machine should hold the model files?\nfixture-host\n\n", choices)
        self.assertEqual(self.cursor("Which machine should hold the model files?"), [""])

    # TUI-42: both run read-only in the pager, with no question.
    def test_verify_running_service_and_full_file_audit_ask_nothing(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Verify running service", "fixture-host", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "observe", spec, "--node", "fixture-node"]])
        self.assertEqual(questions, "")
        self.assertIn("[page] Verifying the running service on every rank… | ", choices)
        self.assertIn("Which machine runs the service?", choices)
        self.setUp()
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Full file audit (slow; hashes every file)", "fixture-host", "Back",
             "Back"], with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "model", "info", spec, "--full", "--node", "fixture-node"]])
        self.assertEqual(questions, "")
        self.assertIn("[page] Hashing every prepared file; this can take many minutes… | ", choices)
        # A failure is held on screen to read.
        self.setUp()
        _, result, _, choices, _ = self.run_menu(["#0", "Verify running service", "fixture-host", "Back", "Back"],
                                                 action_rc=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[continue]", choices)

    def test_unreachable_node_keeps_saved_model_visible_as_unknown(self):
        _, result, actions, choices, _ = self.run_menu(
            ["Model files and disk space (checks nodes now)", "Back", "Back"], with_home=True,
            env_extra=self.file_inventory(unavailable=True))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("node unavailable", " ".join(result.stdout.split()))
        self.assertIn("example/model", choices)
        self.assertEqual(actions, [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]])

    def test_esc_from_read_only_details_returns_to_catalog(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "<esc>", "<esc>"], menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertEqual(choices.count("Select a catalog spec (read-only)\n"), 2)

    def test_ctrl_c_in_read_only_details_exits_the_menu(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "<ctrl-c>"], menu_args=("--read-only",))
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertEqual(choices.count("Select a catalog spec (read-only)\n"), 1)

    def test_menu_returns_to_the_recipe_after_an_action(self):
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host", "Back", "Back"], with_home=True,
            check_observation={"local_state": "ready", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "check", spec, "--node", "fixture-node", "--json"]])
        self.assertIn("✓ Check now finished for", result.stdout)
        self.assertEqual(choices.count("Choose one operation\n"), 2)
        self.assertEqual(choices.count("Select a catalog spec\n"), 2)
        # The node picker names machines by hostname and passes the stable node_id.
        self.assertIn("Which machine's files should be checked?\nfixture-host\n", choices)
        self.assertNotIn("fixture-node", choices)
        # A home on another node is not preselected here.
        self.assertEqual(self.cursor("Which machine's files should be checked?"), [""])

    def cursor(self, header):
        """Where each choose_index call with HEADER started its cursor ("" for the first choice, unset)."""
        lines = (self.root / "choices.log.defaults").read_text().splitlines()
        return [line.split("\t", 1)[1] for line in lines if line.split("\t", 1)[0] == header]

    # R6: the question stays, and the cursor starts on the recorded node.
    def test_the_machine_question_starts_on_the_recorded_node(self):
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host", "Back", "Back"], with_home=True, home_node="fixture-node",
            check_observation={"local_state": "ready", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "check", spec, "--node", "fixture-node", "--json"]])
        self.assertIn("Which machine's files should be checked?\nfixture-host — home recorded here\n", choices)
        self.assertEqual(self.cursor("Which machine's files should be checked?"), ["0"])
        # Restore chooses where the files go, so nothing is preselected.
        self.setUp()
        _, result, _, choices, _ = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], with_home=True, home_node="fixture-node",
            confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cursor("Which machine should hold the model files?"), [""])

    # R6: Live status uses the recorded node, so no machine question.
    def test_live_status_asks_no_machine_question(self):
        spec, result, actions, choices, _ = self.run_menu(["#0", "Live status", "Back", "Back"], action_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["status.sh", spec]])
        self.assertNotIn("Which machine", choices)

    def reviewed(self, spec, *, apply=(0,)):
        self.reviews = stop_runner(self.root / "shell", apply=apply)
        return {"PULSAR_MENU_PARENT": "Home › Running services › Detailed inventory"}

    def test_storage_file_inventory_keeps_the_reviewed_stop_route(self):
        manifest = self.put_home(self.add_spec())
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        self.ACTION = self.ACTION.replace('    fixture = json.loads(os.environ["LAUNCH_FIXTURE"])', """
    if sys.argv[1:] == ["models", "files"]:
        script = os.path.join(os.path.dirname(sys.argv[0]), "scripts", "model-storage.sh")
        os.execvp("bash", ["bash", script, "files"])
    fixture = json.loads(os.environ["LAUNCH_FIXTURE"])""")

        def storage(spec):
            shell = self.root / "shell"
            self.reviews = stop_runner(shell)
            for name in ("models-menu.sh", "menu-settings.sh", "interrupt.sh"):
                shutil.copy(ROOT / "scripts" / name, shell / "scripts" / name)
            # Only the initial Storage selection is scripted. The file menu and review are real.
            (shell / "scripts/storage_overview.py").write_text(
                'from pathlib import Path\nimport sys\n'
                'if sys.argv[3] == "disk":\n'
                '    (Path(sys.argv[2]) / "selection").write_text("files")\n'
                '    raise SystemExit(20)\n')
            return {**self.file_inventory(manifest=manifest)(spec), "PULSAR_MENU_SESSION": str(self.root),
                    "PULSAR_MENU_PARENT": ""}

        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Stop service…", "Stop service…", "Back", "Back"],
            confirms=["<enter>", "yes"], with_home=True, env_extra=storage, entry=("models-menu.sh", "--storage"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("File inventory\n[" + manifest[:12] + "]", choices)
        self.assertEqual(questions.count("Stop the service on machine-0?"), 2)
        self.assertEqual([json.loads(line) for line in self.reviews.read_text().splitlines()],
                         [["preview", "stop", spec], ["preview", "stop", spec], ["apply", "0" * 64, "stop", spec]])
        scans = [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]]
        self.assertEqual(actions, [["pulsar", "models", "files"], *scans, *scans])

    def test_a_catalog_stop_from_home_uses_only_the_reviewed_service(self):
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Stop", "Back", "Back"], confirms=["yes"], env_extra=self.reviewed)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertNotIn("Which machine", choices)
        self.assertIn("machine-0", questions)
        self.assertIn("Running? not observed since Stop", " ".join(result.stdout.split()))
        self.assertEqual([json.loads(line) for line in self.reviews.read_text().splitlines()],
                         [["preview", "stop", spec], ["apply", "0" * 64, "stop", spec]])

    def test_a_reviewed_stop_reports_only_the_machine_approved_after_a_refusal(self):
        from tests.test_serve_menu import topology
        machines = ("rack, A [fixture:1]", "rack, A [fixture:2]")

        def setup(spec):
            saved = topology()
            for index, node in enumerate(saved["nodes"][:2], 1):
                node.update(node_id=f"fixture:{index}", hostname="rack, A")
            path = self.root / "saved.json"
            path.write_text(json.dumps(saved))
            self.reviews = stop_runner(self.root / "shell", machines=machines, apply=(3, 0))
            return {"CLUSTER_TOPOLOGY_FILE": str(path)}

        spec, result, actions, _, questions = self.browse(
            ["<enter>", "Advanced operations…", "Stop service…", *machines, "Back", "Back"],
            confirms=["yes", "yes"], env_extra=setup)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions.splitlines(), [f"Stop on {name}? Model files are kept." for name in machines])
        calls = [json.loads(line) for line in self.reviews.read_text().splitlines()]
        self.assertEqual(calls, [call for i in (1, 2) for call in
                                 (["preview", "stop", spec], ["apply", f"{i:064x}", "stop", spec])])
        last = " ".join(result.stdout.split()).rpartition("Running?")[2]
        self.assertTrue(last.startswith(" stopped on rack, A [fixture:2]; other machines not observed since"), last)

    def test_partial_reviewed_stop_invalidates_both_running_and_absent_observations(self):
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        for running in (True, False):
            with self.subTest(running=running):
                if not running:
                    self.setUp()
                spec, result, actions, choices, _ = self.run_menu(
                    ["Check running services (service inventory)", "#0", "Stop", "Back", "Back"],
                    inventory=self.live_inventory() if running else self.blocking_inventory(),
                    confirms=["yes"], env_extra=lambda spec: self.reviewed(spec, apply=(1,)))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
                reviews = [json.loads(line) for line in self.reviews.read_text().splitlines()]
                args = ["--reference", reviews[0][2], "stop", spec]
                self.assertEqual(reviews, [["preview", *args], ["apply", "0" * 64, *args]])
                published = json.loads((self.reviews.parent / "stop-selection.json").read_text())
                self.assertIn("services", published)
                last = " ".join(result.stdout.split()).rpartition("Running?")[2]
                self.assertTrue(last.startswith(" not observed since Stop"), last)
                self.assertIn("service outcome unconfirmed", result.stdout)
                self.assertIn("Live status (suggested)", choices.strip().split("\n\n")[-2])

    def fail_catalog_read(self, command, code):
        """Let the menu print valid choices before the command fails."""
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI + f"""
catalog_menu() {{
    local rc=0
    python3 -m model_library.catalog_menu "$@" || rc=$?
    if [[ $1 = {command} ]]; then return {code}; fi
    return "$rc"
}}
"""

    def test_file_inventory_rejects_partial_and_interrupted_recipe_views(self):
        for status in (0, 2, 130):
            with self.subTest(status=status):
                self.setUp()
                manifest = self.put_home(self.add_spec())
                scan = self.file_inventory(manifest=manifest, extra_specs=1)
                self.UI = type(self).UI + r"""
catalog_menu() {
    if [ "$1" = view ]; then
        printf 'recipe\t1\torg/model\nheader\tPartial recipe\noption\tmain\tstop\tStop service…\n'
        return "$READ_STATUS"
    fi
    python3 -m model_library.catalog_menu "$@"
}
"""
                _, result, actions, choices, questions = self.browse(
                    ["Check model files on machines", "#0", "#1", "Back", "Back"],
                    env_extra=lambda spec: {**scan(spec), "READ_STATUS": str(status)}, with_home=True)
                self.assertEqual(result.returncode, 130 if status == 130 else 0, result.stderr)
                self.assertEqual(choices.count("Select associated spec"), 1)
                self.assertNotIn("Free disk space from this spec", choices)
                self.assertEqual(questions, "")
                expected = [["pulsar", "model", "files", "--json"], ["pulsar", "model", "budget", "--json"]]
                self.assertEqual(actions, expected)
                if status != 130:
                    self.assertIn("could not read the selected recipe", result.stderr)

    def test_interrupted_machine_list_does_not_offer_start(self):
        self.fail_catalog_read("node-choices", 130)
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Start"], env_extra=self.reviewed)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual((actions, questions), ([], ""))
        self.assertNotIn("fixture-host", choices)

    def test_failed_recovery_list_after_refused_start_never_offers_stop(self):
        self.fail_catalog_read("start-choices", 2)
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes"],
            launch={"start_rc": 1, "blockers": ["service_exists"]}, env_extra=self.reviewed)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([action[:2] for action in actions], [["pulsar", "start"]])
        self.assertNotIn("Start was refused: 1 blocker", choices)
        self.assertEqual(len(questions.splitlines()), 1)
        self.assertFalse(self.reviews.exists())

    def test_interrupted_blocker_list_cannot_offer_stop(self):
        from release_spec.tests.test_serving_guard import FIXTURES
        spec = json.loads((FIXTURES / "spec.json").read_text())["spec_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "managed", "state": "running", "spec_id": spec})
        self.fail_catalog_read("blocked-choices", 130)
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies"], plan=plan, env_extra=self.reviewed)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Blocked plan\n", choices)
        self.assertEqual(questions, "")
        self.assertFalse(self.reviews.exists())
        self.assertEqual(actions, [["model-library.sh", "purge", spec, "--plan", "--json"]])

    def check_empty_storage_review(self, command):
        spec = self.add_spec()
        plan = {"kind": "pulsar-home-removal-plan", "eligible": True, "blockers": [],
                "home": {"node_id": "node-a", "snapshot_manifest_id": self.put_home(spec)}}
        self.UI += '''
catalog_menu() {
    if [[ $1 = "$EMPTY" ]]; then echo "$1" >> "$CHOICES_LOG.failed"; return 0; fi
    python3 -m model_library.catalog_menu "$@"
}
'''
        _, result, actions, _, questions = self.browse(
            ["<enter>", "Advanced operations…", "Storage and archive…", "Remove original files…",
             "Back", "Back", "Back", "Back"], plan=plan, with_home=True, archive_root="", confirms=["yes"],
            env_extra=lambda _spec: {"EMPTY": command})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "choices.log.failed").read_text().strip(), command)
        self.assertEqual(questions, "")
        self.assertEqual(actions, [["model-library.sh", "remove", spec["spec_id"], "--plan", "--json"]])

    def test_an_empty_file_scope_cannot_authorize_removal(self):
        self.check_empty_storage_review("scope")

    def test_an_empty_storage_summary_cannot_authorize_removal(self):
        self.check_empty_storage_review("preview")

    def test_an_empty_confirmation_question_cannot_authorize_removal(self):
        self.check_empty_storage_review("confirm")

    def test_interrupted_storage_preview_does_not_reach_confirmation(self):
        self.fail_catalog_read("preview", 130)
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies"],
            plan={"plan": {"kind": "pulsar-purge-plan", "eligible": True, "actions": [], "views": []}},
            env_extra=self.reviewed)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual([action[-2:] for action in actions], [["--plan", "--json"]])

    def test_clearing_a_blocker_needs_its_own_review_and_does_not_resume_removal(self):
        from release_spec.tests.test_serving_guard import FIXTURES
        fixture = json.loads((FIXTURES / "spec.json").read_text())
        spec = fixture["spec_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "managed", "state": "running", "spec_id": spec})
        self.UI = (ROOT / "scripts/ui.sh").read_text() + self.UI
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies", f"Stop example/model ({spec[:12]})",
             "Back", "Back", "Back"], plan=plan, confirms=["yes"], env_extra=self.reviewed)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "purge", spec, "--plan", "--json"]])
        self.assertIn("machine-0", questions)
        reviews = [json.loads(line) for line in self.reviews.read_text().splitlines()]
        args = ["--blocked-plan", reviews[0][2], "blocker", spec]
        self.assertEqual(reviews, [["preview", *args], ["apply", "0" * 64, *args]])
        self.assertEqual(json.loads((self.reviews.parent / "stop-selection.json").read_text()), plan)

    # R6: a Stop whose fresh inventory saw the one-node service on one confirmed
    # node stops it there without the machine question; the Stop question stays.
    def test_stop_of_a_service_seen_on_one_node_skips_the_machine_question(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Stop", "Back", "Back"], confirms=["yes"], inventory=self.live_inventory(node_id="fixture-node"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"], ["down.sh", spec, "--node", "fixture-node"]])
        self.assertNotIn("Which machine", choices)
        self.assertEqual(questions, f"Stop and remove the service containers of example/model [{spec[:12]}] on "
                                    "fixture-node (not in saved topology)? Model files, pins and archives are kept.\n")
        # Seen on a node that is not confirmed here: the question stays.
        self.setUp()
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Stop", "fixture-host", "Back", "Back"], confirms=["no"], inventory=self.live_inventory())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Which machine runs the service?\nfixture-host\n", choices)
        # A failed refresh never skips the question.
        self.setUp()
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Stop", "fixture-host", "Back", "Back"], confirms=["no"], inventory="", inventory_rc=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
        self.assertIn("Which machine runs the service?\nfixture-host\n", choices)

    def test_failed_action_keeps_the_session(self):
        _, result, actions, choices, _ = self.run_menu(["#0", "Check now (suggested)", "fixture-host", "Back", "Back"], action_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertIn("✗ Check now failed for", result.stdout)
        self.assertIn("exit 1 after", result.stdout)
        self.assertEqual(choices.count("Choose one operation\n"), 2)

    def test_check_without_a_readable_observation_leaves_the_result_unknown(self):
        _, result, _, _, _ = self.run_menu(["#0", "Check now (suggested)", "fixture-host", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("did not return a readable saved observation", result.stderr)
        outcome = " ".join(result.stdout.split())
        self.assertRegex(outcome, r"\? Check now could not finish for \S+, so its result is unknown\. exit 3 after")
        self.assertNotIn("rejected", outcome)

    def test_live_status_not_running_reads_as_safe_to_start(self):
        _, result, actions, _, _ = self.run_menu(["#0", "Live status", "Back", "Back"], action_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[0][0], "status.sh")
        outcome = " ".join(result.stdout.split())
        self.assertRegex(outcome, r"▲ \S+ is not running\. exit 1 after \d+s · no node runs it, so starting it won't conflict")
        self.assertNotIn("✗", outcome)

    def test_live_status_that_could_not_observe_a_node_says_not_to_start(self):
        _, result, _, _, _ = self.run_menu(["#0", "Live status", "Back", "Back"], action_rc=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = " ".join(result.stdout.split())
        self.assertRegex(outcome, r"\? Whether \S+ is running is unknown: a node could not be observed\.")
        self.assertIn("don't start it until Live status observes every node", outcome)

    @staticmethod
    def live_inventory(state="running", *, age_minutes=0, unobserved=False, node_id=None):
        """A service inventory double for one spec, observed age_minutes ago,
        running on the worker (node-1, or NODE_ID)."""
        from tests.test_inventory_menu import snapshot
        def build(spec_id):
            document = snapshot(spec_id, state=state)
            if node_id:
                document["nodes"]["worker"]["node_id"] = node_id
            document["generated_at"] = (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()
            if unobserved:
                document["services"] = []
                document["nodes"]["worker"]["probe_status"] = "unreachable"
            return json.dumps(document)
        return build

    @staticmethod
    def blocking_inventory(conf=None, *, served=None, node_id="fixture-node", port=8000, mib=91136):
        """A service inventory double taken now in which another Pulsar-managed
        service, spec CONF (SERVED names one outside the catalog), runs on
        fixture-host (NODE_ID) with PORT and MIB of GPU memory. Without CONF,
        nothing runs."""
        from tests.test_inventory_menu import snapshot
        document = snapshot(conf or "0" * 64)
        document["nodes"]["worker"].update(node_id=node_id, hostname="fixture-host")
        document["generated_at"] = datetime.now(timezone.utc).isoformat()
        service = document["services"][0]
        service["ranks"][0].update(gpu_memory={"measured_mib": mib}, observed_api_port=port)
        if served:
            service["served_name"] = served
        if conf is None:
            document["services"] = []
        return json.dumps(document)

    def test_running_services_are_checked_only_when_asked(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Back", "Check running services (service inventory)", "#0", "Back", "Back"],
            inventory=self.live_inventory())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
        self.assertEqual(questions, "")
        text = " ".join(result.stdout.split())
        first, _, second = text.partition("Running services: service inventory less than a minute ago.")
        self.assertTrue(second, text)
        self.assertIn("Running? not checked here; choose Live status", first)
        self.assertIn("Next Check now", first)
        self.assertIn("Running? running on fixture-remote (service inventory, less than a minute ago)", second)
        self.assertIn("Next Live status — running on fixture-remote", second)
        menus = choices.split("\n\n")
        # The list, a recipe, the list again, then the list and recipe after the check.
        self.assertNotIn("running on", menus[0] + menus[2])
        self.assertIn("running on 1 node", menus[3])
        self.assertIn("Live status (suggested)", menus[4])

    def test_an_old_inventory_reads_as_last_seen(self):
        _, result, _, choices, _ = self.run_menu(
            ["Check running services (service inventory)", "#0", "Back", "Back"],
            inventory=self.live_inventory(age_minutes=30))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Running? last seen running on fixture-remote (service inventory, 30 minutes ago)", text)
        self.assertIn("last seen running 30 minutes ago", choices)
        self.assertIn("Live status (suggested)", choices)

    def test_an_unobserved_node_is_unknown_not_absent(self):
        _, result, _, choices, _ = self.run_menu(
            ["Check running services (service inventory)", "#0", "Back", "Back"],
            inventory=self.live_inventory(unobserved=True))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("not observed: fixture-remote", text)
        self.assertIn("Running? unknown; fixture-remote was not observed", text)
        self.assertNotIn("not running", text)

    def test_a_failed_or_unreadable_inventory_leaves_the_menu_usable(self):
        for rc, fixture, expected in ((3, "", "✗ Running services could not be checked; the reason is above. exit 3"),
                                      (0, "not json", "✗ The service inventory could not be read")):
            with self.subTest(rc=rc):
                self.setUp()
                _, result, actions, choices, _ = self.run_menu(
                    ["Check running services (service inventory)", "#0", "Back", "Back"],
                    inventory=fixture, inventory_rc=rc)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, " ".join(result.stdout.split()))
                self.assertIn("Running? not checked here", " ".join(result.stdout.split()))
                self.assertIn("[continue]", choices)

    def test_ctrl_c_while_checking_running_services_exits_the_menu(self):
        _, result, _, choices, _ = self.run_menu(
            ["Check running services (service inventory)", "Back"], inventory="", inventory_rc=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(choices.count("Select a catalog spec\n"), 1)

    def test_read_only_catalog_never_offers_a_service_probe(self):
        _, result, _, choices, _ = self.run_menu(["Back"], menu_args=("--read-only",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Check running services", choices)

    def test_live_status_and_stop_outcomes_date_the_frame(self):
        _, result, _, _, _ = self.run_menu(["#0", "Live status", "Back", "Back"], action_rc=1)
        text = " ".join(result.stdout.split())
        self.assertIn("Running? not running on any node (Live status, less than a minute ago)", text)
        self.setUp()
        _, result, _, _, _ = self.run_menu(["#0", "Live status", "Back", "Back"], action_rc=0)
        text = " ".join(result.stdout.split())
        self.assertIn("Running? a service exists (Live status, less than a minute ago)", text)
        self.assertIn("Live status (suggested)", text + self.root.joinpath("choices.log").read_text())

    def test_live_status_after_start_replaces_the_started_suggestion(self):
        _, result, actions, _, _ = self.run_menu(
            ["#0", "Start", "fixture-host", "Live status (suggested)", "Back", "Back"],
            confirms=["yes"], action_rc=1, launch={"start_rc": 0})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([action[:2] for action in actions], [["pulsar", "start"], ["status.sh", actions[1][1]]])
        text = " ".join(result.stdout.split())
        last = text.rpartition("Running?")[2]
        self.assertTrue(last.startswith(" not running on any node (Live status"), last)
        self.assertNotIn("started from this menu", last)

    def test_start_question_names_the_setting_that_tells_recipes_of_one_model_apart(self):
        from release_spec import serving
        from release_spec.tests.test_serving_guard import FIXTURES
        base = json.loads((FIXTURES / "spec.json").read_text())
        longer = serving.apply_overrides(base, {"engine_args": [*base["recipe"]["engine_args"], "--max-model-len", "1048576"]})
        order = sorted([base["spec_id"], longer["spec_id"]])
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["no"], additional_specs=(longer,))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        fact = "context 1M" if order[0] == longer["spec_id"] else "context not set"
        self.assertIn(f"Start example/model ({fact}) on fixture-node", questions)
        self.assertIn(f"{order[1][:12]} · context ", choices)

    def test_a_one_node_stop_does_not_claim_absence_everywhere(self):
        _, result, _, _, _ = self.run_menu(["#0", "Stop", "fixture-host", "Back", "Back"], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Running? stopped on fixture-node; other nodes not observed since (Stop,", text)
        self.assertNotIn("not running on any node", text)

    def test_open_from_services_keeps_results_on_the_selected_catalog_spec(self):
        captured = self.root / "captured-inventory.json"

        def opened(spec_id):
            data = json.loads(self.live_inventory()(spec_id))
            data["services"][0].update(selected_spec_id=spec_id, spec_id="a" * 64)
            captured.write_text(json.dumps(data))
            return {"COLUMNS": "80", "PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}

        spec, result, actions, choices, _ = self.browse(["Published results", "Back"], env_extra=opened)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertIn("Modified recipe. Published results are for the selected catalog spec only.", result.stdout)
        self.assertIn(spec, choices)
        self.assertNotIn("a" * 64, choices)

    def test_return_from_preparation_keeps_the_warning_without_reusing_service_data(self):
        def opened(spec_id):
            captured = self.root / "captured-inventory.json"
            data = json.loads(self.live_inventory()(spec_id))
            data["services"][0].update(selected_spec_id=spec_id, spec_id="a" * 64)
            captured.write_text(json.dumps(data))
            return {"COLUMNS": "28", "PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}

        spec, result, actions, choices, _ = self.browse(
            ["Published results", "Prepare without starting…", "Published results", "Back"],
            env_extra=opened, action_rc=4)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(actions, [["serve-menu.sh", "--ready", "--selected-spec", spec]])
        warning = "Modified recipe. Published\nresults are for the selected\ncatalog spec only."
        self.assertEqual(result.stdout.count(warning), 2)
        after = " ".join(result.stdout.rsplit(warning, 1)[1].split())
        self.assertIn("Running? not checked here", after)
        self.assertIn("Selected spec only", after)
        self.assertNotIn("running on fixture-remote", after)
        self.assertNotIn("a" * 64, choices)

    def selected_service(self, spec, *, container="a" * 64):
        captured = self.root / "selected-service.json"
        record = json.loads(self.live_inventory()(spec))
        record["services"][0]["ranks"][0]["container_id"] = container
        captured.write_text(json.dumps(record))
        return {**self.reviewed(spec), "PULSAR_CATALOG_OPEN_SPEC": spec,
                "PULSAR_CATALOG_INVENTORY": str(captured)}

    def test_catalog_logs_from_a_service_keep_its_container_and_refresh_on_failure(self):
        spec, result, actions, choices, questions = self.browse(
            ["Advanced operations…", "Service logs", "Back"], action_rc=1, env_extra=self.selected_service)
        self.assertEqual(actions, [["pulsar", "logs", spec]])
        self.assertIn("_PULSAR_LOG_CONTAINERS=" + "a" * 64 + " ", choices)
        self.assertIn("[continue]", choices)
        self.assertEqual(questions, "")
        self.assertEqual(result.returncode, 4, result.stderr)

    def test_catalog_logs_cannot_fall_back_to_the_recipe_for_an_unidentified_service(self):
        _, result, actions, choices, _ = self.browse(
            ["Advanced operations…", "Service logs", "Back"],
            env_extra=lambda spec: self.selected_service(spec, container=None))
        self.assertEqual(actions, [])
        self.assertIn("Refresh service information", result.stderr)
        self.assertIn("[continue]", choices)
        self.assertEqual(result.returncode, 4, result.stderr)

    def test_catalog_keeps_the_selected_service_after_discarding_its_displayed_observations(self):
        def opened(spec):
            # Capture the inventory that verification actually reads, as the stop runner does.
            script = self.root / "shell/scripts/service-check.sh"
            script.write_text('#!/bin/bash\ncp -- "$3" "$VERIFY_SELECTION"\n')
            return {**self.selected_service(spec), "VERIFY_SELECTION": str(self.root / "verify-selection.json")}

        spec, result, actions, choices, _ = self.browse(
            ["Prepare without starting…", "Advanced operations…", "Service logs", "Advanced operations…",
             "Verify running service", "Advanced operations…", "Stop service…", "Back", "Back"],
            action_rc=4, confirms=["no"], env_extra=opened)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(actions, [["serve-menu.sh", "--ready", "--selected-spec", spec], ["pulsar", "logs", spec]])
        self.assertIn("_PULSAR_LOG_CONTAINERS=" + "a" * 64 + " ", choices)
        self.assertEqual(json.loads(self.reviews.read_text())[1], "--reference")
        captured = (self.root / "selected-service.json").read_bytes()
        self.assertEqual((self.root / "verify-selection.json").read_bytes(), captured)
        self.assertEqual((self.root / "shell/stop-selection.json").read_bytes(), captured)
        self.assertIn("Running? not checked here", " ".join(result.stdout.split()))

    def test_a_lost_service_selection_requests_a_refresh_without_offering_another_launch(self):
        def opened(spec):
            selection = self.selected_service(spec)
            selection["PULSAR_CATALOG_INVENTORY"] = str(self.root / "missing.json")
            return selection

        _, result, actions, choices, questions = self.browse(
            ["Advanced operations…", "Stop service…", "Back", "Back"], confirms=["no"], env_extra=opened)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertFalse(self.reviews.exists())
        self.assertIn("Selected service unavailable", result.stdout)
        self.assertNotIn("Stop service…", choices)
        self.assertEqual((actions, questions), ([], ""))

    def test_return_from_a_catalog_operation_requests_a_service_refresh(self):
        def opened(spec_id):
            captured = self.root / "captured-inventory.json"
            captured.write_text(self.live_inventory()(spec_id))
            return {"PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}

        spec, result, actions, _, _ = self.browse(
            ["Verify files…", "Check model files", "fixture-host", "Back"], env_extra=opened)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "check", spec, "--node", "fixture-node", "--json"]])

    def test_cancelled_machine_prompt_keeps_the_callers_service_capture(self):
        def opened(spec_id):
            captured = self.root / "captured-inventory.json"
            captured.write_text(self.live_inventory()(spec_id))
            return {"PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}

        _, cancelled, actions, _, _ = self.browse(
            ["Verify files…", "Check model files", "Back", "Back", "Back"], env_extra=opened)
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertEqual(actions, [])

    def test_open_in_catalog_opens_one_recipe_with_the_captured_inventory(self):
        captured = self.root / "captured-inventory.json"
        def opened(spec_id):
            captured.write_text(self.live_inventory()(spec_id))
            return {"PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}
        _, result, actions, choices, _ = self.run_menu(["Back"], env_extra=opened)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertTrue(choices.startswith("Choose one operation\n"), choices)
        self.assertNotIn("Select a catalog spec", choices)
        self.assertIn("Running? running on fixture-remote", " ".join(result.stdout.split()))
        self.assertTrue(captured.exists())
        self.setUp()
        _, result, _, _, _ = self.run_menu(["<ctrl-c>"], env_extra=opened)
        self.assertEqual(result.returncode, 130, result.stderr)

    def test_refused_preview_says_the_operation_is_not_possible(self):
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["yes"], plan_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual([action for action in actions if "--yes" in action], [])
        outcome = " ".join(result.stdout.split())
        self.assertRegex(outcome, r"✗ Restore is not possible for \S+ now; nothing changed\. exit 1 · the reason is above")

    def test_an_operation_outcome_waits_for_continue_and_keeps_ctrl_c(self):
        observation = {"local_state": "ready", "archive_state": "unknown", "blockers": []}
        _, result, _, choices, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host", "Back", "Back"], check_observation=observation)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✓ Check now finished", result.stdout)
        # The outcome stays on screen until Continue; only then do the frame and menu return.
        blocks = [block.splitlines()[0].strip() for block in choices.strip().split("\n\n")]
        self.assertEqual(blocks, ["Select a catalog spec", "Choose one operation", "Which machine's files should be checked?",
                                  "[continue]", "Choose one operation", "Select a catalog spec"])
        self.setUp()
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host"], check_observation=observation,
            env_extra=lambda spec: {"CONTINUE_RC": "130"})
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertTrue(choices.rstrip().endswith("[continue]"), choices)

    def test_interrupted_storage_keeps_partial_effects_unknown_and_suggests_recheck(self):
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["yes"],
            action_rc=130, plan_rc=0, with_home=True,
            observation={"local_state": "ready", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Interruption requested: Restore", text)
        self.assertIn("not confirmed cleanup or partial effects", text)
        self.assertIn("Retained staging may be recoverable", text)
        self.assertNotIn("Restore finished", text)
        last = choices.rsplit("Choose one operation\n", 1)[1]
        self.assertIn("Check now (suggested)", last)
        self.assertNotIn("Start (suggested)", last)
        self.assertEqual(len(actions), 2)  # preview and requested action only

    def test_interrupted_stop_suggests_live_status_before_any_retry(self):
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Stop", "fixture-host", "Back", "Back"], confirms=["yes"], action_rc=130)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Live status (suggested)", choices.rsplit("Choose one operation\n", 1)[1])
        self.assertIn("Use Live status", " ".join(result.stdout.split()))
        self.assertEqual([action[:2] for action in actions], [["pulsar", "inventory"], ["down.sh", actions[1][1]]])

    # TUI-43: Stop refreshes what runs before asking, and the question names those nodes.
    def test_stop_names_the_selected_node_and_where_a_fresh_inventory_found_it(self):
        spec, result, actions, _, questions = self.run_menu(
            ["#0", "Stop", "fixture-host", "Back", "Back"], confirms=["no"], inventory=self.live_inventory())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
        # Stop runs with --node for the selected machine, so the question names it.
        self.assertEqual(questions, f"Stop and remove the service containers of example/model [{spec[:12]}] on "
                                    "fixture-node (not in saved topology)? Model files, pins and archives are kept. "
                                    "The service inventory saw it running on fixture-remote just now, not on "
                                    "fixture-node (not in saved topology).\n")

    def test_stop_after_a_failed_refresh_does_not_present_the_earlier_inventory_as_current(self):
        captured = self.root / "captured-inventory.json"
        def opened(spec_id):
            captured.write_text(self.live_inventory(age_minutes=5)(spec_id))
            return {"PULSAR_CATALOG_OPEN_SPEC": spec_id, "PULSAR_CATALOG_INVENTORY": str(captured)}
        spec, result, actions, _, questions = self.run_menu(
            ["Stop", "fixture-host", "Back"], confirms=["no"], inventory="", inventory_rc=3, env_extra=opened)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "inventory", "--json"]])
        self.assertIn("✗ Running services could not be checked", " ".join(result.stdout.split()))
        # Only where Stop acts; the five-minute-old placement is not "just now".
        self.assertEqual(questions, f"Stop and remove the service containers of example/model [{spec[:12]}] on "
                                    "fixture-node (not in saved topology)? Model files, pins and archives are "
                                    "kept.\n")

    def test_interruption_arriving_with_zero_exit_does_not_claim_completion(self):
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host", "Back", "Back"], interrupt_parent=True,
            check_observation={"local_state": "ready", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Interruption requested: Check now", text)
        self.assertIn("exit 0 · this menu has not confirmed cleanup", text)
        self.assertNotIn("✓ Check now finished", text)
        self.assertNotIn("the last check did not record an observation", text)
        self.assertIn("rerun before relying on saved observations", text)
        self.assertIn("Check now (suggested)", choices.rsplit("Choose one operation\n", 1)[1])
        self.assertEqual(len(actions), 1)

    def test_restore_previews_the_plan_before_a_specific_confirmation(self):
        spec, result, actions, _, questions = self.run_menu(["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "restore", spec, "--node", "fixture-node", "--plan", "--json"],
                                   ["model-library.sh", "restore", spec, "--node", "fixture-node", "--yes"]])
        # A summary leads; the full preview opens only on request.
        self.assertIn("Copy the snapshot (size not observed) from the archive to fixture-node", result.stdout)
        self.assertNotIn("Restoration preview", result.stdout)
        self.assertRegex(questions, r"Restore \S+ @ \w{8} from the archive to ")
        # TUI-75: the outcome names the command that did the same, with the --yes the menu passed.
        self.assertIn(f"✓ Restore finished for", result.stdout)
        self.assertIn(f"  Same as: ./pulsar model restore {spec[:12]} --node fixture-node --yes\n", result.stdout)

    # TUI-24: the choice says what each snapshot is for; the operation gets its name.
    def test_restore_asks_for_a_required_snapshot_by_what_it_is_for(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Restore", "draft", "fixture-host", "Back", "Back"], confirms=["yes"], with_home=True,
            speculative=True, env_extra=lambda _: {"COLUMNS": "100"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Select a required snapshot\n"
                      "draft — speculative-decoding checkpoint (example/model @ eeeeeeee) · no home recorded\n"
                      "target — served model (example/model @ aaaaaaaa) · home on node-a (not in saved topology)\n\n",
                      choices)
        placement = ["--snapshot", "draft", "--node", "fixture-node"]
        self.assertEqual(actions, [["model-library.sh", "restore", spec, *placement, "--plan", "--json"],
                                   ["model-library.sh", "restore", spec, *placement, "--yes"]])
        self.assertIn("Restore example/model @ eeeeeeee from the archive to ", questions)

    def test_menu_choices_fit_the_terminal_it_draws_on(self):
        # Python runs with its output captured, so the menu passes the width it
        # read from the terminal; an inherited COLUMNS does not decide it.
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Restore", "#1", "fixture-host", "Back", "Back"], confirms=["no"], speculative=True,
            env_extra=lambda _: {"FIXTURE_COLUMNS": "44", "COLUMNS": "120"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Select a required snapshot\ntarget — served model · no home recorded\n"
                      "draft · no home recorded\n\n", choices)
        self.assertEqual(actions, [["model-library.sh", "restore", spec, "--snapshot", "draft", "--node",
                                    "fixture-node", "--plan", "--json"]])

    # TUI-25: the node question says what the operation does with the machine,
    # and each machine what saved records place there.
    def test_node_choices_name_what_saved_records_place_on_each_machine(self):
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], with_home=True, home_node="fixture-node",
            confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Which machine should hold the model files?\nfixture-host — home recorded here\n\n", choices)
        # The operation still receives the stable node_id.
        self.assertEqual(actions[0][-4:], ["--node", "fixture-node", "--plan", "--json"])

    def test_recorded_home_does_not_prevent_a_restore_preview(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], with_home=True,
            observation={"local_state": "changed", "archive_state": "verified", "blockers": ["home files changed"]},
            confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["model-library.sh", "restore", spec, "--node", "fixture-node", "--plan", "--json"]])
        self.assertIn("Restore", questions)
        self.assertIn("Nothing changed.", result.stdout)
        self.assertNotIn("[continue]", choices)

    def test_recorded_home_recovery_still_stops_at_a_blocked_plan(self):
        plan = {"kind": "pulsar-restore-plan", "eligible": False, "blockers": ["existing files must not be replaced"]}
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], with_home=True, plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0][-2:], ["--plan", "--json"])
        self.assertEqual(questions, "")
        self.assertIn("existing files must not be replaced", result.stdout)

    def test_recorded_missing_files_clear_the_previous_mutation_check(self):
        plan = {"kind": "pulsar-preparation-plan", "eligible": True,
                "actions": [{"rank": 0, "node_id": "fixture-node", "action": "home-view"}]}
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Prepare", "fixture-host", "Check now", "fixture-host", "Back", "Back"],
            with_home=True, plan=plan, confirms=["yes"], check_rc=1,
            check_observation={"local_state": "missing", "archive_state": "unknown",
                               "blockers": ["required prepared copy is missing"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[-1], ["model-library.sh", "check", spec, "--node", "fixture-node", "--json"])
        last_options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Prepare (suggested)", last_options)
        self.assertNotIn("Check now (suggested)", last_options)
        self.assertIn("saved an observation with findings", result.stdout)
        self.assertNotIn("Check now failed", result.stdout)

    def test_a_successful_prepare_suggests_start_and_keeps_the_saved_check_visible(self):
        plan = {"kind": "pulsar-preparation-plan", "eligible": True,
                "actions": [{"rank": 0, "node_id": "fixture-node", "action": "home-view"}]}
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Prepare (suggested)", "fixture-host", "Back", "Back"], with_home=True, plan=plan,
            confirms=["yes"], observation={"local_state": "missing", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[-1], ["model-library.sh", "prepare", spec, "--node", "fixture-node", "--yes"])
        last_options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Start (suggested)", last_options)
        text = " ".join(result.stdout.split())
        last_frame = text.rpartition("Settings ")[2]
        self.assertIn("Files prepared in this session (less than a minute ago); saved check:", last_frame)
        self.assertIn("Next Start — prepared on every serving rank just now", last_frame)

    def test_operations_run_under_their_name_without_the_effect(self):
        _, result, _, choices, _ = self.run_menu(["#0", "Live status", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Live status — check every node for it now", choices)
        self.assertIn("→ Live status example/model", " ".join(result.stdout.split()))
        self.assertNotIn("check every node for it now", result.stdout)

    def test_a_successful_restore_moves_on_to_prepare(self):
        def record(spec_id):
            spec = json.loads((self.repo / "releases" / f"{spec_id}.json").read_text())
            return {"RECORD_HOME": spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]}
        spec, result, actions, choices, _ = self.run_menu(
            ["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["yes"], env_extra=record)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[-1], ["model-library.sh", "restore", spec, "--node", "fixture-node", "--yes"])
        last_options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Prepare (suggested)", last_options)
        self.assertNotIn("Check now (suggested)", last_options)
        text = " ".join(result.stdout.split())
        self.assertIn("Next Prepare — restore finished; every required snapshot has a verified home", text)

    def test_a_failed_storage_change_replaces_an_earlier_prepare(self):
        plan = {"kind": "pulsar-preparation-plan", "eligible": True,
                "actions": [{"rank": 0, "node_id": "fixture-node", "action": "home-view"}]}
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Prepare (suggested)", "fixture-host", "Prepare", "fixture-host", "Back", "Back"],
            with_home=True, plan=plan, confirms=["yes", "yes"],
            observation={"local_state": "missing", "archive_state": "unknown", "blockers": []},
            env_extra=lambda spec_id: {"ACTION_RC_SEQUENCE": "0,1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum("--yes" in action for action in actions), 2)
        last_options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Check now (suggested)", last_options)
        self.assertNotIn("Start (suggested)", last_options)
        last_frame = " ".join(result.stdout.split()).rpartition("Settings ")[2]
        self.assertNotIn("prepared in this session", last_frame)
        self.assertIn("Next Check now — the last storage change did not succeed", last_frame)

    def test_recorded_missing_home_guides_restore_after_a_nonzero_check(self):
        spec, result, actions, _, _ = self.run_menu(
            ["#0", "Check now (suggested)", "fixture-host", "Restore (suggested)", "fixture-host", "Back", "Back"],
            confirms=["no"], check_rc=1,
            check_observation={"local_state": "missing", "archive_state": "verified",
                               "blockers": ["no home is registered"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [
            ["model-library.sh", "check", spec, "--node", "fixture-node", "--json"],
            ["model-library.sh", "restore", spec, "--node", "fixture-node", "--plan", "--json"]])

    def test_unrecorded_check_does_not_recommend_start_from_old_readiness(self):
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Check now", "fixture-host", "Back", "Back"], with_home=True, check_rc=1,
            observation={"local_state": "ready", "archive_state": "unknown", "blockers": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        last_options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Check now (suggested)", last_options)
        self.assertNotIn("Start (suggested)", last_options)

    def test_declined_restore_changes_nothing(self):
        _, result, actions, _, _ = self.run_menu(["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([a[-1] for a in actions], ["--json"])
        self.assertIn("Nothing changed.", result.stdout)

    def test_ctrl_c_at_a_confirmation_leaves_the_menu(self):
        _, result, actions, _, questions = self.run_menu(["#0", "Restore", "fixture-host", "Back", "Back"], confirms=["<ctrl-c>"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual([a[-1] for a in actions], ["--json"])
        self.assertIn("Nothing changed.", result.stdout)
        self.assertIn("Restore", questions)

    def check_remove_without_archive(self, confirmation, archive_root):
        plan = {"kind": "pulsar-home-removal-plan", "eligible": True, "blockers": [],
                "home": {"node_id": "fixture-node"}}
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Remove home", "Back", "Back", "Back"],
            with_home=True, plan=plan, archive_root=archive_root, confirms=[confirmation])
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [["model-library.sh", "remove", spec, "--plan", "--json"]]
        if confirmation == "yes":
            expected.append(["model-library.sh", "remove", spec, "--yes"])
        self.assertEqual(actions, expected)
        self.assertIn("Remove the home model files", questions)
        self.assertIn("Recovery requires a usable archive or an available download source.", questions)
        self.assertIn("No archive is required or checked.", " ".join(result.stdout.split()))

    def test_remove_home_without_archive_configuration_still_requires_confirmation(self):
        self.check_remove_without_archive("no", None)

    def test_remove_home_with_archive_disabled_executes_only_after_confirmation(self):
        self.check_remove_without_archive("yes", "")

    def test_blocked_plan_is_shown_without_a_confirmation(self):
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": False, "blockers": ["prepared copy is pinned"],
                         "views": [], "actions": []}, "incomplete_preparations": []}
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies", "Back", "Back", "Back", "Back"], plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([a[-2:] for a in actions], [["--plan", "--json"]])
        self.assertIn("Blocked: prepared copy is pinned.", result.stdout)
        self.assertIn("The plan is blocked; nothing changed.", result.stdout)
        self.assertEqual(questions, "")
        # The reason stays on screen at the blocked plan's own choices; Back
        # returns to the submenu.
        self.assertIn("Blocked plan\t1", (self.root / "choices.log.defaults").read_text().splitlines())
        held = choices.index("Blocked plan\nShow full preview\nBack\n")
        self.assertLess(choices.index("Storage and archive\n"), held)
        self.assertLess(held, choices.rindex("Storage and archive\n"))
        self.assertNotIn("[continue]", choices)

    def container_plan(self, *containers):
        """A blocked purge whose prepared copy is mounted by CONTAINERS (labels as the planner reads them)."""
        details = [{"code": "container-reference", "message": "a container references the prepared copy",
                    "node_id": "fixture-node", "container": container, "mount": "/fixture/hub",
                    "path": "/fixture/hub/snapshot", "fix": "fix"} for container in containers]
        return {"plan": {"kind": "pulsar-purge-plan", "eligible": False, "views": [], "actions": [],
                         "blockers": ["a container references the prepared copy"], "blocker_details": details},
                "incomplete_preparations": []}

    @staticmethod
    def blocked_menu(choices):
        """The options of the first Blocked plan menu, through its Back."""
        lines = choices[choices.index("Blocked plan\n"):].splitlines()
        return lines[1:lines.index("Back") + 1]

    def test_blocked_plan_offers_stop_for_the_catalog_specs_pulsar_container(self):
        from release_spec.tests.test_serving_guard import FIXTURES
        fixture = json.loads((FIXTURES / "spec.json").read_text())
        spec_id, model = fixture["spec_id"], fixture["recipe"]["model"]["model_id"]
        plan = self.container_plan({"id": "c" * 64, "name": "pulsar-fixture", "state": "running", "spec_id": spec_id},
                                   {"id": "d" * 64, "name": "someone-else", "state": "stopped"})
        stop = f"Stop {model} ({spec_id[:12]})"
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies", "Show full preview", stop, "Back", "Back", "Back"],
            plan=plan, confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(spec, spec_id)
        self.assertEqual(self.blocked_menu(choices),
                         ["Show full preview", stop, "Open Live service inventory", "Back"])
        text = " ".join(result.stdout.split())
        self.assertIn(f"Blocked: running Pulsar container pulsar-fixture (spec {spec_id[:12]})", text)
        self.assertIn("Blocked: stopped container someone-else", text)
        # Show full preview pages the whole plan, then the choices return.
        self.assertIn("[page]  | bash -c", choices)
        self.assertIn("Prepared-copy removal preview", result.stdout)
        defaults = (self.root / "choices.log.defaults").read_text().splitlines()
        self.assertEqual([row for row in defaults if row.startswith("Blocked plan\t")], ["Blocked plan\t3"] * 2)
        # Stop asks first, then stops only the catalog spec's service; nothing
        # removes the other container.
        # TUI-43: Stop first refreshes the service inventory (unreadable here, so
        # the question names no nodes), then asks the same question as the inventory menu.
        self.assertEqual(questions, f"Stop and remove the service containers of {model} [{spec_id[:12]}] "
                                    "on its nodes? Model files, pins and archives are kept.\n")
        self.assertEqual([action for action in actions if action[-2:] != ["--plan", "--json"]],
                         [["pulsar", "inventory", "--json"], ["down.sh", spec_id]])
        self.assertNotIn("someone-else", json.dumps(actions))

    def test_blocked_plan_never_offers_to_remove_a_container_pulsar_did_not_start(self):
        plan = self.container_plan({"id": "d" * 64, "name": "someone-else", "state": "running"},
                                   {"id": "e" * 64, "name": "other-spec", "state": "running", "spec_id": "ef" * 32})
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies", "Open Live service inventory", "Back",
             "Back", "Back", "Back"], plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A spec outside the catalog has no Stop; only the inventory opens.
        options = self.blocked_menu(choices)
        self.assertEqual((len(options), options[0], options[-1]), (3, "Show full preview", "Back"))
        self.assertIn("Blocked: running container someone-else on fixture-node (not in saved topology) mounts "
                      "/fixture/hub, which contains these files", " ".join(result.stdout.split()))
        self.assertEqual(questions, "")
        self.assertEqual([action[:3] for action in actions if action[-2:] != ["--plan", "--json"]],
                         [["pulsar", "inventory", "menu"]])

    def test_blocked_plan_names_the_inventory_choice(self):
        # Its spec and model fields are empty; splitting on every tab keeps
        # the label in place (IFS=$'\t' read would merge them).
        plan = self.container_plan({"id": "d" * 64, "name": "other-spec", "state": "running", "spec_id": "ef" * 32})
        _, result, _, choices, _ = self.run_menu(
            ["#0", "Storage and archive…", "Purge prepared copies", "Back", "Back", "Back", "Back"], plan=plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.blocked_menu(choices), ["Show full preview", "Open Live service inventory", "Back"])

    def test_a_plan_the_summary_cannot_read_is_shown_whole(self):
        plan = {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [], "views": [],
                         "actions": [{"rank": 0, "node_id": "fixture-node", "action": "remove-copy",
                                      "retained_bindings": 0}]}, "incomplete_preparations": []}
        answers = ["#0", "Storage and archive…", "Purge prepared copies", "Back", "Back", "Back"]
        _, result, _, _, questions = self.run_menu(answers, plan=plan, confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Delete 1 prepared copy on fixture-node", result.stdout)
        self.assertNotIn("Prepared-copy removal preview", result.stdout)
        self.assertIn("Purge", questions)
        # The summary cannot count these incomplete preparations; the whole
        # rendered plan stands in for it, and nothing is asked or run.
        self.setUp()
        plan["incomplete_preparations"] = 5
        _, result, actions, _, questions = self.run_menu(answers, plan=plan, confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Prepared-copy removal preview", result.stdout)
        self.assertNotIn("Delete 1 prepared copy", result.stdout)
        self.assertEqual(questions, "")
        self.assertEqual([action[-2:] for action in actions], [["--plan", "--json"]])

    def test_escape_steps_back_one_level(self):
        _, result, actions, choices, _ = self.run_menu(["#0", "Check now (suggested)", "<esc>", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(choices.count("Choose one operation\n"), 2)

    def test_finishing_a_submenu_action_returns_to_the_suggested_operation(self):
        checks = (("Launch options…", "Check launch prerequisites"),
                  ("Storage and archive…", "Full file audit (slow; hashes every file)"))
        for index, (group, action) in enumerate(checks):
            with self.subTest(group=group):
                if index:
                    self.setUp()
                _, result, actions, choices, questions = self.run_menu(
                    ["#0", group, action, "fixture-host", "Back", "Back"], with_home=True,
                    env_extra=lambda _: {"PULSAR_MENU_PARENT": "Home › Running services › Detailed inventory"})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(actions), 1)
                self.assertEqual(questions, "")
                options = choices.rsplit("Choose one operation\n", 1)[1].split("\n\n", 1)[0].splitlines()
                selected = int(self.cursor("Choose one operation")[-1])
                self.assertIn("Check now (suggested)", options[selected])

    def test_cancel_restores_the_operation_that_opened_the_machine_question(self):
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Published results", "Check now (suggested)", "<esc>",
             "Storage and archive…", "Move home", "<esc>", "Back", "Back", "Back"],
            with_home=True, env_extra=lambda _: {"PULSAR_MENU_PARENT": "Home › Running services › Detailed inventory"})
        self.assertEqual(result.returncode, 0, result.stderr)
        # Check now is first. Do not return to Published results after the machine question.
        self.assertEqual(self.cursor("Choose one operation")[2], "0")
        self.assertEqual(self.cursor("Storage and archive"), ["", "1"])
        self.assertEqual((actions, questions), ([], ""))

    def test_escape_from_a_storage_action_returns_to_its_submenu(self):
        _, result, actions, choices, _ = self.run_menu(
            ["#0", "Storage and archive…", "Move home", "<esc>", "Back", "Back", "Back"], with_home=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(choices.count("Storage and archive\n"), 2)

    def test_ctrl_c_from_a_submenu_action_exits_without_mutation(self):
        _, result, actions, _, _ = self.run_menu(
            ["#0", "Storage and archive…", "Move home", "<ctrl-c>"], with_home=True)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(actions, [])

    def test_ctrl_c_at_a_prompt_leaves_the_menu(self):
        _, result, actions, _, _ = self.run_menu(["#0", "<ctrl-c>"])
        self.assertEqual(result.returncode, 130)
        self.assertEqual(actions, [])

    def test_operations_follow_saved_state_and_explain_what_is_hidden(self):
        _, result, _, choices, _ = self.run_menu(["#0", "Back", "Back"], archive_root=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        block = choices.split("Choose one operation\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual([label.split(" — ")[0] for label in block],
                         ["Check now (suggested)", "Download", "Start", "Live status", "Verify running service", "Service logs", "Stop",
                          "Launch options…", "Storage and archive…", "Show details", "Published results",
                          "Compare catalog specs", "Back"])
        shown = " ".join(result.stdout.split())
        self.assertIn("Next Check now — no saved check", shown)
        self.assertIn("Not shown Restore, Verify archive (no archive location is configured). Set one in "
                      "Cluster… → Settings… on the home menu.", shown)
        self.assertIn("Not shown Prepare, Move home, Create archive, Remove home (no home is recorded). "
                      "Download records a home.", shown)
        self.assertNotIn("Check now refreshes", shown)

    # TUI-41: Service logs is read-only, so it opens in the pager with nothing to confirm.
    def test_service_logs_reads_every_rank_without_a_question(self):
        spec, result, actions, choices, questions = self.run_menu(["#0", "Service logs", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "logs", spec]])
        self.assertRegex(choices, rf"\[page\] Reading service logs… \| \S+/pulsar logs {spec}\n")
        self.assertEqual(questions, "")
        self.assertNotIn("Which machine", choices)
        self.assertNotIn("[continue]", choices)
        # A failed read stays on screen until Continue.
        self.setUp()
        _, result, _, choices, _ = self.run_menu(["#0", "Service logs", "Back", "Back"], action_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[continue]", choices)
        self.assertEqual(choices.count("Choose one operation"), 2)

    def test_a_short_terminal_keeps_only_the_first_frame_line_and_next(self):
        for rows, full in (("24", False), ("60", True)):
            with self.subTest(rows=rows):
                self.setUp()
                _, result, _, _, _ = self.run_menu(["#0", "Back", "Back"], archive_root=None,
                                                   env_extra=lambda spec_id: {"FIXTURE_ROWS": rows})
                self.assertEqual(result.returncode, 0, result.stderr)
                shown = " ".join(result.stdout.split())
                self.assertIn("example/model [", shown)
                self.assertIn("Next Check now — no saved check", shown)
                # The hint names the choice that establishes the files.
                self.assertEqual("Files not checked yet; choose Check now (read-only)" in shown, full)
                self.assertEqual("Not shown " in shown, full)

    def test_guarded_spec_menu_leaves_out_start_and_explains_why(self):
        _, result, actions, choices, _ = self.run_menu(["#0", "Back", "Back"], archive_root=None, guarded=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        block = choices.split("Choose one operation\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual([label.split(" — ")[0] for label in block],
                         ["Check now (suggested)", "Download", "Live status", "Verify running service", "Service logs", "Stop",
                          "Launch options…", "Storage and archive…", "Show details", "Published results",
                          "Compare catalog specs", "Back"])
        shown = " ".join(result.stdout.split())
        self.assertIn("Not shown Start (ordinary start cannot enforce the spec's serving guard).", shown)


if __name__ == "__main__": unittest.main()
