"""Stable public result envelopes around Stack-owned actions and documents."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from release_spec import serving
from scripts.document_cli import ERROR_CODES, CommandParser, UsageError, emit, failure
from model_library.verification_process import Cancelled, run_command


class ActionFailed(RuntimeError):
    """A Stack script exited unsuccessfully; its diagnostic is already on stderr."""
    def __init__(self, message, returncode=None):
        super().__init__(message)
        self.returncode = returncode


class ScriptUsageError(UsageError):
    """A Stack script rejected its command line; its error line is already on stderr."""


class Refused(RuntimeError):
    """The command line was fine, but the recorded or observed state refused the action."""


class PrivacyCheckFailed(RuntimeError):
    """A publication privacy check ran and found problems; details hold one record per finding."""
    def __init__(self, scope, findings):
        rules = sorted({finding['rule'] for finding in findings})
        super().__init__(f"{scope} privacy check found {len(findings)} problem(s): {', '.join(rules)}")
        self.envelope_details = [{'field': 'privacy', **finding} for finding in findings]


def privacy_findings(scope, findings):
    """Report scanner findings on stderr, as the scanners do, then refuse.

    A scanner message can quote what it matched, such as an address, so the
    envelope's details name only the rule and where it matched. A finding in a
    file name is the name itself, so its path is left out (null).
    """
    for f in findings:
        print(f"  {f.path}:{f.location}: [{f.rule}] {f.message}", file=sys.stderr)
    rows = []
    for f in findings:
        in_name = f.location == 'path'
        rows.append({'rule': f.rule, 'path': None if in_name else f.path, 'location': f.location,
                     'message': f'{f.rule} in a file name' if in_name else f'{f.rule} at {f.path}:{f.location}'})
    raise PrivacyCheckFailed(scope, rows)


class CheckIncomplete(RuntimeError):
    """A check could not run or finish; it printed no report, so nothing was established."""


class StackOutputError(Exception):
    """A Stack script succeeded but its stdout was not the promised JSON."""


class StatusFailed(RuntimeError):
    """Status found no service, or could not establish whether one exists."""
    def __init__(self, code, message, details):
        super().__init__(message)
        self.code = code
        self.envelope_details = details


class ModelFailed(RuntimeError):
    """A model operation recorded a structured error for the --json envelope."""
    def __init__(self, code, message, details):
        super().__init__(message)
        self.code = code
        self.envelope_details = details


class StartBlocked(RuntimeError):
    """Start refused; envelope_details holds one record per start blocker, and
    the error's checks what start checked before it stopped."""
    def __init__(self, message, blockers, checks=None):
        super().__init__(message)
        self.envelope_details = blockers
        self.envelope_extra = {'checks': checks or []}


def redact_diagnostic(value):
    from scripts.check_publishable_privacy import SECRET_PATTERNS
    for _,pattern in SECRET_PATTERNS:
        value=pattern.sub('<credential>',value)
    value=re.sub(r'(?i)(bearer\s+|--api-key(?:=|\s+)|(?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s\"\x27]+',r'\1<credential>',value)
    for name,secret in os.environ.items():
        if len(secret)>=4 and re.search(r'(?i)(?:^|_)(?:TOKEN|PASSWORD|SECRET|CREDENTIAL|API_KEY)(?:_|$)',name):
            value=value.replace(secret,'<credential>')
    return value


def producer_provenance():
    commit = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--verify', 'HEAD'],
                            text=True, capture_output=True)
    dirty = subprocess.run(['git', '-C', str(ROOT), 'status', '--porcelain'], text=True, capture_output=True)
    return {'stack_commit': commit.stdout.strip() if commit.returncode == 0 else None,
            'working_tree_dirty': bool(dirty.stdout) if dirty.returncode == 0 else None}


# Codes status.sh may record in its error file for the --json envelope.
STATUS_ERROR_CODES = ('service_absent', 'service_state_unknown', 'invalid_stack_output')

# Codes model-library.sh may record in its error file for the --json envelope.
MODEL_ERROR_CODES = ('archive_record_failed',)


def status_error(path):
    """status.sh's recorded error; an unreadable record is a Stack defect."""
    try:
        error = serving.load_json(path)
        code, message, details = error['code'], error['message'], error['details']
        if code not in STATUS_ERROR_CODES or not isinstance(message, str) or not isinstance(details, list):
            raise ValueError('unsupported status error record')
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise StackOutputError('status wrote an unreadable error record; this is a Stack defect') from exc
    return code, message, details


