"""The tool table of the MCP server, and the rules for a tool's arguments.

A tool runs one operation of the integration contract in one fixed way. The
table is the whole of what an agent can make this server run: the start of
each command line and its fixed flags are literals here, `--json` is added
here and never by the caller, and an argument reaches a command line only
through the rules below. The output forms are literals too, because this
package imports nothing that knows the contract; a test compares them with
`pulsar contract --json`.

Standard library only.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
import re

# How long a call waits for its command before it answers `running`, in seconds.
WAIT_SECONDS_DEFAULT = 60
WAIT_SECONDS_MINIMUM = 0
WAIT_SECONDS_MAXIMUM = 240

OUTPUT_FORMS = ("envelope", "document", "text")
ARGUMENT_KINDS = ("spec_id", "sha256", "path", "manifest_inputs", "integer", "number",
                  "choice", "text", "flag", "command_id")
SPEC_ID = re.compile(r"[0-9a-f]{64}")
COMMAND_ID = re.compile(r"command-[1-9][0-9]*")


class Refused(ValueError):
    """An argument the server refuses. No command has run."""


@dataclass(frozen=True)
class Argument:
    """One argument of a tool: what an agent may pass, and the option it becomes."""
    name: str
    kind: str
    description: str
    required: bool = False
    flag: str | None = None  # The option it becomes on the command line; None for a positional argument.
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()

    def __post_init__(self):
        if self.kind not in ARGUMENT_KINDS:
            raise ValueError(f"argument {self.name}: unknown kind {self.kind}")
        if self.kind in ("integer", "number") and (self.minimum is None or self.maximum is None
                                                   or not 0 <= self.minimum <= self.maximum):
            # Not below zero: a negative number would start with "-" on a command line.
            raise ValueError(f"argument {self.name}: a number has a range, from zero or more")
        if self.kind == "choice" and not self.choices:
            raise ValueError(f"argument {self.name}: a choice lists its values")
        if self.kind in ("flag", "manifest_inputs") and self.flag is None:
            raise ValueError(f"argument {self.name}: {self.kind} names its option")

    def schema(self) -> dict:
        """The argument as a JSON Schema property."""
        if self.kind in ("spec_id", "sha256"):
            shape = {"type": "string", "pattern": f"^{SPEC_ID.pattern}$"}
        elif self.kind == "command_id":
            shape = {"type": "string", "pattern": f"^{COMMAND_ID.pattern}$"}
        elif self.kind in ("integer", "number"):
            shape = {"type": self.kind, "minimum": self.minimum, "maximum": self.maximum}
        elif self.kind == "choice":
            shape = {"type": "string", "enum": list(self.choices)}
        elif self.kind == "flag":
            shape = {"type": "boolean"}
        elif self.kind == "manifest_inputs":
            shape = {"type": "array", "minItems": 1, "items": {"type": "string"}}
        else:
            shape = {"type": "string"}
        return {**shape, "description": self.description}

    def checked(self, value):
        """VALUE as this argument accepts it, or Refused."""
        name = self.name
        if self.kind == "flag":
            if not isinstance(value, bool):
                raise Refused(f"argument {name} must be true or false")
            return value
        if self.kind in ("integer", "number"):
            allowed = int if self.kind == "integer" else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed) \
                    or (isinstance(value, float) and not math.isfinite(value)):
                raise Refused(f"argument {name} must be {'an integer' if self.kind == 'integer' else 'a number'}")
            if not self.minimum <= value <= self.maximum:
                raise Refused(f"argument {name} must be between {self.minimum:g} and {self.maximum:g}")
            return value
        if self.kind == "manifest_inputs":
            # One absolute file for draft schema 1, or repeated NAME=FILE for schema 2.
            if not isinstance(value, list) or not value:
                raise Refused(f"argument {name} must be a non-empty array of manifest inputs")
            if len(value) == 1 and clean_string(value[0]) and os.path.isabs(value[0]):
                return value
            names = set()
            for item in value:
                if not clean_string(item):
                    raise Refused(f"argument {name} must use NAME=FILE with an absolute path")
                key, separator, path = item.partition("=")
                if not separator or not key or not os.path.isabs(path) or key in names:
                    raise Refused(f"argument {name} must use a unique NAME and absolute FILE for each manifest")
                names.add(key)
            return value
        if not isinstance(value, str):
            raise Refused(f"argument {name} must be a string")
        if self.kind == "spec_id":
            if not SPEC_ID.fullmatch(value):
                raise Refused(f"argument {name} must be a complete spec ID: 64 lower-case hexadecimal characters")
        elif self.kind == "sha256":
            if not SPEC_ID.fullmatch(value):
                raise Refused(f"argument {name} must be a SHA-256 digest: 64 lower-case hexadecimal characters")
        elif self.kind == "command_id":
            if not COMMAND_ID.fullmatch(value):
                raise Refused(f"argument {name} must be a command_id this server returned, such as command-1")
        elif self.kind == "choice":
            if value not in self.choices:
                raise Refused(f"argument {name} must be one of: {', '.join(self.choices)}")
        elif not value or "\0" in value:
            raise Refused(f"argument {name} must be a non-empty string without a null character")
        elif value.startswith("-"):
            raise Refused(f"argument {name} must not start with -")
        elif self.kind == "path" and not os.path.isabs(value):
            raise Refused(f"argument {name} must be an absolute path")
        return value


def clean_string(value) -> bool:
    return isinstance(value, str) and bool(value) and not value.startswith("-") and "\0" not in value


WAIT_SECONDS = Argument(
    "wait_seconds", "number",
    "How many seconds this call waits for the command. If the command has not ended by then, the answer has "
    f"state running and a command_id for pulsar_command_get. Default {WAIT_SECONDS_DEFAULT}.",
    minimum=WAIT_SECONDS_MINIMUM, maximum=WAIT_SECONDS_MAXIMUM)
COMMAND_ID_ARGUMENT = Argument(
    "command_id", "command_id", "The command_id of a result whose state was running.", required=True)


@dataclass(frozen=True)
class Tool:
    """One entry of the table.

    A tool with an operation runs `pulsar COMMAND ARGUMENTS FIXED_FLAGS`,
    with `--json` at the end unless its output form is text. A tool with an
    action is one of the server's own.
    """
    name: str
    description: str
    operation: str | None = None  # The contract's name for what runs, such as models.show.
    command: tuple[str, ...] = ()  # The fixed start of the command line.
    fixed_flags: tuple[str, ...] = ()
    arguments: tuple[Argument, ...] = ()  # The command's own options that an agent may set.
    output_form: str | None = None  # As the contract's operation_outputs names it.
    saves: str | None = None  # What the command may save; None when it saves nothing.
    selections: tuple[tuple[str, ...], ...] = ()  # At least one complete selection must be present.
    action: str | None = None  # For the server's own tools: what the server does.
    own_arguments: tuple[Argument, ...] = ()  # Read by the server; never part of a command line.
    grant: str = "read"  # This delivery has read tools only.

    def __post_init__(self):
        if (self.operation is None) == (self.action is None):
            raise ValueError(f"tool {self.name}: either an operation or an action")
        if self.operation is not None and (not self.command or self.output_form not in OUTPUT_FORMS):
            raise ValueError(f"tool {self.name}: an operation tool has a command and an output form")
        names = [argument.name for argument in self.all_arguments]
        if len(names) != len(set(names)):
            raise ValueError(f"tool {self.name}: two arguments share a name")
        if any(not group or not set(group) <= set(names) for group in self.selections):
            raise ValueError(f"tool {self.name}: a selection must name its arguments")

    @property
    def all_arguments(self) -> tuple[Argument, ...]:
        return (*self.arguments, *self.own_arguments)

    @property
    def read_only_hint(self) -> bool:
        """True only for a tool that saves nothing and ends nothing. A hint; no rule relies on it."""
        return self.saves is None and self.action != "command_cancel"

    def flags(self) -> set[str]:
        """Every option this tool can put on a command line."""
        produced = {*self.fixed_flags, *(argument.flag for argument in self.arguments if argument.flag)}
        if self.operation is not None and self.output_form != "text":
            produced.add("--json")
        return produced

    def listed(self) -> dict:
        """The tool as `tools/list` shows it."""
        schema = {"type": "object",
                  "properties": {argument.name: argument.schema() for argument in self.all_arguments},
                  "additionalProperties": False}
        required = [argument.name for argument in self.all_arguments if argument.required]
        if required:
            schema["required"] = required
        if self.selections:
            schema["anyOf"] = [{"required": list(selection)} for selection in self.selections]
        annotations = {"readOnlyHint": self.read_only_hint}
        if not self.read_only_hint:
            annotations["destructiveHint"] = False  # A command may refresh observations or stop its own read.
        return {"name": self.name, "description": self.description, "inputSchema": schema,
                "annotations": annotations}

    def checked_arguments(self, arguments: dict) -> dict:
        """ARGUMENTS as the tool accepts them, by name, or Refused."""
        known = {argument.name: argument for argument in self.all_arguments}
        unexpected = sorted(set(arguments) - set(known))
        if unexpected:
            raise Refused(f"unexpected argument {unexpected[0]}")
        missing = [name for name, argument in known.items() if argument.required and name not in arguments]
        if missing:
            raise Refused(f"argument {missing[0]} is required")
        if self.selections and not any(set(group) <= arguments.keys() for group in self.selections):
            choices = " or ".join(" and ".join(group) for group in self.selections)
            raise Refused(f"select one of: {choices}")
        return {name: known[name].checked(value) for name, value in arguments.items()}

    def command_line(self, values: dict) -> list[str]:
        """The arguments of `pulsar` for VALUES, which checked_arguments returned.

        A list, never a shell string. No value starts with `-`, so none can be
        read as an option.
        """
        positional, options = [], []
        for argument in self.arguments:
            if argument.name not in values:
                continue
            value = values[argument.name]
            if argument.kind == "flag":
                if value:
                    options.append(argument.flag)
                continue
            words = value if argument.kind == "manifest_inputs" else [str(value)]
            for word in words:
                if word.startswith("-"):
                    raise Refused(f"argument {argument.name} must not start with -")
                if argument.flag is None:
                    positional.append(word)
                else:
                    options.extend([argument.flag, word])
        json_flag = [] if self.output_form == "text" else ["--json"]
        return [*self.command, *positional, *options, *self.fixed_flags, *json_flag]


def operation_tool(name, operation, command, output_form, description, *,
                   arguments=(), fixed_flags=(), saves=None, selections=()):
    """A tool that runs an operation; every such tool takes wait_seconds."""
    return Tool(name=name, description=description, operation=operation, command=tuple(command.split()),
                fixed_flags=tuple(fixed_flags), arguments=tuple(arguments), output_form=output_form, saves=saves,
                selections=selections, own_arguments=(WAIT_SECONDS,))


def tool_name(operation: str, fixed_flags=()) -> str:
    """The name of the tool that runs OPERATION: dots and hyphens become
    underscores, and a preview form is named after its fixed flag."""
    suffix = "_plan" if "--plan" in fixed_flags else "_dry_run" if "--dry-run" in fixed_flags else ""
    return "pulsar_" + re.sub(r"[.-]", "_", operation) + suffix


def read(operation, description, *, form="envelope", arguments=(), fixed_flags=(), saves=None, selections=()):
    """Wrap the named public operation, keeping only its allowlisted arguments."""
    return operation_tool(tool_name(operation, fixed_flags), operation, operation.replace(".", " "),
                          form, description, arguments=arguments, fixed_flags=fixed_flags,
                          saves=saves, selections=selections)


def path(name, description, *, required=False):
    return Argument(name, "path", description, required=required, flag="--" + name.replace("_", "-"))


def number(name, minimum, maximum, description):
    return Argument(name, "integer", description, flag="--" + name.replace("_", "-"),
                    minimum=minimum, maximum=maximum)


SPEC = Argument("spec_id", "spec_id", "The complete spec ID: 64 lower-case hexadecimal characters.")
REQUIRED_SPEC = Argument(SPEC.name, SPEC.kind, SPEC.description, required=True)
SPEC_FILE = path("spec_file", "Absolute path of a local serving spec.")
REQUIRED_SPEC_FILE = path("spec_file", SPEC_FILE.description, required=True)
MANIFEST = path("manifest", "Absolute path of a verified source manifest.")
NODE = Argument("node", "text", "A confirmed node, by hostname or node ID.", flag="--node")
PLACEMENT = Argument("placement_nodes", "text", "Comma-separated confirmed nodes in serving role order.",
                     flag="--placement-nodes")
SNAPSHOT = Argument("snapshot", "text", "The snapshot name from the spec; target selects the serving model.",
                    flag="--snapshot")
FULL = Argument("full", "flag", "Hash files instead of reusing valid verification metadata.", flag="--full")
VERIFY_JOBS = number("verification_jobs", 1, 64, "Maximum verification workers, at most one per physical node.")
MODEL_SPEC = (("spec_id",), ("spec_file",))
SNAPSHOT_SOURCE = (*MODEL_SPEC, ("manifest",))
MODEL_SELECTION_ARGS = (SPEC, SPEC_FILE, NODE, PLACEMENT)
MODEL_INSPECTION_ARGS = (*MODEL_SELECTION_ARGS, FULL, VERIFY_JOBS)
IMAGE_ARGS = (REQUIRED_SPEC, SPEC_FILE, NODE, PLACEMENT)
VERIFICATION_RECORDS = "saved model-file verification records"

# Each advertised CLI operation must have a tool or a documented exclusion.
EXCLUDED_OPERATIONS = {
    "spec.preview": "The experimental Flare preview is available only through the local CLI.",
    "spec.plan": "Flare planning reads private node reports through the local CLI only.",
    "flare.check": "Live Flare observations use confirmed SSH access through the local CLI only.",
    "evidence.measurement": "Writes a measurement to the file named by --out.",
    "evidence.evaluate": "Writes a run record to the file named by --out.",
    "selftest": "Runs a repository developer check, not an operator inspection.",
    "resources": "Streams JSON lines; bounded sampling is not offered.",
    "stop": "Stops a service.",
    "guarded.run": "Runs a serving trial.",
    "guarded.stop": "Stops a serving trial.",
    "guarded.reconcile": "Retires a service locator.",
    "job.list": "Controller job history is private to the operator.",
    "job.show": "Controller job records are private to the operator.",
    "job.follow": "A recorded operation result can contain private data.",
    "job.cancel": "Requests interruption of a controller job.",
}

# Each description says what the tool does, then where it reads and what it
# may save. The fixed preview flags and the separate allowlist test, not the
# descriptions or annotations, prevent service and file changes.
TOOLS = (
    read("contract", "Returns this Stack's integration contract: operations and output forms, supported schema "
         "versions, error codes and exit statuses. Contacts no node and saves nothing."),
    read("spec.example", "Returns an example draft with defaults for the requested geometry. "
         "Contacts no node and saves nothing.",
         arguments=(number("nodes", 1, 1024, "Number of serving nodes for the example."),
                    number("schema_version", 1, 2, "Draft schema version."))),
    read("spec.freeze", "Compiles a draft and manifest inputs into an immutable serving spec. "
         "Reads the named local files and saves nothing.",
         arguments=(path("draft", "Absolute path of the draft JSON file.", required=True),
                    Argument("manifests", "manifest_inputs", "For draft schema 1, one absolute file path. For "
                             "schema 2, give each manifest as NAME=FILE with an absolute path.",
                             required=True, flag="--manifest"))),
    read("spec.verify", "Validates a local serving spec and returns it. Reads the named file and saves nothing.",
         arguments=(path("file", "Absolute path of the spec JSON file.", required=True),)),
    read("spec.show", "Returns the contents of a local serving spec. Reads the named file and saves nothing.",
         arguments=(path("file", "Absolute path of the spec JSON file.", required=True),
                    Argument("historical", "flag", "Also accept a historical spec.", flag="--historical"))),
    read("spec.compare", "Compares the recipes in two local serving specs. Reads the named files and saves nothing.",
         arguments=(path("before", "Absolute path of the first spec JSON file.", required=True),
                    path("after", "Absolute path of the second spec JSON file.", required=True))),
    read("policy.show", "Returns the selected baseline policy, its gates and its digest. "
         "Contacts no node and saves nothing.",
         arguments=(Argument("policy", "choice", "The supported baseline policy.", required=True,
                             choices=("baseline-v1", "baseline-v2")),)),
    read("evidence.verify", "Verifies a run's evidence and its binding to the supplied spec. "
         "Reads the named local files and referenced evidence and saves nothing.",
         arguments=(REQUIRED_SPEC_FILE, path("run", "Absolute path of the run record.", required=True),
                    path("evidence_root", "Absolute directory of the run's evidence; defaults to its directory."))),
    read("evidence.summary", "Summarizes verified evidence and an optional archive observation. "
         "Reads the named local files and referenced evidence and saves nothing.",
         arguments=(REQUIRED_SPEC_FILE, path("run", "Absolute path of the run record.", required=True),
                    path("evidence_root", "Absolute directory of the run's evidence; defaults to its directory."),
                    path("archive_observation", "Absolute path of a saved archive observation."))),
    read("contribution.verify", "Verifies the contents and publication privacy of a prepared contribution. "
         "Reads files in the named package and saves nothing.",
         arguments=(path("package", "Absolute path of the package directory.", required=True),)),
    read("privacy.check", "Checks a publication tree for private information. "
         "Reads files in the named directory or Git checkout and saves nothing.",
         arguments=(path("root", "Absolute path of the directory or Git checkout.", required=True),
                    Argument("staged", "flag", "Check the Git index rather than the checked-out files.",
                             flag="--staged"))),
    read("privacy.commits", "Checks a Git commit range for private information in commit metadata. "
         "Reads the named local Git checkout and saves nothing.",
         arguments=(path("root", "Absolute path of the Git checkout.", required=True),
                    Argument("range", "text", "A non-empty Git revision range, for example BASE..HEAD.",
                             required=True, flag="--range"))),
    read("start", "Checks start prerequisites without launching or replacing a service or staging an image. "
         "Reads the selected spec and checks serving nodes. May refresh saved model-file verification records.",
         arguments=(*IMAGE_ARGS, path("override_file", "Absolute path of an execution override JSON file."),
                    path("memory_estimate_file", "Absolute path of the spec's memory estimate."),
                    Argument("memory_estimate_id", "sha256", "Require this reviewed memory estimate digest.",
                             flag="--memory-estimate-id"),
                    Argument("verbose", "flag", "Return full CLI diagnostics where available.", flag="--verbose")),
         fixed_flags=("--dry-run",), saves=VERIFICATION_RECORDS),
    read("observe", "Verifies a recorded service's actual recipe, configuration and prepared files across its "
         "serving nodes. May refresh saved model-file verification records.",
         arguments=(SPEC, Argument("service_id", "sha256", "The ID of the recorded service.", flag="--service-id"),
                    NODE, FULL, VERIFY_JOBS), selections=(("spec_id",), ("service_id",)),
         saves=VERIFICATION_RECORDS),
    read("status", "Reads the service for a spec on its serving nodes. May refresh saved model-file verification "
         "records or, if observation fails, probe all confirmed nodes and save the controller's inventory.",
         arguments=(REQUIRED_SPEC, SPEC_FILE, NODE), saves=VERIFICATION_RECORDS + " or controller inventory"),
    read("logs", "Reads a bounded number of recent log lines from the spec's containers, including exited "
         "containers, on the selected serving nodes. Saves nothing.", form="text",
         arguments=(REQUIRED_SPEC, NODE, number("rank", 0, 1023, "Only the container at this rank; single-node is 0."),
                    number("tail", 1, 1000, "Lines per container. The CLI defaults to 200."))),
    read("memory.verify", "Validates a memory estimate against its serving spec. Reads the named local files "
         "and saves nothing.",
         arguments=(path("file", "Absolute path of the memory estimate.", required=True), REQUIRED_SPEC_FILE,
                    Argument("estimate_id", "sha256", "Require this memory estimate digest.", flag="--estimate-id"))),
    read("model.acquire", "Previews acquiring or reusing a snapshot. Checks confirmed nodes and, as needed, "
         "reads archive manifests and asks the Hugging Face Hub for source metadata. "
         "Downloads no model files and saves nothing.",
         arguments=(SPEC, SPEC_FILE, MANIFEST, SNAPSHOT, NODE, FULL,
                    Argument("model_id", "text", "Upstream model repository, as ORG/NAME.", flag="--model-id"),
                    Argument("model_commit", "text", "Upstream Git commit or ref to resolve for the plan.",
                             flag="--model-commit")), fixed_flags=("--plan",),
         selections=(*SNAPSHOT_SOURCE, ("model_id", "model_commit"))),
    read("model.prepare", "Previews how the selected spec's model files could be prepared. Checks home, "
         "serving nodes, copy routes and capacity. Copies no files and saves nothing.",
         arguments=(*MODEL_SELECTION_ARGS, FULL, Argument("adopt_unrecorded", "flag",
                    "Include possible adoption of an existing matching folder in the preview.",
                    flag="--adopt-unrecorded")), fixed_flags=("--plan",), selections=MODEL_SPEC),
    read("model.info", "Inspects the selected spec's prepared files and home across the needed nodes. "
         "May refresh saved model-file verification records.",
         arguments=MODEL_INSPECTION_ARGS, selections=MODEL_SPEC, saves=VERIFICATION_RECORDS),
    read("model.restore", "Previews restoring a snapshot from the configured archive location. Checks confirmed "
         "nodes and the archive location. Restores no files and saves nothing.",
         arguments=(SPEC, SPEC_FILE, MANIFEST, SNAPSHOT, NODE, FULL),
         fixed_flags=("--plan",), selections=SNAPSHOT_SOURCE),
    read("model.archive.verify", "Verifies model files against their manifests in the configured archive "
         "location. Reads the archive and saves nothing.",
         arguments=(SPEC, SPEC_FILE, MANIFEST, SNAPSHOT), selections=SNAPSHOT_SOURCE),
    read("guarded.template", "Returns a serving guard template; does not run the entrypoint. "
         "Contacts no node and saves nothing.",
         arguments=(Argument("entrypoint_json", "text", "A JSON array of strings for the pinned image entrypoint.",
                             required=True, flag="--entrypoint-json"),
                    number("min_host_available_bytes", 8 * 1024**3, 128 * 1024**3, "Minimum available host bytes."),
                    number("startup_timeout_seconds", 10, 14400, "Maximum startup time."),
                    number("timeout_seconds", 10, 21600, "Maximum whole-session time."),
                    number("max_host_swap_growth_bytes", 0, 256 * 1024**2, "Maximum host swap growth in bytes."))),
    read("guarded.validate", "Checks the serving guard in a local spec against the installed program. "
         "Reads the spec and saves nothing.", arguments=(REQUIRED_SPEC_FILE,)),
    read("image.check", "Checks the pinned image on the selected confirmed serving nodes. Saves nothing.",
         arguments=IMAGE_ARGS),
    read("image.stage", "Previews staging the pinned image by copying it from this machine. "
         "Checks the selected confirmed serving nodes. Stages or pulls no image and saves nothing.",
         arguments=IMAGE_ARGS, fixed_flags=("--plan",)),
    read("models.list", "Lists published specs with their saved file and archive observations and the age of "
         "each saved check. Reads saved records only, contacts no node, and saves nothing.", form="document"),
    read("models.show", "Returns one catalog spec in detail: identity, image, engine arguments, home, prepared "
         "copies and blockers, with the saved state of its files and archive and the age of each saved check. "
         "Reads saved records only, contacts no node, and saves nothing.", form="document", arguments=(REQUIRED_SPEC,)),
    read("model.check", "Checks a spec's managed model files on its nodes and its configured archive. Saves a "
         "catalog observation and may refresh model-file verification records and storage-menu freshness. "
         "A full check can also save archive verification.", arguments=MODEL_INSPECTION_ARGS, selections=MODEL_SPEC,
         saves="a catalog observation, verification records and storage-menu freshness"),
    read("model.budget", "Checks prepared-copy disk usage and headroom on all confirmed nodes. "
         "May save the controller's storage budget observation.", saves="a storage budget observation"),
    read("model.files", "Lists managed model-file locations and container references on all confirmed nodes. "
         "Does not hash model files or save records."),
    read("inventory", "Lists all Docker containers, service details, and memory on confirmed nodes. "
         "Saves the inventory on the controller.", form="document", saves="the controller inventory"),
    read("doctor", "Checks this machine, confirmed nodes and the catalog. May contact the local serving API "
         "and the Hugging Face Hub for diagnostics. Saves nothing.", form="document"),
    read("topology.show", "Returns saved membership and fabric. Exit status 1 with a document indicates "
         "missing or invalid membership. Reads saved records only, contacts no node, and saves nothing.",
         form="document"),
    read("topology.check", "Checks each confirmed node and the links between them. Saves nothing.",
         form="document"),
    read("topology.detect", "Discovers nodes and fabric without changing membership or SSH trust. "
         "May save the cluster changes record when there is valid saved membership.",
         form="document", saves="the cluster changes record"),
    read("ssh-trust.check", "Checks recorded SSH identity on confirmed control and fabric addresses. "
         "Contacts those nodes and saves nothing.", form="document"),
    read("configure.archive-root.show", "Reports the configured archive location and its access status. "
         "Reads local settings and checks access to that location. Saves nothing.", form="document"),
    Tool(name="pulsar_mcp_server_info", action="server_info",
         description="Names the pulsar file this server runs and returns that Stack's integration contract, so "
                     "that you can confirm it is the Stack you mean to use. Reaches nothing and saves nothing."),
    Tool(name="pulsar_command_get", action="command_get", own_arguments=(COMMAND_ID_ARGUMENT, WAIT_SECONDS),
         description="Waits up to wait_seconds for a running command, then returns its result, or state running "
                     "if it has not ended. A result is returned once; after that its command_id is unknown. "
                     "Starts nothing."),
    Tool(name="pulsar_command_cancel", action="command_cancel", own_arguments=(COMMAND_ID_ARGUMENT,),
         description="Cancels a running command: it gets SIGTERM, and the answer comes when it has ended, with "
                     "state cancelled and what the command printed. A command that does not end within the "
                     "grace period is killed, and diagnostics says so. Cancellation does not roll back "
                     "observations or verification records the CLI already saved."),
    Tool(name="pulsar_command_list", action="command_list",
         description="Lists the commands this server holds: those still running, and those that ended and whose "
                     "result pulsar_command_get has not returned yet. Starts nothing."),
)
