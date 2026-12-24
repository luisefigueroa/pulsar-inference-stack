"""A reviewed TUI stop must never expand its targets during execution."""
from copy import deepcopy
import fcntl
import json
from pathlib import Path

from scripts import saved_observations as saved
from scripts import stop_review as review
from scripts.container_runtime import PREFIX, PLAN_LABEL, SELECTED_SPEC_LABEL, SPEC_LABEL
from scripts.service_state import recorded_bindings
from tests.test_stop_default_order import Scenario


COMMAND = "scripts/stop-reviewed.sh"


class Scope(Scenario):
    """Change one fact at a time in an inventory from the real classifier."""

    @classmethod
    def setUpClass(cls):
        test = Scenario()
        test.setUp()
        try:
            c = test.cluster
            cls.spec, cls.plan, _ = test.service(2, [2, 3])
            cls.ids = [c.node_id(i) for i in range(4)]
            cls.topology = c.topology_id
            cls.records = recorded_bindings(c.store)
            result = c.pulsar("inventory", "--json")
            if result.returncode:
                raise AssertionError(result.stderr)
            cls.inventory = json.loads(result.stdout)
        finally:
            test.doCleanups()

    def setUp(self):
        self.doc = deepcopy(self.inventory)
        self.service = self.doc["services"][0]
        self.ranks = self.service["ranks"]
        self.conf = self.spec["spec_id"]

    def scope(self, action="stop", records=None):
        return review.scope(self.doc, self.topology, self.ids, self.records if records is None else records,
                            action, [self.conf] if action != "stop-all" else [])

    def test_inventory_order_and_volatile_readings_are_not_launch_identity(self):
        expected = self.scope()
        self.doc["generated_at"] = "2035-01-01T12:00:00Z"
        self.ranks.reverse()
        self.ranks[0]["mem_available_gib"] = 100
        self.assertEqual(self.scope(), expected)
        self.assertNotEqual(review.fingerprint(self.scope("stop-all")), review.fingerprint(expected))
        self.assertNotEqual(review.fingerprint(self.scope("restart")), review.fingerprint(expected))
        self.assertNotEqual(review.fingerprint(self.scope(records=[])), review.fingerprint(expected))

    def test_incomplete_or_ambiguous_observations_refuse_a_stop(self):
        for field, value in (("complete", False), ("observability", "partial"),
                             ("ownership", "mismatch"), ("safe_to_stop", False)):
            with self.subTest(field=field):
                old = self.service[field]
                self.service[field] = value
                with self.assertRaises(review.Refusal):
                    self.scope()
                self.service[field] = old
        self.doc["services"].append(deepcopy(self.service))
        with self.assertRaises(review.Refusal):
            self.scope()
        self.doc["services"].pop()
        self.doc["nodes"]["head"]["probe_status"] = "failed"
        with self.assertRaises(review.Refusal):
            self.scope()

    def test_failed_probe_summary_refuses_the_stop_even_when_each_machine_answered(self):
        self.doc["worker"]["status"] = "unreachable"
        for action in ("stop", "stop-all"):
            with self.subTest(action=action), self.assertRaisesRegex(review.Refusal, "inventory is incomplete"):
                self.scope(action)

    def test_every_saved_machine_must_be_confirmed_for_both_stop_actions(self):
        for action in ("stop", "stop-all"):
            for name in ("head", self.ranks[0]["node"]):
                for flag in (False, 1, None):
                    with self.subTest(action=action, name=name, confirmed=flag):
                        self.doc = deepcopy(self.inventory)
                        node = self.doc["nodes"][name]
                        if flag is None:
                            del node["confirmed"]
                        else:
                            node["confirmed"] = flag
                        with self.assertRaises(review.Refusal):
                            self.scope(action)
            for version in (True, 1.0):
                with self.subTest(action=action, version=version):
                    self.doc = deepcopy(self.inventory)
                    self.doc["schema_version"] = version
                    with self.assertRaises(review.Refusal):
                        self.scope(action)

    def test_degraded_needs_mixed_states_and_complete_evidence_or_proof_of_absence(self):
        self.service.update(state="degraded", observability="degraded")
        with self.assertRaises(review.Refusal):
            self.scope()
        self.ranks[0].update(running=False, stale=True, status="exited")
        self.scope()
        self.ranks[0]["stale"] = False
        with self.assertRaises(review.Refusal):
            self.scope()
        self.ranks[0]["stale"] = True
        for field, value in (("complete", False), ("observability", "worker_unreachable"),
                             ("observability", "partial"), ("safe_to_stop", False)):
            with self.subTest(field=field):
                old = self.service[field]
                self.service[field] = value
                with self.assertRaises(review.Refusal):
                    self.scope()
                self.service[field] = old

    def test_partial_service_requires_matching_evidence_for_every_missing_role(self):
        self.service.update(complete=False, state="partial", observability="partial", observed_ranks=["1"])
        missing = next(rank for rank in self.ranks if rank["rank"] == "0")
        self.ranks.remove(missing)
        # Dropping a container from only the summary cannot authorize a stop.
        with self.assertRaises(review.Refusal):
            self.scope()
        self.doc["nodes"][missing["node"]]["containers"] = []
        partial = self.scope()
        self.assertIn("1 of 2 containers left", review.question(partial))
        self.assertEqual(partial["services"][0]["placement"], self.ids[2:])
        with self.assertRaises(review.Refusal):
            self.scope(records=[])
        for field, value in (("complete", True), ("observed_ranks", ["0"]), ("expected_nodes", 1),
                             ("expected_ranks", ["single"]), ("observability", "worker_unreachable"),
                             ("required_remote_probes", []), ("safe_to_stop", False)):
            with self.subTest(field=field):
                old = self.service[field]
                self.service[field] = value
                with self.assertRaises(review.Refusal):
                    self.scope()
                self.service[field] = old
        self.doc["nodes"][missing["node"]]["probe_status"] = "failed"
        with self.assertRaises(review.Refusal):
            self.scope()

    def test_partial_candidate_needs_consistent_names_and_matching_machine_rows(self):
        self.service.update(container_name=None, complete=False, state="partial", observability="partial",
                            observed_ranks=["1"])
        missing = next(rank for rank in self.ranks if rank["rank"] == "0")
        self.ranks.remove(missing)
        self.doc["nodes"][missing["node"]]["containers"] = []
        survivor, = self.ranks
        self.scope()
        row, = self.doc["nodes"][survivor["node"]]["containers"]
        row["name"] = "unrelated"
        with self.assertRaises(review.Refusal):
            self.scope()
        survivor["container_name"] = "unrelated"
        with self.assertRaises(review.Refusal):
            self.scope()

    def test_role_order_plan_and_both_recipe_identities_must_agree(self):
        for label in (PLAN_LABEL, SELECTED_SPEC_LABEL, SPEC_LABEL, PREFIX + "node-id", PREFIX + "rank"):
            with self.subTest(label=label):
                labels = self.ranks[0]["labels"]
                old = labels[label]
                labels[label] = "b" * 64
                with self.assertRaises(review.Refusal):
                    self.scope()
                labels[label] = old
        reversed_roles = dict(self.records[0], node_ids=list(reversed(self.records[0]["node_ids"])))
        with self.assertRaises(review.Refusal):
            self.scope(records=[reversed_roles])

    def test_overlapping_records_do_not_identify_this_launch(self):
        active = self.records[0]
        other = dict(active, plan_id="a" * 64, node_ids=self.ids[1:3])
        for action in ("stop", "stop-all", "restart"):
            self.assertEqual(self.scope(action, [other, active]), self.scope(action, [active]))
            self.assertEqual(self.scope(action, [other]), self.scope(action, []))
        with self.assertRaises(review.Refusal):
            self.scope(records=[active, active])

    def test_a_flare_name_or_engine_label_requires_an_active_flare_record(self):
        rank = self.ranks[-1]
        reason = "Flare requires its active launch record"
        original = rank["container_name"]
        rank["container_name"] = "flare-cluster-" + self.conf
        with self.assertRaisesRegex(review.Refusal, reason):
            self.scope(records=[])
        rank["container_name"] = original
        rank["labels"][PREFIX + "engine"] = "flare"
        for records in ([], self.records):
            with self.subTest(records=records), self.assertRaisesRegex(review.Refusal, reason):
                self.scope(records=records)

    def test_a_modified_recipe_is_stoppable_but_cannot_be_reproduced_by_restart(self):
        effective = self.service["spec_id"] = "b" * 64
        for rank in self.ranks:
            rank["labels"][SPEC_LABEL] = effective
        records = [dict(self.records[0], spec_id=effective)]
        self.assertIn("modified recipe", review.question(self.scope(records=records)))
        with self.assertRaisesRegex(review.Refusal, "cannot reproduce"):
            self.scope("restart", records=records)

    def test_evidence_lost_on_a_machine_cannot_be_used_as_an_empty_inventory(self):
        self.doc["nodes"].pop("worker")
        with self.assertRaisesRegex(review.Refusal, "does not cover"):
            self.scope("stop-all")

    def test_legacy_labels_keep_stop_but_cannot_authorize_a_restart(self):
        self.service["spec_id"] = self.service["selected_spec_id"] = None
        for rank in self.ranks:
            for key in (PLAN_LABEL, SPEC_LABEL, SELECTED_SPEC_LABEL):
                rank["labels"].pop(key)
        self.assertEqual(self.scope(records=[])["services"][0]["conf"], self.conf)
        self.assertEqual(self.scope(), self.scope(records=[]))
        self.assertIsNone(self.scope()["services"][0]["record"])
        with self.assertRaisesRegex(review.Refusal, "cannot reproduce"):
            self.scope("restart", [])

    def test_even_a_safe_rank_needs_a_complete_container_identity(self):
        self.ranks[0]["container_id"] = self.ranks[0]["container_id_short"]
        with self.assertRaises(ValueError):
            self.scope()


