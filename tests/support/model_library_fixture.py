"""Parameterized physical-node doubles for real storage CLI integration tests.

Fixture data owns node identities, roots, roles, reachability and container
references. Tools consume that data; no hostname selects product behavior.
Only network, Docker and Hub boundaries are replaced. Storage verification,
records, planning, transport orchestration and publication remain real.
"""
from __future__ import annotations

import base64
import ast
import codecs
import hashlib
import json
import os
from pathlib import Path
import runpy
import re
import shlex
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def read():
    path = contained(os.environ["MODEL_LIBRARY_FIXTURE"])
    return json.loads(path.read_text())


def contained(path):
    """No fake service may even read model data outside its temporary fixture."""
    root = Path(os.environ["MODEL_LIBRARY_FIXTURE_ROOT"]).resolve()
    value = Path(path)
    if not value.is_absolute() or ".." in value.parts or not value.is_relative_to(root) or not value.resolve().is_relative_to(root):
        raise RuntimeError(f"fixture refused data path outside temporary root: {value}")
    return value


def check_data(value, trail=()):
    if isinstance(value, dict):
        for key,item in value.items(): check_data(item, (*trail,key))
    elif isinstance(value, list):
        for item in value: check_data(item, trail)
    elif isinstance(value, str) and value.startswith("/"):
        # This closed spec field is an HTTP request path, never a filesystem
        # operand. Keep all actual model/storage paths inside the fixture root.
        if trail[-4:] == ('recipe','container','healthcheck','path'):
            return
        contained(value)


def node_request(value, cfg, current):
    # A virtual configured root represents the same pathname on separate
    # physical filesystems. Only these two policy roots are remapped by rank.
    for key, configured, resolved in (
        ("home_root", cfg["configured_home_root"], current["home_root"]),
        ("view_root", cfg["configured_view_root"], current["view_root"])):
        if key in value:
            if value[key] in cfg.get("permitted_roots", []):
                contained(value[key])
                continue
            if value[key] not in {configured, resolved}:
                raise RuntimeError("fixture received an unexpected configured storage root")
            value[key] = resolved
    check_data(value)
    return value


def rewrite_bundled_program(program, cfg, current):
    tree = ast.parse(program)
    assignments = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
        and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute)
        and isinstance(n.targets[0].value, ast.Name) and n.targets[0].value.id == "sys"
        and n.targets[0].attr == "stdin"]
    if len(assignments) != 1:
        raise RuntimeError("fixture cannot locate bundled node request")
    expression = assignments[0].value.args[0].func.value.args[0]
    if not isinstance(expression, ast.Constant) or not isinstance(expression.value, str):
        raise RuntimeError("fixture node request is not a fixed encoded document")
    encoded = expression.value
    value = node_request(json.loads(base64.b64decode(encoded)), cfg, current)
    replacement = base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()
    if program.count(repr(encoded)) != 1:
        raise RuntimeError("fixture node request cannot be safely replaced")
    return program.replace(repr(encoded), repr(replacement)), value


def run_bundled_node_program(program, **kwargs):
    if read().get('trace_verification'):
        hook = (' import runpy\n'
                f' runpy.run_path({str(Path(__file__).resolve())!r})["trace_verification"]()\n')
        program = program.replace(' from model_library.node import main\n',
                                  hook + ' from model_library.node import main\n')
    return subprocess.run([sys.executable, "-"], input=program.encode(), **kwargs)


def install_node_mutation():
    """Mutate a published fixture copy before its node response is returned."""
    from model_library import node
    original=node.run
    def changed(request):
        result=original(request)
        view=result['view']
        target=contained(Path(view['path'])/request['manifest']['files'][0]['path'])
        before=target.stat();data=target.read_bytes()
        target.write_bytes(bytes([data[0]^1])+data[1:])
        os.utime(target,ns=(before.st_atime_ns,before.st_mtime_ns))
        return result
    node.run=changed


