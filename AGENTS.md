# Working on Pulsar Inference Stack

This public repository owns the catalog, model files, archives, preparation,
and serving lifecycle. The private sibling `pulsar-inference-workbench` owns
model experiments, qualification attempts, and contribution export. Do not
require private workbench code to browse, restore, prepare, serve, or verify a
public contribution. The operator command is `./pulsar`.

Workbench owns public benchmark harnesses, workload execution, grading,
benchmark-specific skills and report authoring. Stack retains canonical baseline
policy/evidence validation and public result views. Do not move benchmark
orchestration into Stack or make its public operations depend on private tools.
This is about model benchmarks: scripts that time Stack's own commands stay in
Stack. Preserve published evidence and reports already bound by provenance
manifests; benchmark reorganization does not relabel their historical results.

## Implementation boundaries

- Use Bash for operator commands, confirmed topology, SSH, process orchestration,
  and transport. Use Python 3 for schemas, planning, identity, state, and tests.
- `release_spec/` owns canonical immutable specs, snapshot manifests, the public
  JSON draft compiler, measurement contracts, the baseline policy evaluator, and
  catalog-spec schema verification.
  Preserve model bytes, image, engine arguments, container settings, and hardware
  geometry in the effective spec. Explicit execution overrides create a distinct
  effective spec and are displayed as a modified recipe. Site settings do not
  change recipe identity. Containers name the selected/effective specs and their
  immutable launch plan; Git commits are provenance, never runtime identity.
- `model_library/` owns manifest verification, explicit homes, prepared copies,
  pins, archives, migration, and local records. Records locate bytes; manifests
  and actual verification establish their identity. Reuse the shared schema.
- `mcp_server/` owns the local MCP transport and read tool table. It calls the
  public CLI and imports no lifecycle code.
- Reuse `scripts/lib.sh` and shared adapters for confirmed node identity,
  management SSH, rank placement, and ownership. Keep control traffic, model
  transfer, and inference traffic distinct. Never infer serving geometry from
  spare discovered nodes or silently change a transport.
  Use the shared SSH adapter for confirmed management calls. Open fresh
  connections for discovery, SSH identity checks and model transfers.
- The home belongs to confirmed membership and may be outside the selected GPU
  job. Verify that home separately and require complete prepared copies on every
  serving rank. Home movement is explicit. Stop preserves files; purge respects
  pins and container references.
- Archives are separate verified copies shared by recipes using identical bytes.
  Restore uses the selected spec and archive, without old controller receipts.
  There is no archive-deletion command. Preserve unrelated storage contents.
- `PULSAR_COLD_ROOT` is the operator's archive-directory choice: process value
  including empty, then the repository `.env`, then not configured. Access is
  observed health, not a rule prescribing mounts, modes, ownership, or storage
  failure domains. Hold the shared configuration lock during archive operations.
- Use the Python controller job runner to own detached commands, request IDs,
  job records and the change log. Reuse the existing lifecycle commands,
  approval checks, locks and node supervision. Never replay an uncertain change.
  Keep credentials and command lines out of job records and the change log.
  Only a guarded trial depends on its owner's lease.

## Evidence and publication

The workbench maintainer decides what is published. A schema-valid spec under
`releases/`, with a filename equal to its complete `spec_id`, is a catalog
member. `state` and `review` are nullable metadata and never catalog or serving
gates. New schema-2/3 specs freeze with `state: "candidate"` and `review: null`.
Candidate is the specific spec's initial maturity state, with no claim of
qualification, readiness, or active testing. Existing null-state specs remain
valid and unchanged. Preserve selected metadata when adding evidence or exporting;
only a changed recipe resets state to candidate and clears review. Promotion to
measured or released is an explicit maintainer decision, never an effect of
measurement success or publication. Do not infer, promote, or rewrite either
value. See [the canonical state definition](docs/CONTRIBUTIONS.md), including
compatibility with older Stack installations. Baseline results, archive
proof, and current launch compatibility are independent optional assessments;
their outcome does not add or remove catalog membership. Withdrawal metadata
does not stop services or delete archives automatically. Removal from the
catalog is a separate explicit maintainer decision: delete the spec and its
`results/` evidence together and append the reason to `catalog-removals.json`.

