"""The MCP server's tool table: what is shipped, that it is read-only by construction,
and that the package keeps to itself.

The table's output forms are literals, because the package imports nothing
that knows the contract. These tests compare them with the contract.
"""
import ast
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mcp_server import __main__ as server, protocol, tool_table
from mcp_server.tool_table import Argument, Refused, Tool, operation_tool
from scripts import integration_contract

OPERATION_TOOLS = [tool for tool in tool_table.TOOLS if tool.operation]
SERVER_TOOLS = ["pulsar_mcp_server_info", "pulsar_command_get", "pulsar_command_cancel", "pulsar_command_list"]
# Every option a tool of the shipped table can put on a command line. Anything else fails.
ALLOWED_FLAGS = {
    "--adopt-unrecorded", "--after", "--archive-observation", "--before", "--draft", "--dry-run",
    "--entrypoint-json", "--estimate-id", "--evidence-root", "--file", "--full", "--historical", "--json",
    "--manifest", "--max-host-swap-growth-bytes", "--memory-estimate-file", "--memory-estimate-id",
    "--min-host-available-bytes", "--model-commit", "--model-id", "--node", "--nodes", "--override-file",
    "--package", "--placement-nodes", "--plan", "--range", "--rank", "--root", "--run", "--schema-version",
    "--service-id", "--snapshot", "--spec-file", "--staged", "--startup-timeout-seconds", "--tail",
    "--timeout-seconds", "--verbose", "--verification-jobs",
}
# Options no tool may ever produce: each one changes something, or takes away a check.
NEVER_PRODUCED = {"--yes", "--replace", "--pull-image", "--pull", "--export-tag", "--accept-memory-warn",
                  "--skip-preflight", "--follow", "--candidate", "--accept-new-host-keys", "--accept-key-change",
                  "--pull-if-stream-incomplete",
                  "--remove-missing", "--discard-unpromoted", "--out", "--manifest-out"}
SPEC = "0123456789abcdef" * 4
LIFECYCLE_PACKAGES = {"model_library", "release_spec", "serving_guard"}
PREVIEWS = {"start": "--dry-run", "model.acquire": "--plan", "model.prepare": "--plan",
            "model.restore": "--plan", "image.stage": "--plan"}
SAVING_TOOLS = {"start", "observe", "status", "model.info", "model.check", "model.budget",
                "inventory", "topology.detect"}
# These commands recognize --json in their common public wrapper; their
# command-specific help does not repeat it. That form is in the CLI contract.
WRAPPER_JSON_HELP = {"spec.example", "spec.freeze", "spec.verify", "spec.show", "spec.compare",
                     "evidence.verify", "evidence.summary", "contribution.verify", "privacy.check",
                     "privacy.commits", "start", "memory.verify", "guarded.template", "guarded.validate"}
EXCLUSIONS = {"spec.preview", "spec.plan", "flare.check", "evidence.measurement", "evidence.evaluate", "selftest", "resources", "stop",
              "guarded.run", "guarded.stop", "guarded.reconcile", "job.list", "job.show", "job.follow", "job.cancel"}


