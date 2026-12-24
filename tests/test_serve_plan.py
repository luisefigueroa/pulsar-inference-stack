"""Serve a model…: readiness phrases and the plan composer, from synthetic
records and previews only; nothing here runs a command or probes a node."""
import io
import json
import os
import re
import shlex
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.node_names import NodeNames  # noqa: E402
from scripts import serve_plan as serve  # noqa: E402
from tests.test_catalog_menu import HOME, checked, inventory, row, scan, scan_location  # noqa: E402
from tests.test_cluster_menu import FORBIDDEN  # noqa: E402

NAMES = NodeNames({"n0": "spark-1", "n1": "spark-2", "n2": "spark-3"}, ["n0", "n1", "n2"])
GIB = 1024 ** 3
SPEC = "ab" * 32
OTHER = "cd" * 32
IMAGE = "example.invalid/fixture@sha256:" + "d" * 64
SIZES = {None: 212 * GIB}


def entries(*rows):
    return list(rows)


def other_running(nodes=("head", "w1", "w2")):
    """Another catalog recipe runs on the serving nodes."""
    return inventory((OTHER, "running", list(nodes)))


def envelope(result=None, *, error=None):
    if error is not None:
        return {"schema_version": 1, "ok": False, "error": error}
    return {"schema_version": 1, "ok": True, "result": result}


def prepare_plan(*actions, eligible=True, details=()):
    return {"kind": "pulsar-preparation-plan", "eligible": eligible, "snapshot_manifest_id": "e" * 64,
            "total_bytes": 212 * GIB, "budgets": {}, "blockers": [d["message"] for d in details],
            "blocker_details": list(details),
            "actions": [{"rank": rank, "node_id": node, "action": action} for rank, (node, action) in enumerate(actions)]}


def image_plan(*states, mode="stream-from-controller"):
    return {"kind": "pulsar-image-check", "operation": "stage-image", "mode": mode, "nodes": len(states),
            "model": SPEC, "image": IMAGE,
            "ranks": [{"rank": rank, "topology_index": index, "state": state}
                      for rank, (index, state) in enumerate(states)]}


def start_blocked(*codes, checks=()):
    return envelope(error={"code": "prerequisite_failed", "message": "start refused",
                           "details": [{"field": "blocker", "blocker": code, "stage": "check",
                                        "message": f"{code} found", "fix": None} for code in codes],
                           "checks": list(checks)})


HF_OK = {"prerequisites": {"python": {"ok": True, "version": "3.12"}, "flock": True, "rsync": True,
                           "hf": {"state": "ok", "version": "1.0", "login": "accepted"}}}


def hf(state="ok", login="accepted"):
    document = json.loads(json.dumps(HF_OK))
    document["prerequisites"]["hf"].update(state=state, login=login)
    return document


def everything(state, other=OTHER):
    """Two catalog recipes: the one served and another one."""
    return [state, checked(spec_id=other, model_id="org/other", home=HOME, local_state="ready")]


class Readiness(unittest.TestCase):
    def test_unavailable_probe_preserves_other_eligible_machines(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "memory.json"
            result.write_text(json.dumps(dict(kind="pulsar-memory-check", mode="cold-start", result="pass",
                                              head_available_gib=100)))
            row = checked(geometry={"nodes": 1, "tp": 1, "pp": 1})
            lines = serve.eligible_node_lines(row, NAMES, inventory(), {"n1": (0, result)}, 80, [])
            self.assertIn("Could not check", lines[0])
            self.assertFalse(any(line.startswith("node\tn0\t") for line in lines))
            self.assertTrue(any(line.startswith("node\tn1\t") for line in lines))

    def phrase(self, state, *, service=None, archive="configured", order=("n0", "n1", "n2")):
        return serve.readiness(state, order=list(order), archive_location=archive, sizes=SIZES, service=service)

    def test_one_phrase_per_recipe_from_saved_records(self):
        self.assertEqual(self.phrase(checked(home=HOME, local_state="ready")), "ready to start (checked 2 hours ago)")
        self.assertEqual(self.phrase(checked(home=HOME, local_state="missing")), "needs copying to 2 machines · 424 GiB")
        self.assertEqual(self.phrase(row()), "needs downloading · 212 GiB")
        self.assertEqual(self.phrase(checked(archive_state="verified")), "needs restoring from its archive")
        # An archive is no source while archives are not configured.
        self.assertEqual(self.phrase(checked(archive_state="verified"), archive="disabled"),
                         "needs downloading · 212 GiB")
        self.assertEqual(self.phrase(row(), order=("n0", "n1")), "needs 3 machines; the cluster has 2 machines")
        self.assertEqual(self.phrase(row(start_supported=False, start_unsupported_reason="guard_unsupported")),
                         "start unsupported")
        self.assertEqual(self.phrase(row(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME)),
                         "needs its files checked")
        running = {"state": "running", "hosts": ["spark-1", "spark-2", "spark-3"]}
        self.assertEqual(self.phrase(row(), service=running), "running on spark-1, spark-2, spark-3")
        self.assertEqual(self.phrase(row(), service={**running, "state": "partial"}),
                         "partly running on spark-1, spark-2, spark-3")

    def test_ready_to_start_says_how_old_its_saved_check_is(self):
        # The list repeats no check: a check 300 days old must not read as a fresh one.
        old = {**checked(home=HOME, local_state="ready"), "observation_age_seconds": 300 * 86400}
        self.assertEqual(self.phrase(old), "ready to start (checked 300 days ago)")
        unknown = {**checked(home=HOME, local_state="ready"), "observation_age_seconds": None}
        self.assertEqual(self.phrase(unknown), "ready to start (check time unknown)")

    def test_unknown_sizes_are_said_to_be_unknown(self):
        self.assertEqual(serve.readiness(row(), order=["n0", "n1", "n2"], archive_location="disabled", sizes={},
                                         service=None), "needs downloading · size unknown")

    def test_the_list_tells_recipes_apart_without_a_spec_id_or_digest(self):
        rows = [checked(spec_id="a" * 64, home=HOME, local_state="ready",
                        engine_args=["--max-model-len", "1048576"], image={"digest": "sha256:" + "1" * 64}),
                checked(spec_id="b" * 64, home=HOME, local_state="ready",
                        engine_args=["--max-model-len", "262144"], image={"digest": "sha256:" + "1" * 64}),
                checked(spec_id="c" * 64, model_id="org/same", image={"digest": "sha256:" + "2" * 64}),
                checked(spec_id="d" * 64, model_id="org/same", image={"digest": "sha256:" + "3" * 64}),
                checked(spec_id="e" * 64, model_id="org/twin"), checked(spec_id="f" * 64, model_id="org/twin")]
        with tempfile.TemporaryDirectory() as repo:
            lines = serve.list_lines(rows, width=78, inventory=None, archive_location="configured",
                                     order=["n0", "n1", "n2"], repo=Path(repo))
        texts = [line.split("\t")[-1] for line in lines if line != "gap"]
        for text in texts:
            self.assertIsNone(FORBIDDEN.search(text), text)
            self.assertLessEqual(len(text), 78)
        flat = " ".join(" ".join(texts).split())
        self.assertIn("context 1M · 3 machines · ready to start", flat)
        self.assertIn("context 256K · 3 machines · ready to start", flat)
        # Only the image differs: 8 characters of its digest.
        self.assertIn("image 22222222", flat)
        # Nothing differs: numbered in catalog order.
        self.assertIn("recipe 1 of 2", flat)
        self.assertIn("recipe 2 of 2", flat)
        self.assertEqual([line.split("\t")[0] for line in lines].count("heading"), 3)

    def test_historical_recipes_do_not_change_serve_cards_or_plan_titles(self):
        past, first, second = [checked(spec_id=letter * 64, model_id="org/twin-image",
                                      image={"digest": "sha256:" + "1" * 8 + digit * 56})
                               for letter, digit in zip("abc", "345")]
        past["historical"] = True
        other = checked(spec_id="d" * 64, model_id="org/twin-image", image={"digest": "sha256:" + "6" * 64})

        def cards(entries):
            return serve.list_lines(entries, width=44, inventory=None, archive_location="disabled",
                                    order=NAMES.order, repo=Path(repo))

        def title(row, entries):
            return serve.compose(row, entries, names=NAMES, node=None, sizes=SIZES, inventory=inventory())["title"]

        with tempfile.TemporaryDirectory() as repo:
            for current in ([first], [first, second], [first, other]):
                with self.subTest(specs=[row["spec_id"][:1] for row in current]):
                    self.assertEqual(cards([past, *current]), cards(current))
                    for row in current:
                        self.assertEqual(title(row, [past, *current]), title(row, current))

    def test_recipes_with_matching_short_image_names_keep_their_numbers_when_filtered(self):
        for shared in (8, 12, 63):
            rows = [checked(spec_id=letter * 64, model_id="org/twin-image",
                            image={"digest": "sha256:" + "1" * shared + digit * (64 - shared)})
                    for letter, digit in zip("abc", "345")]
            for width in (32, 44, 80, 120):
                with self.subTest(width=width, shared=shared), tempfile.TemporaryDirectory() as repo:
                    lines = serve.list_lines(rows, width=width, inventory=None, archive_location="disabled",
                                             order=NAMES.order, repo=Path(repo),
                                             leave_out=frozenset([rows[1]["spec_id"]]))
                    cards = [line.split("\t") for line in lines if line.startswith("spec\t")]
                    self.assertEqual([card[1] for card in cards], [rows[0]["spec_id"], rows[2]["spec_id"]])
                    for card, number in zip(cards, (1, 3)):
                        self.assertIn(f"recipe {number} of 3", card[2])
                    for line in lines:
                        visible = line.split("\t")[-1]
                        self.assertLessEqual(len(visible), width)
                        self.assertIsNone(FORBIDDEN.search(visible), visible)
            for number, state in enumerate(rows, 1):
                plan = serve.compose(state, rows, names=NAMES, node=None, sizes=SIZES, inventory=inventory())
                self.assertIn(f"org/twin-image (recipe {number} of 3)", plan["title"])
                self.assertIn(state["spec_id"], plan["steps"][-1]["command"])

    def test_capacity_warning_fits_as_the_first_or_only_card_fact(self):
        for width in (32, 44, 80, 120):
            for states in ([row()], [row(), row(spec_id="b" * 64, geometry={"nodes": 1, "tp": 1, "pp": 1})]):
                with self.subTest(width=width, recipes=len(states)), tempfile.TemporaryDirectory() as repo:
                    lines = serve.list_lines(states, width=width, inventory=None, archive_location="disabled",
                                             order=NAMES.order[:2], repo=Path(repo))
                    cards = [line.split("\t")[-1] for line in lines if line != "gap"]
                    self.assertTrue(all(len(text) <= width for text in cards), cards)
                    flat = " ".join(" ".join(cards).split())
                    self.assertEqual(flat.count("3 machines"), 1, flat)
                    self.assertIn("needs 3 machines; the cluster has 2 machines", flat)

    def test_recipe_cards_and_review_name_machines_without_changing_identifiers(self):
        rows = [checked(geometry={"nodes": count, "tp": 1, "pp": count}, spec_id=digit * 64,
                        model_id="org/node-1", home=HOME) for count, digit in ((1, "a"), (2, "b"))]
        for width in (32, 44, 80, 120):
            with self.subTest(width=width), tempfile.TemporaryDirectory() as repo:
                lines = serve.list_lines(rows, width=width, inventory=None, archive_location="disabled",
                                         order=NAMES.order, repo=Path(repo))
                cards = [line.split("\t")[-1] for line in lines if line != "gap"]
                self.assertTrue(all(len(text) <= width for text in cards), cards)
                self.assertIn("org/node-1", " ".join(cards))
                self.assertIn("needs copying to 1 machine", " ".join(" ".join(cards).split()))
                self.assertEqual(" ".join(cards).count("1 machine"), 2, cards)
                self.assertEqual(" ".join(cards).count("2 machines"), 1, cards)
                for state, count in zip(rows, ("1 machine", "2 machines")):
                    self.assertEqual(sum(card.strip().startswith(count) for card in cards), 1, cards)
                    review = serve.review_identity(state, rows, NAMES)
                    self.assertIn(f"Recipe  {count} · tensor parallel 1", review[1])
                    self.assertIn(state["spec_id"][:12], review[0])
                self.assertNotRegex(" ".join(cards), r"\d+ nodes?\b")
        self.assertEqual(self.phrase(rows[0], service={"state": "running", "hosts": []}),
                         "running on machines not identified")

    def test_the_machine_question_starts_where_the_files_are_and_uses_no_low_level_noun(self):
        state = checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n1"},
                        prepared_copies=[{"node_id": "n2", "rank": 0}])
        lines = serve.node_lines(state, NAMES.order, NAMES, width=80)
        self.assertEqual(lines[0], "title\tWhich machine should serve org/model?")
        self.assertIn("default\tn1", lines)
        self.assertIn("node\tn1\tspark-2 — its model files are here", lines)
        self.assertIn("node\tn2\tspark-3 — a copy of its files is here", lines)
        for line in lines:
            self.assertIsNone(FORBIDDEN.search(line.split("\t")[-1]))