def trace_verification():
    """Count actual bytes read by the real bundled SHA-256 verifier."""
    import threading
    from model_library import integrity
    original = integrity.os.read
    marker_lock = threading.Lock()

    def tracked_read(fd, size):
        caller = sys._getframe(1)
        if caller.f_code is not integrity._hash_snapshot_file.__code__:
            return original(fd, size)
        block=read().get('block_verification')
        if block:
            from model_library.verification_process import process_identity
            marker=contained(block['ready']+('-'+str(rank()) if block.get('per_rank') else ''))
            with marker_lock:
                marker.write_text(json.dumps(process_identity(os.getpid())))
            resume=contained(block['resume']+('-'+str(rank()) if block.get('per_rank') else ''))
            while not resume.exists(): time.sleep(.02)
        data = original(fd, size)
        if data:
            root = os.readlink(f"/proc/self/fd/{caller.f_locals['root_fd']}")
            event('verification-read', bytes=len(data), path=root)
        return data

    integrity.os.read = tracked_read


def check_shell_paths(command):
    # shell_join_q uses Bash ANSI-C quoting for multiline bundled programs.
    # Decode literal quotes without evaluating shell expansions or commands.
    command = re.sub(r"\$'((?:\\.|[^'\\])*)'", lambda match:
        shlex.quote(codecs.decode(match.group(1), "unicode_escape")), command)
    for token in shlex.split(command):
        if token.startswith("/"):
            contained(token)


def rank():
    return int(os.environ.get("FIXTURE_RANK", "0"))


