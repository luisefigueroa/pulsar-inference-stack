"""Models and disk space…: the page, Free up space…, Keep, Back up and Check, and their plans,
projected from hand-built catalog rows, model files scans and storage budgets. Nothing here
reaches a node."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.node_names import NodeNames  # noqa: E402
from scripts import models_page as mp  # noqa: E402
from tests.test_catalog_menu import checked  # noqa: E402
from tests.test_cluster_menu import FORBIDDEN, STANDALONE_FORBIDDEN  # noqa: E402

G = 1024**3
T = 1024**4
SPEC, OTHER, THIRD = "ab" * 32, "cd" * 32, "ef" * 32
MODEL, DRAFT, OTHER_FILES, LOOSE = "11" * 32, "22" * 32, "33" * 32, "44" * 32
NAMES = NodeNames({"n0": "spark-1", "n1": "spark-2", "n2": "spark-3"}, ["n0", "n1", "n2"])
MANAGED = "io.pulsar.gb10.managed"
SELECTED = "io.pulsar.gb10.selected-spec-id"


def utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = datetime.now(timezone.utc)


def binding(spec=SPEC, pinned=False):
    return {"spec_id": spec, "pinned": pinned}


def location(node, kind="prepared", *bindings, home=False, users=(), **fields):
    return {"node_id": node, "kind": kind, "hub_path": f"/fixture/{kind}/{node}", "path": f"/fixture/{kind}/{node}",
            "state": "present", "registered_home": home, "bindings": list(bindings), "bindings_observed": True,
            "pinned": any(item["pinned"] for item in bindings), "shared": len({item["spec_id"] for item in bindings}) > 1,
            "container_references": list(users), **fields}


def home(node, *bindings, **fields):
    return location(node, "home", *bindings, home=True, **fields)


def entry(manifest, model, locations, size=212 * G, specs=(), archive=None):
    return {"snapshot_manifest_id": manifest, "model_id": model, "model_commit": "c" * 40, "payload_bytes": size,
            "locations": locations, "archive": archive,
            "catalog_specs": [{"spec_id": spec, "snapshot": "target", "model_id": model} for spec in specs],
            "cleanup_spec_ids": list(specs)}


def node(identity, host, *, free=2 * T, unread=False, unfinished=()):
    scopes = [{"path": "/fixture/homes", "kind": "home", "status": "observed"},
              {"path": "/fixture/views", "kind": "prepared", "status": "observed"}]
    disks = [{"path": "/fixture/homes", "available": free, "total": 4 * T},
             {"path": "/fixture/views", "available": free, "total": 4 * T}]
    found = {"node_id": identity, "hostname": host, "observed_at": utc(NOW), "status": "observed", "error": "",
             "scopes": scopes, "disks": disks, "issues": [], "unidentified": list(unfinished), "container_error": "",
             "records": "observed"}
    if unread:
        found.update(status="unknown", error="node files not observed (exit 255)", scopes=[], disks=[],
                     observed_at=None, records="unreadable")
    return found


def files(snapshots, *, nodes=None, minutes=0):
    return {"schema_version": 1, "kind": "pulsar-model-file-inventory",
            "observed_at": utc(NOW - timedelta(minutes=minutes)),
            "nodes": nodes or [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3")],
            "snapshots": snapshots, "issues": []}


def budget(*, short=(), reserve=200 * G):
    """Each node can still copy 1 TiB, or is 10 GiB past its reserve when SHORT."""
    nodes = []
    for identity in ("n0", "n1", "n2"):
        available = reserve - 10 * G if identity in short else reserve + T
        nodes.append({"node_id": identity, "available": available, "used": 300 * G, "total": 4 * T,
                      "reserve": reserve, "limit": 3 * T, "path": "/fixture/views"})
    return {"schema_version": 1, "kind": "pulsar-storage-budget", "nodes": nodes}


def recipe(spec=SPEC, model="org/model", manifest=MODEL, *, home_node="n0", nodes=3, archive=None, **fields):
    # Match entry() by default. Named snapshots carry their own model commits.
    fields.setdefault("snapshot_revision", "c" * 40)
    if fields.get("snapshots"):
        fields["snapshots"] = {role: {"model_commit": "c" * 40, **member}
                               for role, member in fields["snapshots"].items()}
    row = checked(spec_id=spec, model_id=model, snapshot_manifest_id=manifest, local_state="ready",
                  geometry={"nodes": nodes, "tp": nodes, "pp": 1},
                  home={"node_id": home_node, "path": "/fixture/home", "verified_at": utc(NOW)} if home_node else None,
                  archive=archive, archive_age_seconds=4 * 86400 if archive else None, **fields)
    return row


def archived(days=4, *, manifest=MODEL):
    return {"snapshot_manifest_id": manifest, "verified": True, "verified_at": utc(NOW - timedelta(days=days)),
            "root": "/fixture/archive"}


def served(node_id="n1", spec=SPEC, managed=True, name="pulsar-model-r1"):
    labels = {MANAGED: "true", SELECTED: spec} if managed else {}
    return {"id": "c" * 64, "name": name, "running": True, "mounts": [f"/fixture/prepared/{node_id}"],
            "labels": labels}


def ready_model(*, pinned=False, users_on=None, archive=None):
    """org/model: its home on spark-1, which doubles as that node's copy, and copies on spark-2 and spark-3."""
    def users(node_id):
        return [served(node_id)] if users_on == node_id else []
    return entry(MODEL, "org/model", [
        home("n0", binding(pinned=pinned)),
        location("n1", "prepared", binding(pinned=pinned), users=users("n1")),
        location("n2", "prepared", binding(pinned=pinned))], specs=[SPEC], archive=archive)


def copy_record(node, spec=SPEC, *, pinned=False):
    kind = "home" if node == "n0" else "prepared"
    return {"node_id": node, "hub_path": f"/fixture/{kind}/{node}", "path": f"/fixture/{kind}/{node}",
            "is_home_view": kind == "home",
            "spec_id": spec, "snapshot_manifest_id": MODEL, "pinned": pinned}


def purge_preview(*actions, spec=SPEC, shared=False):
    """One record per action in Purge order, including releases that retain another recipe's copy."""
    return {"ok": True, "result": {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [],
                                            "views": [copy_record(node, spec) for node, _ in actions],
                                            "actions": [{"rank": rank, "node_id": node, "action": action,
                                                         "retained_bindings": int(shared)}
                                                        for rank, (node, action) in enumerate(actions)]},
                                   "incomplete_preparations": []}}


def cluster(rows, document, budget_document=None, *, archive_location="configured", saved=None):
    # Ages are counted from NOW, when the fixtures were made, not from when a test runs.
    return mp.Cluster(rows, document, (budget_document or budget())["nodes"], names=NAMES,
                      archive_location=archive_location, saved=saved, now=NOW)


def flat(text):
    return " ".join(text.split())


class Page(unittest.TestCase):
    def test_room_on_each_node_then_each_model_with_size_place_readiness_kept_and_archive(self):
        rows = [recipe(archive=archived()), recipe(OTHER, "org/other", OTHER_FILES, home_node="n1")]
        document = files([ready_model(pinned=True), entry(OTHER_FILES, "org/other", [home("n1")], 60 * G,
                                                           specs=[OTHER])])
        text = flat(mp.page(cluster(rows, document), width=100))
        self.assertIn("Models and disk space · checked less than a minute ago", text)
        self.assertIn("Room spark-1 2.00 TiB free · room for 1.00 TiB", text)
        self.assertIn("Models org/model · 212 GiB · home on spark-1 (also its copy there) · copies on spark-2 and "
                      "spark-3 ready to start (checked 2 hours ago) · kept · archived, verified 4 days ago", text)
        self.assertIn("org/other · 60.0 GiB · home on spark-2 · no copies on serving nodes", text)
        self.assertIn("no archive recorded", text)
        self.assertIn(mp.EXPLAIN, text)

    def test_a_copy_the_scan_did_not_find_is_said_instead_of_the_saved_ready_to_start(self):
        # The saved check found the files ready two hours ago; the scan is newer and did not find one copy.
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding()),
            location("n2", "prepared", binding(), state="missing")], specs=[SPEC])])
        text = flat(mp.page(cluster([recipe()], document), width=100))
        self.assertIn("Models and disk space · checked less than a minute ago", text)
        self.assertIn(" files not found on spark-3 · not kept · no archive recorded", text)
        self.assertNotIn("ready to start", text)
        # A home the scan did not find counts too, and a copy it could not check does not hide it.
        document = files([entry(MODEL, "org/model", [
            home("n0", binding(), state="missing"), location("n1", "prepared", binding(), state="unknown"),
            location("n2", "prepared", binding())], specs=[SPEC])])
        text = flat(mp.page(cluster([recipe()], document), width=100))
        self.assertIn(" files not found on spark-1 · not kept", text)
        self.assertNotIn("ready to start", text)

    def test_a_copy_the_scan_could_not_check_is_unknown_not_ready_and_not_absent(self):
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding(), state="unknown"),
            location("n2", "prepared", binding(), state="unknown")], specs=[SPEC])])
        text = flat(mp.page(cluster([recipe()], document), width=100))
        self.assertIn(" files could not be checked on spark-2 and spark-3 · not kept · no archive recorded", text)
        self.assertNotIn("ready to start", text)
        self.assertNotIn("not found", text)
        narrow = mp.page(cluster([recipe()], document), width=44)
        self.assertTrue(all(len(line) <= 44 for line in narrow.splitlines()), narrow)

    def test_a_copy_recorded_on_a_node_outside_confirmed_membership_does_not_hide_ready_to_start(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        # No scan reads a node that left the membership, so its records are unknown on every scan.
        gone = {**node("n9", "n9", unread=True), "error": OUTSIDE_MEMBERSHIP}
        nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3"), gone]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding()), location("n2", "prepared", binding()),
            location("n9", "prepared", binding(), state="unknown")], specs=[SPEC])], nodes=nodes)
        text = flat(mp.page(cluster([recipe()], document), width=100))
        self.assertIn(" ready to start (checked 2 hours ago) · not kept", text)
        self.assertNotIn("could not be checked", text)

    def test_a_retained_ready_to_start_carries_the_age_of_the_saved_check_not_of_the_scan(self):
        text = flat(mp.page(cluster([recipe()], files([ready_model()])), width=100))
        self.assertIn("Models and disk space · checked less than a minute ago", text)
        self.assertIn(" ready to start (checked 2 hours ago) · not kept · no archive recorded", text)
        row = recipe(observation_age_seconds=None)
        self.assertIn(" ready to start (check time unknown) · not kept",
                      flat(mp.page(cluster([row], files([ready_model()])), width=100)))

    def test_what_the_saved_records_say_is_not_ready_stays_as_serve_says_it(self):
        # Only the saved check's "ready to start" gives way to the scan; these phrases claim no readiness.
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding(), state="missing")], specs=[SPEC])])
        row = {**recipe(), "local_state": "missing"}
        text = flat(mp.page(cluster([row], document), width=100))
        self.assertIn(" needs copying to 2 machines · 424 GiB · not kept", text)

    def test_a_node_that_did_not_answer_is_unknown_not_absent(self):
        nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]
        text = flat(mp.page(cluster([recipe()], files([ready_model()], nodes=nodes)), width=100))
        self.assertIn("spark-3 not checked, so its files and room are unknown (node files not observed (exit 255))",
                      text)
        self.assertNotIn("spark-3 2.00 TiB", text)

    def test_a_node_past_its_reserve_says_by_how_much(self):
        text = flat(mp.page(cluster([recipe()], files([ready_model()]), budget(short=("n0",))), width=100))
        self.assertIn("spark-1 2.00 TiB free · 10.0 GiB past its reserve", text)

    def test_without_an_archive_location_back_up_and_check_are_not_offered_and_the_page_says_where(self):
        configured = cluster([recipe()], files([ready_model()]))
        unset = cluster([recipe()], files([ready_model()]), archive_location="not-configured")
        self.assertIn(("backup", "Back up a model to the archive…"), mp.page_choices(configured))
        self.assertIn(("check", "Check the archive copies…"), mp.page_choices(configured))
        labels = [label for _, label in mp.page_choices(unset)]
        self.assertNotIn("Back up a model to the archive…", labels)
        self.assertNotIn("Check the archive copies…", labels)
        self.assertIn(mp.BACKUPS_NEED, flat(mp.page(unset, width=100)))

    def test_files_no_recipe_uses_are_named_with_their_size(self):
        document = files([ready_model(), entry(LOOSE, "org/forgotten", [home("n2")], 50 * G)])
        text = flat(mp.page(cluster([recipe()], document), width=100))
        self.assertIn("org/forgotten @ cccccccc · 50.0 GiB on spark-3 · no recipe in this catalog uses these files "
                      "· no archive recorded", text)

    def test_the_choices_follow_a_models_life_on_the_cluster_in_four_groups(self):
        found = cluster([recipe()], files([ready_model()]))
        self.assertEqual([[action for action, _ in group] for group in mp.page_groups(found)],
                         [["download", "ready", "move"], ["keep", "backup", "check"], ["free"], ["find", "again", "back"]])
        self.assertEqual([label for _, label in mp.page_choices(found)],
                         ["Download a model that has no recipe yet…", "Get a model with a recipe ready to serve…",
                          "Move a model to another node…", "Keep a model on the cluster…", "Back up a model to the archive…",
                          "Check the archive copies…", "Free up space…", "Record model files found on the nodes…",
                          "Look again (checks nodes now)", "Back"])

    def test_a_choice_that_needs_it_has_a_second_line_and_a_group_ends_with_a_blank_line(self):
        found = cluster([recipe()], files([ready_model()]))
        cards = {action: card.split("\x1f") for action, _, card in mp.page_cards(found, 80)}
        self.assertEqual(cards["download"], ["Download a model that has no recipe yet…",
                                             "    files and hashes only, to one node"])
        # The last choice of a group ends with an empty line; the last group does not.
        self.assertEqual(cards["ready"], ["Get a model with a recipe ready to serve…",
                                          "    files, copies and image; nothing starts"])
        self.assertEqual(cards["move"], ["Move a model to another node…",
                                         "    copies, checks, then frees the old node", ""])
        self.assertEqual(cards["check"], ["Check the archive copies…", "    compares hashes; changes nothing", ""])
        self.assertEqual(cards["free"], ["Free up space…", "    remove a model's files or move them", ""])
        # A label that says it all has no second line.
        self.assertEqual((cards["backup"], cards["again"], cards["back"]),
                         (["Back up a model to the archive…"], ["Look again (checks nodes now)"], ["Back"]))
        # Without an archive location the group ends with the choice that is left.
        unset = cluster([recipe()], files([ready_model()]), archive_location="not-configured")
        self.assertEqual(dict((action, card) for action, _, card in mp.page_cards(unset, 80))["keep"].split("\x1f"),
                         ["Keep a model on the cluster…", "    Free up space never removes it", ""])

    def test_a_second_line_is_short_plain_and_one_line_at_44_columns(self):
        for action, hint in mp.HINTS.items():
            with self.subTest(action=action):
                self.assertLessEqual(len(hint), 40)
                self.assertEqual(hint, hint[0] + hint[1:].rstrip("."))
                self.assertIsNone(STANDALONE_FORBIDDEN.search(hint), hint)
        found = cluster([recipe()], files([ready_model()]))
        for width in (80, 60, 44):
            for _, _, card in mp.page_cards(found, width):
                lines = card.split("\x1f")
                # The cursor gutter takes two columns before a card's first line.
                self.assertTrue(len(lines[0]) + 2 <= width and all(len(line) <= width for line in lines[1:]), card)
                self.assertLessEqual(len([line for line in lines if line]), 2, card)
        # Narrower, a line wraps between words, under its own first column.
        narrow = dict((action, card) for action, _, card in mp.page_cards(found, 32))
        self.assertEqual(narrow["download"].split("\x1f"),
                         ["Download a model that has no", "    recipe yet…", "    files and hashes only, to",
                          "    one node"])

    def test_only_a_label_is_painted_never_its_second_line(self):
        found = cluster([recipe()], files([ready_model()]))
        cards = dict((action, card) for action, _, card in mp.page_cards(found, 80, lambda line: f"<{line}>"))
        self.assertEqual(cards["download"].split("\x1f"), ["<Download a model that has no recipe yet…>",
                                                           "    files and hashes only, to one node"])
        self.assertEqual(cards["back"], "<Back>")


