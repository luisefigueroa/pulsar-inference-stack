# Architecture

The public stack owns model files and serving. The private workbench uses
those same services to experiment with recipes and produce catalog
contributions. Operator serving and archive restoration require no private
workbench checkout.

For the operator workflow, start with [Operations](OPERATIONS.md). The
[public contract](CONTRACT.md) defines exact document formats and CLI results.

```mermaid
flowchart TD
    lab[Private workbench: draft and approve variant] --> candidate[Exact candidate spec]
    catalog[Reviewed catalog spec] --> storage[Acquire or restore required snapshots]
    candidate --> storage
    storage --> prepare[Prepare local files on required ranks]
    prepare --> launch[Recheck and launch exact configuration]
    launch --> experiments[Workbench: baseline qualification]
    experiments --> export[Local compact contribution export]
    archive[Optional recorded archive observation] -.-> export
    export --> review[Explicit publication and reviewed merge]
    review --> catalog
```

## Contracts and ownership

`release_spec/` owns current serving specs, unchanged snapshot manifests,
normalization, identity, and canonical evidence verification. Workbench consumes
its behavior through the public `pulsar` CLI, never private imports or shell
sourcing. Compatibility is based on supported contracts, not Git equality.

The optional [MCP server](OPERATIONS.md#use-pulsar-from-an-agent) is another
caller of the public CLI. An agent harness starts it as a local process over
standard input and output. It opens no network listener, imports no lifecycle
code, and keeps no persistent command history. Selected CLI reads can still
refresh their normal saved observations. Large results stay in a private
temporary directory for the session.

Schema 2 freezes the exact model snapshot, image, engine arguments, container
settings, and geometry. Site configuration selects placement, storage locations,
ports, served names, and credentials. An explicit execution override produces a
new effective spec ID and is reported as a modified recipe; it does not inherit
the selected recipe's measurements or review metadata.

Both maintainer and catalog launches use the same spec compiler. It creates an
immutable private launch record and labels each container with selected/effective
spec IDs and that record's digest. Observation checks actual image, command,
environment, mounts, network/IPC/resource/device settings, health/restart policy,
and boot identity against the recorded effective configuration. It never compares
a container with the observing checkout's Git commit or mutable defaults.

[The public contract](CONTRACT.md) defines field bindings and CLI operations.
Baseline-v1 methods and thresholds remain unchanged. Measurements are separate
immutable runs bound to the effective spec. Tool commits and observed host/runtime
context describe the campaign; they do not define recipe identity.

The `model_library/` package owns structured storage records, planning and
node-local file verification. Thin Bash boundaries own confirmed topology,
control SSH, downloader invocation and transfer commands. There is no separate
Python lifecycle that bypasses these shared boundaries.

Node calls retain the shared Bash topology and SSH adapter. A private process
helper sends the large code/request bundle through a framed stdin stream, then
renews its liveness lease. Only a fixed small bootstrap travels in argv. The
node supervisor owns the worker group, forwards cancellation, escalates after
the grace period and reaps its children. On Linux, PID/start-time identities
and parent-death signals also cover a killed caller or supervisor. Completion
receipts distinguish confirmed cleanup from an unobservable remote outcome;
they are private control messages, not model records or public result fields.
The public result wrapper owns and reaps its command group and reports any
unconfirmed worker cleanup as an error.

A detached [controller job](OPERATIONS.md#controller-jobs) owns its command
until completion. It survives client disconnect and uses the same node
supervision as a foreground command. No idle runner or network listener
remains. Ordinary serving containers run independently of the job.

The controller keeps private job records and reserves each request ID
before dispatch. Repeated requests use the original record. An uncertain
outcome requires inspection before another attempt.

The controller appends one JSON line per recorded change. Each line holds
`time`, `op`, `spec`, `nodes`, `req_id`, `client_host` and `exit_status`.
Unknown values are null. The log excludes credentials, arguments and command
output. Rotation retains at most 90 days and 10,000 lines.
The separate request index keeps each ID through its retry window.
Active jobs keep their records until completion.

Prepared-set inspection plans all named snapshots and ranks together, deduplicates
physical copies, and schedules the supplied node commands through this helper.
The default bound is three workers and one per physical node; callers can lower
it to one for serial audits. Workers produce verification results; the parent
refreshes records and assembles the complete set in canonical order. Failure
cancels peers and stops queued work. Cleanup after a sibling failure retains the
original error; missing cleanup receipts still prevent success.

## Expected identity and physical files

Before the first candidate exists, acquisition verifies the complete upstream
Git/LFS inventory and derives a SHA-256 manifest from actual bytes. Once a
spec exists, acquisition additionally compares against its expected manifest.
Downloads remain in private same-filesystem staging until verification and
atomic publication without replacement complete.

The node stores one private acquisition record under `.pulsar-acquisitions` beside `pulsar-homes`.
It binds the node, stage and snapshot directories, pinned inventory and any expected manifest.
The node locks the stage during transfer, review, discard and publication.
The downloader inherits that lock. The controller checks placement and archive conflicts before resuming and again before publication.
The node rechecks the reviewed files and action under lock.
A fresh transfer generation prevents an earlier publication request from committing a later retry.
Successful publication removes the record. Registration can reuse a published home after an interrupted response.
Legacy directories without records have no recovery action.

Discard records the `discarding` phase before deleting reviewed files.
The node locks the private acquisition directory while it removes the empty stage and its record.
This lock survives stage removal. File hashing and payload deletion use only the stage lock.
If the record remains, inventory checks the expected stage under the observed home folder.
Only confirmed absence during `discarding` permits a new review for record removal.
The review token binds this scope, the record and its generation, the node and the storage directories.
The node checks them again under the same lock before it removes the record.
A missing stage during publication or any other phase leaves the record available for investigation.

An explicit home record says where a snapshot lives. A verification stamp
records metadata associated with a successful check. Neither record invents
file identity; the manifest supplies it. Prepared copies are associated with
their spec and job ranks. Pins preserve copies, while ownership and dependency
checks prevent deleting data used by another recipe or running container.

Prepared bindings may share a verified prepared copy on the same physical node.
The existing view records are the references; there is no separate reference
counter or content database. Copy selection matches the full snapshot manifest
and confirms the files before publishing the new spec/rank/topology binding.
The node serializes binding changes and last-reference deletion with its
lifecycle lock. Controller-only and node-only references both preserve storage
after interrupted publication. Shared records use private schema 3 with a
`binding_schema` of 1 or 2 to retain their original key layout. Converting all
owners before adding another binding makes older readers refuse the new
ownership semantics. This does not change serving-spec identity or the public
prepared-set envelope.

An archive contains the complete snapshot and its manifest. The
reviewed spec supplies restoration identity after controller loss. The archive
shares model bytes across recipes and is independent of controller-local
placement records. Its configured path follows operator policy.

## Catalog observations and serving state

Catalog rows come only from schema-valid specs in `releases/`. Presence there is
the maintainer's catalog decision; `state` and `review` are nullable metadata,
not membership or serving gates. Rows combine any supplied review information
with saved observations of known managed files and archives. Reading the
catalog does not inspect arbitrary caches or contact serving nodes. Observation
age is explicit and unobserved state stays unknown.

`models check` (**Check now** in the menu) refreshes operational observations.
Start independently rechecks identity, recipe, geometry, image, capacity,
placement and ownership. A previous successful check does not authorize a
later action. A live service observation is separate from both catalog review
and prepared-file state.

## Qualification and contribution

The workbench retains complete attempts and detailed diagnostics privately.
New campaigns use baseline-v2: five graded criteria plus the retained greedy
repeatability diagnostic. Baseline-v1 remains available for historical campaigns;
its six-outcome policy is unchanged. See
[measurements and history](CONTRACT.md#measurements-and-history) for the evidence
contract. Neither policy determines catalog membership.

Baseline-v1 keeps six minimum checks: exact snapshot identity, serving smoke,
same-boot repeatability, pinned GSM8K accuracy, the 60-minute soak and required
performance measurements. Every participating node is checked before and after
measurement; missing nodes, altered contracts or restarts invalidate the run.

The workbench packages the spec and any measured evidence without assigning
catalog authority to the evidence. Explicitly requested publication opens a
contribution PR. Schema and filename checks gate catalog structure; evidence
verification and current launch compatibility are separate diagnostics. Their
results never add or remove membership. Deterministic evidence checks establish
document consistency only; physical execution claims still require maintainer
judgement.

The catalog began empty, with no imported experiments or recipes. The deeper
`validated` suite is deferred. State and review metadata do not authorize or block serving;
operational prerequisites still apply.


Schema 3 extends the same lifecycle with named required snapshots while retaining
`recipe.model` as the target. A shared projection enumerates the complete set;
prepared-view keys include the snapshot manifest in their new record format.
Homes, transfers, verification, and archives continue operating per manifest.
Preparation plans and runtime checks cover the complete snapshot/rank matrix.
Speculative model references resolve through the existing container compiler.
The public CLI supports selecting an individual snapshot for acquisition,
archive creation, restoration, or home movement; complete-set integrity does
not depend on agent orchestration. See [the contract](CONTRACT.md#required-snapshots-and-speculative-decoding).
