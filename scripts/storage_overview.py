"""Read-only storage view. Each home session can share the same local observations."""
from __future__ import annotations

import curses
import fcntl
import hashlib
import json
import os
from pathlib import Path
import textwrap
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.catalog import age_seconds
from model_library.file_inventory import _unread
from model_library.integrity import StorageError, atomic_json, read_json
from model_library.node_names import topology_path
from model_library.state import ensure_directory
from model_library.catalog_menu import clean
from model_library.render import short_size
from scripts.models_page import budget_observation, files_document, find_items, observed_cluster, page
from scripts.saved_observations import check_budget_nodes
from scripts.serve_plan import envelope_result, load_json
from scripts.terminal_format import TerminalWriter

MAX_AGE = 60
RETRY = 15
SECTIONS = ("files", "budget")


def stamp(path):
    try:
        st = path.stat()
        return [st.st_ino, st.st_mtime_ns]
    except FileNotFoundError:
        return None


class StorageCache:
    def __init__(self, repo):
        self.repo = repo
        self.library = Path(os.environ.get("PULSAR_MODEL_LIBRARY_DIR", repo / ".model-library")).resolve()
        self.directory = ensure_directory(self.library / ".storage-overview")
        for name in ("storage", "service"):
            fd = os.open(self.directory / name, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        self.loaded = {}

    def open_refresh_lock(self):
        return os.open(self.directory / "refresh.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)

    def scope(self):
        topology = topology_path(self.repo)
        if not stamp(topology):
            return None
        # A replacement of the membership or settings must never reuse the old view.
        settings = [os.environ.get(key) for key in (
            "PULSAR_COLD_ROOT", "PULSAR_HOT_ROOT", "PULSAR_HOT_BUDGET_BYTES", "PULSAR_HOT_RESERVE_BYTES",
            "PULSAR_RELEASES_ROOT", "PULSAR_OVERLAY_PATH", "PULSAR_HOME_ROOT", "HF_HOME", "HF_CACHE")]
        overlay = Path(os.environ.get("PULSAR_OVERLAY_PATH", self.repo / ".pulsar-overlay.json"))
        identity = [str(self.repo), str(topology), stamp(topology), stamp(self.repo / ".env"), stamp(overlay), settings]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def generation(self, section):
        # Atomic record changes are visible even to a different Stack checkout
        # reading the same library. The markers also cover partial node writes.
        marks = [stamp(self.directory / "storage"),
                 *(stamp(self.library / name) for name in ("homes", "views", "archives"))]
        if section == "files":
            marks.extend((stamp(self.directory / "service"), stamp(self.library / "services"),
                          stamp(self.library / "observations")))
        return marks

    def record(self, section, scope):
        path = self.directory / f"{scope}-{section}.json"
        version = stamp(path)
        if self.loaded.get(section, ())[:1] != (version,):
            try:
                value = read_json(path) if version else {}
            except (OSError, ValueError):
                value = {}
            self.loaded[section] = version, value
        value = self.loaded[section][1]
        return value if isinstance(value, dict) and value.get("scope") == scope else {}

    def snapshot(self, scope):
        # Writers replace each document atomically. If files stayed the same across
        # the budget read, both results were current at that read. No probe lock is needed.
        while True:
            files = self.record("files", scope)
            budget = self.record("budget", scope)
            if files == self.record("files", scope):
                return files, budget


def due(record, generation, now, *, since=0):
    age = now - record.get("attempt", 0)
    return (record.get("generation") != generation or record.get("attempt", 0) < since or age < 0
            or age >= (RETRY if record.get("error") else MAX_AGE))


def probe(repo, *args):
    proc = subprocess.run([str(repo / "pulsar"), *args, "--json"], cwd=repo,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if proc.returncode in (130, -signal.SIGINT):
        raise InterruptedError("check interrupted")
    if proc.returncode:
        raise ValueError(f"check exited {proc.returncode}")
    value, _ = envelope_result(json.loads(proc.stdout))
    if value is None:
        raise ValueError("check returned no observation")
    return value


def refresh(cache, section, scope, *, since=0, cancelled=lambda: False, foreground=False):
    previous = cache.record(section, scope)
    # Capture the generation before the first command. A later change stays due.
    generation = cache.generation(section)
    start = time.time()
    if not due(previous, generation, start, since=since):
        return
    update = dict(previous, scope=scope, generation=generation, attempt=start)
    try:
        if section == "files":
            catalog = probe(cache.repo, "models", "list")
            if cancelled():
                return
            data = probe(cache.repo, "model", "files")
            if (not isinstance(catalog.get("entries"), list) or data.get("kind") != "pulsar-model-file-inventory"
                    or not isinstance(data.get("nodes"), list) or not data["nodes"]):
                raise ValueError("file scan returned no usable inventory")
            last_seen = {n["node_id"]: (previous.get("last_seen", {}).get(n["node_id"]) if _unread(n)
                                        else n.get("observed_at")) for n in data["nodes"]}
            update.update(entries=catalog["entries"], last_seen=last_seen)
        else:
            data = probe(cache.repo, "model", "budget")
            if data.get("kind") != "pulsar-storage-budget":
                raise ValueError("budget check returned no usable result")
            check_budget_nodes(data.get("nodes"))
        update.update(data=data, checked=time.time(), error=None)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # A child interrupt cancels the foreground request. The collector must
        # keep the last observation, mark it unknown and retry on schedule.
        if foreground and isinstance(exc, InterruptedError):
            raise KeyboardInterrupt from exc
        # Keep the last observation and its time. An unsuccessful check never renews it.
        update["error"] = str(exc)
    if not cancelled() and cache.scope() == scope:
        update["attempt"] = time.time()
        atomic_json(cache.directory / f"{scope}-{section}.json", update)


def try_refresh(cache, section, scope, *, since=0, cancelled=lambda: False, foreground=False):
    """One writer probes. A caller that finds the lock busy can read published sections."""
    fd = cache.open_refresh_lock()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not cancelled() and cache.scope() == scope:
            # Recheck the record under the lock. Another process may have just published it.
            refresh(cache, section, scope, since=since, cancelled=cancelled, foreground=foreground)
        return True
    finally:
        os.close(fd)


def collect(cache):
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    while not stopping:
        scope = cache.scope()
        for section in SECTIONS:
            if stopping or not scope:
                break
            if due(cache.record(section, scope), cache.generation(section), time.time()):
                if not try_refresh(cache, section, scope, cancelled=lambda: stopping):
                    break
        time.sleep(.5)


def capture_for_menu(cache, work, *, since=0, force=False):
    """Export observations to the menu's private directory. Only action previews authorize a change."""
    scope = cache.scope()
    if not scope:
        return 10  # No shared observations here. Use the menu's direct checks.
    if force:
        # An in-flight scan can finish after the operation but observe earlier
        # files. No completion time suffices. Start a new scan under the lock.
        since = float("inf")
    progress = TerminalWriter()
    changed = "Storage or cluster settings changed during the check. Refresh this page."
    for section, title in zip(SECTIONS, ("Checking model files on every node…", "Reading storage budgets…")):
        announced = False
        while due(cache.record(section, scope), cache.generation(section), time.time(), since=since):
            if cache.scope() != scope:
                raise ValueError(changed)
            if not announced:
                progress.emit(title)
                announced = True
            try:
                finished = try_refresh(cache, section, scope, since=since, foreground=True)
            except (OSError, StorageError):
                # The shared lock or record could not be written. Node errors are
                # recorded by refresh() and still follow the ordinary failure path.
                return 10
            if finished:
                break
            time.sleep(.1)
        if section == "files" and (error := cache.record(section, scope).get("error")):
            raise ValueError(error)
    files, budget = cache.snapshot(scope)
    # Age decides whether to start a probe. Only an actual invalidation supersedes
    # an observation already accepted for this visit while the other probe runs.
    if (cache.scope() != scope or files.get("generation") != cache.generation("files")
            or budget.get("generation") != cache.generation("budget")):
        raise ValueError(changed)
    if files.get("error"):
        raise ValueError(files["error"])
    atomic_json(work / "catalog.json", {"entries": files["entries"]})
    atomic_json(work / "files.json", files["data"])
    # A failed budget can retain an older good value for the overview. Controls must show unknown.
    report = None
    if not budget.get("error"):
        checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(budget["checked"]))
        report = dict(budget["data"], observed_at=checked_at)
    atomic_json(work / "budget.json", report)
    return 0


def status(label, record, generation, now):
    if not record.get("checked"):
        return f"{label} unknown · {record['error']}" if record.get("error") else f"{label} · waiting for first check"
    age = max(0, int(now - record["checked"]))
    detail = (f" · unknown now ({record['error']})" if record.get("error") else
              " · refresh due" if due(record, generation, now) else "")
    return f"{label} · last checked {age}s ago{detail}"


def _size(value):
    return "0 bytes" if type(value) is int and value == 0 else short_size(value)


def _occupied(total, available):
    # The probe reports space available to this user. Filesystem reservations
    # can account for part of the difference from total capacity.
    if type(total) is int and type(available) is int and 0 <= available <= total:
        return total - available
    return None


def disk_usage(cluster, width, *, detail=False):
    """Summarize the serving-copy filesystem. Never add up roots or treat folder sizes as disk use."""
    table = [["Machine", "Used or reserved", "Available", "Reserve", "Copy limit"]]
    lines = []
    for node in cluster.nodes:
        key = node["node_id"]
        name = cluster.host(key)
        if _unread(node):
            table.append([name, "Unavailable", "unknown", "unknown", "unknown"])
            lines.append(f"{name} · unavailable · {clean(node.get('error') or node.get('container_error') or 'incomplete check')}")
            continue
        budget = (cluster.budget or {}).get(key, {})
        total, available, reserve = (budget.get(k) for k in ("total", "available", "reserve"))
        copies, limit = budget.get("used"), budget.get("limit")
        reserve_state = limit_state = "unknown"
        if type(available) is int and type(reserve) is int and min(available, reserve) >= 0:
            reserve_state = "Below" if available < reserve else "OK"
        if type(copies) is int and type(limit) is int and min(copies, limit) >= 0:
            limit_state = "Over" if copies > limit else "OK"
        used = _size(_occupied(total, available))
        table.append([name, used, _size(available), reserve_state, limit_state])
        if not detail:
            continue
        lines.extend([f"{name} · serving copies",
                      f"  Capacity {_size(total)} · Used or reserved {used} · Available {_size(available)}",
                      f"  Reserve {_size(reserve)} ({reserve_state}) · Copy files {_size(copies)} · Limit {_size(limit)} ({limit_state})"])
        for disk in node.get("disks") or []:
            path = disk.get("path")
            kinds = {scope.get("kind") for scope in node.get("scopes") or [] if scope.get("path") == path}
            label = {"home": "Original files", "prepared": "Serving copies"}
            roots = " and ".join(word for kind, word in label.items() if kind in kinds)
            where = f"{roots} at {clean(path)}" if roots else clean(path)
            if disk.get("error"):
                lines.append(f"  {where} · unavailable")
                continue
            total, available = disk.get("total"), disk.get("available")
            used = _size(_occupied(total, available))
            lines.append(f"  {where} · Capacity {_size(total)} · Used or reserved {used} · Available {_size(available)}")
    if detail:
        return [*lines, "", "Used or reserved = capacity minus available space. Roots can share a disk.",
                "Copy files count bytes in the serving-copy folder. Other files also occupy the disk.",
                "New copies must fit both the copy limit and available space after the reserve."]
    sizes = [max(map(len, column)) for column in zip(*table)]
    if sum(sizes) + 2 * (len(sizes) - 1) <= width:
        return ["  ".join(word.ljust(size) for word, size in zip(row, sizes)).rstrip() for row in table]
    return [f"{host} · unavailable" if used == "Unavailable" else
            f"{host} · {free} available · reserve {reserve} · copy limit {limit}"
            for host, used, free, reserve, limit in table[1:]]


def storage_choices(cluster):
    rows = [("disk", "Disk usage by machine"), ("files", "File inventory…"),
            ("free", "Free up space…"), ("move", "Move model files…"), ("archives", "Archives…")]
    if cluster:
        found = find_items(cluster)
        if found["register"] or found["adopt"] or found["cannot"]:
            rows.append(("find", "Review unregistered files…"))
    return [*rows, ("again", "Refresh storage information"), ("back", "Back")]


def direct_records(work):
    """Display the shell's one direct check when the shared cache is unavailable."""
    files = files_document(str(work / "files.json"))
    if files is None:
        raise ValueError("File inventory unavailable")
    entries = load_json(str(work / "catalog.json"))["entries"]
    nodes, _ = budget_observation(str(work / "budget.json"))
    return ({"data": files, "entries": entries, "checked": (work / "files.json").stat().st_mtime,
             "last_seen": {node["node_id"]: node.get("observed_at") for node in files["nodes"]}},
            {"data": {"nodes": nodes}, "checked": (work / "budget.json").stat().st_mtime} if nodes
            else {"error": "storage budget unavailable"})


def screen_rows(records, *, width, detail):
    files, budget = records
    cluster = None
    content = []
    if files.get("data"):
        nodes = (budget.get("data") or {}).get("nodes") if not budget.get("error") else None
        cluster = observed_cluster(ROOT, files["entries"], files["data"], nodes)
        if files.get("error"):
            content.append("Previous results only. Current file locations are unknown.")
        content.extend(disk_usage(cluster, width, detail=detail))
        if detail:
            for node in cluster.nodes:
                seen = files["last_seen"].get(node["node_id"])
                age = age_seconds(seen) if seen else None
                words = f"last checked {age}s ago" if age is not None else "check time unknown" if seen else "no successful check"
                if _unread(node) or files.get("error"):
                    words = "unknown now · " + words
                content.append(f"{cluster.host(node['node_id'])} · {words}")
        content.extend(page(cluster, width=width).splitlines()[1:])
    return content, storage_choices(None if files.get("error") else cluster)


def storage_key(screen):
    """Accept both application arrows and the normal arrow sequences some terminals still send."""
    key = screen.getch()
    if key != 27:  # Escape or the first byte of an arrow sequence.
        return key
    screen.timeout(40)
    try:
        prefix = screen.getch()
        if prefix in (ord("["), ord("O")):
            return {ord("A"): curses.KEY_UP, ord("B"): curses.KEY_DOWN}.get(screen.getch(), -1)
        if prefix != -1:
            curses.ungetch(prefix)
        return 27
    finally:
        screen.timeout(300)


def view(screen, session, focus="disk", direct=None):
    os.environ["PULSAR_COLOR"] = "never"  # curses owns the screen
    cache = None
    if direct is None:
        try:
            cache = StorageCache(ROOT)
            # An unusable lock would leave this screen waiting for a collector
            # that exits before publishing the first observation.
            os.close(cache.open_refresh_lock())
            if not cache.scope():
                return 10
            request = session / "storage-request"
            request.touch()
            unavailable = session / f"storage-unavailable-{request.stat().st_mtime_ns}"
        except (ValueError, OSError, StorageError):
            return 10  # Use the same screen with the menu's direct checks.
    screen.keypad(True)
    screen.timeout(300)
    offset = 0
    detail = False
    rendered = None
    while True:
        height, width = screen.getmaxyx()
        cols = max(1, width - 1)
        if cache:
            if unavailable.exists():
                return 10
            scope = cache.scope()
            if not scope:
                return 10
            records = cache.snapshot(scope)
            rows = [status(title, record, cache.generation(section), time.time())
                    for section, title, record in zip(SECTIONS, ("Model files", "Storage budget"), records)]
        else:
            scope = None
            records = direct
            rows = [f"Direct check · {max(0, int(time.time() - records[0]['checked']))}s ago"]
            if records[1].get("error"):
                rows.append("Storage budget unavailable")
        identity = (scope, *(record.get("attempt") for record in records), cols, detail)
        if identity != rendered:
            content, options = screen_rows(records, width=cols, detail=detail)
            rendered = identity
        actions = [action for action, _ in options]
        if focus not in actions:
            focus = "back"
        header = ["Home › Storage" + (" › Disk usage by machine" if detail else "")]
        if detail:
            header.append("↑↓ scroll · Esc Back")
            choices = []
        else:
            header.append("↑↓ move · Enter · Esc Back")
            choices = [("> " if focus == action else "  ") + label for action, label in options]
        header = [part for line in header for part in textwrap.wrap(line, cols)]
        body = [part for line in [*rows, *content] for part in (textwrap.wrap(line, cols, replace_whitespace=False) or [""])]
        space = max(1, height - len(header))
        if len(choices) > space:
            first = max(0, min(len(choices) - space, actions.index(focus) - space // 2))
            choices = choices[first:first + space]
        room = max(0, space - len(choices))
        offset = min(max(0, offset), max(0, len(body) - room))
        screen.erase()
        layout = header + body[offset:offset + room] + choices
        for y, line in enumerate(layout[:height]):
            if width > 1:
                screen.addnstr(y, 0, "".join(c if c.isprintable() else " " for c in line), cols)
        screen.refresh()
        key = storage_key(screen)
        if key == 3:
            return 130
        if key in (27, ord("q"), ord("Q")):
            if not detail:
                return 0
            detail = False
            offset = 0
        elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_UP, ord("k")):
            step = 1 if key in (curses.KEY_DOWN, ord("j")) else -1
            if detail:
                offset += step
            else:
                focus = actions[(actions.index(focus) + step) % len(actions)]
        elif not detail and key in (curses.KEY_ENTER, 10, 13):
            if focus == "back":
                return 0
            if focus != "disk":
                return focus
            detail = True


def landing(args):
    os.environ.setdefault("ESCDELAY", "80")
    work = Path(args[1]) if len(args) > 1 else None
    session = os.environ.get("PULSAR_MENU_SESSION")
    direct = direct_records(work) if args[0] == "direct" else None
    if not session and not direct:
        return 10
    action = curses.wrapper(view, Path(session) if session else None, args[2] if len(args) > 2 else "disk", direct)
    if not isinstance(action, str):
        return action
    if work is not None:
        (work / "selection").write_text(action)
        return 20
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["collect"]:
            try:
                collect(StorageCache(ROOT))
            except (OSError, StorageError):
                sys.exit(10)  # Direct checks remain available to the menu.
        elif sys.argv[1:2] == ["manage"]:
            try:
                cache = StorageCache(ROOT)
            except (OSError, ValueError):
                sys.exit(10)
            try:
                sys.exit(capture_for_menu(cache, Path(sys.argv[2]).resolve(),
                                          since=time.time() if sys.argv[3:] == ["--again"] else 0,
                                          force=sys.argv[3:] == ["--after"]))
            except (OSError, ValueError, KeyError) as exc:
                print(exc, file=sys.stderr)
                sys.exit(1)
        else:
            sys.exit(landing(sys.argv[1:] or ["view"]))
    except KeyboardInterrupt:
        sys.exit(130)