class FreeUpSpace(unittest.TestCase):
    def options(self, rows, document, **extra):
        return mp.free_options(cluster(rows, document, **extra))

    def test_removing_from_serving_nodes_keeps_the_home_and_says_it_comes_back_with_a_copy(self):
        removable, _ = self.options([recipe()], files([ready_model()]))
        purge = next(option for option in removable if option["target"] == f"purge:{SPEC}")
        # The Model files page's estimate: the two copies only this recipe uses; the home frees nothing.
        self.assertEqual(purge["size"], 2 * 212 * G)
        self.assertEqual(flat(purge["text"]), "Remove org/model from spark-2 and spark-3: frees 424 GiB. Its home on "
                                              "spark-1 stays, so serving it again copies from there, with no download.")

    def test_removing_from_the_cluster_says_the_archive_state_largest_gain_first(self):
        removable, _ = self.options([recipe(archive=archived())], files([ready_model()]))
        self.assertEqual([option["target"] for option in removable], [f"cluster:{SPEC}", f"purge:{SPEC}"])
        self.assertEqual(removable[0]["size"], 3 * 212 * G)
        self.assertEqual(flat(removable[0]["text"]),
                         "Remove org/model from the cluster: frees 636 GiB. It deletes its copies, then its home on "
                         "spark-1, the copy Pulsar keeps. Its archive was verified 4 days ago, so it can be restored "
                         "without the internet.")

    def test_without_an_archive_a_download_would_be_needed_and_backing_up_first_is_offered(self):
        removable, _ = self.options([recipe()], files([ready_model()]))
        self.assertIn("It has no verified archive, so getting it back means downloading it again (212 GiB). Its plan "
                      "offers to back it up first.", flat(removable[0]["text"]))
        removable, _ = self.options([recipe()], files([ready_model()]), archive_location="not-configured")
        self.assertIn("Backing it up first needs the archive location; Cluster… → Settings… sets it.",
                      flat(removable[0]["text"]))

    def test_a_serving_model_is_not_removable_and_names_running_services(self):
        removable, blocked = self.options([recipe()], files([ready_model(users_on="n1")]))
        self.assertEqual(removable, [])
        self.assertIn("org/model is serving on spark-2, or its stopped containers remain there. Stop it through "
                      "Running services… first.", [text for text, _ in blocked])

    def test_a_kept_model_is_not_removable_and_offers_to_stop_keeping_it_never_unpinning_on_its_own(self):
        removable, blocked = self.options([recipe()], files([ready_model(pinned=True)]))
        # The screen says it in the page's own word: kept, not unpinned.
        text = flat(mp.free_screen(cluster([recipe()], files([ready_model(pinned=True)])), width=100))
        self.assertIn("Nothing that is kept stops being kept, no archive is deleted", text)
        self.assertNotIn("unpinned", text)
        self.assertEqual(removable, [])
        self.assertIn(("org/model is kept on spark-1, spark-2 and spark-3, so Free up space… does not offer it.",
                       (f"unkeep:{SPEC}", "Stop keeping org/model")), blocked)
        self.assertEqual(mp.free_choices(cluster([recipe()], files([ready_model(pinned=True)]))),
                         [(f"unkeep:{SPEC}", "Stop keeping org/model"), ("back", "Back")])

    def test_a_container_pulsar_did_not_start_is_named_read_only(self):
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding(), users=[served(managed=False, name="lab-vllm")]),
            location("n2", "prepared", binding())], specs=[SPEC])])
        removable, blocked = self.options([recipe()], document)
        self.assertEqual(removable, [])
        self.assertIn("lab-vllm, a container Pulsar did not start, mounts the files of org/model on spark-2. Pulsar "
                      "never removes it (read-only).", [text for text, _ in blocked])

    def test_a_copy_another_recipe_shares_frees_nothing_and_its_files_stay(self):
        rows = [recipe(), recipe(OTHER, "org/model", MODEL, nodes=2,
                                 engine_args=["--max-model-len", "8192"])]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding(), binding(OTHER)), location("n1", "prepared", binding(), binding(OTHER))],
            specs=[SPEC, OTHER])])
        removable, blocked = self.options(rows, document)
        self.assertFalse([option for option in removable if option["target"].startswith("purge:")])
        self.assertTrue(any("are shared with" in text and "their files stay, so removing them frees nothing" in text
                            for text, _ in blocked), blocked)
        # Removing the model from the cluster purges both recipes, then its home.
        cluster_line = next(option for option in removable if option["target"].startswith("cluster:"))
        self.assertTrue(cluster_line["label"].startswith("Remove org/model from the cluster: frees "), cluster_line)

    def test_recipes_outside_the_catalog_that_share_a_copy_are_counted_once(self):
        outside = [f"{index:02d}" * 32 for index in range(1, 6)]
        cases = (
            (outside[:1], [], "a recipe outside this catalog"),
            (outside, [], "5 recipes outside this catalog"),
            (outside[:2], [OTHER], "org/model (2 machines) and 2 recipes outside this catalog"),
        )
        for sharers, catalog, expected in cases:
            with self.subTest(expected=expected):
                rows = [recipe()] + [recipe(other, "org/model", MODEL, nodes=2, engine_args=["--max-model-len", "8192"])
                                     for other in catalog]
                bindings = [binding(), *(binding(other) for other in catalog + sharers)]
                document = files([entry(MODEL, "org/model", [
                    home("n0", *bindings), location("n1", "prepared", *bindings)], specs=[SPEC, *catalog])])
                _, blocked = self.options(rows, document)
                line = next(text for text, _ in blocked if "are shared with" in text)
                self.assertIn(f" are shared with {expected}; their files stay, so removing them frees nothing.", line)
                self.assertEqual(line.count("outside this catalog"), 1 if sharers else 0)

    def test_services_started_outside_the_catalog_are_counted_once(self):
        owners = ["0a" * 32, "0b" * 32]
        users = [served("n1", spec=owner, name=f"pulsar-x{index}") for index, owner in enumerate(owners)]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding(), users=users),
            location("n2", "prepared", binding(), users=[served("n2", spec=owners[0], name="pulsar-x0")])],
            specs=[SPEC])])
        _, blocked = self.options([recipe()], document)
        self.assertIn("2 Pulsar services started outside this catalog use the files of org/model on spark-2 and "
                      "spark-3. Stop them through Running services… first.", [text for text, _ in blocked])

    def test_a_node_that_did_not_answer_offers_nothing_destructive_anywhere(self):
        nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]
        removable, blocked = self.options([recipe()], files([ready_model()], nodes=nodes))
        self.assertEqual(removable, [])
        self.assertIn("spark-3 could not be checked, so the files and room there are unknown, not absent.",
                      blocked[0][0])

    def test_a_copy_that_could_not_be_checked_on_a_node_that_answered_offers_nothing_for_that_model(self):
        document = files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding()),
            location("n2", "prepared", binding(), state="unknown")], specs=[SPEC])])
        found = cluster([recipe()], document)
        removable, blocked = mp.free_options(found)
        # A partial size would read as the whole one: no line for it, and the node is named.
        self.assertEqual(removable, [])
        self.assertIn("What removing org/model would free on spark-3 is unknown: its files there could not be fully "
                      "checked, so nothing is offered for it. Choose Look again.", [text for text, _ in blocked])
        self.assertTrue(mp.compose(found, f"purge:{SPEC}")["blocked"])
        found.caller = "storage"
        self.assertIn("Choose Refresh storage information.", flat(mp.intent_screen(found, "free", width=32)))

    def test_storage_and_models_explain_originals_protection_and_recovery_without_renaming_a_model(self):
        for caller in ("storage", "models"):
            name = "home/node-archive"
            source = cluster([recipe(model=name)], files([ready_model()]))
            source.caller = caller
            free = flat(mp.free_screen(source, width=44))
            self.assertIn(f"Remove {name} from the cluster", free)
            self.assertIn("the original files on spark-1", free)
            self.assertIn("The original files stay on spark-1", free)
            self.assertIn("No verified backup. Recovery needs another download", free)
            for target in ("purge", "cluster", "keep", "backup"):
                with self.subTest(target=target, caller=caller):
                    plan = mp.compose(source, f"{target}:{SPEC}")
                    self.assertTrue(plan["steps"])
                    text = " ".join([plan["title"], *(step["sentence"] for step in plan["steps"]),
                                     *plan["footer"], plan["done"]])
                    self.assertIn(name, text)
                    self.assertNotRegex(text.replace(name, ""), r"\b(?:home|nodes?|kept|pins|unpins)\b")
            self.assertIn("machine you choose", flat(mp.intent_screen(source, "move", width=32)))
            self.assertIn("original files", flat(mp.intent_screen(source, "backup", width=32)))

    def test_storage_guidance_names_the_actual_refresh_backup_and_download_routes(self):
        source = cluster([recipe()], files([], nodes=[node("n0", "spark-1", unread=True)]))
        source.caller = "storage"
        for intent in ("free", "move"):
            screen = flat(mp.intent_screen(source, intent, width=44))
            self.assertIn("Refresh storage information", screen)
            self.assertNotIn("Look again", screen)
        source = cluster([], files([new_model()]))
        source.caller = "storage"
        for intent, heading in (("backup", "Back up a model"), ("check", "Verify backups"),
                                ("move", "Move model files")):
            screen = flat(mp.intent_screen(source, intent, width=44))
            self.assertTrue(screen.startswith(heading), screen)
        for intent in ("free", "backup", "move"):
            self.assertIn("Download a model without a recipe", flat(mp.intent_screen(source, intent)))
        self.assertIn("Back up a model…", flat(mp.intent_screen(source, "check")))

    def test_cleanup_orders_positive_and_zero_before_unknown_and_counts_every_unfinished_copy(self):
        stages = [{"path": f"/fixture/views/.pending-{i}", "kind": "incomplete",
                   "preparation_spec_id": THIRD, "container_references": []} for i in (1, 2)]
        nodes = [node("n0", "spark-1"), node("n1", "spark-2", unfinished=stages), node("n2", "spark-3")]
        rows = [recipe(), recipe(OTHER, "org/zero", OTHER_FILES), recipe(THIRD, "org/new", DRAFT, home_node=None)]
        zero = entry(OTHER_FILES, "org/zero", [home("n0")], size=0, specs=[OTHER])
        options, _ = self.options(rows, files([ready_model(), zero], nodes=nodes))
        self.assertEqual([o["size"] for o in options], [636 * G, 424 * G, 0, None])
        self.assertIn("frees 0 bytes", flat(options[2]["label"]))
        self.assertEqual(options[3]["label"], "Clear 2 unfinished copies of org/new on spark-2: space to recover is unknown")
        zero["payload_bytes"] = None
        options, _ = self.options(rows, files([ready_model(), zero], nodes=nodes))
        self.assertEqual([o["size"] for o in options], [636 * G, 424 * G, None, None])
        self.assertIn("space to recover is unknown", options[-1]["label"])
        self.assertIn("space to recover is unknown", options[-2]["label"])

    def test_counted_copies_with_additional_unfinished_work_show_a_minimum_only(self):
        stage = {"path": "/fixture/views/.pending-a", "kind": "incomplete",
                 "preparation_spec_id": SPEC, "container_references": []}
        nodes = [node("n0", "spark-1", unfinished=[stage]), node("n1", "spark-2"), node("n2", "spark-3")]
        options, _ = self.options([recipe()], files([ready_model()], nodes=nodes))
        for option, size in zip(options, (636, 424), strict=True):
            self.assertIn(f"frees at least {size} GiB", flat(option["label"]))
            self.assertIn("1 unfinished copy on spark-1 (size unknown)", flat(option["text"]))
        options, _ = self.options([recipe()], files([dict(ready_model(), payload_bytes=0)], nodes=nodes))
        self.assertEqual([o["size"] for o in options], [None, None])
        self.assertTrue(all("space to recover is unknown" in o["label"] for o in options))

    def test_unfinished_copies_are_cleared_through_their_recipe_and_unrecorded_ones_never(self):
        stage = {"path": "/fixture/views/.pending-x", "kind": "incomplete", "reason": "incomplete staging",
                 "preparation_spec_id": OTHER, "container_references": []}
        loose = {"path": "/fixture/homes/.pending-y", "kind": "incomplete", "reason": "incomplete staging"}
        nodes = [node("n0", "spark-1"), node("n1", "spark-2", unfinished=[stage, loose]), node("n2", "spark-3")]
        rows = [recipe(), recipe(OTHER, "org/other", OTHER_FILES, home_node=None)]
        removable, blocked = self.options(rows, files([ready_model()], nodes=nodes))
        clear = next(option for option in removable if option["target"] == f"clear:{OTHER}")
        # Unfinished copies have no size in the scan: unknown, never zero, and listed last.
        self.assertIsNone(clear["size"])
        self.assertEqual(removable[-1], clear)
        self.assertEqual(clear["label"], "Clear 1 unfinished copy of org/other on spark-2: space to recover is unknown")
        self.assertIn("1 unfinished download or copy on spark-2 has no record naming a recipe. Pulsar never deletes "
                      "files it has no record of.", [text for text, _ in blocked])

    def test_a_home_moves_only_off_a_node_past_its_reserve_to_one_with_room_when_nothing_depends_on_it(self):
        rows = [recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER])])
        removable, _ = self.options(rows, document, budget_document=budget(short=("n0",)))
        move = next(option for option in removable if option["target"].startswith("move:"))
        self.assertEqual(move["target"], f"move:{OTHER_FILES}:n1")
        self.assertEqual(flat(move["text"]), "Move the files of org/other from spark-1 to spark-2: frees 60.0 GiB on "
                                             "spark-1. spark-1 is 10.0 GiB past its reserve and spark-2 has room. Its "
                                             "home, the copy Pulsar keeps, moves; nothing is lost.")
        # No node short: no move. A copy depending on the home: no move (Move home refuses it).
        removable, _ = self.options(rows, document)
        self.assertFalse([option for option in removable if option["target"].startswith("move:")])
        bound = files([entry(OTHER_FILES, "org/other", [home("n0", binding(OTHER))], 60 * G, specs=[OTHER])])
        removable, _ = self.options(rows, bound, budget_document=budget(short=("n0",)))
        self.assertFalse([option for option in removable if option["target"].startswith("move:")])

    def test_every_label_uses_plain_words(self):
        rows = [recipe(), recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([ready_model(), entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER])])
        for found in (cluster(rows, document, budget(short=("n0",))),
                      cluster(rows, files([ready_model(pinned=True)]))):
            labels = [label for _, label in mp.free_choices(found)]
            labels += [label for _, label in mp.page_choices(found)]
            for intent in ("keep", "backup", "check"):
                labels += [label for _, label in mp.intent_choices(found, intent)]
            self.assertTrue(labels)
            for label in labels:
                self.assertIsNone(STANDALONE_FORBIDDEN.search(label), label)


def write_backup(root, model="org/model", size=3):
    """Only a manifest exists. The picker must never claim it checked the payload."""
    from tests.test_archive_search import manifest
    data = manifest(model, commit="c" * 40, size=size)
    key = data["manifest_id"]
    directory = root / "pulsar-snapshots" / key
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps(data))
    return key


def restore_preview(root, key, size=3, **changes):
    document = dict(kind="pulsar-restore-plan", selected_node="n1", snapshot_manifest_id=key,
                    total_bytes=size, file_count=1, archive_root=str(root),
                    destination_root="/fixture/destination", destination_space={"available": 8})
    return {"ok": True, "result": {**document, **changes}}


class ArchiveRestore(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.archive = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = write_backup(self.archive)
        self.row = recipe(manifest=self.key, home_node=None, snapshot_revision="c" * 40)
        self.target = f"restore:{SPEC}:{self.key}:n1"

    def source(self, row=None, inventory=None):
        source = cluster([row or self.row], inventory or files([]))
        source.archive_root = str(self.archive)
        return source

    def options(self, source, *args):
        rows = list(mp.archive_restore.choices(source, SPEC, *args))
        return [(value, label) for kind, value, label in rows if kind == "option"]

    def test_restore_preview_and_apply_keep_a_remote_machine_named_head(self):
        source = self.source()
        source.nodes[1]["hostname"] = "head"
        source.names = NodeNames({**NAMES.hostnames, "n1": "head"}, NAMES.order)
        plan = mp.compose(source, self.target, previews={"0": (restore_preview(self.archive, self.key), 0)})
        self.assertEqual(plan["blocked"], [])
        step, = plan["steps"]
        for command in (step["preview"], step["command"]):
            self.assertEqual(command[command.index("--node") + 1], "n1")
        self.assertEqual(step["facts"]["hostname"], "head")

    def test_restore_distinguishes_matching_hostnames_in_the_choice_and_review(self):
        source = self.source()
        source.nodes[1]["hostname"] = source.nodes[2]["hostname"] = "same"
        source.names = NodeNames({**NAMES.hostnames, "n1": "same", "n2": "same"}, NAMES.order)
        destinations = dict(mp.archive_restore.destinations(source, self.row))
        for node in ("n1", "n2"):
            with self.subTest(node=node):
                label = f"same [{node}]"
                self.assertEqual(destinations[node], label)
                preview = restore_preview(self.archive, self.key, selected_node=node)
                target = f"restore:{SPEC}:{self.key}:{node}"
                plan = mp.compose(source, target, previews={"0": (preview, 0)})
                self.assertEqual(plan["blocked"], [])
                step, = plan["steps"]
                self.assertEqual(step["facts"]["hostname"], "same")
                for command in (step["preview"], step["command"]):
                    self.assertEqual(command[command.index("--node") + 1], node)
                self.assertIn(label, flat(mp.render(plan, width=44)))

    def test_conflicting_roles_block_restore_in_either_catalog_order(self):
        target = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=self.key, home=None)
        for draft in (dict(target, model_id="org/draft"), dict(target, model_commit="d" * 40)):
            for roles in ({"draft": draft, "target": target}, {"target": target, "draft": draft}):
                with self.subTest(first=next(iter(roles)), draft=draft):
                    source = self.source(recipe(snapshots=roles))
                    with self.assertRaisesRegex(ValueError, "conflicting models or revisions"):
                        self.options(source)
                    with self.assertRaisesRegex(ValueError, "conflicting models or revisions"):
                        mp.compose(source, self.target)

    def test_restore_without_local_files_registration_or_receipt_checks_exact_manifest(self):
        other = write_backup(self.archive, size=5)
        source = self.source()
        [(key, label)] = self.options(source)
        self.assertEqual(key, self.key)
        self.assertNotIn(other, label)
        self.assertIn("org/model", label)
        self.assertIsNone(FORBIDDEN.search(label))
        plan = mp.compose(source, self.target, previews={"0": (restore_preview(self.archive, key), 0)})
        self.assertEqual(plan["blocked"], [])
        step, = plan["steps"]
        command = ["./pulsar", "model", "restore", SPEC, "--node", "spark-2"]
        self.assertEqual(step["command"], command + ["--yes"])
        self.assertEqual(step["preview"], command + ["--plan", "--json"])
        self.assertRegex(step["review"], r"^[a-f0-9]{64}$")
        rendered = flat(mp.render(plan, width=100))
        for detail in (str(self.archive), "spark-2", "/fixture/destination", "Available space", "every file hash",
                       "No service starts", "No archive is deleted"):
            self.assertIn(detail, rendered)
        self.assertNotIn("Remove originals", rendered)
        self.assertEqual(self.options(self.source(dict(self.row, snapshot_revision="d" * 40))), [])
        self.assertEqual(self.options(self.source(dict(self.row, model_id="org/other"))), [])

    def test_originals_on_any_machine_unread_machine_and_wrong_geometry(self):
        source = self.source(inventory=files([entry(self.key, "org/model", [home("n2")])]))
        self.assertEqual(self.options(source), [])
        with self.assertRaisesRegex(ValueError, "archives changed"):
            mp.compose(source, self.target)
        for nodes in ([node("n0", "spark-1"), node("n1", "spark-2")],
                      [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]):
            source = self.source(inventory=files([], nodes=nodes))
            self.assertEqual(self.options(source, self.key), [])
            with self.assertRaisesRegex(ValueError, "destination"):
                mp.compose(source, self.target)
        for count, hosts in ((1, ["n0", "n1", "n2"]), (2, ["n0", "n1"]), (4, ["n0", "n1", "n2"])):
            source = self.source(dict(self.row, geometry={"nodes": count, "tp": count, "pp": 1}))
            self.assertEqual([node_id for node_id, _ in self.options(source, self.key)], hosts)

    def test_restore_requires_the_saved_name_and_id_at_selection_and_after_a_scan(self):
        plan = mp.compose(self.source(), self.target)
        seen = entry(self.key, "org/model", [home("n1")], specs=[SPEC])
        for names in ({"n0": "spark-2", "n1": "spark-1", "n2": "spark-3"},
                      {"n0": "spark-1", "n1": "renamed", "n2": "spark-3"},
                      {"n0": "spark-1", "n2": "spark-3"}):
            with self.subTest(names=names):
                source = self.source()
                source.names = NodeNames(names, list(names))
                self.assertEqual(self.options(source, self.key), [])
                with self.assertRaisesRegex(ValueError, "destination"):
                    mp.compose(source, self.target)
                fresh = self.source(inventory=files([seen]))
                fresh.names = source.names
                self.assertNotIn("Registered originals", mp.restore_inspection(fresh, plan, width=90))
                self.assertEqual(mp.completed_options(fresh, plan), [])
        # A new check can agree with a rename. The earlier review still names the old host.
        fresh = self.source(inventory=files([seen]))
        fresh.names = NodeNames({**NAMES.hostnames, "n1": "renamed"}, NAMES.order)
        fresh.nodes[1]["hostname"] = "renamed"
        self.assertNotIn("Registered originals", mp.restore_inspection(fresh, plan, width=90))
        self.assertEqual(mp.completed_options(fresh, plan), [])

    def test_inspection_reports_only_the_sets_confirmed_at_the_selected_destination(self):
        draft = write_backup(self.archive, "org/draft", 4)
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=self.key, home=None)
        row = recipe(snapshots={"target": member, "draft": dict(member, model_id="org/draft",
                                                               snapshot_manifest_id=draft)})
        plan = mp.compose(self.source(row), f"restore:{SPEC}:{self.key},{draft}:n1", previews={
            "0": (restore_preview(self.archive, self.key), 0), "1": (restore_preview(self.archive, draft, 4), 0)})
        seen = entry(self.key, "org/model", [home("n1")], specs=[SPEC])
        current = self.source(row, files([seen]))
        text = flat(mp.restore_inspection(current, plan, width=90))
        self.assertEqual(text.count("Registered originals"), 1)
        self.assertIn("Restore draft", text)
        self.assertEqual(text.count("Original files not confirmed"), 1)
        self.assertIn("remaining file sets", text)
        changed = self.source(row, files([entry(self.key, "org/model", [home("n0")], specs=[SPEC])]))
        self.assertNotIn("Registered originals", mp.restore_inspection(changed, plan, width=90))

    def test_retired_machine_records_neither_hide_nor_supply_restore_destinations(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        retired = dict(node("n9", "retired", unread=True), error=OUTSIDE_MEMBERSHIP)
        inventory = files([entry(NEW, "other/model", [home("n9", state="unknown")])])
        inventory["nodes"].append(retired)
        source = self.source(inventory=inventory)
        self.assertEqual([key for key, _ in self.options(source, self.key)], ["n0", "n1", "n2"])
        with self.assertRaisesRegex(ValueError, "destination"):
            mp.compose(source, f"restore:{SPEC}:{self.key}:n9")
        for changed in ([], [node("n2", "spark-3", unread=True)], [node("n1", "spark-2")]):
            with self.subTest(current=[item["node_id"] for item in changed]):
                inventory["nodes"] = [node("n0", "spark-1"), node("n1", "spark-2"), *changed, retired]
                self.assertEqual(self.options(self.source(inventory=inventory), self.key), [])

    def test_the_restore_picker_extends_a_shared_recipe_prefix(self):
        other = SPEC[:8] + "f" * 56
        source = cluster([self.row, dict(self.row, spec_id=other)], files([]))
        options = {key: label for kind, key, label in mp.archive_restore.choices(source) if kind == "option"}
        for key in (SPEC, other):
            self.assertIn(key[:9], options[key])

    def test_different_or_short_restore_preview_is_blocked_and_unknown_space_stays_unknown(self):
        for changes in (dict(archive_root="/other"), dict(selected_node="n2"), dict(total_bytes=0),
                        dict(file_count=2), dict(file_count=True), dict(snapshot_manifest_id=DRAFT), dict(eligible=False),
                        dict(destination_space={"available": 2})):
            with self.subTest(changes=changes):
                preview = restore_preview(self.archive, self.key, **changes)
                plan = mp.compose(self.source(), self.target, previews={"0": (preview, 0)})
                self.assertTrue(plan["blocked"])
        preview = restore_preview(self.archive, self.key, destination_space=None)
        plan = mp.compose(self.source(), self.target, previews={"0": (preview, 0)})
        self.assertIn("Available space unknown", flat(mp.render(plan, width=80)))

    def test_multiple_file_sets_use_remaining_capacity_and_report_a_partial_result(self):
        draft = write_backup(self.archive, "org/draft", 4)
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=self.key, home=None)
        row = recipe(snapshots={"target": member, "draft": dict(member, model_id="org/draft",
                                                               snapshot_manifest_id=draft)})
        source = self.source(row)
        keys = [key for key, _ in self.options(source)]
        self.assertEqual(keys, [f"{self.key},{draft}", self.key, draft])
        target = f"restore:{SPEC}:{keys[0]}:n1"
        previews = {"0": (restore_preview(self.archive, self.key), 0),
                    "1": (restore_preview(self.archive, draft, 4), 0)}
        plan = mp.compose(source, target, previews=previews)
        self.assertEqual(plan["blocked"], [])
        self.assertEqual([step["command"] for step in plan["steps"]], [
            ["./pulsar", "model", "restore", SPEC, "--snapshot", role, "--node", "spark-2", "--yes"]
            for role in ("target", "draft")])
        self.assertEqual([step["facts"]["remaining"] for step in plan["steps"]], [7, 4])
        text = flat(mp.outcome(plan, done=1, failed=1, rc=1, ran=[plan["steps"][0]["shown"]], width=100))
        self.assertIn("Completed restore step", text)
        self.assertIn("org/draft", text)
        previews["0"][0]["result"]["destination_space"]["available"] = 6
        self.assertTrue(mp.compose(source, target, previews=previews)["blocked"])
        row["snapshots"]["draft"] = dict(member)
        self.assertEqual([key for key, _ in self.options(self.source(row))], [self.key])
        with self.assertRaisesRegex(ValueError, "archives changed"):
            mp.compose(self.source(row), target)