class ShippedTable(unittest.TestCase):
    def setUp(self):
        self.tools = {tool.name: tool for tool in tool_table.TOOLS}
        self.contract = integration_contract.contract()

    def test_every_advertised_operation_has_one_tool_or_one_exclusion_with_a_reason(self):
        operations = [tool.operation for tool in OPERATION_TOOLS]
        self.assertEqual(len(operations), 38)
        self.assertEqual(len(operations), len(set(operations)))
        self.assertEqual(list(self.tools)[-4:], SERVER_TOOLS)
        self.assertEqual(len(self.tools), len(tool_table.TOOLS))  # No duplicate name can hide a tool.
        self.assertEqual([tool.action for tool in tool_table.TOOLS if tool.action],
                         ["server_info", "command_get", "command_cancel", "command_list"])
        self.assertEqual({tool.grant for tool in tool_table.TOOLS}, {"read"})
        excluded = tool_table.EXCLUDED_OPERATIONS
        self.assertEqual(set(excluded), EXCLUSIONS)
        self.assertTrue(all(isinstance(reason, str) and reason.strip() for reason in excluded.values()))
        self.assertTrue(set(operations).isdisjoint(excluded))
        self.assertEqual(set(operations) | set(excluded), set(self.contract["operations"]))

    def test_each_operation_tool_runs_an_operation_of_the_contract_in_its_output_form(self):
        outputs = self.contract["operation_outputs"]
        for tool in OPERATION_TOOLS:
            with self.subTest(tool=tool.name):
                self.assertIn(tool.operation, self.contract["operations"])
                self.assertEqual(tool.output_form, outputs[tool.operation]["form"])
                self.assertEqual(" ".join(tool.command), tool.operation.replace(".", " "))
                self.assertEqual(tool.name, tool_table.tool_name(tool.operation, tool.fixed_flags))
        self.assertEqual(tool_table.tool_name("ssh-trust.check"), "pulsar_ssh_trust_check")
        self.assertEqual(list(server.CONTRACT_COMMAND), self.tools["pulsar_contract"].command_line({}))
        self.assertEqual(outputs["contract"]["form"], "envelope")

    def test_the_command_lines_are_fixed_and_json_is_added_by_the_table(self):
        self.assertEqual(self.tools["pulsar_contract"].command_line({}), ["contract", "--json"])
        self.assertEqual(self.tools["pulsar_topology_show"].command_line({}), ["topology", "show", "--json"])
        models_show = self.tools["pulsar_models_show"]
        values = models_show.checked_arguments({"spec_id": SPEC, "wait_seconds": 5})
        # wait_seconds is the server's; it never reaches a command line.
        self.assertEqual(models_show.command_line(values), ["models", "show", SPEC, "--json"])
        for tool in tool_table.TOOLS:
            names = {argument.name for argument in tool.all_arguments}
            self.assertFalse(names & {"json", "--json"}, tool.name)  # The caller cannot add or drop it.
            if tool.action:
                self.assertEqual((tool.command, tool.fixed_flags, tool.arguments, tool.flags()), ((), (), (), set()))

    def test_every_flag_a_tool_can_produce_is_on_the_allow_list(self):
        produced = set()
        for tool in tool_table.TOOLS:
            produced |= tool.flags()
        self.assertEqual(produced, ALLOWED_FLAGS)
        self.assertFalse(ALLOWED_FLAGS & NEVER_PRODUCED)
        for tool in tool_table.TOOLS:
            # No word of a command line starts with "-" but the listed flags.
            fixed = [*tool.command, *tool.fixed_flags]
            self.assertEqual({word for word in fixed if word.startswith("-")} - ALLOWED_FLAGS, set(), tool.name)

    def test_previews_cannot_drop_their_fixed_mode(self):
        self.assertEqual({tool.operation: tool.fixed_flags for tool in OPERATION_TOOLS if tool.fixed_flags},
                         {operation: (flag,) for operation, flag in PREVIEWS.items()})
        for tool in OPERATION_TOOLS:
            with self.subTest(tool=tool.name):
                self.assertFalse({argument.flag for argument in tool.arguments}
                                 & (set(PREVIEWS.values()) | {"--json"}))
                if tool.operation in PREVIEWS:
                    flag = PREVIEWS[tool.operation]
                    self.assertEqual(tool.command_line({})[-2:], [flag, "--json"])
                    with self.assertRaises(Refused):
                        tool.checked_arguments({flag[2:].replace("-", "_"): False})

    def test_only_a_tool_that_saves_and_ends_nothing_is_marked_read_only(self):
        hints = {tool["name"]: tool["annotations"] for tool in map(Tool.listed, tool_table.TOOLS)}
        self.assertEqual({tool.operation for tool in OPERATION_TOOLS if tool.saves}, SAVING_TOOLS)
        saving = {tool.name for tool in OPERATION_TOOLS if tool.operation in SAVING_TOOLS}
        saving.add("pulsar_command_cancel")
        for name in hints:
            expected = {"readOnlyHint": False, "destructiveHint": False} if name in saving else {"readOnlyHint": True}
            self.assertEqual(hints[name], expected, name)

    def test_each_tool_is_listed_with_a_closed_schema_of_its_arguments(self):
        listed = {tool.name: tool.listed() for tool in tool_table.TOOLS}
        for name, entry in listed.items():
            with self.subTest(tool=name):
                self.assertEqual(set(entry), {"name", "description", "inputSchema", "annotations"})
                self.assertRegex(entry["name"], r"^pulsar_[a-z_]+$")
                schema = entry["inputSchema"]
                self.assertEqual((schema["type"], schema["additionalProperties"]), ("object", False))
        wait = {"type": "number", "minimum": 0, "maximum": 240}
        schema = listed["pulsar_models_show"]["inputSchema"]
        self.assertEqual(list(schema["properties"]), ["spec_id", "wait_seconds"])
        self.assertEqual(schema["required"], ["spec_id"])
        self.assertEqual(schema["properties"]["spec_id"]["pattern"], "^[0-9a-f]{64}$")
        self.assertEqual({key: schema["properties"]["wait_seconds"][key] for key in wait}, wait)
        self.assertNotIn("required", listed["pulsar_contract"]["inputSchema"])
        self.assertEqual(list(listed["pulsar_command_get"]["inputSchema"]["properties"]), ["command_id", "wait_seconds"])
        self.assertEqual(listed["pulsar_command_cancel"]["inputSchema"]["required"], ["command_id"])
        self.assertEqual(listed["pulsar_command_list"]["inputSchema"]["properties"], {})
        self.assertEqual(listed["pulsar_mcp_server_info"]["inputSchema"]["properties"], {})
        self.assertEqual((tool_table.WAIT_SECONDS_DEFAULT, tool_table.WAIT_SECONDS_MINIMUM,
                          tool_table.WAIT_SECONDS_MAXIMUM), (60, 0, 240))

    def test_each_description_discloses_whether_it_saves_records(self):
        for tool in OPERATION_TOOLS:
            if tool.saves:
                self.assertRegex(tool.description, r"(?i)(saves? |refresh(es)? )", tool.name)
            else:
                self.assertRegex(tool.description, r"(?i)(saves? nothing|or save records)", tool.name)
        for tool in tool_table.TOOLS:
            self.assertNotRegex(tool.description, r"/home/|\d+\.\d+\.\d+\.\d+", tool.name)


