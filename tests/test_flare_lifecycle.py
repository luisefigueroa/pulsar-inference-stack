"""Replay changed Flare launches against the synthetic four-node serving fixture."""
from copy import deepcopy
import json
import unittest

from scripts import service_verification
from tests import test_flare_serving


class FlareLifecycle(unittest.TestCase):
    def setUp(self):
        # Use the synthetic installation without inheriting the schema-7 tests.
        self.fixture = test_flare_serving.FlareServing()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def recorded_plan(self):
        c = self.fixture.cluster
        record, = c.store.records("services")
        plan = c.store.get("service-plans", record["plan_id"])
        self.assertEqual(plan["schema_version"], 8)
        self.assertEqual(plan["port"], 8123)
        self.assertNotEqual(plan["spec_id"], self.fixture.name)
        return plan

    def stop_review(self):
        f = self.fixture
        preview = f.menu("stop-reviewed.sh", "preview", "stop", f.name)
        f.success(preview)
        return ("stop-reviewed.sh", "apply", preview.stdout.splitlines()[0], "stop", f.name)

    def test_observe_rejects_changed_endpoint_identity_rank_and_mount(self):
        f = self.fixture
        c = f.cluster
        f.success(f.edited_start("--json"))
        plan = self.recorded_plan()
        before = c.remaining()
        ids = [row["id"] for row in before]
        observation = f.observe("observe", "--full")
        service_verification.confirm(plan, observation, ids)
        ranks = observation["ranks"]
        for key, value in (
                ("api_url", "http://" + c.nodes[0]["control"]["ip"] + ":8000"),
                ("launch_plan_id", "a" * 64),
                ("ranks", [*ranks[:-1], {**ranks[-1], "container_id": "a" * 64}])):
            with self.subTest(changed=key), self.assertRaises(service_verification.Unverified):
                service_verification.confirm(plan, {**observation, key: value}, ids)

        # Change what Docker reports, leaving the plan and ownership labels intact.
        c.forget_calls()
        for rank, flag, value in ((0, "--port", "8000"), (2, "--rank", "1"), (3, "--mount", None)):
            with self.subTest(rank=rank, changed=flag):
                c.containers = deepcopy(before)
                argv = c.containers[rank]["argv"]
                index = argv.index(flag) + 1
                argv[index] = value if value else argv[index].replace("src=/", "src=/other/")
                c.write()
                result = c.pulsar("observe", f.name, "--json", BASH_ENV=str(f.root / "start-env.sh"))
                f.refused(result)
                reason = "model mount differs" if flag == "--mount" else "engine command differs"
                self.assertIn(f"rank {rank}: {reason}", result.stderr + result.stdout)
        status = f.observe("status")
        self.assertFalse(status["verified"])
        self.assertIsNone(status["api_url"])
        self.assertIsNone(status["healthy"])
        self.assertFalse(any(line.startswith("api ") for line in c.trace()))
        self.assertTrue(c.recorded(plan))

    def test_replacement_cannot_inherit_stop_review_or_selected_logs(self):
        f = self.fixture
        c = f.cluster
        f.success(f.edited_start("--json"))
        self.recorded_plan()
        owned = c.remaining()
        unrelated = c.run(c.plan(*c.spec(1), [0]))
        records = c.store.records("services")
        review = self.stop_review()
        c.forget_calls()
        # The locked inventory matches. The final name lookup finds a replacement.
        f.refused(f.menu(*review, SERVICE_CHANGE_AT_LOOKUP=c.node_id(3)))
        changed = c.remaining()
        self.assertNotEqual(changed[3]["id"], owned[3]["id"])
        self.assertEqual(changed[:3], owned[:3])
        self.assertEqual(changed[4:], unrelated)
        f.refused(f.menu(*review))
        logs = c.pulsar("logs", f.name, "--tail", "1",
                        _PULSAR_LOG_CONTAINERS=",".join(row["id"] for row in owned))
        f.refused(logs)
        self.assertEqual(logs.returncode, 3)
        calls = c.calls()["docker"]
        self.assertEqual([(node, cmd[-1]) for node, cmd in calls if cmd[0] == "logs"],
                         [(row["node"], row["id"]) for row in owned[:3]])
        self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in calls))
        self.assertEqual(c.remaining(), changed)
        self.assertEqual(c.store.records("services"), records)

    def test_interrupted_start_and_peer_loss_require_review_of_surviving_ranks(self):
        f = self.fixture
        c = f.cluster
        result = f.edited_start("--json", SERVICE_AFTER_RANK="2", SERVICE_AFTER_RANK_DOES="interrupt")
        f.refused(result)
        # The simulated signal reaches only the child launcher. The CLI reports its blocker.
        error = json.loads(result.stdout)["error"]
        self.assertEqual((result.returncode, error["code"]), (1, "prerequisite_failed"))
        blocker, = error["details"]
        plan = self.recorded_plan()
        self.assertEqual((blocker["blocker"], blocker["rank"], blocker["service_id"]),
                         ("start_interrupted", 2, plan["service_id"]))
        owned = c.remaining()
        self.assertEqual([row["node"] for row in owned], [c.node_id(i) for i in range(3)])
        # Even the unstarted peer must answer before Stop can establish absence.
        f.refused(c.pulsar("stop", f.name, "--json", SERVICE_UNREACHABLE=c.node_id(3)))
        self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in c.calls()["docker"]))
        self.assertEqual(c.remaining(), owned)
        self.assertTrue(c.recorded(plan))

        review = self.stop_review()
        f.refused(f.menu(*review, SERVICE_FAIL_NODE=c.node_id(1), SERVICE_FAIL_AT="rm", SERVICE_FAIL_STATUS="255"))
        survivors = [dict(owned[1], state="exited"), owned[2]]
        self.assertEqual(c.remaining(), survivors)
        self.assertEqual(c.removed(), [(owned[0]["node"], owned[0]["id"])])
        self.assertTrue(c.recorded(plan))
        c.forget_calls()
        f.refused(f.menu(*review))
        self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in c.calls()["docker"]))
        self.assertEqual(c.remaining(), survivors)
        self.assertTrue(c.recorded(plan))

        f.success(f.menu(*self.stop_review()))
        self.assertEqual(c.removed(), [(row["node"], row["id"]) for row in survivors])
        self.assertFalse(c.remaining() or c.store.records("services"))
        self.assertEqual(c.store.get("service-plans", plan["plan_id"]), plan)