class Plans(unittest.TestCase):
    def test_named_home_decisions_always_start_with_cancel(self):
        self.assertEqual(set(mp.PLAN_ACTIONS), {"purge", "clear", "cluster", "files", "move", "move-files",
                                                "keep", "unkeep", "backup", "backup-files", "check", "check-files",
                                                "find", "restore"})
        for intent, action in mp.PLAN_ACTIONS.items():
            self.assertIsNone(FORBIDDEN.search(action))
            plan = {"intent": intent, "blocked": [], "steps": [{"kind": intent}]}
            with self.subTest(intent=intent):
                self.assertEqual(mp.plan_choices(plan, home=True), [("cancel", "Cancel"), ("go", action)])
                for unavailable in (dict(plan, blocked=["not eligible"]), dict(plan, steps=[])):
                    self.assertEqual(mp.plan_choices(unavailable, home=True), [("cancel", "Cancel")])

    def test_remove_from_serving_nodes_is_one_purge_step_with_its_preview_now(self):
        plan = mp.compose(cluster([recipe()], files([ready_model()])), f"purge:{SPEC}")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["purge"])
        step = plan["steps"][0]
        self.assertEqual(step["command"], ["./pulsar", "model", "purge", SPEC, "--yes"])
        self.assertEqual(step["preview"], ["./pulsar", "model", "purge", SPEC, "--plan", "--json"])
        self.assertTrue(step["preview_now"])
        self.assertEqual(step["shown"], f"./pulsar model purge {SPEC} --yes")
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel"), ("go", "Go ahead")])

    def test_archive_setup_cannot_retarget_removal_or_treat_a_partial_scan_as_complete(self):
        target = f"cluster:{SPEC}"
        original = cluster([recipe()], files([ready_model()]), archive_location="not-configured")
        original.caller = "storage"
        selected = json.loads(json.dumps(mp.compose(original, target)))
        self.assertEqual(mp.plan_choices(selected, home=True)[-1], ("archive-first", "Back up first, then remove…"))
        current = cluster([recipe()], files([ready_model()]))
        current.archive_root = "/archive"
        fresh = mp.compose(current, target, archive_first=True)
        mp.check_removal_selection(current, selected, fresh)
        for change in ("machine", "manifest", "previous", "verified", "users", "incomplete", "unavailable"):
            with self.subTest(change=change):
                changed = cluster([recipe()], files([ready_model()]))
                changed.archive_root = "/archive"
                plan = json.loads(json.dumps(fresh))
                if change == "machine":
                    changed.nodes[0]["hostname"] = "reassigned"
                elif change == "manifest":
                    plan["steps"][-1]["facts"]["manifest"] = OTHER_FILES
                elif change == "previous":
                    plan["target"] = f"cluster:{OTHER}"
                elif change == "verified":
                    plan["steps"].pop(0)
                elif change == "users":
                    plan["steps"][1]["facts"]["copies"] = []
                elif change == "incomplete":
                    changed.nodes.pop()
                else:
                    changed.archive_root = ""
                with self.assertRaises(ValueError):
                    mp.check_removal_selection(changed, selected, plan)

    def test_only_the_same_skipped_purge_can_be_previewed_again_after_archive_setup(self):
        target = f"cluster:{SPEC}"
        found = cluster([recipe()], files([ready_model()]))
        found.caller = "models"
        found.archive_root = "/fixture/archive"
        skipped = mp.compose(found, target, previews={"0": (purge_preview(), 0)})
        selected = json.loads(json.dumps(skipped))
        self.assertEqual([step["kind"] for step in selected["steps"]], ["remove"])
        pending = mp.compose(found, target, archive_first=True)
        mp.check_removal_selection(found, selected, pending, before_previews=True)
        with self.assertRaisesRegex(ValueError, "choices changed"):
            mp.check_removal_selection(found, selected, pending)
        for field in ("command", "facts"):
            with self.subTest(field=field):
                changed = json.loads(json.dumps(pending))
                purge = next(step for step in changed["steps"] if step["kind"] == "purge")
                if field == "command":
                    purge["command"][3] = OTHER
                else:
                    purge["facts"]["nodes"].append("n0")
                with self.assertRaisesRegex(ValueError, "choices changed"):
                    mp.check_removal_selection(found, selected, changed, before_previews=True)

    def test_a_saved_receipt_cannot_replace_a_requested_backup_after_archive_setup(self):
        for target, manifest, specs in ((f"cluster:{SPEC}", MODEL, [SPEC]), (f"files:{NEW}", NEW, [])):
            with self.subTest(target=target):
                item = entry(manifest, "org/model", [home("n0")], specs=specs, archive=archived(manifest=manifest))
                found = cluster([recipe()], files([item]), saved={NEW: NEW_FILE}, archive_location="not-configured")
                found.caller = "storage"
                selected = mp.compose(found, target)
                self.assertIn(("archive-first", "Back up first, then remove…"), mp.plan_choices(selected, home=True))
                found.archive_location = "configured"
                found.archive_root = "/fixture/archive"
                fresh = mp.compose(found, target, archive_first=True)
                mp.check_removal_selection(found, selected, fresh)
                self.assertEqual([step["kind"] for step in fresh["steps"]], ["archive", "remove"])
                self.assertEqual(mp.plan_choices(fresh, home=True)[0], ("cancel", "Cancel"))

    def test_unbound_originals_are_rechecked_after_setup_and_backup(self):
        for target, manifest, specs in ((f"cluster:{SPEC}", MODEL, [SPEC]), (f"files:{NEW}", NEW, [])):
            with self.subTest(target=target):
                original = home("n0")
                item = entry(manifest, "org/model", [original], specs=specs)
                found = cluster([recipe()], files([item]), saved={NEW: NEW_FILE})
                found.archive_root = "/fixture/archive"
                found.caller = "storage"
                selected = mp.compose(found, target)
                approved = mp.compose(found, target, archive_first=True)
                mp.check_removal_selection(found, selected, approved)
                approved["steps"][0]["facts"]["archive_root"] = found.archive_root
                item["archive"] = archived(0, manifest=manifest)
                self.assertEqual(mp.after_backup(found, approved), "same")
                for key in ("path", "hub_path"):
                    item["locations"] = [dict(original, **{key: "/fixture/new"})]
                    self.assertEqual(mp.after_backup(found, approved), "changed")
                    item["archive"] = None
                    with self.assertRaisesRegex(ValueError, "choices changed"):
                        mp.check_removal_selection(found, selected, mp.compose(found, target, archive_first=True))
                    item["archive"] = archived(0, manifest=manifest)
                for change in ({"state": "missing"}, {"container_references": [served("n0")]}, {"path": None}):
                    item["locations"] = [dict(original, **change)]
                    self.assertTrue(mp.compose(found, target)["blocked"])
                    self.assertNotIn(mp.after_backup(found, approved), ("same", "changed"))

    def test_remove_from_the_cluster_without_an_archive_offers_backing_up_first(self):
        found = cluster([recipe()], files([ready_model()]))
        plan = mp.compose(found, f"cluster:{SPEC}")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["purge", "remove"])
        # Remove home's preview refuses while copies depend on the home: it is an estimate until Purge ran.
        self.assertEqual(plan["projected"], [1])
        self.assertIn(("archive-first", "Back it up first, then remove it"), mp.plan_choices(plan))
        text = flat(mp.render(plan, width=100))
        self.assertIn("It has no verified archive, so getting it back means downloading it again (212 GiB).", text)
        first = mp.compose(found, f"cluster:{SPEC}", archive_first=True)
        self.assertEqual([step["kind"] for step in first["steps"]], ["archive", "purge", "remove"])
        self.assertEqual(first["steps"][0]["command"], ["./pulsar", "model", "archive", "create", SPEC, "--yes"])
        self.assertNotIn(("archive-first", "Back it up first, then remove it"), mp.plan_choices(first))
        self.assertEqual(mp.plan_choices(plan, home=True), [("cancel", "Cancel"), ("go", "Remove model from cluster"),
                                                            ("archive-first", "Back up first, then remove…")])
        self.assertEqual(mp.plan_choices(first, home=True), [("cancel", "Cancel"),
                                                             ("go", "Back up, then remove model files")])
        self.assertIn("Removal needs verified backups. They stay for offline recovery.", flat(mp.render(first, width=100)))

    def test_the_short_decision_names_every_step_the_recovery_and_the_files_kept(self):
        found = cluster([recipe()], files([ready_model()]))
        for first in (False, True):
            for columns, rows in ((80, 12), (32, 24)):
                with self.subTest(first=first, columns=columns, rows=rows):
                    plan = mp.compose(found, f"cluster:{SPEC}", archive_first=first)
                    view = mp.decision(plan, width=columns)
                    self.assertLessEqual(len(view.splitlines()) + len(mp.plan_choices(plan)) + 3, rows)
                    text = flat(view)
                    self.assertIn("Remove org/model from the cluster", text)
                    self.assertIn("Delete the copies of org/model on spark-2 and spark-3", text)
                    self.assertIn("Delete the home of the model files on spark-1", text)
                    self.assertIn("No archive is deleted", text)
                    self.assertIn("Later steps are estimates", text)
                    if first:
                        self.assertLess(text.index("Copy the model files"), text.index("Delete the copies"))
                        self.assertIn("verified, never replaced", text)
                    else:
                        self.assertIn("no verified archive", text)
                        self.assertIn("downloading it again", text)

    def test_a_receipt_elsewhere_never_hides_backup_or_promises_offline_recovery(self):
        for changes in ({"root": "/fixture/old"}, {"verified": False}, {"verified_at": None},
                        {"verified_at": "bad date"}, {"verified_at": utc(NOW + timedelta(days=1))},
                        {"snapshot_manifest_id": DRAFT}):
            with self.subTest(changes=changes):
                record = {**archived(), **changes}
                loose = {**archived(), "snapshot_manifest_id": NEW, **changes}
                found = cluster([recipe(archive=record)], files([ready_model(archive=record),
                                                                 new_model(archive=loose)]),
                                saved={NEW: "/fixture/manifest.json"})
                found.archive_root = "/fixture/archive"
                self.assertNotEqual(found.archives(SPEC)[None][0], "verified")
                self.assertEqual([key for key, _ in mp.backup_options(found)[0]],
                                 ["backup:" + SPEC, "backup-files:" + NEW, "back"])
                self.assertFalse(mp.loose_homes(found)[0]["archived"])
                for target in ("cluster:" + SPEC, "files:" + NEW):
                    plan = mp.compose(found, target)
                    self.assertIn("archive-first", dict(mp.plan_choices(plan)))
                    self.assertNotIn("without the internet", mp.render(plan))
        found = cluster([recipe(archive=archived())], files([ready_model(archive=archived())]))
        found.archive_root = ""
        self.assertNotIn("without the internet", mp.archive_after(found, SPEC, plan=True))

    def test_initial_removal_rejects_invalid_verification_times_from_scan_and_catalog(self):
        for stamp in ("unknown", None, utc(NOW + timedelta(days=1)), 0, "2025-01-01"):
            record = dict(archived(), verified_at=stamp)
            for row, scan in ((recipe(), record), (recipe(archive=record), None),
                              (recipe(archive=archived()), record),
                              (recipe(snapshots={"target": {"snapshot_manifest_id": MODEL,
                                                             "model_id": "org/model", "archive": record}}), None)):
                with self.subTest(stamp=stamp, scan=scan, named="snapshots" in row):
                    found = cluster([row], files([ready_model(archive=scan)]))
                    found.archive_root = "/fixture/archive"
                    page = mp.page(found)
                    self.assertNotIn("archived, verified", page)
                    self.assertNotIn("needs restoring", page)
                    self.assertIn("archive-first", dict(mp.plan_choices(mp.compose(found, f"cluster:{SPEC}"))))
                    plan = mp.compose(found, f"cluster:{SPEC}", archive_first=True)
                    self.assertEqual([step["kind"] for step in plan["steps"]], ["archive", "purge", "remove"])

    def test_shared_manifest_keeps_both_roles_and_counts_each_physical_copy_once(self):
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=MODEL)
        row = recipe(snapshots={"draft": dict(member), "target": member})
        model = ready_model()
        model["catalog_specs"].append(dict(model["catalog_specs"][0], snapshot="draft"))
        found = cluster([row], files([model]))
        found.archive_root = "/fixture/archive"
        found.caller = "storage"
        self.assertEqual(found.size(SPEC), 212 * G)
        self.assertEqual(mp.free_options(found)[0][0]["size"], 636 * G)
        target = "cluster:" + SPEC
        direct = mp.compose(found, target)
        backup = mp.compose(found, "backup:" + SPEC)
        first = mp.compose(found, target, archive_first=True)
        mp.check_removal_selection(found, direct, first)
        for plan, kinds in ((backup, ["archive"]), (direct, ["purge", "remove"]),
                            (first, ["archive", "purge", "remove"])):
            self.assertFalse(plan["blocked"])
            self.assertEqual([step["kind"] for step in plan["steps"]], kinds)
            for view in (mp.render, mp.decision):
                self.assertIn("target and draft · org/model", flat(view(plan, width=44)))
        first["steps"][0]["facts"]["archive_root"] = found.archive_root
        model["archive"] = archived(0)
        self.assertEqual(mp.after_backup(found, first), "same")
        row["snapshots"].pop("draft")
        model["catalog_specs"].pop()
        self.assertEqual(mp.after_backup(found, first), "changed")
        with self.assertRaisesRegex(ValueError, "choices changed"):
            mp.check_removal_selection(found, direct, mp.compose(found, target, archive_first=True))

    def test_shared_manifest_requires_matching_roles_and_one_original_location(self):
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=MODEL)
        for change in (dict(model_id="org/draft"), dict(model_commit="f" * 40), dict(home=home("n2"))):
            row = recipe(snapshots={"target": member, "draft": dict(member, **change)})
            model = ready_model()
            model["catalog_specs"].append(dict(model["catalog_specs"][0], snapshot="draft"))
            found = cluster([row], files([model]))
            for target in ("backup:", "cluster:"):
                plan = mp.compose(found, target + SPEC, archive_first=target == "cluster:")
                self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel")])

    def test_every_file_set_must_have_a_verified_backup_before_removal(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        main = ready_model()
        draft = entry(DRAFT, "org/draft", [home("n1")], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        found = cluster([row], files([main, draft]))
        found.archive_root = "/fixture/archive"
        approved = mp.compose(found, f"cluster:{SPEC}", archive_first=True)
        for step in approved["steps"]:
            if step["kind"] == "archive":
                step["facts"]["archive_root"] = "/fixture/archive"
        main["archive"] = archived()
        self.assertIn("no verified backup", mp.after_backup(found, approved))
        # Direct removal remains optional. Backup first must revisit the target
        # even if its receipt predates a missing or damaged archive.
        direct = mp.compose(found, f"cluster:{SPEC}")
        self.assertEqual([step["kind"] for step in direct["steps"]], ["purge", "remove", "remove"])
        reviewed = mp.compose(found, f"cluster:{SPEC}", archive_first=True)
        self.assertEqual([step["facts"]["manifest"] for step in reviewed["steps"] if step["kind"] == "archive"],
                         [MODEL, DRAFT])
        for invalid in ({"verified": False}, {"verified_at": None}, {"root": "/fixture/other"},
                        {"verified_at": "unknown"}, {"verified_at": utc(NOW + timedelta(seconds=1))},
                        {"snapshot_manifest_id": MODEL}):
            draft["archive"] = {**archived(), "snapshot_manifest_id": DRAFT, **invalid}
            self.assertIn("no verified backup", mp.after_backup(found, approved))
        draft["archive"] = dict(archived(), snapshot_manifest_id=DRAFT)
        self.assertEqual(mp.after_backup(found, approved), "same")
        # Saved receipts alone must not cover a set omitted from this run.
        partial = dict(approved, steps=approved["steps"][1:])
        self.assertIn("required file sets could not be confirmed", mp.after_backup(found, partial))
        for change in ("missing", "reordered", "issue"):
            doc = files([main, draft])
            if change == "missing":
                doc["nodes"].pop()
            elif change == "reordered":
                doc["nodes"].reverse()
            else:
                doc["issues"].append("Incomplete controller records")
            partial = cluster([row], doc)
            partial.archive_root = found.archive_root
            self.assertIn("confirm every saved machine", mp.after_backup(partial, approved))
        draft["locations"][0]["node_id"] = "n2"
        self.assertEqual(mp.after_backup(found, approved), "changed")

    def test_storage_offers_to_recheck_even_a_complete_set_of_backup_records(self):
        for target, manifest, specs in ((f"cluster:{SPEC}", MODEL, [SPEC]), (f"files:{NEW}", NEW, [])):
            with self.subTest(target=target):
                item = entry(manifest, "org/model", [home("n0")], specs=specs, archive=archived(manifest=manifest))
                found = cluster([recipe()], files([item]), saved={NEW: NEW_FILE})
                found.archive_root = "/fixture/archive"
                found.caller = "storage"
                plan = mp.compose(found, target)
                self.assertFalse(plan["blocked"])
                self.assertEqual(mp.plan_choices(plan, home=True)[0], ("cancel", "Cancel"))
                self.assertIn(("archive-first", "Back up first, then remove…"), mp.plan_choices(plan, home=True))
                for screen in (mp.free_screen(found), mp.render(plan), mp.decision(plan, width=32)):
                    text = flat(screen)
                    self.assertIn("Backup recorded (verified 4 days ago)", text)
                    self.assertIn("Recovery may need a download", text)
                combined = mp.compose(found, target, archive_first=True)
                self.assertFalse(combined["blocked"])
                self.assertEqual([step["kind"] for step in combined["steps"]], ["archive", "remove"])
                self.assertEqual(combined["steps"][0]["facts"]["manifest"], manifest)
                self.assertNotIn("archive-first", dict(mp.plan_choices(combined, home=True)))

    def test_remove_from_the_cluster_with_an_archive_says_it_can_be_restored(self):
        plan = mp.compose(cluster([recipe(archive=archived())], files([ready_model()])), f"cluster:{SPEC}")
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel"), ("go", "Go ahead")])
        self.assertIn("Its archive stays, verified 4 days ago, so it can be restored without the internet.",
                      flat(mp.render(plan, width=100)))
        # Without the archive location it cannot be restored from it until that is set.
        unset = mp.compose(cluster([recipe(archive=archived())], files([ready_model()]),
                                   archive_location="not-configured"), f"cluster:{SPEC}")
        self.assertIn("Its archive was verified 4 days ago, but the archive location is not set, so restoring it "
                      "first needs Cluster… → Settings….", flat(mp.render(unset, width=100)))

    def test_a_one_node_recipe_served_from_its_home_releases_it_and_deletes_only_the_home(self):
        row = recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)
        document = files([entry(OTHER_FILES, "org/other", [home("n0", binding(OTHER))], 60 * G, specs=[OTHER])])
        found = cluster([row], document)
        removable, _ = mp.free_options(found)
        self.assertEqual([option["target"] for option in removable], [f"cluster:{OTHER}"])
        self.assertTrue(flat(removable[0]["text"]).startswith(
            "Remove org/other from the cluster: frees 60.0 GiB. It deletes its home on spark-1"), removable[0])
        plan = mp.compose(found, f"cluster:{OTHER}")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["purge", "remove"])
        self.assertEqual(flat(plan["steps"][0]["sentence"]), "Release the copies of org/other; their files stay for "
                                                             "the steps after it, and this step deletes none.")

    def test_copies_two_recipes_share_make_the_cluster_figure_a_minimum(self):
        rows = [recipe(), recipe(OTHER, "org/model", MODEL, nodes=2, engine_args=["--max-model-len", "8192"])]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding(), binding(OTHER)), location("n1", "prepared", binding(), binding(OTHER))],
            specs=[SPEC, OTHER])])
        removable, _ = mp.free_options(cluster(rows, document))
        line = next(option for option in removable if option["target"].startswith("cluster:"))
        self.assertTrue(flat(line["text"]).startswith("Remove org/model from the cluster: frees at least 212 GiB. It "
                                                      "deletes its copies, then its home"), line)

    def test_a_copy_two_recipes_share_is_deleted_by_the_purge_that_releases_it_last(self):
        rows = [recipe(), recipe(OTHER, "org/model", MODEL, nodes=2, engine_args=["--max-model-len", "8192"])]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding(), binding(OTHER)), location("n1", "prepared", binding(), binding(OTHER))],
            specs=[SPEC, OTHER])])
        # Before anything runs, each recipe's own preview only releases the copy: the other still uses it.
        both = (("n0", "release-binding"), ("n1", "release-binding"))
        released = purge_preview(*both, shared=True)
        other = purge_preview(*both, spec=OTHER, shared=True)
        plan = mp.compose(cluster(rows, document), f"cluster:{SPEC}", previews={"0": (released, 0), "1": (other, 0)})
        self.assertEqual([(step["kind"], step["facts"]["spec"]) for step in plan["steps"]],
                         [("purge", SPEC), ("purge", OTHER), ("remove", SPEC)])
        self.assertEqual(plan["blocked"], [])
        first, second = plan["steps"][:2]
        self.assertEqual(first["facts"]["nodes"], [])
        self.assertEqual(flat(first["sentence"]), "Release the copies of org/model (3 machines); their files stay for "
                                                  "the steps after it, and this step deletes none.")
        # Once the first Purge ran, the copy is the second recipe's alone, so its Purge deletes it: the
        # plan says so, and that step's own preview at its turn is what the plan said.
        self.assertEqual(second["facts"]["nodes"], ["n1"])
        decision = flat(mp.decision(plan, width=44))
        self.assertIn(flat(first["sentence"]), decision)
        self.assertIn(flat(second["sentence"]), decision)
        self.assertIn("this step deletes none", decision)
        self.assertEqual(flat(second["sentence"]), "Delete the copies of org/model (2 machines) on spark-2 (212 GiB).")
        last = purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), spec=OTHER)
        self.assertEqual(mp.assess(second, other, 0, NAMES)[0], "differs")
        self.assertEqual(mp.assess(second, last, 0, NAMES), ("same", ""))
        # The first step approved no deletion: the same preview for it still stops the run.
        self.assertEqual(mp.assess(first, last, 0, NAMES), ("differs", "it would also delete copies on spark-2"))

    def test_each_purge_of_a_cluster_plan_deletes_only_what_the_steps_before_it_leave_to_it(self):
        rows = [recipe(), recipe(OTHER, "org/model", MODEL, nodes=2, engine_args=["--max-model-len", "8192"])]
        document = files([entry(MODEL, "org/model", [
            home("n0", binding(), binding(OTHER)), location("n1", "prepared", binding(), binding(OTHER)),
            location("n2", "prepared", binding())], specs=[SPEC, OTHER])])
        found = cluster(rows, document)
        first, second = mp.compose(found, f"cluster:{SPEC}")["steps"][:2]
        # The first recipe's own copy goes with it; the copy it shares waits for the second recipe's Purge.
        self.assertEqual((first["facts"]["spec"], first["facts"]["nodes"]), (SPEC, ["n2"]))
        self.assertEqual(flat(first["sentence"]), "Delete the copies of org/model (3 machines) on spark-3 (212 GiB).")
        self.assertEqual((second["facts"]["spec"], second["facts"]["nodes"]), (OTHER, ["n1"]))
        # The scan the page shows is not changed by planning from it.
        self.assertEqual(mp.purge_facts(found, OTHER)["freed"], {})

    def test_a_preview_that_refuses_blocks_the_plan_and_one_with_nothing_left_drops_its_step(self):
        found = cluster([recipe()], files([ready_model()]))
        refused = {"ok": True, "result": {"plan": {"kind": "pulsar-purge-plan", "eligible": False,
                                                   "blockers": ["prepared copy is pinned"],
                                                   "blocker_details": [{"code": "pinned", "message": "pinned",
                                                                        "node_id": "n1", "fix": "unpin first"}],
                                                   "actions": [], "views": []}, "incomplete_preparations": []}}
        plan = mp.compose(found, f"purge:{SPEC}", previews={"0": (refused, 0)})
        self.assertNotIn(("go", "Go ahead"), mp.plan_choices(plan))
        self.assertTrue(plan["blocked"])
        empty = {"ok": True, "result": {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [],
                                                 "actions": [], "views": []}, "incomplete_preparations": []}}
        plan = mp.compose(found, f"purge:{SPEC}", previews={"0": (empty, 0)})
        self.assertEqual(plan["steps"], [])
        self.assertIn("Nothing to do", mp.render(plan, width=100))

    def test_a_step_whose_own_preview_deletes_more_than_the_plan_said_differs(self):
        step = mp.compose(cluster([recipe()], files([ready_model()])), f"purge:{SPEC}")["steps"][0]
        more = {"plan": {"kind": "pulsar-purge-plan", "eligible": True, "blockers": [], "views": [],
                         "actions": [{"node_id": "n0", "action": "remove-copy"}, {"node_id": "n1", "action": "remove-copy"}]},
                "incomplete_preparations": []}
        self.assertEqual(mp.assess(step, more, 0, NAMES), ("differs", "it would also delete copies on spark-1"))

    def test_unlinked_preparation_is_reviewed_with_its_recipe_without_permitting_a_different_copy(self):
        from model_library.file_discovery import MISSING_STAGE
        path = "/fixture/views/.pending-" + "a" * 32
        stage = {"path": path, "kind": "incomplete", "reason": MISSING_STAGE, "preparation_spec_id": SPEC,
                 "preparation_snapshot_manifest_id": MODEL, "container_references": []}
        transaction = {"node_id": "n1", "stage": path, "spec_id": SPEC, "snapshot_manifest_id": MODEL}
        for target in ("clear:", "purge:", "cluster:"):
            clearing = target == "clear:"
            document = files([] if clearing else [ready_model()])
            document["nodes"][1]["unidentified"] = [stage]
            found = cluster([recipe()], document)
            preview = (purge_preview() if clearing else
                       purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), ("n2", "remove-copy")))
            preview["result"]["incomplete_preparations"] = [dict(transaction)]
            plan = mp.compose(found, target + SPEC, previews={"0": (preview, 0)})
            self.assertEqual(plan["blocked"], [])
            self.assertIn("No staging directory was found for 1 record on spark-2", flat(mp.decision(plan, width=80)))
            step = plan["steps"][0]
            self.assertEqual(mp.assess(step, preview), ("same", ""))
            preview["result"]["incomplete_preparations"][0]["stage"] += "-other"
            self.assertEqual(mp.assess(step, preview)[0], "differs")

    def test_clear_matches_the_exact_unfinished_copies_and_rejects_completed_ones(self):
        stage = {"path": "/fixture/views/.pending-a", "kind": "incomplete", "preparation_spec_id": SPEC,
                 "preparation_snapshot_manifest_id": MODEL, "container_references": []}
        transaction = {"stage": stage["path"], "node_id": "n0", "snapshot_manifest_id": MODEL, "spec_id": SPEC}

        def current(*records):
            preview = purge_preview()
            preview["result"]["incomplete_preparations"] = list(records)
            return preview

        found = cluster([recipe()], files([], nodes=[node("n0", "spark-1", unfinished=[stage])]))
        step = mp.compose(found, "clear:" + SPEC)["steps"][0]
        self.assertEqual(mp.assess(step, current(transaction)), ("same", ""))
        self.assertEqual(mp.assess(step, current())[0], "skip")
        for changed in ({"stage": "/fixture/views/.pending-b"}, {"node_id": "n1"},
                        {"snapshot_manifest_id": DRAFT}, {"spec_id": OTHER}, {"stage": None}):
            with self.subTest(changed=changed):
                proposal = current(dict(transaction, **changed))
                self.assertIn(mp.assess(step, proposal)[0], ("differs", "blocked"))
                plan = mp.compose(found, "clear:" + SPEC, previews={"0": (proposal, 0)})
                self.assertTrue(plan["blocked"])
                self.assertNotIn(("go", "Go ahead"), mp.plan_choices(plan))
        for records in (None, 1, [{}], [transaction, transaction]):
            preview = current()
            preview["result"]["incomplete_preparations"] = records
            self.assertEqual(mp.assess(step, preview)[0], "blocked")
        for action in ("release-binding", "remove-copy"):
            finished = purge_preview(("n0", action))
            finished["result"]["incomplete_preparations"] = [transaction]
            self.assertEqual(mp.assess(step, finished)[0], "differs")
        finished = current(transaction)
        finished["result"]["plan"]["views"] = [{"node_id": "n0"}]
        self.assertEqual(mp.assess(step, finished)[0], "differs")

    def test_unfinished_copies_cannot_be_added_to_serving_or_cluster_removal(self):
        found = cluster([recipe()], files([ready_model()]))
        changed = purge_preview(("n1", "remove-copy"), ("n2", "remove-copy"))
        changed["result"]["incomplete_preparations"] = [
            {"node_id": "n1", "stage": "/fixture/views/.pending-a", "spec_id": SPEC, "snapshot_manifest_id": MODEL}]
        for target in ("purge:", "cluster:"):
            step = mp.compose(found, target + SPEC)["steps"][0]
            self.assertEqual(mp.assess(step, changed)[0], "differs")

    def test_copy_actions_match_each_set_on_the_same_machine_and_preserve_protection(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        draft = location("n1", "prepared", binding(), hub_path="/fixture/draft/n1")
        found = cluster([row], files([ready_model(), entry(DRAFT, "org/draft", [draft], specs=[SPEC])]))
        steps = mp.compose(found, "purge:" + SPEC)["steps"]
        purge = purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), ("n2", "remove-copy"),
                              ("n1", "remove-copy"))
        inner = purge["result"]["plan"]
        inner["views"][-1].update(snapshot_manifest_id=DRAFT, hub_path=draft["hub_path"])
        keep = mp.compose(found, "keep:" + SPEC)["steps"][0]
        pin = {"kind": "pulsar-retention-plan", "action": "pin", "views": inner["views"]}
        for step, preview in ((steps[0], purge), (keep, pin)):
            self.assertEqual(mp.assess(step, preview), ("same", ""))
            original = inner["views"][-1]
            for diff in ({"snapshot_manifest_id": OTHER_FILES}, {"spec_id": OTHER}, {"hub_path": "/fixture/other"},
                         {"node_id": "n2"}, {"path": "/fixture/other"}, {"pinned": True}, {"is_home_view": True}):
                inner["views"][-1] = dict(original, **diff)
                self.assertEqual(mp.assess(step, preview)[0], "differs", diff)
            inner["views"][-1] = original
        inner["actions"][-1].update(action="release-binding", retained_bindings=1)
        self.assertEqual(mp.assess(steps[0], purge)[0], "differs")
        inner["views"].pop()
        self.assertEqual(mp.assess(steps[0], purge)[0], "differs")
        self.assertEqual(mp.assess(keep, pin)[0], "differs")

    def test_complete_recipe_previews_name_both_file_sets_and_original_locations(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model",
                                           "model_commit": "c" * 40},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft",
                                          "model_commit": "e" * 40}})
        draft = entry(DRAFT, "org/draft", [home("n1", binding()),
                      location("n2", "prepared", binding(), hub_path="/fixture/draft/n2")], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        draft["model_commit"] = "e" * 40
        found = cluster([row], files([ready_model(), draft]))
        for target in ("purge:", "cluster:", "keep:", "backup:"):
            plan = mp.compose(found, target + SPEC)
            full, brief = mp.render(plan, width=100), mp.decision(plan, width=80)
            for view in (full, brief):
                self.assertIn(SPEC[:12], view)
                self.assertIn("target · org/model", view)
                self.assertIn("draft · org/draft", view)
            for text in ("Original files on spark-1", "Original files on spark-2", "c" * 40, "e" * 40, MODEL, DRAFT):
                self.assertIn(text, full)
            if target == "cluster:":
                self.assertIn("Delete listed serving copies, then originals.", flat(brief))
                for columns, rows in ((80, 12), (32, 24)):
                    summary = mp.decision(plan, width=columns)
                    self.assertLessEqual(len(summary.splitlines()) + len(mp.plan_choices(plan)) + 3, rows)
                    for word in ("spark-1", "spark-2", "spark-3", "Release references", "Keep backups"):
                        self.assertIn(word, flat(summary))
            if target == "purge:":
                self.assertIn("Release on spark-2. Original files stay in this step", full)
                self.assertIn("Delete serving copy on spark-3", full)
            for width in (32, 44, 80):
                for renderer in (mp.render, mp.decision):
                    self.assertTrue(all(len(line) <= width for line in renderer(plan, width=width).splitlines()))

    def test_multi_set_brief_distinguishes_originals_from_serving_copies_and_planned_backups(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        model = entry(MODEL, "org/model", [home("n0", binding())], specs=[SPEC])
        draft = entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        found = cluster([row], files([model, draft]))
        remove = mp.compose(found, "cluster:" + SPEC)
        self.assertEqual([step["kind"] for step in remove["steps"]], ["purge", "remove", "remove"])
        brief = flat(mp.decision(remove, width=44))
        self.assertIn("Release references. Delete originals only. Keep backups.", brief)
        self.assertNotIn("serving copies", brief)
        self.assertIn("No complete backup confirmed", brief)
        for target in ("backup:", "cluster:"):
            plan = mp.compose(found, target + SPEC, archive_first=target == "cluster:")
            self.assertEqual([step["kind"] for step in plan["steps"][:2]], ["archive", "archive"])
            brief = flat(mp.decision(plan, width=44))
            self.assertIn("Verify the backup if present. Only copy from spark-1 if absent", brief)
            self.assertIn("Verify the backup if present. Only copy from spark-2 if absent", brief)
            self.assertIn("No backup is replaced.", brief)
            self.assertNotIn("Existing backups are verified", brief)

    def test_backup_binds_the_scan_to_both_original_paths_and_the_configured_destination(self):
        found = cluster([recipe()], files([ready_model()]))
        found.archive_root = "/fixture/archive"
        approved = {"kind": "pulsar-archive-plan", "home": home("n0"), "snapshot_manifest_id": MODEL,
                    "archive_root": found.archive_root, "archive_action": "copy"}
        for target in ("backup:", "cluster:"):
            def preview(**change):
                return mp.compose(found, target + SPEC, archive_first=target == "cluster:",
                                  previews={"0": (dict(approved, **change), 0)})

            self.assertFalse(preview()["blocked"])
            for key in ("hub_path", "path"):
                missing = home("n0")
                del missing[key]
                for original in (home("n0", **{key: "/fixture/different"}), missing):
                    with self.subTest(target=target, key=key, missing=key not in original):
                        self.assertEqual(mp.plan_choices(preview(home=original)), [("cancel", "Cancel")])
            for change in (dict(archive_root="/fixture/other"), dict(home="invalid")):
                with self.subTest(target=target, change=change):
                    self.assertEqual(mp.plan_choices(preview(**change)), [("cancel", "Cancel")])

    def test_backup_decision_uses_each_destinations_current_presence_before_removal_too(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        draft = entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        found = cluster([row], files([ready_model(), draft]))
        for action in ("verify", "copy"):
            previews = {str(i): ({"kind": "pulsar-archive-plan", "home": home(host),
                                   "archive_root": "/fixture/archive", "snapshot_manifest_id": manifest,
                                   "archive_action": "verify" if i == 0 else action}, 0)
                        for i, (manifest, host) in enumerate([(MODEL, "n0"), (DRAFT, "n1")])}
            for target in ("backup:", "cluster:"):
                plan = mp.compose(found, target + SPEC, archive_first=target == "cluster:", previews=previews)
                self.assertEqual(plan["blocked"], [])
                brief = flat(mp.decision(plan, width=44))
                self.assertIn("target · org/model · Verify originals on spark-1 and existing backup", brief)
                self.assertIn("No backup is replaced.", brief)
                full = flat(mp.render(plan, width=80))
                self.assertIn("Verify the originals of target · org/model on spark-1 and the existing backup", full)
                self.assertNotIn("Create missing backups", brief)
                if action == "verify":
                    self.assertIn("draft · org/draft · Verify originals on spark-2 and existing backup", brief)
                    self.assertNotIn("Copy from", brief)
                    self.assertNotIn("Copy the", full)
                else:
                    self.assertIn("draft · org/draft · Copy from spark-2 to a new backup", brief)

    def test_multi_set_review_keeps_conditional_deletion_of_a_missing_copy_or_stage_visible(self):
        from model_library.file_discovery import MISSING_STAGE
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        draft = entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        for stage in (False, True):
            model = ready_model()
            document = files([model, draft])
            if stage:
                document["nodes"][1]["unidentified"] = [{
                    "path": "/fixture/views/.pending-" + "a" * 32, "kind": "incomplete", "reason": MISSING_STAGE,
                    "preparation_spec_id": SPEC, "preparation_snapshot_manifest_id": MODEL, "container_references": []}]
            else:
                model["locations"][1]["state"] = "missing"
            found = cluster([row], document)
            for target in ("purge:", "cluster:"):
                plan = mp.compose(found, target + SPEC)
                self.assertEqual(plan["blocked"], [])
                for render in (mp.render, mp.decision):
                    view = flat(render(plan, width=80))
                    if stage:
                        self.assertIn("No staging directory was found for 1 record on spark-2", view)
                        self.assertIn("any matching files at their destinations", view)
                    else:
                        self.assertIn("Release missing copy on spark-2", view)
                        self.assertIn("If the recorded files are back, Purge deletes them", view)
                        self.assertNotIn("Delete serving copy on spark-2", view)

    def test_purge_recovery_uses_each_sets_observed_originals_from_either_row(self):
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model",
                                           "model_commit": "c" * 40},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft",
                                          "model_commit": "c" * 40}})
        target = entry(MODEL, "org/model", [home("n0", binding())], specs=[SPEC])
        copy = location("n0", "prepared", binding())
        for state, expected in ((None, "No registered original files"),
                                ("missing", "Original files missing on spark-2"),
                                ("unknown", "Original files unconfirmed on spark-2"),
                                ("present", "Original files stay on spark-2")):
            with self.subTest(state=state):
                locations = [copy] if state is None else [copy, home("n1", state=state)]
                draft = entry(DRAFT, "org/draft", locations, 4 * G, specs=[SPEC])
                draft["catalog_specs"][0]["snapshot"] = "draft"
                found = cluster([row], files([target, draft]))
                found.caller = "models"
                for item in (target, draft):
                    self.assertIn("purge:" + SPEC, dict(mp.local_targets(found, item)["free"]))
                plan = mp.compose(found, "purge:" + SPEC)
                self.assertFalse(plan["blocked"])
                for screen in (mp.free_screen(found, width=44), mp.render(plan, width=44), mp.decision(plan, width=44)):
                    text = flat(screen)
                    self.assertIn("target · Original files stay on spark-1", text)
                    self.assertIn("draft · " + expected, text)
                    if state != "present":
                        self.assertIn("No verified backup. A download may be needed.", text)
                        self.assertNotIn("without a download", text)
                        self.assertNotIn("Original files on spark-2", text)
                draft["archive"] = archived(manifest=DRAFT)
                review = flat(mp.decision(mp.compose(found, "purge:" + SPEC), width=32))
                self.assertIn("draft · " + expected + ". Backup last verified 4 days ago", review)
                self.assertNotIn("A download may be needed", review)

    def test_removing_shared_originals_names_other_catalog_specs_even_without_bindings(self):
        other = SPEC[:12] + "d" * 52
        row = recipe(snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        model = ready_model()
        model["catalog_specs"].append({"spec_id": other, "snapshot": "target", "model_id": "org/model"})
        model["archive"] = archived()
        draft = entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        found = cluster([row, recipe(other)], files([model, draft]))
        found.caller = "storage"
        for backup in (False, True):
            plan = mp.compose(found, "cluster:" + SPEC, archive_first=backup)
            self.assertFalse(plan["blocked"])
            self.assertEqual([step["facts"]["spec"] for step in plan["steps"]], [SPEC] * len(plan["steps"]))
            for render in (mp.render, mp.decision):
                text = flat(render(plan, width=44))
                self.assertIn(f"[{SPEC[:13]}]", text)
                self.assertIn(f"target · org/model · Originals also needed by [{other[:13]}] (target)", text)
                self.assertIn("Delete", text)
                self.assertEqual(text.count(other[:13]), 1)
                if not backup:
                    self.assertIn("target · Backup recorded (verified 4 days ago)", text)
                    self.assertIn("draft · No verified backup. Recovery needs another download (4.00 GiB)", text)
                    self.assertNotIn("download (216 GiB)", text)

    def test_original_removal_requires_the_same_catalog_dependencies_in_both_reads(self):
        for change in ("omitted", "unlisted", "role", "revision", "model", "association", "manifest", "catalog issue"):
            with self.subTest(change=change):
                rows = [recipe(snapshot_revision="c" * 40), recipe(OTHER, snapshot_revision="c" * 40)]
                model = ready_model()
                document = files([model])
                other = dict(model["catalog_specs"][0], spec_id=OTHER)
                if change != "omitted":
                    model["catalog_specs"].append(other)
                if change == "unlisted":
                    rows.pop()
                elif change == "role":
                    other["snapshot"] = "draft"
                elif change == "revision":
                    rows[1]["snapshot_revision"] = "c" * 39 + "d"
                elif change == "model":
                    rows[1]["model_id"] = "org/other"
                elif change == "association":
                    other["model_id"] = "org/other"
                elif change == "manifest":
                    rows[1]["snapshot_manifest_id"] = OTHER_FILES
                elif change == "catalog issue":
                    document["issues"].append("Catalog association could not be read: invalid spec")
                found = cluster(rows, document)
                found.caller = "storage"
                preview = purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), ("n2", "remove-copy"))
                for first in (False, True):
                    plan = mp.compose(found, "cluster:" + SPEC, archive_first=first,
                                      previews={str(int(first)): (preview, 0)})
                    self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel")])
                    self.assertIn("catalog", flat(mp.decision(plan, width=44)))

    def test_unlisted_originals_need_a_complete_catalog_before_removal(self):
        model = entry(MODEL, "org/model", [home("n0")])
        for rows, issues in (([recipe(snapshot_revision="c" * 40)], []),
                             ([], ["Catalog association could not be read: invalid spec"])):
            found = cluster(rows, dict(files([model]), issues=issues), saved={MODEL: "model.json"})
            self.assertEqual(mp.plan_choices(mp.compose(found, "files:" + MODEL)), [("cancel", "Cancel")])

    def test_historical_and_unsupported_recipes_remain_dependencies_without_extra_purges(self):
        rows = [recipe(snapshot_revision="c" * 40),
                recipe(OTHER, snapshot_revision="c" * 40, historical=True),
                recipe(THIRD, snapshot_revision="c" * 40, start_supported=False)]
        model = entry(MODEL, "org/model", [home("n0")], specs=[SPEC, OTHER, THIRD])
        found = cluster(rows, files([model]))
        plan = mp.compose(found, "cluster:" + SPEC)
        self.assertFalse(plan["blocked"])
        self.assertEqual([step["kind"] for step in plan["steps"]], ["remove"])
        self.assertEqual(plan["steps"][0]["facts"]["also_used_by"], [[OTHER, "target"], [THIRD, "target"]])
        self.assertNotIn(OTHER, found.catalog)

    def test_shared_bindings_distinguish_colliding_ids_even_outside_the_catalog(self):
        other, outside = (SPEC[:12] + digit * 52 for digit in "de")
        for action in ("purge", "keep", "unkeep"):
            with self.subTest(action=action):
                model = ready_model(pinned=action == "unkeep")
                model["locations"][-1]["bindings"].extend([binding(other), binding(outside)])
                model["catalog_specs"].append(dict(model["catalog_specs"][0], spec_id=other))
                found = cluster([recipe(), recipe(other)], files([model]))
                plan = mp.compose(found, action + ":" + SPEC)
                self.assertFalse(plan["blocked"])
                for view in (mp.render, mp.decision):
                    text = flat(view(plan, width=44))
                    for spec in (SPEC, other, outside):
                        self.assertIn(f"[{spec[:13]}]", text)
                    self.assertNotIn(f"[{SPEC[:12]}]", text)

    def test_review_names_the_other_spec_whose_shared_files_stay(self):
        document = files([entry(MODEL, "org/model", [home("n0", binding()), location("n1", "prepared", binding()),
                          location("n2", "prepared", binding(), binding(OTHER))], specs=[SPEC, OTHER])])
        found = cluster([recipe(), recipe(OTHER)], document)
        plan = mp.compose(found, f"purge:{SPEC}")
        for view in (mp.render(plan, width=100), mp.decision(plan, width=80)):
            self.assertIn(f"spark-3 shares files with [{OTHER[:12]}]", flat(view))
            self.assertIn("Release on spark-3. Shared files stay", flat(view))
            self.assertIn("Delete serving copy on spark-2", flat(view))
        together = mp.compose(found, f"cluster:{SPEC}")
        full = flat(mp.render(together, width=100))
        self.assertIn(f"Step 1 · Spec [{SPEC[:12]}]", full)
        self.assertIn(f"Step 2 · Spec [{OTHER[:12]}]", full)
        self.assertEqual(full.count("Delete serving copy on spark-3"), 1)

    def test_missing_directory_keeps_only_its_own_recorded_path_for_purge_and_unpin(self):
        from model_library.local import prepared_record
        for pinned in (False, True):
            model = ready_model(pinned=pinned)
            missing = model["locations"][1]
            del missing["path"]
            record = prepared_record(
                {"schema_version": 1, "kind": "pulsar-home", "snapshot_manifest_id": MODEL, "node_id": "n1",
                 "hub_path": missing["hub_path"], "path": missing["hub_path"] + "/snapshot",
                 "verification": {"snapshot_manifest_id": MODEL}, "verified_at": utc(NOW)},
                spec_id=SPEC, topology_id="fixture", rank=1, pinned=pinned)
            missing.update(state="missing", bindings=[record])
            found = cluster([recipe()], files([model]))
            preview = purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), ("n2", "remove-copy"))
            views = preview["result"]["plan"]["views"]
            views[1] = dict(record)
            if pinned:
                for view in views:
                    view["pinned"] = True
                preview = {"kind": "pulsar-retention-plan", "action": "unpin", "views": views}
            for prefix in (("unkeep:",) if pinned else ("purge:", "cluster:")):
                plan = mp.compose(found, prefix + SPEC)
                step = plan["steps"][0]
                self.assertEqual(mp.assess(step, preview), ("same", ""))
                if not pinned:
                    self.assertIn("1 missing copy on spark-2", flat(mp.decision(plan, width=80)))
                    self.assertIn("212 GiB", flat(step["sentence"]))
                    self.assertNotIn("424 GiB", flat(step["sentence"]))
                views[1]["path"] += "/other"
                self.assertEqual(mp.assess(step, preview)[0], "differs")
                views[1] = dict(record)
            for diff in ({"node_id": "n2"}, {"hub_path": "/other"}, {"path": "../relative"},
                         {"is_home_view": True}, {"snapshot_manifest_id": OTHER_FILES}):
                missing["bindings"] = [dict(record, **diff)]
                self.assertIsNone(mp._copy_scope(cluster([recipe()], files([model])), SPEC, purge=not pinned), diff)
            missing.update(bindings=[record], state="unknown")
            self.assertIsNone(mp._copy_scope(cluster([recipe()], files([model])), SPEC, purge=not pinned))

    def test_keep_and_stop_keeping_are_pin_and_unpin(self):
        found = cluster([recipe()], files([ready_model()]))
        self.assertEqual(mp.intent_choices(found, "keep"), [(f"keep:{SPEC}", "Keep org/model on the cluster"), ("back", "Back")])
        plan = mp.compose(found, f"keep:{SPEC}")
        self.assertEqual(plan["steps"][0]["command"], ["./pulsar", "model", "pin", SPEC, "--yes"])
        self.assertIn("Pulsar marks them as kept (pins them), so Free up space… never offers them",
                      flat(mp.render(plan, width=100)))
        kept = cluster([recipe()], files([ready_model(pinned=True)]))
        self.assertEqual(mp.intent_choices(kept, "keep"),
                         [(f"unkeep:{SPEC}", "Stop keeping org/model"), ("back", "Back")])
        self.assertEqual(mp.compose(kept, f"unkeep:{SPEC}")["steps"][0]["command"],
                         ["./pulsar", "model", "unpin", SPEC, "--yes"])

    def test_back_up_covers_every_required_snapshot_in_one_plan_and_skips_what_is_archived(self):
        member = {"model_id": "org/model", "model_commit": "c" * 40}
        row = recipe(snapshots={
            "target": {**member, "snapshot_manifest_id": MODEL, "home": {"node_id": "n0"}, "archive": None},
            "draft": {**member, "model_id": "org/draft", "snapshot_manifest_id": DRAFT, "home": {"node_id": "n1"},
                      "archive": None}})
        document = files([ready_model(), entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])])
        plan = mp.compose(cluster([row], document), f"backup:{SPEC}")
        self.assertEqual([step["command"] for step in plan["steps"]], [
            ["./pulsar", "model", "archive", "create", SPEC, "--snapshot", "target", "--yes"],
            ["./pulsar", "model", "archive", "create", SPEC, "--snapshot", "draft", "--yes"]])
        text = flat(mp.render(plan, width=100))
        self.assertIn("1. Copy the model files from its home on spark-1 into the archive (212 GiB).", text)
        self.assertIn("2. Copy the files of org/draft (a model it also loads) from its home on spark-2 into the "
                      "archive (4.00 GiB).", text)
        self.assertIn("No archive is replaced or deleted.", text)
        row["snapshots"]["target"]["archive"] = archived()
        plan = mp.compose(cluster([row], document), f"backup:{SPEC}")
        self.assertEqual(len(plan["steps"]), 1)
        self.assertIn("archived already, verified 4 days ago", flat(mp.render(plan, width=100)))

    def test_back_up_reports_each_completed_and_skipped_set(self):
        for caller in ("", "Home"):
            for saved, copied in (("target", "draft"), ("draft", "target")):
                with self.subTest(caller=caller, saved=saved):
                    members = {"target": ("org/model", MODEL), "draft": ("org/draft", DRAFT)}
                    row = recipe(snapshots={
                        role: {"model_id": model, "model_commit": "c" * 40, "snapshot_manifest_id": manifest,
                               "archive": archived(manifest=manifest) if role == saved else None}
                        for role, (model, manifest) in members.items()})
                    source = cluster([row], files([
                        ready_model(), entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G, specs=[SPEC])]))
                    source.caller = caller
                    plan = mp.compose(source, f"backup:{SPEC}")
                    self.assertEqual([step["facts"]["snapshot"] for step in plan["steps"]], [copied])
                    screen = flat(mp.intent_screen(source, "backup", width=44))
                    self.assertIn("skips file sets with a verified backup record", screen)
                    self.assertIn(source.action(mp.CHECK_LABEL), screen)
                    self.assertIn("verified 4 days ago", flat(mp.render(plan, width=44)))
                    result = flat(mp.outcome(plan, done=1, width=44))
                    self.assertIn(f"backed up {copied} for org/model", result)
                    self.assertIn(f"did not recheck the backup for {saved}", result)
                    self.assertNotIn("org/model is backed up", result)

    def test_check_the_archives_verifies_each_archived_snapshot_with_no_preview(self):
        plan = mp.compose(cluster([recipe(archive=archived())], files([ready_model()])), f"check:{SPEC}")
        self.assertEqual(plan["steps"][0]["command"], ["./pulsar", "model", "archive", "verify", SPEC])
        self.assertIsNone(plan["steps"][0]["preview"])
        self.assertIn("nothing is changed", flat(mp.render(plan, width=100)))

    def test_backup_verification_names_the_checked_and_unchecked_file_sets(self):
        for recorded in (("target",), ("draft",), ("target", "draft")):
            with self.subTest(recorded=recorded):
                members = {"target": ("org/model", MODEL), "draft": ("org/draft", DRAFT)}
                row = recipe(snapshots={
                    role: {"model_id": model, "model_commit": "c" * 40, "snapshot_manifest_id": manifest,
                           "archive": archived(manifest=manifest) if role in recorded else None}
                    for role, (model, manifest) in members.items()})
                source = cluster([row], files([ready_model(), entry(DRAFT, "org/draft", [], specs=[SPEC])]))
                plan = mp.compose(source, f"check:{SPEC}")
                self.assertEqual([step["command"][-1] for step in plan["steps"]], list(recorded))
                text = flat(mp.outcome(plan, done=len(recorded), width=44))
                self.assertIn("verified backup files for org/model (" + " and ".join(recorded) + ")", text)
                if len(recorded) == 1:
                    other, = set(members) - set(recorded)
                    self.assertIn("No backup was checked for " + other, text)
                else:
                    self.assertNotIn("No backup was checked", text)

    def test_the_outcome_names_the_commands_that_ran(self):
        plan = mp.compose(cluster([recipe()], files([ready_model()])), f"cluster:{SPEC}")
        text = flat(mp.outcome(plan, done=2, ran=[step["shown"] for step in plan["steps"]], width=100))
        self.assertIn("✓ Done: org/model is removed from the cluster.", text)
        self.assertIn(f"Same as: ./pulsar model purge {SPEC} --yes ./pulsar model remove {SPEC} --yes", text)
        failed = flat(mp.outcome(plan, done=1, failed=1, rc=1, ran=[step["shown"] for step in plan["steps"]], width=100))
        self.assertIn("✗ Step 2 did not finish: Delete the home of the model files on spark-1 (212 GiB). The reason is "
                      "above. Done: 1 step before it.", failed)