class Sources(unittest.TestCase):
    def test_found_files_then_the_archive_then_a_download(self):
        state = checked(snapshot_manifest_id="e" * 64, archive_state="verified")
        files = {"e" * 64: ["n2"]}
        found = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                   archive_location="configured", files=files)
        self.assertEqual(found, [{"snapshot": None, "kind": "register", "node": "n2", "archive": True}])
        # Download's plan did not take the found files: the archive comes next.
        found = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                   archive_location="configured", files=files, not_found=frozenset({None}))
        self.assertEqual(found[0]["kind"], "restore")
        self.assertEqual(found[0]["node"], "n0")
        # Change… picks a download, to another serving node.
        found = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                   archive_location="configured", files=files, source="download", files_node="n1")
        self.assertEqual((found[0]["kind"], found[0]["node"]), ("download", "n1"))
        # Without an archive: download to the first serving node (D9).
        found = serve.file_sources(row(), serving=["n1", "n2", "n0"], order=NAMES.order,
                                   archive_location="disabled")
        self.assertEqual((found[0]["kind"], found[0]["node"]), ("download", "n1"))

    def test_a_multi_node_recipe_keeps_its_files_on_a_serving_node(self):
        state = row(geometry={"nodes": 2, "tp": 2, "pp": 1})
        found = serve.file_sources(state, serving=["n0", "n1"], order=NAMES.order, archive_location="disabled",
                                   files_node="n2")
        self.assertEqual(found[0]["node"], "n0")
        one = row(geometry={"nodes": 1, "tp": 1, "pp": 1})
        found = serve.file_sources(one, serving=["n0"], order=NAMES.order, archive_location="disabled",
                                   files_node="n2")
        self.assertEqual(found[0]["node"], "n2")

    def test_each_snapshot_without_a_home_gets_its_own_source(self):
        member = {"model_id": "org/model", "model_commit": "c" * 40, "archive": None}
        state = row(snapshots={"target": {**member, "home": None, "snapshot_manifest_id": "1" * 64},
                               "draft": {**member, "home": None, "snapshot_manifest_id": "2" * 64}})
        found = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                   archive_location="disabled", files={"2" * 64: ["n1"]})
        self.assertEqual([(item["snapshot"], item["kind"]) for item in found],
                         [("target", "download"), ("draft", "register")])


