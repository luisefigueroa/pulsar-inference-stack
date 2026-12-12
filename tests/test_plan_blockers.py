"""Storage plans name each blocker's cause and fix beside the unchanged messages (TUI-74, #58)."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library import controller
from model_library.planning import preparation_plan, preparation_set_plan, purge_plan, removal_plan
from model_library.state import Store
from release_spec import serving
from release_spec.normalize import snapshot_manifest_id

MANIFEST = json.loads((ROOT / "tests/fixtures/contracts/manifest.json").read_text())
TOPOLOGY = "d" * 64
SPEC = "b" * 64
MANAGED = "io.pulsar.gb10.managed"
SELECTED, CONF, SPEC_LABEL = "io.pulsar.gb10.selected-spec-id", "io.pulsar.gb10.conf", "io.pulsar.gb10.spec-id"
CODES = {"container-reference", "pinned", "changed-copy", "insufficient-space", "reuse-unverified",
         "unrecorded-destination", "dependent-copies", "incomplete-preparations", "archive-required", "discard-required", "catalog-snapshot"}


def home(node="n0", manifest=MANIFEST["manifest_id"], name="target"):
    hub = f"/fixture/homes/{manifest}/{name}"
    return {"schema_version": 1, "kind": "pulsar-home", "snapshot_manifest_id": manifest, "node_id": node,
            "hub_path": hub, "path": hub + "/snapshots/" + "a" * 40,
            "verification": {"snapshot_manifest_id": manifest}, "verified_at": "2026-09-05T00:00:00Z"}


def view(node="n1", rank=1, spec_id=SPEC, pinned=False, manifest=MANIFEST["manifest_id"], topology=TOPOLOGY):
    record = home(node, manifest)
    hub = f"/fixture/views/{spec_id}/{node}"
    return {**record, "kind": "pulsar-prepared-view", "hub_path": hub, "path": hub + "/snapshots/" + "a" * 40,
            "spec_id": spec_id, "topology_id": topology, "rank": rank, "pinned": pinned, "is_home_view": False}


def container(mount, labels=None, running=True, name="fixture-vllm", identifier="c" * 64):
    return {"id": identifier, "name": name, "mounts": [mount], "running": running, "labels": labels or {}}


def observed(*nodes, containers=(), **fields):
    return [{"node_id": node, "observable": True, "containers": list(containers) if node == nodes[-1] else [],
             **fields.get(node, {})} for node in nodes]


def spec_fixture(snapshots=1):
    draft = serving.example(2)
    draft["recipe"]["model"] = {"model_id": MANIFEST["model_id"], "model_commit": MANIFEST["snapshot_revision"]}
    draft["recipe"]["image_digest"] = "sha256:" + "b" * 64
    if snapshots == 1:
        return serving.freeze(draft, MANIFEST)
    second = copy.deepcopy(MANIFEST)
    second["snapshot_revision"] = "e" * 40
    second["manifest_id"] = snapshot_manifest_id(second)
    draft["schema_version"] = 2
    draft["recipe"]["required_snapshots"] = {"draft": {"model_id": second["model_id"],
                                                        "model_commit": second["snapshot_revision"]}}
    draft["recipe"]["engine_args"] += ["--speculative_config.model", "pulsar-snapshot:draft"]
    return serving.freeze(draft, {"target": MANIFEST, "draft": second})


def budget(available=1000, reserve=10, used=0, limit=1000):
    return {"available": available, "reserve": reserve, "used": used, "limit": limit}


class Details(unittest.TestCase):
    def assert_paired(self, plan):
        """Every detail explains one of the plan's messages with a known code and a fix."""
        self.assertIsInstance(plan["blocker_details"], list)
        for item in plan["blocker_details"]:
            self.assertIn(item["code"], CODES)
            self.assertIn(item["message"], plan["blockers"])
            self.assertTrue(item["fix"])
        self.assertEqual(plan["eligible"], not plan["blockers"])