def found_home(node):
    """A home folder no record names."""
    return location(node, "home", hub_path=f"/fixture/homes/{MODEL}", path=f"/fixture/homes/{MODEL}/snapshots/x")


def lost_copy(node, spec=SPEC, **fields):
    """A prepared copy's folder no record names, at the path Prepare uses for SPEC (a schema-2 spec's ID)."""
    return location(node, "prepared", hub_path=f"/fixture/views/{spec}", path=f"/fixture/views/{spec}/snapshots/x",
                    **fields)


def mixed_originals(shared="target"):
    """One set has unregistered originals on another recipe's node. The other has only serving copies."""
    from model_library.state import view_key
    sets = {"target": {"model_id": "org/model", "snapshot_manifest_id": MODEL, "model_commit": "c" * 40},
            "draft": {"model_id": "org/draft", "snapshot_manifest_id": DRAFT, "model_commit": "c" * 40}}
    rows = [recipe(SPEC, nodes=2, home_node=None, snapshots=sets),
            recipe(OTHER, sets[shared]["model_id"], sets[shared]["snapshot_manifest_id"],
                   home_node=None, snapshot_revision="c" * 40)]
    entries = []
    for role, item in sets.items():
        manifest = item["snapshot_manifest_id"]
        copy = location("n1", hub_path=f"/fixture/views/{view_key(SPEC, 'n1', manifest)}")
        current = entry(manifest, item["model_id"], [copy], specs=[SPEC])
        current["catalog_specs"][0]["snapshot"] = role
        if role == shared:
            current["locations"].append(location("n2", "home", hub_path=f"/fixture/homes/{manifest}"))
            current["catalog_specs"].append({"spec_id": OTHER, "snapshot": "target", "model_id": item["model_id"]})
        entries.append(current)
    return rows, files(entries)