class HelpDrift(unittest.TestCase):
    """Check each public help page alone so that it is a small CI test."""

    def check_help(self, tool):
        with tempfile.TemporaryDirectory() as fixture:
            cmd = [str(ROOT / "pulsar"), *tool.command, "--help"]
            # --help never runs the command, including for wrappers that share --json.
            if tool.operation in WRAPPER_JSON_HELP:
                cmd.append("--json")
            env = {"PATH": os.defpath, "HOME": fixture, "PYTHONDONTWRITEBYTECODE": "1",
                   "NO_COLOR": "1", "COLUMNS": "128", "PULSAR_SSH": "/bin/false", "PULSAR_DOCKER": "/bin/false"}
            result = subprocess.run(cmd, cwd=fixture, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"(?i)usage:")
        mentioned = set(re.findall(r"(?<![\w-])--[a-z][\w-]*", result.stdout))
        # Only the common JSON mode, already pinned in the contract, may be
        # absent from a particular command's argument help.
        if tool.operation in WRAPPER_JSON_HELP:
            mentioned.add("--json")
        self.assertEqual(tool.flags() - mentioned, set(), result.stdout)


def help_check(tool):
    def test(self):
        self.check_help(tool)
    return test


for _tool in OPERATION_TOOLS:
    setattr(HelpDrift, f"test_help_flags_{_tool.name}", help_check(_tool))


