"""Shared action rules for one snapshot and every known prepared view.

All ranks must be observed before destructive action. This planner never
interprets a missing observation as absence and never modifies files.

A plan's ``blockers`` are messages. ``blocker_details`` adds one entry per
cause, alongside them: a ``code``, the ``message`` it explains, the
``node_id`` when one node is involved, and a ``fix``. A container blocker also
names the container, its state, and the mount that covers the files. An
``unrecorded-destination`` blocker names the ``path`` of a folder that is
already where Prepare would copy and that no record names.

A preparation action ``rebind`` takes over this spec's copy on a serving node
that was made under another membership or position and still verifies: only
its records change, on the node and on the controller (decision D13).

A preparation action ``adopt`` exists only when Prepare is asked to
(``adopt_unrecorded``, the CLI's ``--adopt-unrecorded``): the folder no record
names at the rank's prepared copy ``path`` has the layout, manifest, file set
and sizes of this snapshot, and the run hashes every file before it records
the folder as the rank's copy (decision D7). Nothing is copied or deleted, and
it needs no budget.

A copy between two nodes that share no cable passes through the nodes
between them (a ring). Its plan says so: a ``copy`` action, or a move,
restore or archive plan, carries ``passes_through``, one entry per leg that
has a node in between: ``copies`` (``to`` or ``from`` the node), the
``node_id`` at the far end and the ``through`` node_ids in order. A copy
with no node in between has no such field. A route that cannot be made or
proven is a ``copy-route`` blocker that names the hop, and the plan is not
eligible.
"""
from __future__ import annotations

from pathlib import Path

from release_spec.flare_requirements import UID as FLARE_UID
from release_spec.serving_requirements import FLARE_ACCESS
from .integrity import StorageError
from .local import payload
from .node import UNRECORDED_DESTINATION_FIX, UNRECORDED_MISMATCH_FIX
from .state import checked_id, validate_home, validate_view, view_record_key, copy_references


from release_spec.serving import identity_fields, required_snapshots