def prepare_preview(*actions):
    return {"ok": True, "result": {"kind": "pulsar-preparation-plan", "eligible": True, "blockers": [],
                                   "blocker_details": [], "total_bytes": 212 * G, "budgets": {},
                                   "actions": [{"rank": rank, "node_id": node, "action": action}
                                               for rank, (node, action) in enumerate(actions)]}}


class LookForFiles(unittest.TestCase):
    """Record model files found on the nodes…: one plan from the page's scan."""

    def test_selected_registration_has_no_equivalent_that_can_download_or_copy(self):
        collection = files([entry(MODEL, "org/model", [found_home("n0"), lost_copy("n1")], specs=[SPEC])])
        found = cluster([recipe(home_node=None, snapshot_revision="c" * 40)], collection)
        plan = mp.compose(found, f"find:{SPEC}")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["register", "adopt"])
        ran = [step["shown"] for step in plan["steps"]]
        for result in (mp.outcome(plan, done=2, ran=ran), mp.outcome(plan, done=1, failed=1, rc=1, ran=ran)):
            self.assertNotIn("Same as:", result)
            self.assertNotIn("./pulsar model", result)

    def test_downloads_or_copies_that_never_finished_are_said_to_once(self):
        loose = {"path": "/fixture/homes/.pending-y", "kind": "incomplete", "reason": "incomplete staging"}
        for count, words in ((1, "1 download or copy on spark-2 never finished"),
                             (2, "2 downloads or copies on spark-2 never finished")):
            with self.subTest(count=count):
                nodes = [node("n0", "spark-1"), node("n1", "spark-2", unfinished=[loose] * count),
                         node("n2", "spark-3")]
                found = mp.find_items(mp.Cluster([recipe()], files([ready_model()], nodes=nodes),
                                                 budget()["nodes"], names=NAMES))
                self.assertEqual(found["cannot"], [f"{words}, so there is nothing complete to record. Pulsar never "
                                                   "deletes files it has no record of."])

    def test_the_page_offers_it_and_says_where_files_with_no_record_are(self):
        found = cluster([recipe(home_node=None)], files([entry(MODEL, "org/model", [found_home("n1")], specs=[SPEC])]))
        self.assertIn(("find", "Record model files found on the nodes…"), mp.page_choices(found))
        self.assertIn("Files Pulsar has no record of are on spark-2; Record model files found on the nodes… "
                      "records them.", flat(mp.page(found, width=100)))

    def test_a_home_found_with_no_record_is_one_step_through_downloads_own_reuse(self):
        found = cluster([recipe(home_node=None)], files([entry(MODEL, "org/model", [found_home("n1")], specs=[SPEC])]))
        plan = mp.compose(found, "find")
        step, = plan["steps"]
        self.assertEqual((step["kind"], step["command"], step["preview"]),
                         ("register", ["./pulsar", "model", "acquire", SPEC, "--node", "spark-2", "--yes"],
                          ["./pulsar", "model", "acquire", SPEC, "--node", "spark-2", "--plan", "--json"]))
        # Download's own check hashes every file, so its preview runs when the step's turn comes.
        self.assertEqual((step["preview_now"], plan["projected"]), (False, []))
        text = flat(mp.render(plan, width=100))
        self.assertIn("1. Record the files of org/model found on spark-2 (212 GiB) as its home, the copy Pulsar keeps. "
                      "Download checks them first; nothing is downloaded.", text)
        self.assertIn("Every file is hashed when no record names the folder, so each step can take a while.", text)
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel"), ("go", "Go ahead")])

    def test_the_register_step_holds_only_when_download_reuses_the_files_found(self):
        step = mp.compose(cluster([recipe(home_node=None)], files([entry(MODEL, "org/model", [found_home("n1")],
                                                                         specs=[SPEC])])), "find")["steps"][0]
        reuse = {"ok": True, "result": {"kind": "pulsar-acquisition-plan", "action": "reuse",
                                        "manifest": {"manifest_id": MODEL},
                                        "home": {"node_id": "n1", "snapshot_manifest_id": MODEL}}}
        self.assertEqual(mp.assess(step, reuse, 0, NAMES), ("same", ""))
        fetch = {"ok": True, "result": {"kind": "pulsar-acquisition-plan", "selected_node": "n1"}}
        verdict, reason = mp.assess(step, fetch, 0, NAMES)
        self.assertEqual(verdict, "differs")
        self.assertIn("this plan never downloads", reason)
        changed = {"ok": True, "result": {**reuse["result"], "manifest": {"manifest_id": DRAFT}}}
        self.assertEqual(mp.assess(step, changed, 0, NAMES)[0], "differs")
        elsewhere = {"ok": True, "result": {**reuse["result"],
                                            "home": {"node_id": "n2", "snapshot_manifest_id": MODEL}}}
        self.assertEqual(mp.assess(step, elsewhere, 0, NAMES)[0], "differs")
        self.assertEqual(mp.assess(step, {"ok": False, "error": {"message": "multiple managed homes match"}}, 1,
                                   NAMES), ("blocked", "multiple managed homes match"))

    def test_a_copy_no_record_names_is_taken_over_by_prepare_with_its_flag_after_a_preview(self):
        document = files([entry(MODEL, "org/model", [home("n0", binding()), location("n1", "prepared", binding()),
                                                     lost_copy("n2")], specs=[SPEC])])
        found = cluster([recipe()], document)
        plan = mp.compose(found, "find")
        step, = plan["steps"]
        self.assertEqual(step["command"], ["./pulsar", "model", "prepare", SPEC, "--adopt-unrecorded", "--yes"])
        self.assertEqual(step["preview"], ["./pulsar", "model", "prepare", SPEC, "--adopt-unrecorded", "--plan",
                                           "--json"])
        self.assertTrue(step["preview_now"])
        self.assertEqual(flat(step["sentence"]), "Take over the copy of org/model found on spark-3 after checking "
                                                 "every file (212 GiB). Pulsar records it only if every file matches; "
                                                 "nothing is copied or deleted.")
        # Prepare's own plan must answer adopt there; it then holds, and anything it would copy is said.
        preview = prepare_preview(("n0", "home-view"), ("n1", "reuse"), ("n2", "adopt"))
        same = mp.compose(found, "find", previews={"0": (preview, 0)})
        self.assertEqual((same["blocked"], same["steps"][0]["facts"]["copy_to"]), ([], []))
        copying = mp.compose(found, "find", previews={"0": (prepare_preview(("n0", "home-view"), ("n1", "copy"),
                                                                            ("n2", "adopt")), 0)})
        self.assertIn("nothing is deleted. Prepare also copies the files to spark-2, which has no copy, since every "
                      "serving node needs them before any copy is recorded.", flat(copying["steps"][0]["sentence"]))
        self.assertEqual(copying["steps"][0]["facts"]["copy_to"], ["n1"])
        nothing = mp.compose(found, "find", previews={"0": (prepare_preview(("n0", "home-view"), ("n1", "reuse"),
                                                                            ("n2", "reuse")), 0)})
        self.assertEqual(nothing["steps"], [])

    def test_when_its_turn_comes_a_take_over_that_would_copy_more_than_it_said_stops(self):
        document = files([entry(MODEL, "org/model", [home("n0", binding()), location("n1", "prepared", binding()),
                                                     lost_copy("n2")], specs=[SPEC])])
        found = cluster([recipe()], document)
        plan = mp.compose(found, "find", previews={"0": (prepare_preview(("n0", "home-view"), ("n1", "reuse"),
                                                                         ("n2", "adopt")), 0)})
        step = plan["steps"][0]
        later = prepare_preview(("n0", "home-view"), ("n1", "copy"), ("n2", "adopt"))
        self.assertEqual(mp.assess(step, later, 0, NAMES),
                         ("differs", "it would also copy the files to spark-2, which the plan did not say"))
        blocked = {"ok": True, "result": {"kind": "pulsar-preparation-plan", "eligible": False,
                                          "blockers": ["n2: a folder"], "actions": [],
                                          "blocker_details": [{"code": "unrecorded-destination", "message": "n2: a folder",
                                                               "node_id": "n2", "path": f"/fixture/views/{SPEC}",
                                                               "fix": "It cannot be taken over: its set of files "
                                                                      "differs from the manifest. Remove it."}]}}
        verdict, reason = mp.assess(step, blocked, 0, NAMES)
        self.assertEqual(verdict, "blocked")
        self.assertIn("its set of files differs from the manifest", reason)

    def test_a_home_to_record_comes_first_and_the_take_over_after_it_is_an_estimate(self):
        document = files([entry(MODEL, "org/model", [found_home("n0"), lost_copy("n1"), lost_copy("n2")],
                                specs=[SPEC])])
        plan = mp.compose(cluster([recipe(home_node=None)], document), "find")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["register", "adopt"])
        self.assertEqual(plan["projected"], [1])
        self.assertEqual(plan["steps"][1]["facts"]["nodes"], ["n1", "n2"])
        self.assertIn("2. Take over the copies of org/model found on spark-2 and spark-3 after checking every file "
                      "(212 GiB each).", flat(mp.render(plan, width=100)))
        # With no preview before the home is recorded, any copy Prepare then wants is more than the plan said.
        self.assertEqual(mp.assess(plan["steps"][1], prepare_preview(("n0", "home-view"), ("n1", "adopt"),
                                                                     ("n2", "copy")), 0, NAMES)[0], "differs")

    def test_registration_recovery_names_the_preparation_route_for_each_caller(self):
        route = "Models… → Browse catalog… → Prepare without starting"
        for caller in ("models", "storage", ""):
            for case in ("incomplete", "missing"):
                with self.subTest(caller=caller, case=case):
                    location = (dict(found_home("n1"), state="incomplete") if case == "incomplete"
                                else lost_copy("n1"))
                    row = recipe(home_node=None, snapshot_revision="c" * 40)
                    scanned = cluster([row], files([entry(MODEL, "org/model", [location], specs=[SPEC])]))
                    scanned.caller = caller
                    hint, = mp.find_items(scanned)["cannot"]
                    self.assertIn(route if caller else mp.READY_LABEL, hint)
                    self.assertNotIn(mp.READY_LABEL if caller else route, hint)
                    if caller:
                        plan = mp.compose(scanned, "find:report" if case == "incomplete" else f"find:{SPEC}")
                        self.assertEqual(plan["steps"], [])
                        text = flat(mp.render(plan, width=44))
                        if case == "incomplete":
                            self.assertIn("File inventory", text)
                            self.assertNotIn("restores or downloads", text)
                        else:
                            self.assertIn(route, text)

    def test_what_cannot_be_recorded_is_listed_with_why_and_what_gets_the_model_back(self):
        rows = [recipe(home_node=None), recipe(OTHER, "org/other", OTHER_FILES, home_node=None)]
        document = files([
            entry(MODEL, "org/model", [found_home("n1"), found_home("n2")], specs=[SPEC]),
            entry(OTHER_FILES, "org/other", [lost_copy("n1", OTHER)], 60 * G, specs=[OTHER]),
            entry(LOOSE, "org/forgotten", [found_home("n2")], 50 * G),
            entry(DRAFT, "org/draft", [lost_copy("n2", THIRD)], 4 * G, specs=[OTHER])])
        plan = mp.compose(cluster(rows, document), "find")
        self.assertEqual(plan["steps"], [])
        text = flat(mp.render(plan, width=100))
        self.assertIn("Nothing was found that Pulsar can record.", text)
        self.assertIn("Found, but Pulsar cannot record it here:", text)
        self.assertIn("Files of org/model were found on spark-2 and spark-3. Download records one home and stops when "
                      "it finds two, so neither is recorded", text)
        self.assertIn("A copy of org/other on spark-2: the model has no home on the cluster, the copy Pulsar keeps, "
                      "to record it against. Get a model with a recipe ready to serve… restores or downloads it", text)
        self.assertIn("org/forgotten @ cccccccc on spark-3 (50.0 GiB): no recipe in this catalog uses these files",
                      text)
        self.assertIn("A copy of org/draft @ cccccccc on spark-3 that no record names was made for a recipe outside "
                      "this catalog", text)
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel")])

    def test_a_node_that_did_not_answer_is_unknown_and_never_read_as_having_no_files(self):
        nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]
        found = cluster([recipe(home_node=None)], files([entry(MODEL, "org/model", [found_home("n2")], specs=[SPEC])],
                                                        nodes=nodes))
        plan = mp.compose(found, "find")
        self.assertEqual(plan["steps"], [])
        text = flat(mp.render(plan, width=100))
        self.assertIn("Not checked: spark-3 could not be checked, so the files there are unknown, not absent, and "
                      "nothing is offered there.", text)
        self.assertIn("Nothing was found that Pulsar can record on the nodes that answered.", text)

    def test_a_schema_3_recipes_copy_is_found_by_the_key_prepare_uses(self):
        from model_library.state import view_key
        member = {"model_id": "org/model", "model_commit": "c" * 40, "archive": None}
        row = recipe(snapshots={"target": {**member, "snapshot_manifest_id": MODEL, "home": {"node_id": "n0"}},
                                "draft": {**member, "model_id": "org/draft", "snapshot_manifest_id": DRAFT,
                                          "home": {"node_id": "n0"}}})
        name = view_key(SPEC, "n1", MODEL)
        copy = location("n1", "prepared", hub_path=f"/fixture/views/{name}", path=f"/fixture/views/{name}/s")
        document = files([entry(MODEL, "org/model", [home("n0", binding()), copy], specs=[SPEC]),
                          entry(DRAFT, "org/draft", [home("n0", binding())], 4 * G, specs=[SPEC])])
        plan = mp.compose(cluster([row], document), "find")
        self.assertEqual([(step["kind"], step["facts"]["nodes"]) for step in plan["steps"]], [("adopt", ["n1"])])

    def test_registration_checks_every_folder_and_machine_after_recording_the_original(self):
        collection = files([entry(MODEL, "org/model", [found_home("n0"), lost_copy("n1")], specs=[SPEC])])
        found = cluster([recipe(home_node=None, snapshot_revision="c" * 40)], collection)
        plan = mp.compose(found, f"find:{SPEC}")
        self.assertEqual(plan["blocked"], [])
        original, copies = plan["steps"]
        self.assertTrue(original["preview_now"])
        self.assertTrue(copies["projected"])
        self.assertIn(f"manifest {MODEL}", flat(mp.render(plan, width=180)))
        self.assertIn("spark-1, spark-2 and spark-3", flat(mp.render(plan, width=180)))
        proposal = prepare_preview(("n0", "home-view"), ("n1", "adopt"), ("n2", "reuse"))
        preview = proposal["result"]
        preview.update(spec_id=SPEC, snapshot_manifest_id=MODEL)
        preview["actions"][1]["path"] = lost_copy("n1")["hub_path"]
        self.assertEqual(mp.assess(copies, proposal, names=NAMES)[0], "same")
        for extra in ({"spec_id": OTHER}, {"snapshot_manifest_id": DRAFT}, {"actions": preview["actions"][:2]}):
            with self.subTest(extra=extra):
                self.assertEqual(mp.assess(copies, {"ok": True, "result": {**preview, **extra}}, names=NAMES)[0],
                                 "differs")
        for change in ({"path": "/another"}, {"node_id": "n0"}, {"action": "copy"}, {"action": "rebind"},
                       {"action": "reuse"}, {"action": "replace"}, {"action": "remove-copy"}):
            with self.subTest(change=change):
                actions = preview["actions"].copy()
                actions[1] = {**actions[1], **change}
                changed = {"ok": True, "result": {**preview, "actions": actions}}
                self.assertEqual(mp.assess(copies, changed, names=NAMES)[0], "differs")
        preview["actions"][2]["action"] = "copy"
        self.assertEqual(mp.assess(copies, proposal, names=NAMES)[0], "differs")

    def test_registration_rejects_a_second_file_set_that_moves_to_another_machine_or_needs_copying(self):
        from model_library.state import view_key
        member = {"model_id": "org/model", "model_commit": "c" * 40, "home": {"node_id": "n0"}}
        row = recipe(snapshots={"target": {**member, "snapshot_manifest_id": MODEL},
                                "draft": {**member, "model_id": "org/draft", "snapshot_manifest_id": DRAFT}})
        snapshots, proposals = [], []
        for role, item in row["snapshots"].items():
            manifest = item["snapshot_manifest_id"]
            path = f"/fixture/views/{view_key(SPEC, 'n1', manifest)}"
            folder = location("n1", hub_path=path)
            current = entry(manifest, item["model_id"], [home("n0", binding()), folder], specs=[SPEC])
            current["catalog_specs"][0]["snapshot"] = role
            snapshots.append(current)
            proposal = prepare_preview(("n0", "home-view"), ("n1", "adopt"), ("n2", "reuse"))["result"]
            proposal.update(spec_id=SPEC, snapshot_manifest_id=manifest, snapshot=role)
            proposal["actions"][1]["path"] = path
            proposals.append(proposal)
        combined = {"ok": True, "result": {"kind": "pulsar-preparation-set-plan", "eligible": True,
                                            "spec_id": SPEC, "snapshots": proposals}}
        found = cluster([row], files(snapshots))
        plan = mp.compose(found, f"find:{SPEC}", previews={"0": (combined, 0)})
        self.assertEqual(plan["blocked"], [])
        self.assertEqual(mp.plan_choices(plan)[-1][0], "go")
        self.assertIn("org/draft", mp.render(plan, width=120))
        step, = plan["steps"]
        original = proposals[1]["actions"][1]
        for change in ({"action": "copy"}, {"node_id": "n0"}, {"path": proposals[0]["actions"][1]["path"]}):
            proposals[1]["actions"][1] = {**original, **change}
            self.assertEqual(mp.assess(step, combined, names=NAMES)[0], "differs")
        proposals.pop()
        self.assertEqual(mp.assess(step, combined, names=NAMES)[0], "differs")

    def test_shared_original_on_another_recipes_machine_has_a_registration_route(self):
        other = SPEC[:8] + "f" * 56
        original = found_home("n2")
        shared = entry(MODEL, "org/model", [original, lost_copy("n1")], specs=[SPEC, other])
        unrelated = entry(OTHER_FILES, "org/else", [found_home("n0")], specs=[THIRD])
        rows = [recipe(SPEC, nodes=2, home_node=None, snapshot_revision="c" * 40),
                recipe(other, home_node=None, snapshot_revision="c" * 40),
                recipe(THIRD, "org/else", OTHER_FILES, home_node=None, snapshot_revision="c" * 40)]
        observed = cluster(rows, files([shared, unrelated]))
        choices = dict(mp.registration_options(observed))
        self.assertIn(other[:9], choices[other])
        blocked = mp.compose(observed, f"find:{SPEC}")
        self.assertEqual(mp.plan_choices(blocked), [("cancel", "Cancel")])
        self.assertEqual(blocked["steps"], [])
        text = flat(mp.render(blocked, width=160))
        for expected in ("spark-2", "spark-3", original["hub_path"], choices[other], "registered first"):
            self.assertIn(expected, text)
        for absent in ("org/else", "no home on the cluster", "restores or downloads", "Nothing was found"):
            self.assertNotIn(absent, text)
        available = mp.compose(observed, f"find:{other}")
        step, = available["steps"]
        self.assertEqual(step["kind"], "register")
        self.assertEqual(step["facts"]["folders"], [[MODEL, "n2", original["hub_path"]]])

    def test_mixed_originals_explain_registration_and_recovery_for_the_correct_sets(self):
        for shared, absent in (("target", "draft"), ("draft", "target")):
            with self.subTest(shared=shared):
                scanned = cluster(*mixed_originals(shared))
                self.assertEqual([spec for spec, _ in mp.registration_options(scanned)], [SPEC, OTHER])
                plan = mp.compose(scanned, f"find:{SPEC}")
                self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel")])
                self.assertEqual(plan["steps"], [])
                register, = [line for line in plan["cannot"] if "registered first" in line]
                recover, = [line for line in plan["cannot"] if "restores or downloads" in line]
                for message, role in ((register, shared), (recover, absent)):
                    self.assertIn(f"{role} · {scanned.catalog[SPEC]['snapshots'][role]['model_id']}", message)
                    self.assertIn("spark-2", message)
                step, = mp.compose(scanned, f"find:{OTHER}")["steps"]
                self.assertEqual(step["kind"], "register")

    def test_only_a_complete_home_scan_without_originals_suggests_a_restore_or_download(self):
        row = recipe(home_node=None, snapshot_revision="c" * 40)
        for case in ("absent", "known-missing", "unread", "omitted", "partial", "no scope", "issue", "duplicate",
                     "unread folder", "broken", "unread records", "another machine"):
            with self.subTest(case=case):
                nodes = [node("n0", "spark-1"), node("n1", "spark-2"),
                         node("n2", "spark-3", unread=case in ("unread", "unread folder"))]
                folders = [lost_copy("n1")]
                if case == "omitted":
                    nodes.pop()
                elif case == "partial":
                    nodes[-1]["scopes"][0]["status"] = "partial"
                elif case == "no scope":
                    nodes[-1]["scopes"].pop(0)
                elif case == "issue":
                    nodes[-1]["issues"].append("unreadable directory")
                elif case == "duplicate":
                    folders.extend([found_home("n0"), found_home("n2")])
                elif case in ("unread folder", "another machine"):
                    folders.append(found_home("n2"))
                elif case == "broken":
                    folders.append(dict(found_home("n2"), state="incomplete"))
                elif case == "unread records":
                    folders.append(dict(found_home("n2"), bindings_observed=False))
                elif case == "known-missing":
                    folders.append(dict(found_home("n2"), state="missing"))
                source = cluster([dict(row, geometry={"nodes": 2}) if case == "another machine" else row],
                                 files([entry(MODEL, "org/model", folders, specs=[SPEC])], nodes=nodes))
                plan = mp.compose(source, f"find:{SPEC}")
                self.assertFalse(plan["steps"])
                text = " ".join(plan["cannot"])
                if case in ("absent", "known-missing"):
                    self.assertIn("restores or downloads", text)
                else:
                    self.assertIn("File inventory", text)
                    self.assertNotIn("download", text.lower())
                    self.assertNotIn("restore", text.lower())

    def test_registration_checks_unidentified_folders_in_current_home_directories(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        row = recipe(home_node=None, snapshot_revision="c" * 40)
        for case in ("retired", "omitted", "pending home", "pending copy", "second home", "unknown path"):
            with self.subTest(case=case):
                nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3")]
                if case == "omitted":
                    nodes.pop()
                elif case != "retired":
                    directory = "/fixture/views" if case == "pending copy" else "/fixture/homes"
                    if case == "second home":
                        directory = "/fixture/other"
                        nodes[-1]["scopes"].append({"kind": "home", "path": directory, "status": "observed"})
                    item = {"kind": "incomplete"}
                    if case != "unknown path":
                        item["path"] = directory + "/.pending-" + "1" * 32
                    nodes[-1]["unidentified"].append(item)
                nodes.append(dict(node("n9", "retired", unread=True), error=OUTSIDE_MEMBERSHIP))
                snapshot = entry(MODEL, "org/model", [lost_copy("n1")], specs=[SPEC])
                source = cluster([row], files([snapshot], nodes=nodes))
                plan = mp.compose(source, f"find:{SPEC}")
                self.assertFalse(plan["steps"])
                guidance, = [line for line in plan["cannot"] if "serving copy on" in line]
                if case in ("retired", "pending copy"):
                    self.assertIn("restores or downloads", guidance)
                else:
                    self.assertIn("File inventory", guidance)
                    self.assertNotIn("restores or downloads", guidance)

    def test_registration_requires_both_catalog_and_scanned_identity(self):
        folder = found_home("n0")
        collection = files([entry(MODEL, "org/model", [folder], specs=[SPEC, OTHER])])
        for commit in ("c" * 40, "d" * 40):
            found = cluster([recipe(spec, home_node=None, snapshot_revision=commit) for spec in (SPEC, OTHER)],
                            collection)
            self.assertEqual([key for key, _ in mp.registration_options(found)], [SPEC, OTHER])
            plan = mp.compose(found, f"find:{OTHER}")
            self.assertEqual(len(plan["steps"]), 1)
            self.assertEqual(plan["steps"][0]["command"][3], OTHER)
            self.assertEqual(bool(plan["blocked"]), commit != "c" * 40)
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel")])

    def test_registration_never_selects_an_unrelated_model_or_unconfirmed_copy_after_refresh(self):
        row = recipe(snapshot_revision="c" * 40)
        found = cluster([row], files([entry(MODEL, "org/model", [home("n0"), lost_copy("n1")], specs=[SPEC])]))
        plan = mp.compose(found, f"find:{SPEC}")
        folder = lost_copy("n1")
        saved = {**folder, "bindings": [binding()]}
        for location in (folder, {**saved, "hub_path": "/moved"}, {**saved, "state": "unknown"},
                         {**saved, "bindings": [binding(OTHER)]}, saved):
            current = cluster([row], files([entry(OTHER_FILES, "org/model", [home("n1")]),
                                            entry(MODEL, "org/model", [home("n0"), location], specs=[SPEC])]))
            if location == saved:
                self.assertEqual([key for key, _ in mp.registered_models(current, plan)],
                                 [mp.model_key(current.entry(MODEL))])
            else:
                with self.assertRaisesRegex(ValueError, "Refresh model information"):
                    mp.registered_models(current, plan)

    def test_only_this_plan_passes_the_take_over_flag(self):
        # D7: Serve, Get ready and every other menu never pass it.
        allowed = {"models_page.py", "model-library.sh", "model-library-preparation.sh", "help_pages.py",
                   "models-menu.sh"}
        users = sorted(path.name for path in (ROOT / "scripts").iterdir()
                       if path.is_file() and "--adopt-unrecorded" in path.read_text(errors="replace"))
        self.assertEqual([name for name in users if name not in allowed], [])
        commands = [step["command"] for target in ("find",)
                    for step in mp.compose(cluster([recipe()], files([entry(MODEL, "org/model", [
                        home("n0", binding()), lost_copy("n1")], specs=[SPEC])])), target)["steps"]]
        self.assertTrue(all("--adopt-unrecorded" in command for command in commands), commands)


NEW = "n" * 64
NEW_FILE = "/checkout/.pulsar/manifests/new/model@cccccccccccc.json"


def new_model(*locations, archive=None):
    """new/model, downloaded before it has a recipe: a home on spark-2 unless LOCATIONS are given."""
    return entry(NEW, "new/model", list(locations) or [home("n1")], 100 * G, archive=archive)


class CompletedStorage(unittest.TestCase):
    def test_review_move_checks_node_revision_registration_and_manifest(self):
        source = cluster([], files([new_model()]), saved={NEW: NEW_FILE})
        plan = mp.compose(source, f"move-files:{NEW}:n0")
        self.assertEqual(mp.completed_options(source, plan), [])
        moved = new_model(home("n0"))
        fresh = cluster([], files([moved]), saved={NEW: NEW_FILE})
        self.assertEqual(mp.completed_options(fresh, plan), [("info", mp.model_key(moved), "Review new location…")])
        for other in (dict(moved, model_commit="d" * 40), dict(moved, snapshot_manifest_id=MODEL),
                      new_model(home("n0"), home("n1")), new_model(location("n0"))):
            with self.subTest(other=other):
                self.assertEqual(mp.completed_options(cluster([], files([other])), plan), [])

    def test_backup_result_needs_the_reviewed_receipt_and_root(self):
        source = cluster([], files([new_model()]), saved={NEW: NEW_FILE})
        plan = mp.compose(source, f"backup-files:{NEW}")
        plan["steps"][0]["facts"]["archive_root"] = "/fixture/archive"
        receipt = dict(archived(), snapshot_manifest_id=NEW)
        item = new_model(archive=receipt)
        fresh = cluster([], files([item]), saved={NEW: NEW_FILE})
        fresh.archive_root = receipt["root"]
        self.assertEqual(mp.completed_options(fresh, plan), [
            ("check", f"check-files:{NEW}", "Verify backup…"),
            ("manage", mp.model_key(item), "Manage model…")])
        fresh.archive_root = "/fixture/other"
        self.assertEqual(mp.completed_options(fresh, plan), [])
        receipt["root"] = fresh.archive_root
        self.assertEqual(mp.completed_options(fresh, plan), [])

    def test_inspection_distinguishes_same_revision_file_sets_with_shared_prefixes(self):
        other = MODEL[:8] + "2" * 56
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=MODEL)
        row = recipe(snapshots={"target": member, "draft": dict(member, snapshot_manifest_id=other)})
        plan = dict(intent="restore", blocked=[], steps=[
            dict(kind="restore", facts=dict(spec=SPEC, snapshot=role, manifest=manifest,
                                            node="n1", hostname="spark-2"))
            for role, manifest in (("target", MODEL), ("draft", other))])
        target = entry(MODEL, "org/model", [home("n1")], specs=[SPEC])
        draft = entry(other, "org/model", [home("n1")], specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        options = mp.completed_options(cluster([row], files([draft, target])), plan)
        labels = {key: label for action, key, label in options if action == "info"}
        self.assertIn(MODEL[:9], labels[mp.model_key(target)])
        self.assertIn(other[:9], labels[mp.model_key(draft)])
        self.assertEqual(len(set(labels.values())), 2)

    def test_incomplete_rescan_after_restoring_multiple_sets_cannot_start_preparation(self):
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=MODEL)
        row = recipe(snapshots={"target": member, "draft": dict(member, model_id="org/draft",
                                                               snapshot_manifest_id=DRAFT)})
        plan = dict(intent="restore", blocked=[], steps=[
            dict(kind="restore", facts=dict(spec=SPEC, snapshot=role, manifest=manifest,
                                            node="n1", hostname="spark-2"))
            for role, manifest in (("target", MODEL), ("draft", DRAFT))])
        target = entry(MODEL, "org/model", [home("n1")], specs=[SPEC])
        draft = entry(DRAFT, "org/draft", [home("n1")], specs=[SPEC])
        draft["catalog_specs"][0]["snapshot"] = "draft"
        self.assertEqual(mp.completed_options(cluster([row], files([target])), plan), [])
        fresh = cluster([row], files([draft, target]))
        options = mp.completed_options(fresh, plan)
        self.assertEqual([(action, value) for action, value, _ in options],
                         [("ready", SPEC), ("info", mp.model_key(target)), ("info", mp.model_key(draft))])
        self.assertIn("org/draft", options[-1][2])
        draft["catalog_specs"] = []
        self.assertEqual(mp.completed_options(fresh, plan), [])


