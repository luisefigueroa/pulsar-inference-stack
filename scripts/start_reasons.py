#!/usr/bin/env python3
"""Why will a model not start?: Start's own checks, without starting, in plain words.

    python3 -m scripts.start_reasons screen --document FILE --rc N --spec-id SPEC [--width N] < CATALOG_JSON
    python3 -m scripts.start_reasons choices --document FILE --rc N --spec-id SPEC

Read the checks and blockers from Start. Use the result of a dry run or
the records from a failed launch. Each recommendation uses a known menu
action. Never run the command text in a blocker record. Both the report
and the menu use the same action names. Check again and Back come last.
Nothing here contacts a machine.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.spec_selector import human_reference  # noqa: E402
from scripts.terminal_format import PAGER_MIN_WIDTH, TerminalWriter, terminal_width  # noqa: E402

# Start's checks by what they look at, in its order (scripts/start_checks.py CHECK_IDS).
CHECKS = {"spec-review": "recipe review", "recipe": "recipe", "topology": "nodes", "fabric": "links between nodes",
          "image": "serving image", "service": "existing service", "model-files": "model files",
          "memory": "free memory", "port": "port", "preflight": "multi-node preflight", "plan": "launch plan"}
HOME_CHECKS = {**CHECKS, "topology": "machines", "fabric": "links between machines",
               "preflight": "multi-machine preflight"}
MARKS = {"pass": "✓", "fail": "✗", "info": "•", "not_run": "–"}

# The words this screen prints about a check or the whole answer. Each has a
# row under Catalog labels in docs/OPERATIONS.md (Why: …); tests/test_help.py checks it.
STATUS_WORDS = {
    "not-run": "not run: an earlier blocker ended the checks",
    "passed": "Nothing blocks it",
    "could-not-run": "Start's checks could not run",
}

# Each blocker in plain words, and the intent that resolves it.
REASONS = {
    "model_files_not_ready": ("The model files are not on every serving node yet.", "serve"),
    "image_missing": ("The serving image is missing on a serving node.", "serve"),
    "port_in_use": ("Its port is already in use on a serving node.", "serve"),
    "memory_insufficient": ("There is not enough free memory on a serving node for it.", "services"),
    "memory_warning": ("Free memory is below the recommended headroom.", "services"),
    "service_exists": ("A service of this recipe already exists.", "services"),
    "topology_incomplete": ("The cluster has fewer nodes than this recipe needs.", "cluster"),
    "fabric_incomplete": ("The links between the nodes do not meet this recipe's needs.", "cluster"),
    "node_unreachable": ("A serving node did not answer over SSH.", "cluster"),
    "port_check_failed": ("The port check could not finish on a serving node, so whether its port is free is "
                          "not known.", "cluster"),
    "docker_unavailable": ("Docker is unavailable on a serving node, or could not confirm the serving image.",
                           "diagnostics"),
    "image_check_failed": ("The serving image check could not finish.", "diagnostics"),
    "model_files_check_failed": ("The model files check could not finish.", "diagnostics"),
    "memory_check_failed": ("The memory check could not finish.", "diagnostics"),
    "preflight_failed": ("The multi-node preflight failed.", "diagnostics"),
    "guard_unsupported": ("This recipe needs a serving guard, which ordinary Start cannot enforce.", None),
    "historical_spec": ("This is a historical recipe that this Stack reads but cannot start.", None),
}
# Home has dedicated routes to the relevant checks and preparation review.
# Standalone callers keep their existing actions.
LAUNCH_FAILURES = {
    "container_start_failed": "The service container could not start.",
    "start_incomplete": "Start ended before it confirmed the service.",
    "health_probe_failed": "The health check could not finish.",
    "health_timeout": "The service did not become healthy in time.",
    "smoke_test_failed": "The first test request failed.",
    "container_exited": "A service container exited before it became healthy.",
    "start_interrupted": "Start was interrupted.",
    "service_stopped": "The service was removed before it became healthy.",
}
HOME_REASONS = {
    "service_recorded_elsewhere": ("A service record conflicts with this placement.", "inspect"),
    "start_in_progress": ("Another Start is in progress. Wait for it to finish.", "inspect"),
}
HOME_ACTIONS = {
    "port_in_use": "inventory",
    "service_exists": "inspect",
    "model_files_not_ready": "prepare",
    "image_missing": "prepare",
    "memory_check_failed": "verbose",
    "image_check_failed": "verbose",
    "model_files_check_failed": "verbose",
    "preflight_failed": "verbose",
    "topology_incomplete": "machines",
    "fabric_incomplete": "network",
    "port_check_failed": "network",
    "node_unreachable": "ssh",
}
# Change only built-in wording. Keep machine names, file paths and messages from Start intact.
HOME_REASONS.update({code: (reason.replace("node", "machine"), HOME_ACTIONS.get(code, action))
                     for code, (reason, action) in REASONS.items()})
ALSO_OFFER = {
    "ssh": ("network", "enroll", "health"),
    "verbose": ("diagnostics",),
    "inspect": ("services", "inventory"),
    "logs": ("inspect", "services", "inventory"),
}

# Each fix: its choice and what it does, said where the blocker is.
FIXES = {
    "serve": ("Serve a model…", "plans the files, the copies and the serving image it needs, and a Stop of a "
                                "Pulsar service in its way"),
    "services": ("Running services…", "shows what runs on the nodes, with Stop"),
    "inspect": ("Inspect this service", "checks the service recorded for this recipe"),
    "logs": ("View logs", "reads only the containers observed after this attempt"),
    "inventory": ("Detailed inventory…", "shows services and other processes on the machines"),
    "cluster": ("Check the cluster now", "finds which node or link, with its fix"),
    "health": ("Check cluster health", "checks the saved machines and their connections"),
    "machines": ("Manage machines…", "lets you review the machines in this cluster"),
    "network": ("Check machines and network", "checks the saved machines and their links"),
    "ssh": ("Check SSH identities", "compares the recorded identities with the machines that answer"),
    "enroll": ("Record SSH identities…", "asks you to verify each identity before saving"),
    "review": ("Review serving plan…", "returns to the plan for these machines"),
    "prepare": ("Prepare without starting…", "reviews the files and image without a Stop or Start"),
    "diagnostics": ("Run diagnostics", "checks Docker, the GPUs and every node's prerequisites"),
    "verbose": ("Repeat startup checks with full diagnostics", "shows more detail without starting a service"),
}
HOME_FIXES = {
    **FIXES,
    "services": (FIXES["services"][0], "shows running services and lets you choose one to stop"),
    "diagnostics": (FIXES["diagnostics"][0], "checks Docker, GPUs and prerequisites on each machine"),
}
NO_FIX = "No menu choice resolves it: this Stack cannot start this recipe."
# A cabling refusal: the launch check found two chosen nodes of a ring that
# share no link, and Start recorded it with no command, since none changes
# the cabling. Its detail is the check's own sentence.
RING_NO_FIX = "No menu choice resolves it on this cluster."


def clean(value: Any) -> str:
    return " ".join(str(value).split())


def read(document: Any, rc: int) -> tuple[list[dict], list[dict], str | None]:
    """(checks, blocker records, why the checks could not run) from the dry run's document."""
    if not isinstance(document, dict):
        return [], [], f"its answer was not readable (exit {rc})"
    if "result" in document and "error" in document:
        return [], [], "the dry run reported both a result and an error"
    if document.get("ok") is True and isinstance(document.get("result"), dict):
        from scripts.start_checks import complete_dry_run
        result = document["result"]
        if (type(document.get("schema_version")) is not int or document["schema_version"] != 1
                or rc != 0 or not complete_dry_run(result)):
            return [], [], "the dry run did not confirm every required check"
        return result["checks"], [], None
    error = document.get("error") if isinstance(document.get("error"), dict) else {}
    details, results = error.get("details"), error.get("checks")
    records = [record for record in (details if isinstance(details, list) else [])
               if isinstance(record, dict) and isinstance(record.get("blocker"), str) and record["blocker"]]
    checks = [check for check in (results if isinstance(results, list) else []) if isinstance(check, dict)]
    if not records:
        return checks, [], clean(error.get("message") or f"exit {rc}")
    return checks, records, None