class Compose(unittest.TestCase):
    def plan(self, state, *, catalog=None, node=None, live=None, **fields):
        catalog = catalog or everything(state)
        fields.setdefault("inventory", live if live is not None else inventory())
        return serve.compose(state, catalog, names=NAMES, node=node, sizes=SIZES, **fields)

    def assert_no_unapproved_authority(self, plan):
        for step in plan["steps"]:
            for command in (step["command"], step.get("preview") or []):
                self.assertNotIn("--replace", command)
                self.assertNotIn("--pull-image", command)
                if "--pull" in command:
                    self.assertTrue(step["authority"], step)

    def test_a_model_that_needs_everything_lists_each_step_in_order(self):
        state = row()
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled")
        plan = self.plan(state, live=other_running(), sources=sources, hf=HF_OK,
                         previews={"image": envelope(image_plan((0, "missing"), (1, "ok"), (2, "missing"))),
                                   "start": start_blocked("model_files_not_ready", "image_missing", "port_in_use")})
        self.assertEqual([step["kind"] for step in plan["steps"]], ["download", "prepare", "image", "stop", "start"])
        self.assertEqual(plan["blocked"], [])
        self.assertEqual([step["authority"] for step in plan["steps"]], [False, False, True, True, False])
        self.assert_no_unapproved_authority(plan)
        decision = " ".join(serve.decision(plan, width=44).split())
        for step in plan["steps"][:-1]:
            self.assertIn(" ".join(step["sentence"].split()), decision)
        self.assertIn("Start the service", decision)
        self.assertIn("stopped services stay down", decision)
        self.assertIn("are estimates", decision)
        download, prepare, image, stop, start = plan["steps"]
        self.assertEqual(download["command"], ["./pulsar", "model", "acquire", SPEC, "--node", "spark-1", "--yes"])
        self.assertIn("Download the model files from Hugging Face to spark-1 (212 GiB). They become its home",
                      download["sentence"].replace(serve.KEEP, " "))
        self.assertEqual(prepare["sentence"].replace(serve.KEEP, " "), "Copy them to spark-2 and spark-3 (212 GiB each); "
                         "a copy there that still verifies is taken over, not copied again.")
        self.assertEqual(image["sentence"].replace(serve.KEEP, " "), "Pull the serving image on spark-1 and spark-3 (exact digest, from its "
                                            "registry).")
        self.assertIn("--pull", image["command"])
        self.assertEqual(stop["command"], ["./pulsar", "stop", OTHER])
        self.assertEqual(start["command"], ["./pulsar", "start", SPEC])
        self.assertIn("The API will accept requests without a key.", start["sentence"].replace(serve.KEEP, " "))
        # Prepare has no preview before a home exists; Download and Start are projected too.
        self.assertEqual(plan["projected"], [0, 1, 4])
        text = " ".join(serve.render(plan, width=80).split())
        self.assertIn("Nothing is deleted. org/other keeps serving until step 4. If step 5 fails, nothing is "
                      "serving; Pulsar says so and offers to start it again.", text)
        self.assertIn("Steps 1, 2 and 5 are estimates until they run", text)
        self.assertEqual(serve.choices(plan)[0], ("cancel", "Cancel"))
        self.assertIn(("go", "Go ahead"), serve.choices(plan))

    def test_a_ready_model_with_another_service_in_the_way_stops_it_last(self):
        state = checked(home=HOME, local_state="ready")
        plan = self.plan(state, live=other_running(),
                         previews={"prepare": envelope(prepare_plan(("n0", "reuse"), ("n1", "reuse"), ("n2", "reuse"))),
                                   "image": envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok"))),
                                   "start": start_blocked("port_in_use")})
        self.assertEqual([step["kind"] for step in plan["steps"]], ["stop", "start"])
        self.assertEqual(plan["stopped"], [{"conf": OTHER, "name": "org/other", "hosts": ["spark-1", "spark-2",
                                                                                            "spark-3"],
                                            "in_catalog": True, "node": None,
                                            "restart": ["./pulsar", "start", OTHER],
                                            "restart_shown": f"./pulsar start {OTHER[:12]}"}])
        # Off the saved order, it starts again on the nodes it ran on, in role order.
        moved = self.plan(state, live=other_running(("w2", "w1", "head")), previews={"start": start_blocked("port_in_use")})
        self.assertEqual(moved["stopped"][0]["restart"],
                         ["./pulsar", "start", OTHER, "--placement-nodes", "spark-3,spark-2,spark-1"])
        # A modified recipe, or one outside the catalog, is not offered to start again.
        live = other_running()
        live["services"][0]["matches_selected_spec"] = False
        modified = self.plan(state, live=live, previews={"start": start_blocked("port_in_use")})
        self.assertIsNone(modified["stopped"][0]["restart"])
        outside = self.plan(state, catalog=[state], live=other_running(), previews={"start": start_blocked("port_in_use")})
        self.assertEqual(outside["steps"][0]["command"], ["./pulsar", "stop", OTHER])
        self.assertFalse(outside["stopped"][0]["in_catalog"])
        self.assertEqual(plan["steps"][0]["sentence"].replace(serve.KEEP, " "), "Stop org/other on spark-1, spark-2 and spark-3. Its model "
                                                       "files are kept.")
        # Get it ready drops the Stop with the Start.
        ready = self.plan(state, live=other_running(), ready_only=True,
                          previews={"prepare": envelope(prepare_plan(("n0", "reuse"), ("n1", "reuse"),
                                                                     ("n2", "reuse")))})
        self.assertEqual(ready["steps"], [])

    def test_remote_alias_uses_the_selected_id_in_previews_and_serving_steps(self):
        state = checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n1"}, local_state="missing")
        names = NodeNames({**NAMES.hostnames, "n1": "head"}, NAMES.order)
        requests = serve.preview_requests(state, everything(state), names=names, node="n1",
                                          sources=[], files_scanned=True, source=None)
        self.assertEqual([key for key, _ in requests], ["prepare", "image", "start"])
        plan = serve.compose(state, everything(state), names=names, node="n1", inventory=inventory(),
                             previews={"image": envelope(image_plan((1, "missing")))})
        self.assertEqual(plan["serving"], ["n1"])
        self.assertEqual(plan["hosts"], ["head"])
        self.assertIn("start", [step["kind"] for step in plan["steps"]])
        for command in [*(cmd for _, cmd in requests), *(step["command"] for step in plan["steps"])]:
            self.assertEqual(command[command.index("--node") + 1], "n1", command)

    def test_pair_commands_preserve_order_when_machine_names_collide(self):
        names = NodeNames({"n0": "same", "n1": "same", "n2": "spark-3"}, NAMES.order)
        two = {"geometry": {"nodes": 2}}
        self.assertEqual(serve.placement_args(two, names, ["n2", "n1"], "n2,n1"),
                         ["--placement-nodes", "spark-3,n1"])
        self.assertEqual(serve.placement_args(two, names, ["n1", "n0"], "n1,n0"),
                         ["--placement-nodes", "n1,n0"])

    def test_repeated_machine_names_show_ids_in_the_choice_and_review(self):
        names = NodeNames({"n0": "same", "n1": "same", "n2": "spark-3"}, NAMES.order)
        state = checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready")
        choices = serve.node_lines(state, names.order, names, width=44)
        for node in ("n0", "n1"):
            with self.subTest(node=node):
                host = f"same [{node}]"
                self.assertTrue(any(line.startswith(f"node\t{node}\t{host}") for line in choices), choices)
                plan = serve.compose(state, everything(state), names=names, node=node, inventory=inventory())
                self.assertEqual(plan["hosts"], [host])
                self.assertIn(host, plan["title"])

    def test_a_one_node_recipe_runs_on_the_node_chosen_for_it(self):
        state = checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n1"}, local_state="missing")
        plan = self.plan(state, node="n1",
                         previews={"prepare": envelope(prepare_plan(("n1", "home-view"))),
                                   "image": envelope(image_plan((1, "ok"))), "start": envelope({"checks": []})})
        self.assertEqual(plan["title"], "Serve org/model on spark-2")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["prepare", "start"])
        self.assertEqual(plan["steps"][0]["sentence"].replace(serve.KEEP, " "), "Check the files on spark-2 and record them for this recipe; "
                                                       "nothing is copied.")
        self.assertEqual(plan["steps"][1]["command"], ["./pulsar", "start", SPEC, "--node", "spark-2"])
        # A one-node recipe off this machine pulls: whether this machine holds the image is not observed.
        plan = self.plan(state, node="n1", previews={"image": envelope(image_plan((1, "missing")))})
        image = next(step for step in plan["steps"] if step["kind"] == "image")
        self.assertTrue(image["authority"])
        self.assertEqual(image["command"], ["./pulsar", "image", "stage", SPEC, "--node", "spark-2", "--pull",
                                            "--yes"])

    def test_a_copy_of_the_image_from_this_machine_needs_no_authority(self):
        state = checked(home=HOME, local_state="ready")
        plan = self.plan(state, previews={"image": envelope(image_plan((0, "ok"), (1, "missing"), (2, "other-name")))})
        image = next(step for step in plan["steps"] if step["kind"] == "image")
        self.assertFalse(image["authority"])
        self.assertNotIn("--pull", image["command"])
        self.assertEqual(image["sentence"].replace(serve.KEEP, " "), "Copy the serving image from this machine to spark-2 and spark-3 "
                                            "(exact digest).")
        self.assertTrue(image["facts"]["copy_possible"])
        self.assertIn(("change", "Change…"), serve.choices(plan))

    def test_change_can_pull_the_image_instead_where_a_copy_is_possible_too(self):
        state = checked(home=HOME, local_state="ready")
        preview = {"image": envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok")))}
        image = next(step for step in self.plan(state, previews=preview, image_source="pull")["steps"]
                     if step["kind"] == "image")
        self.assertTrue(image["authority"])
        self.assertEqual(image["facts"], {"mode": "pull", "nodes": ["1"], "copy_possible": True})
        self.assertIn("--pull", image["command"])
        self.assertIn("--pull", image["preview"])
        # Where this machine's image was not observed, a pull is the only source and nothing is offered.
        preview = {"image": envelope(image_plan((0, "missing"), (1, "ok"), (2, "ok")))}
        plan = self.plan(state, previews=preview)
        image = next(step for step in plan["steps"] if step["kind"] == "image")
        self.assertEqual((image["facts"]["mode"], image["facts"]["copy_possible"]), ("pull", False))
        self.assertNotIn(("change", "Change…"), serve.choices(plan))

    def test_prepare_says_how_many_copies_it_takes_over_and_counts_them_as_not_copied(self):
        state = checked(home=HOME, local_state="missing")
        prepare = prepare_plan(("n0", "home-view"), ("n1", "rebind"), ("n2", "copy"))
        plan = self.plan(state, previews={"prepare": envelope(prepare)})
        step = plan["steps"][0]
        self.assertEqual(step["sentence"].replace(serve.KEEP, " "), "Copy the model files from spark-1 to spark-3 (212 GiB). "
                         "It takes over 1 copy made before the cluster's membership changed, whose files still verify; they are "
                                           "not copied again.")
        self.assertEqual(step["facts"], {"copy_to": ["n2"]})

    def test_a_copy_to_a_node_that_shares_no_cable_says_what_it_passes_through(self):
        state = checked(home=HOME, local_state="missing")
        prepare = prepare_plan(("n2", "copy"))
        prepare["actions"][0]["passes_through"] = [{"copies": "to", "node_id": "n2", "through": ["n1"]}]
        step = self.plan(state, previews={"prepare": envelope(prepare)})["steps"][0]
        self.assertEqual(step["sentence"].replace(serve.KEEP, " "), "Copy the model files from spark-1 to spark-3 "
                         "(212 GiB). Copies to spark-3 pass through spark-2.")
        # A copy with no node in between reads as before.
        prepare["actions"][0].pop("passes_through")
        step = self.plan(state, previews={"prepare": envelope(prepare)})["steps"][0]
        self.assertEqual(step["sentence"].replace(serve.KEEP, " "), "Copy the model files from spark-1 to spark-3 "
                         "(212 GiB).")

    def test_a_node_with_one_snapshots_home_still_gets_a_copy_of_the_other_snapshot(self):
        # The target's home is on n0 and the draft's files were found on n1. Every serving node needs
        # both snapshots, so n0 and n1 each get a copy too; Prepare's own plan would be refused as a
        # copy to an unapproved node otherwise.
        member = {"model_id": "org/model", "model_commit": "c" * 40, "archive": None}
        state = row(snapshots={"target": {**member, "home": HOME, "snapshot_manifest_id": "1" * 64},
                               "draft": {**member, "home": None, "snapshot_manifest_id": "2" * 64}})
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled", files={"2" * 64: ["n1"]})
        self.assertEqual([(item["snapshot"], item["kind"], item["node"]) for item in sources],
                         [("draft", "register", "n1")])
        prepare = next(step for step in self.plan(state, sources=sources)["steps"] if step["kind"] == "prepare")
        self.assertEqual(prepare["facts"], {"copy_to": ["n0", "n1", "n2"]})
        # With sizes known, the figure is a ceiling: spark-1 and spark-2 each hold one snapshot already.
        sized = serve.compose(state, everything(state), names=NAMES, inventory=inventory(), sources=sources,
                              sizes={"target": 200 * GIB, "draft": 12 * GIB})
        prepare = next(step for step in sized["steps"] if step["kind"] == "prepare")
        self.assertEqual(prepare["sentence"].replace(serve.KEEP, " "),
                         "Copy them to spark-1, spark-2 and spark-3 (up to 212 GiB each); a copy there that still "
                         "verifies is taken over, not copied again.")
        # The list's count of copies still needed says the same from saved records.
        apart = row(snapshots={"target": {**member, "home": HOME, "snapshot_manifest_id": "1" * 64},
                               "draft": {**member, "home": {**HOME, "node_id": "n1"},
                                         "snapshot_manifest_id": "2" * 64}})
        self.assertEqual(serve.nodes_needing_copies(apart, ["n0", "n1", "n2"]), ["n0", "n1", "n2"])
        self.assertEqual(serve.copies_needed(apart, ["n0", "n1", "n2"]), 3)
        together = row(snapshots={"target": {**member, "home": HOME, "snapshot_manifest_id": "1" * 64},
                                  "draft": {**member, "home": HOME, "snapshot_manifest_id": "2" * 64}})
        self.assertEqual(serve.copies_needed(together, ["n0", "n1", "n2"]), 2)
        # With both snapshots on one node, only the other nodes get copies, as before.
        state = row(snapshots={"target": {**member, "home": HOME, "snapshot_manifest_id": "1" * 64},
                               "draft": {**member, "home": None, "snapshot_manifest_id": "2" * 64}})
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled", files={"2" * 64: ["n0"]})
        prepare = next(step for step in self.plan(state, sources=sources)["steps"] if step["kind"] == "prepare")
        self.assertEqual(prepare["facts"], {"copy_to": ["n1", "n2"]})

    def test_hf_on_the_download_node_blocks_warns_or_is_not_checked(self):
        state = row()
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled")
        missing = self.plan(state, sources=sources, hf=hf(state="missing", login="unknown"))
        self.assertTrue(any(reason.startswith("Downloads to spark-1 need the hf CLI: hf CLI not found")
                            for reason in missing["blocked"]))
        self.assertTrue(missing["change_node"])
        self.assertNotIn(("go", "Go ahead"), serve.choices(missing))
        self.assertIn(("change", "Change…"), serve.choices(missing))
        rejected = self.plan(state, sources=sources, hf=hf(login="rejected"))
        self.assertEqual(rejected["blocked"], [])
        self.assertIn("the Hub rejected the hf login saved on spark-1", rejected["warnings"][0])
        unreachable = self.plan(state, sources=sources, hf=hf(login="not-reached"))
        self.assertEqual(unreachable["blocked"], [])
        self.assertEqual(unreachable["warnings"], ["hf login not checked: the Hub could not be reached from spark-1"])

    def test_restoring_names_the_free_space_and_blocks_when_it_does_not_fit(self):
        state = checked(archive_state="verified")
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="configured")
        restore = {"kind": "pulsar-restore-plan", "selected_node": "n0", "total_bytes": 212 * GIB,
                   "destination_space": {"available": 1400 * GIB}}
        plan = self.plan(state, sources=sources, previews={"restore:None": envelope(restore)})
        self.assertIn("Restore the model files from the archive to spark-1 (212 GiB; 1.37 TiB free there).",
                      plan["steps"][0]["sentence"].replace(serve.KEEP, " "))
        self.assertFalse(plan["steps"][0]["projected"])
        restore["destination_space"]["available"] = 100 * GIB
        plan = self.plan(state, sources=sources, previews={"restore:None": envelope(restore)})
        self.assertIn("spark-1 has 100 GiB free; restoring the model files needs 212 GiB.", plan["blocked"])
        # A copy route that cannot be proven makes Restore's own plan ineligible: the plan says so.
        restore.update(destination_space={"available": 1400 * GIB}, eligible=False,
                       blockers=["n2: no proven route through the neighbours"])
        plan = self.plan(state, sources=sources, previews={"restore:None": envelope(restore)})
        self.assertIn("Restoring the model files to spark-1 cannot run: spark-3: no proven route through the "
                      "neighbours.", plan["blocked"])
        self.assertNotIn(("go", "Go ahead"), serve.choices(plan))

    def test_start_blockers_no_step_resolves_block_the_plan_and_unrun_checks_are_said(self):
        state = checked(home=HOME, local_state="ready")
        checks = [{"id": "image", "outcome": "pass"}, {"id": "port", "outcome": "fail"},
                  {"id": "preflight", "outcome": "not_run"}]
        plan = self.plan(state, previews={"start": start_blocked("port_in_use", checks=checks)})
        # Nothing in the way to stop: the busy port blocks.
        self.assertEqual(plan["blocked"], ["port_in_use found."])
        # Its unrun checks make Start an estimate until it runs.
        self.assertEqual(plan["projected"], [0])
        plan = self.plan(state, live=other_running(), previews={"start": start_blocked("port_in_use")})
        self.assertEqual(plan["blocked"], [])

    def test_a_memory_warning_the_dry_run_accepted_is_said_before_approval(self):
        state = checked(home=HOME, local_state="ready")
        checks = [{"id": "memory", "outcome": "info", "node": None,
                   "message": "below the recommended headroom; accepted for the dry run"}]
        plan = self.plan(state, live=other_running(), previews={"start": start_blocked("port_in_use", checks=checks)})
        self.assertEqual(plan["blocked"], [])
        self.assertIn("Start's dry run found free memory below the recommended headroom.", plan["warnings"][0])
        self.assertIn("Warning: Start's dry run found free memory", " ".join(serve.render(plan, width=80).split()))
        self.assertIn("Warning: Start's dry run found free memory", " ".join(serve.decision(plan, width=32).split()))
        for step in plan["steps"]:
            self.assertNotIn("--accept-memory-warn", step["command"])

    def test_a_partly_running_service_of_this_recipe_is_removed_as_its_own_step(self):
        state = checked(home=HOME, local_state="ready")
        plan = self.plan(state, live=inventory((SPEC, "partial", ["head", "w1"])))
        self.assertEqual(plan["steps"][0]["sentence"].replace(serve.KEEP, " "),
                         "Remove the containers of org/model, which is partly running, on spark-1 and spark-2; "
                         "Start does not replace a service. Model files are kept.")

    def test_shown_commands_preserve_full_ids_options_and_quoted_paths(self):
        catalog = [{"spec_id": SPEC}, {"spec_id": OTHER}]
        collision = catalog + [{"spec_id": SPEC[:12] + "c" * 52}]
        for words, entries in (
                (["start", SPEC], collision), (["stop", SPEC], collision),
                (["model", "purge", SPEC, "--yes"], catalog),
                (["model", "remove", SPEC, "--plan"], catalog),
                (["model", "move", "--manifest", "/model files/a'b.json", "--node", OTHER], catalog),
                (["start", SPEC, "--spec-file", "a b.json"], catalog),
                (["status", SPEC, "--json"], catalog), (["start", SPEC], [])):
            command = ["./pulsar", *words]
            with self.subTest(words=words):
                self.assertEqual(shlex.split(serve.shown(command, entries)), command)
        args = ["./pulsar", "models", "check", "--node", OTHER, SPEC]
        self.assertEqual(shlex.split(serve.shown(args, catalog)), [*args[:-1], SPEC[:12]])
        self.assertEqual(args[-1], SPEC)

    def test_the_outcome_names_commands_by_prefix_where_their_human_mode_takes_one(self):
        state = row()
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled")
        plan = self.plan(state, live=other_running(), sources=sources, hf=HF_OK,
                         previews={"image": envelope(image_plan((0, "missing"), (1, "ok"), (2, "missing")))})
        self.assertEqual([step["shown"] for step in plan["steps"]], [
            f"./pulsar model acquire {SPEC[:12]} --node spark-1 --yes", f"./pulsar model prepare {SPEC[:12]} --yes",
            f"./pulsar image stage {SPEC} --pull --yes", f"./pulsar stop {OTHER[:12]}",
            f"./pulsar start {SPEC[:12]}"])

    def test_unknown_is_not_absent(self):
        state = checked(home=HOME, local_state="ready")
        plan = self.plan(state, live=inventory(unobserved=("w1",)))
        self.assertTrue(any("did not observe spark-2" in reason for reason in plan["blocked"]))
        plan = self.plan(state, inventory=None, inventory_error="exit 3")
        self.assertTrue(plan["blocked"][0].startswith("Running services could not be checked: exit 3."))
        plan = self.plan(state, unanswered=["n2"])
        self.assertTrue(plan["blocked"][0].startswith("spark-3 did not answer the last cluster check"))
        self.assertNotIn(("go", "Go ahead"), serve.choices(plan))

    def test_a_recipe_running_on_other_machines_than_the_ones_chosen_says_so(self):
        elsewhere = ("org/model already runs on {running}, not on {chosen}. A recipe runs as one service: to serve "
                     "it on {chosen}, stop it first with Running services… → Stop…, then serve it again. Restart… "
                     "there starts it again where it runs.")
        one = checked(home=HOME, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1})
        two = checked(home=HOME, local_state="ready", geometry={"nodes": 2, "tp": 2, "pp": 1})
        cases = (
            # One node: another machine, then the one it runs on.
            (one, ["w1"], "n2", elsewhere.format(running="spark-2", chosen="spark-3")),
            (one, ["w1"], "n1", "org/model is already running on spark-2."),
            # A pair: other machines, the same machines in the other role order, then the same order.
            (two, ["w1", "w2"], "n0,n2", elsewhere.format(running="spark-2 and spark-3", chosen="spark-1 and spark-3")),
            (two, ["w1", "w2"], "n2,n1", elsewhere.format(running="spark-2 and spark-3", chosen="spark-3 and spark-2")),
            (two, ["w1", "w2"], "n1,n2", "org/model is already running on spark-2 and spark-3."),
        )
        for state, keys, node, expected in cases:
            with self.subTest(node=node):
                plan = self.plan(state, node=node, live=inventory((SPEC, "running", keys)))
                self.assertEqual(plan["already"], expected)
                self.assertEqual(serve.choices(plan), [("cancel", "Cancel"), ("details", "Details")])
                for width in (80, 60):
                    text = serve.render(plan, width=width)
                    self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)
                    self.assertEqual("Nothing to do." in " ".join(text.split()), not plan.get("elsewhere"), text)

    def test_a_running_recipe_has_nothing_to_do_and_leftovers_are_their_own_step(self):
        state = checked(home=HOME, local_state="ready")
        plan = self.plan(state, live=inventory((SPEC, "running", ["head", "w1", "w2"])))
        self.assertEqual(plan["already"], "org/model is already running on spark-1, spark-2 and spark-3.")
        self.assertEqual(serve.choices(plan), [("cancel", "Cancel"), ("details", "Details")])
        plan = self.plan(state, live=inventory((SPEC, "stale", ["head", "w1", "w2"])),
                         previews={"start": start_blocked("service_exists")})
        self.assertEqual([step["kind"] for step in plan["steps"]], ["stop", "start"])
        self.assertTrue(plan["steps"][0]["authority"])
        self.assertIn("Remove the exited containers of org/model", plan["steps"][0]["sentence"].replace(serve.KEEP, " "))
        self.assertEqual(plan["stopped"], [])

    def test_what_cannot_be_stopped_blocks_and_gpu_processes_are_noted(self):
        state = checked(home=HOME, local_state="ready")
        live = other_running()
        live["services"][0]["safe_to_stop"] = False
        live["unmanaged_gpu_processes"] = [{"node": "head", "pid": 7, "process_name": "/usr/bin/xorg",
                                            "used_memory_mib": 100}]
        plan = self.plan(state, live=live)
        self.assertEqual([step["kind"] for step in plan["steps"]], ["start"])
        self.assertTrue(any("no Stop offered" in reason for reason in plan["blocked"]))
        self.assertTrue(any("GPU process xorg" in note for note in plan["notes"]))

    def test_switch_stops_the_service_it_leaves_directly_before_start_wherever_it_runs(self):
        # The new recipe serves on spark-3 alone; the old one runs on spark-1 only.
        state = checked(home={**HOME, "node_id": "n2"}, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1})
        live = inventory((OTHER, "running", ["head"]))
        plan = self.plan(state, node="n2", live=live, stop=OTHER, previews={"start": envelope({"checks": []})})
        self.assertEqual([step["kind"] for step in plan["steps"]], ["stop", "start"])
        stop = plan["steps"][0]
        self.assertEqual(stop["facts"], {"conf": OTHER, "requested": True})
        self.assertTrue(stop["authority"])
        self.assertEqual(stop["command"], ["./pulsar", "stop", OTHER])
        self.assertIn("you are switching from it", stop["sentence"])
        self.assertEqual([item["conf"] for item in plan["stopped"]], [OTHER])
        self.assertIn("org/other keeps serving until step 1.", " ".join(serve.footer(plan)))
        # Without the switch, nothing on spark-1 is in its way.
        self.assertEqual([step["kind"] for step in self.plan(state, node="n2", live=live,
                                                             previews={"start": envelope({"checks": []})})["steps"]],
                         ["start"])
        # One that cannot be stopped blocks the plan; one no longer seen is only noted.
        live["services"][0]["safe_to_stop"] = False
        self.assertIn("which you are switching from", " ".join(self.plan(state, node="n2", live=live,
                                                                        stop=OTHER)["blocked"]))
        self.assertIn("was not seen just now", " ".join(self.plan(state, node="n2", live=inventory(),
                                                                 stop=OTHER)["notes"]))
        self.assert_no_unapproved_authority(plan)

    def test_switch_does_not_waive_a_port_refusal_with_a_stop_on_another_machine(self):
        # org/other runs on spark-1 only. Stopping it frees no port on spark-3, so Start's
        # port refusal there must stay in the plan.
        state = checked(home={**HOME, "node_id": "n2"}, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1})
        live = inventory((OTHER, "running", ["head"]))
        blocked = self.plan(state, node="n2", live=live, stop=OTHER,
                            previews={"start": start_blocked("port_in_use")})
        self.assertEqual([step["kind"] for step in blocked["steps"]], ["stop", "start"])
        self.assertEqual(blocked["blocked"], ["port_in_use found."])
        # A Stop of a service on the serving machine still answers the busy port.
        live = inventory((OTHER, "running", ["w2"]))
        waived = self.plan(state, node="n2", live=live, stop=OTHER,
                           previews={"start": start_blocked("port_in_use")})
        self.assertEqual(waived["blocked"], [])

    def test_restart_is_stop_then_start_of_the_same_recipe_on_the_same_nodes(self):
        state = checked(home=HOME, local_state="missing")
        live = inventory((SPEC, "running", ["head", "w1", "w2"]), (OTHER, "running", ["w2"]))
        plan = self.plan(state, live=live, restart=True)
        self.assertEqual(plan["title"], "Restart org/model on spark-1, spark-2 and spark-3")
        decision = " ".join(serve.decision(plan, width=32).split())
        self.assertIn(plan["title"], decision)
        self.assertIn("Stop org/model on spark-1, spark-2 and spark-3", decision)
        self.assertIn("Step 2 is an estimate", decision)
        self.assertEqual(plan["blocked"], [])
        # Nothing else: no copies even though the saved records say files are missing.
        self.assertEqual([step["kind"] for step in plan["steps"]], ["stop", "start"])
        self.assertEqual(plan["steps"][0]["command"], ["./pulsar", "stop", SPEC])
        self.assertEqual(plan["steps"][1]["command"], ["./pulsar", "start", SPEC])
        self.assertEqual(plan["coexisting"], [OTHER])
        self.assertEqual(serve.choices(plan), [("cancel", "Cancel"), ("go", "Go ahead"), ("details", "Details")])
        self.assertEqual(plan["stopped"][0]["restart"], ["./pulsar", "start", SPEC])
        self.assertEqual(serve.preview_requests(state, everything(state), names=NAMES, node=None, sources=[],
                                                files_scanned=True, source=None, restart=True), [])
        self.assert_no_unapproved_authority(plan)

    def test_restart_matches_each_role_by_machine_id_when_hostnames_repeat(self):
        names = NodeNames({"n0": "same", "n1": "same", "n2": "spark-3"}, NAMES.order)
        for count, requested, keys, allowed in (
                (1, "n1", ["head"], False),
                (1, "n1", ["w1"], True),
                (2, "n0,n1", ["head", "w1"], True),
                (2, "n0,n1", ["w1", "head"], False),
                (2, "n0,n1", ["head"], False),
                (2, "n0,n0", ["head", "head"], False)):
            with self.subTest(requested=requested, observed=keys):
                state = checked(home=HOME, local_state="ready", geometry={"nodes": count, "tp": count, "pp": 1})
                live = inventory((SPEC, "running", keys))
                live["nodes"]["head"]["hostname"] = live["nodes"]["w1"]["hostname"] = "same"
                plan = serve.compose(state, everything(state), names=names, node=requested, inventory=live, restart=True)
                self.assertEqual(not plan["blocked"], allowed, plan["blocked"])
                self.assertEqual(("go", "Go ahead") in serve.choices(plan), allowed)

    def test_restart_refuses_other_nodes_a_modified_recipe_or_nothing_running(self):
        state = checked(home=HOME, local_state="ready")
        moved = self.plan(state, live=inventory((SPEC, "running", ["w1", "w2", "head"])), restart=True)
        self.assertIn("but Start serves it on spark-1, spark-2 and spark-3", moved["blocked"][0])
        modified = self.plan(state, live=inventory((SPEC, "running", ["head", "w1", "w2"], False)), restart=True)
        self.assertIn("modified recipe", " ".join(modified["blocked"]))
        gone = self.plan(state, live=inventory(), restart=True)
        self.assertIn("nothing to restart", gone["blocked"][0])
        for plan in (moved, modified, gone):
            self.assertNotIn(("go", "Go ahead"), serve.choices(plan))

    def test_a_key_is_named_where_it_is_set(self):
        plan = self.plan(checked(home=HOME, local_state="ready"), api_key="this checkout's .env file")
        self.assertIn("The API will require the key set in this checkout's .env file.",
                      plan["steps"][-1]["sentence"].replace(serve.KEEP, " "))
        unknown = self.plan(checked(home=HOME, local_state="ready"), api_key=serve.KEY_FROM_EXPRESSION)
        sentence = unknown["steps"][-1]["sentence"].replace(serve.KEEP, " ")
        self.assertIn("Whether the API will require a key is not known", sentence)
        self.assertNotIn("without a key", sentence)
        self.assertNotIn("will require the key set", sentence)

    def test_the_screen_fits_80_60_and_44_columns(self):
        state = row()
        sources = serve.file_sources(state, serving=["n0", "n1", "n2"], order=NAMES.order,
                                     archive_location="disabled")
        plan = self.plan(state, live=other_running(), sources=sources, hf=hf(login="rejected"),
                         previews={"image": envelope(image_plan((0, "missing"), (1, "ok"), (2, "missing")))})
        for width in (80, 60, 44):
            with self.subTest(width=width):
                text = serve.render(plan, width=width)
                self.assertTrue(all(len(line) <= width for line in text.splitlines()))
        self.assertLessEqual(len(serve.render(plan, width=80).splitlines()) + 1 + len(serve.choices(plan)) + 5, 34)