class ArgumentRules(unittest.TestCase):
    """The rules hold for any table. The entries here are test entries; none is shipped."""

    def tool(self, *arguments, **fields):
        return operation_tool("pulsar_fixture", "fixture", "fixture run", "envelope", "A test entry.",
                              arguments=arguments, **fields)

    def refused(self, tool, arguments, message):
        with self.assertRaises(Refused) as caught:
            tool.command_line(tool.checked_arguments(arguments))
        self.assertIn(message, str(caught.exception))

    def test_a_spec_id_is_64_lower_case_hexadecimal_characters(self):
        tool = self.tool(Argument("spec_id", "spec_id", "A spec.", required=True))
        self.assertEqual(tool.command_line(tool.checked_arguments({"spec_id": SPEC})), ["fixture", "run", SPEC, "--json"])
        for value in (SPEC[:63], SPEC + "0", SPEC.upper(), "g" * 64, SPEC[:12], "-" + SPEC[1:], SPEC + "\n",
                      " " + SPEC[1:], "", None, 7, [SPEC]):
            with self.subTest(value=value):
                self.refused(tool, {"spec_id": value}, "argument spec_id must be")

    def test_a_path_is_absolute(self):
        tool = self.tool(Argument("file", "path", "A file.", flag="--file"))
        self.assertEqual(tool.command_line(tool.checked_arguments({"file": "/fixture/spec.json"})),
                         ["fixture", "run", "--file", "/fixture/spec.json", "--json"])
        for value in ("spec.json", "./spec.json", "~/spec.json", "../spec.json", "", "-/x", "--yes", "/x\0y"):
            with self.subTest(value=value):
                self.refused(tool, {"file": value}, "argument file must")

    def test_a_number_has_a_range(self):
        tool = self.tool(Argument("jobs", "integer", "Jobs.", flag="--verification-jobs", minimum=1, maximum=8))
        self.assertEqual(tool.command_line(tool.checked_arguments({"jobs": 8})),
                         ["fixture", "run", "--verification-jobs", "8", "--json"])
        for value in (0, 9, -1, 10 ** 400, 2.0, 1.5, True, "3", None):
            with self.subTest(value=value):
                self.refused(tool, {"jobs": value}, "argument jobs must be")
        wait = tool_table.WAIT_SECONDS
        self.assertEqual([wait.checked(value) for value in (0, 0.25, 60, 240)], [0, 0.25, 60, 240])
        for value in (-1, -0.001, 240.5, float("inf"), float("nan"), True, "60"):
            with self.subTest(wait_seconds=value):
                with self.assertRaises(Refused):
                    wait.checked(value)
        # A number without a range, or with one that reaches below zero, cannot be written into a table.
        for limits in ({}, {"minimum": 1}, {"minimum": -5, "maximum": 5}, {"minimum": 3, "maximum": 2}):
            with self.assertRaises(ValueError):
                Argument("jobs", "integer", "Jobs.", flag="--jobs", **limits)

    def test_a_choice_is_one_of_its_listed_values(self):
        tool = self.tool(Argument("policy", "choice", "A policy.", choices=("baseline-v1", "baseline-v2")))
        self.assertEqual(tool.command_line(tool.checked_arguments({"policy": "baseline-v2"})),
                         ["fixture", "run", "baseline-v2", "--json"])
        for value in ("baseline-v3", "", "--yes", "BASELINE-V1", 1, None):
            with self.subTest(value=value):
                self.refused(tool, {"policy": value}, "argument policy must be")
        with self.assertRaises(ValueError):
            Argument("policy", "choice", "A policy.")

    def test_a_value_that_starts_with_a_dash_is_refused(self):
        tool = self.tool(Argument("node", "text", "A node.", flag="--node"),
                         Argument("name", "text", "A name."))
        self.assertEqual(tool.command_line(tool.checked_arguments({"node": "fixture-node-1", "name": "a b"})),
                         ["fixture", "run", "a b", "--node", "fixture-node-1", "--json"])
        for value in ("-", "--yes", "-n", "--node=fixture-node-2", "--", ""):
            for name in ("node", "name"):
                with self.subTest(name=name, value=value):
                    self.refused(tool, {name: value}, f"argument {name} must")

    def test_a_flag_is_true_or_false_and_fixed_flags_are_always_there(self):
        tool = self.tool(Argument("full", "flag", "Hash every file.", flag="--full"), fixed_flags=("--plan",))
        self.assertEqual(tool.command_line(tool.checked_arguments({"full": True})),
                         ["fixture", "run", "--full", "--plan", "--json"])
        for arguments in ({"full": False}, {}):
            self.assertEqual(tool.command_line(tool.checked_arguments(arguments)), ["fixture", "run", "--plan", "--json"])
        self.assertEqual(tool.flags(), {"--full", "--plan", "--json"})
        for value in ("true", 1, None, "--full"):
            self.refused(tool, {"full": value}, "argument full must be true or false")

    def test_manifest_inputs_repeat_the_flag_without_allowing_relative_paths_or_options(self):
        tool = self.tool(Argument("manifests", "manifest_inputs", "Manifest inputs.", flag="--manifest",
                                  required=True))
        self.assertEqual(tool.command_line(tool.checked_arguments({"manifests": ["/fixture/source.json"]})),
                         ["fixture", "run", "--manifest", "/fixture/source.json", "--json"])
        named = ["target=/fixture/source.json", "draft=/fixture/draft with space.json"]
        self.assertEqual(tool.command_line(tool.checked_arguments({"manifests": named})),
                         ["fixture", "run", "--manifest", named[0], "--manifest", named[1], "--json"])
        for value in ([], {}, [5], ["/a", "/b"], ["target=relative"], ["target="], ["=/x"], ["--yes=/x"],
                      ["target=/x", "target=/y"], ["/path\0invalid"]):
            with self.subTest(value=value):
                self.refused(tool, {"manifests": value}, "argument manifests must")

    def test_selected_operation_needs_one_complete_selector_before_the_cli_runs(self):
        tools = {tool.operation: tool for tool in OPERATION_TOOLS}
        observe = tools["observe"]
        acquire = tools["model.acquire"]
        prepare = tools["model.prepare"]
        self.refused(observe, {}, "select one of")
        self.refused(observe, {"service_id": "--yes"}, "must be a SHA-256 digest")
        self.refused(acquire, {"model_id": "example/model"}, "select one of")
        self.refused(prepare, {"spec_file": "relative.json"}, "absolute path")
        for tool, arguments, argv in (
            (observe, {"service_id": SPEC}, ["observe", "--service-id", SPEC, "--json"]),
            (acquire, {"model_id": "example/model", "model_commit": "main"},
             ["model", "acquire", "--model-id", "example/model", "--model-commit", "main", "--plan", "--json"]),
            (prepare, {"spec_file": "/fixture/spec.json", "adopt_unrecorded": True},
             ["model", "prepare", "--spec-file", "/fixture/spec.json", "--adopt-unrecorded", "--plan", "--json"]),
        ):
            with self.subTest(tool=tool.name):
                self.assertEqual(tool.command_line(tool.checked_arguments(arguments)), argv)

    def test_unknown_and_missing_arguments_are_refused(self):
        tool = self.tool(Argument("spec_id", "spec_id", "A spec.", required=True))
        self.refused(tool, {}, "argument spec_id is required")
        for name in ("yes", "--yes", "json", "node", "spec"):
            self.refused(tool, {"spec_id": SPEC, name: True}, f"unexpected argument {name}")

    def test_a_table_entry_that_makes_no_sense_cannot_be_written(self):
        with self.assertRaises(ValueError):
            Tool(name="pulsar_fixture", description="Neither an operation nor an action.")
        with self.assertRaises(ValueError):
            operation_tool("pulsar_fixture", "fixture", "fixture", "stream", "A stream is no result.")
        with self.assertRaises(ValueError):
            operation_tool("pulsar_fixture", "fixture", "fixture", "envelope", "Two arguments with one name.",
                           arguments=(Argument("wait_seconds", "text", "Taken."),))
        with self.assertRaises(ValueError):
            Argument("full", "flag", "A flag without its option.")
        with self.assertRaises(ValueError):
            Argument("full", "word", "An unknown kind.")


