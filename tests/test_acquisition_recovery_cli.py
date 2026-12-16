"""Real acquisition commands with synthetic Hub data and isolated node filesystems."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/support")]
from model_library_fixture import Fixture
from model_library import acquisition
from model_library.integrity import verify_tree
from model_library.local import copy_snapshot
from model_library.state import Store
from release_spec import build_snapshot_manifest


class AcquisitionRecoveryCLI(unittest.TestCase):
    def fixture(self, nodes=1):
        self.f = f = Fixture(self.enterContext(tempfile.TemporaryDirectory()), nodes)
        shutil.copy2(ROOT / "pulsar", f.repo)
        return f

    def command(self, *args):
        return subprocess.run(["./pulsar", "model", *args], cwd=self.f.repo, env=self.f.env,
                              text=True, capture_output=True, timeout=120)

    def public(self, *args, refused=False):
        result = self.command(*args, "--json")
        if refused:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        envelope = json.loads(result.stdout)
        self.assertEqual((envelope["schema_version"], envelope["ok"]), (1, not refused))
        return envelope["error" if refused else "result"]

    def interrupt(self, rank=0, after=1):
        f = self.f
        if after is None:
            # Lose the reply after the node has completed the transfer.
            f.cfg["node_fault"] = {"operation": "acquisition-transfer", "rank": rank, "after": True}
        else:
            f.cfg["download_fail_after"] = after
        f.save()
        failed = f.acquire(rank)
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        self.assertFalse(f.manifest_path.exists())
        self.assertEqual(Store(f.state).records("homes"), [])
        self.assertEqual(len(f.events("download")), 1, failed.stderr)
        download, = f.events("download")
        self.assertEqual(download["rank"], rank)
        self.snapshot = Path(download["destination"])
        self.stage = self.snapshot.parent.parent
        self.assertEqual(self.snapshot, self.stage / "snapshots" / f.cfg["revision"])
        self.node = f.cfg["nodes"][rank]["node_id"]
        files = self.public("files")
        self.scan = f.root / "scan.json"
        self.scan.write_text(json.dumps(dict(schema_version=1, ok=True, result=files)))
        node, = [n for n in files["nodes"] if n["node_id"] == self.node]
        item, = [i for i in node["unidentified"] if i["path"] == str(self.stage)]
        self.assertEqual(item["kind"], "incomplete")
        acquisition = item["acquisition"]
        self.acquisition_id = acquisition["acquisition_id"]
        self.assertRegex(self.acquisition_id, r"^[0-9a-f]{32}$")
        self.assertTrue(acquisition["phase"])
        self.assertEqual((acquisition["model_id"], acquisition["snapshot_revision"]),
                         (f.cfg["model_id"], f.cfg["revision"]))
        f.cfg.pop("node_fault" if after is None else "download_fail_after")
        f.save()
        self.recover = ("acquire", "--recover", self.acquisition_id, "--node", self.node)
        self.discard = ("acquire", "--discard-acquisition", self.acquisition_id, "--node", self.node)

    def plan(self, args, *, kind="pulsar-acquisition-recovery-plan"):
        plan = self.public(*args, "--plan")
        self.assertEqual(plan["kind"], kind)
        self.assertEqual(plan["action"], "recover" if args == self.recover else "discard")
        self.assertEqual((plan["acquisition_id"], plan["selected_node"]), (self.acquisition_id, self.node))
        self.assertEqual((plan["model_id"], plan["snapshot_revision"]),
                         (self.f.cfg["model_id"], self.f.cfg["revision"]))
        self.assertEqual(plan["blockers"], [])
        self.assertRegex(plan["review_token"], r"^[0-9a-f]{64}$")
        # Exercise the real menu review against the public CLI documents.
        preview, facts = self.f.root / "preview.json", self.f.root / "review.txt"
        preview.write_text(json.dumps(dict(schema_version=1, ok=True, result=plan)))
        prefix = "download:record_only" if plan.get("cleanup_scope") == "record_only" else "download"
        key = ":".join((prefix, self.acquisition_id, plan["model_id"], plan["snapshot_revision"], self.node))
        ui = subprocess.run([sys.executable, "scripts/download_page.py", "recovery", "--files", self.scan,
                             "--selected", key, "--action", plan["action"], "--preview", preview, "--out", facts],
                            cwd=self.f.repo, env=self.f.env, text=True, capture_output=True, timeout=20)
        self.assertEqual(ui.returncode, 0, ui.stdout + ui.stderr)
        self.assertEqual(facts.read_text().split("\x1f")[0], plan["review_token"])
        return plan

    def test_remote_retry_rechecks_files_and_only_fetches_remaining_paths(self):
        f = self.fixture(nodes=2)
        for name, data in (("tokenizer.json", b"tokenizer"), ("parts/extra weights.bin", b"another shard")):
            f.cfg["files"][name] = {"data": base64.b64encode(data).decode(), "lfs": name.endswith(".bin")}
        self.interrupt(rank=1, after=3)
        first = self.plan(self.recover)
        self.assertEqual((first["verified_files"], first["invalid_files"], first["missing_files"]), (3, 0, 1))
        kept = self.snapshot / "config.json"
        before = kept.stat()
        weights = self.snapshot / "weights.bin"
        weights.write_bytes(b"x" * weights.stat().st_size)
        (self.snapshot / "tokenizer.json").write_bytes(b"short")
        self.public(*self.recover, "--review-token", first["review_token"], "--yes", refused=True)
        plan = self.plan(self.recover)
        self.assertNotEqual(first["review_token"], plan["review_token"])
        self.assertEqual((plan["verified_files"], plan["invalid_files"], plan["missing_files"]), (1, 2, 1))
        total = sum(len(base64.b64decode(row["data"])) for row in f.cfg["files"].values())
        self.assertEqual((plan["total_files"], plan["total_bytes"]), (4, total))
        self.assertEqual((plan["verified_bytes"], plan["download_bytes"]), (before.st_size, total - before.st_size))
        self.assertGreaterEqual(plan["available_bytes"], plan["reserve_bytes"] + plan["download_bytes"])
        self.assertEqual(len(f.events("download")), 1)

        # A second failure leaves the original acquisition and the newly completed file.
        f.cfg["download_fail_after"] = 1
        f.save()
        self.public(*self.recover, "--review-token", plan["review_token"], "--yes", refused=True)
        self.assertEqual(Store(f.state).records("homes"), [])
        f.cfg.pop("download_fail_after")
        f.save()
        retry = self.plan(self.recover)
        self.assertEqual(retry["verified_files"], 2)
        result = self.public(*self.recover, "--review-token", retry["review_token"], "--yes",
                             "--manifest-out", f.manifest_path)
        original, interrupted, resumed = f.events("download")
        self.assertEqual([d["rank"] for d in (original, interrupted, resumed)], [1, 1, 1])
        self.assertEqual({d["destination"] for d in (original, interrupted, resumed)}, {str(self.snapshot)})
        self.assertCountEqual(interrupted["requested"], set(f.cfg["files"]) - {kept.name})
        self.assertCountEqual(resumed["requested"], interrupted["requested"][1:])
        self.assertEqual(result["kind"], "pulsar-acquisition-result")
        self.assertFalse(self.stage.exists())
        manifest = json.loads(f.manifest_path.read_text())
        self.assertEqual(result["manifest"], manifest)
        self.assertEqual(Store(f.state).home(manifest["manifest_id"]), result["home"])
        self.assertEqual(result["home"]["node_id"], self.node)
        home = Path(result["home"]["path"])
        verify_tree(home, manifest, full=True)
        after = (home / kept.name).stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        for name, row in f.cfg["files"].items():
            self.assertEqual((home / name).read_bytes(), base64.b64decode(row["data"]))

    def test_complete_transfer_publishes_without_another_download(self):
        f = self.fixture()
        self.interrupt(after=None)
        plan = self.plan(self.recover)
        self.assertEqual((plan["verified_files"], plan["download_bytes"]), (len(f.cfg["files"]), 0))
        f.cfg["controller_fault"] = "save-home"
        f.save()
        self.public(*self.recover, "--review-token", plan["review_token"], "--yes", refused=True)
        self.assertFalse(self.stage.exists())
        self.assertEqual(Store(f.state).records("homes"), [])
        # Publication already finished. Ordinary acquisition registers the existing home.
        f.cfg.pop("controller_fault")
        f.save()
        acquire = ("acquire", "--model-id", f.cfg["model_id"], "--model-commit", f.cfg["revision"],
                   "--node", self.node)
        reuse = self.public(*acquire, "--plan")
        self.assertEqual(reuse["action"], "reuse")
        result = self.public(*acquire, "--yes")
        self.assertEqual(result["home"]["path"], reuse["home"]["path"])
        self.assertEqual(Store(f.state).home(result["manifest"]["manifest_id"]), result["home"])
        self.assertEqual(len(f.events("download")), 1)

    def test_home_or_archive_created_after_review_prevents_recovery(self):
        f = self.fixture(nodes=2)
        self.interrupt(rank=1)
        plan = self.plan(self.recover)
        # Another operator creates an archive, then restores it on the controller.
        source = f.root / "other-copy"
        source.mkdir()
        files = []
        for name, row in f.cfg["files"].items():
            data = base64.b64decode(row["data"])
            (source / name).write_bytes(data)
            files.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        manifest = build_snapshot_manifest(model_id=f.cfg["model_id"], snapshot_revision=f.cfg["revision"], files=files)
        archive, _ = copy_snapshot(source, f.archive, manifest, archive=True)
        apply = (*self.recover, "--review-token", plan["review_token"], "--yes")
        blocked = self.public(*apply, refused=True)
        self.assertIn("archive", blocked["message"].lower())
        archive.rename(f.root / "offline-archive")
        copy_snapshot(source, f.cfg["nodes"][0]["home_root"], manifest)
        blocked = self.public(*apply, refused=True)
        self.assertIn("home", blocked["message"].lower())
        self.assertEqual(Store(f.state).records("homes"), [])
        self.assertEqual(len(f.events("download")), 1)
        self.assertTrue(self.stage.is_dir())

    def test_finish_discard_removes_only_the_reviewed_record_without_contacting_the_hub(self):
        f = self.fixture(nodes=2)
        self.interrupt(rank=1)
        recover = self.plan(self.recover)
        discard = self.plan(self.discard)
        for ordinary in (recover, discard):
            self.assertNotIn("cleanup_scope", ordinary)
            self.assertNotIn("stage_state", ordinary)

        # Simulate interruption after the staging directory disappeared, before record removal.
        _, path = acquisition.paths(self.stage.parents[1], self.acquisition_id)
        record = json.loads(path.read_text())["record"]
        acquisition.save(path, record, "discarding")
        unrelated = f.root / "unrelated"
        self.stage.rename(unrelated)
        marker = unrelated / self.snapshot.relative_to(self.stage) / "config.json"
        before = marker.read_bytes()
        contents = path.read_bytes()
        inventories = f.events("inventory")
        f.cfg["hub_unavailable"] = True
        f.save()

        files = self.public("files")
        self.scan.write_text(json.dumps(dict(schema_version=1, ok=True, result=files)))
        node, = [n for n in files["nodes"] if n["node_id"] == self.node]
        item, = [i for i in node["unidentified"] if i["path"] == str(self.stage)]
        scope = dict(cleanup_scope="record_only", stage_state="absent")
        identity = dict(acquisition_id=self.acquisition_id, model_id=f.cfg["model_id"],
                        snapshot_revision=f.cfg["revision"])
        self.assertEqual(item["kind"], "incomplete")
        self.assertEqual(item["acquisition"], dict(identity, phase="discarding", **scope))
        for flags in (("--plan",), ("--yes", "--review-token", recover["review_token"])):
            blocked = self.public(*self.recover, *flags, refused=True)
            self.assertIn("discard already started", blocked["message"])
        self.assertEqual(f.events("inventory"), inventories)

        plan = self.plan(self.discard, kind="pulsar-acquisition-record-cleanup-plan")
        for field, value in scope.items():
            self.assertEqual(plan[field], value)
        total = sum(len(base64.b64decode(row["data"])) for row in f.cfg["files"].values())
        self.assertEqual((plan["total_files"], plan["missing_files"]), (len(f.cfg["files"]),) * 2)
        self.assertEqual(plan["total_bytes"], total)
        for field in ("verified_files", "invalid_files", "verified_bytes", "download_bytes", "reclaimable_bytes"):
            self.assertEqual(plan[field], 0, field)
        self.assertEqual(plan["reserve_bytes"], int(f.env["PULSAR_HOT_RESERVE_BYTES"]))
        self.assertGreaterEqual(plan["available_bytes"], 0)
        token = plan["review_token"]
        f.env.update(COLUMNS="44", PULSAR_COLOR="never")
        plain = self.command(*self.discard, "--plan")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        text = " ".join(plain.stdout.split())
        self.assertIn("The staging directory is absent.", text)
        self.assertIn("Remove only the acquisition record.", text)
        self.assertIn("No model files will change.", text)
        self.assertNotIn("Permanently delete", text)
        self.assertIn(token, plain.stdout)
        self.assertTrue(all(len(line) <= 44 or line == token for line in plain.stdout.splitlines()))
        self.assertEqual(path.read_bytes(), contents)
        self.assertFalse(self.stage.exists())

        for consent in (("--yes",), ("--review-token", token),
                        ("--yes", "--review-token", discard["review_token"]),
                        ("--yes", "--review-token", recover["review_token"])):
            with self.subTest(consent=consent):
                self.public(*self.discard, *consent, refused=True)
                self.assertEqual(path.read_bytes(), contents)
                self.assertFalse(self.stage.exists())

        result = self.public(*self.discard, "--review-token", token, "--yes")
        self.assertEqual(result, dict(identity, kind="pulsar-acquisition-discarded", selected_node=self.node, **scope))
        receipt = subprocess.run([sys.executable, "-m", "model_library.render", "--operation", "acquire"],
                                 input=json.dumps(result), cwd=f.repo, env=f.env, text=True, capture_output=True, timeout=20)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertIn("Acquisition record removed", receipt.stdout)
        self.assertIn("No model files changed.", receipt.stdout)
        self.assertNotIn("Unfinished download discarded", receipt.stdout)
        self.assertFalse(path.exists())
        self.assertFalse(self.stage.exists())
        self.assertEqual(marker.read_bytes(), before)
        self.assertEqual(Store(f.state).records("homes"), [])
        self.assertEqual(f.events("inventory"), inventories)
        self.assertEqual(len(f.events("download")), 1)
        self.assertNotIn(self.acquisition_id, json.dumps(self.public("files")))

    def test_discard_requires_its_own_review_and_preserves_unrelated_files(self):
        f = self.fixture()
        self.interrupt()
        unrelated = self.stage.parent / (".pending-" + "b" * 32)
        unrelated.mkdir()
        marker = unrelated / "unrelated"
        marker.write_bytes(b"other operation")
        token = self.plan(self.discard)["review_token"]
        recover = self.plan(self.recover)
        self.public(*self.discard, "--review-token", token, refused=True)
        self.public(*self.discard, "--yes", refused=True)
        self.public(*self.discard, "--review-token", recover["review_token"], "--yes", refused=True)
        self.assertTrue((self.snapshot / "config.json").is_file())
        f.env.update(COLUMNS="44", PULSAR_COLOR="never")
        plain = self.command(*self.discard, "--plan")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn(self.acquisition_id, plain.stdout)
        self.assertIn(token, plain.stdout)
        result = self.public(*self.discard, "--review-token", token, "--yes")
        self.assertEqual(result["kind"], "pulsar-acquisition-discarded")
        self.assertFalse(self.stage.exists())
        self.assertEqual(marker.read_bytes(), b"other operation")
        self.assertEqual(Store(f.state).records("homes"), [])
        self.assertEqual(len(f.events("download")), 1)

        # A fresh acquisition still publishes a new home after ordinary discard.
        fresh = f.acquire()
        self.assertEqual(fresh.returncode, 0, fresh.stderr + fresh.stdout)
        manifest = json.loads(f.manifest_path.read_text())
        home = Store(f.state).home(manifest["manifest_id"])
        verify_tree(Path(home["path"]), manifest, full=True)
        self.assertEqual(len(f.events("download")), 2)
        self.assertEqual(marker.read_bytes(), b"other operation")