class PrepareThatOnlyRecords(unittest.TestCase):
    """A Prepare whose preview copies nothing still runs when it would record a copy for this recipe."""
    plan = Compose.plan
    BIND = ("Check the files on spark-2 and record them for this recipe; nothing is copied. spark-2 already holds "
            "them as another recipe's prepared copy, which this recipe will share.")

    def one_node(self, *actions, set_plan=False, start=None):
        state = checked(home=HOME, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1})
        document = prepare_plan(*actions)
        if set_plan:
            document = {"kind": "pulsar-preparation-set-plan", "eligible": True, "snapshots": [document]}
        previews = {"prepare": envelope(document), "image": envelope(image_plan((1, "ok")))}
        if start is not None:
            previews["start"] = start
        return self.plan(state, node="n1", previews=previews)

    def test_a_bind_keeps_the_step_and_says_the_copy_is_shared(self):
        for set_plan in (False, True):
            with self.subTest(set_plan=set_plan):
                plan = self.one_node(("n1", "bind"), set_plan=set_plan)
                self.assertEqual([step["kind"] for step in plan["steps"]], ["prepare", "start"])
                prepare = plan["steps"][0]
                self.assertEqual(prepare["sentence"], self.BIND)
                self.assertEqual(prepare["changes"], "records only")
                self.assertEqual(prepare["command"][-1], "--yes")

    def test_start_refused_until_prepare_records_the_copy_is_not_a_blocker(self):
        plan = self.one_node(("n1", "bind"), start=start_blocked("model_files_not_ready"))
        self.assertEqual(plan["blocked"], [])
        self.assertIn(("go", "Go ahead"), serve.choices(plan))
        # Without the Prepare step that refusal would be the plan's blocker.
        dropped = self.one_node(("n1", "reuse"), start=start_blocked("model_files_not_ready"))
        self.assertEqual(dropped["blocked"], ["model_files_not_ready found."])

    def test_every_action_that_writes_a_record_keeps_the_step(self):
        for action in ("home-view", "bind", "rebind", "adopt", "copy"):
            with self.subTest(action=action):
                plan = self.one_node(("n1", action))
                self.assertEqual(plan["steps"][0]["kind"], "prepare")

    def test_only_reuse_writes_nothing_so_its_step_goes(self):
        plan = self.one_node(("n1", "reuse"))
        self.assertEqual([step["kind"] for step in plan["steps"]], ["start"])

    def test_the_bind_sentence_renders_at_80_and_60_columns(self):
        plan = self.one_node(("n1", "bind"))
        for width in (80, 60):
            with self.subTest(width=width):
                text = serve.render(plan, width=width)
                self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)
                self.assertIn(f"1. {self.BIND}", " ".join(text.split()))