def model_error(path):
    """model-library.sh's recorded error; an unreadable record is a Stack defect."""
    try:
        error = serving.load_json(path)
        code, message, details = error['code'], error['message'], error['details']
        if (code not in MODEL_ERROR_CODES or not isinstance(message, str) or not message
                or not isinstance(details, list) or not details
                or any(not isinstance(item, dict) for item in details)):
            raise ValueError('unsupported model error record')
        if code == 'archive_record_failed':
            item = details[0]
            manifest_id = item.get('snapshot_manifest_id')
            snapshot = item.get('snapshot')
            verify_command = item.get('verify_command')
            if (item.get('field') != 'archive_record'
                    or not isinstance(manifest_id, str) or not re.fullmatch(r'[0-9a-f]{64}', manifest_id)
                    or (snapshot is not None and (not isinstance(snapshot, str) or not snapshot))
                    or item.get('archive_verified') is not True
                    or item.get('record_state') != 'unconfirmed'
                    or not isinstance(verify_command, str) or not verify_command
                    or not isinstance(item.get('message'), str) or not item['message']):
                raise ValueError('incomplete archive_record_failed details')
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise StackOutputError('model operation wrote an unreadable error record; this is a Stack defect') from exc
    return code, message, details


# Private status the lifecycle scripts use for command-line mistakes (usage_die
# in lib.sh) while --json is active, so they are reported as usage_error.
USAGE_EXIT = 64


def _signal_number(returncode):
    """Signal number carried by a negative or 128+signal exit status, or None."""
    if returncode is None:
        return None
    if returncode < 0:
        return -returncode
    if 128 < returncode <= 160:
        return returncode - 128
    return None


def check_report(stdout, is_report):
    """The report a check printed before exiting with its failed-condition status, or None."""
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) and is_report(document) else None


def guarded_stop_verified(output):
    try:
        result = json.loads(output)
        return (isinstance(result, dict) and result.get('kind') == 'pulsar-guarded-serving-result'
                and result.get('requested_stop') is True and result.get('status') == 'stopped'
                and result['phases']['cleanup']['complete'] is True)
    except (ValueError, KeyError, TypeError):
        return False


def execute(script, args, *, json_result=False, env=None, report=None, preserve_signals=False):
    """Run a Stack script. report, for a check command, recognizes the report the
    check printed when its condition failed: under --json that report is the
    result, not an error, so callers read what it found."""
    env = {**(os.environ if env is None else env), 'PULSAR_USAGE_EXIT': str(USAGE_EXIT)}
    try:
        policy = {'accepted_cancellation': guarded_stop_verified} if script == 'scripts/guarded-serving.sh' else {}
        result = run_command(['bash', str(ROOT / script), *map(str, args)], env=env, cwd=ROOT, **policy)
    except Cancelled as exc:
        if exc.diagnostic:
            detail = redact_diagnostic(exc.diagnostic)[-4000:]
            raise Cancelled(detail+'\n'+str(exc), signum=exc.exit_code-128, confirmed=exc.confirmed) from exc
        raise
    diagnostic=redact_diagnostic(result.stderr)
    if diagnostic:
        # Worker reporting can drop the final newline; the next shell prompt needs it.
        print(diagnostic, file=sys.stderr, end='' if diagnostic.endswith('\n') else '\n')
    if result.returncode:
        signum = _signal_number(result.returncode) if preserve_signals else None
        if signum is not None:
            if result.stdout:
                print(redact_diagnostic(result.stdout), file=sys.stderr, end='')
            summary = f'Stack command interrupted by signal {signum}'
            detail = (diagnostic.strip() or redact_diagnostic(result.stdout).strip())[-4000:]
            raise Cancelled(f'{detail}\n{summary}' if detail else summary,
                            signum=signum, confirmed=True)
        found = check_report(result.stdout, report) if report and result.returncode != USAGE_EXIT else None
        if found is not None:
            return found
        if report and result.returncode == ERROR_CODES['check_incomplete'][0]:
            # The check's own status for "could not run": the same exit as without --json.
            raise CheckIncomplete((diagnostic.strip() or 'the check could not run')[-4000:])
        if result.stdout:
            print(redact_diagnostic(result.stdout), file=sys.stderr, end='')
        if result.returncode == USAGE_EXIT:
            lines = [line for line in diagnostic.strip().splitlines() if line.strip()]
            raise ScriptUsageError('arguments', (lines[-1] if lines else 'invalid arguments').split('error: ', 1)[-1])
        raise ActionFailed((diagnostic.strip() or redact_diagnostic(result.stdout).strip() or 'Stack action failed')[-4000:],
                           result.returncode)
    if json_result:
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise StackOutputError(f'{script} returned output that is not JSON; this is a Stack defect') from exc
    if result.stdout:
        print(result.stdout, file=sys.stderr, end='')
    return {'completed': True}