KEEP = "\u00a0"  # a no-break space keeps one check's mark and words together


def compact(lines: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The passed checks on one line and the checks not run on one line, so the
    screen fits a terminal with its choices; failures and notes keep a line each."""
    passed = [text for mark, text in lines if mark == MARKS["pass"]]
    skipped = [text.split(":", 1)[0] for mark, text in lines if mark == MARKS["not_run"]]
    found = []
    if passed:
        found.append(("", "  ".join(f"{MARKS['pass']}{KEEP}{text.replace(' ', KEEP)}" for text in passed)))
    found += [(mark, text) for mark, text in lines if mark not in (MARKS["pass"], MARKS["not_run"])]
    if skipped:
        found.append((MARKS["not_run"], f"{', '.join(skipped)}: {STATUS_WORDS['not-run']}"))
    return found


def check_lines(checks: list[dict], *, home: bool = False) -> list[tuple[str, str]]:
    """(mark, text) per check, its worst outcome across nodes, in Start's order."""
    severity = {"not_run": 0, "pass": 1, "info": 2, "fail": 3}
    worst: dict[str, dict] = {}
    for check in checks:
        name = check.get("id")
        outcome = check.get("outcome")
        if not isinstance(name, str) or not isinstance(outcome, str) or outcome not in severity:
            continue
        if name not in worst or severity[outcome] > severity[worst[name]["outcome"]]:
            worst[name] = check
    lines = []
    labels = HOME_CHECKS if home else CHECKS
    for name, check in worst.items():
        words = labels.get(name, clean(name))
        outcome = check["outcome"]
        if outcome == "pass":
            lines.append((MARKS[outcome], words))
        elif outcome == "not_run":
            lines.append((MARKS[outcome], f"{words}: {STATUS_WORDS['not-run']}"))
        else:
            message = clean(check.get("message") or "")
            lines.append((MARKS[outcome], f"{words}: {message}" if message else words))
    return lines


def blockers(records: list[dict], *, home: bool = False, from_plan: bool = False,
             logs: bool = False) -> list[tuple[str, str | None]]:
    """(sentence, fix action) per distinct blocker, in Start's order."""
    found, seen = [], set()
    for record in records:
        code = record.get("blocker")
        reason, action = REASONS.get(code, (f"Start reported: {clean(record.get('message') or code)}.",
                                            "diagnostics"))
        if home:
            if code in LAUNCH_FAILURES:
                reason = LAUNCH_FAILURES[code]
                if record.get("cleanup") == "removed" or code == "service_stopped":
                    if code != "service_stopped":
                        reason += " Start confirmed removal."
                    action = "diagnostics"
                else:
                    action = "logs" if logs else "inspect"
                    if record.get("cleanup") == "unconfirmed":
                        reason += " Removal could not be confirmed."
            elif code in HOME_REASONS:
                reason, action = HOME_REASONS[code]
            else:
                action = "verbose"
        if from_plan and action == "serve":
            action = "review"
        where = clean(record.get("node") or "")
        detail = clean(record.get("detail") or "")
        if code == "fabric_incomplete" and record.get("fix") is None and record.get("note"):
            # Start's record holds the check's sentence in brackets after its summary.
            message = clean(record.get("message") or "")
            sentence = detail or (message.split(" (", 1)[1].rstrip(")") if " (" in message else message)
            # It starts with a hostname, which keeps its own case.
            reason, action, detail = sentence + ".", "ring", ""
        extra = "; ".join(part for part in (f"on {where}" if where else "", detail) if part)
        sentence = reason[:-1] + f" ({extra})." if extra else reason
        if (sentence, action) in seen:
            continue
        seen.add((sentence, action))
        found.append((sentence, action))
    return found


def preparation_advice(records: list[dict], row: dict | None) -> list[str]:
    """Use saved locations to explain what the preparation planner will check."""
    from scripts.serve_plan import without_home

    codes = {item["blocker"] for item in records}
    steps = []
    if "model_files_not_ready" in codes:
        if row is None:
            steps.append("Check the original files and the serving copies.")
        elif without_home(row):
            steps.append("Some original files have no recorded location. Check for existing files, "
                         "a verified backup to restore or a download.")
        else:
            steps.append("Check the recorded originals and prepare the missing serving copies.")
    if "image_missing" in codes:
        steps.append("Review the source and machines before staging the serving image.")
    return steps


def screen(document: Any, rc: int, title: str, *, width: int | None = None, previous: bool = False,
           machines: str = "", attempt: bool = False, home: bool = False, from_plan: bool = False,
           recipe: dict | None = None, logs: bool = False) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output, minimum=PAGER_MIN_WIDTH)
    out.emit(title, role="heading")
    if machines:
        out.field("Machines", clean(machines), label_width=10)
    if attempt:
        out.emit("Recorded during the last Start attempt. **Check again** runs checks without starting.", markup=True)
    elif previous:
        out.emit("Previous result. Choose **Check again** to see what changed.", markup=True)
    checks, records, failure = read(document, rc)
    if failure is not None and not checks:
        label, effect = FIXES["verbose" if home else "diagnostics"]
        out.emit(f"{STATUS_WORDS['could-not-run']}: {failure}. **{label}** {effect}.",
                 "✗ ", "  ", prefix_role="fail", markup=True)
        return output.getvalue()
    out.emit("Previous Start checks:" if previous else "Start's checks, run just now without starting:")
    for mark, text in compact(check_lines(checks, home=home)):
        if not mark:
            out.emit(text, "  ", "  ")
            continue
        out.emit(text, f"  {mark} ", "    ", prefix_role="fail" if mark == "✗" else None)
    out.blank()
    if failure is not None:
        out.emit(f"{STATUS_WORDS['could-not-run']} to the end: {failure}.", "✗ ", "  ", prefix_role="fail")
    elif not records:
        label, effect = FIXES["review" if from_plan else "serve"]
        guidance = f"**{label}** {effect}." if from_plan else "**Serve a model…** starts it, after its plan."
        out.emit(f"{STATUS_WORDS['passed']}: every check passed. {guidance}", "✓ ", "  ", markup=True)
    else:
        fixes = HOME_FIXES if home else FIXES
        for sentence, action in blockers(records, home=home, from_plan=from_plan, logs=logs):
            fix = (RING_NO_FIX if action == "ring" else
                   f"Fix: **{fixes[action][0]}** {fixes[action][1]}." if action else NO_FIX)
            out.emit(f"{sentence} {fix}", "Blocked: ", "  ", prefix_role="fail", markup=True)
        if home:
            if any(item["blocker"] == "port_in_use" for item in records):
                label = FIXES["review" if from_plan else "serve"][0]
                out.emit(f"**{label}** reviews any service that would need to stop.", "  ", "  ", markup=True)
            for step in preparation_advice(records, recipe):
                out.emit(step, "  ", "  ")
    return output.getvalue().replace(KEEP, " ")