def foreign(key, state="stale", running=False, name="vllm-port80"):
    """A container Pulsar did not start on node KEY, as the inventory reports one; RUNNING is
    what the inventory observed for its rank (left out when None)."""
    rank = {"rank": None, "node": key, "container_name": name, "stale": state == "stale",
            **({"running": running} if running is not None else {})}
    return {"service_id": f"unknown:{key}:{name}", "conf": None, "profile": None, "state": state,
            "ownership": "unknown", "safe_to_stop": False, "container_name": name, "ranks": [rank],
            "reasons": ["unknown vLLM container (read-only)"]}


class ForeignContainers(unittest.TestCase):
    """A container Pulsar did not start on a serving node blocks the plan unless all of it has exited."""
    NOTE = ("On spark-1: vllm-port80 · exited containers · not started by Pulsar · read-only; they hold no port or "
            "GPU memory. The plan leaves them alone; Start checks the port and memory itself.")
    plan = Compose.plan

    def one_node(self, *services, node="n0"):
        document = inventory()
        document["services"] = list(services)
        state = checked(home=HOME, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1})
        return self.plan(state, node=node, live=document)

    def test_a_plan_that_only_gets_the_model_ready_names_none_of_them_and_is_not_blocked(self):
        # Nothing starts, so neither exited nor running containers on its node matter to it.
        state = checked(home=HOME, local_state="missing", geometry={"nodes": 1, "tp": 1, "pp": 1})
        prepare = {"prepare": envelope(prepare_plan(("n1", "copy")))}
        for service in (foreign("w1"), foreign("w1", state="running", running=True)):
            with self.subTest(state=service["state"]):
                document = inventory()
                document["services"] = [service]
                document["unmanaged_gpu_processes"] = [{"node": "w1", "pid": 7, "process_name": "p",
                                                        "used_memory_mib": 512}]
                plan = self.plan(state, node="n1", live=document, ready_only=True, previews=prepare)
                self.assertEqual([step["kind"] for step in plan["steps"]], ["prepare"])
                self.assertEqual(plan["blocked"], [])
                self.assertFalse(any("not started by Pulsar" in note for note in plan["notes"]), plan["notes"])
                self.assertIn(("ready", "Go ahead"), serve.choices(plan))
                # The plan that also starts it still names them.
                full = self.plan(state, node="n1", live=document, previews=prepare)
                self.assertTrue(any("vllm-port80" in line for line in full["notes"] + full["blocked"]))

    def test_exited_containers_on_the_serving_node_are_a_note_and_the_plan_runs(self):
        plan = self.one_node(foreign("head"))
        self.assertEqual(plan["blocked"], [])
        self.assertIn(self.NOTE, plan["notes"])
        self.assertIn(("go", "Go ahead"), serve.choices(plan))
        # A stopped state with every container observed not running is the same.
        self.assertEqual(self.one_node(foreign("head", state="stopped"))["blocked"], [])

    def test_a_running_container_blocks_as_before(self):
        plan = self.one_node(foreign("head", state="running", running=True))
        self.assertEqual(plan["blocked"], ["On spark-1: vllm-port80 · running · not started by Pulsar · read-only. "
                                           "Pulsar cannot stop it from this plan."])
        self.assertNotIn(("go", "Go ahead"), serve.choices(plan))

    def test_unknown_is_not_exited_so_it_blocks(self):
        for service in (foreign("head", state="unknown"), foreign("head", running=None),
                        foreign("head", state="degraded"), {**foreign("head"), "ranks": []},
                        # The inventory's state says exited, but a container was seen running.
                        foreign("head", running=True)):
            with self.subTest(state=service["state"], ranks=service["ranks"]):
                plan = self.one_node(service)
                self.assertEqual(len(plan["blocked"]), 1 if service["ranks"] else 0, plan["blocked"])
                self.assertFalse(any("leaves them alone" in note for note in plan["notes"]))

    def test_containers_on_a_node_the_plan_does_not_use_are_not_named(self):
        plan = self.one_node(foreign("w1"), foreign("w2", state="running", running=True))
        self.assertEqual(plan["blocked"], [])
        self.assertFalse(any("vllm-port80" in note for note in plan["notes"]))

    def test_a_two_node_plan_names_the_node_it_shares_with_them(self):
        document = inventory()
        document["services"] = [foreign("w1")]
        state = checked(home=HOME, local_state="ready", geometry={"nodes": 2, "tp": 2, "pp": 1})
        plan = self.plan(state, live=document)
        self.assertEqual(plan["blocked"], [])
        self.assertIn(self.NOTE.replace("spark-1", "spark-2"), plan["notes"])
        document["services"] = [foreign("w1", state="running", running=True)]
        self.assertEqual(len(self.plan(state, live=document)["blocked"]), 1)

    def test_the_note_renders_at_80_and_60_columns(self):
        plan = self.one_node(foreign("head"))
        for width in (80, 60):
            with self.subTest(width=width):
                text = serve.render(plan, width=width)
                self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)
                self.assertIn(self.NOTE, " ".join(text.split()))
                self.assertNotIn("Blocked", text)