New operations and contributions use spec schemas 2 and 3 through the public
`pulsar` CLI contract. Schema-1 catalog records remain historical and readable; do not
migrate their evidence or retain a legacy launch compiler. Preserve safe
inventory/stop support for existing services. Workbench must not import this
checkout's Python modules or source its shell libraries.

Keep topology files, hostnames, addresses, SSH identity, user paths, credentials,
and raw experiment outputs out of tracked public files. Privacy remains a
publication-safety check even though evidence is not a catalog gate. Use the
existing privacy scanner before publication and its `--staged` mode before committing. Retain
licenses and attribution for carried-forward code. Fresh repository history does
not mean importing former experiment evidence or serving catalog entries.

Do not perform physical downloads, launches, service replacement, destructive
cleanup, or remote publication outside the maintainer's explicitly agreed scope.
Starting is non-replacing by default; image staging and replacement require
their own explicit flags and authority, as do accepting a memory warning
(`--accept-memory-warn`) and skipping the cluster preflight
(`--skip-preflight`).
Do not claim physical serving results from mocked tests. Resolve significant
changes to the agreed plan with the maintainer before implementing them.

## Terminology and naming

Use plain, specific names that tell a reader what an object is or what an
operation does. Human output follows the glossary in
[docs/OPERATIONS.md](docs/OPERATIONS.md#terms). Use the same term for the same concept in Stack and Workbench,
including function names, variables, CLI output, schema fields, documentation,
tests, and diagrams. Qualify ambiguous names by their subject: `stack_commit`,
`model_commit`, `schema_version`, `spec_id`, or `container_id`.

Call a Git commit a `commit`; do not call it a release, version, or build.
Reserve `version` for an explicitly versioned format or software release,
`spec` for a serving specification, `recipe` for its execution configuration,
and `publication` for adding reviewed content to the catalog. Distinguish
intended configuration from observed state and from historical measurements.

During a refactor, replace misleading internal names in the affected code and
update explanations and tests together. Rename persisted fields, public commands,
or container labels only through an explicit compatibility or migration plan;
do not rewrite historical evidence merely to improve its terminology. Avoid
unrelated rename sweeps and do not introduce multiple aliases without a defined
compatibility purpose and retirement condition.

Name every skill created for this repository with `pulsar` as its first word,
then a descriptive name: `pulsar-<descriptive-name>`. Use that one name for the
skill's directory under `skills/`, the `name` in its `SKILL.md`, and its link
under `.claude/skills/`.

## Verification and operator experience

Run directly affected tests while iterating and relevant subsystem checks after
a coherent change. Select coverage by changed behavior and callers, searching
tests for the changed code rather than a subsystem name; see
[running selected tests quickly](docs/TESTING.md#run-the-selected-tests-quickly).
Reuse passing validation while its relevant code, fixtures, dependencies and
environment match. Before opening a pull request, run the tests selected for
the branch's changes; CI runs the full suite on the pull request, so do not run
it locally first. Run the full suite, `scripts/selftest.sh --jobs N`, only when
selected tests cannot answer the question, such as a broad cross-subsystem
change or a dependency that affects execution, and say so. A review comment or
new approval is not itself a test trigger.

Before commit or publication, review the selected coverage and run fast privacy
and diff checks, including the required staged checks. Prose-only changes need
link, consistency and privacy checks; workflow changes need syntax, event/step
selection and affected-command checks. `scripts/selftest.sh --checks-only`
runs the existing syntax, catalog and privacy checks without unit tests. See
[validation selection](docs/TESTING.md#select-checks-for-the-change).

Public CI runs the checks and the full unit-test suite, in shards, on every pull
request and on manual dispatch. Its `selftest` job
passes only when every other job did and is the check the `main` and integration
rulesets require, so keep its name. Pushes to `main` and `integration/**`
branches run the separate `Branch selftest` workflow, and all branch pushes run
the separate privacy scan. CI is standalone and must not depend on private
repository access.
Tests use synthetic fixtures and parameterized doubles, with no real cluster mutations.
Keep Bash scenarios thin and data-heavy fixtures in Python.

Lead human output with the action, affected object, and blocker. Keep JSON
separate and stable, use hanging indentation for long paths, and check narrow
terminal output. Saved catalog observations show their age; unknown is not
absent, and prepared files do not imply a running or guaranteed launch.
Word, lay out and style terminal output with the [pulsar-terminal-output skill](skills/pulsar-terminal-output/SKILL.md).
