"""Exercise the real image transfer gate with local command doubles."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.image_review import fingerprint

ROOT = Path(__file__).resolve().parents[1]
SPEC = "ab" * 32
IMAGE = "example.invalid/fixture@sha256:" + "d" * 64


def report(*states):
    return {"kind": "pulsar-image-check", "model": SPEC, "image": IMAGE, "nodes": len(states),
            "state": "ok" if all(s == "ok" for s in states) else "missing-on-rank",
            "ranks": [{"rank": i, "topology_index": i, "state": state} for i, state in enumerate(states)]}


class ImageReview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = self.root / "scripts"
        directory.mkdir()
        for name in ("sync-image.sh", "image-export.sh", "image_review.py", "interrupt.sh"):
            shutil.copy(ROOT / "scripts" / name, directory)
        (directory / "lib.sh").write_text(r'''
REPO_DIR=$PWD
CLUSTER_NODE_IDS=(one two)
SERVING_NODE_IDS=(one two)
CLUSTER_TOPOLOGY_ID=fixture
PULSAR_DOCKER=docker_double
NODES=2
load_conf() { :; }
resolve_serving_placement() { :; }
controller_holds_pinned_image() { return 0; }
die() { echo "$*" >&2; exit 1; }
usage_die() { die "$@"; }
shell_join_q() { echo "$*"; }
ssh_node() { echo "$*" >> transfers; }
docker_double() { echo "$*" >> transfers; }
''')
        check = directory / "check-image.sh"
        check.write_text('#!/usr/bin/env bash\n'
                         'if [ -e transfers ]; then cat after; exit "${AFTER_RC:-0}"; fi\n'
                         'cat before; exit "${CHECK_RC:-0}"\n')
        check.chmod(0o700)
        (self.root / "after").write_text(json.dumps(report("ok", "ok")))
        self.initial = report("ok", "missing")
        self.log = self.root / "transfers"

    def stage(self, document, *flags, mode="pull-exact-digest", topology="fixture", image=IMAGE,
              status=None, after_status=0):
        (self.root / "before").write_text(json.dumps(document))
        stamp = fingerprint(self.initial, SPEC, IMAGE, mode, topology, ["one", "two"], ["one", "two"])
        if status is None:
            status = 0 if document["state"] == "ok" else 1
        env = dict(PATH=os.environ["PATH"], IMAGE=image, _PULSAR_IMAGE_REVIEW=stamp,
                   CHECK_RC=str(status), AFTER_RC=str(after_status))
        return subprocess.run(["bash", "scripts/sync-image.sh", SPEC, "--json", "--yes", *flags],
                              cwd=self.root, env=env, capture_output=True, text=True, timeout=15)

    def test_changed_evidence_stops_before_the_first_transfer(self):
        for plan, options in ((report("missing", "missing"), {}),
                              (report("missing", "ok"), {}),
                              (report("ok", "other-name"), {}),
                              (dict(self.initial, model="c" * 64), {}),
                              (dict(self.initial, image=IMAGE[:-1] + "e"), {"image": IMAGE[:-1] + "e"}),
                              (self.initial, {"topology": "previous"}),
                              (self.initial, {"mode": "stream-from-controller"})):
            with self.subTest(plan=plan, options=options):
                result = self.stage(plan, "--pull", **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("review", result.stderr.lower())
                self.assertFalse(self.log.exists())
        for flag in ((), ("--pull-if-stream-incomplete",)):
            result = self.stage(self.initial, *flag)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.log.exists())

    def test_already_present_images_must_still_match_the_review(self):
        ready = report("ok", "ok")
        arrived = self.stage(ready, "--pull")
        self.assertNotEqual(arrived.returncode, 0)
        self.assertIn("changed", arrived.stderr)

        self.initial = ready
        other = "example.invalid/another@" + IMAGE.split("@")[1]
        for document, options in ((dict(ready, image=other), {"image": other}),
                                  (ready, {"mode": "stream-from-controller"}),
                                  (ready, {"topology": "previous"})):
            with self.subTest(options=options):
                result = self.stage(document, "--pull", **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("review", result.stderr.lower())
        unchanged = self.stage(ready, "--pull")
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        self.assertFalse(self.log.exists())

    def test_a_failed_or_conflicting_inspection_cannot_authorize_staging(self):
        for initial, codes in ((self.initial, (0, 2, 3, 130)), (report("ok", "ok"), (1, 2, 3, 130))):
            self.initial = initial
            for code in codes:
                with self.subTest(state=initial["state"], status=code):
                    result = self.stage(initial, "--pull", status=code)
                    self.assertEqual(result.returncode, 130 if code == 130 else 1, result.stderr)
                    self.assertFalse(self.log.exists())
            changed = "missing-on-rank" if initial["state"] == "ok" else "ok"
            result = self.stage(dict(initial, state=changed), "--pull")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("review", result.stderr.lower())
            self.assertFalse(self.log.exists())

    def test_a_transfer_does_not_prove_the_reviewed_image_is_ready(self):
        ready = report("ok", "ok")
        reversed_ranks = report("ok", "ok")
        reversed_ranks["ranks"][0]["topology_index"] = 1
        reversed_ranks["ranks"][1]["topology_index"] = 0
        reports = [self.initial, dict(ready, image=IMAGE[:-1] + "e"), dict(ready, model="c" * 64), reversed_ranks]
        for index, document in enumerate(reports):
            with self.subTest(document=document):
                (self.root / "after").write_text(json.dumps(document))
                result = self.stage(self.initial, "--pull")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("transfer ran", result.stderr)
                self.assertEqual(self.log.read_text().splitlines(), [f"1 docker pull {IMAGE}"])
                # The command double uses this file to select its post-transfer report.
                self.log.rename(self.root / f"transfer-{index}")

    def test_an_interrupted_inspection_after_transfer_keeps_the_interrupt_status(self):
        result = self.stage(self.initial, "--pull", after_status=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), [f"1 docker pull {IMAGE}"])

    def test_only_the_reviewed_pull_runs(self):
        result = self.stage(self.initial, "--pull")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), [f"1 docker pull {IMAGE}"])

    def test_flare_plan_id_cannot_authorize_vllm(self):
        result = self.stage(self.initial, "--pull", "--plan-id", "d" * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--plan-id", result.stderr)
        self.assertFalse(self.log.exists())

    def test_copy_never_pulls(self):
        result = self.stage(self.initial, mode="stream-from-controller")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(self.log.read_text().splitlines(), [f"save {IMAGE}", "1 docker load"])

    def test_rank_order_and_unknown_observations_cannot_pass_as_a_review(self):
        for plan, selected in ((self.initial, ["two", "one"]), (report("ok", "unreachable"), ["one", "two"]),
                               (report("ok", "docker-error"), ["one", "two"])):
            with self.assertRaises(ValueError):
                fingerprint(plan, SPEC, IMAGE, "pull-exact-digest", "fixture", ["one", "two"], selected)
