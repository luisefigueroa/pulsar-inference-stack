#!/usr/bin/env python3
"""Describe the supported public stack/workbench integration surface."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from release_spec import catalog_policy, launch_settings, flare, flare_requirements as requirements
from release_spec.schema import FLARE_PLAN_KIND
from release_spec.serving_requirements import FLARE_ACCESS, SCHEMA_VERSION as REQUIREMENTS_VERSION
from release_spec.serving import SUPPORTED_SPEC_SCHEMAS
from release_spec.contribution import APPROVED_POLICY_DIGEST
from release_spec.baseline_policy import SUPPORTED_POLICY_DIGESTS
from scripts.document_cli import ERROR_CODES, EXIT_STATUSES
from scripts.job_request import CHANGES
from scripts.start_blockers import BLOCKERS
from scripts.start_checks import CHECK_IDS
from scripts.terminal_format import TerminalWriter

# The operations that do not print the result envelope, each with its output
# form and kind. An operation not named here prints the envelope under --json.
# With the form document, a command prints its own JSON document under --json;
# the kind here is the kind that document carries, or None when it carries
# none. The tests that run each of these commands on fixtures compare what it
# prints with this table.
NON_ENVELOPE_OUTPUTS = {
    'logs': ('text', None),  # Text for people; it has no --json.
    'resources': ('stream', None),  # A stream of JSON lines (--jsonl).
    'models.list': ('document', 'pulsar-model-catalog'),
    'models.show': ('document', 'pulsar-model-catalog'),
    'inventory': ('document', None),
    'doctor': ('document', 'pulsar-doctor'),
    'topology.show': ('document', 'pulsar-topology-observation'),
    'topology.check': ('document', 'pulsar-topology-observation'),
    'topology.detect': ('document', None),
    'ssh-trust.check': ('document', 'topology-ssh-trust-check'),
    'configure.archive-root.show': ('document', 'pulsar-archive-root-configuration'),
}


def operation_outputs(operations) -> dict:
    """The output form of every operation, with the kind of the document it prints.

    Built from the operation list, so the two cannot differ: every operation
    gets an entry, and a form given to a name that is not an operation fails.
    """
    stray = sorted(set(NON_ENVELOPE_OUTPUTS) - set(operations))
    if stray:
        raise ValueError(f"an output form is given to {', '.join(stray)}, which is not an operation")
    return {operation: dict(zip(('form', 'kind'), NON_ENVELOPE_OUTPUTS.get(operation, ('envelope', None))))
            for operation in operations}


def contract() -> dict:
    document = {
        'schema_version': 2,
        'kind': 'pulsar-stack-integration-contract',
        'cli_contract_versions': [1],
        'acquisition_recovery': {
            'schema_version': 1, 'actions': ['recover', 'discard'],
            'record_only_cleanup': True,
            'record_only_plan_kind': 'pulsar-acquisition-record-cleanup-plan',
            'plan_kind': 'pulsar-acquisition-recovery-plan',
            'result_kinds': ['pulsar-acquisition-result', 'pulsar-acquisition-discarded'],
        },
        'draft_schema_versions': [1, 2],
        'spec_schema_versions': list(SUPPORTED_SPEC_SCHEMAS),
        'historical_spec_schema_versions': [1],
        'observation_schema_versions': [2, 3],
        'measurement_schema_versions': [1, 2],
        'run_record_schema_versions': [3, 4],
        'memory_estimate_schema_versions': [1],
        'serving_guard_schema_versions': [1, 2],
        'serving_engines': {'vllm': {'default': True, 'spec_schema_versions': [2, 3],
                                     'launch_settings': {
                                         'schema_version': launch_settings.SCHEMA_VERSION, 'kind': launch_settings.KIND,
                                         'file_option': '--settings-file', 'review_option': '--settings-id',
                                         'operations': ['start', 'resources'],
                                         'fields': sorted(set(launch_settings.FLAGS) | launch_settings.SITE
                                                          | {'speculative_decoding'}),
                                         'cache_modes': ['auto', 'bytes_per_gpu'],
                                         'speculative_decoding': 'reviewed_pair_only'},
                                     'catalog_supported': catalog_policy.CATALOG_SUPPORTED['vllm']},
                            'flare': {'default': False, 'version': flare.VERSION, 'stage': 'prototype',
                                      'supported_versions': list(flare.SUPPORTED_VERSIONS),
                                      'spec_schema_versions': [2], 'launch_plan_schema_version': 7,
                                      'launch_plan_schema_versions': [7, 8],
                                      'launch_settings': {
                                          'kind': launch_settings.KIND, 'schema_version': launch_settings.SCHEMA_VERSION,
                                          'file_option': '--settings-file', 'preview_only': False,
                                          'operations': ['flare.check', 'start', 'resources'], 'review_option': '--settings-id',
                                          'fields': ['api_port', 'kv_cache', 'max_concurrency'],
                                          'cache_modes': list(flare.CACHE_MODES), 'cache_scope': 'shared_tokens',
                                          'kv_cache_limit_schema_version': flare.CACHE_SCHEMA_VERSION,
                                          'changed_plan_schema_version': 8},
                                      'freeze_options': ['--engine', '--draft', '--manifest', '--publisher', '--inspection'],
                                      'geometry': dict(flare.GEOMETRY), 'placement': 'saved-ring',
                                      'operations': ['spec.freeze', 'start', 'observe', 'inventory', 'status', 'logs', 'stop', 'resources',
                                                     'model.prepare', 'model.info', 'model.check', 'flare.check', 'image.stage'],
                                      'spec_check': {'operation': 'flare.check', 'selector': '--spec',
                                                     'spec_file_option': '--spec-file', 'kind': flare.SPEC_CHECK_KIND,
                                                     'schema_version': flare.SPEC_CHECK_SCHEMA_VERSION},
                                      'image_stage': {'operation': 'image.stage', 'selector': 'SPEC',
                                                      'review_option': '--plan-id',
                                                      'sources': ['--pull', '--export-tag']},
                                      'snapshot_access': dict(FLARE_ACCESS),
                                      'grant_review': {'option': '--review-token', 'field': 'review_token',
                                                       'required': False},
                                      'prerequisites': {
                                          'schema_version': 1, 'offline': 'spec.plan', 'host_inspection': 'flare.check',
                                          'site_inspection': {'operation': 'flare.check', 'option': '--check-site',
                                                              'schema_version': requirements.SITE_SCHEMA_VERSION,
                                                              'metadata_only': True},
                                          'preparation_preview': 'model.prepare', 'launch_preflight': 'start'},
                                      'catalog_supported': catalog_policy.CATALOG_SUPPORTED['flare'],
                                      'replace_supported': False}},
        'engine_previews': {'flare': {'version': flare.VERSION, 'schema_version': flare.SCHEMA_VERSION,
                                      'supported_versions': list(flare.SUPPORTED_VERSIONS),
                                      'draft_kind': flare.DRAFT_KIND, 'kind': flare.PREVIEW_KIND,
                                      'plan_kind': FLARE_PLAN_KIND, 'plan_schema_version': flare.PLAN_SCHEMA_VERSION,
                                      'node_report_kind': flare.NODE_REPORT_KIND,
                                      'node_report_schema_version': flare.NODE_REPORT_SCHEMA_VERSION,
                                      'check_kind': flare.CHECK_KIND, 'check_schema_version': flare.CHECK_SCHEMA_VERSION,
                                      'image_stage': {'operation': 'image.stage', 'selector': '--flare-plan',
                                                      'mode': 'named-export'},
                                      'launch_supported': False}},
        # Only completed, tested operations are advertised during the rollout.
        'operations': ['contract', 'spec.example', 'spec.freeze', 'spec.verify', 'spec.show', 'spec.compare',
                       'policy.show', 'evidence.measurement', 'evidence.evaluate', 'evidence.verify',
                       'evidence.summary', 'contribution.verify', 'privacy.check', 'privacy.commits',
                       'selftest', 'start', 'observe', 'resources', 'status', 'stop', 'logs', 'memory.verify',
                       'model.acquire', 'model.prepare', 'model.info', 'model.restore', 'model.archive.verify',
                       'guarded.template', 'guarded.validate', 'guarded.run', 'guarded.stop', 'guarded.reconcile',
                       'image.check', 'image.stage', 'models.list', 'models.show', 'model.check', 'model.budget',
                       'model.files', 'inventory', 'doctor', 'topology.show', 'topology.check', 'topology.detect',
                       'ssh-trust.check', 'configure.archive-root.show', 'spec.preview', 'spec.plan', 'flare.check',
                       'job.list', 'job.show', 'job.follow', 'job.cancel'],
        'baseline_policy_digest': APPROVED_POLICY_DIGEST,  # Legacy baseline-v1 field.
        'baseline_policies': dict(SUPPORTED_POLICY_DIGESTS),
        'catalog': {
            'authority': 'workbench-maintainer',
            'admission_schema_version': 1,
            'serving_requirements_schema_version': REQUIREMENTS_VERSION,
            'required_checks': ['spec-schema', 'filename-spec-id', 'privacy', 'engine-policy'],
            'state_gate': False,
            'review_gate': False,
            'evidence_gate': False,
            'launch_compatibility_gate': False,
            'nullable_state': True,
            'nullable_review': True,
        },
        'diagnostics': ['verify-evidence', 'check-launch-compatibility'],
        # Envelope error codes and --json exit statuses. Callers branch on
        # ok and error.code, never on message text; an unknown code is a failure.
        'error_codes': {code: {'exit_status': status, 'meaning': meaning}
                        for code, (status, meaning) in ERROR_CODES.items()},
        'exit_statuses': dict(EXIT_STATUSES),
        # start --json failures list these in error.details as "blocker".
        'start_blocker_codes': sorted(BLOCKERS),
        # start --json lists its checks with these ids, in this order.
        'start_check_ids': list(CHECK_IDS),
        # Aliases that warn on stderr and are removed in CLI contract 2.
        'deprecated_commands': {
            'gum': {'replacement': 'pulsar', 'removed_in_cli_contract': 2},
            'release list': {'replacement': 'pulsar models list', 'removed_in_cli_contract': 2},
            'wizard': {'replacement': 'pulsar models', 'removed_in_cli_contract': 2},
        },
        # Flags that still parse, warn on stderr, change nothing and are removed
        # in CLI contract 2.
        'deprecated_flags': {
            'observe --spec-file': {'note': 'it is ignored because the recorded spec is authoritative',
                                    'removed_in_cli_contract': 2},
            'start --yes': {'note': 'start asks no confirmation; --replace, --pull-image and '
                                    '--accept-memory-warn grant its permissions',
                            'removed_in_cli_contract': 2},
            'stop --retain-weights': {'note': 'stop always retains model files', 'removed_in_cli_contract': 2},
        },
    }
    document['operation_outputs'] = operation_outputs(document['operations'])
    document['operation_access'] = {name: 'change' if name in CHANGES else 'read' for name in document['operations']}
    return document


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='pulsar contract', description=__doc__)
    parser.add_argument('--json', action='store_true', help='print the contract document as JSON')
    args = parser.parse_args(argv)
    document = contract()
    if args.json:
        print(json.dumps({'schema_version': 1, 'ok': True, 'result': document}, sort_keys=True))
        return 0
    out = TerminalWriter()
    out.emit('Stack integration contract')
    out.field('Spec schema', ', '.join(map(str, document['spec_schema_versions'])), indent=2)
    out.field('CLI contract', str(document['cli_contract_versions'][0]), indent=2)
    out.field('Catalog authority', document['catalog']['authority'], indent=2)
    out.emit('State, review, evidence, and launch compatibility do not gate catalog membership.',
             initial_indent='  ', subsequent_indent='  ')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