class ReviewedFiles(unittest.TestCase):
    def setUp(self):
        self.plan = {"spec_id": SPEC, "membership": {"id": "a" * 64}, "serving": ["n1", "n0"],
                     "file_sets": {"target": {"manifest": "e" * 64}, "draft": {"manifest": "f" * 64}}}
        self.step = {"kind": "prepare", "projected": False}
        parts = [{**prepare_plan(("n1", "home-view"), ("n0", "copy")), "snapshot": name, "spec_id": SPEC,
                  "topology_id": "a" * 64, "snapshot_manifest_id": item["manifest"]}
                 for name, item in self.plan["file_sets"].items()]
        self.preview = {"kind": "pulsar-preparation-set-plan", "spec_id": SPEC, "eligible": True, "snapshots": parts}

    def test_preparation_matches_each_manifest_and_role_including_the_draft(self):
        self.assertRegex(serve.storage_review(self.plan, self.step, self.preview), "^[a-f0-9]{64}$")
        target, draft = self.preview["snapshots"]
        for parts in ([target], [target, target], [target, dict(draft, snapshot_manifest_id="e" * 64)],
                      [target, dict(draft, topology_id="b" * 64)], [target, dict(draft, spec_id=OTHER)],
                      [target, dict(draft, eligible=False)], [target, dict(draft, actions=draft["actions"][::-1])]):
            with self.subTest(parts=parts), self.assertRaises(ValueError):
                serve.storage_review(self.plan, self.step, dict(self.preview, snapshots=parts))

    def test_a_projected_copy_cannot_take_over_or_share_a_copy_instead(self):
        self.step["projected"] = True
        for action in ("bind", "rebind", "adopt", "unknown"):
            self.preview["snapshots"][1]["actions"][1]["action"] = action
            with self.subTest(action=action), self.assertRaises(ValueError):
                serve.storage_review(self.plan, self.step, self.preview)

    def test_restore_binds_archive_and_destination_to_the_named_file_set(self):
        step = {"kind": "restore", "snapshot": "draft", "facts": {"node": "n1"}}
        proposal = {"kind": "pulsar-restore-plan", "archive_root": "/fixture/archive", "selected_node": "n1",
                    "snapshot_manifest_id": "f" * 64, "total_bytes": 10, "destination_space": {"available": 100}}
        stamp = serve.storage_review(self.plan, step, proposal)
        for changed in ({"archive_root": "/fixture/other"}, {"destination_space": {"available": 5}}):
            self.assertNotEqual(serve.storage_review(self.plan, step, {**proposal, **changed}), stamp)
        for changed in ({"archive_root": ""}, {"selected_node": "n0"}, {"snapshot_manifest_id": "e" * 64}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                serve.storage_review(self.plan, step, {**proposal, **changed})


class CheckStep(unittest.TestCase):
    """A step's own preview, run when its turn comes, against the approved plan."""

    def plan(self, *steps, **fields):
        return {"kind": serve.PLAN_KIND, "spec_id": SPEC, "model_id": "org/model", "serving": ["n0", "n1", "n2"],
                "hosts": ["spark-1", "spark-2", "spark-3"], "steps": list(steps), "stopped": [], **fields}

    def step(self, step_kind, **facts):
        return {"kind": step_kind, "facts": facts, "sentence": f"{step_kind}.", "authority": step_kind == "stop",
                "command": ["./pulsar"], "preview": ["./pulsar"]}

    def test_one_review_covers_the_exact_ordered_group_immediately_before_start(self):
        stop = self.step("stop", conf=OTHER, requested=True)
        own = self.step("stop", conf=SPEC)
        start = self.step("start")
        self.assertEqual(serve.stop_request(self.plan(self.step("prepare"), own, stop, start)),
                         ["switch", SPEC, OTHER])
        self.assertEqual(serve.stop_request(self.plan(own, start, restart=True)), ["restart", SPEC])
        self.assertEqual(serve.stop_request(self.plan(own, start)), ["blocker", SPEC])
        for plan in (self.plan(own, start, ready_only=True), self.plan(own, own, start),
                     self.plan(own, self.step("prepare"), stop, start), self.plan(stop),
                     self.plan(stop, start, restart=True), self.plan(own, start, blocked=["refused"])):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                serve.stop_request(plan)

    def check(self, plan, preview, rc=0, index=0):
        catalog = [{"spec_id": SPEC, "model_id": "org/model", "geometry": {"nodes": 3}},
                   {"spec_id": OTHER, "model_id": "org/other", "geometry": {"nodes": 3}}]
        return serve.check_step(plan, index, preview, rc, names=NAMES, entries=catalog)

    def test_found_files_hold_only_when_downloads_own_plan_reuses_them(self):
        plan = self.plan(self.step("register", kind="register", node="n2"))
        reuse = envelope({"kind": "pulsar-acquisition-plan", "action": "reuse", "home": {"node_id": "n2"}})
        self.assertEqual(self.check(plan, reuse), ("same", ""))
        fetch = envelope({"kind": "pulsar-acquisition-plan", "selected_node": "n2"})
        verdict, reason = self.check(plan, fetch)
        self.assertEqual(verdict, "differs")
        self.assertIn("Download would fetch them from Hugging Face instead", reason)

    def test_a_download_that_finds_files_or_another_node_differs(self):
        plan = self.plan(self.step("download", kind="download", node="n0"))
        self.assertEqual(self.check(plan, envelope({"kind": "pulsar-acquisition-plan", "selected_node": "n0"})),
                         ("same", ""))
        self.assertEqual(self.check(plan, envelope({"kind": "pulsar-acquisition-plan", "action": "reuse",
                                                    "home": {"node_id": "n1"}}))[0], "differs")
        self.assertEqual(self.check(plan, envelope({"kind": "pulsar-acquisition-plan", "selected_node": "n1"}))[0],
                         "differs")
        self.assertEqual(self.check(plan, envelope(error={"message": "cannot resolve source"}), rc=1),
                         ("blocked", "cannot resolve source"))

    def test_a_restore_to_another_node_differs(self):
        plan = self.plan(self.step("restore", kind="restore", node="n0"))
        self.assertEqual(self.check(plan, envelope({"kind": "pulsar-restore-plan", "selected_node": "n0"})),
                         ("same", ""))
        self.assertEqual(self.check(plan, envelope({"kind": "pulsar-restore-plan", "selected_node": "n2"}))[0],
                         "differs")
        blocked = {"kind": "pulsar-restore-plan", "selected_node": "n0", "eligible": False,
                   "blockers": ["n0: no proven route"]}
        self.assertEqual(self.check(plan, envelope(blocked)), ("blocked", "spark-1: no proven route"))

    def test_prepare_that_is_blocked_or_copies_to_an_unlisted_node_stops_the_run(self):
        plan = self.plan(self.step("prepare", copy_to=["n1"]))
        self.assertEqual(self.check(plan, envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"),
                                                                ("n2", "reuse")))), ("same", ""))
        verdict, reason = self.check(plan, envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"),
                                                                 ("n2", "copy"))))
        self.assertEqual((verdict, reason), ("differs", "it would also copy the files to spark-3"))
        detail = {"code": "pinned", "message": "n2: existing prepared copy is pinned or referenced",
                  "fix": "unpin the prepared copies first", "node_id": "n2"}
        verdict, reason = self.check(plan, envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"),
                                                                 ("n2", "copy"), eligible=False, details=[detail])))
        self.assertEqual(verdict, "blocked")

    def test_a_folder_no_record_names_stops_the_run_and_points_to_look_for_model_files(self):
        # D7: Serve and Get ready never take such a folder over; they stop and name the choice that does.
        from model_library.node import UNRECORDED_DESTINATION_FIX
        plan = self.plan(self.step("prepare", copy_to=["n1"]))
        self.assertNotIn("--adopt-unrecorded", plan["steps"][0]["command"] + plan["steps"][0]["preview"])
        detail = {"code": "unrecorded-destination", "message": "n1: a folder already exists", "node_id": "n1",
                  "path": "/fixture/views/" + "ab" * 32, "fix": UNRECORDED_DESTINATION_FIX}
        verdict, reason = self.check(plan, envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"),
                                                                 eligible=False, details=[detail])))
        self.assertEqual(verdict, "blocked")
        self.assertIn("Models… → Register existing model files…", reason)
        self.assertNotIn("--adopt-unrecorded", reason)

    def test_the_image_is_skipped_when_already_there_and_differs_when_staged_elsewhere(self):
        plan = self.plan(self.step("image", mode="copy", nodes=["1"]))
        self.assertEqual(self.check(plan, envelope(image_plan((0, "ok"), (1, "missing")))), ("same", ""))
        self.assertEqual(self.check(plan, envelope(image_plan((0, "ok"), (1, "ok"))))[0], "skip")
        self.assertEqual(self.check(plan, envelope(image_plan((0, "missing"), (1, "missing"))))[0], "differs")
        pulled = envelope(image_plan((0, "ok"), (1, "missing"), mode="pull-exact-digest"))
        self.assertEqual(self.check(plan, pulled)[0], "differs")

    def test_stop_finds_what_runs_now(self):
        plan = self.plan(self.step("stop", conf=OTHER))
        self.assertEqual(self.check(plan, other_running()), ("same", ""))
        self.assertEqual(self.check(plan, inventory())[0], "skip")
        third = "ef" * 32
        both = inventory((OTHER, "running", ["head", "w1", "w2"]), (third, "running", ["w2"]))
        verdict, reason = self.check(plan, both)
        self.assertEqual(verdict, "differs")
        self.assertIn("the plan did not say to stop it", reason)
        self.assertEqual(self.check(plan, None)[0], "blocked")

    def test_a_service_switched_from_is_found_wherever_it_runs(self):
        # A one-node recipe on spark-3; the service switched from runs on spark-1 only.
        plan = {**self.plan(self.step("stop", conf=OTHER, requested=True)), "serving": ["n2"]}
        self.assertEqual(self.check(plan, inventory((OTHER, "running", ["head"]))), ("same", ""))
        self.assertEqual(self.check(plan, inventory()), ("skip", "it no longer runs"))

    def test_a_restart_does_not_count_what_ran_beside_it_as_new(self):
        third = "ef" * 32
        plan = {**self.plan(self.step("stop", conf=SPEC, requested=True)), "coexisting": [OTHER]}
        beside = inventory((SPEC, "running", ["head", "w1", "w2"]), (OTHER, "running", ["w2"]))
        self.assertEqual(self.check(plan, beside), ("same", ""))
        arrived = inventory((SPEC, "running", ["head", "w1", "w2"]), (third, "running", ["w2"]))
        self.assertEqual(self.check(plan, arrived)[0], "differs")