def storage_reserve(total: int, reserve=None) -> int:
    """Disk reserve for a new copy, independent of the existing prepared file inventory."""
    if type(total) is not int or total < 0:
        raise StorageError('storage usage is not observable')
    value = int(reserve) if reserve not in (None, '') else max(64 * 1024**3, total * 5 // 100)
    if value < 0:
        raise StorageError('storage reserve and copy budget must be nonnegative')
    return value


def storage_budget(space: dict, reserve=None, limit=None, *, path: str | None = None) -> dict:
    """Apply the existing prepared-copy allowance to an observed filesystem."""
    if any(type(space.get(key)) is not int or space[key] < 0 for key in ('available', 'used', 'total')):
        raise StorageError('storage usage is not observable')
    reserve = storage_reserve(space['total'], reserve)
    limit = int(limit) if limit not in (None, '') else max(0, space['available'] + space['used'] - reserve)
    if limit < 0:
        raise StorageError('storage reserve and copy budget must be nonnegative')
    return {**space, 'reserve': reserve, 'limit': limit, **({'path': path} if path else {})}


def require_observations(node_ids: list[str], observations: list[dict]) -> dict[str, dict]:
    if len(node_ids) != len(set(node_ids)) or not node_ids:
        raise StorageError('operation requires unique confirmed nodes')
    result = {}
    for item in observations:
        key = item.get('node_id')
        if key not in node_ids or key in result:
            raise StorageError('unexpected or duplicate node observation')
        if item.get('observable') is not True or not isinstance(item.get('containers'), list):
            raise StorageError('a required node or its containers are unobservable')
        result[key] = item
    if set(result) != set(node_ids):
        raise StorageError('not every required node was observed')
    return result


# Labels on containers that Pulsar started for a spec.
MANAGED_LABEL = 'io.pulsar.gb10.managed'
SPEC_LABEL = 'io.pulsar.gb10.spec-id'
# The catalog spec a service was started for; Stop finds services by it.
SELECTED_SPEC_LABEL = 'io.pulsar.gb10.selected-spec-id'
CONF_LABEL = 'io.pulsar.gb10.conf'


def _covering_mount(record: dict, mounts: list) -> str | None:
    """The first mount that is the record's files, contains them, or lies inside them."""
    for p in mounts:
        if (p == record['hub_path'] or p == record['path'] or
                record['path'].startswith(p.rstrip('/') + '/') or
                p.startswith(record['hub_path'].rstrip('/') + '/')):
            return p
    return None


def container_references(record: dict, observations: dict[str, dict]) -> list[dict]:
    node = observations.get(record['node_id'])
    if node is None:
        raise StorageError('managed location is outside current observable membership')
    references = []
    for container in node['containers']:
        mounts = container.get('mounts')
        if not isinstance(mounts, list):
            raise StorageError('container mounts are unobservable')
        if _covering_mount(record, mounts) is not None:
            references.append(container)
    return references


def _nested(one: str, other: str) -> bool:
    """Whether two absolute paths are the same, or one lies inside the other."""
    a, b = one.rstrip('/') + '/', other.rstrip('/') + '/'
    return a.startswith(b) or b.startswith(a)


def detail(code: str, message: str, fix: str, node_id: str | None = None, **fields) -> dict:
    return {'code': code, 'message': message, **({'node_id': node_id} if node_id else {}), 'fix': fix, **fields}


COPY_ROUTE_FIX = 'check the cables and SSH servers of the machines named, then preview again'


def with_copy_routes(plan: dict, routes: list[dict]) -> dict:
    """PLAN with each copy action's route, as the copy will run it.

    ROUTES has one entry per copy action, by its ``slot`` in the actions:
    ``passes_through`` (the legs with a node in between) and, when the route
    cannot be made or proven, the ``refusal`` that says why."""
    actions = [dict(action) for action in plan['actions']]
    blockers, details = list(plan['blockers']), list(plan.get('blocker_details') or [])
    for route in routes:
        action = actions[route['slot']]
        if action['action'] != 'copy':
            raise StorageError('a copy route belongs to a copy action')
        if route.get('passes_through'):
            action['passes_through'] = route['passes_through']
        if route.get('refusal'):
            blockers.append(f"{action['node_id']}: {route['refusal']}")
            details.append(detail('copy-route', blockers[-1], COPY_ROUTE_FIX, action['node_id']))
    result = {**plan, 'actions': actions, 'eligible': not blockers, 'blockers': blockers,
              'blocker_details': details}
    if result['eligible'] and any(item.get('flare_access') == 'grant' for item in actions):
        from .menu_review import fingerprint
        result['review_token'] = fingerprint('prepare', result['spec_id'], result)
    return result


def with_copy_route(plan: dict, node_id: str, passes_through: list, refusal: str = '') -> dict:
    """A plan of one copy to or from NODE_ID (move, restore, archive) with its route.
    A copy with no node in between and no refusal leaves the plan unchanged."""
    plan = {**plan, **({'passes_through': passes_through} if passes_through else {})}
    if refusal:
        message = f'{node_id}: {refusal}'
        plan.update(eligible=False, blockers=[*(plan.get('blockers') or []), message],
                    blocker_details=[*(plan.get('blocker_details') or []),
                                     detail('copy-route', message, COPY_ROUTE_FIX, node_id)])
    return plan


def container_details(record: dict, observations: dict[str, dict], message: str,
                      topology_id: str | None = None) -> list[dict]:
    """One blocker detail for each container, running or stopped, that mounts the record's files.

    TOPOLOGY_ID, the saved cluster's identity when the caller knows it, tells
    a Pulsar container of an earlier saved cluster apart: Stop refuses it, so
    its fix is the Docker removal, and the container carries
    ``earlier_cluster``."""
    details = []
    for container in container_references(record, observations):
        labels = container.get('labels') if isinstance(container.get('labels'), dict) else {}
        # Overrides give the container a distinct effective spec-id; Stop needs the selected one.
        spec_id = (labels.get(SELECTED_SPEC_LABEL) or labels.get(CONF_LABEL) or labels.get(SPEC_LABEL)
                   if labels.get(MANAGED_LABEL) == 'true' else None)
        running = container.get('running')
        state = 'running' if running is True else 'stopped' if running is False else 'unknown'
        earlier = False
        if spec_id and topology_id:
            # The planner runs on the controller, beside scripts/.
            from scripts.service_state import earlier_cluster_fix, left_from_earlier_cluster
            earlier = left_from_earlier_cluster(labels, topology_id)
        if earlier:
            fix = earlier_cluster_fix(container.get('id') or '')
        else:
            fix = (f'stop the Pulsar service for spec {str(spec_id)[:12]}' if spec_id
                   else 'remove the container or its mount; Pulsar never removes it')
        details.append(detail('container-reference', message, fix, record['node_id'],
                              container={'id': container.get('id'),
                                         'name': str(container.get('name') or str(container.get('id'))[:12]),
                                         'state': state, **({'spec_id': spec_id} if spec_id else {}),
                                         **({'earlier_cluster': True} if earlier else {})},
                              mount=_covering_mount(record, container['mounts']), path=record['path']))
    return details


def removal_plan(*, home: dict, views: list[dict], node_ids: list[str], observations: list[dict],
                 topology_id: str | None = None) -> dict:
    validate_home(home)
    checked = require_observations(node_ids, observations)
    dependencies = [validate_view(v) for v in views if v['snapshot_manifest_id'] == home['snapshot_manifest_id']]
    blockers, details = [], []
    if dependencies:
        blockers.append('prepared copies still depend on this home; explicitly purge them first')
        details.append(detail('dependent-copies', blockers[-1], 'purge the prepared copies of each dependent spec first'))
    message = 'a container still references the home, including stopped containers'
    references = container_details(home, checked, message, topology_id)
    if references:
        blockers.append(message)
        details += references
    return {'kind': 'pulsar-home-removal-plan', 'snapshot_manifest_id': home['snapshot_manifest_id'],
            'eligible': not blockers, 'blockers': blockers, 'blocker_details': details, 'home': home,
            'dependent_spec_ids': sorted({v['spec_id'] for v in dependencies})}


def purge_plan(*, views: list[dict], node_ids: list[str], observations: list[dict],
               all_views: list[dict] | None = None, topology_id: str | None = None) -> dict:
    checked = require_observations(node_ids, observations)
    blockers, details = [], []
    selected = {view_record_key(v) for v in views}
    actions = []
    for view in views:
        validate_view(view)
        if view['pinned']:
            blockers.append(f"prepared copy for {view['spec_id']} is pinned; explicitly unpin first")
            details.append(detail('pinned', blockers[-1], 'unpin the prepared copies first', view['node_id']))
        message = f"a container references the prepared copy for {view['spec_id']}"
        references = container_details(view, checked, message, topology_id)
        if references:
            blockers.append(message)
            details += references
        remaining = [v for v in copy_references(view, views if all_views is None else all_views)
                     if view_record_key(v) not in selected]
        actions.append({'rank':view['rank'], 'node_id':view['node_id'],
                        'action':'release-binding' if remaining or view['is_home_view'] else 'remove-copy',
                        'retained_bindings':len(remaining)})
    return {'kind': 'pulsar-purge-plan', 'eligible': not blockers, 'blockers': blockers,
            'blocker_details': details, 'views': views, 'actions': actions}


def preparation_candidates(*, spec: dict, home: dict, node_id: str, views: list[dict],
                           transactions: list[dict] = ()) -> list[dict]:
    """Prefer this recipe's binding, then deterministic copies of the same bytes."""
    candidates = [validate_view(v) for v in views if v['node_id'] == node_id
                  and v['snapshot_manifest_id'] == home['snapshot_manifest_id']]
    current = [v for v in candidates if v['spec_id'] == spec['spec_id']]
    if len(current) > 1:
        raise StorageError('recipe has ambiguous prepared bindings on one node')
    if current or node_id == home['node_id']:
        return current
    if any(v.get('spec_id') == spec['spec_id'] and v.get('node_id') == node_id
           and v.get('snapshot_manifest_id') == home['snapshot_manifest_id'] for v in transactions):
        return []  # Resume owned staging; sharing must not silently discard it.
    result, seen = [], set()
    for candidate in sorted(candidates, key=lambda v: (v['hub_path'], v['spec_id'])):
        if not candidate['is_home_view'] and candidate['path'] not in seen:
            copy_references(candidate, candidates)  # Reject conflicting ownership.
            seen.add(candidate['path'])
            result.append(candidate)
    return result


def flare_grant(path: str, is_home_view: bool) -> dict:
    """The exact snapshot mount and named-user rights, including the root directory."""
    return {'path': path, 'is_home_view': is_home_view,
            **{key: FLARE_ACCESS[key] for key in ('uid', 'files', 'directories')}}


def _flare_action(action, spec, record, views, observed, checked, destination, allow_grant):
    """A storage action and a permission change are separate decisions."""
    if action == 'copy':
        # A matching interrupted transfer reserves its missing destination.
        # The node reports retained_bytes only after validating that transaction.
        if (destination.get('state') != 'missing'
                or (destination.get('recorded') and 'retained_bytes' not in destination)):
            return 'blocked', 'Could not confirm an unused destination for the Flare copy'
        needed = True
    elif action == 'adopt':
        needed = destination.get('needs_grant')
    else:
        access = observed.get('flare_access') or {}
        if access.get('error'):
            return 'blocked', access['error']
        needed = access.get('needs_grant')
    if needed is False:
        return 'verify', None
    if needed is not True:
        return 'blocked', 'Could not check Flare snapshot permissions'
    if record is None:
        path = destination.get('path')
        if not isinstance(path, str) or not path.startswith('/'):
            return 'blocked', 'Could not check the Flare copy destination'
        record = {'node_id': observed['node_id'], 'hub_path': path, 'path': path}
    elif any(v['spec_id'] != spec['spec_id'] for v in copy_references(record, views)):
        return 'blocked', 'Flare cannot change a snapshot shared by another recipe'
    if container_references(record, checked):
        return 'blocked', 'A container mounts the snapshot that needs Flare access'
    if not allow_grant:
        return 'grant', f'Flare user {FLARE_UID} needs read access. Preview again with --grant-flare-access.'
    return 'grant', None


def preparation_plan(*, spec: dict, home: dict, node_ids: list[str], topology_id: str,
                     observations: list[dict], views: list[dict], budgets: dict[str, dict], snapshot: str = "target",
                     confirmed_node_ids: list[str] | None = None, adopt_unrecorded: bool = False,
                     grant_flare_access: bool = False) -> dict:
    from release_spec import verify_spec
    spec = verify_spec(spec)
    validate_home(home)
    manifest = required_snapshots(spec)[snapshot]['snapshot_manifest']
    if home['snapshot_manifest_id'] != manifest['manifest_id']:
        raise StorageError('home and spec manifests differ')
    confirmed = node_ids if confirmed_node_ids is None else confirmed_node_ids
    if (len(node_ids) != identity_fields(spec)['geometry']['nodes'] or len(set(confirmed)) != len(confirmed)
            or not set(node_ids) <= set(confirmed) or home['node_id'] not in confirmed):
        raise StorageError('serving nodes and snapshot home must belong to confirmed membership')
    checked = require_observations(node_ids, observations)
    blockers, details = [], []
    previous = {v['node_id']: validate_view(v) for v in views if v['spec_id'] == spec['spec_id'] and
                (spec['schema_version'] == 2 or v['snapshot_manifest_id'] == manifest['manifest_id'])}
    actions = []
    for rank, node_id in enumerate(node_ids):
        old = previous.get(node_id)
        obs = checked[node_id]
        source_matches = bool(old and (
            (node_id == home['node_id'] and old['is_home_view'] and old['path'] == home['path'] and old['hub_path'] == home['hub_path'])
            or (node_id != home['node_id'] and not old['is_home_view'])))
        view_ready = bool(source_matches and old['topology_id'] == topology_id and
                          old['rank'] == rank and
                          old['snapshot_manifest_id'] == manifest['manifest_id'] and
                          obs.get('view_verified') is True)
        if view_ready:
            action = 'reuse'
        elif node_id == home['node_id']:
            action = 'home-view'
        else:
            action = 'copy'
        candidate = obs.get('reuse_view')
        if not old and node_id != home['node_id'] and candidate is not None:
            validate_view(candidate)
            if (candidate['node_id'] != node_id or candidate['is_home_view']
                    or candidate['snapshot_manifest_id'] != manifest['manifest_id']
                    or candidate['spec_id'] == spec['spec_id']):
                raise StorageError('reuse candidate does not identify another recipe working copy')
            if obs.get('view_verified') is not True:
                blockers.append(f'{node_id}: reusable prepared copy failed verification')
                details.append(detail('reuse-unverified', blockers[-1],
                                      'check the other recipe that shares this copy, then retry', node_id))
            else:
                action = 'bind'
        if old and not view_ready:
            message = f'{node_id}: existing prepared copy is pinned or referenced'
            references = container_details(old, checked, message, topology_id)
            # D13: a copy on this node made under an earlier membership or
            # position, whose files still verify, is taken over: only its
            # record's topology_id and rank change. No file is copied or
            # deleted, so a pin does not block it and stays. A container that
            # mounts it still blocks, as before, whatever its state.
            takeover = (source_matches and old['snapshot_manifest_id'] == manifest['manifest_id']
                        and obs.get('view_verified') is True and not references)
            if takeover:
                action = 'rebind'
            elif old['pinned'] or references:
                blockers.append(message)
                if old['pinned']:
                    details.append(detail('pinned', message, 'unpin the prepared copies first', node_id))
                details += references
            else:
                blockers.append(f'{node_id}: explicitly purge the changed prepared copy before preparing')
                details.append(detail('changed-copy', blockers[-1], 'purge the prepared copies, then prepare', node_id))
        destination = obs.get('destination')
        if action == 'copy' and isinstance(destination, dict) and destination.get('state') == 'present':
            # The node reports its own records; the merged views add the controller's.
            # Only this node's views count: other nodes use the same path strings.
            path = destination.get('path')
            if not isinstance(path, str) or not path:
                raise StorageError('prepared copy destination observation has no path')
            named = destination.get('recorded') is True or any(
                _nested(path, v[field]) for v in views if v.get('node_id') == node_id
                for field in ('hub_path', 'path'))
            # D7: asked to (--adopt-unrecorded), Prepare takes over a folder
            # whose layout, manifest and sizes match; the run hashes every file
            # before it records it. Otherwise, or when it does not match, it stops.
            if not named and adopt_unrecorded and destination.get('adoptable') is True:
                action = 'adopt'
            elif not named:
                blockers.append(f'{node_id}: a folder already exists at the prepared copy path {path} '
                                'and no Pulsar record names it')
                mismatch = destination.get('mismatch') if adopt_unrecorded else None
                details.append(detail('unrecorded-destination', blockers[-1],
                                      f'It cannot be taken over: {mismatch}. {UNRECORDED_MISMATCH_FIX}'
                                      if mismatch else UNRECORDED_DESTINATION_FIX, node_id, path=path))
        budget = budgets.get(node_id)
        destination = destination or {}
        retained = destination.get('retained_bytes', 0)
        if type(retained) is not int or not 0 <= retained <= manifest['total_bytes']:
            raise StorageError('invalid retained byte count')
        needed = manifest['total_bytes'] - retained
        replace_size = destination.get('replace_size', 0)
        replace_allocated = destination.get('replace_allocated', 0)
        if any(type(n) is not int or not 0 <= n <= needed for n in (replace_size, replace_allocated)):
            raise StorageError('invalid size of incomplete staged files')
        if action == 'copy':
            if not isinstance(budget, dict) or any(not isinstance(budget.get(k), int) or isinstance(budget[k], bool) or budget[k] < 0 for k in ('available', 'reserve', 'used', 'limit')):
                raise StorageError('every copy target requires an observable storage budget')
            if budget['available'] - budget['reserve'] < needed - replace_allocated or budget['used'] + needed - replace_size > budget['limit']:
                blockers.append(f'{node_id}: insufficient copy budget or disk space')
                details.append(detail('insufficient-space', blockers[-1],
                                      'free space or purge unused prepared copies on this node', node_id))
        actions.append({'rank': rank, 'node_id': node_id, 'action': action,
                        **({'remaining_bytes': needed, 'replace_size': replace_size, 'replace_allocated': replace_allocated}
                           if action == 'copy' and (retained or replace_size or replace_allocated) else {}),
                        **({'source_view':candidate} if action == 'bind' else {}),
                        **({'path': destination['path']} if action == 'adopt' else {}),
                        **({'previous': {'topology_id': old['topology_id'], 'rank': old['rank']}}
                           if action == 'rebind' else {})})
        if spec['recipe'].get('engine', {}).get('name') == 'flare':
            record = {**home, 'is_home_view': True} if node_id == home['node_id'] else old or candidate
            access, problem = _flare_action(action, spec, record, views, obs, checked, destination,
                                            grant_flare_access)
            actions[-1]['flare_access'] = access
            if access == 'grant':
                path = record['path'] if record else str(payload(Path(destination['path']), manifest))
                actions[-1]['flare_grant'] = flare_grant(path, node_id == home['node_id'])
            if problem:
                blockers.append(f'{node_id}: {problem}')
                details.append(detail('flare-access', blockers[-1],
                                      'Review the Flare snapshot permissions on this node before preparing.', node_id))
    return {'kind': 'pulsar-preparation-plan', 'spec_id': spec['spec_id'],
            'snapshot_manifest_id': manifest['manifest_id'], 'topology_id': topology_id,
            'eligible': not blockers, 'blockers': blockers, 'blocker_details': details, 'actions': actions,
            'total_bytes': manifest['total_bytes'], 'file_count': manifest['file_count'], 'budgets': budgets,
            **({'snapshot': snapshot} if spec['schema_version'] == 3 else {})}


def preparation_set_plan(spec: dict, plans: list[dict]) -> dict:
    expected = required_snapshots(spec)
    if len(plans) != len(expected) or {p['snapshot'] for p in plans} != set(expected):
        raise StorageError('preparation plan must cover every required snapshot')
    placement = None
    for plan in plans:
        manifest = expected[plan['snapshot']]['snapshot_manifest']
        ranks = [(a['rank'], a['node_id']) for a in plan['actions']]
        if (plan['spec_id'] != spec['spec_id'] or plan['snapshot_manifest_id'] != manifest['manifest_id']
                or plan['total_bytes'] != manifest['total_bytes']
                or [rank for rank, _ in ranks] != list(range(spec['recipe']['geometry']['nodes']))):
            raise StorageError('snapshot preparation plan differs from the selected recipe')
        binding = (plan['topology_id'], ranks)
        if placement is not None and placement != binding:
            raise StorageError('snapshot preparation plans select different ranks')
        placement = binding
    blockers = [f"{p['snapshot']}: {b}" for p in plans for b in p['blockers']]
    details = [{**d, 'snapshot': p['snapshot'], 'message': f"{p['snapshot']}: {d['message']}"}
               for p in plans for d in p.get('blocker_details') or []]
    totals = {}
    counted = set()
    for plan in plans:
        for action in plan['actions']:
            node = action['node_id']
            key = (node, plan['snapshot_manifest_id'])
            if action['action'] == 'copy' and key not in counted:
                counted.add(key)
                needed, replace_size, replace_allocated = totals.get(node, (0, 0, 0))
                totals[node] = (needed + action.get('remaining_bytes', plan['total_bytes']),
                                replace_size + action.get('replace_size', 0),
                                replace_allocated + action.get('replace_allocated', 0))
    for plan in plans:
        for node, (needed, replace_size, replace_allocated) in totals.items():
            budget = plan['budgets'][node]
            if budget['available'] - budget['reserve'] < needed - replace_allocated or budget['used'] + needed - replace_size > budget['limit']:
                message = f'{node}: insufficient combined snapshot copy budget or disk space'
                if message not in blockers:
                    details.append(detail('insufficient-space', message,
                                          'free space or purge unused prepared copies on this node', node))
                blockers.append(message)
    return {'kind':'pulsar-preparation-set-plan','spec_id':spec['spec_id'],
            'eligible':not blockers,'blockers':sorted(set(blockers)),'blocker_details':details,'snapshots':plans}