class Purge(Details):
    def plan(self, *views, containers=()):
        return purge_plan(views=list(views), node_ids=["n1"], observations=observed("n1", containers=containers))

    def test_an_eligible_plan_has_an_empty_list(self):
        plan = self.plan(view())
        self.assertEqual((plan["eligible"], plan["blocker_details"]), (True, []))

    def test_pinned_copy(self):
        plan = self.plan(view(pinned=True))
        self.assert_paired(plan)
        self.assertEqual(plan["blocker_details"], [{
            "code": "pinned", "message": f"prepared copy for {SPEC} is pinned; explicitly unpin first",
            "node_id": "n1", "fix": "unpin the prepared copies first"}])

    def test_container_names_its_state_mount_and_files(self):
        record = view()
        labels = {MANAGED: "true", SELECTED: "cd" * 32, CONF: "ef" * 32, SPEC_LABEL: "01" * 32}
        plan = self.plan(record, containers=[container(record["hub_path"], labels)])
        self.assert_paired(plan)
        self.assertEqual(plan["blocker_details"], [{
            "code": "container-reference", "message": f"a container references the prepared copy for {SPEC}",
            "node_id": "n1", "fix": f"stop the Pulsar service for spec {'cd' * 6}",
            "container": {"id": "c" * 64, "name": "fixture-vllm", "state": "running", "spec_id": "cd" * 32},
            "mount": record["hub_path"], "path": record["path"]}])

    def test_spec_label_precedence_is_selected_then_conf_then_spec_id(self):
        record = view()
        for labels, expected in (({SELECTED: "cd" * 32, CONF: "ef" * 32, SPEC_LABEL: "01" * 32}, "cd" * 32),
                                 ({CONF: "ef" * 32, SPEC_LABEL: "01" * 32}, "ef" * 32),
                                 ({SPEC_LABEL: "01" * 32}, "01" * 32)):
            with self.subTest(expected=expected[:2]):
                found = container(record["hub_path"], {MANAGED: "true", **labels})
                detail = self.plan(record, containers=[found])["blocker_details"][0]
                self.assertEqual(detail["container"]["spec_id"], expected)
                self.assertEqual(detail["fix"], f"stop the Pulsar service for spec {expected[:12]}")

    def test_a_container_pulsar_did_not_start_has_no_spec_and_is_never_removed(self):
        record = view()
        for labels in ({}, {SELECTED: "cd" * 32}, {MANAGED: "false", SELECTED: "cd" * 32}):
            with self.subTest(labels=labels):
                detail = self.plan(record, containers=[container(record["hub_path"], labels)])["blocker_details"][0]
                self.assertNotIn("spec_id", detail["container"])
                self.assertEqual(detail["fix"], "remove the container or its mount; Pulsar never removes it")

    def test_stopped_unknown_and_unnamed_containers(self):
        record = view()
        for running, state in ((False, "stopped"), (None, "unknown"), (True, "running")):
            with self.subTest(state=state):
                found = container(record["hub_path"], running=running, name="")
                detail = self.plan(record, containers=[found])["blocker_details"][0]
                self.assertEqual(detail["container"]["state"], state)
                self.assertEqual(detail["container"]["name"], "c" * 12)

    def test_the_covering_mount_is_named(self):
        record = view()
        parent = str(Path(record["hub_path"]).parent)
        inside = record["hub_path"] + "/snapshots"
        for mount in (parent, inside, record["path"]):
            with self.subTest(mount=mount):
                detail = self.plan(record, containers=[container(mount)])["blocker_details"][0]
                self.assertEqual((detail["mount"], detail["path"]), (mount, record["path"]))
        self.assertTrue(self.plan(record, containers=[container("/elsewhere")])["eligible"])

    def test_a_container_of_an_earlier_saved_cluster_when_the_cluster_is_known(self):
        record = view()
        labels = {MANAGED: "true", SELECTED: "cd" * 32, "io.pulsar.gb10.topology": "e" * 64}
        observations = observed("n0", "n1", containers=[container(record["hub_path"], labels)])
        for topology_id, earlier in ((TOPOLOGY, True), (None, False)):
            with self.subTest(topology_id=topology_id):
                plan = purge_plan(views=[record], node_ids=["n0", "n1"], observations=observations,
                                  topology_id=topology_id)
                self.assertEqual(plan["blocker_details"][0]["fix"].startswith("remove that container with Docker"),
                                 earlier)
                plan = removal_plan(home=home(node="n1"), views=[], node_ids=["n0", "n1"], topology_id=topology_id,
                                    observations=observed("n0", "n1", containers=[
                                        container(home(node="n1")["hub_path"], labels)]))
                self.assertEqual(plan["blocker_details"][0]["fix"].startswith("remove that container with Docker"),
                                 earlier)

    def test_each_mounting_container_is_its_own_detail(self):
        record = view(pinned=True)
        plan = self.plan(record, containers=[container(record["hub_path"], identifier="1" * 64, name="one"),
                                             container(record["hub_path"], identifier="2" * 64, name="two")])
        self.assert_paired(plan)
        self.assertEqual([item["code"] for item in plan["blocker_details"]],
                         ["pinned", "container-reference", "container-reference"])
        self.assertEqual([item["container"]["name"] for item in plan["blocker_details"][1:]], ["one", "two"])
        self.assertEqual(len(plan["blockers"]), 2)