class FlareRestart(Scenario):
    def setUp(self):
        super().setUp()
        from scripts.service_state import save
        from tests.test_service_indexes import flare_launch
        from tests.test_service_verification import inventory

        c = self.cluster
        self.plan = flare_launch(c, api_port=8123, max_concurrency=8)
        self.conf = self.plan["selected_spec_id"]
        save(c.store, self.plan)
        for peer in c.run(self.plan)[1:]:
            peer["cmd"] = []  # Only rank zero serves the API.
        self.records = recorded_bindings(c.store)
        self.order = [node["node_id"] for node in c.nodes]
        self.doc = inventory(c)

    def scope(self, action="restart"):
        return review.scope(self.doc, self.cluster.topology_id, self.order, self.records, action, [self.conf])

    def test_restart_requires_the_active_modified_launch_and_exact_containers(self):
        self.assertNotEqual(self.conf, self.plan["spec_id"])
        target, = self.scope()["services"]
        self.assertEqual(target["effective"], self.plan["spec_id"])
        self.assertEqual(target["record"]["plan_id"], self.plan["plan_id"])
        self.assertEqual([row["id"] for row in target["containers"]], [c["id"] for c in self.cluster.containers])
        record, = self.records
        for records in ([], [dict(record, spec_id=self.conf)], [dict(record, plan_id="b" * 64)]):
            self.records = records
            with self.subTest(records=records), self.assertRaises(review.Refusal):
                self.scope()

    def test_restart_refuses_partial_or_changed_service_but_stop_can_still_recover_it(self):
        from tests.test_service_verification import inventory

        service = self.doc["services"][0]
        head = next(r for r in service["ranks"] if r["rank"] == "0")
        for field, value in (("observed_api_port", 8000), ("observed_api_port", None), ("running", False)):
            saved = head[field]
            head[field] = value
            with self.subTest(field=field), self.assertRaises(review.Refusal):
                self.scope()
            head[field] = saved
        head["observed_api_port"] = 8000
        self.scope("stop")
        self.cluster.containers.pop()
        self.doc = inventory(self.cluster)
        with self.assertRaises(review.Refusal):
            self.scope()
        self.assertEqual(len(self.scope("stop")["services"][0]["containers"]), 3)

    def test_engine_and_world_size_must_still_match_for_stop_and_restart(self):
        labels = self.doc["services"][0]["ranks"][-1]["labels"]
        for key, value in (("engine", "other"), ("world-size", "1")):
            saved = labels[PREFIX + key]
            labels[PREFIX + key] = value
            for action in ("stop", "restart"):
                with self.subTest(key=key, action=action), self.assertRaises(review.Refusal):
                    self.scope(action)
            labels[PREFIX + key] = saved