class LocalModels(unittest.TestCase):
    def test_one_entry_per_manifest_even_when_two_recipes_share_it(self):
        data = ready_model()
        data["catalog_specs"].append({"spec_id": OTHER, "snapshot": "target", "model_id": "org/model"})
        data["locations"][1]["bindings"].append(binding(OTHER))
        rows = [recipe(spec=key, snapshot_revision="c" * 40) for key in (OTHER, SPEC)]
        observed = cluster(rows, files([data]))
        self.assertEqual(len(mp.local_models(observed)), 1)
        key, label = mp.local_models(observed)[0]
        self.assertEqual(key, mp.model_key(data))
        self.assertIn("Original files on spark-1", label)
        self.assertIsNone(FORBIDDEN.search(label))
        self.assertIn("Serving copies on spark-1, spark-2 and spark-3", label)
        targets = mp.local_targets(observed, data)
        for action, options in targets.items():
            self.assertIsNone(FORBIDDEN.search(mp.MODEL_ACTIONS[action]))
            for _, option in options:
                self.assertIsNone(FORBIDDEN.search(option), option)
        self.assertNotIn("move", targets)
        for action in ("serve", "ready", "catalog"):
            self.assertEqual([target for target, _ in targets[action]], [SPEC, OTHER])
        self.assertEqual({target for target, _ in targets["keep"]}, {"keep:" + SPEC, "keep:" + OTHER})
        self.assertEqual({target for target, _ in targets["backup"]}, {"backup:" + SPEC, "backup:" + OTHER})
        self.assertEqual({target for target, _ in targets["free"] if target.startswith("cluster:")},
                         {"cluster:" + SPEC, "cluster:" + OTHER})

    def test_short_manifest_and_recipe_prefixes_expand_when_needed(self):
        from contextlib import redirect_stdout
        from io import StringIO
        left = new_model()
        right = dict(left, snapshot_manifest_id=NEW[:8] + "b" * 56)
        observed = cluster([], files([right, left]))
        rows = mp.local_models(observed)
        self.assertEqual(len({label for _, label in rows}), 2)
        for (key, label), entry_ in zip(rows, (right, left)):
            self.assertEqual(key, mp.model_key(entry_))
            with redirect_stdout(StringIO()) as output:
                mp.local_menu(observed, key, info=False, width=44)
            heading = label.split("\x1f")[0]
            self.assertIn("files " + entry_["snapshot_manifest_id"][:9], heading)
            self.assertIn("title\t" + heading + "\n", output.getvalue())

        ids = [SPEC, SPEC[:8] + "f" * 56]
        data = ready_model()
        data["catalog_specs"].append({"spec_id": ids[1], "snapshot": "target", "model_id": "org/model"})
        observed = cluster([recipe(spec=key, snapshot_revision="c" * 40) for key in ids], files([data]))
        choices = dict(mp.local_targets(observed, data)["catalog"])
        self.assertEqual(set(choices), set(ids))
        for key in ids:
            self.assertIn(key[:9], choices[key])

    def test_revision_model_and_manifest_must_all_match(self):
        data = ready_model()
        for row in (recipe(snapshot_revision="c" * 39 + "e"),
                    recipe(model="other/model", snapshot_revision="c" * 40),
                    recipe(manifest=DRAFT, snapshot_revision="c" * 40)):
            observed = cluster([row], files([data]), saved={MODEL: "other.json"})
            self.assertEqual(list(mp.local_targets(observed, data)), ["info"])
        data["catalog_specs"] = []
        observed = cluster([recipe(snapshot_revision="c" * 40)], files([data]), saved={MODEL: "other.json"})
        self.assertEqual(list(mp.local_targets(observed, data)), ["info"])

    def test_draft_records_select_the_whole_recipe_for_protection(self):
        data = entry(DRAFT, "org/draft", [home("n0", binding())], specs=[SPEC])
        data["catalog_specs"][0]["snapshot"] = "draft"
        row = recipe(snapshots={
            "target": {"snapshot_manifest_id": MODEL, "model_id": "org/model", "model_commit": "d" * 40},
            "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft", "model_commit": "c" * 40}})
        observed = cluster([row], files([data]))
        targets = mp.local_targets(observed, data)
        self.assertEqual(targets["keep"][0][0], "keep:" + SPEC)
        self.assertIn("draft", targets["catalog"][0][1])
        self.assertNotIn("unkeep", targets)

    def test_unregistered_and_unavailable_files_have_no_destructive_choices(self):
        data = new_model(location("n1", "home"))
        observed = cluster([], files([data]), saved={NEW: "new.json"})
        self.assertEqual(list(mp.local_targets(observed, data)), ["info"])
        observed = cluster([recipe(snapshot_revision="c" * 40)], files([ready_model()],
                           nodes=[node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]))
        targets = mp.local_targets(observed, ready_model())
        self.assertTrue({"move", "keep", "unkeep", "free"}.isdisjoint(targets))
        self.assertIn("catalog", targets)

    def test_no_recipe_uses_the_saved_manifest_and_never_selects_a_spec(self):
        data = new_model()
        observed = cluster([], files([data]), saved={NEW: "new.json"})
        targets = mp.local_targets(observed, data)
        self.assertEqual(set(targets), {"info", "move", "backup", "free"})
        self.assertEqual(targets["backup"][0][0], "backup-files:" + NEW)
        self.assertEqual(targets["free"][0][0], "files:" + NEW)
        data["archive"] = archived(manifest=NEW)
        self.assertEqual(mp.local_targets(observed, data)["check"][0][0], "check-files:" + NEW)
        observed.saved.clear()
        self.assertEqual(list(mp.local_targets(observed, data)), ["info"])

    def test_only_the_same_files_can_stay_selected_after_a_new_scan(self):
        data = ready_model()
        observed = cluster([recipe()], files([data]))
        original = mp.model_key(data)
        for key, value in (("snapshot_manifest_id", DRAFT), ("model_commit", "d" * 40), ("model_id", "other/name")):
            self.assertNotEqual(mp.model_key(dict(data, **{key: value})), original)
        observed.snapshots = [new_model()]
        with self.assertRaisesRegex(ValueError, "changed or disappeared"):
            mp.local_menu(observed, original, info=True, width=44)


