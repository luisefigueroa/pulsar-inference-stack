"""Read-only node collection, including partial observations and process ownership."""
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
from socketserver import UnixStreamServer
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from scripts import inventory_node as node


@patch.dict("os.environ", PULSAR_INVENTORY_DOCKER_CLI="1")
class NodeSample(unittest.TestCase):
    def test_local_docker_outage_skips_gpu_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gpu = root / "gpu"
            gpu.write_text('#!/bin/sh\ntouch "$0.called"\n')
            gpu.chmod(0o700)
            result = subprocess.run([sys.executable, node.__file__, "--local", "false", str(gpu)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Docker is unavailable", result.stderr)
            self.assertFalse((root / "gpu.called").exists())

    def test_unrelated_container_state_does_not_hide_observed_services(self):
        data = {"Id": "b", "Name": "/builder", "Config": {"Image": "builder"}, "State": {"Status": "paused"}}
        self.assertEqual(node.container_record(data)["status"], "paused")
        data["State"] = {}
        self.assertEqual(node.container_record(data)["status"], "unknown")
        data["Config"]["Image"] = "vllm"
        with self.assertRaises((ValueError, KeyError)):
            node.container_record(data)

    def test_collects_service_details_and_summarizes_every_other_container(self):
        managed = {"Id": "a", "Name": "/model", "Config": {"Image": "engine", "Cmd": [],
                   "Labels": {"io.pulsar.gb10.managed": "true", "unrelated": "ignored"}},
                   "State": {"Running": True, "Status": "running"}}
        other = dict(managed, Id="b", Name="/builder", Config={"Image": "builder", "Cmd": []})
        responses = {
            ("smi", "--query-compute-apps=pid,process_name,used_gpu_memory",
             "--format=csv,noheader,nounits"): "45, engine, 13 MiB\n90, training, [N/A]\n",
            ("docker", "info"): "ok",
            ("docker", "ps", "-aq"): "a\nb\nc\nd",
            ("docker", "inspect", "c"): json.dumps([dict(other, Id="c", Name="/compiler", State={"Running": False, "Status": "exited"})]),
            ("docker", "inspect", "d"): json.dumps([dict(other, Id="d", Name="/vllm-test")]),
            ("docker", "top", "d", "-eo", "pid"): "PID\n",
            ("docker", "inspect", "a"): json.dumps([managed]),
            ("docker", "inspect", "b"): json.dumps([other]),
            ("docker", "top", "a", "-eo", "pid"): "PID\n45\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            meminfo = Path(directory) / "meminfo"
            meminfo.write_text("MemAvailable: 524288 kB\nMemTotal: 1048576 kB\n")
            with patch.object(node, "output", side_effect=lambda *args: responses[args]):
                sample = node.collect("docker", "smi", meminfo)
            self.assertEqual((sample["mem_available_gib"], sample["mem_total_gib"]), (0.5, 1))
            self.assertEqual(sample["docker_status"], "ok")
            container, vllm = sample["containers"]
            self.assertEqual(vllm["id"], "d")
            self.assertEqual(sample["other_containers"], [
                dict(id="b", name="builder", image="builder", status="running"),
                dict(id="c", name="compiler", image="builder", status="exited"),
            ])
            self.assertEqual(container["id"], "a")
            self.assertEqual(container["host_pids"], [45])
            self.assertEqual(container["labels"], {"io.pulsar.gb10.managed": "true"})
            self.assertEqual([(row["pid"], row["used_memory_mib"]) for row in sample["gpu_processes"]],
                             [(45, 13), (90, None)])

            # A container disappearing between listing and inspection makes the node incomplete.
            responses["docker", "inspect", "b"] = None
            with patch.object(node, "output", side_effect=lambda *args: responses[args]):
                incomplete = node.collect("docker", "smi", meminfo)
            self.assertEqual(incomplete["docker_status"], "incomplete")
            self.assertEqual(incomplete["containers"], [container])

    def test_remote_docker_outage_keeps_independent_gpu_and_memory_readings(self):
        def output(tool, *args):
            return None if tool == "docker" else "45, engine, 13 MiB\n"
        with tempfile.TemporaryDirectory() as directory:
            meminfo = Path(directory) / "meminfo"
            meminfo.write_text("MemAvailable: 524288 kB\n")
            with patch.object(node, "output", side_effect=output):
                sample = node.collect("docker", "smi", meminfo)
        self.assertEqual(sample["docker_status"], "unavailable")
        self.assertEqual(sample["mem_available_gib"], 0.5)
        self.assertEqual([row["pid"] for row in sample["gpu_processes"]], [45])

    def test_incomplete_process_list_is_unknown_and_header_only_is_empty(self):
        for result, expected in ((None, None), ("", None), ("PID\n42\n?\n", None), ("PID\n", [])):
            with self.subTest(result=result), patch.object(node, "output", return_value=result):
                self.assertEqual(node.host_pids("docker", "container"), expected)

    def test_incomplete_or_malformed_process_data_cannot_be_used_as_a_successful_node_reading(self):
        sample = dict(docker_status="ok", containers=[], gpu_processes=[], mem_available_gib=12, mem_total_gib=24)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample"
            path.write_text(json.dumps(sample))
            self.assertEqual(node.read_sample(path), sample)
            for bad in (dict(sample, containers=None), dict(sample, gpu_processes=[{"pid": 10}]),
                        dict(sample, mem_available_gib=-1)):
                with self.subTest(bad=bad):
                    path.write_text(json.dumps(bad))
                    with self.assertRaises((ValueError, KeyError)):
                        node.read_sample(path)


class EngineHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append(self.path)
        reply = self.server.replies.get(self.path, 404)
        if isinstance(reply, bytes):  # Literal HTTP for framing and truncation tests.
            self.close_connection = True
            self.wfile.write(reply)
            return
        if reply == "stall":
            self.rfile.read()  # The client's timeout closes the connection.
            return
        status = reply if isinstance(reply, int) else 200
        body = json.dumps(reply).encode() if status == 200 else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # A zero-length response is complete at the end of the headers.
        # The client can close the socket as soon as it receives them.
        if body:
            self.wfile.write(body)


class SocketSample(unittest.TestCase):
    """Both readers see the same synthetic node. Never use a system socket or executable."""

    first, second = "a" * 64, "b" * 64
    listing = "/v1.51/containers/json?all=1"
    inspect = f"/v1.51/containers/{first}/json"
    other = f"/v1.51/containers/{second}/json"
    top = f"/v1.51/containers/{first}/top?ps_args=-eo%20pid"
    gpu = "45, engine, 13 MiB\n90, training, [N/A]\n"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.meminfo = self.root / "meminfo"
        self.meminfo.write_text("MemAvailable: 524288 kB\nMemTotal: 1048576 kB\n")
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": str(self.root)}, clear=True))
        address = str(self.root / "docker.sock")
        self.enterContext(patch.object(node, "DOCKER_SOCKET", address))
        self.server = self.enterContext(UnixStreamServer(address, EngineHandler))
        self.server.calls = []
        errors = []
        self.server.handle_error = lambda *_: errors.append(sys.exc_info()[1])
        self.addCleanup(self.assertEqual, errors, [])
        self.server.replies = self.replies = {
            "/version": {"MinAPIVersion": "1.24", "ApiVersion": "1.51"},
            "/v1.51/info": {},
            self.listing: [{"Id": self.first}, {"Id": self.second}],
            self.inspect: {"Id": self.first, "Name": "/model",
                           "Config": {"Image": "engine", "Cmd": ["serve"], "Env": ["DO_NOT_COPY"],
                                      "Labels": {"io.pulsar.gb10.managed": "true", "other": "DO_NOT_COPY"}},
                           "State": {"Running": True, "Status": "running"}},
            self.top: {"Titles": ["PID"], "Processes": [["45"], ["46"]]},
            self.other: {"Id": self.second, "Name": "/builder", "Config": {"Image": "builder", "Cmd": None, "Labels": None},
                         "State": {"Running": False, "Status": "exited"}},
        }
        thread = Thread(target=self.server.serve_forever, args=(.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def sample(self, *, local=False):
        def gpu_only(tool, *args):
            self.assertEqual(tool, "nvidia-smi", "unexpected Docker CLI invocation")
            return self.gpu
        with patch.object(node, "output", side_effect=gpu_only):
            return node.collect(meminfo=self.meminfo, local=local)

    def test_complete_document_matches_cli_in_list_order_without_docker_processes(self):
        third, fourth = "c" * 64, "d" * 64
        self.replies[self.listing].extend([{"Id": third}, {"Id": fourth}])
        self.replies[f"/v1.51/containers/{third}/json"] = dict(
            self.replies[self.other], Id=third, Name="/vllm-exited")
        self.replies[f"/v1.51/containers/{fourth}/json"] = dict(
            self.replies[self.other], Id=fourth, Name="/worker", Config={"Cmd": ["--model", "x"]},
            State={"Running": True})
        self.replies[f"/v1.51/containers/{fourth}/top?ps_args=-eo%20pid"] = {"Titles": ["PID"], "Processes": None}
        ids = (self.first, self.second, third, fourth)
        commands = {
            ("docker", "info"): "ok", ("docker", "ps", "-aq"): "\n".join(ids),
            ("docker", "top", self.first, "-eo", "pid"): "PID\n45\n46\n",
            ("docker", "top", fourth, "-eo", "pid"): "PID\n",
            **{("docker", "inspect", ident): json.dumps([self.replies[f"/v1.51/containers/{ident}/json"]])
               for ident in ids},
        }
        def cli(*args):
            return self.gpu if args[0] == "nvidia-smi" else commands[args]
        with patch.dict(os.environ, PULSAR_INVENTORY_DOCKER_CLI="1"), patch.object(node, "output", side_effect=cli):
            expected = node.collect(meminfo=self.meminfo)
        self.assertEqual(expected["docker_status"], "ok")
        self.assertEqual(self.server.calls, [])
        sample = self.sample()
        self.assertEqual(sample, expected)
        self.assertEqual(self.server.calls, list(self.replies))
        self.assertNotIn("DO_NOT_COPY", json.dumps(sample))
        path = self.root / "sample.json"
        path.write_text(json.dumps(sample))
        self.assertEqual(node.read_sample(path), expected)

    def test_standalone_stdin_collector_uses_only_the_fixture_socket_and_keeps_exit_codes(self):
        # Redirect the node's sole socket to the fixture before running the shipped file.
        prelude = """
import os, socket
class FixtureSocket(socket.socket):
    def connect(self, address):
        if self.family != socket.AF_UNIX or address != "/var/run/docker.sock":
            raise AssertionError("unexpected socket")
        super().connect(os.environ["FIXTURE_SOCKET"])
socket.socket = FixtureSocket
"""
        source = prelude + Path(node.__file__).read_text()
        gpu = self.root / "nvidia-smi"
        gpu.write_text('#!/bin/sh\necho "45, engine, 13 MiB"\n')
        gpu.chmod(0o700)
        def probe(*args):
            return subprocess.run([sys.executable, "-", *args, "docker", "nvidia-smi", str(self.meminfo)],
                                  env=dict(os.environ, FIXTURE_SOCKET=node.DOCKER_SOCKET), cwd=self.root,
                                  input=source, capture_output=True, text=True, timeout=10)
        result = probe()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertNotIn("DO_NOT_COPY", result.stdout)
        self.assertEqual(json.loads(result.stdout)["docker_status"], "ok")
        self.replies[self.other] = 404
        result = probe()
        self.assertEqual((result.returncode, json.loads(result.stdout)["docker_status"]), (0, "incomplete"))
        result = probe("--local")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("container inventory failed", result.stderr)
        self.replies["/version"] = 500
        result = probe("--local")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Docker is unavailable", result.stderr)

    def test_api_negotiation_and_chunked_empty_list(self):
        for high, selected in (("1.40", "1.40"), ("1.57", "1.51")):
            with self.subTest(high=high):
                self.replies["/version"]["ApiVersion"] = high
                self.replies[f"/v{selected}/info"] = {}
                path = f"/v{selected}/containers/json?all=1"
                self.replies[path] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n[]\r\n0\r\n\r\n"
                sample = self.sample()
                self.assertEqual((sample["docker_status"], sample["containers"]), ("ok", []))
                self.assertEqual(self.server.calls[-1], path)

    def test_no_common_api_version_uses_cli_before_observing_any_containers(self):
        for low, high in (("1.12", "1.39"), ("1.52", "1.57")):
            with self.subTest(low=low):
                self.replies["/version"] = {"MinAPIVersion": low, "ApiVersion": high}
                self.server.calls.clear()
                with patch.object(node, "output", return_value="") as output:
                    self.assertEqual(node.collect(meminfo=self.meminfo)["docker_status"], "ok")
                self.assertEqual(self.server.calls, ["/version"])
                self.assertEqual([call.args[:2] for call in output.call_args_list if call.args[0] == "docker"],
                                 [("docker", "info"), ("docker", "ps")])

    def test_daemon_outage_and_bad_version_keep_only_independent_readings(self):
        for path, reply in (("/v1.51/info", 403), ("/version", 500), ("/version", {}),
                            ("/version", {"MinAPIVersion": "1.44", "ApiVersion": "1.43"}),
                            ("/version", {"MinAPIVersion": "1.24", "ApiVersion": "1.50/invalid"})):
            with self.subTest(reply=reply), patch.dict(self.replies, {path: reply}):
                remote = self.sample()
                self.assertEqual(remote["docker_status"], "unavailable")
                self.assertEqual(remote["mem_available_gib"], 0.5)
                self.assertEqual(len(remote["gpu_processes"]), 2)
                with patch.object(node, "output", side_effect=AssertionError("must skip GPU and Docker CLI")):
                    local = node.collect(meminfo=self.meminfo, local=True)
                self.assertEqual(local, dict(remote, gpu_processes=[]))
        with patch.object(node, "DOCKER_SOCKET", str(self.root / "absent")):
            self.assertEqual(self.sample()["docker_status"], "unavailable")

    def test_bad_list_and_http_errors_cannot_claim_empty_inventory(self):
        for reply in ({}, None, [{}], [{"Id": "../x"}], [{"Id": self.first}, {"Id": self.first}],
                      500, 301, b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n[]",
                      b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n["):
            with self.subTest(reply=reply):
                self.replies[self.listing] = reply
                self.assertEqual(self.sample()["docker_status"], "incomplete")
        with patch.object(node, "MAX_RESPONSE_BYTES", 128):
            self.replies[self.listing] = b"HTTP/1.1 200 OK\r\nContent-Length: 258\r\n\r\n[]" + b" " * 256
            self.assertEqual(self.sample()["docker_status"], "incomplete")
        with patch.object(node, "DOCKER_TIMEOUT", .2):
            self.replies[self.listing] = "stall"
            self.assertEqual(self.sample()["docker_status"], "incomplete")

    def test_missing_malformed_or_wrong_inspection_retains_previous_rows_without_retry(self):
        for reply in (404, {}, None, self.replies[self.inspect],
                      dict(self.replies[self.other], Name="/"), dict(self.replies[self.other], Config={"Image": []}),
                      dict(self.replies[self.other], Config=None), dict(self.replies[self.other], Config=[]),
                      dict(self.replies[self.other], Config={"Labels": []}),
                      dict(self.replies[self.other], Config={"Labels": {"io.pulsar.gb10.managed": []}}),
                      dict(self.replies[self.other], Config={"Cmd": {"--model": "x"}}),
                      dict(self.replies[self.other], Name="/vllm", State={"Running": "false"})):
            with self.subTest(reply=reply):
                self.replies[self.other] = reply
                sample = self.sample()
                self.assertEqual(sample["docker_status"], "incomplete")
                self.assertEqual([row["id"] for row in sample["containers"]], [self.first])
                self.assertEqual(sample["other_containers"], [])

    def test_unknown_pid_ownership_does_not_hide_later_containers(self):
        for reply in (404, 500, {"Titles": ["PID"]}, {"Titles": ["UID"], "Processes": []},
                      {"Titles": ["PID"], "Processes": [["45"], ["?"]]},
                      {"Titles": ["PID"], "Processes": [[42]]}, {"Titles": ["PID"], "Processes": "45"}):
            with self.subTest(reply=reply):
                self.replies[self.top] = reply
                sample = self.sample()
                self.assertEqual(sample["docker_status"], "ok")
                self.assertIsNone(sample["containers"][0]["host_pids"])
                self.assertEqual(sample["other_containers"][0]["id"], self.second)

    def test_custom_docker_connections_and_commands_never_contact_default_socket(self):
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_API_VERSION", "DOCKER_CUSTOM_HEADERS",
                    "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "override"}):
                self.assertFalse(node.use_docker_socket("docker"))
        self.assertFalse(node.use_docker_socket("injected"))
        directory = self.root / ".docker"
        directory.mkdir()
        for text in ('{"currentContext":"elsewhere"}', '{"HttpHeaders":{"X-Name":"test"}}', '[]', '{'):
            with self.subTest(text=text):
                (directory / "config.json").write_text(text)
                self.assertFalse(node.use_docker_socket("docker"))
                with patch.dict(os.environ, DOCKER_CONFIG=str(directory), HOME=str(self.root / "unused")):
                    self.assertFalse(node.use_docker_socket("docker"))
        (directory / "config.json").write_text('{"currentContext":"default"}')
        self.assertTrue(node.use_docker_socket("docker"))
        self.assertEqual(self.server.calls, [])

    def test_timing_shim_looks_through_to_the_actual_command(self):
        shim = self.root / "scripts/trace-shims/docker"
        shim.mkdir(parents=True)
        (shim / "docker").touch(mode=0o700)
        with patch.dict(os.environ, _PULSAR_TRACE_DIR=str(self.root), PATH=f"{shim}:{self.root}"):
            self.assertTrue(node.use_docker_socket("docker"))
            (self.root / "docker").touch(mode=0o700)
            self.assertFalse(node.use_docker_socket("docker"))
