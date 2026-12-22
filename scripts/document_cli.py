"""Public document commands. Only named inputs are read. No discovery or execution."""
from __future__ import annotations

import argparse
from functools import partial
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from release_spec import flare, serving
from release_spec.schema import ReleaseSpecError
from scripts.terminal_format import TerminalWriter, emit_help

# The public error envelope's codes. Exit statuses are integers, except the
# signal-derived "128+signal" for interrupted actions. docs/CONTRACT.md and
# `pulsar contract --json` publish this table; tests keep them in step.
ERROR_CODES = {
    "usage_error": (2, "The command line is invalid: an unknown command or missing or bad arguments."),
    "file_error": (2, "A file or directory named by the caller could not be read or written."),
    "invalid_spec": (2, "Spec or document content failed validation."),
    "unsupported_spec_version": (2, "The document's schema version is not supported."),
    "prerequisite_failed": (1, "A Stack action was refused or failed; message and details hold its diagnostics."),
    "archive_record_failed": (1, "Archive files were verified, but saving the archive record could not be confirmed; "
                                 "verify the archive before retrying."),
    "service_absent": (1, "Status observed every node and found no service for the spec."),
    "privacy_check_failed": (1, "A publication privacy check ran and found problems; details name the rules."),
    "service_state_unknown": (3, "Status could not observe every node, so whether a service exists is not "
                                 "established; details name the nodes."),
    "check_incomplete": (3, "A check could not run or finish, so what it checks is not established; the message "
                            "says why."),
    "invalid_stack_output": (3, "A Stack script produced output that is not JSON. This is a Stack defect."),
    "cancelled": ("128+signal", "Interrupted; cleanup of the command and its node workers was confirmed."),
    "cleanup_incomplete": ("128+signal", "Interrupted; worker exit could not be confirmed."),
}
# Each exit status has one meaning, with or without --json.
EXIT_STATUSES = {
    "0": "Success. Under --json a check that ran returns its report as the result, whatever it found.",
    "1": "The answer is no: the action was refused or failed, a check found a problem, or nothing was found.",
    "2": "The request was rejected before any action: a usage, file or document error.",
    "3": "The outcome is not established: a node could not be observed, a check could not run, "
         "or Stack found its own defect.",
    "128+signal": "Interrupted by the signal; see cancelled and cleanup_incomplete.",
}


class UsageError(serving.SpecValidationError):
    """The command line is invalid; no input was read."""


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError("arguments", message)


class DocumentParser(CommandParser):
    """Format document help with the operator's visible command and terminal width."""

    def print_help(self, file=None):
        emit_help(self.format_help(), TerminalWriter(stream=file))

    def __init__(self, *args, **kwargs):
        # Let emit_help wrap once after aligning the argument descriptions.
        super().__init__(*args, **kwargs, formatter_class=partial(argparse.HelpFormatter, width=180, max_help_position=42))


def error_code(exc: BaseException) -> str:
    """Envelope code for an input, usage or validation failure."""
    if isinstance(exc, UsageError):
        return "usage_error"
    # ImmutableDescriptorDirectoryError alone is ambiguous (read or parse);
    # load_json separates the two, so only its InputFileError is a file error.
    if isinstance(exc, (OSError, serving.InputFileError)):
        return "file_error"
    if getattr(exc, "field", None) == "schema_version":
        return "unsupported_spec_version"
    return "invalid_spec"


def emit(result, *, json_output: bool):
    if json_output:
        print(json.dumps({"schema_version": 1, "ok": True, "result": result}, sort_keys=True))
    else:
        # Full draft/spec JSON stays copyable. Comparison is meant for people.
        if "changes" in result:
            out = TerminalWriter()
            out.emit("Recipe changed" if result["recipe_changed"] else "Recipe unchanged")
            for change in result["changes"]:
                out.emit(change["field"])
                out.emit(f"{change['before']!r} -> {change['after']!r}", initial_indent="  ")
        else:
            print(json.dumps(result, indent=2, sort_keys=True))