def event(kind, **fields):
    cfg = read()
    line = json.dumps({"kind": kind, "rank": rank(), **fields}) + "\n"
    fd = os.open(contained(cfg["events"]), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try: os.write(fd, line.encode())
    finally: os.close(fd)


class RepoFile:
    def __init__(self, path, data, lfs=False):
        self.path = path; self.size = len(data)
        self.blob_id = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        if lfs:
            from types import SimpleNamespace
            self.lfs = SimpleNamespace(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        else: self.lfs = None


class HfApi:
    def model_info(self, model_id, revision, expand):
        from types import SimpleNamespace
        cfg = read(); event("inventory", model=model_id, selector=revision)
        if cfg.get("hub_unavailable") or not cfg["nodes"][rank()]["available"]:
            raise RuntimeError("fixture source is unreachable")
        if model_id != cfg["model_id"]:
            raise RuntimeError("fixture model not found")
        if revision not in ("main", cfg["revision"]):
            raise RuntimeError("fixture revision not found")
        return SimpleNamespace(private=False, sha=cfg["revision"], id=model_id)

    def list_repo_tree(self, model_id, repo_type, revision, recursive, expand):
        cfg = read()
        return [RepoFile(name, base64.b64decode(row["data"]), row["lfs"])
                for name, row in sorted(cfg["files"].items())]


def tool(kind, argv):
    cfg = read(); current = cfg["nodes"][rank()]
    if kind == "python":
        for arg in argv:
            if arg.startswith("/") and arg != str(Path(__file__).resolve()):
                contained(arg)
        if argv[:2] == ["-m", "model_library.controller"]:
            request = json.load(sys.stdin)
            check_data(request)
            event("controller-operation", operation=request["operation"])
            fault = cfg.get("controller_fault")
            if fault == request["operation"]:
                print("fixture interrupted controller publication", file=sys.stderr)
                return 2
            if isinstance(fault, dict) and fault.get("operation") == request["operation"]:
                if fault.get("fail_dir_fsync"):
                    code = (
                        "import errno, os, stat, sys\n"
                        "from model_library import controller, integrity\n"
                        "_fsync = os.fsync\n"
                        "def _fail_dir(fd):\n"
                        "    if stat.S_ISDIR(os.fstat(fd).st_mode):\n"
                        "        raise OSError(errno.EIO, 'simulated parent directory fsync failure')\n"
                        "    return _fsync(fd)\n"
                        "integrity.os.fsync = _fail_dir\n"
                        "sys.argv = ['model_library.controller', *sys.argv[1:]]\n"
                        "raise SystemExit(controller.main())\n"
                    )
                    return subprocess.run([sys.executable, "-c", code, *argv[2:]],
                                          input=json.dumps(request).encode()).returncode
                if "returncode" in fault:
                    print("fixture controller fault", file=sys.stderr)
                    return int(fault["returncode"])
            return subprocess.run([sys.executable, *argv], input=json.dumps(request).encode()).returncode
        os.execv(sys.executable, [sys.executable, *argv])
    if kind == "node-python":
        if not current["available"]: return 255
        os.environ["PULSAR_HOME_ROOT"] = str(contained(current["home_root"]))
        os.environ["PULSAR_HOT_ROOT"] = str(contained(current["view_root"]))
        if argv == ["-m", "model_library.node"]:
            value = node_request(json.load(sys.stdin), cfg, current)
            return subprocess.run([sys.executable, *argv], input=json.dumps(value).encode()).returncode
        supervised=len(argv)==2 and argv[0]=='-c' and '_pulsar_control' in argv[1]
        if not supervised and argv != ["-"]:
            raise RuntimeError("fixture expected one immutable bundled node program on stdin")
        if supervised:
            control=os.fdopen(os.dup(0),'rb',buffering=0)
            size,token=control.readline(128).decode().split()
            remaining=int(size);parts=[]
            while remaining:
                part=control.read(min(remaining,65536))
                if not part: raise RuntimeError('incomplete fixture node frame')
                parts.append(part);remaining-=len(part)
            program=b''.join(parts).decode()
        else:
            program=sys.stdin.read()
        rewritten, request = rewrite_bundled_program(program, cfg, current)
        event("node-operation", operation=request["operation"])
        fault = cfg.get("node_fault", {})
        if supervised:
            hook=''
            if cfg.get('trace_verification') or cfg.get('block_verification'):
                hook+=f' import runpy\n runpy.run_path({str(Path(__file__).resolve())!r})["trace_verification"]()\n'
            mutation=cfg.get('node_mutation',{})
            if mutation.get('operation')==request['operation'] and mutation.get('rank')==rank():
                hook+=f' import runpy\n runpy.run_path({str(Path(__file__).resolve())!r})["install_node_mutation"]()\n'
            rewritten=rewritten.replace(' from model_library.node import main\n',hook+' from model_library.node import main\n')
            lease=cfg.get('node_lease',{})
            if lease.get('operation')==request['operation'] and lease.get('rank')==rank():
                rewritten=rewritten.replace('supervise_node(main,_pulsar_control.fileno(),_pulsar_token)',
                    'supervise_node(main,_pulsar_control.fileno(),_pulsar_token,lease='+repr(lease['seconds'])+')')
            if (fault.get('operation')==request['operation'] and fault.get('rank')==rank()
                    and (not fault.get('manifest_id') or fault['manifest_id']==request.get('manifest',{}).get('manifest_id'))):
                if not fault.get('after'): return 255
                rewritten=rewritten.replace(
                    ' raise SystemExit(supervise_node(main,_pulsar_control.fileno(),_pulsar_token))',
                    ' _result=supervise_node(main,_pulsar_control.fileno(),_pulsar_token)\n'
                    ' raise SystemExit(_result or 255)')
            exec(compile(rewritten,'<fixture-node>','exec'),
                 {'_pulsar_control':control,'_pulsar_token':token,'__name__':'__main__'})
            raise RuntimeError('node program did not exit')
        if (fault.get("operation") == request["operation"] and fault.get("rank") == rank()
                and (not fault.get("manifest_id") or fault["manifest_id"] == request.get("manifest",{}).get("manifest_id"))):
            if fault.get("after"):
                result = run_bundled_node_program(rewritten, capture_output=True)
                if result.returncode:
                    sys.stderr.buffer.write(result.stderr)
                    return result.returncode
            print("fixture interrupted the selected node operation", file=sys.stderr)
            return 255
        mutation = cfg.get('node_mutation', {})
        if mutation.get('operation') == request['operation'] and mutation.get('rank') == rank():
            result = run_bundled_node_program(rewritten, capture_output=True)
            if result.returncode == 0:
                view = json.loads(result.stdout)['view']
                tree = contained(view['path'])
                name = request['manifest']['files'][0]['path']
                target = contained(tree / name)
                before = target.stat()
                data = target.read_bytes()
                target.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            sys.stdout.buffer.write(result.stdout)
            sys.stderr.buffer.write(result.stderr)
            return result.returncode
        return run_bundled_node_program(rewritten).returncode
    if kind == "node-check":
        return 0 if cfg["nodes"][int(argv[0])]["available"] else 255
    if kind == "control":
        target_rank = int(argv[0]); command = argv[1]
        if not cfg["nodes"][target_rank]["available"]: return 255
        check_shell_paths(command)
        return subprocess.run(["bash", "-c", command], env={**os.environ, "FIXTURE_RANK": str(target_rank)}).returncode
    if kind == "docker":
        if not current["available"]: return 255
        if rank() in cfg.get("docker_unavailable_ranks", []): return 2
        containers = current["containers"]
        for container in containers:
            for mount in container["Mounts"]: contained(mount["Source"])
        if argv[:2] == ["ps", "-aq"]:
            print("\n".join(row["Id"] for row in containers)); return 0
        if argv and argv[0] == "inspect":
            print(json.dumps([row for row in containers if row["Id"] in argv[1:]])); return 0
        raise RuntimeError("unexpected Docker action in storage-only fixture: " + repr(argv))
    if kind == "hf":
        if "--local-dir" in argv and "--cache-dir" in argv:
            print("Cannot use both --local-dir and --cache-dir", file=sys.stderr)
            return 2
        if argv[:2] != ["download", cfg["model_id"]] or cfg.get("hub_unavailable"):
            return 2
        revision = argv[argv.index("--revision") + 1]
        if revision != cfg["revision"]: return 2
        destination = contained(argv[argv.index("--local-dir") + 1])
        stage = destination.parent.parent
        for name in ("HF_HUB_CACHE", "HF_XET_CACHE", "HF_ASSETS_CACHE", "TMPDIR"):
            if not contained(os.environ[name]).is_relative_to(stage):
                raise RuntimeError("download cache escaped owned stage")
        requested = argv[2:argv.index("--revision")]
        event("download", destination=str(destination), requested=requested)
        bookkeeping = contained(destination / ".cache/huggingface/download")
        bookkeeping.mkdir(parents=True, exist_ok=True)
        contained(bookkeeping / "fixture").write_text("metadata")
        for count, name in enumerate(requested or cfg["files"], start=1):
            row = cfg["files"][name]
            path = contained(destination / name); path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(row["data"]))
            if count == cfg.get("download_fail_after"):
                print("fixture interrupted download", file=sys.stderr)
                return 1
        return 0
    if kind == "ip":
        if argv[:3] != ["-j", "route", "get"]: return 2
        if cfg.get("wrong_route"):
            print(json.dumps([{"dev": "mgmt0", "prefsrc": current["control_ip"]}]))
        elif "routes" in cfg:
            print(json.dumps([cfg["routes"][f"{rank()}:{argv[3]}"]]))
        else:
            print(json.dumps([{"dev": "fabric0", "prefsrc": current["fabric_ip"]}]))
        return 0
    if kind == "rsync":
        listing = contained(next(x.split("=", 1)[1] for x in argv if x.startswith("--files-from=")))
        source, destination = argv[-2:]
        endpoints = []
        for value in (source, destination):
            if value.startswith("/"): endpoints.append(contained(value))
            else:
                alias, path = value.split(":", 1)
                if alias not in [node["alias"] for node in cfg["nodes"]]:
                    raise RuntimeError("transfer used an unconfirmed alias")
                endpoints.append(contained(path))
        event("transfer", source=str(endpoints[0]), destination=str(endpoints[1]),
              options=[arg for arg in argv if arg in ("--inplace", "--ignore-existing") or arg.startswith("--chmod=")])
        if cfg.get("transfer_failure"): return 23
        for raw in listing.read_bytes().split(b"\0"):
            if not raw: continue
            relative = raw.decode(); destination = contained(endpoints[1] / relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if cfg.get("fail_after_delivering") and relative != cfg["fail_after_delivering"]:
                return 0
            shutil.copyfile(contained(endpoints[0] / relative), destination)
            if cfg.get("transfer_corrupt") == relative:
                # Same size, different bytes: only a full hash notices.
                destination.write_bytes(bytes(b ^ 0xFF for b in destination.read_bytes()))
            event("delivered", name=relative)
            if cfg.get("fail_after_delivering") == relative: return 23
        return 0
    if kind == "ssh":
        alias, command = argv[-2:]
        matches = [node for node in cfg["nodes"] if node["alias"] == alias]
        if len(matches) != 1 or not matches[0]["available"]: return 255
        check_shell_paths(command)
        event("relay", target_rank=matches[0]["rank"])
        child_env = {**os.environ, "FIXTURE_RANK": str(matches[0]["rank"])}
        return subprocess.run(['bash','-c',command], env=child_env).returncode
    raise RuntimeError("unknown fixture tool: " + kind)


# The python3 on the fixture's PATH. The product runs python3 hundreds of times
# in one test (lib.sh alone runs it each time a Bash process starts), so this
# fast path runs the real interpreter directly instead of starting the full
# Python double first. It only approves: it runs the real interpreter when every
# absolute argument passes the same check as contained(), and it sends
# everything else to the full Python double (tool("python")), unchanged. That
# includes the controller, whose events and faults the double owns, a changed
# fixture environment and any argument that this script cannot approve, so the
# double still gives every refusal. Keep this /bin/sh: the fixture's BASH_ENV
# sources lib.sh, which runs python3, so a Bash double would start itself
# without end.
PYTHON3_SHIM = r'''newline='
'
approve() {
  count=$#
  while [ "$count" -gt 0 ]; do
    argument=$1; shift; count=$((count - 1))
    case $argument in
      "$support") continue ;;
      /*) ;;
      *) continue ;;
    esac
    # Only plain spellings below the root; the double decides '//', '.' and '..'.
    case $argument in
      *"$newline"*|*//*|*/./*|*/.|*/../*|*/..) return 1 ;;
      "$root"|"$root"/*) set -- "$@" "$argument" ;;
      *) return 1 ;;
    esac
  done
  [ "$#" -eq 0 ] && return 0
  # Below the root after symlinks resolve, as Path.resolve() checks.
  resolved=$("$realpath" -m -- "$@" 2>/dev/null) || return 1
  set -f; IFS=$newline; lines=0
  for path in $resolved; do
    case $path in
      "$root"|"$root"/*) lines=$((lines + 1)) ;;
      *) return 1 ;;
    esac
  done
  [ "$lines" -eq "$#" ]
}
case ${1-} in -m) case ${2-} in model_library.controller) exec "$double" "$@" ;; esac ;; esac
if [ "${MODEL_LIBRARY_FIXTURE-}" = "$config" ] && [ "${MODEL_LIBRARY_FIXTURE_ROOT-}" = "$root_setting" ] && approve "$@"; then
  exec "$real" "$@"
fi
exec "$double" "$@"
'''


class Fixture:
    def __init__(self, root, nodes=1):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.repo = self.root / "stack"; self.repo.mkdir()
        # Private site files and Git state are deliberately absent. Synthetic
        # catalog entries can be added here without touching the tested checkout.
        for directory in ("scripts", "cluster", "model_library", "release_spec", "platforms", "policy"):
            if (ROOT / directory).is_dir():
                shutil.copytree(ROOT / directory, self.repo / directory,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (self.repo / "releases").mkdir()
        self.config_path = self.root / "fixture.json"
        self.state = self.root / "state"
        self.archive = self.root / "archive"; self.archive.mkdir()
        temporary = self.root / "tmp"; temporary.mkdir()
        (self.root / "overlay.json").write_text(json.dumps({"schema_version": 1,
            "kind": "pulsar-deployment-overlay", "defaults": {
                "port": 8000, "served_name": "synthetic", "cache_root": None, "placement": None}, "specs": {}}))
        make_topology = runpy.run_path(str(ROOT / "tests/test_transfer.py"))["topology"]
        topology = make_topology(max(nodes, 2))
        if nodes == 1:
            from scripts.topology_manifest import topology_digest, validate_manifest
            topology["nodes"] = topology["nodes"][:1]; topology["links"] = []
            topology["validation"]["min_rails_per_pair"] = 0
            topology["topology_id"] = topology_digest(topology)
            validate_manifest(topology, require_verified=True)
        self.topology = topology
        (self.root / "topology.json").write_text(json.dumps(topology))
        self.cfg = {"model_id": "example/synthetic-storage", "revision": "a" * 40,
            "configured_home_root": str(self.root / "virtual/homes"),
            "configured_view_root": str(self.root / "virtual/views"),
            "permitted_roots": [],
            "events": str(self.root / "events.jsonl"), "hub_unavailable": False,
            "files": {"config.json": {"data": base64.b64encode(b'{"model_type":"synthetic"}\n').decode(), "lfs": False},
                      "weights.bin": {"data": base64.b64encode(b"synthetic weights").decode(), "lfs": True}},
            "nodes": [{"rank": i, "node_id": n["node_id"], "role": "controller" if i == 0 else "worker",
                       "alias": n["ssh_host"], "control_ip": n["control"]["ip"], "fabric_ip": n["rdma"][0]["cidrs"][0].split("/")[0],
                       "home_root": str(self.root / f"rank-{i}" / "homes"),
                       "view_root": str(self.root / f"rank-{i}" / "views"),
                       "available": True, "containers": []} for i, n in enumerate(topology["nodes"])]}
        self.save()
        binary = self.root / "bin"; binary.mkdir()
        doubles = self.root / "doubles"; doubles.mkdir()
        support = Path(__file__).resolve()
        # The full Python double of python3 is off PATH: only the shim runs it.
        for target, kind in ((doubles / "python3", "python"), (binary / "hf", "hf"), (binary / "docker", "docker"), (binary / "ip", "ip"),
                             (binary / "rsync", "rsync"), (binary / "ssh", "ssh"), (binary / "node-python", "node-python")):
            target.write_text('#!'+sys.executable+'\nimport runpy,sys\nm=runpy.run_path('+repr(str(support))+')\nraise SystemExit(m["tool"]('+repr(kind)+',sys.argv[1:]))\n')
            target.chmod(0o700)
        settings = {"real": sys.executable, "double": str(doubles / "python3"), "support": str(support),
                    "config": str(self.config_path), "root_setting": str(self.root), "root": str(self.root.resolve()),
                    "realpath": shutil.which("realpath") or "realpath"}
        (binary / "python3").write_text("#!/bin/sh\n# The python3 double's fast path; see PYTHON3_SHIM in " + support.name + ".\n" + "".join(
            f"{name}={shlex.quote(value)}\n" for name, value in settings.items()) + PYTHON3_SHIM)
        (binary / "python3").chmod(0o700)
        module_root = self.root / "modules"; hub = module_root / "huggingface_hub"; hub.mkdir(parents=True)
        imports = 'import runpy\n_m=runpy.run_path('+repr(str(support))+')\nHfApi=_m["HfApi"]\nRepoFile=_m["RepoFile"]\n'
        (hub / "__init__.py").write_text(imports)
        (hub / "hf_api.py").write_text('from . import RepoFile\n')
        envfile = self.root / "env.sh"
        self.write_env()
        self.env = {**os.environ, "MODEL_LIBRARY_FIXTURE": str(self.config_path), "MODEL_LIBRARY_FIXTURE_ROOT": str(self.root), "FIXTURE_RANK": "0",
            "BASH_ENV": str(envfile), "PYTHONPATH": str(module_root) + os.pathsep + str(self.repo),
            "PYTHONDONTWRITEBYTECODE": "1", "PULSAR_MODEL_LIBRARY_DIR": str(self.state),
            "PULSAR_COLD_ROOT": str(self.archive), "PULSAR_NODE_PYTHON": str(binary / "node-python"),
            "PULSAR_HOME_ROOT": self.cfg["configured_home_root"], "PULSAR_HOT_ROOT": self.cfg["configured_view_root"],
            # Synthetic snapshots need bytes, not the production 64-GiB reserve.
            # Explicit test policy also prevents inherited operator budgets from
            # changing the scenario on small CI disks.
            "PULSAR_HOT_RESERVE_BYTES": str(1024**2),
            "PULSAR_HOT_BUDGET_BYTES": str(32 * 1024**2),
            "HF_CACHE": str(self.root / "hf-cache"), "HF_HOME": str(self.root / "hf-auth"), "TMPDIR": str(temporary),
            "PULSAR_DOCKER": str(binary / "docker"), "PULSAR_IP": str(binary / "ip"),
            "PULSAR_RSYNC": str(binary / "rsync"), "PULSAR_SSH": str(binary / "ssh"),
            "CLUSTER_TOPOLOGY_FILE": str(self.root / "topology.json"),
            "PULSAR_OVERLAY_PATH": str(self.root / "overlay.json"), "PULSAR_RELEASES_ROOT": str(self.repo / "releases"),
            "VLLM_IMAGE_MAINLINE": "example/image", "PATH": str(binary) + os.pathsep + os.environ["PATH"]}
        for variable in ("PULSAR_SPEC_FILE", "VLLM_EXTRA_ARGS", "EXTRA_ENV"):
            self.env.pop(variable, None)
        self.manifest_path = self.root / "manifest.json"
        self.spec_path = self.root / "candidate.json"
        self.spec = None

    def write_env(self):
        """The shell environment: lib.sh with this fixture's confirmed topology."""
        topology, nodes, support = self.topology, len(self.topology["nodes"]), Path(__file__).resolve()
        def array(values): return "(" + " ".join(shlex.quote(str(x)) for x in values) + ")"
        (self.root / "env.sh").write_text(f'''
. {shlex.quote(str(self.repo/'scripts/lib.sh'))}
export PULSAR_HOME_ROOT={shlex.quote(self.cfg['configured_home_root'])}
export PULSAR_HOT_ROOT={shlex.quote(self.cfg['configured_view_root'])}
load_cluster_topology() {{
  CLUSTER_TOPOLOGY_COUNT={nodes}; CLUSTER_TOPOLOGY_ID={topology['topology_id']}; CLUSTER_TOPOLOGY_LOADED=1
  CLUSTER_NODE_IDS={array(n['node_id'] for n in topology['nodes'])}
  CLUSTER_NODE_HOSTNAMES={array(n['hostname'] for n in topology['nodes'])}
  CLUSTER_NODE_SSH_HOSTS={array(n['ssh_host'] for n in topology['nodes'])}
  CLUSTER_NODE_CONTROL_IPS={array(n['control']['ip'] for n in topology['nodes'])}
  CLUSTER_NODE_CONTROL_IFS={array(n['control']['interface'] for n in topology['nodes'])}
  CLUSTER_PROFILE_HCAS={array('roce0' for n in topology['nodes'])}
}}
require_cluster_nodes() {{ load_cluster_topology; [ "$CLUSTER_TOPOLOGY_COUNT" -ge "${{1:-1}}" ]; }}
require_profile_topology() {{ require_cluster_nodes "$NODES"; }}
require_topology_ssh_trust() {{ return 0; }}
ssh_node() {{
  local target_rank="$1"; shift
  python3 {shlex.quote(str(support))} control "$target_rank" "$*"
}}
''')

    def change_membership(self, order=None):
        """A membership save: a new topology ID. ORDER lists the old positions in
        their new order (this node stays first); without it, the same nodes keep
        their positions and only re-recorded SSH identities change the ID."""
        import itertools
        from scripts import topology_manifest as tm
        order = list(order or range(len(self.topology["nodes"])))
        assert order[0] == 0 and sorted(order) == list(range(len(order)))
        old = self.topology["nodes"]
        nodes = [dict(old[index], rank=rank) for rank, index in enumerate(order)]
        if order == sorted(order):
            key = nodes[-1]["ssh_host_keys"][0]
            public = base64.b64encode(base64.b64decode(key["public_key"]) + b"-re-enrolled").decode()
            nodes[-1] = dict(nodes[-1], ssh_host_keys=[dict(key, public_key=public,
                                                            fingerprint=tm.host_key_fingerprint(public))])
        address = lambda node: node["rdma"][0]["cidrs"][0].split("/")[0]
        links = [dict(ranks=[a, b], rails=[dict(network="198.51.100.0/24",
                 a=dict(hca="roce0", netdev="fabric0", ip=address(nodes[a])),
                 b=dict(hca="roce0", netdev="fabric0", ip=address(nodes[b])))])
                 for a, b in itertools.combinations(range(len(nodes)), 2)]
        topology = {**self.topology, "nodes": nodes, "links": links}
        topology["topology_id"] = tm.topology_digest(topology)
        tm.validate_manifest(topology, require_verified=True)
        self.topology = topology
        (self.root / "topology.json").write_text(json.dumps(topology))
        self.cfg["nodes"] = [dict(self.cfg["nodes"][index], rank=rank) for rank, index in enumerate(order)]
        self.save()
        self.write_env()
        return topology

    def save(self): self.config_path.write_text(json.dumps(self.cfg))

    def run(self, *args, spec=False):
        command = ["bash", str(self.repo / "scripts/model-library.sh"), *map(str, args)]
        if spec: command += [self.spec["spec_id"], "--spec-file", str(self.spec_path)]
        command += ["--json"]
        return subprocess.run(command, env=self.env, cwd=self.repo, text=True, capture_output=True)

    def events(self, kind=None):
        path = Path(self.cfg["events"])
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if kind is None or row["kind"] == kind]

    def acquire(self, node=0):
        return self.run("acquire", "--model-id", self.cfg["model_id"], "--revision", self.cfg["revision"],
                        "--node", self.cfg["nodes"][node]["node_id"], "--manifest-out", self.manifest_path, "--yes")

    def candidate(self, nodes=1):
        from release_spec import load_snapshot_manifest, pretty_json_bytes
        from release_spec.serving import example, freeze
        manifest=load_snapshot_manifest(self.manifest_path)
        draft=example(nodes)
        draft['source']['image_repository']='example/image'
        draft['recipe']['model']={'model_id':manifest['model_id'],'model_commit':manifest['snapshot_revision']}
        draft['recipe']['image_digest']='sha256:'+'b'*64
        draft['recipe']['engine_args']+=['--max-model-len','1024']
        self.spec=freeze(draft,manifest)
        self.spec_path.write_bytes(pretty_json_bytes(self.spec))
        return self.spec


if __name__ == "__main__": raise SystemExit(tool(sys.argv[1], sys.argv[2:]))
