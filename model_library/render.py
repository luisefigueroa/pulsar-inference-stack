"""Human-readable model storage results. Rendering never performs an operation."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from scripts.terminal_format import TerminalWriter
from release_spec.flare_requirements import UID as FLARE_UID
from .node_names import NodeNames


OPERATIONS = ('acquire', 'prepare', 'info', 'archive', 'restore', 'move', 'pin',
              'unpin', 'purge', 'remove', 'check', 'budget', 'files')


def bytes_text(value: Any) -> str:
    if type(value) is not int or value < 0:
        return 'not observed'
    if value < 1024:
        return f'{value:,} bytes'
    for divisor, unit in ((1024**4, 'TiB'), (1024**3, 'GiB'), (1024**2, 'MiB'), (1024, 'KiB')):
        if value >= divisor:
            return f'{value/divisor:.2f} {unit} ({value:,} bytes)'
    return f'{value:,} bytes'


def size_text(value: Any) -> str:
    """A size in binary units, without the exact byte count of bytes_text."""
    if type(value) is not int or value < 0:
        return 'not observed'
    for divisor, unit in ((1024**4, 'TiB'), (1024**3, 'GiB'), (1024**2, 'MiB'), (1024, 'KiB')):
        if value >= divisor:
            return f'{value/divisor:.2f} {unit}'
    return f'{value:,} bytes'


def _known_bytes(value: Any) -> bool:
    return type(value) is int and value >= 0


def _headroom_text(value: int | None) -> str:
    if value is None:
        return 'not observed'
    return 'deficit ' + bytes_text(-value) if value < 0 else bytes_text(value)


def _minimum_headroom(budgets: list[dict], available: str, used: str) -> int | None:
    if not budgets or any(not _known_bytes(b.get(available)) or not _known_bytes(b.get(used)) for b in budgets):
        return None
    return min(b[available] - b[used] for b in budgets)


def _headroom(budgets: list[dict]) -> tuple[int | None, int | None]:
    """Lowest disk headroom after reserve and copy allowance left; unknown across storage roots."""
    if len({b['path'] for b in budgets if b.get('path')}) > 1:
        return None, None
    return _minimum_headroom(budgets, 'available', 'reserve'), _minimum_headroom(budgets, 'limit', 'used')


def projected_headroom(budgets: list[dict], new_copy: int | None, *, replace_size=0, replace_allocated=0) -> int | None:
    """Headroom left after the planned copies, from the tighter of disk and allowance."""
    disk, allowance = _headroom(budgets)
    if disk is None or allowance is None or new_copy is None:
        return None
    return min(disk + replace_allocated, allowance + replace_size) - new_copy


def can_still_copy(budget: dict) -> int | None:
    """What one node can still take: the tighter of disk free after the
    reserve and the copy budget left. Negative when past either; None when
    either side was not observed."""
    disk, allowance = _headroom([budget])
    return None if disk is None or allowance is None else min(disk, allowance)


BUDGET_HEADINGS = (("Node", "Node"), ("Disk free", "Free"), ("Reserve", "Reserve"),
                   ("Pulsar files", "Pulsar"), ("Can still copy", "Can copy"))
# Narrower terminals drop the Reserve column, then shorten the headings, then
# drop Pulsar files. Each is (columns, heading style).
BUDGET_LAYOUTS = (((0, 1, 2, 3, 4), 0), ((0, 1, 3, 4), 0), ((0, 1, 2, 3, 4), 1), ((0, 1, 3, 4), 1), ((0, 1, 4), 1))


def short_size(value: Any) -> str:
    """Three significant digits, for a table cell."""
    if type(value) is not int or value < 0:
        return 'unknown'
    if value == 0:
        return 'none'
    for divisor, unit in ((1024**4, 'TiB'), (1024**3, 'GiB'), (1024**2, 'MiB'), (1024, 'KiB')):
        if value >= divisor:
            amount = value / divisor
            return f"{amount:.{0 if amount >= 100 else 1 if amount >= 10 else 2}f} {unit}"
    return f'{value} bytes'


def budget_table(budgets: list[dict], names: NodeNames, width: int) -> list[str]:
    """One aligned row per node in human units, then the lines that explain it."""
    rows, short = [], []
    for budget in budgets:
        node = names(budget['node_id']) if budget.get('node_id') else 'not recorded'
        left = can_still_copy(budget)
        if left is not None and left < 0:
            short.append(f"{node} is {short_size(-left)} past its reserve or copy budget.")
        rows.append([node, short_size(budget.get('available')), short_size(budget.get('reserve')),
                     short_size(budget.get('used')), 'unknown' if left is None else short_size(max(left, 0))])
    for columns, heading in BUDGET_LAYOUTS:
        table = [[BUDGET_HEADINGS[column][heading] for column in columns]] + [[row[c] for c in columns] for row in rows]
        widths = [max(len(line[index]) for line in table) for index in range(len(columns))]
        if sum(widths) + 2 * (len(widths) - 1) <= width:
            break
    lines = ["  ".join(cell.ljust(widths[0]) if index == 0 else cell.rjust(widths[index])
                       for index, cell in enumerate(line)).rstrip() for line in table]
    label = BUDGET_HEADINGS[4][heading]
    paths = list(dict.fromkeys(budget.get('path') or 'not observed' for budget in budgets))
    roots = ([f"Copy root: {paths[0]}"] if len(paths) == 1 else
             [f"Copy root on {names(budget['node_id'])}: {budget.get('path') or 'not observed'}"
              for budget in budgets if budget.get('node_id')])
    return lines + short + [f"{label}: the smaller of disk free after the reserve and the copy budget left."] + roots


def _budget_context(out: TerminalWriter, budgets: list[dict], *, new_copy: int | None = None,
                    project: bool = False, replace_size=0, replace_allocated=0) -> None:
    distinct = []
    for budget in budgets:
        if budget not in distinct:
            distinct.append(budget)
    if len(distinct) > 1:
        out.emit('Snapshot checks observed different budgets; lowest observed headroom is shown.')
    for index, budget in enumerate(distinct):
        if len(distinct) > 1:
            out.field('Observation', index + 1)
        out.field('Copy root', budget.get('path') or 'not observed')
        for key, label in (('available', 'Disk free'), ('reserve', 'Reserve'),
                           ('used', 'Managed files'), ('limit', 'Copy budget')):
            out.field(label, bytes_text(budget.get(key)))
        if 'total' in budget:
            out.field('Disk total', bytes_text(budget['total']))
    if len({b['path'] for b in budgets if b.get('path')}) > 1:
        out.emit('Storage roots differ between observations; combined headroom is unknown.')
    disk, allowance = _headroom(budgets)
    out.field('Disk after reserve', _headroom_text(disk))
    out.field('Copy allowance left', _headroom_text(allowance))
    if project:
        out.field('After planned copies', _headroom_text(projected_headroom(budgets, new_copy, replace_size=replace_size, replace_allocated=replace_allocated)))


def preparation_estimate(plans: list[dict]) -> tuple[int | None, dict[str, dict]]:
    """Count each manifest once per node, as the combined copy-budget check does.

    Returns the unique snapshot payload and, for each node in plan order, its
    new copy, existing files used, the budgets observed for it, and whether
    every action there is a known kind. Unknown sizes stay None.
    """
    sizes = {}
    copy_costs = {}
    placements: dict[str, dict[Any, set[str]]] = {}
    for index, plan in enumerate(plans):
        identity = plan.get('snapshot_manifest_id') or ('unknown', index)
        size = plan.get('total_bytes')
        size = size if _known_bytes(size) else None
        sizes[identity] = size if identity not in sizes or sizes[identity] == size else None
        for action in plan.get('actions') or []:
            node = action.get('node_id', 'unknown')
            placements.setdefault(node, {}).setdefault(identity, set()).add(action.get('action'))
            if action.get('action') == 'copy':
                copy_costs.setdefault((node, identity), (action.get('remaining_bytes', size),
                    action.get('replace_size', 0), action.get('replace_allocated', 0)))
    total = sum(sizes.values()) if sizes and all(size is not None for size in sizes.values()) else None
    nodes = {}
    for node, groups in placements.items():
        copy_sizes, existing_sizes = [], []
        replace_size = replace_allocated = 0
        for identity, actions in groups.items():
            if not actions <= {'copy', 'reuse', 'home-view', 'bind', 'rebind', 'adopt'}:
                copy_sizes.append(None); existing_sizes.append(None)
            elif 'copy' in actions:
                remaining, logical, allocated = copy_costs[node, identity]
                copy_sizes.append(remaining if sizes[identity] is not None else None)
                existing_sizes.append(sizes[identity] - remaining if sizes[identity] is not None and _known_bytes(remaining) else None)
                replace_size += logical
                replace_allocated += allocated
            else:
                existing_sizes.append(sizes[identity])
        nodes[node] = {
            'replace_size': replace_size, 'replace_allocated': replace_allocated,
            'new_copy': sum(copy_sizes) if all(size is not None for size in copy_sizes) else None,
            'existing': sum(existing_sizes) if all(size is not None for size in existing_sizes) else None,
            'copies': any('copy' in actions for actions in groups.values()),
            'budgets': [(plan.get('budgets') or {}).get(node) or {} for plan in plans
                        if any(action.get('node_id') == node for action in plan.get('actions') or [])],
        }
    return total, nodes


def _preparation_capacity(out: TerminalWriter, plans: list[dict], names: NodeNames) -> None:
    total, nodes = preparation_estimate(plans)
    out.emit('Storage estimate (snapshot payload only)')
    out.field('Unique snapshots', bytes_text(total))
    for node, estimate in nodes.items():
        out.field('Node', names(node))
        out.field('New copy', bytes_text(estimate['new_copy']))
        out.field('Existing files used', bytes_text(estimate['existing']))
        _budget_context(out, estimate['budgets'], new_copy=estimate['new_copy'], project=True,
                        replace_size=estimate['replace_size'], replace_allocated=estimate['replace_allocated'])
    out.emit('Estimates exclude filesystem overhead and do not reserve space; preparation rechecks its budgets.')


def _restore_capacity(out: TerminalWriter, document: dict) -> None:
    size = document.get('total_bytes')
    space = document.get('destination_space') or {}
    available = space.get('available')
    after = available - size if _known_bytes(available) and _known_bytes(size) else None
    out.emit('Storage estimate (snapshot payload only)')
    out.field('Home root', document.get('destination_root') or 'not observed')
    out.field('New copy', bytes_text(size))
    out.field('Existing files reused', bytes_text(0))
    out.field('Disk free', bytes_text(available))
    out.field('Disk after copy', _headroom_text(after))
    out.emit('Estimate only; filesystem overhead is excluded and space is not reserved. Prepared-copy budgets apply separately.')


def _identity(out: TerminalWriter, document: dict) -> None:
    for key, label in (('model_id', 'Model'), ('spec_id', 'Spec'),
                       ('snapshot_revision', 'Commit'), ('revision', 'Commit'),
                       ('snapshot_manifest_id', 'Snapshot'), ('manifest_id', 'Snapshot')):
        if document.get(key):
            out.field(label, document[key])


def _files(out: TerminalWriter, document: dict) -> None:
    files = document.get('files')
    count = document.get('file_count')
    total = document.get('total_bytes')
    if isinstance(files, list):
        count = len(files)
        sizes = [item.get('size') for item in files if isinstance(item, dict)]
        if len(sizes) == count and all(type(size) is int and size >= 0 for size in sizes):
            total = sum(sizes)
    if type(count) is int:
        out.field('Files', f'{count:,} files; {bytes_text(total)}')
    elif total is not None:
        out.field('Size', bytes_text(total))


def _home(out: TerminalWriter, home: Any, names: NodeNames) -> None:
    if not isinstance(home, dict):
        out.field('Home', 'no location recorded')
        return
    if home.get('node_id'):
        out.field('Home node', names(home['node_id']))
    if home.get('path') or home.get('hub_path'):
        out.field('Home path', home.get('path') or home['hub_path'])
    if home.get('verified_at'):
        out.field('Recorded', home['verified_at'])


def _copy(out: TerminalWriter, row: dict, names: NodeNames) -> None:
    rank = row.get('rank')
    label = f'Rank {rank}' if type(rank) is int else 'Copy'
    out.field(label, names(row['node_id']) if row.get('node_id') else 'node not recorded')
    if 'pinned' in row:
        out.field('Retention', 'pinned' if row['pinned'] is True else 'not pinned', indent=2)
    if row.get('path') or row.get('hub_path'):
        out.field('Path', row.get('path') or row['hub_path'], indent=2)


def blocker_message(text: str, names: NodeNames) -> str:
    """Name the node in "node_id: reason" or "snapshot: node_id: reason" by hostname."""
    head, separator, rest = text.partition(": ")
    if separator and names.hostnames and head not in names.hostnames:
        return f"{head}: {names.prefixed(rest)}"
    return names.prefixed(text)


def copy_route_lines(document: dict, names: NodeNames) -> list[str]:
    """What a plan's copies pass through, one sentence per leg with a node in
    between, in the words the copy's log uses: "copies to echo pass through
    bravo". From a plan's or its copy actions' ``passes_through``, in order,
    each once; a copy with no node in between says nothing."""
    legs = list(document.get('passes_through') or [])
    for action in document.get('actions') or []:
        legs += action.get('passes_through') or []
    for member in document.get('snapshots') or []:
        if isinstance(member, dict):
            legs += [leg for action in member.get('actions') or [] for leg in action.get('passes_through') or []]
    lines = []
    for leg in legs:
        if not isinstance(leg, dict) or leg.get('copies') not in ('to', 'from') or not leg.get('through'):
            continue
        through = [names(node) for node in leg['through']]
        joined = through[0] if len(through) == 1 else ', '.join(through[:-1]) + ' and ' + through[-1]
        line = f"copies {leg['copies']} {names(leg.get('node_id'))} pass through {joined}"
        if line not in lines:
            lines.append(line)
    return lines


HOME_REMOVAL_RECOVERY = 'Recovery requires a usable archive or an available download source.'


# Each structured blocker as a cause, without its fix; {node} is the hostname.
BLOCKER_TEXT = {
    'pinned': 'the prepared copy on {node} is pinned',
    'changed-copy': 'the prepared copy on {node} changed since it was prepared',
    'insufficient-space': 'not enough copy budget or disk space on {node}',
    'reuse-unverified': 'a shared prepared copy on {node} failed verification',
    'unrecorded-destination': 'a folder already exists where Prepare would place the prepared copy on {node}: {path}',
    'dependent-copies': 'prepared copies still depend on this home',
    'incomplete-preparations': 'incomplete preparations still depend on this snapshot',
    # Retain rendering for plans saved by older Stack installations.
    'archive-required': 'removing a catalog home requires a fully verified archive',
    'discard-required': 'this snapshot has no verified archive',
    'catalog-snapshot': 'a catalog snapshot cannot be discarded as an experiment',
}


def blocker_detail_text(detail: dict, names: NodeNames) -> str:
    """One structured plan blocker as a cause; its fix is separate (see planning)."""
    container = detail.get('container')
    node = names(detail['node_id']) if detail.get('node_id') else None
    if detail.get('code') == 'container-reference' and isinstance(container, dict):
        state = container.get('state') if container.get('state') in ('running', 'stopped') else 'state-unknown'
        owner = 'Pulsar container' if container.get('spec_id') else 'container'
        spec = f" (spec {str(container['spec_id'])[:12]})" if container.get('spec_id') else ''
        where = f' on {node}' if node else ''
        mount, path = detail.get('mount'), detail.get('path')
        if not mount or mount == path:
            covers = 'mounts these files'
        elif path and path.startswith(mount.rstrip('/') + '/'):
            covers = f'mounts {mount}, which contains these files'
        else:
            covers = f'mounts {mount}, inside these files'
        text = f"{state} {owner} {container.get('name') or 'unnamed'}{spec}{where} {covers}"
    elif (detail.get('code') in BLOCKER_TEXT and (node or '{node}' not in BLOCKER_TEXT[detail['code']])
          and (detail.get('path') or '{path}' not in BLOCKER_TEXT[detail['code']])):
        text = BLOCKER_TEXT[detail['code']].format(node=node, path=detail.get('path'))
        if detail['code'] == 'insufficient-space' and 'combined' in str(detail.get('message')):
            text = text.replace('not enough', 'not enough combined', 1)
    else:
        text = blocker_message(str(detail.get('message') or 'storage restriction'), names)
    if detail.get('snapshot') and not text.startswith(f"{detail['snapshot']}: "):
        text = f"{detail['snapshot']}: {text}"
    return text


def _blocker_details(out: TerminalWriter, details: list, names: NodeNames) -> None:
    for item in details:
        if not isinstance(item, dict):
            continue
        out.field('Blocker', blocker_detail_text(item, names))
        if item.get('fix'):
            out.field('Fix', item['fix'], indent=2)


def _blockers(out: TerminalWriter, document: dict, names: NodeNames) -> None:
    if isinstance(document.get('blocker_details'), list) and document['blocker_details']:
        _blocker_details(out, document['blocker_details'], names)
        return
    for blocker in document.get('blockers') or []:
        if isinstance(blocker, dict):
            reason = blocker.get('reason') or blocker.get('message')
            if reason:
                node = blocker.get('node_id')
                blocker = f'{names(node)}: {reason}' if node else reason
            else:
                blocker = 'Additional storage restriction; inspect --json for details.'
        elif isinstance(blocker, str):
            blocker = blocker_message(blocker, names)
        out.field('Blocker', blocker, label_role='warn')


def _plan(out: TerminalWriter, document: dict, operation: str, names: NodeNames, *, capacity: bool = True,
          title: bool = True) -> None:
    titles = {'acquire': 'Acquisition preview', 'prepare': 'Preparation preview',
              'archive': 'Archive preview', 'restore': 'Restoration preview',
              'move': 'Home movement preview', 'pin': 'Pin preview', 'unpin': 'Unpin preview',
              'purge': 'Prepared-copy removal preview', 'remove': 'Home removal preview'}
    if title:
        out.emit(titles.get(operation, 'Storage operation preview'), role='heading')
        out.emit('Review this plan before confirming the operation.')
    if document.get('eligible') is False:
        out.field('Result', 'blocked', label_role='fail')
    elif document.get('eligible') is True:
        out.field('Result', 'prerequisites passed at this check')
    _identity(out, document)
    if isinstance(document.get('manifest'), dict):
        _identity(out, document['manifest'])
        _files(out, document['manifest'])
    elif isinstance(document.get('source'), dict):
        # Top-level acquisition fields already include model/commit.
        source = document['source']
        if not document.get('model_id'):
            _identity(out, source)
        _files(out, source)
    else:
        _files(out, document)
    for key, label in (('selected_node', 'Destination'), ('source_node', 'From node'),
                       ('destination_node', 'To node'), ('archive_root', 'Archive')):
        if document.get(key):
            out.field(label, document[key] if key == 'archive_root' else names(document[key]))
    route = document.get('transfer_route')
    routes = {'direct-ssh-roce': 'Direct copy over the confirmed RoCE rail',
              'controller-stream-relay': 'Stream through controller pipes over confirmed RoCE rails; no controller model copy',
              'already-home': 'Home is already on the selected node'}
    # A copy that passes through other nodes says so on its route's own line.
    through = copy_route_lines({'passes_through': document.get('passes_through')}, names)
    if route == 'direct-ssh-roce' and through:
        routes['direct-ssh-roce'] = 'Copy over confirmed RoCE cables'
    if route:
        out.field('Copy route', '; '.join([routes.get(route, route), *through]))
    else:
        for line in through:
            out.field('Route', line)
    if 'home' in document:
        _home(out, document['home'], names)
    existing = document.get('existing_homes')
    if isinstance(existing, list):
        out.field('Known homes', len(existing))
        for candidate in existing:
            _home(out, candidate.get('home', candidate), names)
    if document.get('action') == 'reuse':
        out.field('Action', 'reuse matching existing files')
    elif document.get('action') == 'download' and document.get('kind') == 'pulsar-acquisition-plan':
        out.field('Action', 'download from Hugging Face')
    search = document.get('archive_search')
    if isinstance(search, dict):
        # Unknown is not absent: an archive that could not be read was not searched.
        out.field('Archive', {'searched': 'searched; it holds no copy of these files',
                              'unreadable': 'not read in full, so whether it holds these files is unknown',
                              'not-configured': 'not searched: no archive location is set'}
                  .get(search.get('state'), 'not searched'))
    actions = {'reuse': 'reuse verified prepared files', 'home-view': 'use files from the home',
               'copy': 'copy and verify local files', 'bind': 'bind this recipe to existing verified files',
               'rebind': ("take over verified files prepared before the cluster's membership changed; "
                          'nothing is copied or deleted'),
               'adopt': ('take over the folder no record names, after checking every file against the manifest; '
                         'nothing is copied or deleted'),
               'release-binding': 'release this prepared copy; its files stay (the home, or a shared copy)',
               'remove-copy': 'delete this prepared copy and its files'}
    for item in document.get('actions') or []:
        words = actions.get(item.get('action'), item.get('action', 'unknown action'))
        previous = item.get('previous') if isinstance(item.get('previous'), dict) else {}
        if item.get('action') == 'rebind' and previous.get('topology_id') \
                and previous.get('topology_id') == document.get('topology_id'):
            # Same saved cluster: only the role order of its nodes changed.
            words = ('take over verified files prepared for these nodes in another role order; '
                     'nothing is copied or deleted')
        out.field(f'Rank {item.get("rank", "?")}',
                  f'{names(item["node_id"]) if item.get("node_id") else "unknown node"}: {words}')
        if item.get('flare_access') == 'grant':
            out.field('Access', f'Let user {FLARE_UID} read files and list and enter directories.',
                      indent=2, label_width=8)
            if grant := item.get('flare_grant'):
                out.field('Home' if grant['is_home_view'] else 'Copy', grant['path'], indent=2, label_width=8)
                out.field('Rights', f"Files {grant['files']}, directories including the root {grant['directories']}.",
                          indent=2, label_width=8)
        elif item.get('flare_access') == 'verify':
            out.field('Access', f'Verify existing Flare access for user {FLARE_UID}.', indent=2, label_width=8)
        for line in copy_route_lines({'passes_through': item.get('passes_through')}, names):
            out.field('Route', line, indent=2, label_width=8)
    views = document.get('views')
    if isinstance(views, list):
        out.field('Copies', len(views))
        for view in views:
            _copy(out, view, names)
    for spec_id in document.get('dependent_spec_ids') or []:
        out.field('Depends on', spec_id)
    if operation == 'prepare' and document.get('review_token'):
        out.field('Review token', document['review_token'])
        out.emit('Use --review-token with --grant-flare-access and --yes to require this exact plan.')
    if capacity and document.get('kind') == 'pulsar-preparation-plan':
        _preparation_capacity(out, [document], names)
    elif capacity and document.get('kind') == 'pulsar-restore-plan':
        _restore_capacity(out, document)
    _blockers(out, document, names)
    if operation == 'acquire':
        out.emit('The complete source file list is available with --json.')
    if operation == 'remove':
        out.emit('Delete the home model files. No archive is required or checked.')
        out.emit(HOME_REMOVAL_RECOVERY)


def _observation(out: TerminalWriter, document: dict, names: NodeNames) -> None:
    out.emit('Storage check recorded')
    _identity(out, document)
    observation = document['observation']
    local_states = {'ready': 'files prepared at this check', 'missing': 'required files missing',
                    'changed': 'files changed; verification is required', 'unknown': 'not established'}
    archive_states = {'verified': 'contents verified against expected hashes in this check',
                      'present': 'directory present; contents not checked', 'missing': 'not found',
                      'unavailable': 'could not be checked', 'unknown': 'not established',
                      'not-configured': 'archive location is not configured'}
    out.field('Local files', local_states.get(observation.get('local_state'), 'not established'))
    out.field('Archive', archive_states.get(observation.get('archive_state'), 'not established'))
    prepared = observation.get('prepared') or {}
    if 'verified' in prepared and 'required' in prepared:
        unit="snapshot/rank checks" if "snapshots" in observation else "required ranks"
        out.field('Prepared', f'{prepared["verified"]} of {prepared["required"]} {unit}')
    if observation.get('checked_at'):
        out.field('Checked', observation['checked_at'])
    _blockers(out, observation, names)
    out.emit('Prepared files and a running service are separate states.')


def render(document: Any, *, operation: str, archive_action: str = '',
           writer: TerminalWriter | None = None, names: NodeNames | None = None) -> None:
    if not isinstance(document, dict):
        raise ValueError('storage result must be a JSON object')
    if operation not in OPERATIONS:
        raise ValueError('unsupported storage operation')
    if archive_action not in ('', 'create', 'verify'):
        raise ValueError('unsupported archive action')
    out = writer or TerminalWriter()
    names = names or NodeNames()
    kind = str(document.get('kind') or '')
    if kind in ("pulsar-acquisition-recovery-plan", "pulsar-acquisition-record-cleanup-plan",
                "pulsar-acquisition-discarded"):
        discarded = kind == "pulsar-acquisition-discarded"
        record_only = document.get("cleanup_scope") == "record_only"
        if record_only:
            out.emit("Acquisition record removed" if discarded else "Finish cleanup", role="heading")
            if discarded:
                out.emit("No model files changed.")
            else:
                out.emit("The staging directory is absent. Remove only the acquisition record. "
                         "No model files will change.")
        else:
            out.emit("Unfinished download discarded" if discarded else "Unfinished download review")
        _identity(out, document)
        out.field("Node", names(document["selected_node"]))
        out.emit("Acquisition ID")
        out.emit(document["acquisition_id"])
        if not discarded:
            if not record_only:
                out.emit("Permanently delete this stage and its private download cache."
                         if document["action"] == "discard" else
                         "Keep verified files. Replace invalid files and fetch missing files.")
            for label, key in (("Verified files", "verified_files"), ("Missing files", "missing_files"),
                               ("Invalid files", "invalid_files")):
                out.field(label, document[key])
            for label, key in (("Verified", "verified_bytes"), ("Download", "download_bytes"),
                               ("Available", "available_bytes"), ("Reserve", "reserve_bytes")):
                out.field(label, bytes_text(document[key]))
            if document.get("reclaimable_bytes"):
                out.field("Cleanup estimate", bytes_text(document["reclaimable_bytes"]))
            _blockers(out, document, names)
            out.emit("Review token")
            print(document["review_token"], file=out.stream)
        return
    if operation == 'files':
        from .file_inventory import render as render_files
        render_files(document, writer=out)
        return
    members=document.get('snapshots')
    if isinstance(members,dict):
        out.emit('Complete required snapshot set')
        _identity(out,document)
        for name,member in members.items():
            out.field('Snapshot',name)
            render(member,operation=operation,archive_action=archive_action,writer=out,names=names)
        return
    if kind == 'pulsar-preparation-set-plan':
        _plan(out,document,operation,names,capacity=False)
        _preparation_capacity(out, document['snapshots'], names)
        for member in document['snapshots']:
            out.field('Snapshot',member['snapshot'])
            _plan(out,member,operation,names,capacity=False,title=False)
        return

    if isinstance(document.get('plan'), dict):
        _plan(out, document['plan'], operation, names)
        pending = document.get('incomplete_preparations')
        if isinstance(pending, list) and pending:
            out.field('Incomplete preparations', len(pending))
            for row in pending:
                out.field('Pending node', names(row['node_id']) if row.get('node_id') else 'not recorded')
                if row.get('stage'):
                    out.field('Pending path', row['stage'])
        return
    if kind.endswith('-plan') or 'eligible' in document:
        _plan(out, document, operation, names)
        return
    if operation == 'check' and isinstance(document.get('observation'), dict):
        _observation(out, document, names)
        return
    if kind == 'pulsar-prepared-set':
        out.emit('Prepared files checked')
        _identity(out, document)
        _home(out, document.get('home'), names)
        for rank in document.get('ranks') or []:
            _copy(out, rank, names)
        out.emit('Each rank is a serving slot. Start is a separate operation.')
        return
    if 'prepared' in document and type(document['prepared']) is int:
        out.emit('Preparation complete')
        _identity(out, document)
        out.field('Prepared', f'{document["prepared"]} serving ranks')
        out.emit('Start is a separate operation.')
        return
    if kind == 'pulsar-archive-verification' or (operation == 'archive' and 'verified' in document):
        out.emit('Archive verified' if document.get('verified') is True
                 else 'Archive verification not established')
        _identity(out, document)
        _files(out, document)
        if document.get('verified') is True:
            out.emit('Archive contents match the expected file hashes.')
        return
    if isinstance(document.get('home'), dict):
        titles = {'acquire': 'Acquisition complete; home recorded',
                  'restore': 'Restoration complete; home recorded',
                  'move': 'Home location recorded'}
        out.emit(titles.get(operation, 'Home record'))
        if document.get('moved') is False:
            out.field('Movement', 'already on the selected node')
        if document.get('reused') is True:
            out.field('Source', 'verified existing files reused')
        manifest = document.get('manifest')
        _identity(out, manifest if isinstance(manifest, dict) else document['home'])
        if isinstance(manifest, dict):
            _files(out, manifest)
        _home(out, document['home'], names)
        if operation in ('acquire', 'restore'):
            out.emit('Prepare the required local files before starting this recipe.')
        return
    if type(document.get('pinned')) is bool:
        out.emit('Prepared copies pinned' if document['pinned'] else 'Prepared copies unpinned')
        _identity(out, document)
        if 'copies' in document:
            out.field('Copies', document['copies'])
        return
    if document.get('purged') is True:
        counts = [document.get(key) for key in ('bindings_removed', 'copies_removed', 'preparations_removed')]
        if any(type(count) is not int for count in counts):
            # An older Stack's result does not say what it removed.
            out.emit('Prepared copies released')
            _identity(out, document)
        elif not any(counts):
            out.emit('Nothing to purge')
            _identity(out, document)
            out.emit('This spec had no prepared copies or unfinished copies. Nothing was removed.')
            return
        else:
            released, deleted, preparations = counts
            out.emit('Purge complete')
            _identity(out, document)
            if released:
                out.field('Released', f"{released} prepared {'copy' if released == 1 else 'copies'} from this spec")
            if deleted:
                out.field('Deleted', f"the files of {deleted} prepared {'copy' if deleted == 1 else 'copies'}")
            if preparations:
                out.field('Removed', f"{preparations} unfinished {'copy' if preparations == 1 else 'copies'}")
    if document.get('purged') is True or document.get('removed') is True:
        if document.get('removed') is True:
            out.emit('Home removed')
            _identity(out, document)
        if document.get('shared_copies_retained'):
            out.field('Shared copies', f"{document['shared_copies_retained']} kept for other specs")
        if document.get('home_untouched') is True:
            out.field('Home', 'retained')
        if document.get('archive_untouched') is True:
            out.field('Archive', 'retained')
        return
    if operation == 'budget' and isinstance(document.get('nodes'), list):
        out.emit('Managed storage usage', role='heading')
        lines = budget_table(document['nodes'], names, out.width)
        # The table rows stay aligned; the notes after them wrap.
        for line in lines[:len(document['nodes']) + 1]:
            print(line, file=out.stream)
        for line in lines[len(document['nodes']) + 1:]:
            out.emit(line, subsequent_indent='  ')
        out.emit('Observed prepared-copy storage only; space is not reserved.')
        return
    raise ValueError('unrecognized storage result; inspect the machine-readable output with --json')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--operation', required=True, choices=OPERATIONS)
    parser.add_argument('--archive-action', default='', choices=('', 'create', 'verify'))
    args = parser.parse_args(argv)
    try:
        render(json.load(sys.stdin), operation=args.operation, archive_action=args.archive_action,
               names=NodeNames.saved())
        return 0
    except (ValueError, OSError, TypeError, KeyError) as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag='storage display')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