class FilesWithNoRecipe(unittest.TestCase):
    """A home no recipe in the catalog uses: every choice for it selects it with its saved manifest file."""

    def found(self, *entries, saved=True, **extra):
        return cluster([recipe()], files([ready_model(), *(entries or [new_model()])]),
                       saved={NEW: NEW_FILE} if saved else None, **extra)

    def test_only_valid_manifest_files_saved_in_the_checkout_are_used(self):
        import tempfile
        from release_spec import build_snapshot_manifest  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(mp.saved_manifests(root), {})
            folder = root / ".pulsar" / "manifests" / "new"
            folder.mkdir(parents=True)
            document = build_snapshot_manifest(model_id="new/model", snapshot_revision="c" * 40, files=[
                {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
            (folder / "model@cccccccccccc.json").write_text(json.dumps(document))
            (folder / "broken.json").write_text("{")
            (folder / "other.json").write_text(json.dumps({**document, "total_bytes": document["total_bytes"] + 1}))
            (folder / "notes.txt").write_text(json.dumps(document))
            self.assertEqual(mp.saved_manifests(root),
                             {document["manifest_id"]: str(folder / "model@cccccccccccc.json")})

    def test_free_up_space_offers_its_removal_with_what_getting_it_back_takes(self):
        removable, blocked = mp.free_options(self.found())
        option = next(item for item in removable if item["target"] == f"files:{NEW}")
        self.assertEqual(flat(option["text"]),
                         "Remove new/model @ cccccccc from the cluster: frees 100 GiB. No recipe in this catalog uses "
                         "these files. It deletes its home on spark-2, the copy Pulsar keeps. It has no verified "
                         "archive, so getting it back means downloading it again (100 GiB). Its plan offers to back "
                         "it up first.")
        self.assertFalse([text for text, _ in blocked if "new/model" in text])
        archived_ = mp.free_options(self.found(new_model(archive=archived(manifest=NEW))))[0]
        self.assertIn("Its archive was verified 4 days ago, so it can be restored without the internet.",
                      flat(next(item for item in archived_ if item["target"] == f"files:{NEW}")["text"]))

    def test_without_its_saved_manifest_nothing_is_offered_and_the_page_says_what_is_missing(self):
        removable, blocked = mp.free_options(self.found(saved=False))
        self.assertFalse([item for item in removable if "new/model" in item["label"]])
        self.assertIn("new/model @ cccccccc on spark-2 (100 GiB): no recipe in this catalog uses these files, and "
                      "their manifest, the list of the files and their hashes, is not saved in this checkout, so this "
                      "page does not remove them. Download a model that has no recipe yet… saves it: choose it for "
                      "the same model, commit and node; it keeps the files there and downloads nothing.",
                      [flat(text) for text, _ in blocked])
        choices, lines = mp.backup_options(self.found(saved=False))
        self.assertNotIn(f"backup-files:{NEW}", [target for target, _ in choices])
        self.assertTrue(any(line.startswith("new/model @ cccccccc (no recipe in this catalog uses these files): no "
                                            "archive recorded. This page cannot back it up: their manifest")
                            and line.endswith("it keeps the files there and downloads nothing.")
                            for line in lines), lines)
        archived_ = self.found(new_model(archive=archived(manifest=NEW)), saved=False)
        self.assertEqual(mp.check_options(archived_)[0][-1], ("back", "Back"))
        self.assertNotIn(f"check-files:{NEW}", [target for target, _ in mp.check_options(archived_)[0]])
        self.assertTrue(any("This page cannot check it: their manifest" in line
                            for line in mp.check_options(archived_)[1]))
        with self.assertRaisesRegex(ValueError, "no longer saved in this checkout"):
            mp.compose(self.found(saved=False), f"files:{NEW}")

    def test_its_home_stays_while_something_uses_it_or_it_could_not_be_checked(self):
        outside = binding("f" * 64)
        cases = {
            "copies made for a recipe outside this catalog use these files":
                new_model(home("n1"), location("n2", "prepared", outside)),
            "tool on spark-2 mounts these files": new_model(home("n1", users=[served("n1", managed=False, name="tool")])),
            "the containers on spark-2 could not be checked": new_model(home("n1", container_references=None)),
            "its files on spark-2 were not found": new_model(home("n1", state="missing")),
            "its files on spark-2 could not be checked": new_model(home("n1", state="unknown")),
        }
        for reason, model in cases.items():
            with self.subTest(reason=reason):
                found = self.found(model)
                removable, blocked = mp.free_options(found)
                self.assertFalse([item for item in removable if item["target"].startswith("files:")])
                self.assertTrue(any(flat(text).endswith(f"They stay: {reason}.") for text, _ in blocked), blocked)
                self.assertIn(f"Blocked: Its home cannot go: {reason}.",
                              flat(mp.render(mp.compose(found, f"files:{NEW}"))))
        # A node that did not answer: nothing destructive is offered anywhere, said once.
        unread = cluster([recipe()], files([ready_model(), new_model()],
                                           nodes=[node("n0", "spark-1"), node("n1", "spark-2"),
                                                  node("n2", "spark-3", unread=True)]), saved={NEW: NEW_FILE})
        self.assertEqual(mp.free_options(unread)[0], [])
        self.assertTrue(mp.compose(unread, f"files:{NEW}")["blocked"])

    def test_removing_it_is_one_step_through_its_manifest_and_offers_to_back_it_up_first(self):
        plan = mp.compose(self.found(), f"files:{NEW}")
        self.assertEqual(plan["title"], "Remove new/model @ cccccccc from the cluster")
        self.assertEqual([(step["kind"], step["command"], step["preview"]) for step in plan["steps"]],
                         [("remove", ["./pulsar", "model", "remove", "--manifest", NEW_FILE, "--yes"],
                           ["./pulsar", "model", "remove", "--manifest", NEW_FILE, "--plan", "--json"])])
        self.assertEqual(mp.plan_choices(plan), [("cancel", "Cancel"), ("go", "Go ahead"),
                                                 ("archive-first", "Back it up first, then remove it")])
        text = flat(mp.render(plan))
        self.assertIn("1. Delete the home of new/model @ cccccccc on spark-2 (100 GiB), the copy Pulsar downloaded "
                      "or restored and keeps.", text)
        self.assertIn("It has no verified archive, so getting it back means downloading it again (100 GiB).", text)
        self.assertIn("No archive is deleted, and the saved manifest file stays.", text)
        first = mp.compose(self.found(), f"files:{NEW}", archive_first=True)
        self.assertEqual([step["command"][:5] for step in first["steps"]],
                         [["./pulsar", "model", "archive", "create", "--manifest"],
                          ["./pulsar", "model", "remove", "--manifest", NEW_FILE]])
        self.assertTrue(all(step["preview_now"] for step in first["steps"]))
        self.assertIn("Removal needs verified backups. They stay for offline recovery.", flat(mp.render(first)))
        self.assertEqual(mp.plan_choices(first), [("cancel", "Cancel"), ("go", "Go ahead")])
        # Archived already: no step makes an archive, and none is offered.
        kept = mp.compose(self.found(new_model(archive=archived(manifest=NEW))), f"files:{NEW}", archive_first=True)
        self.assertEqual([step["kind"] for step in kept["steps"]], ["remove"])
        self.assertIn("Its archive stays, verified 4 days ago", flat(mp.render(kept)))
        # Without an archive location the plan says where it is set and offers no backup.
        unset = mp.compose(self.found(archive_location="not-configured"), f"files:{NEW}")
        self.assertEqual(mp.plan_choices(unset), [("cancel", "Cancel"), ("go", "Go ahead")])
        self.assertIn("Backing it up first needs the archive location", flat(mp.render(unset)))

    def test_a_steps_own_preview_must_name_the_same_files_and_the_same_node(self):
        plan = mp.compose(self.found(), f"files:{NEW}", archive_first=True)
        archive, remove = plan["steps"]
        removal = {"kind": "pulsar-home-removal-plan", "snapshot_manifest_id": NEW, "eligible": True,
                   "home": home("n1")}
        self.assertEqual(mp.assess(remove, {"ok": True, "result": removal}), ("same", ""))
        for key in ("path", "hub_path"):
            changed = dict(removal, home=home("n1", **{key: "/fixture/new"}))
            self.assertEqual(mp.assess(remove, {"ok": True, "result": changed})[0], "differs")
        # The file is read again when the step's turn comes: another manifest in it is not what was approved.
        self.assertEqual(mp.assess(remove, {"ok": True, "result": {**removal, "snapshot_manifest_id": "o" * 64}}),
                         ("differs", "its manifest file names other files now than when the plan was made"))
        self.assertEqual(mp.assess(remove, {"ok": True, "result": {**removal, "home": {"node_id": "n2"}}}, 0, NAMES)[0],
                         "differs")
        copy = {"kind": "pulsar-archive-plan", "snapshot_manifest_id": NEW, "home": home("n1"),
                "archive_root": "/fixture/archive"}
        self.assertEqual(mp.assess(archive, {"ok": True, "result": copy}), ("same", ""))
        for key in ("path", "hub_path"):
            changed = dict(copy, home=home("n1", **{key: "/fixture/new"}))
            self.assertEqual(mp.assess(archive, {"ok": True, "result": changed})[0], "differs")
        self.assertEqual(mp.assess(archive, {"ok": True, "result": {**copy, "snapshot_manifest_id": "o" * 64}})[0],
                         "differs")
        self.assertEqual(mp.assess(remove, {"ok": False, "error": {"message": "no home is registered"}}, 2),
                         ("blocked", "no home is registered"))

    def test_back_up_and_check_offer_it_by_its_archive_state(self):
        choices, lines = mp.backup_options(self.found())
        self.assertIn((f"backup-files:{NEW}", "Back up new/model @ cccccccc"), choices)
        self.assertIn("new/model @ cccccccc (no recipe in this catalog uses these files): no archive recorded.", lines)
        plan = mp.compose(self.found(), f"backup-files:{NEW}")
        self.assertEqual([(step["kind"], step["command"]) for step in plan["steps"]],
                         [("archive", ["./pulsar", "model", "archive", "create", "--manifest", NEW_FILE, "--yes"])])
        self.assertIn("1. Copy the files of new/model @ cccccccc from its home on spark-2 into the archive (100 GiB).",
                      flat(mp.render(plan)))
        # Not archived: nothing to check.
        self.assertNotIn(f"check-files:{NEW}", [target for target, _ in mp.check_options(self.found())[0]])
        archived_ = self.found(new_model(archive=archived(manifest=NEW)))
        self.assertNotIn(f"backup-files:{NEW}", [target for target, _ in mp.backup_options(archived_)[0]])
        self.assertIn((f"check-files:{NEW}", "Check the archive of new/model @ cccccccc"), mp.check_options(archived_)[0])
        check = mp.compose(archived_, f"check-files:{NEW}")
        self.assertEqual([(step["kind"], step["command"], step["preview"]) for step in check["steps"]],
                         [("verify", ["./pulsar", "model", "archive", "verify", "--manifest", NEW_FILE], None)])
        self.assertEqual(check["done"], "the archive of new/model @ cccccccc matched its expected file hashes")

    def test_it_moves_off_a_node_past_its_reserve_to_any_node_with_room(self):
        found = self.found(budget_document=budget(short=("n1",)))
        move = next(item for item in mp.free_options(found)[0] if item["target"].startswith("move-files:"))
        self.assertEqual(move["target"], f"move-files:{NEW}:n0")
        self.assertTrue(flat(move["text"]).startswith("Move the files of new/model @ cccccccc from spark-2 to spark-1: "
                                                      "frees 100 GiB on spark-2."))
        plan = mp.compose(found, move["target"])
        command = ["./pulsar", "model", "move", "--manifest", NEW_FILE, "--node", "spark-1"]
        self.assertEqual([(step["kind"], step["command"], step["preview"]) for step in plan["steps"]],
                         [("move", [*command, "--yes"], [*command, "--plan", "--json"])])
        moved = {"kind": "pulsar-home-move-plan", "snapshot_manifest_id": NEW, "source_node": "n1",
                 "destination_node": "n0", "transfer_route": "direct-ssh-roce"}
        self.assertEqual(mp.assess(plan["steps"][0], {"ok": True, "result": moved}), ("same", ""))
        self.assertEqual(mp.assess(plan["steps"][0], {"ok": True, "result": {**moved, "snapshot_manifest_id": "o" * 64}})[0],
                         "differs")
        # No saved manifest: no move is offered. No node short: none either.
        short = self.found(saved=False, budget_document=budget(short=("n1",)))
        self.assertFalse([item for item in mp.free_options(short)[0] if item["target"].startswith("move")])
        self.assertFalse([item for item in mp.free_options(self.found())[0] if item["target"].startswith("move")])
        with self.assertRaisesRegex(ValueError, "cannot be moved there"):
            mp.compose(found, f"move-files:{NEW}:n1")

    def test_its_labels_use_plain_words_and_its_screens_fit_80_60_and_44_columns(self):
        long = entry(NEW, "organization-with-a-long-name/model-family-instruct-fp8", [home("n1")], 100 * G)
        found = cluster([recipe()], files([ready_model(), long]), budget(short=("n1",)), saved={NEW: NEW_FILE})
        labels = [label for _, label in mp.free_choices(found)]
        labels += [label for intent in ("backup", "check") for _, label in mp.intent_choices(found, intent)]
        self.assertTrue(any("model-family-instruct-fp8 @ cccccccc" in label for label in labels))
        for label in labels:
            self.assertIsNone(FORBIDDEN.search(label), label)
        targets = [target for target, _ in mp.free_choices(found) + mp.intent_choices(found, "backup")
                   if "files:" in target]
        self.assertEqual(sorted(target.split(":")[0] for target in targets), ["backup-files", "files", "move-files"])
        for width in (80, 60, 44):
            with self.subTest(width=width):
                texts = [mp.page(found, width=width), mp.free_screen(found, width=width),
                         mp.intent_screen(found, "backup", width=width)]
                texts += [mp.render(mp.compose(found, target), width=width) for target in targets]
                texts.append(mp.render(mp.compose(found, f"files:{NEW}", archive_first=True), width=width))
                for text in texts:
                    self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)


class MoveAModel(unittest.TestCase):
    """Move a model to another node…: Move home at any time, to the node the operator names."""

    def found(self, **extra):
        rows = [recipe(), recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([ready_model(), entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER]),
                          new_model(), entry(LOOSE, "org/forgotten", [home("n2")], 50 * G)])
        return cluster(rows, document, saved={NEW: NEW_FILE}, **extra)

    def test_each_home_is_offered_or_says_why_it_stays(self):
        choices, lines = mp.move_page_options(self.found())
        self.assertEqual(choices, [(f"pick:{OTHER_FILES}", "Move org/other from spark-1"),
                                   (f"pick:{NEW}", "Move new/model @ cccccccc from spark-2"), ("back", "Back")])
        self.assertEqual([flat(line) for line in lines], [
            "org/model (212 GiB) stays on spark-1: its copies on spark-1, spark-2 and spark-3 depend on it, and a "
            "move never removes them. Free up space… removes them first.",
            "org/other: 60.0 GiB on spark-1.",
            "new/model @ cccccccc: 100 GiB on spark-2.",
            "org/forgotten @ cccccccc (50.0 GiB) stays on spark-3: no recipe in this catalog uses these files, and "
            "their manifest, the list of the files and their hashes, is not saved in this checkout. Download a "
            "model that has no recipe yet… saves it: choose it for the same model, commit and node; it keeps the "
            "files there and downloads nothing."])
        text = flat(mp.intent_screen(self.found(), "move", width=100))
        self.assertTrue(text.startswith("Move a model to another node Pulsar copies a model's home, the copy it "
                                        "keeps, to the node you choose, checks every file there, then deletes it on "
                                        "the old node."), text)
        for _, label in choices:
            self.assertIsNone(FORBIDDEN.search(label), label)

    def test_a_home_in_use_or_not_checked_stays(self):
        cases = {"tool mounts these files": home("n1", users=[served("n1", managed=False, name="tool")]),
                 "the containers there could not be checked": home("n1", container_references=None),
                 "its files there were not found": home("n1", state="missing"),
                 "its files there could not be checked": home("n1", state="unknown")}
        for reason, location_ in cases.items():
            with self.subTest(reason=reason):
                found = cluster([recipe()], files([new_model(location_)]), saved={NEW: NEW_FILE})
                choices, lines = mp.move_page_options(found)
                self.assertEqual(choices, [("back", "Back")])
                self.assertEqual(flat(lines[0]), f"new/model @ cccccccc (100 GiB) stays on spark-2: {reason}.")

    def test_a_home_with_an_unfinished_copy_stays_here_and_in_free_up_space(self):
        stage = {"path": "/fixture/views/.pending-x", "kind": "incomplete", "reason": "incomplete staging",
                 "preparation_spec_id": OTHER, "container_references": []}
        rows = [recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER])],
                         nodes=[node("n0", "spark-1"), node("n1", "spark-2", unfinished=[stage]), node("n2", "spark-3")])
        choices, lines = mp.move_page_options(cluster(rows, document))
        self.assertEqual(choices, [("back", "Back")])
        self.assertEqual(flat(lines[0]), "org/other (60.0 GiB) stays on spark-1: an unfinished copy on spark-2 depends "
                                         "on it, and a move never removes it. Free up space… clears it first.")
        # Free up space… offers no move for it either, though its node is past its reserve.
        short = cluster(rows, document, budget(short=("n0",)))
        self.assertFalse([item for item in mp.free_options(short)[0] if item["target"].startswith("move")])

    def test_a_node_only_saved_records_name_is_never_a_destination(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP  # noqa: PLC0415
        gone = {**node("n9", "retired", unread=True), "error": OUTSIDE_MEMBERSHIP}
        document = files([new_model()], nodes=[node("n0", "spark-1"), node("n1", "spark-2"), gone])
        found = cluster([recipe()], document, saved={NEW: NEW_FILE})
        self.assertEqual(found.unread, [])
        self.assertEqual([target for target, _ in mp.move_destinations(found, NEW)], [f"move-files:{NEW}:n0"])
        # With no other node left, the home is said to stay instead of offering a node that cannot take it.
        alone = cluster([recipe()], files([new_model()], nodes=[node("n1", "spark-2"), gone]), saved={NEW: NEW_FILE})
        self.assertEqual(mp.move_page_options(alone)[0], [("back", "Back")])

    def test_a_node_that_did_not_answer_offers_no_move(self):
        document = files([new_model()], nodes=[node("n0", "spark-1"), node("n1", "spark-2"),
                                               node("n2", "spark-3", unread=True)])
        choices, lines = mp.move_page_options(cluster([recipe()], document, saved={NEW: NEW_FILE}))
        self.assertEqual(choices, [("back", "Back")])
        self.assertIn("spark-3 could not be checked, and a move needs every node to answer, so nothing is offered.",
                      flat(lines[0]))

    def test_the_nodes_offered_can_take_the_home_and_never_include_its_own(self):
        found = self.found()
        # Files no recipe uses: any other node with room. The label says the room after the reserve.
        self.assertEqual(mp.move_destinations(found, NEW),
                         [(f"move-files:{NEW}:n0", "spark-1 (1.80 TiB free after its reserve)"),
                          (f"move-files:{NEW}:n2", "spark-3 (1.80 TiB free after its reserve)")])
        self.assertEqual([target for target, _ in mp.move_destinations(found, OTHER_FILES)],
                         [f"move:{OTHER_FILES}:n1", f"move:{OTHER_FILES}:n2"])
        # A node whose homes folder is known to lack the room is not offered; one not observed is.
        small = [node("n0", "spark-1", free=250 * G), node("n1", "spark-2"), node("n2", "spark-3")]
        tight = cluster([recipe()], files([new_model()], nodes=small), saved={NEW: NEW_FILE})
        self.assertEqual([target for target, _ in mp.move_destinations(tight, NEW)], [f"move-files:{NEW}:n2"])
        unseen = mp.Cluster([recipe()], files([new_model()]), None, names=NAMES, saved={NEW: NEW_FILE}, now=NOW)
        self.assertEqual(mp.move_destinations(unseen, NEW)[0], (f"move-files:{NEW}:n0", "spark-1 (room not observed)"))
        # No node can take it: the page says so instead of offering a choice with no answer.
        full = [node("n0", "spark-1", free=250 * G), node("n1", "spark-2"), node("n2", "spark-3", free=250 * G)]
        none = cluster([recipe()], files([new_model()], nodes=full), saved={NEW: NEW_FILE})
        self.assertEqual(mp.move_page_options(none)[0], [("back", "Back")])
        self.assertIn("no other node can take it", mp.move_page_options(none)[1][0])
        self.assertEqual(mp.move_destinations(found, "x" * 64), [])

    def test_the_selected_file_set_moves_through_its_named_role(self):
        first = recipe(nodes=1, snapshots={"target": {"snapshot_manifest_id": MODEL, "model_id": "org/model"},
                                          "draft": {"snapshot_manifest_id": DRAFT, "model_id": "org/draft"}})
        second = recipe(OTHER, "org/draft", DRAFT, nodes=1)
        item = entry(DRAFT, "org/draft", [home("n0")], 4 * G, specs=[SPEC, OTHER])
        item["catalog_specs"][0]["snapshot"] = "draft"
        found = cluster([first, second], files([item]))
        options = mp.move_recipes(found, f"move:{DRAFT}:n2")
        key = next(target for target, label in options if " · draft" in label)
        plan = mp.compose(found, key)
        self.assertEqual(plan["steps"][0]["command"], ["./pulsar", "model", "move", SPEC, "--snapshot",
                                                       "draft", "--node", "spark-3", "--yes"])
        self.assertIn("draft · org/draft", mp.render(plan))
        item["catalog_specs"][0]["snapshot"] = "target"
        with self.assertRaisesRegex(ValueError, "cannot be moved"):
            mp.compose(found, key)

    def test_a_shared_move_requires_the_same_selected_recipe_after_reordering(self):
        rows = [recipe(OTHER, nodes=1), recipe(nodes=1)]
        target = f"move:{MODEL}:n1"
        chosen = None
        for order in ([SPEC, OTHER], [OTHER, SPEC]):
            found = cluster(rows, files([entry(MODEL, "org/model", [home("n0")], specs=order)]))
            with self.assertRaisesRegex(ValueError, "select a recipe"):
                mp.compose(found, target)
            options = mp.move_recipes(found, target)
            self.assertEqual(len(options), 2)
            selected = next(key for key, name in options if OTHER[:12] in name)
            self.assertEqual(selected, chosen or selected)
            chosen = selected
            plan = mp.compose(found, chosen)
            self.assertEqual(plan["steps"][0]["command"][3], OTHER)
            self.assertEqual(plan["steps"][0]["facts"]["manifest"], MODEL)
            for text in (mp.decision(plan), mp.render(plan)):
                self.assertIn(f"also used by [{SPEC[:12]}]", flat(text))
        lost = cluster(rows, files([entry(MODEL, "org/model", [home("n0")], specs=[SPEC])]))
        with self.assertRaisesRegex(ValueError, "cannot be moved"):
            mp.compose(lost, chosen)

    def test_move_checks_the_selected_manifest_and_explains_destination_reuse(self):
        target = f"move:{OTHER_FILES}:n2"
        found = self.found()
        step = mp.compose(found, target)["steps"][0]
        preview = {"kind": "pulsar-home-move-plan", "source_node": "n0", "destination_node": "n2",
                   "snapshot_manifest_id": OTHER_FILES, "transfer_route": "direct-ssh-roce"}
        for changed in ({"snapshot_manifest_id": MODEL}, {"snapshot_manifest_id": None},
                        {"destination_present": "unknown"}, {"transfer_route": None}):
            self.assertNotEqual(mp.assess(step, {"ok": True, "result": {**preview, **changed}})[0], "same")
        preview["destination_present"] = True
        plan = mp.compose(found, target, previews={"0": ({"ok": True, "result": preview}, 0)})
        for view in (mp.render(plan), mp.decision(plan)):
            self.assertIn("Verify and reuse", flat(view))
            self.assertIn("No copy is made", flat(view))
            self.assertIn("spark-3 · 1.80 TiB free after reserve", flat(view))
            self.assertNotIn("Pulsar copies", flat(view))
            self.assertNotIn("the copy on", flat(view))
        self.assertIn("Keep the originals on spark-1 until Pulsar verifies the existing files on spark-3.",
                      flat(mp.render(plan)))

    def test_a_short_move_review_still_names_the_other_recipe_and_retirement_condition(self):
        found = cluster([recipe(OTHER, nodes=1), recipe(nodes=1)],
                        files([entry(MODEL, "org/model", [home("n0")], specs=[SPEC, OTHER])]))
        chosen = mp.move_recipes(found, f"move:{MODEL}:n2")[1][0]
        for reuse in (False, True):
            document = {"kind": "pulsar-home-move-plan", "source_node": "n0", "destination_node": "n2",
                        "snapshot_manifest_id": MODEL, "transfer_route": "direct-ssh-roce"}
            if reuse:
                document["destination_present"] = True
            plan = mp.compose(found, chosen, previews={"0": ({"ok": True, "result": document}, 0)})
            brief = mp.decision(plan, width=80)
            self.assertLessEqual(len(brief.splitlines()), 7)
            for word in ("spark-1", "spark-3", "212 GiB", "free after reserve", SPEC[:12], OTHER[:12],
                         "only after verification" if reuse else "verifies them, then deletes them"):
                self.assertIn(word, flat(brief))
            full = flat(mp.render(plan))
            self.assertIn("If interrupted, check both machines", full)
            self.assertEqual("the copy on spark-3 verifies" in full, not reuse)
            self.assertEqual("verifies the existing files on spark-3" in full, reuse)

    def test_a_target_is_the_plan_free_up_space_makes_for_the_same_move(self):
        found = self.found()
        plan = mp.compose(found, f"move:{OTHER_FILES}:n2")
        self.assertEqual(plan["steps"][0]["command"], ["./pulsar", "model", "move", OTHER, "--node", "spark-3", "--yes"])
        plan = mp.compose(found, f"move-files:{NEW}:n0")
        self.assertEqual(plan["steps"][0]["command"],
                         ["./pulsar", "model", "move", "--manifest", NEW_FILE, "--node", "spark-1", "--yes"])
        self.assertIn("Nothing is lost: the files on spark-2 are deleted only after the copy on spark-1 verifies.",
                      flat(mp.render(plan)))

    def test_a_second_set_of_files_a_recipe_loads_is_named_by_its_own_model(self):
        rows = [recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER]),
                          entry(DRAFT, "org/draft", [home("n1")], 4 * G, specs=[OTHER])])
        choices, lines = mp.move_page_options(cluster(rows, document))
        self.assertEqual([label for _, label in choices],
                         ["Move org/other from spark-1", "Move org/draft, which org/other also loads from spark-2",
                          "Back"])
        self.assertEqual(len(set(lines)), 2)

    def test_an_unfinished_copy_of_one_set_of_files_does_not_hold_the_recipes_other_set(self):
        # Move home refuses only for the files the unfinished copy is of.
        stage = {"path": "/fixture/views/.pending-x", "kind": "incomplete", "reason": "incomplete staging",
                 "preparation_spec_id": OTHER, "preparation_snapshot_manifest_id": DRAFT, "container_references": []}
        rows = [recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1)]
        document = files([entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER]),
                          entry(DRAFT, "org/draft", [home("n1")], 4 * G, specs=[OTHER])],
                         nodes=[node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unfinished=[stage])])
        choices, lines = mp.move_page_options(cluster(rows, document))
        self.assertEqual([label for _, label in choices], ["Move org/other from spark-1", "Back"])
        self.assertIn("an unfinished copy on spark-3 depends on it", flat(lines[-1]))
        short = cluster(rows, document, budget(short=("n0",)))
        self.assertEqual([item["target"][:len(f"move:{OTHER_FILES}")] for item in mp.free_options(short)[0]
                          if item["target"].startswith("move")], [f"move:{OTHER_FILES}"])

    def test_its_screen_fits_80_60_and_44_columns(self):
        for width in (80, 60, 44):
            text = mp.intent_screen(self.found(), "move", width=width)
            self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)