class Removal(Details):
    def plan(self, views=(), containers=()):
        return removal_plan(home=home(), views=list(views), node_ids=["n0"],
                            observations=observed("n0", containers=containers))

    def codes(self, plan):
        self.assert_paired(plan)
        return [item["code"] for item in plan["blocker_details"]]

    def test_every_removal_cause(self):
        self.assertEqual(self.plan()["blocker_details"], [])
        self.assertEqual(self.codes(self.plan(views=[view()])), ["dependent-copies"])
        self.assertEqual(self.codes(self.plan(containers=[container(home()["hub_path"], running=False)])),
                         ["container-reference"])

    def test_a_container_on_the_home_names_the_home_files(self):
        record = home()
        plan = self.plan(containers=[container(record["hub_path"], {MANAGED: "true", SPEC_LABEL: "01" * 32},
                                               running=False)])
        detail = plan["blocker_details"][0]
        self.assertEqual(detail["message"], "a container still references the home, including stopped containers")
        self.assertEqual((detail["node_id"], detail["path"], detail["container"]["state"], detail["container"]["spec_id"]),
                         ("n0", record["path"], "stopped", "01" * 32))

    def test_incomplete_preparations_are_a_cause(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            (repo / "releases").mkdir(parents=True)
            store = Store(Path(temporary) / "state")
            record = home()
            store.put("homes", record["snapshot_manifest_id"], record)
            plan = controller.run(store, repo, {
                "operation": "plan-remove", "snapshot_manifest_id": record["snapshot_manifest_id"], "node_ids": ["n0"],
                "observations": observed("n0"), "views": [],
                "transactions": [{"spec_id": SPEC}]})
        self.assertEqual(self.codes(plan), ["incomplete-preparations"])
        self.assertEqual(plan["blocker_details"][-1]["fix"], "purge the prepared copies of each dependent spec first")


class Preparation(Details):
    def setUp(self):
        self.spec = spec_fixture()

    def plan(self, views=(), containers=(), budgets=None, observations=None, **fields):
        return preparation_plan(spec=self.spec, home=home(), node_ids=["n0", "n1"], topology_id=TOPOLOGY,
                                observations=observations or observed("n0", "n1", containers=containers),
                                views=list(views), budgets=budgets or {"n1": budget()}, **fields)

    def mine(self, **fields):
        return view(spec_id=self.spec["spec_id"], **fields)

    def test_an_eligible_plan_has_an_empty_list(self):
        plan = self.plan()
        self.assertEqual(([a["action"] for a in plan["actions"]], plan["blocker_details"]), (["home-view", "copy"], []))

    def test_a_changed_copy_needs_purge(self):
        plan = self.plan(views=[self.mine(topology="e" * 64)])
        self.assert_paired(plan)
        self.assertEqual(plan["blocker_details"], [{
            "code": "changed-copy", "message": "n1: explicitly purge the changed prepared copy before preparing",
            "node_id": "n1", "fix": "purge the prepared copies, then prepare"}])

    def membership_change(self, *, pinned=False, rank=1, n0=None, n1=None):
        """Copies made under an earlier topology ID, the home's own included."""
        old = "e" * 64
        home_view = {**home(), "kind": "pulsar-prepared-view", "spec_id": self.spec["spec_id"], "topology_id": old,
                     "rank": 0, "pinned": False, "is_home_view": True}
        copy_view = self.mine(topology=old, rank=rank, pinned=pinned)
        observations = observed("n0", "n1", n0=n0 or {"view_verified": True}, n1=n1 or {"view_verified": True})
        return self.plan(views=[home_view, copy_view], observations=observations)

    def test_after_a_membership_save_prepare_takes_over_verified_copies(self):
        # D13: a membership save changes the topology ID even when the same
        # nodes keep their positions. Copies whose files verify on the same
        # node are taken over: nothing is copied or deleted.
        plan = self.membership_change()
        self.assertTrue(plan["eligible"], plan["blockers"])
        self.assertEqual(plan["blocker_details"], [])
        self.assertEqual([(a["action"], a["previous"]) for a in plan["actions"]],
                         [("rebind", {"topology_id": "e" * 64, "rank": 0}),
                          ("rebind", {"topology_id": "e" * 64, "rank": 1})])
        # Under the same topology ID they are reused, as before.
        same = self.plan(views=[{**home(), "kind": "pulsar-prepared-view", "spec_id": self.spec["spec_id"],
                                 "topology_id": TOPOLOGY, "rank": 0, "pinned": False, "is_home_view": True},
                                self.mine()],
                         observations=observed("n0", "n1", n0={"view_verified": True}, n1={"view_verified": True}))
        self.assertEqual([a["action"] for a in same["actions"]], ["reuse", "reuse"])
        self.assertNotIn("previous", same["actions"][0])

    def test_a_copy_whose_position_changed_is_taken_over_at_its_new_position(self):
        plan = self.membership_change(rank=3)
        self.assertEqual([(a["rank"], a["action"]) for a in plan["actions"]], [(0, "rebind"), (1, "rebind")])
        self.assertEqual(plan["actions"][1]["previous"]["rank"], 3)
        # A position change alone, under the same topology ID, is taken over too.
        moved = self.plan(views=[self.mine(rank=3)], observations=observed("n0", "n1", n1={"view_verified": True}))
        self.assertEqual([a["action"] for a in moved["actions"]], ["home-view", "rebind"])

    def test_a_pinned_copy_is_taken_over_and_stays_pinned(self):
        plan = self.membership_change(pinned=True)
        self.assertTrue(plan["eligible"], plan["blockers"])
        self.assertEqual([a["action"] for a in plan["actions"]], ["rebind", "rebind"])

    def test_unverified_files_or_another_source_are_still_a_changed_copy(self):
        unverified = self.membership_change(n1={"view_verified": False})
        self.assertEqual([(item["code"], item["node_id"]) for item in unverified["blocker_details"]],
                         [("changed-copy", "n1")])
        self.assertEqual(unverified["blocker_details"][0]["fix"], "purge the prepared copies, then prepare")
        pinned = self.membership_change(pinned=True, n1={"view_verified": False})
        self.assertEqual([item["code"] for item in pinned["blocker_details"]], ["pinned"])
        # The home's own record that does not name the home's files is another source.
        old = "e" * 64
        stray = {**self.mine(node="n0", rank=0, topology=old), "is_home_view": True}
        mismatch = self.plan(views=[stray], observations=observed("n0", "n1", n0={"view_verified": True}))
        self.assertEqual([(item["code"], item["node_id"]) for item in mismatch["blocker_details"]],
                         [("changed-copy", "n0")])
        # A container that mounts the copy still blocks, whatever its state.
        copy_view = self.mine(topology=old)
        mounted = self.plan(views=[copy_view], observations=observed(
            "n0", "n1", containers=[container(copy_view["hub_path"], running=False)], n1={"view_verified": True}))
        self.assertEqual([item["code"] for item in mounted["blocker_details"]], ["container-reference"])
        # After a purge removes the records, Prepare makes them again.
        fresh = self.plan(views=[])
        self.assertEqual(([a["action"] for a in fresh["actions"]], fresh["eligible"]), (["home-view", "copy"], True))

    def test_a_takeover_needs_no_disk_space(self):
        plan = self.membership_change()
        full = self.plan(views=[self.mine(topology="e" * 64)], budgets={"n1": budget(available=0, limit=0)},
                         observations=observed("n0", "n1", n1={"view_verified": True}))
        self.assertTrue(full["eligible"], full["blockers"])
        self.assertTrue(plan["eligible"])

    def test_only_prepare_resolves_an_interrupted_takeover(self):
        from model_library.integrity import StorageError
        from model_library.state import reconcile_views
        controller = self.mine(topology="e" * 64, rank=1)
        node = {**controller, "topology_id": TOPOLOGY, "rank": 1}
        # Other readers still refuse records that disagree.
        with self.assertRaisesRegex(StorageError, "disagree"):
            reconcile_views([controller, node])
        # Prepare takes the record that does not name the current membership,
        # in either order, so its plan is a takeover that writes both sides
        # again, never a reuse that rewrites only the controller.
        for records in ([controller, node], [node, controller]):
            with self.subTest(first=records[0] is node and "node" or "controller"):
                merged = reconcile_views(records, current_topology_id=TOPOLOGY)
                self.assertEqual([(v["topology_id"], v["rank"]) for v in merged], [("e" * 64, 1)])
        # The stale side's position is kept too, so a moved copy is taken over at its new one.
        moved = {**node, "rank": 0}
        merged = reconcile_views([controller, moved], current_topology_id=TOPOLOGY)
        self.assertEqual([(v["topology_id"], v["rank"]) for v in merged], [("e" * 64, 1)])
        plan = self.plan(views=merged, observations=observed("n0", "n1", n1={"view_verified": True}))
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "rebind"])
        # Any other difference, or neither naming it, still refuses.
        for other in ({**node, "path": node["path"] + "-elsewhere"}, {**node, "topology_id": "f" * 64}):
            with self.subTest(other=other["path"][-10:]), self.assertRaisesRegex(StorageError, "disagree"):
                reconcile_views([controller, other], current_topology_id=TOPOLOGY)

    def test_prepare_resolves_an_interrupted_takeover_that_changed_only_the_position(self):
        from model_library.integrity import StorageError
        from model_library.state import reconcile_views
        # Another order of the same nodes changes a copy's rank and not its
        # topology ID. Interrupted, both records name the current membership,
        # at different ranks. This plan asks for n1 at rank 1.
        observations = observed("n0", "n1", n1={"view_verified": True})
        for node_rank, controller_rank, action in ((1, 0, "reuse"), (0, 1, "rebind")):
            with self.subTest(node_rank=node_rank, controller_rank=controller_rank):
                controller = self.mine(rank=controller_rank)
                node = {**controller, "rank": node_rank}
                # Other readers still refuse records that disagree.
                with self.assertRaisesRegex(StorageError, "disagree"):
                    reconcile_views([controller, node])
                # Prepare lists the controller's records first and takes the
                # node's rank. A reuse writes that rank to the controller, and
                # a takeover writes both records; a reuse of the controller's
                # rank would leave the node's record behind.
                merged = reconcile_views([controller, node], current_topology_id=TOPOLOGY)
                self.assertEqual([(v["topology_id"], v["rank"]) for v in merged], [(TOPOLOGY, node_rank)])
                plan = self.plan(views=merged, observations=observations)
                self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", action])
        # Two records that name the same earlier membership still refuse.
        earlier = self.mine(topology="e" * 64, rank=0)
        with self.assertRaisesRegex(StorageError, "disagree"):
            reconcile_views([earlier, {**earlier, "rank": 1}], current_topology_id=TOPOLOGY)

    def test_a_pinned_and_mounted_copy_lists_both_causes_under_one_message(self):
        old = self.mine(topology="e" * 64, pinned=True)
        plan = self.plan(views=[old], containers=[container(old["hub_path"], {MANAGED: "true", CONF: "ef" * 32})])
        self.assert_paired(plan)
        self.assertEqual([item["code"] for item in plan["blocker_details"]], ["pinned", "container-reference"])
        self.assertEqual({item["message"] for item in plan["blocker_details"]},
                         {"n1: existing prepared copy is pinned or referenced"})
        self.assertEqual(plan["blocker_details"][1]["container"]["spec_id"], "ef" * 32)

    def test_a_container_of_an_earlier_saved_cluster_names_the_docker_removal(self):
        # Stop refuses a container whose labels name an earlier saved cluster,
        # so the fix is the removal that works; this cluster's keeps Stop.
        from model_library.catalog_menu import blocked_choices
        old = self.mine(topology="e" * 64)
        labels = {MANAGED: "true", CONF: "ef" * 32, "io.pulsar.gb10.topology": "e" * 64}
        plan = self.plan(views=[old], containers=[container(old["hub_path"], labels, running=False)])
        (detail,) = plan["blocker_details"]
        self.assertEqual(detail["fix"], f"remove that container with Docker on its node (docker rm -f {'c' * 12}): "
                                        "it is left from an earlier saved cluster, and Pulsar does not remove "
                                        "containers of an earlier saved cluster")
        self.assertEqual(detail["container"], {"id": "c" * 64, "name": "fixture-vllm", "state": "stopped",
                                               "spec_id": "ef" * 32, "earlier_cluster": True})
        self.assertEqual(blocked_choices(plan, [{"spec_id": "ef" * 32, "model_id": "org/model"}]), [])
        current = self.plan(views=[old], containers=[container(old["hub_path"], {
            **labels, "io.pulsar.gb10.topology": TOPOLOGY}, running=False)])
        self.assertEqual(current["blocker_details"][0]["fix"], f"stop the Pulsar service for spec {'ef' * 6}")
        self.assertNotIn("earlier_cluster", current["blocker_details"][0]["container"])
        # Without a topology label, nothing says it is of an earlier saved cluster.
        unlabelled = {key: value for key, value in labels.items() if key != "io.pulsar.gb10.topology"}
        bare = self.plan(views=[old], containers=[container(old["hub_path"], unlabelled, running=False)])
        self.assertEqual(bare["blocker_details"][0]["fix"], f"stop the Pulsar service for spec {'ef' * 6}")

    def test_retry_accounts_for_incomplete_file_size_and_disk_blocks_separately(self):
        from model_library.render import preparation_estimate, projected_headroom
        amount = MANIFEST['total_bytes']
        budget_at_limit = budget(available=1, reserve=0, used=amount-1, limit=amount)
        for allocated in (0, amount-1):
            with self.subTest(allocated=allocated):
                destination = {'retained_bytes': 0, 'replace_size': amount-1, 'replace_allocated': allocated}
                plan = self.plan(observations=observed('n0', 'n1', n1={'destination': destination}),
                                 budgets={'n1': budget_at_limit})
                self.assertEqual(plan['eligible'], allocated != 0)
                _, nodes = preparation_estimate([plan])
                estimate = nodes['n1']
                self.assertEqual(estimate['new_copy'], amount)
                self.assertEqual(projected_headroom(estimate['budgets'], estimate['new_copy'],
                    replace_size=estimate['replace_size'], replace_allocated=estimate['replace_allocated']),
                    min(1 + allocated - amount, 0))

    def test_insufficient_space(self):
        plan = self.plan(budgets={"n1": budget(available=11)})
        self.assert_paired(plan)
        self.assertEqual(plan["blocker_details"], [{
            "code": "insufficient-space", "message": "n1: insufficient copy budget or disk space", "node_id": "n1",
            "fix": "free space or purge unused prepared copies on this node"}])

    def test_an_unverified_shared_copy(self):
        candidate = view(spec_id="cd" * 32)
        observations = observed("n0", "n1", n1={"reuse_view": candidate, "view_verified": False})
        plan = self.plan(observations=observations)
        self.assert_paired(plan)
        self.assertEqual([(item["code"], item["node_id"]) for item in plan["blocker_details"]],
                         [("reuse-unverified", "n1")])

    def test_an_unrecorded_folder_at_the_copy_path_blocks_without_naming_purge(self):
        path = f"/fixture/views/{self.spec['spec_id']}"
        observations = observed("n0", "n1", n1={"destination": {"path": path, "state": "present", "recorded": False}})
        plan = self.plan(observations=observations)
        self.assert_paired(plan)
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "copy"])
        self.assertEqual(plan["blocker_details"], [{
            "code": "unrecorded-destination",
            "message": f"n1: a folder already exists at the prepared copy path {path} and no Pulsar record names it",
            "node_id": "n1",
            "fix": "Pulsar has no record of this folder and never deletes files it did not record. Inspect it. "
                   "If it holds this recipe's files, prepare with --adopt-unrecorded, which checks every file "
                   "against the manifest and records the folder only if all of them match; if it is not needed, "
                   "remove it outside Pulsar, then Prepare again.",
            "path": path}])
        self.assertNotIn("purge", plan["blocker_details"][0]["fix"].lower())

    # D7: with --adopt-unrecorded, a folder that matches is taken over; nothing else changes.
    def test_asked_to_adopt_a_matching_folder_the_plan_takes_it_over_with_no_budget(self):
        path = f"/fixture/views/{self.spec['spec_id']}"
        present = {"path": path, "state": "present", "recorded": False, "adoptable": True}
        observations = observed("n0", "n1", n1={"destination": present})
        plan = self.plan(observations=observations, adopt_unrecorded=True, budgets={"n1": budget(available=0)})
        self.assertTrue(plan["eligible"], plan["blockers"])
        self.assertEqual([(a["action"], a.get("path")) for a in plan["actions"]],
                         [("home-view", None), ("adopt", path)])
        # Without the flag the same folder blocks, as before: the plan never adopts on its own.
        refused = self.plan(observations=observations)
        self.assertEqual([a["action"] for a in refused["actions"]], ["home-view", "copy"])
        self.assertEqual([d["code"] for d in refused["blocker_details"]], ["unrecorded-destination"])

    def test_asked_to_adopt_a_folder_that_does_not_match_keeps_the_blocker(self):
        path = f"/fixture/views/{self.spec['spec_id']}"
        present = {"path": path, "state": "present", "recorded": False, "adoptable": False,
                   "mismatch": "its manifest describes other files than this recipe's"}
        plan = self.plan(observations=observed("n0", "n1", n1={"destination": present}), adopt_unrecorded=True)
        self.assert_paired(plan)
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "copy"])
        detail, = plan["blocker_details"]
        self.assertEqual((detail["code"], detail["path"]), ("unrecorded-destination", path))
        self.assertEqual(detail["fix"], "It cannot be taken over: its manifest describes other files than this "
                                        "recipe's. Pulsar has no record of this folder and never deletes files it did "
                                        "not record. Inspect it; if it is not needed, remove it outside Pulsar, then "
                                        "Prepare again.")

    def test_adoption_never_applies_to_a_recorded_folder(self):
        path = f"/fixture/views/{self.spec['spec_id']}"
        other = {**view(spec_id="cd" * 32), "hub_path": path, "path": path + "/snapshots/" + "a" * 40}
        present = {"path": path, "state": "present", "recorded": False, "adoptable": True}
        plan = self.plan(views=[other], observations=observed("n0", "n1", n1={"destination": present}),
                         adopt_unrecorded=True)
        self.assertNotIn("adopt", [a["action"] for a in plan["actions"]])

    def test_a_recorded_or_missing_destination_does_not_add_the_blocker(self):
        path = f"/fixture/views/{self.spec['spec_id']}"
        other = view(spec_id="cd" * 32)
        other = {**other, "hub_path": path, "path": path + "/snapshots/" + "a" * 40}
        for name, destination, views in (
                ("missing", {"path": path, "state": "missing", "recorded": False}, []),
                ("node record", {"path": path, "state": "present", "recorded": True}, []),
                ("controller record", {"path": path, "state": "present", "recorded": False}, [other]),
                ("not asked", None, [])):
            with self.subTest(name):
                plan = self.plan(views=views, observations=observed("n0", "n1", n1={"destination": destination}))
                self.assertNotIn("unrecorded-destination", [item["code"] for item in plan["blocker_details"]])

    def test_another_nodes_record_at_the_same_path_does_not_name_this_folder(self):
        # A home outside the serving nodes: both ranks copy, and destinations share one path string.
        path = f"/fixture/views/{self.spec['spec_id']}"
        def at_path(record):
            return {**record, "hub_path": path, "path": path + "/snapshots/" + "a" * 40}
        present = {"path": path, "state": "present", "recorded": False}
        for name, views, blocked in (("other node's record", [at_path(view(node="n2", rank=1))], True),
                                     ("own record", [at_path(view(node="n1", rank=0, spec_id="cd" * 32))], False)):
            with self.subTest(name):
                plan = preparation_plan(spec=self.spec, home=home(node="n0"), node_ids=["n1", "n2"],
                                        confirmed_node_ids=["n0", "n1", "n2"], topology_id=TOPOLOGY,
                                        observations=observed("n1", "n2", n1={"destination": present}),
                                        views=views, budgets={"n1": budget(), "n2": budget()})
                found = [(d["code"], d["node_id"], d["path"]) for d in plan["blocker_details"]
                         if d["code"] == "unrecorded-destination"]
                self.assertEqual(found, [("unrecorded-destination", "n1", path)] if blocked else [])

    def test_only_a_planned_copy_checks_its_destination(self):
        present = {"destination": {"path": "/fixture/views/x", "state": "present", "recorded": False}}
        plan = self.plan(observations=observed("n0", "n1", n0=present))
        self.assertEqual((plan["actions"][0]["action"], plan["eligible"]), ("home-view", True))

    def test_a_set_plan_repeats_member_details_with_their_snapshot(self):
        spec = spec_fixture(snapshots=2)
        members = []
        for name, model in serving.required_snapshots(spec).items():
            manifest = model["snapshot_manifest"]["manifest_id"]
            members.append(preparation_plan(
                spec=spec, home=home(manifest=manifest, name=name), node_ids=["n0", "n1"], topology_id=TOPOLOGY,
                observations=observed("n0", "n1"), snapshot=name,
                views=[view(spec_id=spec["spec_id"], manifest=manifest, topology="e" * 64)] if name == "draft" else [],
                budgets={"n1": budget(available=13)}))
        # Each snapshot fits alone (2 of 3 bytes); together they do not.
        plan = preparation_set_plan(spec, members)
        self.assert_paired(plan)
        self.assertEqual([(item["code"], item.get("snapshot")) for item in plan["blocker_details"]],
                         [("changed-copy", "draft"), ("insufficient-space", None)])
        self.assertEqual(plan["blocker_details"][0]["message"],
                         "draft: n1: explicitly purge the changed prepared copy before preparing")
        combined = "n1: insufficient combined snapshot copy budget or disk space"
        self.assertEqual(plan["blocker_details"][1]["message"], combined)
        self.assertEqual(plan["blockers"].count(combined), 1)


if __name__ == "__main__":
    unittest.main()