class Outcome(unittest.TestCase):
    def plan(self, **fields):
        steps = [{"kind": "prepare", "sentence": "Copy them to spark-2 (212 GiB each).", "authority": False},
                 {"kind": "stop", "sentence": "Stop org/other on spark-1. Its model files are kept.",
                  "authority": True},
                 {"kind": "start", "sentence": "Start the service and wait until it answers. This can take "
                                               "several minutes.", "authority": False}]
        return {"kind": serve.PLAN_KIND, "spec_id": SPEC, "model_id": "org/model", "hosts": ["spark-1", "spark-2"],
                "serving": ["n0", "n1"], "steps": steps, "ready_only": False,
                "stopped": [{"conf": OTHER, "name": "org/other", "hosts": ["spark-1"], "in_catalog": True,
                             "node": None}], **fields}

    def test_prepared_inspection_requires_each_exact_revision_and_one_match_per_manifest(self):
        sets = {name: {"manifest": manifest, "model": "org/" + name, "revision": "a" * 40}
                for name, manifest in (("target", "b" * 64), ("draft", "d" * 64))}
        plan = self.plan(file_sets=sets, ready_only=True)
        target, draft = [{"snapshot_manifest_id": item["manifest"], "model_id": item["model"],
                          "model_commit": item["revision"]} for item in sets.values()]
        self.assertEqual(serve.prepared_files(plan, {"snapshots": [draft, target]}), ["b" * 64, "d" * 64])
        for changed in ([], [target], [target, draft, draft], [target, dict(draft, model_id="org/other")],
                        [dict(target, model_commit="e" * 40), draft]):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                serve.prepared_files(plan, {"snapshots": changed})

    def test_a_finished_plan_names_the_commands_that_ran(self):
        text, choices = serve.outcome(self.plan(), done=3, ran=["./pulsar model prepare abababababab --yes",
                                                                "./pulsar stop cdcdcdcdcdcd",
                                                                "./pulsar start abababababab"], width=80)
        flat = " ".join(text.split())
        self.assertIn("✓ Serving: org/model started on spark-1 and spark-2.", flat)
        self.assertIn("Same as: ./pulsar model prepare abababababab --yes ./pulsar stop cdcdcdcdcdcd ./pulsar start "
                      "abababababab", flat)
        self.assertEqual(choices, [("back", "Back")])

    def test_a_failed_start_after_the_stop_says_nothing_is_serving_and_offers_the_old_service(self):
        text, choices = serve.outcome(self.plan(), done=2, failed=2, rc=1, stopped_ran=True, width=80)
        flat = " ".join(text.split())
        self.assertIn("✗ Step 3 did not finish: Start the service and wait until it answers.", flat)
        self.assertIn("Nothing is serving now: org/other was stopped before Start.", flat)
        self.assertEqual(choices, [("restart:0", "Start org/other again"), ("back", "Back")])

    def test_a_failed_copy_leaves_the_service_running(self):
        text, choices = serve.outcome(self.plan(), done=0, failed=0, rc=1, width=80)
        flat = " ".join(text.split())
        self.assertIn("Still serving: org/other; the plan stopped before stopping it.", flat)
        self.assertIn("Choose Serve a model… again to plan from the state as it is now", flat)

    def test_an_interrupted_start_after_the_stop_does_not_claim_nothing_serves(self):
        text, choices = serve.outcome(self.plan(), done=2, failed=2, rc=130, stopped_ran=True, width=80)
        flat = " ".join(text.split())
        self.assertIn("org/other was stopped before Start. Whether this model's service started is not confirmed.",
                      flat)
        self.assertNotIn("Nothing is serving now", flat)
        self.assertNotIn(("restart:0", "Start org/other again"), choices)

    def test_a_failed_stop_after_another_does_not_say_what_still_runs(self):
        plan = self.plan()
        plan["steps"].insert(2, {"kind": "stop", "sentence": "Stop org/third on spark-2. Its model files are kept.",
                                 "authority": True})
        text, _ = serve.outcome(plan, done=2, failed=2, rc=1, stopped_ran=True, width=80)
        self.assertIn("whether the one this step stops still runs is not confirmed", " ".join(text.split()))

    def test_an_interrupted_step_is_inspected_before_any_retry(self):
        text, choices = serve.outcome(self.plan(), done=0, failed=0, rc=130, width=80)
        self.assertIn("Its outcome is not confirmed; inspect before retrying.", " ".join(text.split()))
        self.assertEqual(choices, [("inspect", "Check its files now (read-only)"), ("back", "Back")])
        _, choices = serve.outcome(self.plan(), done=2, failed=2, rc=143, stopped_ran=True, width=80)
        self.assertEqual(choices, [("status", "Check the service now (read-only)"), ("back", "Back")])


    def test_starting_anyway_is_offered_only_for_a_start_refused_for_nothing_but_its_memory_warning(self):
        warning = {"blocker": "memory_warning", "stage": "check", "detail": "spark-2 has 9 GiB free"}
        self.assertEqual(serve.memory_warning([warning]), "spark-2 has 9 GiB free")
        self.assertEqual(serve.memory_warning([{**warning, "detail": None}]), "")
        for records in ([], [warning, {"blocker": "port_in_use", "stage": "check"}],
                        [{"blocker": "memory_insufficient", "stage": "check"}], [{**warning, "stage": "launch"}]):
            self.assertIsNone(serve.memory_warning(records), records)
        text, choices = serve.outcome(self.plan(), done=2, failed=2, rc=1, stopped_ran=True,
                                      memory="spark-2 has 9 GiB free", width=80)
        self.assertIn("Start refused only because free memory is below the recommended headroom: spark-2 has 9 GiB "
                      "free.", " ".join(text.split()))
        self.assertEqual(choices, [("restart:0", "Start org/other again"),
                                   ("memory", "Start org/model with less free memory than recommended"),
                                   ("back", "Back")])
        # Not for an interrupted Start, an outcome Start could not establish, or another step.
        for failed, rc in ((2, 130), (2, 3), (0, 1)):
            _, choices = serve.outcome(self.plan(), done=failed, failed=failed, rc=rc, stopped_ran=failed == 2,
                                       memory="", width=80)
            self.assertNotIn("memory", [action for action, _ in choices])

    def test_the_acknowledgement_is_added_only_to_the_plans_start(self):
        plan = self.plan()
        plan["steps"][2].update(command=["./pulsar", "start", SPEC], shown="./pulsar start abababababab")
        for step in plan["steps"][:2]:
            step["command"] = ["./pulsar", step["kind"], SPEC]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(plan))
            printed = io.StringIO()
            with mock.patch("sys.stdout", printed):
                serve.main(["command", "--plan", str(path), "--accept-memory-warning"])
                serve.main(["command", "--plan", str(path), "--accept-memory-warning", "--shown"])
        self.assertEqual(printed.getvalue().splitlines(), ["./pulsar", "start", SPEC, "--accept-memory-warn",
                                                           "./pulsar start abababababab --accept-memory-warn"])

    def test_memory_acknowledgement_preserves_the_spec_and_order_of_named_machines(self):
        plan = self.plan(hosts=["spark-3", "spark-1"], serving=["n2", "n0"])
        command = ["./pulsar", "start", SPEC, "--placement-nodes", "spark-3,spark-1"]
        plan["steps"][2]["command"] = command
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(plan))
            with mock.patch("sys.stdout", new_callable=io.StringIO) as printed:
                serve.main(["command", "--plan", str(path), "--accept-memory-warning"])
                serve.main(["command", "--plan", str(path), "--step", "2"])
        self.assertEqual(printed.getvalue().splitlines(), [*command, "--accept-memory-warn", *command])