class Widths(unittest.TestCase):
    def test_archive_status_uses_the_menu_width_when_output_is_captured(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        import tempfile
        from unittest.mock import patch
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        location = root / ("storage-" * 8 + "archive")
        location.mkdir()
        setting = {"PULSAR_COLD_ROOT": str(location), "COLUMNS": "120", "NO_COLOR": "1"}
        with patch.dict(os.environ, setting), redirect_stdout(StringIO()) as output:
            rc = mp.main(["archive-status", "--repo-root", str(root), "--width", "32"])
        self.assertEqual(rc, 0)
        text = output.getvalue()
        self.assertIn(str(location), "".join(text.split()))
        self.assertIn("process environment overrides", flat(text))
        self.assertTrue(all(len(line) <= 32 for line in text.splitlines()), text)

    def test_every_screen_fits_80_60_and_44_columns(self):
        rows = [recipe(archive=archived()), recipe(OTHER, "organization-with-a-long-name/model-family-instruct-fp8",
                                                   OTHER_FILES, home_node="n0", nodes=1)]
        document = files([ready_model(), entry(OTHER_FILES, "organization-with-a-long-name/model-family-instruct-fp8",
                                               [home("n0")], 60 * G, specs=[OTHER])])
        found = cluster(rows, document, budget(short=("n0",)))
        screens = [mp.page, mp.free_screen]
        for width in (80, 60, 44):
            with self.subTest(width=width):
                texts = [screen(found, width=width) for screen in screens]
                texts += [mp.intent_screen(found, intent, width=width) for intent in ("keep", "backup", "check")]
                texts += [mp.render(mp.compose(found, target), width=width)
                          for target, _ in mp.free_choices(found) if target != "back"]
                for text in texts:
                    self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)

    def test_the_look_for_files_plan_fits_80_60_and_44_columns(self):
        long = "organization-with-a-long-name/model-family-instruct-fp8"
        rows = [recipe(home_node=None), recipe(OTHER, long, OTHER_FILES, home_node=None)]
        document = files([entry(MODEL, "org/model", [found_home("n0"), lost_copy("n1"), lost_copy("n2")],
                                specs=[SPEC]),
                          entry(OTHER_FILES, long, [lost_copy("n1", OTHER)], 60 * G, specs=[OTHER]),
                          entry(LOOSE, "org/forgotten", [found_home("n2")], 50 * G)])
        plan = mp.compose(cluster(rows, document), "find")
        self.assertEqual([step["kind"] for step in plan["steps"]], ["register", "adopt"])
        for width in (80, 60, 44):
            with self.subTest(width=width):
                for text in (mp.render(plan, width=width), mp.page(cluster(rows, document), width=width)):
                    self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)


if __name__ == "__main__":
    unittest.main()