class ReviewedStop(Scenario):
    def assert_logged_selection(self, spec, nodes):
        from scripts.job_store import Store
        store = Store(self.cluster.root)
        event = json.loads(store.log.read_text().splitlines()[-1])
        self.assertEqual((event["op"], event["spec"], event["nodes"]), ("stop", spec, nodes))
        job = store.inspect(event["req_id"])
        self.assertEqual((job["spec"], job["nodes"]), (spec, nodes))

    def test_missing_mode_or_selection_does_not_probe(self):
        for args in ((), ("preview",), ("preview", "--reference"), ("preview", "--discovery")):
            result = self.cluster.script(COMMAND, *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("unbound variable", result.stderr)
        self.assertEqual(self.cluster.removed(), [])

    def preview(self, *args):
        c = self.cluster
        result = c.script(COMMAND, "preview", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt, self.question = result.stdout.strip().split("\n")
        self.assertRegex(receipt, r"^[a-f0-9]{64}$")
        self.assertIn("Model files, pins and archives are kept", self.question)
        self.assertEqual(c.removed(), [])
        return receipt

    def refuse(self, receipt, *args, **env):
        c = self.cluster
        result = c.script(COMMAND, "apply", receipt, *args, **env)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("Nothing was stopped", result.stderr)
        self.assertEqual(c.removed(), [])

    def reference(self):
        result = self.cluster.pulsar("inventory", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.cluster.root / "planned.json"
        path.write_text(result.stdout)
        return str(path)

    def test_a_failed_ownership_read_must_not_remove_a_container_even_with_complete_fields(self):
        c = self.cluster
        spec, plan, _ = self.service(1, [0])
        receipt = self.preview("stop", spec["spec_id"])
        for phase, status, expected in (("check", 2, 3), ("check", 130, 130), ("remove", 130, 130)):
            with self.subTest(phase=phase, status=status):
                result = c.bash(r"""
python3() {
  command python3 "$@" || return $?
  if [[ $1 = -c && ${3:-} = "$PULSAR_MANAGED_LABEL" && ${5:-} = "$PULSAR_RANK_LABEL" ]]; then
    local phase=check
    if [[ " ${FUNCNAME[*]} " = *" remove_safe_managed_id_on_node "* ]]; then phase=remove; fi
    if [[ $phase = "$FAIL_PHASE" ]]; then
      echo "ownership read failed" >&2
      return "$FAIL_RC"
    fi
  fi
}
. "$REPO_DIR/scripts/stop-reviewed.sh" apply "$RECEIPT" stop "$SPEC"
""", RECEIPT=receipt, SPEC=spec["spec_id"], FAIL_PHASE=phase, FAIL_RC=str(status))
                self.assertIn("ownership read failed", result.stderr)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(c.removed(), [])
                self.assertTrue(c.recorded(plan))

    def test_an_interrupted_inventory_takes_precedence_over_an_empty_report(self):
        c = self.cluster
        spec, _, _ = self.service(1, [0])
        stub = c.root / "pulsar"
        stub.write_text("#!/bin/bash\n[[ $* = 'inventory --json' ]] || exit 2\nexit 130\n")
        stub.chmod(0o755)
        result = c.bash(r"""
runner="$REPO_DIR/scripts/stop-reviewed.sh"
REPO_DIR="$SERVICE_FIXTURE"
. "$runner" preview stop "$SPEC"
""", SPEC=spec["spec_id"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(c.removed(), [])

    def test_mixed_running_and_exited_service_requires_the_reviewed_states_and_ids(self):
        c = self.cluster
        spec, plan, (first, second) = self.service(2, [2, 3])
        first["state"] = "exited"
        c.write()
        args = ("--reference", self.reference(), "blocker", spec["spec_id"])
        receipt = self.preview(*args)
        self.assertNotIn("containers left", self.question)
        first["state"] = "running"
        c.write()
        self.refuse(receipt, *args)
        first["state"] = "exited"
        original = second["id"]
        second["id"] = "d" * 64
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))
        second["id"] = original
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(3), original), (c.node_id(2), first["id"])])
        self.assertFalse(c.recorded(plan))

    def test_mixed_survivors_still_require_proof_of_the_missing_role(self):
        c = self.cluster
        spec, plan, (first, second, missing) = self.service(3, [0, 1, 2])
        second["state"] = "exited"
        c.containers.remove(missing)
        c.write()
        args = ("--reference", self.reference(), "blocker", spec["spec_id"])
        receipt = self.preview(*args)
        self.assertIn("2 of 3 containers left", self.question)
        c.containers.append(missing)
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))
        c.containers.remove(missing)
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(1), second["id"]), (c.node_id(0), first["id"])])
        self.assertFalse(c.recorded(plan))

    def test_partial_service_removes_only_the_reviewed_survivor_after_every_machine_answers(self):
        c = self.cluster
        spec, plan, (first, survivor) = self.service(2, [2, 3])
        c.containers.remove(first)
        c.write()
        args = ("--reference", self.reference(), "blocker", spec["spec_id"])
        receipt = self.preview(*args)
        self.assertIn("1 of 2 containers left", self.question)
        self.assertIn(c.hostname(3), self.question)
        self.assertNotIn(c.hostname(2), self.question)
        # Reappearing roles and replacement containers need a new plan.
        c.containers.append(first)
        c.write()
        self.refuse(receipt, *args)
        c.containers[:] = [{**survivor, "id": "d" * 64}]
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))
        c.containers[:] = [survivor]
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(3), survivor["id"])])
        self.assertFalse(c.recorded(plan))

    def test_partial_candidate_uses_the_saved_name_when_the_catalog_has_no_profile(self):
        c = self.cluster
        spec, plan, (first, survivor) = self.service(2, [2, 3], catalog=False)
        c.containers.remove(first)
        c.write()
        args = ("--reference", self.reference(), "switch", spec["spec_id"])
        receipt = self.preview(*args)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(3), survivor["id"])])
        self.assertFalse(c.recorded(plan))

    def test_partial_candidate_without_a_record_needs_one_observed_name(self):
        c = self.cluster
        spec, _, (first, second, missing) = self.service(3, [0, 1, 2], catalog=False, record=False)
        c.containers.remove(missing)
        c.write()
        args = ("--reference", self.reference(), "blocker", spec["spec_id"])
        receipt = self.preview(*args)
        second["name"] = "different"
        c.write()
        self.refuse(receipt, *args)
        other = c.script(COMMAND, "preview", "blocker", spec["spec_id"])
        self.assertEqual(other.returncode, 3, other.stderr)
        self.assertEqual(c.removed(), [])
        second["name"] = first["name"]
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(1), second["id"]), (c.node_id(0), first["id"])])

    def test_partial_service_without_a_record_uses_only_the_confirmed_default_order(self):
        c = self.cluster
        spec, _, (survivor, second) = self.service(2, [0, 1], record=False)
        c.containers.remove(second)
        c.write()
        args = ("--reference", self.reference(), "restart", spec["spec_id"])
        receipt = self.preview(*args)
        self.assertIn("1 of 2 containers left", self.question)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(0), survivor["id"])])

    def test_a_replacement_since_planning_is_refused_before_the_stop_question(self):
        c = self.cluster
        spec, plan, (container,) = self.service(1, [0])
        args = ("--reference", self.reference(), "restart", spec["spec_id"])
        self.preview(*args)
        container["id"] = "a" * 64
        c.write()
        result = c.script(COMMAND, "preview", *args)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("changed since the plan", result.stderr)
        self.assertTrue(c.recorded(plan))
        self.assertEqual(c.removed(), [])

    def test_switch_validates_all_stops_before_removing_any_in_the_reviewed_order(self):
        c = self.cluster
        first, _, _ = self.service(1, [0])
        last, _, _ = self.service(1, [1], variant=1)
        # Creating a second service reloads the first container from disk.
        one, two = c.containers
        ordered = sorted([(first["spec_id"], one), (last["spec_id"], two)], reverse=True)
        args = ("--reference", self.reference(), "switch", *(key for key, _ in ordered))
        receipt = self.preview(*args)
        self.refuse(receipt, *args[:3], *reversed(args[3:]))
        self.assert_logged_selection(None, None)
        original = ordered[1][1]["id"]
        ordered[1][1]["id"] = "b" * 64
        c.write()
        self.assertIn("b" * 64, [row["id"] for row in c.remaining()])
        self.refuse(receipt, *args)
        ordered[1][1]["id"] = original
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(item["node"], item["id"]) for _, item in ordered])
        self.assert_logged_selection(None, [item["node"] for _, item in ordered])

    def discovery(self, *, missing=2):
        c = self.cluster
        path = c.root / "state/cluster-changes.json"
        absent = [] if missing is None else [{"node_id": c.node_id(missing), "answered": False,
                                             "position": missing, "hostname": f"machine-{missing}"}]
        saved.save_changes(dict(topology_id=c.topology_id, result="changed" if absent else "unchanged",
                                issues=[], missing=absent, found=[], changed=[], untrusted=[]), path)
        return saved.review_key(saved.load_changes(path))

    def test_a_membership_stop_requires_the_same_discovery_under_the_lock(self):
        c = self.cluster
        spec, plan, _ = self.service(1, [0])
        reference = self.reference()
        key = self.discovery()
        args = ("--reference", reference, "--discovery", key, "membership", spec["spec_id"])
        receipt = self.preview(*args)
        different = self.discovery(missing=1)
        self.refuse(receipt, *args)
        self.refuse(receipt, *args[:3], different, *args[4:])
        self.discovery(missing=None)
        self.refuse(receipt, *args)
        (c.root / "state/cluster-changes.json").unlink()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))
        self.assertEqual(self.discovery(), key)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(c.removed()), 1)

    def test_a_new_service_stops_the_membership_plan_before_any_removals(self):
        c = self.cluster
        spec, plan, _ = self.service(1, [0])
        args = ("--reference", self.reference(), "--discovery", self.discovery(), "membership", spec["spec_id"])
        receipt = self.preview(*args)
        self.service(1, [1], variant=1)
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))

    def test_file_blocker_requires_the_selected_containers_on_the_same_machines(self):
        c = self.cluster
        spec, plan, (first, second) = self.service(2, [2, 3])
        path = c.root / "blocked.json"
        args = ("--blocked-plan", str(path), "blocker", spec["spec_id"])

        def detail(row):
            return {"code": "container-reference", "node_id": row["node"],
                    "container": {"spec_id": spec["spec_id"], "id": row["id"]}}

        initial = [detail(first), detail(second)]
        for changed in ([], [detail(first), dict(detail(second), node_id=c.node_id(0))],
                        [detail(first), detail(dict(second, id="d" * 64))],
                        [detail(dict(first, id=first["id"][:12]))]):
            with self.subTest(details=changed):
                path.write_text(json.dumps({"eligible": False, "blocker_details": changed}))
                result = c.script(COMMAND, "preview", *args)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(c.removed())

        def blocked(rows):
            path.write_text(json.dumps({"plan": {"eligible": False, "blocker_details": rows}}))

        blocked(initial)
        receipt = self.preview(*args)
        blocked(initial[:1])
        self.refuse(receipt, *args)
        blocked(initial)
        original = second["id"]
        second["id"] = "f" * 64
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))
        second["id"] = original
        c.write()
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(3), original), (c.node_id(2), first["id"])])

    def test_selected_stop_refuses_a_replacement_even_before_the_question(self):
        c = self.cluster
        spec, plan, (container,) = self.service(1, [0])
        args = ("--reference", self.reference(), "stop", spec["spec_id"])
        container["id"] = "a" * 64
        c.write()
        result = c.script(COMMAND, "preview", *args)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(c.removed())
        self.assertTrue(c.recorded(plan))

    def test_a_selected_stop_compares_only_the_selected_service_and_its_machines(self):
        c = self.cluster
        spec, plan, (container,) = self.service(1, [0])
        args = ("--reference", self.reference(), "stop", spec["spec_id"])
        receipt = self.preview(*args)
        _, other, (unrelated,) = self.service(1, [2], variant=1)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(0), container["id"])])
        self.assertFalse(c.recorded(plan))
        self.assertEqual(c.remaining(), [unrelated])
        self.assertTrue(c.recorded(other))

    def test_a_replacement_under_the_same_spec_and_plan_is_not_approved(self):
        c = self.cluster
        spec, plan, (container,) = self.service(1, [0])
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        self.refuse(receipt, "stop-all")
        self.refuse(receipt, "restart", spec["spec_id"])
        container["id"] = "a" * 64
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(c.recorded(plan))

    def test_an_unrelated_invalid_plan_does_not_block_a_selected_launch(self):
        c = self.cluster
        spec, active, (selected,) = self.service(1, [0])
        _, other, (untouched,) = self.service(1, [1], variant=1)
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        c.store.put("service-plans", other["plan_id"], dict(other, port=9000))
        self.assertEqual(self.preview(*args), receipt)
        result = c.script(COMMAND, "preview", "stop-all")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(selected["node"], selected["id"])])
        self.assertEqual(c.remaining(), [untouched])
        self.assertFalse(c.recorded(active))
        self.assertTrue(c.recorded(other))

    def test_an_invalid_selected_plan_or_unreadable_index_blocks_the_stop(self):
        c = self.cluster
        spec, active, _ = self.service(1, [0])
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        c.store.put("service-plans", active["plan_id"], dict(active, port=9000))
        self.refuse(receipt, *args)
        c.store.put("service-plans", active["plan_id"], active)
        index = c.store.get("services", active["service_id"])
        for changed in ({"selected_spec_id": spec["spec_id"]}, dict(index, plan_id="f" * 64),
                        dict(index, selected_spec_id="e" * 64)):
            with self.subTest(changed=changed):
                c.store.put("services", active["service_id"], changed)
                result = c.script(COMMAND, "preview", *args)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.refuse(receipt, *args)

    def test_stop_preserves_a_record_without_a_matching_launch_label(self):
        c = self.cluster
        _, old, (legacy,) = self.service(1, [0], labels={PLAN_LABEL: None, SELECTED_SPEC_LABEL: None,
                                                         SPEC_LABEL: None})
        _, different, (current,) = self.service(1, [1], variant=1, labels={PLAN_LABEL: "d" * 64})
        receipt = self.preview("stop-all")
        result = c.script(COMMAND, "apply", receipt, "stop-all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(c.removed(), [(row["node"], row["id"]) for row in (legacy, current)])
        self.assertTrue(c.recorded(old))
        self.assertTrue(c.recorded(different))

    def test_a_pair_with_an_overlapping_record_retires_only_the_observed_launch(self):
        c = self.cluster
        spec, manifest = c.spec(2, 0)
        observed = c.plan(spec, manifest, [0, 1])
        pair = c.run(observed)
        # Simulate a second saved placement without starting a second service.
        other = c.plan(spec, manifest, [1, 2], record=False)
        c.store.put("service-plans", other["plan_id"], other)
        c.store.put("services", other["service_id"], {key: other[key] for key in
                                                      ("service_id", "plan_id", "selected_spec_id")})
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(row["node"], row["id"]) for row in reversed(pair)])
        self.assertFalse(c.recorded(observed))
        self.assertTrue(c.recorded(other))

    def test_a_new_or_missing_service_invalidates_global_approval(self):
        c = self.cluster
        self.service(1, [0])
        first = self.preview("stop-all")
        self.service(1, [1], variant=1)
        self.refuse(first, "stop-all")
        both = self.preview("stop-all")
        c.containers.pop(0)
        c.write()
        self.refuse(both, "stop-all")

    def test_guarded_refusal_identifies_the_recovery_only_for_the_observed_trial(self):
        c = self.cluster
        spec, _, rows = self.service(2, [2, 1], guarded=True)
        for matched in (True, False):
            if not matched:
                rows[0]["labels"][PLAN_LABEL] = "f" * 64
                c.write()
            refused = c.script(COMMAND, "preview", "stop", spec["spec_id"])
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertEqual("After its controller exits" in refused.stderr, matched, refused.stderr)
            self.assertEqual("./pulsar stop SPEC" in refused.stderr, matched)
            self.assertEqual(c.removed(), [])

    def test_an_unreachable_idle_machine_refuses_both_preview_and_application(self):
        c = self.cluster
        self.service(1, [0])
        receipt = self.preview("stop-all")
        env = {"SERVICE_UNREACHABLE": c.node_id(2)}
        result = c.script(COMMAND, "preview", "stop-all", **env)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.refuse(receipt, "stop-all", **env)

    def test_a_different_order_of_saved_machines_refuses_the_operation(self):
        c = self.cluster
        self.service(1, [0])
        receipt = self.preview("stop-all")
        changed = c.changed_membership()
        c.fixture.path.write_bytes(changed.read_bytes())
        c.fixture.config.write_bytes(Path(str(changed) + ".ssh-config").read_bytes())
        self.refuse(receipt, "stop-all")

    def two_singles(self):
        c = self.cluster
        spec, manifest = c.spec(1, 0)
        plans = [c.plan(spec, manifest, [i]) for i in (0, 1)]
        for plan in plans:
            c.run(plan)
        return spec["spec_id"], plans

    def test_independent_launches_with_different_effective_specs_require_each_record(self):
        from unittest import mock
        from release_spec import serving
        from scripts.container_runtime import build_plan

        def override(spec, selected_id, facts, prepared):
            effective = serving.apply_overrides(spec, {"container": {"network_mode": "host"}})
            return build_plan(effective, selected_id, facts, prepared, selected_spec=spec)

        c = self.cluster
        spec, manifest = c.spec(1, 0)
        conf = spec["spec_id"]
        first = c.plan(spec, manifest, [1])
        with mock.patch("support.service_cluster.build_plan", side_effect=override):
            second = c.plan(spec, manifest, [2])
        self.assertNotEqual(second["spec_id"], conf)
        c.run(first)
        c.run(second)
        reference = self.reference()
        doc = json.loads(Path(reference).read_text())
        service = doc["services"][0]
        self.assertIsNone(service["spec_id"])
        ids = [node["node_id"] for node in c.nodes]
        records = recorded_bindings(c.store)
        for action, specs in (("stop", [conf]), ("stop-all", [])):
            group = review.scope(doc, c.topology_id, ids, records, action, specs)
            self.assertEqual([s["effective"] for s in group["services"]], [conf, second["spec_id"]])
            self.assertIn(f"modified recipe [{second['spec_id'][:12]}]", review.question(group))
            for incomplete in (records[:1], records[1:], records + records[:1]):
                with self.assertRaises(review.Refusal):
                    review.scope(doc, c.topology_id, ids, incomplete, action, specs)
            for change in ("missing", "different", "selected", "aggregate", "same", "repeated"):
                bad = deepcopy(doc)
                row = bad["services"][0]
                one, two = row["ranks"]
                if change == "missing":
                    one["labels"].pop(SPEC_LABEL)
                elif change == "different":
                    one["labels"][SPEC_LABEL] = "b" * 64
                elif change == "selected":
                    one["labels"][SELECTED_SPEC_LABEL] = "b" * 64
                elif change == "aggregate":
                    row["spec_id"] = conf
                elif change == "same":
                    one["labels"][SPEC_LABEL] = two["labels"][SPEC_LABEL]
                else:
                    one["labels"][PLAN_LABEL] = two["labels"][PLAN_LABEL]
                with self.subTest(action=action, change=change), self.assertRaises(review.Refusal):
                    review.scope(bad, c.topology_id, ids, records, action, specs)
        args = ("--reference", reference, "stop", conf)
        preview = c.script(COMMAND, "preview", *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        _, here, there = preview.stdout.splitlines()
        self.assertNotIn("modified recipe", here)
        receipt, node, machine, question = there.split("\t")
        self.assertEqual(node, c.node_id(2))
        self.assertEqual(machine, f"{c.hostname(2)} (running)")
        self.assertIn(f"modified recipe [{second['spec_id'][:12]}]", question)
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(2), c.containers[1]["id"])])
        self.assertTrue(c.recorded(first))
        self.assertFalse(c.recorded(second))

    def test_a_stop_review_distinguishes_running_and_exited_launches_of_one_recipe(self):
        c = self.cluster
        conf, plans = self.two_singles()
        c.containers[1]["state"] = "exited"
        c.write()
        result = c.script(COMMAND, "preview", "stop", conf)
        self.assertEqual(result.returncode, 0, result.stderr)
        _, live, exited = result.stdout.splitlines()
        group = self.preview("stop-all")
        for position, (row, status) in enumerate(((live, "running"), (exited, "exited"))):
            _, node, label, question = row.split("\t")
            self.assertEqual(node, c.node_id(position))
            self.assertEqual(label, f"{c.hostname(position)} ({status})")
            self.assertIn(label, question)
            self.assertIn(label, self.question)
        c.containers[1]["state"] = "running"
        c.write()
        self.refuse(exited.split("\t")[0], "stop", conf)
        self.refuse(group, "stop-all")
        self.assertTrue(all(c.recorded(p) for p in plans))

    def test_a_one_machine_recipe_can_stop_just_the_chosen_launch(self):
        c = self.cluster
        spec, (first, second) = self.two_singles()
        args = ("--reference", self.reference(), "stop", spec)
        preview = c.script(COMMAND, "preview", *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        heading, here, there = preview.stdout.splitlines()
        self.assertEqual(heading, f"machines\t{spec[:12]}")
        receipt, node, machine, question = there.split("\t")
        self.assertEqual(node, c.node_id(1))
        self.assertNotEqual(here.split("\t")[0], receipt)
        self.assertEqual(machine, f"{c.nodes[1]['hostname']} (running)")
        self.assertIn(machine, question)
        self.assertNotIn(c.nodes[0]["hostname"], question)
        self.assertIn("Model files, pins and archives are kept", question)
        self.assertEqual(c.removed(), [])
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(1), c.containers[1]["id"])])
        self.assert_logged_selection(spec, [c.node_id(1)])
        self.assertTrue(c.recorded(first))
        self.assertFalse(c.recorded(second))

    def test_stop_distinguishes_colliding_specs_in_the_picker_and_both_questions(self):
        c = self.cluster
        conf, _ = self.two_singles()
        # Another service on the same machine has the same name and a
        # modified recipe. Only the last digit distinguishes the three specs.
        other, effective = [conf[:-1] + digit for digit in "abc" if digit != conf[-1]][:2]
        spec, manifest = c.spec(1, 1, catalog=False)
        plan = c.plan(spec, manifest, [1], record=False)
        container, = c.run(plan, labels={PREFIX + "conf": other, SELECTED_SPEC_LABEL: other, SPEC_LABEL: effective})
        container["cmd"].extend(["--served-model-name", "example/service-synthetic"])
        c.write()

        preview = c.script(COMMAND, "preview", "stop", conf)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        header, _, second = preview.stdout.splitlines()
        receipt, node, machine, question = second.split("\t")
        self.assertEqual(node, c.node_id(1))
        self.assertEqual(header, f"machines\t{conf}")
        self.assertIn(f"[{conf}] on {machine}", question)
        picked = c.bash(r"""
. "$REPO_DIR/scripts/ui.sh"
choose_index() { printf '%s\n' "$1" >&2; echo 1; }
choose_stop_machine <<<"$PREVIEW"
""", PREVIEW=preview.stdout.rstrip(), COLUMNS="44")
        self.assertEqual(picked.returncode, 0, picked.stderr)
        self.assertLessEqual(max(map(len, picked.stderr.splitlines())), 44)
        self.assertIn(f"[{conf}]", "".join(picked.stderr.split()))
        self.assertEqual(picked.stdout.splitlines(), [node, receipt, question])
        self.assertEqual(machine, f"{c.hostname(1)} (running)")
        modified = f"[{other}] (modified recipe [{effective}]) on {c.hostname(1)}"
        self.preview("stop", other)
        self.assertIn(modified, self.question)
        self.preview("stop-all")
        self.assertIn(modified, self.question)
        self.assertIn(f"[{conf}] on {machine}", self.question)

    def test_stop_all_reviews_both_independent_launches_and_cannot_use_an_individual_approval(self):
        c = self.cluster
        spec, plans = self.two_singles()
        preview = c.script(COMMAND, "preview", "stop", spec)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        receipt = preview.stdout.splitlines()[1].split("\t")[0]
        self.refuse(receipt, "stop-all")
        group = self.preview("stop-all")
        self.refuse(group, "stop", spec)
        for machine in c.nodes[:2]:
            self.assertIn(machine["hostname"], self.question)
        result = c.script(COMMAND, "apply", group, "stop-all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(c.node_id(i), row["id"]) for i, row in enumerate(c.containers)])
        self.assertFalse(any(c.recorded(plan) for plan in plans))

    def test_no_machine_choice_for_distributed_ambiguous_or_replaced_containers(self):
        c = self.cluster
        spec, plans = self.two_singles()
        reference = self.reference()
        inventory = json.loads(Path(reference).read_text())
        service = inventory["services"][0]
        ids = [node["node_id"] for node in c.nodes]
        records = recorded_bindings(c.store)
        self.assertTrue(review.separate_launches(service))
        duplicate = deepcopy(inventory)
        for node in duplicate["nodes"].values():
            node["hostname"] = "same-name"
        group = review.scope(duplicate, c.topology_id, ids, records, "stop-all", [])
        for position in (0, 1):
            self.assertIn(f"same-name [{ids[position]}]", review.question(group))
        for action in ("restart", "switch", "blocker", "membership"):
            with self.assertRaises(review.Refusal):
                review.scope(inventory, c.topology_id, ids, records, action, [spec])
        for change in ("machine", "plan", "distributed", "unsafe", "unknown"):
            bad = deepcopy(service)
            first, second = bad["ranks"]
            if change == "machine":
                first["node"] = second["node"]
            elif change == "plan":
                first["labels"][PLAN_LABEL] = second["labels"][PLAN_LABEL]
            elif change == "distributed":
                first["labels"][PREFIX + "world-size"] = "2"
            elif change == "unsafe":
                first["safe_to_stop"] = False
            else:
                first["labels"].pop(PLAN_LABEL)
            self.assertFalse(review.separate_launches(bad), change)
            with self.assertRaises(review.Refusal):
                review.scope(dict(inventory, services=[bad]), c.topology_id, ids, records, "stop", [spec])
        args = ("--reference", reference, "stop", spec)
        preview = c.script(COMMAND, "preview", *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        receipt = preview.stdout.splitlines()[1].split("\t")[0]
        c.containers[0]["id"] = "f" * 64
        c.write()
        self.refuse(receipt, *args)
        self.assertTrue(all(c.recorded(plan) for plan in plans))

    def test_a_nondefault_pair_stops_in_role_order_and_preserves_the_other_service(self):
        c = self.cluster
        _, other, (kept,) = self.service(1, [0])
        spec, plan, pair = self.service(2, [2, 3])
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        self.assertIn(f"{c.hostname(2)}, {c.hostname(3)}", self.question)
        self.assertNotIn(c.hostname(0), self.question)
        result = c.script(COMMAND, "apply", receipt, *args, SERVICE_SSH_READS_STDIN="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(row["node"], row["id"]) for row in reversed(pair)])
        self.assert_logged_selection(spec["spec_id"], [c.node_id(2), c.node_id(3)])
        self.assertEqual(c.remaining(), [kept])
        self.assertTrue(c.recorded(other))
        self.assertFalse(c.recorded(plan))

    def assert_emergency_reviewed_stop(self):
        c = self.cluster
        spec, plan, (selected,) = self.service(1, [0])
        _, other, (kept,) = self.service(1, [1], variant=1)
        args = ("--reference", self.reference(), "stop", spec["spec_id"])
        receipt = self.preview(*args)
        # An unavailable job index never authorizes a different Stop.
        self.refuse(receipt, "stop-all")
        result = c.script(COMMAND, "apply", receipt, *args)
        self.assertIn("without a request record", " ".join(result.stderr.split()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(selected["node"], selected["id"])])
        self.assertEqual(c.remaining(), [kept])
        self.assertFalse(c.recorded(plan))
        self.assertTrue(c.recorded(other))

    def test_reviewed_stop_when_the_request_store_is_busy(self):
        from scripts.job_store import Store
        with Store(self.cluster.root).transaction(create=True):
            self.assert_emergency_reviewed_stop()

    def test_reviewed_stop_when_the_request_store_is_unavailable(self):
        unusable = self.cluster.root / "unavailable"
        unusable.write_text("not a directory")
        self.cluster.env["PULSAR_JOB_TEST_ROOT"] = str(unusable)
        self.assert_emergency_reviewed_stop()
        self.assertEqual(unusable.read_text(), "not a directory")

    def test_a_claimed_inherited_lock_cannot_bypass_the_comparison(self):
        c = self.cluster
        self.service(1, [0])
        result = c.script(COMMAND, "apply", self.preview("stop-all"), "stop-all",
                          PULSAR_MODEL_LIBRARY_LOCK_FD="9", PULSAR_MODEL_LIBRARY_LOCK_MODE="exclusive")
        self.assertEqual(result.returncode, 75)
        self.assertIn("lifecycle lock", result.stderr)
        self.assertEqual(c.removed(), [])

    def test_a_guarded_trial_taking_the_lock_after_preview_refuses_before_removal(self):
        c = self.cluster
        spec, plan, _ = self.service(1, [0])
        receipt = self.preview("stop", spec["spec_id"])
        # The controller's process name and open lock file identify a running trial.
        holder = c.root / "guarded-serving.sh"
        holder.write_text('set -eu\nexec {fd}>"$PULSAR_MODEL_LIBRARY_LOCK_FILE"\nflock -s "$fd"\n"$@"\n')
        result = c.bash('bash "$HOLDER" "$REPO_DIR/scripts/stop-reviewed.sh" apply "$RECEIPT" stop "$SPEC"',
                        HOLDER=str(holder), RECEIPT=receipt, SPEC=spec["spec_id"],
                        PULSAR_MODEL_LIBRARY_LOCK_FILE=str(c.root / "guard.lock"),
                        PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="0")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("A guarded trial is active", result.stderr)
        self.assertEqual(c.removed(), [])
        self.assertTrue(c.recorded(plan))

    def test_menu_preserves_the_lock_refusal_after_confirmation(self):
        c = self.cluster
        spec, plan, _ = self.service(1, [0])
        for event, reason in (("guarded-serving", "A guarded trial is active"),
                              ("caller", "caller already holds the lifecycle lock"),
                              ("waiting", "the model library is busy")):
            with self.subTest(event=event):
                # Only the guarded controller has the special process name.
                holder = c.root / (event + ".sh")
                holder.write_text('''set -eu
REPO_DIR=$1
. "$REPO_DIR/scripts/ui.sh"
spin() { shift; "$@"; }
confirm() {
    if [ "$EVENT" = caller ]; then
        export PULSAR_MODEL_LIBRARY_LOCK_FD=9
    else
        exec {fd}>"$PULSAR_MODEL_LIBRARY_LOCK_FILE"
        flock -s "$fd"
    fi
}
rc=0
reviewed_stop stop "$SPEC" || rc=$?
test "$STOP_APPLY_STARTED" = 0
exit "$rc"
''')
                result = c.bash('bash "$HOLDER" "$REPO_DIR"', HOLDER=str(holder), EVENT=event,
                                SPEC=spec["spec_id"], PULSAR_MODEL_LIBRARY_LOCK_FILE=str(c.root / "review.lock"),
                                PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="0")
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn("Nothing was stopped.", result.stdout)
                self.assertNotIn("model library is busy", result.stdout)
                self.assertNotIn("when it is free", result.stdout)
                self.assertEqual(c.removed(), [])
                self.assertTrue(c.recorded(plan))

    def test_comparison_runs_under_the_exclusive_lock_and_refusal_releases_it(self):
        c = self.cluster
        spec, _, (row,) = self.service(1, [0])
        args = ("stop", spec["spec_id"])
        receipt = self.preview(*args)
        lock = c.root / "test.lock"
        lock.touch()
        c.env.update(PULSAR_MODEL_LIBRARY_LOCK_FILE=str(lock))
        # Attempt a shared lock from every Docker subprocess, including
        # the ones that populate the fresh inventory before comparison.
        docker = c.root / "bin/docker"
        marker = "args = sys.argv[1:]"
        source = docker.read_text()
        self.assertIn(marker, source)
        docker.write_text(source.replace(marker, marker + """
import fcntl
with open(os.environ["PULSAR_MODEL_LIBRARY_LOCK_FILE"]) as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        state = "locked"
    else:
        state = "unlocked"
with open(os.path.join(root, "inventory-locks"), "a") as log:
    print(state, args[0], file=log)
"""))
        row["id"] = "a" * 64
        c.write()
        self.refuse(receipt, *args)
        calls = (c.root / "inventory-locks").read_text().splitlines()
        self.assertIn("locked inspect", calls)
        self.assertEqual({line.split()[0] for line in calls}, {"locked"})
        with lock.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_partial_failure_stops_before_the_next_step_and_keeps_the_record(self):
        c = self.cluster
        lock = c.root / "test.lock"
        c.env.update(PULSAR_MODEL_LIBRARY_LOCK_FILE=str(lock))
        _, plan, ranks = self.service(3, [0, 1, 2])
        result = c.script(COMMAND, "apply", self.preview("stop-all"), "stop-all", SERVICE_RM_KEEPS=c.node_id(1))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Removed 1 container", result.stderr)
        self.assertIn(c.hostname(1), result.stderr)
        self.assertIn("uncertain", result.stderr)
        self.assertEqual(c.remaining(), ranks[:2])
        self.assertEqual(len(c.removed()), 2)
        self.assertTrue(c.recorded(plan))
        with lock.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_no_lock_during_review_and_exclusive_lock_through_removal(self):
        c = self.cluster
        _, _, (first,) = self.service(1, [0], catalog=False, record=False)
        lock = c.root / "test.lock"
        c.env.update(PULSAR_MODEL_LIBRARY_LOCK_FILE=str(lock), PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="0")
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            receipt = self.preview("stop-all")
            result = c.script(COMMAND, "apply", receipt, "stop-all")
            self.assertEqual(result.returncode, 75)
            self.assertIn("the model library is busy", result.stderr)
            self.assertEqual(c.removed(), [])
        # Insert a new service only when removal starts. The checked list must
        # be the only source of IDs, even for Stop all.
        _, _, (late,) = self.service(1, [1], variant=1)
        c.containers.pop()
        c.write()
        docker = c.root / "bin/docker"
        original = docker.read_text()
        marker = '    trace("docker rm "'
        self.assertIn(marker, original)
        docker.write_text(original.replace(marker, f"""
    import fcntl
    with open(os.environ["PULSAR_MODEL_LIBRARY_LOCK_FILE"]) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            sys.exit("removal lacked the exclusive lock")
    everything.append({late!r})
""" + marker))
        result = c.script(COMMAND, "apply", receipt, "stop-all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.removed(), [(first["node"], first["id"])])
        self.assertEqual(c.remaining(), [late])
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