class Authority(unittest.TestCase):
    def test_no_code_path_passes_replace_or_pull_image_and_a_pull_is_its_own_step(self):
        for path in ("scripts/serve_plan.py", "scripts/serve-menu.sh"):
            text = (ROOT / path).read_text()
            for flag in ("--replace", "--pull-image"):
                self.assertNotIn(f'"{flag}"', text, path)
                self.assertNotIn(f"'{flag}'", text, path)
            code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
            if path.endswith(".sh"):
                self.assertFalse([line for line in code if "--replace" in line or "--pull-image" in line], path)
        # The one place --pull is added: the image step, which needs authority.
        source = (ROOT / "scripts/serve_plan.py").read_text()
        self.assertEqual(source.count('"--pull"'), 1)
        self.assertIn('pull = ["--pull"] if mode == "pull" else []', source)
        # Start's memory-warning acknowledgement: only the command the outcome's
        # own choice runs adds it (Outcome.test_starting_anyway…); the menu adds none.
        self.assertEqual(source.count('"--accept-memory-warn"'), 1)
        self.assertIn('command = [*start["command"], "--accept-memory-warn"]', source)
        menu = (ROOT / "scripts/serve-menu.sh").read_text().splitlines()
        self.assertEqual([line for line in menu if re.search(r"--accept-memory-warn\b(?!ing)", line)
                          and not line.lstrip().startswith("#")], [])


class PageAuthority(unittest.TestCase):
    def test_the_pages_built_on_the_plan_add_no_flag_that_needs_authority(self):
        # Restart… and Switch… run through serve-menu.sh, whose own check is above.
        for path in ("scripts/services-menu.sh", "scripts/services_page.py", "scripts/why-not-start.sh",
                     "scripts/start_reasons.py"):
            code = [line for line in (ROOT / path).read_text().splitlines() if not line.lstrip().startswith("#")]
            for flag in ("--replace", "--pull-image", "--accept-memory-warn"):
                self.assertEqual([line for line in code if re.search(re.escape(flag) + r"(?![-\w])", line)], [],
                                 f"{path}: {flag}")


class Cli(unittest.TestCase):
    """The menu's protocol: compose writes the plan; steps, command and choices read it."""

    def test_home_outcome_omits_acquire_for_registration_but_keeps_prepare_and_start(self):
        state = row()
        plan = serve.compose(state, [state], names=NAMES, inventory=inventory(),
                             sources=[{"snapshot": None, "kind": "register", "node": "n0"}],
                             previews={"image": envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok")))})
        plan["review"] = serve.review_identity(state, [state], NAMES)
        self.assertEqual([step["kind"] for step in plan["steps"]], ["register", "prepare", "start"])
        with tempfile.TemporaryDirectory() as tmp, mock.patch("sys.stdout", io.StringIO()) as output:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(plan))
            self.assertEqual(serve.main(["outcome", "--plan", str(path), "--repo-root", tmp, "--width", "100",
                                         "--done", "3", "--ran-step", "0", "--ran-step", "1", "--ran-step", "2"]), 0)
        text = output.getvalue()
        self.assertNotIn("model acquire", text)
        self.assertIn(f"./pulsar model prepare {SPEC[:12]} --yes", text)
        self.assertIn(f"./pulsar start {SPEC[:12]}", text)

    def test_the_list_filters_locally_and_keeps_its_serving_restrictions(self):
        rows = [checked(model_id="org/Model.A", geometry={"nodes": 1, "tp": 1, "pp": 1}),
                checked(spec_id=OTHER, model_id="org/Model.A", review={"status": "withdrawn"}),
                checked(spec_id="ef" * 32, model_id="org/modelXA"),
                checked(spec_id="01" * 32, model_id="org/Model.A", historical=True)]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"entries": rows}))), \
                mock.patch("sys.stdout", io.StringIO()) as output:
            self.assertEqual(serve.main(["list", "--repo-root", tmp, "--search=MODEL.a", "--machines", "3"]), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[:3], ["search\tMODEL.a", "machines\t1", "machines\t3"])
        self.assertEqual([line.split("\t")[1] for line in lines if line.startswith("spec\t")], [OTHER])
        self.assertIn("withdrawn", output.getvalue())

    def test_compose_then_read_steps_commands_and_choices(self):
        state = checked(home=HOME, local_state="ready")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            topology = tmp / "topology.json"
            topology.write_text(json.dumps({"schema_version": 2, "topology_id": "a" * 64, "nodes": [
                {"rank": index, "hostname": host, "node_id": node} for index, (node, host)
                in enumerate((("n0", "spark-1"), ("n1", "spark-2"), ("n2", "spark-3")))]}))
            (tmp / "inventory.json").write_text(json.dumps(other_running()))
            (tmp / "start.json").write_text(json.dumps(start_blocked("port_in_use")))
            out = tmp / "plan.json"
            env = {"CLUSTER_TOPOLOGY_FILE": str(topology), "PULSAR_CLUSTER_CHANGES_FILE": str(tmp / "changes.json")}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("sys.stdin", io.StringIO(json.dumps({"entries": everything(state)}))):
                self.assertEqual(serve.main(["compose", "--spec-id", SPEC, "--repo-root", str(tmp),
                                             "--inventory", str(tmp / "inventory.json"),
                                             "--preview", f"start={tmp / 'start.json'}", "--out", str(out)]), 0)
            printed = io.StringIO()
            with mock.patch("sys.stdout", printed):
                serve.main(["steps", "--plan", str(out)])
                serve.main(["command", "--plan", str(out), "--step", "0"])
                serve.main(["choices", "--plan", str(out)])
            lines = printed.getvalue().splitlines()
            self.assertEqual([line.split("\t")[:5] for line in lines[:2]],
                             [["0", "stop", "1", "0", "-"], ["1", "start", "0", "0", "-"]])
            self.assertEqual(lines[0].split("\t")[5], "Stop org/other on spark-1, spark-2 and spark-3. Its model "
                                                      "files are kept.")
            self.assertEqual(lines[2:], ["./pulsar", "stop", OTHER,
                                         "cancel\tCancel", "go\tGo ahead", "details\tDetails"])


if __name__ == "__main__":
    unittest.main()
