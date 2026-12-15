"""Recovery boundaries on local synthetic stages, without network or real model data."""
from copy import deepcopy
import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from model_library import acquisition, node, source
from model_library.integrity import StorageError, directory
from tests.test_source_acquisition import upstream


class Recovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw, self.data = upstream()
        self.inventory = source.normalize_inventory(raw, raw["id"], raw["sha"])
        self.scope = dict(node_id="node-1", home_root=str(self.root), view_root=str(self.root / "views"))
        stage = node.run(dict(self.scope, operation="begin-source", source=self.inventory))
        self.key = stage["acquisition_id"]
        self.stage = Path(stage["stage"])
        self.target = Path(stage["path"])
        self.record = self.root / ".pulsar-acquisitions" / (self.key + ".json")
        for name, data in self.data.items():
            (self.target / name).write_bytes(data)
        self.request = dict(self.scope, operation="acquisition-transfer", acquisition_id=self.key,
                            source=self.inventory, action="recover", reserve="0", plan=True)

    def call(self, **kwargs):
        return node.run({**self.request, **kwargs})

    def apply(self, plan, **kwargs):
        return self.call(plan=False, confirmed=True, review_token=plan["review_token"],
                         action=plan["action"], **kwargs)

    def test_preview_is_read_only_and_exact(self):
        before = self.record.read_bytes()
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        plan = self.call()
        self.assertEqual((plan["verified_files"], plan["download_bytes"]), (2, 0))
        with patch("model_library.acquisition.shutil.disk_usage", return_value=type("Disk", (), dict(total=50, free=20))):
            self.assertEqual(self.call(), plan | {"available_bytes": 20})
        self.assertEqual(self.record.read_bytes(), before)
        self.assertFalse((self.root / "views").exists())
        for field, value in (("model_id", "other/model"), ("snapshot_revision", "c" * 40)):
            with self.assertRaisesRegex(StorageError, "inventory differs"):
                self.call(source={**self.inventory, field: value})
        changed = deepcopy(self.inventory)
        changed["files"][0]["git_oid"] = "d" * 40
        with self.assertRaisesRegex(StorageError, "inventory differs"):
            self.call(source=changed)
        with self.assertRaisesRegex(StorageError, "node"):
            self.call(node_id="another")

    def test_retained_spec_is_required_even_when_git_matches(self):
        from release_spec import build_snapshot_manifest
        manifest = source.verify_download(self.target, self.inventory)
        files = deepcopy(manifest["files"])
        files[0]["sha256"] = "c" * 64
        different = build_snapshot_manifest(model_id=manifest["model_id"],
                                            snapshot_revision=manifest["snapshot_revision"], files=files)
        stage = node.run(dict(self.scope, operation="begin-source", source=self.inventory, manifest=different))
        for name, data in self.data.items():
            (Path(stage["path"]) / name).write_bytes(data)
        plan = self.call(acquisition_id=stage["acquisition_id"])
        self.assertEqual((plan["invalid_files"], plan["verified_files"]), (1, 1))

    def test_missing_tampered_or_public_record_cannot_authorize_discard(self):
        plan = self.call(action="discard")
        original = self.record.read_bytes()
        tampered = json.loads(original)
        tampered["record"]["phase"] = "verifying"
        for change in (lambda: self.record.chmod(0o644),
                       lambda: self.record.write_text(json.dumps(tampered)), self.record.unlink):
            change()
            self.assertIsNone(acquisition.summary(self.stage, "node-1"))
            with self.assertRaises(StorageError):
                self.apply(plan)
            self.assertTrue(self.target.exists())
            self.record.write_bytes(original)
            self.record.chmod(0o600)

    def test_replaced_or_relocated_stage_or_snapshot_is_refused(self):
        for path in (self.stage, self.target):
            original = path.rename(path.with_name("replaced"))
            path.mkdir(mode=0o700)
            with self.assertRaises(StorageError):
                self.call()
            self.assertIsNone(acquisition.summary(self.stage, "node-1"))
            path.rmdir()
            original.rename(path)
        with self.assertRaises(StorageError):
            self.call(acquisition_id="../" + self.key)

    def test_unexpected_paths_links_and_mounts_are_protected(self):
        plan = self.call(action="discard")
        other = self.root / "other"
        other.write_text("private")
        extra = self.target / "unexpected"
        extra.write_text("unrelated")
        with self.assertRaisesRegex(StorageError, "unexpected"):
            self.apply(plan)
        self.assertEqual(extra.read_text(), "unrelated")
        extra.unlink()
        name = self.target / "weights.bin"
        name.unlink()
        for link in (name.symlink_to, name.hardlink_to):
            link(other)
            with self.assertRaisesRegex(StorageError, "linked"):
                self.call(action="discard")
            name.unlink()
        with patch("model_library.local.Path.read_text",
                   return_value=f"1 0 0:1 / {self.target} rw - ext4 none rw"):
            with self.assertRaisesRegex(StorageError, "mounted"):
                acquisition.tree(self.stage, json.loads(self.record.read_bytes())["record"])
        self.assertEqual(other.read_text(), "private")

    def test_low_capacity_and_active_writer_block_recovery(self):
        weight = self.target / "weights.bin"
        weight.write_bytes(b"wrong")
        with patch("model_library.acquisition.shutil.disk_usage", return_value=type("Disk", (), dict(total=50, free=20))):
            plan = self.call(reserve="10")
            self.assertIn("insufficient space", plan["blockers"][0])
            with self.assertRaisesRegex(StorageError, "insufficient space"):
                self.apply(plan, reserve="10")
        with weight.open("ab"):
            with self.assertRaisesRegex(StorageError, "active writer"):
                self.call()
            with self.assertRaisesRegex(StorageError, "active writer"):
                self.call(action="discard")
        self.assertEqual(weight.read_bytes(), b"wrong")

    def test_parallel_review_or_retry_cannot_enter_locked_stage(self):
        plan = self.call()
        with directory(self.stage) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for action in ("discard", "recover"):
                with self.assertRaisesRegex(StorageError, "active writer"):
                    self.call(action=action)
            with self.assertRaisesRegex(StorageError, "active writer"):
                self.apply(plan)
        self.assertEqual(self.call()["review_token"], plan["review_token"])

    def test_discard_is_bound_to_scratch_and_confirmation(self):
        plan = self.call(action="discard", source=None)
        with self.assertRaisesRegex(StorageError, "confirmation"):
            self.call(action="discard", source=None, plan=False, review_token=plan["review_token"])
        scratch = self.target / ".cache/huggingface/download/weights.incomplete"
        scratch.parent.mkdir(parents=True)
        scratch.write_bytes(b"partial")
        with self.assertRaisesRegex(StorageError, "review changed"):
            self.apply(plan)
        with patch.object(acquisition, "run_downloader", side_effect=AssertionError):
            self.apply(self.call(action="discard", source=None), source=None)
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.record.exists())

    def test_old_generation_cannot_publish_and_failed_publication_can_resume(self):
        ready = self.apply(self.call())
        publish = dict(self.scope, operation="acquisition-publish", acquisition_id=self.key, **ready)
        with self.assertRaisesRegex(StorageError, "changed"):
            node.run({**publish, "generation": "b" * 32})
        with patch("model_library.local.rename_no_replace", side_effect=StorageError("interrupted")):
            with self.assertRaisesRegex(StorageError, "interrupted"):
                node.run(publish)
        self.assertTrue((self.stage / "manifest.json").exists())
        with patch.object(acquisition, "run_downloader", side_effect=AssertionError):
            again = self.apply(self.call())
            self.assertEqual(ready["manifest"], again["manifest"])
            with self.assertRaisesRegex(StorageError, "changed"):
                node.run(publish)
            home = node.run({**publish, **again})["home"]
        self.assertTrue(Path(home["path"]).exists())
        self.assertFalse(self.record.exists())

    def test_unobservable_or_mounted_stage_cannot_be_selected(self):
        info = acquisition.summary(self.stage, "node-1")
        item = dict(kind="incomplete", path=str(self.stage), acquisition=info, container_references=[])
        member = dict(node_id="node-1", status="observed", records="observed", scopes=[], unidentified=[item])
        document = dict(nodes=[member], snapshots=[])
        self.assertEqual(acquisition.select(document, "node-1", self.key, "recover"), str(self.root))
        for references in (None, [{"id": "another"}]):
            item["container_references"] = references
            for action in ("recover", "discard"):
                with self.assertRaisesRegex(StorageError, "container"):
                    acquisition.select(document, "node-1", self.key, action)

    def test_file_arguments_cannot_expand_to_other_objects(self):
        for name in ("*.bin", "-unsafe", "weights[0]", "conf?g"):
            changed = deepcopy(self.inventory)
            changed["files"][0]["path"] = name
            changed["files"].sort(key=lambda row: row["path"])
            stage = node.run(dict(self.scope, operation="begin-source", source=changed))
            plan = self.call(acquisition_id=stage["acquisition_id"], source=changed)
            self.assertIn("literally", plan["blockers"][0])

    def test_cleanup_credits_only_allocated_replacements_and_rechecks_actual_space(self):
        weight = self.target / "weights.bin"
        weight.write_bytes(b"bad")
        scratch = self.stage / ".download-cache/tmp/chunk"
        scratch.parent.mkdir(parents=True)
        scratch.write_bytes(b"x" * 20)
        sparse = self.target / ".cache/huggingface/partial"
        sparse.parent.mkdir(parents=True)
        with sparse.open("wb") as handle:
            handle.truncate(1024 * 1024)
        expected = sum(min(p.stat().st_size, p.stat().st_blocks * 512) for p in (weight, scratch, sparse))
        disk = type("Disk", (), dict(total=100, free=10))
        with patch("model_library.acquisition.shutil.disk_usage", return_value=disk), \
                patch.object(acquisition, "run_downloader", side_effect=AssertionError):
            plan = self.call(reserve="10")
            self.assertEqual(plan["reclaimable_bytes"], expected)
            self.assertEqual(plan["blockers"], [])
            with self.assertRaisesRegex(StorageError, "after cleanup"):
                self.apply(plan, reserve="10")
            self.assertEqual((self.target / "config.json").read_bytes(), self.data["config.json"])
            self.assertIn("insufficient", self.call(reserve="10")["blockers"][0])

    def test_interrupted_discard_can_only_continue_discard_after_fresh_review(self):
        plan = self.call(action="discard")
        original = acquisition.remove_entries
        foreign = self.root / "foreign"
        foreign.mkdir()

        def interrupt(stage, entries, selected):
            original(stage, entries, set(selected) - {".", "snapshots"})
            raise StorageError("lost reply")
        with patch.object(acquisition, "remove_entries", side_effect=interrupt):
            with self.assertRaisesRegex(StorageError, "lost reply"):
                self.apply(plan)
        self.assertFalse(self.target.exists())
        self.assertEqual(acquisition.summary(self.stage, "node-1")["phase"], "discarding")
        with self.assertRaisesRegex(StorageError, "review changed"):
            self.apply(plan)
        self.assertIn("discard already started", self.call()["blockers"][0])
        foreign.rename(self.target)
        self.assertIsNone(acquisition.summary(self.stage, "node-1"))
        self.target.rename(foreign)
        self.apply(self.call(action="discard"))
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.record.exists())

    def test_departed_node_only_blocks_relevant_unresolved_home(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        info = acquisition.summary(self.stage, "node-1")
        item = dict(kind="incomplete", path=str(self.stage), acquisition=info, container_references=[])
        live = dict(node_id="node-1", status="observed", records="observed", scopes=[], unidentified=[item])
        departed = dict(node_id="former", status="unknown", error=OUTSIDE_MEMBERSHIP, unidentified=[])
        saved = dict(node_id="former", kind="prepared", state="unknown", hub_path=str(self.root / "other"))
        row = dict(model_id="other/model", model_commit="d" * 40, locations=[saved])
        doc = dict(nodes=[live, departed], snapshots=[row])
        for kind in ("prepared", "home"):
            saved["kind"] = kind
            self.assertEqual(acquisition.select(doc, "node-1", self.key, "recover"), str(self.root))
        row.update(model_id=info["model_id"], model_commit=info["snapshot_revision"])
        with self.assertRaisesRegex(StorageError, "home"):
            acquisition.select(doc, "node-1", self.key, "recover")
        doc["snapshots"] = []
        departed["error"] = "unreachable"
        with self.assertRaisesRegex(StorageError, "managed homes"):
            acquisition.select(doc, "node-1", self.key, "recover")