def failure(exc, *, json_output: bool, code=None, exit_code=None):
    code = code or error_code(exc)
    if exit_code is None:
        exit_code = ERROR_CODES[code][0]
    details = getattr(exc, "envelope_details", None) or [
        {"field": getattr(exc, "field", "$"), "message": getattr(exc, "reason", str(exc))}]
    if json_output:
        # A command may add fields beside details, such as start's checks.
        extra = getattr(exc, "envelope_extra", None) or {}
        print(json.dumps({"schema_version": 1, "ok": False,
                          "error": {**extra, "code": code, "message": str(exc), "details": details}},
                         sort_keys=True))
    else:
        # A command-line mistake names the command itself; its field label adds nothing.
        command_mistake = isinstance(exc, UsageError) and exc.field == "command"
        print(f"error: {exc.reason if command_mistake else exc}", file=sys.stderr)
    return exit_code


class PlanOption(argparse.Action):
    """A plan must not silently replace one observation or identity with another."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"supply {option_string} only once")
        setattr(namespace, self.dest, values)


def flare_inputs(command, *, planning=False, live=False, allow_spec=False):
    def file(*flags, **options):
        command.add_argument(*flags, action=PlanOption if planning else "store", metavar="FILE", **options)

    if allow_spec:
        command.add_argument("--spec", action=PlanOption, metavar="ID",
                             help="Check a frozen Flare spec without the draft inputs.")
        file("--spec-file", help="Use this candidate with its complete --spec ID.")
        file("--settings-file", help="Check the launch settings for this frozen spec.")
    file("--draft", required=not allow_spec, help="Flare draft. Pin an image before planning.")
    file("--manifest", required=not allow_spec, help="Snapshot manifest for the prepared package.")
    file("--publisher", required=not allow_spec, help="Publisher verification file from the package.")
    file("--inspection", required=planning and not allow_spec, help="Saved flare inspect --graphs --frontend --json output."
         if planning else "Check saved flare inspect --graphs --json output.")
    if not live:
        file("--topology", help="Check a saved four-node ring.")
    if planning:
        file("--image-inspection", help="Check one saved Docker image inspection.")
        file("--seccomp-profile", help="Check NVIDIA's io_uring system call filter.")
        if live:
            return
        command.add_argument("--snapshot", action=PlanOption, metavar="DIR",
                             help="Hash every file in one local snapshot. This reads the entire package.")
        command.add_argument("--node-report", action="append", default=[], metavar="FILE",
                             help="Check a saved report for one rank. Repeat for each rank.")
    else:
        file("--responses", help="Check saved /health and /v1/models responses.")


def load_flare_plan_inputs(args):
    frozen = (serving.load_json(args.draft), serving.load_json(args.manifest),
              serving.load_bytes(args.publisher), serving.load_json(args.inspection))
    optional = {}
    if args.image_inspection is not None:
        optional["image"] = serving.load_json(args.image_inspection)
        if optional["image"] is None:
            serving.invalid("image_inspection", "expected a saved Docker image inspection")
    if args.seccomp_profile is not None:
        optional["seccomp"] = serving.load_bytes(args.seccomp_profile)
    return frozen, optional


def _flare_command(args, json_output):
    from scripts import flare_preview

    optional = {}
    if args.topology is not None:
        optional["ring"] = serving.load_json(args.topology)
        if not isinstance(optional["ring"], dict):
            serving.invalid("ring", "expected a JSON object")
    if args.command == "plan":
        from scripts import flare_plan
        inputs, files = load_flare_plan_inputs(args)
        result = flare_plan.assess(*inputs, **files,
                                   reports=[serving.load_json(path) for path in args.node_report],
                                   snapshot=args.snapshot, **optional)
        if not json_output:
            flare_plan.render(result)
            return 0 if result["preflight"]["offline_checks_passed"] else 1
    else:
        inputs = (serving.load_json(args.draft), serving.load_json(args.manifest), serving.load_bytes(args.publisher))
        for key, path in (("inspection", args.inspection), ("responses", args.responses)):
            if path is not None:
                optional[key] = serving.load_json(path)
                if not isinstance(optional[key], dict):
                    serving.invalid(key, "expected a JSON object")
        result = flare_preview.preview(*inputs, **optional)
        if not json_output:
            flare_preview.render(result)
            return 1 if result["api_sample"] and not result["api_sample"]["matches"] else 0
    emit(result, json_output=True)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    json_output = "--json" in argv
    # Permit the output mode anywhere without teaching each subparser a copy.
    argv = [arg for arg in argv if arg != "--json"]
    parser = DocumentParser(prog="pulsar spec", usage="%(prog)s COMMAND [options] [--json]",
                            description="Author serving specs or check Flare drafts and plans offline.")
    subs = parser.add_subparsers(prog=parser.prog, dest="command", required=True, metavar="COMMAND")
    sample = subs.add_parser("example", help="Print a JSON draft with execution defaults.",
                             usage="%(prog)s [--engine ENGINE] [--nodes N] [--schema-version N] [--json]",
                             description="Print an editable draft. Use --engine flare --nodes 4 for the Flare prototype.")
    sample.add_argument("--engine", choices=("vllm", "flare"), default="vllm",
                        help="Select vLLM (default) or the Flare prototype.")
    sample.add_argument("--nodes", type=int, default=1, metavar="N", help="Number of serving nodes.")
    sample.add_argument("--schema-version", type=int, choices=(1, 2), default=1, help="Draft schema. Flare uses 1.")
    preview = subs.add_parser("preview", help="Check a Flare draft offline.", allow_abbrev=False,
                              usage="%(prog)s --draft FILE --manifest FILE --publisher FILE [options] [--json]",
                              description="Check four Flare ranks using only local files. No service starts.")
    flare_inputs(preview)
    plan = subs.add_parser("plan", help="Plan Flare and check saved prerequisites offline.", allow_abbrev=False,
                           usage="%(prog)s --draft FILE --manifest FILE --publisher FILE --inspection FILE [options] [--json]",
                           description="Plan four Flare ranks from named files. A preview plan cannot start a service.")
    flare_inputs(plan, planning=True)
    freeze = subs.add_parser("freeze", help="Freeze a JSON draft and a verified source manifest.", allow_abbrev=False)
    freeze.add_argument("--engine", choices=("vllm", "flare"), default="vllm", help="Select the serving engine.")
    freeze.add_argument("--publisher", metavar="FILE", help="Flare requires the package publisher verification file.")
    freeze.add_argument("--inspection", metavar="FILE", help="Flare requires saved flare inspect --graphs --frontend --json output.")
    freeze.add_argument("--draft", required=True)
    freeze.add_argument("--manifest", required=True, action="append", help="FILE for draft 1; repeated NAME=FILE for draft 2")
    for name in ("verify", "show"):
        show = subs.add_parser(name, help="Read a spec." if name == "show" else "Verify a spec.")
        show.add_argument("--file", required=True)
        if name == "show":
            show.add_argument("--historical", action="store_true")
    compare = subs.add_parser("compare", help="Show every changed recipe field.")
    compare.add_argument("--before", required=True)
    compare.add_argument("--after", required=True)
    try:
        args = parser.parse_args(argv)
        if args.command == "example":
            example = flare.example if args.engine == "flare" else serving.example
            result = example(args.nodes, args.schema_version)
        elif args.command in ("preview", "plan"):
            return _flare_command(args, json_output)
        elif args.command == "freeze":
            draft = serving.load_json(args.draft)
            if not isinstance(draft, dict):
                serving.invalid("draft", "expected a draft object")
            if draft.get("schema_version") == 1:
                if len(args.manifest) != 1:
                    serving.invalid("manifests", "draft 1 requires one manifest file")
                manifests = serving.load_json(args.manifest[0])
            else:
                manifests = {}
                for item in args.manifest:
                    name, separator, path = item.partition("=")
                    if not separator or not name or not path or name in manifests:
                        serving.invalid("manifests", "use unique NAME=FILE inputs")
                    manifests[name] = serving.load_json(path)
            if args.engine == "flare":
                if not args.publisher or not args.inspection:
                    raise UsageError("arguments", "Flare requires --publisher and --inspection")
                result = flare.freeze(draft, manifests, serving.load_bytes(args.publisher),
                                      serving.load_json(args.inspection))
            else:
                if args.publisher or args.inspection:
                    raise UsageError("arguments", "--publisher and --inspection require --engine flare")
                result = serving.freeze(draft, manifests)
        elif args.command == "compare":
            result = serving.compare(serving.load_spec(args.before), serving.load_spec(args.after))
        else:
            result = serving.load_spec(args.file, historical=getattr(args, "historical", False))
        emit(result, json_output=json_output)
        return 0
    except (ReleaseSpecError, OSError, ValueError) as exc:
        return failure(exc, json_output=json_output)


if __name__ == "__main__":
    raise SystemExit(main())