class ImportBoundary(unittest.TestCase):
    MODULES = ["mcp_server", "mcp_server.protocol", "mcp_server.tool_table", "mcp_server.commands",
               "mcp_server.supervisor", "mcp_server.__main__"]

    def test_importing_the_package_loads_no_lifecycle_code(self):
        program = ("import sys\n"
                   f"sys.path.insert(0, {str(ROOT)!r})\n"
                   f"import {', '.join(self.MODULES)}\n"
                   "print(sorted(name for name in sys.modules if name.split('.')[0] in "
                   "('model_library', 'release_spec', 'serving_guard', 'scripts')))\n"
                   "print(sorted(name for name in sys.modules if name.startswith('mcp_server')))\n")
        # -I: a clean interpreter, without this test's path or the person's settings; -B: no bytecode files.
        result = subprocess.run([sys.executable, "-I", "-B", "-c", program], capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(result.stderr, "")
        loaded, package = result.stdout.splitlines()
        self.assertEqual(loaded, "[]")
        self.assertEqual(package, str(sorted(self.MODULES)))

    def imports(self, path):
        """Every module a file imports, wherever in the file."""
        found = set()
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"{path.name}: a relative import")
                found.add(node.module)
        return found

    def test_the_package_imports_the_standard_library_itself_and_the_terminal_writer_only(self):
        files = sorted((ROOT / "mcp_server").glob("*.py"))
        self.assertEqual([path.name for path in files],
                         ["__init__.py", "__main__.py", "commands.py", "protocol.py", "supervisor.py", "tool_table.py"])
        for path in files:
            for module in sorted(self.imports(path)):
                top = module.split(".")[0]
                with self.subTest(file=path.name, module=module):
                    self.assertNotIn(top, LIFECYCLE_PACKAGES)
                    if top == "scripts":
                        # Help and error lines for people are printed with the shared writer, and by nothing else.
                        self.assertEqual((path.name, module), ("__main__.py", "scripts.terminal_format"))
                    elif top != "mcp_server":
                        self.assertIn(top, sys.stdlib_module_names)
        # The supervisor is run as a file: it imports nothing of the package either.
        self.assertFalse({module for module in self.imports(ROOT / "mcp_server/supervisor.py")
                          if module.startswith("mcp_server")})
        # The writer that the server borrows imports the standard library only.
        for module in self.imports(ROOT / "scripts/terminal_format.py"):
            self.assertIn(module.split(".")[0], sys.stdlib_module_names)

    def test_the_server_starts_no_thread_and_opens_no_listener(self):
        for path in sorted((ROOT / "mcp_server").glob("*.py")):
            modules = {module.split(".")[0] for module in self.imports(path)}
            self.assertFalse(modules & {"threading", "concurrent", "multiprocessing", "asyncio", "_thread",
                                        "socket", "socketserver", "http", "ssl"}, path.name)
        self.assertEqual(protocol.END_SIGNALS, tuple(__import__("signal").Signals[name]
                                                     for name in ("SIGINT", "SIGTERM", "SIGHUP")))


if __name__ == "__main__":
    unittest.main()
