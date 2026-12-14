#!/usr/bin/env python3
"""Why will a model not start?: Start's own checks, without starting, in plain words.

    python3 -m scripts.start_reasons screen --document FILE --rc N --spec-id SPEC [--width N] < CATALOG_JSON
    python3 -m scripts.start_reasons choices --document FILE --rc N --spec-id SPEC

The document is what `./pulsar start SPEC --dry-run --json` printed: its
`checks` (scripts/start_checks.py), and on a refusal the blocker records in
`error.details` (scripts/start_blockers.py). Each check shows its outcome; a
check the dry run did not reach reads "not run", never as passed. Each
blocker is said in plain words with its fix, and the fix is an intent the
menu offers, not a single operation: **Serve a model…** (it plans the files,
the copies and the serving image, and stops what is in the way), **Running
services…**, **Check the cluster now** or **Run diagnostics**. The records'
own `fix` and `note` texts are not shown here: they name command flags that
only an explicit choice may add. `choices` prints `ACTION<TAB>LABEL` lines,
one per fix, then Check again and Back. Nothing here contacts a node.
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
from scripts.terminal_format import TerminalWriter, terminal_width  # noqa: E402

# Start's checks by what they look at, in its order (scripts/start_checks.py CHECK_IDS).
CHECKS = {"spec-review": "recipe review", "recipe": "recipe", "topology": "nodes", "fabric": "links between nodes",
          "image": "serving image", "service": "existing service", "model-files": "model files",
          "memory": "free memory", "port": "port", "preflight": "multi-node preflight", "plan": "launch plan"}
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
# Each fix: its choice and what it does, said where the blocker is.
FIXES = {
    "serve": ("Serve a model…", "plans the files, the copies and the serving image it needs, and a Stop of a "
                                "Pulsar service in its way"),
    "review": ("Review serving plan…", "returns to the plan for these machines"),
    "services": ("Running services…", "shows what runs on the nodes, with Stop"),
    "cluster": ("Check the cluster now", "finds which node or link, with its fix"),
    "diagnostics": ("Run diagnostics", "checks Docker, the GPUs and every node's prerequisites"),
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


def check_lines(checks: list[dict]) -> list[tuple[str, str]]:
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
    for name, check in worst.items():
        words = CHECKS.get(name, clean(name))
        outcome = check["outcome"]
        if outcome == "pass":
            lines.append((MARKS[outcome], words))
        elif outcome == "not_run":
            lines.append((MARKS[outcome], f"{words}: {STATUS_WORDS['not-run']}"))
        else:
            message = clean(check.get("message") or "")
            lines.append((MARKS[outcome], f"{words}: {message}" if message else words))
    return lines


def blockers(records: list[dict], *, from_plan: bool = False) -> list[tuple[str, str | None]]:
    """(sentence, fix action) per distinct blocker, in Start's order."""
    found, seen = [], set()
    for record in records:
        code = record.get("blocker")
        reason, action = REASONS.get(code, (f"Start reported: {clean(record.get('message') or code)}.",
                                            "diagnostics"))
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


def screen(document: Any, rc: int, title: str, *, width: int | None = None, previous: bool = False,
           machines: str = "", attempt: bool = False, from_plan: bool = False) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    out.emit(title, role="heading")
    if machines:
        out.field("Machines", clean(machines), label_width=10)
    if attempt:
        out.emit("Recorded during the last Start attempt. **Check again** runs checks without starting.", markup=True)
    elif previous:
        out.emit("Previous result. Choose **Check again** to see what changed.", markup=True)
    checks, records, failure = read(document, rc)
    if failure is not None and not checks:
        out.emit(f"{STATUS_WORDS['could-not-run']}: {failure}. **Run diagnostics** checks Docker, the GPUs and "
                 "every node's prerequisites.", "✗ ", "  ", prefix_role="fail", markup=True)
        return output.getvalue()
    out.emit("Previous Start checks:" if previous else "Start's checks, run just now without starting:")
    for mark, text in compact(check_lines(checks)):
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
        for sentence, action in blockers(records, from_plan=from_plan):
            fix = (RING_NO_FIX if action == "ring" else
                   f"Fix: **{FIXES[action][0]}** {FIXES[action][1]}." if action else NO_FIX)
            out.emit(f"{sentence} {fix}", "Blocked: ", "  ", prefix_role="fail", markup=True)
    return output.getvalue().replace(KEEP, " ")


def choices(document: Any, rc: int, *, from_plan: bool = False) -> list[tuple[str, str]]:
    _, records, failure = read(document, rc)
    found: list[tuple[str, str]] = []
    actions = [action for _, action in blockers(records, from_plan=from_plan) if action in FIXES]
    if failure is not None:
        actions.append("diagnostics")
    elif not records:
        actions.append("review" if from_plan else "serve")
    for action in dict.fromkeys(actions):
        found.append((action, FIXES[action][0]))
    return found + [("again", "Check again"), ("back", "Back")]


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
    failed = sub.add_parser("failed")
    failed.add_argument("--checks", required=True)
    failed.add_argument("--blockers", required=True)
    compare = sub.add_parser("same")
    compare.add_argument("--document", required=True)
    compare.add_argument("--rc", type=int, required=True)
    compare.add_argument("--capture", required=True)
    compare.add_argument("--width", type=int)
    sub.choices["screen"].add_argument("--previous", action="store_true")
    sub.choices["screen"].add_argument("--attempt", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "failed":
        print(json.dumps(failed_start(args.checks, args.blockers)))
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
    if args.command == "screen":
        model = clean(recipe.get("model_id") or "it") if recipe else "it"
        if args.with_selection:
            ref = human_reference(args.spec_id, (entry["spec_id"] for entry in entries))
            print(ref, model, sep="\t")
        title = f"Start did not finish for {model}" if args.attempt else f"Why will {model} not start?"
        sys.stdout.write(screen(document, args.rc, title, width=args.width or terminal_width(),
                                previous=args.previous, machines=args.machines, attempt=args.attempt,
                                from_plan=args.from_plan))
    else:
        for action, label in choices(document, args.rc, from_plan=args.from_plan):
            print(f"{action}\t{label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