def measurement(args):
    from release_spec import measurement as m
    parser = CommandParser(prog='pulsar evidence measurement')
    parser.add_argument('--operation', required=True, choices=['compare-captures', 'benchmark-serving',
        'evaluate-gsm8k', 'validate-soak', 'verify-snapshot-manifest', 'serve-smoke', 'observe-resources'])
    parser.add_argument('--input', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--validate', action='store_true', help='validate a complete measurement document')
    options = parser.parse_args(args)
    value = serving.load_json(options.input)
    if options.validate:
        document=m.validate_measurement(value)
        if document['operation'] != options.operation:
            raise ValueError('measurement operation differs from request')
        m.write_measurement(Path(options.out).absolute(),document)
        return document
    serving.closed(value, {'completion', 'reason', 'payload'}, 'measurement input')
    builders = {'compare-captures': m.build_compare_measurement, 'evaluate-gsm8k': m.build_accuracy_measurement,
        'validate-soak': m.build_soak_measurement, 'verify-snapshot-manifest': m.build_identity_measurement,
        'serve-smoke': m.build_serve_smoke_measurement, 'observe-resources': m.build_resource_measurement}
    if options.operation == 'benchmark-serving':
        document = m.build_benchmark_measurement(completion=value['completion'], reason=value['reason'], **value['payload'])
    else:
        document = builders[options.operation](**value)
    m.write_measurement(Path(options.out).absolute(), document)
    return document


def policy(args):
    from release_spec.baseline_policy import load_supported_policy, SUPPORTED_POLICY_DIGESTS
    if len(args) != 2 or args[0] != 'show' or args[1] not in SUPPORTED_POLICY_DIGESTS:
        raise UsageError('arguments', 'usage: pulsar policy show baseline-v1|baseline-v2 --json')
    document, digest = load_supported_policy(ROOT / 'policy' / (args[1] + '.json'))
    return {'policy': document, 'policy_digest': digest}


def evaluate(args):
    from release_spec.measurement import atomic_write_json
    from release_spec.evidence_v2 import evaluate_measurements
    parser=CommandParser(prog='pulsar evidence evaluate')
    parser.add_argument('--spec-file', required=True)
    parser.add_argument('--policy-file', required=True)
    parser.add_argument('--measurements-dir', required=True)
    parser.add_argument('--out', required=True)
    options=parser.parse_args(args)
    spec=serving.load_spec(options.spec_file)
    result,_=evaluate_measurements(spec,options.policy_file,options.measurements_dir)
    target=Path(options.out).absolute()
    if target.exists():
        raise ValueError('evaluation output already exists; choose a new run directory')
    target.mkdir(mode=0o700,parents=True)
    atomic_write_json(target/'evaluation.json',result)
    return result


# Human help for commands that group subcommands. Their --help --json result
# remains the usage dictionary dispatch returns.
COMMAND_HELP = {
    'image': """\
usage: pulsar image check SPEC [--node NODE] [--spec-file FILE] [--json]
       pulsar image stage SPEC [--node NODE] [--spec-file FILE] (--plan | --yes) [--pull | --export-tag repository:tag] [--json]
       pulsar image stage SPEC [--spec-file FILE] --yes --plan-id ID (--pull | --export-tag repository:tag) [--json]
       pulsar image stage --flare-plan ID [options] (--plan | --yes) [--json]

Check or stage the spec's pinned image on its serving nodes; staging never starts or replaces a service.

  check SPEC        Verify the pinned image on every serving node; never pulls
  stage SPEC        Copy the pinned image from this node to serving nodes that lack it
  --plan            Preview the stage without changing any node
  --plan-id ID      Apply the reviewed Flare stage. Its default preview uses the registry
  --flare-plan ID   Use a draft Flare plan. See image stage --flare-plan --help
  --yes             Apply the stage that --plan previewed
  --pull            Pull the exact pinned digest from its registry instead of copying
  --export-tag repository:tag  Copy a full repository:tag verified against the pinned digest and image ID
  --node NODE       One-node spec: the serving node, by hostname or node ID
  --spec-file FILE  Use an explicit workbench candidate
  --json            Print the result as JSON

SPEC is the complete 64-character spec ID. A multi-node spec uses its confirmed serving nodes; omit --node. Each command's --help lists every option.
""",
    'guarded': """\
usage: pulsar guarded template --entrypoint-json ARRAY [--json]
       pulsar guarded validate --spec-file FILE [--json]
       pulsar guarded run --spec-file FILE --spec-id SHA256 --output-dir NEW_DIR --yes [--detach [--bind-client]] [--request-id ID] [--json]
       pulsar guarded stop --output-dir DIR --run-id SHA256 [--json]
       pulsar guarded reconcile --output-dir DIR --run-id SHA256 [--json]

Run a bounded serving trial of a guarded spec, separately from ordinary start; it never downloads model files, pulls an image or replaces a service.

  template   Generate a serving-guard policy for the image's entrypoint
  validate   Check that a spec selects this Stack's serving-guard program; nothing runs
  run        Run a bounded trial in the foreground or as a controller job
  stop       Ask a running trial to stop; its final result.json records cleanup
  reconcile  After verified cleanup, retire the trial's remaining service locator
  --json     Print the result as JSON

Each command accepts --help. Stage the pinned image first; see pulsar image --help and docs/GUARDED_SERVING.md.
""",
}


# Help for commands without subcommands whose scripts print no help of their
# own. --help prints it and exits 0, with or without --json.
HELP = {
    'observe': """\
usage: pulsar observe (SPEC | --service-id ID) [--node NODE] [--full] [--verification-jobs N] [--json]

Verify a recorded service on every rank: its effective recipe, container configuration and prepared files. Nothing changes.

  SPEC                   The spec ID of the recorded service
  --service-id ID        Select the recorded service by its service ID
  --node NODE            One-node spec: the recorded service's node, by hostname or node ID
  --full                 Hash every prepared file instead of reusing valid metadata
  --verification-jobs N  Run at most N verification jobs at once, at most one per node (default 3)
  --json                 Print the observation as JSON
""",
    'policy': """\
usage: pulsar policy show baseline-v1|baseline-v2 [--json]

Print a supported baseline policy: its digest, and what each gate requires.

  show NAME  The fixed policy, baseline-v1 or baseline-v2
  --json     Print the result as JSON
""",
    'selftest': """\
usage: pulsar selftest [--checks-only] [--jobs N] [--json]

Run this checkout's deterministic checks: unit tests, then syntax, catalog and privacy checks. Nothing reaches a node.

  --checks-only  Run the syntax, catalog and privacy checks without the unit tests
  --jobs N       Run the unit tests in N processes at once, slowest first
  --json         Print the result as JSON
""",
}


# Commands that act only through a subcommand: what the command does, then
# each subcommand with a one-line description for --help.
SUBCOMMANDS = {
    'flare': ('Inspect the confirmed ring. Only a frozen Flare spec can start a service.', {
        'check': 'Inspect four nodes with --spec ID or draft files. Add --check-site to check site file metadata'}),
    'memory': ('Validate explicit memory estimates for an exact spec.', {
        'verify': 'Validate an estimate of resident weights against the exact spec'}),
    'evidence': ('Construct and assess compact evidence, independently of catalog membership.', {
        'measurement': 'Build or validate one compact measurement from a producer payload',
        'evaluate': 'Evaluate measurements against a baseline policy and write the results',
        'verify': "Check a run's evidence documents against the spec, including failed runs",
        'summary': 'Summarize verified evidence and state what is missing'}),
    'privacy': ('Check publication files or commit metadata for private information.', {
        'check': 'Check the files of a checkout or directory before publication',
        'commits': 'Check the commit metadata in a Git range'}),
    'contribution': ('Validate a contribution package before publication.', {
        'verify': 'Validate the exact package, identities, hashes and publication privacy'}),
}


def subcommand_help(command):
    summary, subcommands = SUBCOMMANDS[command]
    width = max(len(name) for name in subcommands) + 2
    rows = '\n'.join(f'  {name:<{width}}{text}' for name, text in subcommands.items())
    return (f"usage: pulsar {command} {'|'.join(subcommands)} [options] [--json]\n\n{summary}\n\n{rows}\n\n"
            f"Each subcommand's --help lists its options.\n")


def subcommand_mistake(command, given):
    """The usage error for a missing or unknown subcommand, naming the valid ones."""
    names = list(SUBCOMMANDS[command][1])
    choices = names[0] if len(names) == 1 else ', '.join(names[:-1]) + ' or ' + names[-1]
    if not given or given.startswith('-'):
        problem = f'pulsar {command} needs a subcommand: {choices}'
    else:
        problem = f'pulsar {command} has no subcommand {given}; use {choices}'
    return UsageError('command', f'{problem}; see ./pulsar {command} --help')


def require_complete_spec_id(command, args):
    """Under --json, reject a spec argument that is not a complete spec ID.

    Machine callers keep the exact-ID contract. Checking here, before any
    script runs, makes a shortened ID the same usage_error for every command
    instead of a lock, a node probe and a misleading result.
    """
    from scripts.spec_selector import HEX, SPEC_ID, matches, spec_position
    index, _ = spec_position(command, args)
    if index is None or SPEC_ID.match(args[index]):
        return
    value = args[index]
    found = matches(ROOT, value) if HEX.match(value) else []
    detail = (f"{value} matches {', '.join(found)}" if found
              else f"{value} is not a catalog spec ID; see ./pulsar models list --json")
    raise UsageError('spec_id', f'--json requires the complete 64-character spec ID; {detail}')


def dispatch(command, args):
    if command in SUBCOMMANDS and (not args or args[0] not in SUBCOMMANDS[command][1]):
        raise subcommand_mistake(command, args[0] if args else None)
    if command == 'flare':
        from scripts.flare_live import collect
        return collect(args[1:], execute)
    if command == 'image':
        if not args or args in (['--help'], ['-h']):
            return {'check': 'image check SPEC [--spec-file FILE] [--json]',
                    'stage': 'image stage SPEC [--spec-file FILE] (--plan | --yes [--plan-id ID]) '
                             '[--pull | --export-tag repository:tag] [--json]',
                    'scope': 'Exact images on selected confirmed serving ranks; named exports never pull.'}
        if args[0] == 'check':
            return execute('scripts/check-image.sh', [*args[1:], '--json'], json_result=True,
                           report=lambda document: document.get('kind') == 'pulsar-image-check')
        if args[0] == 'stage':
            if args[1:2] == ['--flare-plan']:
                from scripts.flare_stage import stage
                return stage(args[1:], execute)
            return execute('scripts/sync-image.sh', [*args[1:], '--json'], json_result=True)
        raise UsageError('command', 'usage: pulsar image check|stage --help')
    if command == 'guarded':
        if not args or args in (['--help'], ['-h']):
            return {'template': 'guarded template --entrypoint-json ARRAY [--json]',
                    'validate': 'guarded validate --spec-file FILE [--json]',
                    'run': 'guarded run --spec-file FILE --spec-id SHA256 --output-dir NEW_DIR --yes [--detach [--bind-client]] [--request-id ID] [--json]',
                    'stop': 'guarded stop --output-dir DIR --run-id SHA256 [--json]',
                    'reconcile': 'guarded reconcile --output-dir DIR --run-id SHA256 [--json]',
                    'scope': 'Bounded serving with an optional controller job. No image pulls, acquisition or replacement.'}
        if args[0] == 'run':
            return execute('scripts/guarded-serving.sh', args[1:], json_result=True)
        if args[0] == 'reconcile':
            return execute('scripts/guarded-reconcile.sh', args[1:], json_result=True)
        parser = CommandParser(prog=f'pulsar guarded {args[0]}')
        if args[0] == 'template':
            from serving_guard.program import template
            parser.add_argument('--entrypoint-json', required=True)
            parser.add_argument('--min-host-available-bytes', type=int, default=24 * 1024**3)
            parser.add_argument('--startup-timeout-seconds', type=int, default=7200)
            parser.add_argument('--timeout-seconds', type=int, default=10800)
            parser.add_argument('--max-host-swap-growth-bytes', type=int,
                                help='Explicit 0-256 MiB allowance; selects guard schema 2')
            options = parser.parse_args(args[1:])
            try:
                entrypoint = json.loads(options.entrypoint_json)
            except json.JSONDecodeError as exc:
                raise UsageError('--entrypoint-json', f'is not a JSON array ({exc})') from None
            value = template(entrypoint, minimum=options.min_host_available_bytes,
                             startup=options.startup_timeout_seconds, timeout=options.timeout_seconds,
                             max_host_swap_growth_bytes=options.max_host_swap_growth_bytes)
            from release_spec.serving_guard import validate
            return validate(value, {'memory_limit_bytes': 96 * 1024**3, 'network_mode': 'host',
                                    'restart_policy': 'no', 'healthcheck': None})
        if args[0] == 'validate':
            from serving_guard.program import digest, program
            parser.add_argument('--spec-file', required=True)
            options = parser.parse_args(args[1:])
            spec = serving.load_spec(options.spec_file)
            guard = spec['recipe']['container'].get('guard')
            if guard is None or guard['program_sha256'] != digest(program()):
                raise ValueError('spec must select the installed serving guard program')
            return {'spec_id': spec['spec_id'], 'guard': guard, 'physical_execution': False}
        if args[0] == 'stop':
            from serving_guard.controller import StopRefused, stop
            parser.add_argument('--output-dir', required=True, type=Path)
            parser.add_argument('--run-id', required=True)
            options = parser.parse_args(args[1:])
            try:
                return stop(options.output_dir.absolute(), options.run_id)
            except StopRefused as exc:
                # The run's state refused the stop; malformed records stay invalid_spec.
                raise Refused(str(exc)) from exc
        raise ValueError('usage: pulsar guarded template|validate|run|stop|reconcile --help')
    if command == 'memory' and args[:1] == ['verify']:
        from release_spec.memory_estimate import load
        parser=CommandParser(prog='pulsar memory verify')
        parser.add_argument('--file',required=True)
        parser.add_argument('--spec-file',required=True)
        parser.add_argument('--estimate-id')
        options=parser.parse_args(args[1:])
        return load(options.file,serving.load_spec(options.spec_file),expected_id=options.estimate_id)
    if command == 'observe':
        try:
            result = execute('scripts/observe-serving.sh', args, json_result=True,
                             env={**os.environ, 'PULSAR_STATUS_CHECK': '0'})
        except ActionFailed as exc:
            # SSH's own status: a rank's node could not be reached, so nothing was established.
            if exc.returncode == 255:
                raise CheckIncomplete(str(exc)) from exc
            raise
        result['producer'] = producer_provenance()
        return result
    if command == 'resources':
        os.chdir(ROOT)
        os.execvp('bash',['bash',str(ROOT/'scripts/resources.sh'),*args])
    if command == 'start':
        from scripts.start_blockers import read as read_blockers
        from scripts.start_checks import read as read_checks
        with tempfile.TemporaryDirectory(prefix='pulsar-start-result.') as temp:
            review=Path(temp)/'review.json'
            path=Path(temp)/'result.json'; blockers=Path(temp)/'blockers.jsonl'; checks=Path(temp)/'checks.jsonl'
            def add_review(target):
                if review.exists():
                    info = serving.load_json(review)
                    # Successful replacement passed the launchers' final checks.
                    # Keep the original deferrals in checks for the review history.
                    completed = {"port", "memory"} if target.get("lifecycle_action") == "replace" else set()
                    pending = [item["id"] for item in target["checks"]
                               if item["outcome"] == "not_run"
                               or (item.get("deferred") and item["id"] not in completed)]
                    target.update(launch_settings=info, settings_id=info["settings_id"], pending_checks=pending)

            try:
                execute('scripts/up.sh',args,env={**os.environ,'PULSAR_LAUNCH_RESULT_FILE':str(path),
                                                  '_PULSAR_REVIEW_RESULT':str(review),
                                                  'PULSAR_START_BLOCKERS_FILE':str(blockers),
                                                  'PULSAR_START_CHECKS_FILE':str(checks)})
            except Cancelled as exc:
                # Interrupted after launch: cancellation reaped this command, not the
                # service it started. Say so first, and name the service in details.
                # Check blockers recorded before an interrupt do not mean a launch.
                recorded=[r for r in read_blockers(blockers) if r.get('blocker')=='start_interrupted']
                # Every start error carries what start checked, empty before the checks.
                exc.envelope_extra={'checks':read_checks(checks)}
                if not recorded:
                    raise
                lines=[f"{r['message']}. Next: {r['fix']}" if r.get('fix') else r['message'] for r in recorded]
                interrupted=Cancelled('\n'.join([*lines,str(exc)]),signum=exc.exit_code-128,confirmed=exc.confirmed)
                interrupted.envelope_details=recorded
                interrupted.envelope_extra=exc.envelope_extra
                raise interrupted from exc
            except RuntimeError as exc:
                recorded=read_blockers(blockers)
                if recorded:
                    failure = StartBlocked(str(exc), recorded, read_checks(checks))
                    add_review(failure.envelope_extra)
                    raise failure from exc
                # A failure without blocker records, such as image staging, keeps its code.
                exc.envelope_extra={'checks':read_checks(checks)}
                raise
            result = {**serving.load_json(path), 'checks': read_checks(checks)}
            add_review(result)
            return result
    if command == 'model':
        if not args or args[0].startswith('-'):
            raise UsageError('command', 'pulsar model needs an operation such as acquire, prepare, info or restore; '
                                        'see ./pulsar model --help')
        # model check saves and prints its observation, whatever it found.
        observation = (lambda document: {'spec_id', 'observation'} <= set(document)) if args[0] == 'check' else None
        with tempfile.TemporaryDirectory(prefix='pulsar-model-result.') as temp:
            error_file=Path(temp)/'error.json'
            try:
                result=execute('scripts/model-library.sh', [*args, '--json'], json_result=True,
                               env={**os.environ, 'PULSAR_MODEL_ERROR_FILE': str(error_file)},
                               report=observation, preserve_signals=True)
            except Cancelled:
                raise
            except RuntimeError as exc:
                if error_file.exists():
                    code, message, details = model_error(error_file)
                    message = redact_diagnostic(message)
                    details = [{key: redact_diagnostic(value) if isinstance(value, str) else value
                                for key, value in item.items()} for item in details]
                    raise ModelFailed(code, message, details) from exc
                raise
        if isinstance(result,dict) and result.get('kind')=='pulsar-archive-verification':
            from datetime import datetime,timezone
            return {'schema_version':2,'kind':'pulsar-archive-observation',
                    'observed_at':datetime.now(timezone.utc).isoformat().replace('+00:00','Z'),'verification':result}
        return result
    if command == 'status':
        with tempfile.TemporaryDirectory(prefix='pulsar-status-result.') as temp:
            error_file=Path(temp)/'error.json'
            try:
                return execute('scripts/status.sh',[*args,'--json'],json_result=True,
                               env={**os.environ,'PULSAR_STATUS_ERROR_FILE':str(error_file)})
            except Cancelled:
                raise
            except RuntimeError as exc:
                if error_file.exists():
                    raise StatusFailed(*status_error(error_file)) from exc
                raise
    if command == 'stop':
        with tempfile.TemporaryDirectory(prefix='pulsar-stop-result.') as temp:
            path=Path(temp)/'result.json'
            execute('scripts/down.sh',args,env={**os.environ,'PULSAR_STOP_RESULT_FILE':str(path)})
            # stop --all reports per-service lines only; whether anything stopped is not established.
            return {'completed':True,**(serving.load_json(path) if path.exists() else {'stopped':None})}
    if command == 'policy':
        return policy(args)
    if command == 'contribution' and args[:1] == ['verify']:
        from release_spec.package import verify_package
        parser=CommandParser(prog='pulsar contribution verify')
        parser.add_argument('--package',required=True)
        options=parser.parse_args(args[1:])
        result=verify_package(options.package)
        from scripts.check_publishable_privacy import scan_files
        from release_spec.measurement import read_stable_bytes
        _, findings=scan_files((name,read_stable_bytes(Path(options.package)/name,label='package privacy'))
                              for name in [*result['files'],'package.json'])
        if findings:
            privacy_findings('package', findings)
        return result
    if command == 'evidence' and args:
        if args[0] == 'measurement':
            return measurement(args[1:])
        if args[0] == 'evaluate':
            return evaluate(args[1:])
        if args[0] in ('verify', 'summary'):
            from release_spec.evidence_v2 import verify_evidence
            parser=CommandParser(prog=f'pulsar evidence {args[0]}')
            parser.add_argument('--spec-file',required=True)
            parser.add_argument('--run',required=True)
            parser.add_argument('--evidence-root')
            if args[0]=='summary': parser.add_argument('--archive-observation')
            options=parser.parse_args(args[1:])
            result=verify_evidence(options.spec_file,options.run,options.evidence_root or Path(options.run).parent)
            if args[0]=='summary':
                from release_spec.evidence_v2 import evidence_summary
                archive=serving.load_json(options.archive_observation) if options.archive_observation else None
                return evidence_summary(result,serving.load_spec(options.spec_file),archive)
            return result
    if command == 'selftest':
        return execute('scripts/selftest.sh', args)
    if command == 'privacy' and args[:1] == ['check']:
        from scripts.check_publishable_privacy import PrivacyError, scan_files, scan_repository
        parser=CommandParser(prog='pulsar privacy check')
        parser.add_argument('--root',required=True)
        parser.add_argument('--staged',action='store_true')
        options=parser.parse_args(args[1:])
        root=Path(options.root).absolute()
        if not (root/'.git').exists():
            if options.staged: raise UsageError('--staged', 'requires a Git checkout as --root')
            if root.is_symlink() or not root.is_dir(): raise NotADirectoryError(f'privacy root {root} is not a regular directory')
            from release_spec.measurement import read_stable_bytes
            files=[]
            for path in root.rglob('*'):
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise OSError(f'privacy input {path.relative_to(root)} is a symlink or special file; '
                                  'the check reads regular files only')
                if path.is_file(): files.append((path.relative_to(root).as_posix(),read_stable_bytes(path,label='privacy input')))
            count,findings=scan_files(files)
            if findings: privacy_findings('publication', findings)
            return {'checked':True,'file_count':count}
        try:
            count,findings=scan_repository(root.resolve(),staged=options.staged)
        except (PrivacyError,UnicodeError) as exc:
            raise Refused(f'publication privacy check could not read {root}: {exc}') from exc
        if findings: privacy_findings('publication', findings)
        return {'checked':True}
    if command == 'privacy' and args[:1] == ['commits']:
        from scripts.check_commit_privacy import CommitPrivacyError, check, commits
        parser=CommandParser(prog='pulsar privacy commits')
        parser.add_argument('--root',required=True)
        parser.add_argument('--range',required=True)
        options=parser.parse_args(args[1:])
        root=Path(options.root).absolute()
        if not root.is_dir(): raise NotADirectoryError(f'privacy root {root} is not a directory')
        if not (root/'.git').exists(): raise UsageError('--root', 'privacy commits requires a Git checkout')
        try:
            commits(root.resolve(),options.range)
        except CommitPrivacyError as exc:
            # Nothing was checked: the range names no commits in this checkout.
            raise UsageError('--range', f'is not a non-empty commit range in {root}: {exc}') from None
        try:
            _,findings=check(root.resolve(),options.range)
        except (CommitPrivacyError,UnicodeError) as exc:
            raise Refused(f'commit metadata privacy check could not read {options.range}: {exc}') from exc
        if findings:
            for commit,rule,message in findings:
                print(f'  {commit}: [{rule}] {message}', file=sys.stderr)
            raise PrivacyCheckFailed('commit metadata', [{'rule':rule,'commit':commit,'message':f'{rule} in commit {commit}'}
                                                        for commit,rule,_ in findings])
        return {'checked':True}
    raise UsageError('command', f'unknown command: {command}; see ./pulsar help')


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    json_output='--json' in argv
    argv=[arg for arg in argv if arg!='--json']
    try:
        if not argv:
            raise UsageError('command', 'a public command is required')
        # Interpret artifact paths at the user's working directory before
        # entering Stack's implementation directory.
        path_flags={'--spec-file','--manifest','--manifest-out','--override-file','--settings-file','--overlay','--memory-estimate-file','--output-dir'}
        for index in range(1,len(argv)):
            if argv[index-1] in path_flags:
                if argv[0] in ("start", "image", "flare") and (not argv[index] or argv[index].startswith("--")):
                    raise UsageError(argv[index-1], "supply a file path")
                argv[index]=str(Path(argv[index]).absolute())
        human_scripts={'start':'scripts/up.sh','stop':'scripts/down.sh',
                       'status':'scripts/status.sh','model':'scripts/model-library.sh'}
        if argv[0] in COMMAND_HELP and argv[1:] in ([], ['--help'], ['-h']) and not json_output:
            from scripts.terminal_format import TerminalWriter, emit_help
            if argv[1:]:
                emit_help(COMMAND_HELP[argv[0]])
                return 0
            # A missing subcommand is a usage mistake: help on stderr, exit 2.
            emit_help(COMMAND_HELP[argv[0]], TerminalWriter(stream=sys.stderr))
            return 2
        if json_output and argv[0] in ('start', 'stop', 'status', 'model', 'image', 'flare') \
                and not any(a in ('--help', '-h') for a in argv[1:]):
            require_complete_spec_id(argv[0], argv[1:])
        # --help is for people: it prints help and exits 0, with or without --json.
        if argv[0] in SUBCOMMANDS and argv[1:] in (['--help'], ['-h']):
            from scripts.terminal_format import emit_help
            emit_help(subcommand_help(argv[0]))
            return 0
        if argv[0] in HELP and any(a in ('--help', '-h') for a in argv[1:]):
            from scripts.terminal_format import emit_help
            emit_help(HELP[argv[0]])
            return 0
        if argv[0] == 'guarded' and argv[1:2] in (['run'], ['reconcile']) and (
                (argv[1] == 'run' and not json_output) or any(a in ('--help', '-h') for a in argv[2:])):
            os.chdir(ROOT)
            script = 'guarded-serving.sh' if argv[1] == 'run' else 'guarded-reconcile.sh'
            # A person reading the run gets a summary; --json keeps result.json's JSON.
            os.environ['PULSAR_HUMAN_OUTPUT'] = '1'
            os.execvp('bash', ['bash', str(ROOT/'scripts'/script), *argv[2:]])
        if (argv[0] == 'image' and argv[1:2] in (['check'], ['stage'])
                and argv[1:3] != ['stage', '--flare-plan']
                and (not json_output or any(a in ('--help', '-h') for a in argv[2:]))):
            script = 'check-image.sh' if argv[1] == 'check' else 'sync-image.sh'
            os.chdir(ROOT)
            os.execvp('bash', ['bash', str(ROOT/'scripts'/script), *argv[2:]])
        if argv[0] in human_scripts and (not json_output or any(a in ('--help','-h') for a in argv[1:])):
            os.environ.pop('_PULSAR_REVIEW_RESULT', None)
            os.environ.pop('PULSAR_MODEL_ERROR_FILE', None)
            command=['bash',str(ROOT/human_scripts[argv[0]]),*argv[1:]]
            os.chdir(ROOT)
            os.execvp('bash',command)
        result=dispatch(argv[0],argv[1:])
        if argv[:2] == ['flare', 'check'] and not json_output:
            from scripts.flare_live import render
            return render(result)
        if argv[:2] == ['guarded', 'reconcile'] and not json_output:
            from scripts.terminal_format import TerminalWriter
            out = TerminalWriter()
            action = 'Retired service locator' if result['service_locator_retired'] else 'Service locator already absent'
            out.emit(f"{action} {result['service_id'][:12]} after verified rank absence.")
            out.field('Receipt', result['receipt_file'])
            return 0
        if argv[:2] == ['policy', 'show'] and not json_output:
            from model_library.published_results import render_policy
            render_policy(result['policy'], result['policy_digest'])
            return 0
        emit(result,json_output=json_output)
        return 0
    except StackOutputError as exc:
        return failure(exc,json_output=json_output,code='invalid_stack_output')
    except (ValueError,OSError,TypeError,KeyError) as exc:
        if isinstance(exc, ScriptUsageError) and not json_output:
            return ERROR_CODES['usage_error'][0]
        return failure(exc,json_output=json_output)
    except Cancelled as exc:
        return failure(exc,json_output=json_output,
                       code='cancelled' if exc.confirmed else 'cleanup_incomplete',exit_code=exc.exit_code)
    except (StatusFailed, ModelFailed) as exc:
        return failure(exc,json_output=json_output,code=exc.code)
    except PrivacyCheckFailed as exc:
        return failure(exc,json_output=json_output,code='privacy_check_failed')
    except CheckIncomplete as exc:
        if not json_output:
            # The script's own error line is already on stderr.
            return ERROR_CODES['check_incomplete'][0]
        return failure(exc,json_output=json_output,code='check_incomplete')
    except RuntimeError as exc:
        if isinstance(exc, ActionFailed) and not json_output:
            # The script's own error line is already on stderr; one copy is enough.
            return ERROR_CODES['prerequisite_failed'][0]
        return failure(exc,json_output=json_output,code='prerequisite_failed')


if __name__=='__main__':
    raise SystemExit(main())
