"""Recovery boundaries on local synthetic stages, without network or real model data."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from model_library import acquisition, file_inventory, node, source
from model_library.integrity import StorageError, directory
from model_library.state import Store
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

    def files(self, containers=(), **kwargs):
        files = node.run(dict(self.scope, operation="inventory-files", **kwargs))
        saved = dict(homes=[], views=[], manifests={}, specs={}, archives={}, issues=[])
        return file_inventory.combine(saved, [dict(node_id="node-1", hostname="node-1",
                                                  files=files, containers=containers)])

    def select(self, document, action="discard"):
        return acquisition.select(document, "node-1", self.key, action)

    def interrupt_discard(self):
        plan = self.call(action="discard")
        remove = acquisition.remove_entries

        def interrupt(stage, entries, selected):
            remove(stage, entries, selected)
            if not stage.exists():
                raise StorageError("interrupted after stage removal")

        with patch.object(acquisition, "remove_entries", side_effect=interrupt):
            with self.assertRaisesRegex(StorageError, "interrupted after stage removal"):
                self.apply(plan)
        self.assertFalse(self.stage.exists())
        self.assertEqual(json.loads(self.record.read_bytes())["record"]["phase"], "discarding")
        return plan

    def test_interruption_before_or_after_saving_discard_intent(self):
        plan = self.call(action="discard")
        before = self.record.read_bytes()
        with patch.object(acquisition, "save", side_effect=StorageError("before save")):
            with self.assertRaisesRegex(StorageError, "before save"):
                self.apply(plan)
        self.assertEqual(self.record.read_bytes(), before)
        self.assertEqual(self.call()["blockers"], [])
        with patch.object(acquisition, "remove_entries", side_effect=StorageError("before deletion")):
            with self.assertRaisesRegex(StorageError, "before deletion"):
                self.apply(plan)
        self.assertEqual(acquisition.summary(self.stage, "node-1")["phase"], "discarding")
        self.assertIn("discard already started", self.call()["blockers"][0])
        with self.assertRaises(StorageError):
            self.apply(self.call())
        with self.assertRaises(StorageError):
            self.apply(plan)
        for name, data in self.data.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        self.apply(self.call(action="discard"))
        self.assertFalse(self.record.exists())
        self.assertFalse(self.stage.exists())

    def test_review_and_finish_only_the_remaining_record(self):
        old = self.interrupt_discard()
        before = self.record.read_bytes()
        document = self.files()
        item, = document["nodes"][0]["unidentified"]
        self.assertEqual((item["kind"], item["path"]), ("incomplete", str(self.stage)))
        info = dict(acquisition_id=self.key, model_id=self.inventory["model_id"],
                    snapshot_revision=self.inventory["snapshot_revision"], phase="discarding",
                    cleanup_scope="record_only", stage_state="absent")
        self.assertEqual(item["acquisition"], info)
        self.assertEqual(self.select(document), str(self.root))
        with self.assertRaises(StorageError):
            self.select(document, "recover")
        with self.assertRaises(StorageError):
            self.call()
        with self.assertRaises(StorageError):
            self.apply(old)

        sibling = node.run(dict(self.scope, operation="begin-source", source=self.inventory))
        other_record = self.record.with_name(sibling["acquisition_id"] + ".json")
        other_data = other_record.read_bytes()
        with patch.object(acquisition, "remove_entries", side_effect=AssertionError), \
                patch.object(acquisition, "run_downloader", side_effect=AssertionError):
            plan = self.call(action="discard", source=None)
            expected = dict(kind="pulsar-acquisition-record-cleanup-plan", action="discard", selected_node="node-1",
                            acquisition_id=self.key, cleanup_scope="record_only", stage_state="absent",
                            total_files=len(self.data), missing_files=len(self.data),
                            total_bytes=sum(map(len, self.data.values())), verified_files=0, invalid_files=0,
                            verified_bytes=0, download_bytes=0, reclaimable_bytes=0, blockers=[])
            self.assertEqual({key: plan[key] for key in expected}, expected)
            self.assertNotEqual(plan["review_token"], old["review_token"])
            self.assertEqual(self.record.read_bytes(), before)
            self.assertFalse(self.stage.exists())
            receipt = self.apply(plan, source=None)
        self.assertEqual(receipt["kind"], "pulsar-acquisition-discarded")
        for key in ("acquisition_id", "cleanup_scope", "stage_state", "selected_node", "model_id", "snapshot_revision"):
            self.assertEqual(receipt[key], plan[key])
        self.assertFalse(self.record.exists())
        self.assertFalse(self.stage.exists())
        self.assertEqual(other_record.read_bytes(), other_data)
        self.assertTrue(Path(sibling["path"]).is_dir())
        remaining, = self.files()["nodes"][0]["unidentified"]
        self.assertEqual(remaining["acquisition"]["acquisition_id"], sibling["acquisition_id"])
        self.assertNotIn("cleanup_scope", remaining["acquisition"])

    def test_failed_record_unlink_and_lost_success_receipt(self):
        plan = self.call(action="discard")
        unlink = os.unlink

        def fail_record(name, **kwargs):
            if name == self.record.name:
                raise PermissionError("record unlink denied")
            unlink(name, **kwargs)

        with patch("os.unlink", side_effect=fail_record) as attempted:
            with self.assertRaises(StorageError):
                self.apply(plan)
        self.assertIn(self.record.name, [call.args[0] for call in attempted.call_args_list])
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.select(self.files()), str(self.root))
        with self.assertRaises(StorageError):
            self.apply(plan)
        fresh = self.call(action="discard")
        self.apply(fresh)  # Simulate a controller losing the response.
        self.assertFalse(self.record.exists())
        self.assertEqual(self.files()["nodes"][0]["unidentified"], [])
        with self.assertRaises(StorageError):
            self.apply(fresh)
        with self.assertRaises(StorageError):
            self.call(action="discard")

    def test_record_cleanup_requires_its_own_token_and_explicit_confirmation(self):
        recover = self.call()
        discard = self.interrupt_discard()
        plan = self.call(action="discard")
        before = self.record.read_bytes()
        for request in (dict(confirmed=True), dict(review_token=plan["review_token"]),
                        dict(confirmed=True, review_token=recover["review_token"]),
                        dict(confirmed=True, review_token=discard["review_token"])):
            with self.subTest(request=request), self.assertRaises(StorageError):
                self.call(action="discard", plan=False, **request)
        for action in ("recover", "fresh"):
            with self.subTest(action=action), self.assertRaises(StorageError):
                self.call(action=action, plan=False, confirmed=True, review_token=plan["review_token"])
        self.assertEqual(self.record.read_bytes(), before)

    def assert_record_protected(self):
        before = self.record.read_bytes()
        with self.assertRaises(StorageError):
            self.select(self.files())
        with self.assertRaises(StorageError):
            self.call(action="discard")
        self.assertEqual(self.record.read_bytes(), before)

    def test_invalid_or_misdirected_records_cannot_authorize_cleanup(self):
        self.interrupt_discard()
        original = json.loads(self.record.read_bytes())
        self.record.write_text(json.dumps({**original, "digest": "f" * 64}))
        self.assert_record_protected()
        for change in (dict(schema_version=True), dict(node_id="another"), dict(acquisition_id="b" * 32),
                       dict(stage=str(self.root / "elsewhere")), dict(stage=str(self.stage.parent / ".." / "other")),
                       dict(stage_identity=[True, 2]), dict(snapshot_identity=[]), dict(generation=None), {}):
            with self.subTest(change=change):
                record = {**original["record"], **change}
                if not change:
                    del record["source"]
                self.record.write_text(json.dumps(dict(record=record, digest=acquisition.digest(record))))
                self.assert_record_protected()

    def test_linked_or_nonprivate_records_cannot_authorize_cleanup(self):
        self.interrupt_discard()
        for path, mode in ((self.record, 0o644), (self.record.parent, 0o755)):
            private = path.stat().st_mode & 0o777
            path.chmod(mode)
            self.assert_record_protected()
            path.chmod(private)

        real_stat = os.stat

        def other_owner(name, *args, **kwargs):
            info = real_stat(name, *args, **kwargs)
            if name == self.record.name:
                return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
            return info

        with patch("os.stat", side_effect=other_owner):
            self.assert_record_protected()
        other = self.record.rename(self.root / "other")
        for link in (self.record.hardlink_to, self.record.symlink_to):
            link(other)
            self.assert_record_protected()
            self.record.unlink()

    def test_missing_stage_without_discard_intent_is_reported_and_preserved(self):
        record = json.loads(self.record.read_bytes())["record"]
        manifest = source.verify_download(self.target, self.inventory)
        self.stage.rename(self.root / "moved")
        for phase in ("created", "downloading", "verifying", "publishing"):
            with self.subTest(phase=phase):
                acquisition.save(self.record, record, phase,
                                 manifest_id=manifest["manifest_id"] if phase == "publishing" else None)
                item, = self.files()["nodes"][0]["unidentified"]
                self.assertEqual((item["kind"], item["path"]), ("home", str(self.stage)))
                self.assertIn(phase, item["reason"])
                self.assertIn("absent", item["reason"])
                self.assertNotIn("acquisition", item)
                self.assert_record_protected()
                with self.assertRaises(StorageError):
                    self.call()

    def test_unknown_stage_or_unavailable_namespace_cannot_prove_absence(self):
        self.interrupt_discard()
        plan = self.call(action="discard")
        real_stat = os.stat

        def denied(name, *args, **kwargs):
            if name == self.stage.name:
                raise PermissionError("cannot inspect stage")
            return real_stat(name, *args, **kwargs)

        with patch("os.stat", side_effect=denied):
            item, = self.files()["nodes"][0]["unidentified"]
            self.assertIn("unknown", item["reason"])
            self.assertNotIn("acquisition", item)
            self.assert_record_protected()
            with self.assertRaises(StorageError):
                self.apply(plan)
        self.stage.parent.rename(self.root / "unavailable")
        self.assert_record_protected()
        with self.assertRaises(StorageError):
            self.apply(plan)

    def test_changed_storage_device_is_not_an_absent_stage(self):
        self.interrupt_discard()
        record = json.loads(self.record.read_bytes())["record"]
        record["stage_identity"][0] += 1
        acquisition.save(self.record, record, "discarding")
        item, = self.files()["nodes"][0]["unidentified"]
        self.assertNotIn("acquisition", item)
        self.assertIn("unknown", item["reason"])
        self.assert_record_protected()

    def test_replacement_after_review_protects_record_and_foreign_data(self):
        foreign = self.root / "foreign"
        foreign.mkdir()
        self.interrupt_discard()
        plan = self.call(action="discard")
        payload = foreign / "payload"
        payload.write_bytes(b"preserve")
        self.stage.symlink_to(foreign)
        self.assert_record_protected()
        with self.assertRaises(StorageError):
            self.apply(plan)
        self.stage.unlink()
        foreign.rename(self.stage)
        self.assert_record_protected()
        with self.assertRaises(StorageError):
            self.apply(plan)
        self.assertEqual((self.stage / "payload").read_bytes(), b"preserve")

    def test_ambiguous_or_incomplete_home_inventory_refuses_record_cleanup(self):
        self.interrupt_discard()
        other = self.root / "another"
        stage, path = acquisition.paths(other, self.key)
        stage.parent.mkdir(parents=True)
        path.parent.mkdir(mode=0o700)
        record = json.loads(self.record.read_bytes())["record"]
        acquisition.save(path, {**record, "stage": str(stage)}, "discarding", new=True)
        document = self.files(home_roots=[str(other)])
        self.assertEqual(len(document["nodes"][0]["unidentified"]), 2)
        with self.assertRaises(StorageError):
            self.select(document)
        document = self.files()
        scope, = [s for s in document["nodes"][0]["scopes"] if s["kind"] == "home"]
        for status in ("partial", "unknown"):
            scope["status"] = status
            with self.subTest(status=status), self.assertRaises(StorageError):
                self.select(document)
        self.assertTrue(path.is_file())
        self.assertTrue(self.record.is_file())

        # An invalid record and a failed scan must not hide an ambiguous ID.
        path.write_text("{}")
        with self.assertRaises(StorageError):
            self.select(self.files(home_roots=[str(other)]))
        vanished = "c" * 64
        (stage.parent / vanished).mkdir()
        real_stat = os.stat

        def missing(name, *args, **kwargs):
            if name == vanished:
                raise FileNotFoundError("child disappeared")
            return real_stat(name, *args, **kwargs)

        with patch("os.stat", side_effect=missing):
            document = self.files(home_roots=[str(other)])
        scope, = [s for s in document["nodes"][0]["scopes"] if s["path"] == str(stage.parent)]
        self.assertEqual(scope["status"], "unknown")
        with self.assertRaises(StorageError):
            self.select(document)
        self.assertTrue(self.record.is_file())

    def test_original_discard_excludes_cleanup_until_it_releases_the_lock(self):
        plan = self.call(action="discard")
        remove = acquisition.remove_entries
        attempts = []

        def compete(stage, entries, selected):
            remove(stage, entries, selected)
            if not stage.exists():
                with self.assertRaisesRegex(StorageError, "cleanup already active"):
                    self.call(action="discard")
                attempts.append(self.record.is_file())

        with patch.object(acquisition, "remove_entries", side_effect=compete):
            self.apply(plan)
        self.assertEqual(attempts, [True])
        self.assertFalse(self.record.exists())

    def test_two_controllers_cannot_both_finish_the_same_record(self):
        self.interrupt_discard()
        plan = self.call(action="discard")
        with directory(self.record.parent) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(StorageError):
                self.apply(plan)
        self.assertTrue(self.record.exists())
        ready = Barrier(2)

        def finish():
            ready.wait(timeout=5)
            try:
                return self.apply(plan)["kind"]
            except StorageError:
                return "refused"

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(finish) for _ in range(2)]
            self.assertCountEqual([attempt.result() for attempt in attempts],
                                  ["pulsar-acquisition-discarded", "refused"])
        self.assertFalse(self.record.exists())

    def test_record_review_expires_on_replacement_generation_or_content_change(self):
        self.interrupt_discard()
        for change in ("replacement", "generation", "content"):
            with self.subTest(change=change):
                plan = self.call(action="discard")
                record = json.loads(self.record.read_bytes())["record"]
                if change == "replacement":
                    original = self.record.rename(self.root / "original")
                    self.record.write_bytes(original.read_bytes())
                    self.record.chmod(0o600)
                else:
                    if change == "generation":
                        record["generation"] = "f" * 32
                    else:
                        record["source"]["model_id"] = "another/model"
                    self.record.write_text(json.dumps(dict(record=record, digest=acquisition.digest(record))))
                before = self.record.read_bytes()
                self.assertNotEqual(self.call(action="discard")["review_token"], plan["review_token"])
                with self.assertRaises(StorageError):
                    self.apply(plan)
                self.assertEqual(self.record.read_bytes(), before)

    def test_record_cleanup_excludes_container_managed_location_and_preparation(self):
        self.interrupt_discard()
        plan = self.call(action="discard")
        for containers in (None, [dict(mounts=[str(self.stage.parent)])], [dict(mounts=[str(self.record)])]):
            with self.subTest(containers=containers), self.assertRaises(StorageError):
                self.select(self.files(containers))
        document = self.files()
        location = dict(node_id="node-1", kind="prepared", state="missing")
        document["snapshots"].append(dict(model_id="other/model", model_commit="c" * 40, locations=[location]))
        for path in (self.target, self.record.parent):
            location["hub_path"] = str(path)
            with self.subTest(path=path), self.assertRaises(StorageError):
                self.select(document)
        store = Store(self.root / "views" / ".pulsar-node")
        store.put("transactions", "b" * 64, dict(node_id="node-1", stage=str(self.stage), spec_id="c" * 64))
        self.assert_record_protected()
        with self.assertRaises(StorageError):
            self.apply(plan)
        self.assertTrue(self.record.exists())

    def test_saved_and_observed_payload_conflicts_survive_inventory_join(self):
        self.interrupt_discard()
        hub = self.root / "elsewhere"
        location = dict(node_id="node-1", kind="home", hub_path=str(hub), path=str(self.record),
                        snapshot_manifest_id="e" * 64, verified_at="now", state="missing")
        saved = dict(homes=[location], views=[], manifests={}, specs={}, archives={}, issues=[])
        files = node.run(dict(self.scope, operation="inventory-files"))
        files["locations"].append({**location, "path": str(hub / "payload")})
        observation = dict(node_id="node-1", hostname="node-1", files=files, containers=[])
        with self.assertRaises(StorageError):
            self.select(file_inventory.combine(saved, [observation]))
        saved["homes"] = []
        document = file_inventory.combine(saved, [observation])
        self.assertEqual(self.select(document), str(self.root))
        observed = document["snapshots"][0]["locations"][0]
        observed["path"] = str(self.record)
        with self.assertRaises(StorageError):
            self.select(document)
        observed["path"] = str(hub / "payload")
        observed["bindings"] = [dict(path=str(self.target))]
        with self.assertRaises(StorageError):
            self.select(document)
        self.assertTrue(self.record.is_file())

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
