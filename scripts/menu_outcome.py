#!/usr/bin/env python3
"""One outcome per menu operation, worded by what its exit status means.

Exit statuses follow the CLI contract (docs/CONTRACT.md): 1 is a known "no"
(including an archive whose copy may exist without a confirmed record),
2 is a request rejected before any action, and 3 is an unconfirmed outcome.
"No" and "couldn't tell" must not read alike: Live status exit
1 means starting is safe, while exit 3 means it is not. The command's own
output, printed above this outcome, holds the reasons. An interruption has
its own report: the menu cannot confirm cleanup or partial effects, even when
a concurrent completion returned exit 0.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shlex
import sys

from model_library.node_names import NodeNames
from scripts.spec_selector import ROOT, catalog_ids, displayed_command
from scripts.terminal_format import TerminalWriter, command_lines

INSPECTIONS = {"status", "check", "readiness", "image-check", "verify"}
REJECTED = "the reason is above; if it names an invalid argument, please report a menu bug"

# A "no" from each action: (glyph, headline, detail).
NO = {
    "status": ("▲", "{subject} is not running.",
               "no node runs it, so starting it won't conflict"),
    "readiness": ("✗", "{subject} is not ready to start.", "the blockers and their fixes are above"),
    "image-check": ("✗", "The serving image for {subject} is not ready on every node.",
                    "each node's state is above; Launch options → Stage serving image can add it"),
    "check": ("✗", "{label} failed for {subject} without saving an observation.",
              "the reason is above"),
    "verify": ("✗", "{label} found a problem for {subject}.", "the findings are above"),
    "start": ("✗", "Start was refused or failed for {subject}.", "the reasons are above"),
    "stop": ("✗", "Stop was refused or failed for {subject}.",
             "the reasons are above; Live status shows what still runs"),
}
NO_DEFAULT = ("✗", "{label} was refused or failed for {subject}.", "the reasons are above")

STORAGE = ("acquire", "restore", "prepare", "move", "archive", "pin", "unpin", "purge", "remove")
# What to inspect after an interruption, before retrying the operation.
INTERRUPTED_NEXT = {
    **dict.fromkeys(STORAGE, "Use {inspection} to inspect current files before retrying. "
                             "Retained staging may be recoverable by the same operation."),
    **dict.fromkeys(("start", "stop"), "Use {inspection} to inspect the service before retrying Start or Stop."),
    "image-stage": "Use {inspection} before retrying staging.",
    "archive": "The backup may already exist. Use {inspection} before retrying.",
}
INTERRUPTED_INSPECTION = "Rerun this inspection when ready; its partial output may be incomplete."


def _recheck(action: str, browse: bool) -> str:
    """Name the inspection in the same menu that ran the operation."""
    from model_library.catalog_menu import BROWSE_LABELS, BROWSE_PATHS, LABELS, operation_groups

    check = {"start": "status", "stop": "status", "image-stage": "image-check",
             "archive": "verify"}.get(action, "check")
    if browse:
        group = operation_groups(check, browse=True)[0]
        return f"{BROWSE_PATHS[group]} → {BROWSE_LABELS[check]}"
    group = {"image-check": "Launch options → ", "verify": "Storage and archive → "}
    return group.get(check, "") + LABELS[check]


def outcome(action: str, label: str, subject: str, status: int, elapsed: str,
            *, preview: bool = False, recorded: bool = False, browse: bool = False) -> tuple[str, str | None]:
    """Return the headline and an optional detail line for one operation."""
    if preview:
        return _preview(label, subject, status)
    if status == 0:
        return f"✓ {label} finished for {subject} in {elapsed}", None
    after = f"exit {status} after {elapsed}"
    if recorded:
        found = ("some files could not be observed, so their state is unknown" if status == 3
                 else "missing or changed files are above")
        return (f"▲ {label} saved an observation with findings for {subject} in {elapsed}.",
                f"exit {status} · {found}")
    if status == 1 and action == "archive":
        # An archive failure (such as a lost reply or unconfirmed record) can
        # leave a verified backup on disk.
        glyph, headline, detail = (
            "✗", "{label} did not finish for {subject}.",
            f"The backup may already exist. Use {_recheck(action, browse)} before retrying.")
    elif status == 1:
        glyph, headline, detail = NO.get(action, NO_DEFAULT)
    elif status == 2:
        glyph, headline, detail = (
            "✗", "{label} was rejected before it ran for {subject}; nothing changed.",
            REJECTED)
    elif status == 3 and action == "status":
        glyph, headline, detail = (
            "?", "Whether {subject} is running is unknown: a node could not be observed.",
            "don't start it until Live status observes every node")
    elif status == 3 and action in INSPECTIONS:
        glyph, headline, detail = ("?", "{label} could not finish for {subject}, so its result is unknown.",
                                   "the reason is above")
    elif status == 3:
        glyph, headline, detail = (
            "?", "The outcome of {label} for {subject} is not established.",
            f"use {_recheck(action, browse)} before retrying")
    else:
        glyph, headline, detail = ("✗", "{label} failed for {subject}.", "details are above")
    return (f"{glyph} " + headline.format(label=label, subject=subject),
            f"{after} · {detail}")


def interruption(action: str, label: str, subject: str, status: int,
                 elapsed: str, *, browse: bool = False) -> tuple[str, list[str]]:
    """Return the headline and detail lines for an interrupted operation."""
    follow_up = (INTERRUPTED_NEXT[action].format(inspection=_recheck(action, browse))
                 if action in INTERRUPTED_NEXT else INTERRUPTED_INSPECTION)
    return (f"Interruption requested: {label} for {subject} after {elapsed}.",
            [f"exit {status} · this menu has not confirmed cleanup or partial effects; "
             "review the command output above",
             follow_up])


# The operator command behind each internal script the menu runs.
SCRIPT_COMMANDS = {"pulsar": [], "status.sh": ["status"], "down.sh": ["stop"]}


def operator_command(argv: list[str], hostnames: dict[str, str] | NodeNames | None = None,
                     *, repo: Path = ROOT) -> str | None:
    """The ./pulsar command equivalent to ARGV, as the menu ran it, or None.

    Environment assignments, the Connect card wrapper and --json are the
    menu's own plumbing and are left out; every other flag, including --yes
    and --accept-memory-warn, appears only because the menu passed it. A spec
    ID uses a unique prefix where allowed. Only unambiguous hostnames replace IDs.
    """
    words = list(argv)
    if words[:1] == ["env"]:
        words = words[1:]
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        words = words[1:]
    if words and os.path.basename(words[0]) == "with-connect-card.sh":
        words = words[1:]
    if not words:
        return None
    script, rest = os.path.basename(words[0]), words[1:]
    if script == "model-library.sh":
        sub = ["models"] if rest[:1] == ["check"] else ["model"]
    elif script in SCRIPT_COMMANDS:
        sub = SCRIPT_COMMANDS[script]
    else:
        return None
    command = sub + [word for word in rest if word != "--json"]
    if not command:
        return None
    names = hostnames if isinstance(hostnames, NodeNames) else NodeNames(hostnames)
    for position, word in enumerate(command[:-1]):
        if word == "--node":
            command[position + 1] = names.selector(command[position + 1])
    return shlex.join(displayed_command(["./pulsar", *command], catalog_ids(repo)))


def _backup_check(argv: list[str], repo: Path) -> str | None:
    """Check the same named set even if an earlier archive cannot be verified."""
    match argv:
        case [script, "archive", "create", spec, "--snapshot", name, "--yes"] if Path(script).name == "model-library.sh":
            return operator_command([script, "archive", "verify", spec, "--snapshot", name], repo=repo)
    return None


def _preview(label: str, subject: str, status: int) -> tuple[str, str]:
    """A --plan preview changes nothing, whatever its status."""
    if status == 1:
        return f"✗ {label} is not possible for {subject} now; nothing changed.", "exit 1 · the reason is above"
    if status == 2:
        return (f"✗ The {label} preview was rejected before it ran; nothing changed.",
                f"exit 2 · {REJECTED}")
    if status == 3:
        return (f"? The {label} preview could not finish for {subject}; nothing changed.",
                "exit 3 · the reason is above")
    return f"✗ The {label} preview failed for {subject}; nothing changed.", f"exit {status} · details are above"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print a menu operation's outcome.")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--browse", action="store_true", help="name recovery actions in Browse catalog")
    parser.add_argument("--action", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--status", required=True, type=int)
    parser.add_argument("--elapsed", default="")
    parser.add_argument("--preview", action="store_true", help="the operation's --plan preview failed")
    parser.add_argument("--recorded", action="store_true", help="a check saved an observation")
    parser.add_argument("--interrupted", action="store_true", help="the operation was interrupted")
    parser.add_argument("--command", nargs=argparse.REMAINDER, default=[],
                        help="the command the menu ran, last; the card names its ./pulsar equivalent")
    args = parser.parse_args(argv)
    if args.interrupted:
        headline, details = interruption(args.action, args.label, args.subject, args.status, args.elapsed,
                                         browse=args.browse)
    else:
        headline, detail = outcome(args.action, args.label, args.subject, args.status, args.elapsed,
                                   preview=args.preview, recorded=args.recorded, browse=args.browse)
        details = [detail] if detail else []
    writer = TerminalWriter()
    # The leading ✓ or ✗ takes the pass or fail style.
    role = {"✓": "pass", "✗": "fail"}.get(headline[:1])
    if role and headline[1:2] == " ":
        writer.emit(headline[2:], initial_indent=headline[:2], subsequent_indent="  ", prefix_role=role)
    else:
        writer.emit(headline, subsequent_indent="  ")
    for detail in details:
        writer.emit(detail, initial_indent="  ")
    if args.command:
        same = operator_command(args.command, NodeNames.saved(args.repo_root), repo=args.repo_root)
        if same:
            # Every menu action is also a command: name it so it can be repeated or
            # scripted. When it does not fit beside the label it moves to its own
            # line; when it does not fit there either it breaks between arguments,
            # each line but the last ending in " \\", so it still pastes as one
            # command (a 64-character spec ID stays whole for the terminal to wrap).
            if len(f"  Same as: {same}") <= writer.width:
                print("  Same as: " + writer.paint(same, ["literal"] * len(same)), file=writer.stream)
            else:
                print("  Same as:", file=writer.stream)
                lines = command_lines(same, writer.width, "    ", "      ")
                for number, line in enumerate(lines):
                    indent = "    " if number == 0 else "      "
                    tail = " \\" if number < len(lines) - 1 else ""
                    body = line[len(indent):len(line) - len(tail)]
                    print(indent + writer.paint(body, ["literal"] * len(body)) + tail, file=writer.stream)
    if args.action == "archive" and not args.preview and ((args.status and args.status != 2) or args.interrupted):
        check = _backup_check(args.command, args.repo_root)
        if check:
            writer.blank()
            writer.emit("Verify this file set (read-only)", initial_indent="  ", subsequent_indent="  ")
            writer.emit_command(check, "    ", "      ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