def choices(document: Any, rc: int, *, home: bool = False, from_plan: bool = False,
            logs: bool = False) -> list[tuple[str, str]]:
    _, records, failure = read(document, rc)
    found: list[tuple[str, str]] = []
    actions = []
    for _, action in blockers(records, home=home, from_plan=from_plan, logs=logs):
        if action in FIXES:
            actions.append(action)
            actions.extend(ALSO_OFFER.get(action, ()))
            if action in ("prepare", "inventory"):
                actions.append("review" if from_plan else "serve")
    if failure is not None:
        if home:
            actions.append("verbose")
        actions.append("diagnostics")
    elif not records:
        actions.append("review" if from_plan else "serve")
    for action in dict.fromkeys(actions):
        found.append((action, FIXES[action][0]))
    return found + [("again", "Check again"), ("back", "Back")]


def permits_logs(records: list[dict], service: str) -> bool:
    """A failure can lack a service ID. A conflicting ID or confirmed cleanup rules out the shortcut."""
    return (any(item.get("stage") == "launch" for item in records)
            and all(item.get("service_id") in (None, service) and item.get("cleanup") != "removed"
                    and item["blocker"] != "service_stopped" for item in records))


def failed_logs(recovery: str, launch: str, containers: str) -> dict | None:
    """Only the observed containers of this Start can supply the shortcut."""
    from model_library.state import checked_id
    from scripts.container_runtime import validate_plan

    try:
        evidence = json.loads(Path(recovery).read_text())["logs"]
        plan = validate_plan(json.loads(Path(launch).read_text()))
        if (plan["lifecycle_action"] != "start" or not plan["matches_selected_spec"]
                or plan["plan_id"] != evidence["plan_id"] or not evidence["containers"]):
            return None
        # A second Start can use the same plan. Only offer the original
        # containers that remain on their recorded machines after cleanup.
        ids = [checked_id(item) for item in Path(containers).read_text().splitlines()]
        if len(ids) != len(plan["ranks"]) or len(set(ids)) != len(ids):
            return None
        roles = ["single"] if len(ids) == 1 else [str(i) for i in range(len(ids))]
        original = dict(zip(roles, ids))
        observed = evidence["containers"]
        if any(role not in original or original[role] != item for role, item in observed.items()):
            return None
        return {"spec": plan["selected_spec_id"], "service": plan["service_id"],
                "ids": [original[role] for role in roles if role in observed]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def failed_start(checks: str, blockers: str) -> dict:
    """Use records from this attempt only, including any checks Start could not reach."""
    from scripts.start_blockers import read as read_blockers
    from scripts.start_checks import read as read_checks

    try:
        results = read_checks(checks)
        reasons = read_blockers(blockers)
    except (ValueError, OSError, KeyError, TypeError):
        results, reasons = [], []
    return {"ok": False, "error": {"checks": results, "details": reasons,
                                   "message": "Start did not finish and recorded no specific blocker"}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("screen", "choices"):
        command = sub.add_parser(name)
        command.add_argument("--document", required=True)
        command.add_argument("--rc", type=int, default=0)
        command.add_argument("--width", type=int)
        command.add_argument("--spec-id", required=True)
        command.add_argument("--service")
        command.add_argument("--machines", default="")
        command.add_argument("--with-selection", action="store_true")
        command.add_argument("--from-plan", action="store_true")
        command.add_argument("--attempt", action="store_true")
    failed = sub.add_parser("failed")
    failed.add_argument("--checks", required=True)
    failed.add_argument("--blockers", required=True)
    failed.add_argument("--launch")
    failed.add_argument("--containers")
    failed.add_argument("--recovery")
    compare = sub.add_parser("same")
    compare.add_argument("--document", required=True)
    compare.add_argument("--rc", type=int, required=True)
    compare.add_argument("--capture", required=True)
    compare.add_argument("--width", type=int)
    sub.choices["screen"].add_argument("--previous", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "failed":
        document = failed_start(args.checks, args.blockers)
        _, records, _ = read(document, 1)
        if args.recovery and args.launch and args.containers:
            logs = failed_logs(args.recovery, args.launch, args.containers)
            if logs and permits_logs(records, logs["service"]):
                document["logs"] = logs
        print(json.dumps(document))
        return 0
    try:
        document = json.loads(Path(args.document).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        document = None
    if args.command == "same":
        # Compare the recipe, ordered service, checks and blockers. Ignore unrelated report metadata.
        try:
            captured = json.loads(Path(args.capture).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 1
        if not isinstance(document, dict) or not isinstance(captured, dict) or document.get("ok") != captured.get("ok"):
            return 1
        if document.get("ok") is True:
            current, original = document.get("result"), captured.get("result")
            if not isinstance(current, dict) or not isinstance(original, dict):
                return 1
            keys = ("spec_id", "selected_spec_id", "matches_selected_spec", "service_id")
            if (any(current.get(key) != original.get(key) for key in keys)
                    or read(document, args.rc)[2] or read(captured, args.rc)[2]
                    or current["effective_spec"]["recipe"]["geometry"]["nodes"]
                    != original["effective_spec"]["recipe"]["geometry"]["nodes"]):
                return 1
        return int(read(document, args.rc) != read(captured, args.rc))
    entries = []
    if args.command == "screen" or args.with_selection:
        try:
            rows = json.load(sys.stdin).get("entries")
        except (ValueError, AttributeError):
            rows = None
        if isinstance(rows, list):
            entries = [row for row in rows if isinstance(row, dict) and isinstance(row.get("spec_id"), str)]
    recipe = next((row for row in entries if row["spec_id"] == args.spec_id), None)
    if isinstance(document, dict) and document.get("ok") is True:
        from scripts.start_checks import complete_dry_run
        result = document.get("result")
        geometry = (recipe or {}).get("geometry")
        count = geometry.get("nodes") if isinstance(geometry, dict) else None
        if (not isinstance(result, dict) or result.get("spec_id") != args.spec_id
                or result.get("selected_spec_id") != args.spec_id or result.get("matches_selected_spec") is not True
                or (args.service is not None and (args.service == "unavailable" or result.get("service_id") != args.service))
                or (args.with_selection and (type(count) is not int or not complete_dry_run(result, expected_nodes=count)))):
            document = {"ok": False, "error": {"message": "the selected recipe and machines were not confirmed"}}
    log_ids = ""
    if args.attempt and args.service and isinstance(document, dict):
        logs = document.get("logs")
        _, records, _ = read(document, args.rc)
        if (isinstance(logs, dict) and logs.get("spec") == args.spec_id and logs.get("service") == args.service
                and permits_logs(records, args.service)):
            from model_library.state import checked_id
            try:
                log_ids = ",".join(checked_id(item) for item in logs["ids"])
            except (TypeError, KeyError, ValueError):
                log_ids = ""
    if args.command == "screen":
        model = clean(recipe.get("model_id") or "it") if recipe else "it"
        if args.with_selection:
            ref = human_reference(args.spec_id, (entry["spec_id"] for entry in entries))
            print(ref, model, sep="\t")
        title = f"Start did not finish for {model}" if args.attempt else f"Why will {model} not start?"
        sys.stdout.write(screen(document, args.rc, title, width=args.width or terminal_width(),
                                previous=args.previous, machines=args.machines, attempt=args.attempt,
                                home=args.service is not None, from_plan=args.from_plan, recipe=recipe, logs=bool(log_ids)))
    else:
        for action, label in choices(document, args.rc, home=args.service is not None,
                                     from_plan=args.from_plan, logs=bool(log_ids)):
            if action == "logs":
                action += ":" + log_ids
            print(f"{action}\t{label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
