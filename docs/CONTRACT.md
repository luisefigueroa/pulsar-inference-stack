# Public spec and execution contract

Workbench and other clients invoke the `pulsar` executable. They do not import
Stack modules, source its shell library, or require a matching Git commit.
`pulsar contract --json` lists implemented operations and supported document
versions. Check the operations needed for an action before performing it.

For setup and lifecycle procedures, use [Operations](OPERATIONS.md). This page
is the reference for document identity, command results, and compatibility.

## Documents and identity

A schema-2 or schema-3 `pulsar-serving-spec` contains `schema_version`, `kind`,
`spec_id`, `recipe`, `source`, `state`, and `review`. The spec ID is SHA-256 over canonical
JSON containing the schema version and complete recipe. The source image
repository locator and nullable catalog metadata do not affect identity.

Image repository locators must have valid Docker repository components; empty
components, invalid separators, and uppercase repository paths are rejected.
The contract continues to exclude tags, digests, and registry ports from this
field. Component validation follows the
[Distribution reference grammar](https://github.com/distribution/reference/blob/main/regexp.go).

Each recipe contains the model ID and commit, complete snapshot manifest, image digest, hardware geometry and explicit container settings.
vLLM recipes include engine argument tokens and a literal container environment.
The [Flare prototype](#flare-serving-prototype) uses a typed engine and package instead.
Snapshot manifests retain schema 1
and their original `snapshot_revision` field and hashing for storage reuse.
vLLM tool choice and both parsers are optional. Publication checks explicit
settings against the [catalog admission policy](CONTRIBUTIONS.md#catalog-admission).
Flare spec verification checks the recipe independently of catalog image approval.

Container settings may include the optional [guard policy](SERVING_GUARD_SCHEMA.md).
`contract` advertises its supported document versions through
`serving_guard_schema_versions`. Guard metadata participates in recipe identity
and can be validated for catalog and evidence purposes. The separate
`guarded.template`, `guarded.validate`, `guarded.run`, `guarded.stop` and
`guarded.reconcile`
operations provide [bounded guarded serving](GUARDED_SERVING.md). Ordinary
launch still rejects guarded recipes, and static launch compatibility reports
that limitation separately. `start --dry-run` can plan a guarded recipe without
launching it; its retained guard program must match the recorded hash.

`image.check` and `image.stage` inspect or explicitly stage a recipe's pinned
image on its selected confirmed ranks. A local named export uses an explicit
same-repository `--export-tag`, binds it to the pinned digest and image ID,
refuses destination tag conflicts, and requires exact repository/digest readback.
Image IDs alone do not establish a pinned reference. Named export and registry
pulling are separate modes; an incomplete named stream never falls back to a
pull. `--plan` observes only, while `--yes` applies the selected stage.

Optional [memory estimates](MEMORY_ESTIMATES.md) supply reviewed resident-weight
inputs for an exact effective spec. They affect admission calculations and the
recorded launch plan, not recipe identity or evidence of physical fit.

For Flare, keep all four confirmed members in verified saved ring order.
Do not select a subset or reorder ranks. See [installation review](OPERATIONS.md#review-a-flare-installation).

For vLLM, explicit multi-node `--placement-nodes NODE_ID,NODE_ID` is operational input,
not recipe data. It selects ordered confirmed members for preparation, file and
image checks, guarded dry-run/run, and pre-launch resource sampling. An
ordinary `start` accepts it for a multi-node recipe whose named nodes are saved
members cabled as the recipe needs, which the launch check decides from saved
membership; the first named node runs the API. A placement the launch check
refuses, a node that is not a saved member, and a spec with a serving guard are
refused before any node is contacted. Omission retains first-N placement; `--node` retains its one-node/home
meaning. Selection
does not change membership or `spec_id`. Existing launch-plan rank/node fields
bind it and produce a distinct `service_id` for a different ordered placement.
The verified snapshot home may be another confirmed member; complete source
home verification and serving-copy coverage remain separate requirements.

Generate an editable JSON draft rather than guessing defaults:

```sh
./pulsar spec example --nodes 1 --json
./pulsar spec freeze --draft draft.json --manifest snapshot.json --json
./pulsar spec verify --file spec.json --json
./pulsar spec compare --before previous.json --after spec.json --json
```

The JSON envelope's `result` is the draft/spec document. Save that document,
not the response envelope, as the input to the next document command. Examples
leave model identity and image digest unset until the maintainer supplies them.
Unknown fields, conflicting arguments, and missing execution settings fail.
Geometry owns TP/PP flags; site bindings own model paths, ports, addresses,
served names, and credentials. Literal recipe environment cannot override those
reserved bindings. No draft is executable Bash.

## Offline Flare preview

`spec preview` checks local files. Use `--json` for one command template per rank.
It cannot acquire files, contact nodes, grant trust, start a process on a node,
or add a catalog entry. Check `engine_previews.flare` in `pulsar contract --json`
before using this CLI operation. The supported serving spec versions stay at 2 and 3.
For a serving candidate, see the separate [Flare serving prototype](#flare-serving-prototype).

Generate a preview draft. The command prints the draft directly without `--json`.

```sh
./pulsar spec example --engine flare --nodes 4
```

Save the draft as `draft.json`. Fill in its empty fields.

- Set `recipe.engine.version` to a value in `engine_previews.flare.supported_versions`.
  The example and the contract's `version` field keep the 0.7.4 default.
  For older contracts without the list, use only the advertised `version`.
- Use the prepared Flare repository and its full commit for `recipe.model`.
  The snapshot manifest must describe that package, including the public profile.
- Leave `source.image_repository` and `recipe.image_digest` null to check
  the package before you select an image. Set both to compute a recipe ID.
  The preview checks the reference syntax. It does not inspect an image.
- Copy the core ID, deployment ID, model ID, publisher namespace and public key
  fingerprint from a trusted [Flare inspection](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/cli-design.md#53-flare-inspect).
  The fingerprint is the SHA-256 digest of the raw 32-byte public key.
  Keep the signed `recipe.engine.core.model_id` exactly as reported, including any `owner/` prefix.
  Stack accepts `name` or `owner/name` up to 256 characters in total. Each part starts with an ASCII letter or digit.
  Subsequent characters can also include dots, underscores and hyphens. Stack serves this name unchanged.
  Set the layer count, embedding table count and core concurrency limit.
- List the supported multi-token prediction (MTP) draft depths in increasing
  order. Include zero only for a core with a plain decode graph.
  Choose one listed depth. At depth zero, set `adaptive_verification_alpha` to `null`.
  At positive depths, 0.7.4 requires a positive decimal string without trailing fractional zeros.
  Flare 0.7.7 [removed the alpha option](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.7/flare-cli/src/cli.rs).
  Use `null` at all depths for 0.7.7. Positive depths still enable adaptive verification.
  The draft defaults are examples. Check them against the selected package.

Use the original public profile bytes. Development packages use
`development-publisher.json` in place of `publisher.json`.

```sh
./pulsar spec preview --draft draft.json --manifest snapshot.json \
  --publisher publisher.json --json
```

The preview supports [prestaged cores](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/multi-host.md#prestaged-cores)
on four GB10 nodes with tensor parallelism 4 and pipeline parallelism 1.
Each rank needs a complete read-only snapshot. The directory check covers
rank files, layers and whole or sharded embedding tables. The template uses
disk storage for tables and remaining memory for the key-value cache.
Rank zero hosts the API and rendezvous. The other ranks join as peers.
The template selects [CPU proxy relay on a ring](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/multi-host.md).
It sets the served name to the core model ID to distinguish packages with a shared alias.
Each `argv` includes the executable as its first element.
The [container requirements](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/packaging-and-release.md#serving-container)
include ARM64, user and group 10001, unlimited locked memory and permission for
three `io_uring` system calls. Mount targets contain no host paths or key values.
The read-only trust store assumes the operator already accepted the exact signer
and terms on each node. Flare [can require a write](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/flare/src/trust.rs#L637-L665)
when a stored entry changes. The template grants no first-use approval.

Three optional files add independent checks.

- `--inspection FILE` accepts saved `flare inspect --graphs --json` output for
  the selected deployment and all ranks. It checks the reported signature
  status, identity, companion names and sizes, GPU architecture, rank order, concurrency,
  [RoCE proxy version](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/helios/src/execution/roce.rs#L86-L96)
  and declared graph depths. Inconsistent metadata rejects the request.
- `--topology FILE` checks an existing verified four-node ring with enrolled
  SSH identities, IPv4 control addresses and two IPv4 RoCE links per cable.
  Each `rank_config_toml` lists the four local adapters for
  [Flare's network configuration](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/multi-host.md#roce-devices-and-traffic-class).
  Omission leaves that field null and a placeholder for the rank zero address.
  Keep output with site addresses private.
- `--responses FILE` accepts an object with `health` and `models` entries.
  Each contains an integer `status_code` and the JSON `body` from
  [`/health` or `/v1/models`](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/api.md).
  Check `result.api_sample.matches` and `failures` even when the command succeeds.
  Without `--json`, a mismatch exits 1.
  A sleeping service fails this check. The model ID and root must both match
  the core model ID. The check also compares concurrency and reports a fixed
  temperature when present.

The schema-1 `pulsar-engine-preview-draft` produces a `pulsar-engine-preview`.
With a pinned image, `recipe_id` hashes the canonical JSON object containing `kind`,
`schema_version` and `recipe`, including the complete manifest.
The image locator, topology and observations stay outside this hash.
Without an image, `image` and `recipe_id` are null.
The result has no `spec_id` and always reports `launch_supported: false`.
Freeze, verification as a serving spec, catalog loading and launch reject it.
The preview does not authenticate a saved report, verify signatures or payload
bytes, or establish [publisher trust](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/signing.md).
Use `unchecked` to identify remaining runtime and ownership checks.
The offline tests use synthetic files, saved responses and simulated nodes.

```sh
python3 -B -m unittest tests.test_flare_preview
```

## Offline Flare plan

`spec plan` prepares the four rank commands and checks saved observations.
It never connects to a node, runs Docker, approves a publisher, or starts a service.
Keep plans and node reports private. They can contain site addresses and node identifiers.

Use the [Flare preview inputs](#offline-flare-preview) with an image repository and digest.
Supply an all-rank [Flare inspection](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/cli-design.md#53-flare-inspect)
for the selected deployment. Include `--graphs --frontend --json` and use signature verification.

```sh
./pulsar spec plan --draft draft.json --manifest snapshot.json \
  --publisher publisher.json --inspection inspection.json \
  --image-inspection image.json --seccomp-profile seccomp-io-uring.json \
  --topology topology.json --json
```

The response contains the following information.

- `result.ranks` describes the API process on rank zero and its three peers.
  Each entry includes the full executable argument list, mount targets, device configuration and a memory subtotal.
  Treat `argv[0]` as the entrypoint. Do not pass it again as the first argument to that entrypoint.
  The plan uses one read-only complete snapshot and a separate writable core cache per rank.
  Only rank zero receives an API key file. The plan has no host paths or keys.
- `result.startup` places rank zero first. Its rendezvous must accept peers before the HTTP service can become ready.
  Each rank also [opens a temporary TCP listener](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/flare-cli/src/distribution.rs#L125-L132)
  on all IPv4 interfaces. Port zero requests a dynamic port.
  Review exposure on the host network. The API key leaves [health and metrics](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/api.md#health-and-metrics) public.
- `result.recipe_id` stays the same as the preview ID.
  `result.plan_id` binds the image locator, inspection details, rank order, network endpoints and runtime settings.
  It hashes the canonical result object before adding `plan_id` and `preflight`.
  It cannot identify a serving spec. The result kind is `pulsar-flare-plan`, schema 1.
- `result.preflight.checks` lists the expected conditions, each with an `id`, `rank`, `outcome` and `message`.
  A null rank means a plan-wide check. Outcomes are `pass`, `fail` and `not_run`.
  Check `result.preflight.offline_checks_passed` even when the JSON envelope reports success.
  Missing reports and failed checks keep this field false.
  Without `--json`, an incomplete or failed assessment exits 1. Invalid inputs exit 2 in either mode.
- `result.launch_supported` is always false. A matching set of reports grants no execution authority.
  See `result.preflight.unchecked` for facts that require independent verification.

### Plan inputs and limits

- `--topology FILE` accepts the saved manifest or a successful `pulsar topology show --json` or `topology check --json` observation.
  The plan uses the verified four-node ring in its saved order.
  Each cable needs two separate, nonoverlapping IPv4 subnets with distinct local adapters.
  Stack compares the saved and reported neighbors. An extra connection across the ring blocks the assessment.
  The planner excludes link-local addresses because the saved topology cannot prove [direct neighbor discovery](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/multi-host.md#network-connections-and-fabric-routing).
  Without the file, `plan_id`, placement and network configuration stay null. The commands contain a placeholder.
- `--image-inspection FILE` checks a saved `docker image inspect` object or one-element array.
  It checks Linux ARM64, the exact repository digest, Flare entrypoint, user, stop signal, volumes and health check.
  The [NVIDIA container](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/packaging-and-release.md#serving-container)
  needs access to the host driver. An image inspection cannot establish that access.
- `--seccomp-profile FILE` compares the exact bytes of NVIDIA's [v0.7.4 system call filter](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/selene-manager/deploy/seccomp-io-uring.json).
  A matching digest establishes file identity only. This command never installs a filter.
- Optional `--snapshot DIR` verifies the complete file set, sizes and SHA-256 digests of one explicit directory.
  It can read hundreds of gigabytes. It rejects links and known network filesystems.
  The check creates no preparation record and cannot satisfy any rank's snapshot check.

The storage total covers four complete copies before caches and overhead.
The memory subtotal sums device allocations, mapped host allocations, whole-table scales and the configured embedding cache.
With [Flare 0.7.7 disk storage](https://github.com/NVIDIA/hyperflare-inference/pull/1147), complete tables may occupy part of this cache.
Count the budget once. The `row_cache_bytes` field records that budget. It cannot predict which tables fit.
[All-rank inspections](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/helios/src/runtime_core/describe.rs#L800-L835)
sum scale bytes across shards. The planner excludes those scales and marks `excludes_sharded_scales` on each affected rank.
Available memory and any nonzero container limit must exceed the known subtotal.
Dynamic state, the key-value cache, driver allocations and system reserve can still prevent startup.

### Saved Flare node reports

With a ring, `result.preflight.node_report_templates` contains one blank object per rank.
Use these objects to assemble saved observations. [Live Flare checks](#live-flare-checks) fill the host fields separately.
Keep each template's `kind` (`pulsar-flare-node-report`), `schema_version` (1), `plan_id`, `rank` and `node_id` unchanged.
Set `observed_at` to an ISO 8601 timestamp with a time zone.
Leave unknown observations null. Use JSON booleans for access and test outcomes.
Never put API key contents, credentials or private keys in a report.

| Field | Evidence for this rank |
| --- | --- |
| `probe` | Stack node probe, schema 1 or 2. Node identity, control interface, hardware, Docker and the four planned links must match. |
| `image` | Saved Docker inspection on this node. The reference image alone cannot confirm local presence. |
| `doctor` | Saved [Flare diagnostics](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/cli-design.md#54-flare-doctor) for GPU 0 with the rank configuration. Require distinct GPU IDs and a passing `spark.cx7` check covering the planned links. |
| `snapshot` | Complete local manifest ID, model commit, file count, total bytes, `verification` set to `sha256` after full hashing, filesystem type and readability by user 10001. Include the verified envelope digest and signature result. |
| `runtime` | Container user and group, both locked memory limits (`-1` for unlimited), driver and RDMA access, writable core cache and SHA-256 of the readable rank configuration. Include the filter digest, three `io_uring` results and a separate disk read. |
| `trust` | Existing [trusted entry](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/flare/src/trust.rs#L637-L665) with name, namespace, fingerprint, hexadecimal public key and identity. Include store readability and prior acceptance of the terms. |
| `mem_available_bytes` | Available unified memory in bytes on this node. |
| `service` | Idle GPU, no running container with the Pulsar managed label and permission to bind a dynamic TCP port. Rank zero needs free API and rendezvous ports and a readable, nonempty key file. Each peer needs a route to rank zero. |

Save each report as a separate JSON object. Repeat `--node-report FILE` on the original command for each rank.
Duplicate ranks, stale plan IDs and conflicting node identities reject the input.
A development key uses the `profile` identity. For production keys the plan expects a recorded `huggingface.co` identity.
An imported profile cannot establish acceptance. Neither the observations nor a matching key establish current publisher identity or revocation status.
The command compares saved facts without authenticating their source or applying a freshness threshold.
Check the observation times and verify live conditions separately.

```sh
python3 -B -m unittest tests.test_flare_plan tests.test_flare_preview
```

## Live Flare checks

Use `flare check` to inspect the confirmed four-node ring before any transfer or launch.
Keep its output private. The reports identify machines, control addresses and network interfaces.
Use [the offline planner](#offline-flare-plan) to work without node access.

### Check a frozen Flare spec

Set `SPEC` to the complete `spec_id` of the selected Flare catalog entry.
Use this command to include site metadata.

```sh
./pulsar flare check --spec "$SPEC" --check-site --json
```

For a [private candidate](#freeze-a-candidate-offline), use its complete ID and supply the matching file.
The second command adds the site metadata check.

```sh
./pulsar flare check --spec "$SPEC" --spec-file candidate.json --json
./pulsar flare check --spec "$SPEC" --spec-file candidate.json --check-site --json
```

The frozen path uses the verified spec, its image repository and the saved ring.
It needs no original authoring files. Discover this format under
`result.serving_engines.flare.spec_check` in `./pulsar contract --json`.
The `pulsar-flare-spec-check` report uses schema 1.
Its `plan_id` binds the selected and effective IDs, package, topology, ordered ranks, ports and exact image.
Host observations and optional site results do not change that ID.
Read `ordered_node_ids` and `rank_configs` in rank order.
Each configuration describes the expected file on one machine. It contains no observed site data.
Use `seccomp_sha256` to check the expected system call filter.
The spec supplies four memory subtotals. The detailed package inspection remains `not_run`.
A saved package digest cannot establish a new inspection.

### Check a draft

Do not combine these authoring files with `--spec`.

```sh
./pulsar flare check --draft draft.json --manifest snapshot.json \
  --publisher publisher.json --inspection inspection.json \
  --image-inspection image.json --seccomp-profile seccomp-io-uring.json --json
```

The last two files are optional reference checks. They cannot establish the state of a node.
Draft checks require a pinned image and the same saved inspection as `spec plan`.
Both selectors reject `--topology`, `--snapshot` and `--node-report`.
Only the current Stack installation supplies confirmed membership and SSH trust.
The command validates the saved ring and SSH configuration before contacting a peer.
It checks each node's identity before the detailed host probe.
A missing or mismatched node keeps its position. Other nodes can still return observations.
Stack rejects the collection if it detects a membership change.

Stack uses local commands and management SSH. It sends the host probe on standard input and pings only the saved links.
It uses private temporary files on the controller. It saves no service, model or trust records.
It never installs software, pulls images, downloads weights, accepts terms, changes keys or starts containers.

### Inspect site metadata before distribution

Use the same inputs as the host check. Add `--check-site` when authorized to inspect site metadata.
The default check and image staging skip this inspection. Both work without site configuration.
Either selector supports this check before acquisition. Choose the frozen selector when only the spec is available.

Discover support in `pulsar contract --json` under `result.serving_engines.flare.prerequisites`.
Version 1 names `offline` (`spec.plan`), `host_inspection` (`flare.check`), `preparation_preview`
(`model.prepare`) and `launch_preflight` (`start`). Require the following `site_inspection` object
before using the option. On older versions, use only the advertised operations.

```json
{"operation":"flare.check","option":"--check-site","schema_version":1,"metadata_only":true}
```

The controller selects the same [site directory](#prepare-the-site-separately) as Start, including `PULSAR_FLARE_DIR`.
The probe checks the host user mapping, directory traversal, file type, size, permissions and possible read access.
Only rank zero needs the credential. The probe reads no site file contents and changes no access rules.
Host metadata cannot prove effective container access, filesystem support for access lists, valid configuration, signing trust or acceptance of terms.

Only this option adds `result.site_checks`, schema version 1. Each row in `checks` gives the rank, check ID,
outcome, reason, affected operations (`blocks`) and a fixed message. `host_blocks` maps existing host check IDs
to the affected operations. The existing checks, replay reports and plan ID retain their original formats.
A completed inspection grants no permission to proceed.

| Requirement | Affected operation | Interpretation |
| --- | --- | --- |
| Confirmed identity and SSH trust | Acquire, Prepare, Start | Only verified members can supply observations. |
| `uid_mapping` | Prepare, Start | User 10001 must map to the same host user and differ from the preparation account. |
| `destination_filesystem` | Prepare, Start | Reject known network storage. Start checks actual prepared files. |
| `destination_mount_writable` and `space_for_new_copy` | Prepare | The mount flag and space describe a new copy. Prepare checks the selected destination and account. |
| `site_directory`, `seccomp`, `rank_config`, `publisher_trust`, `api_key` | Start | Start checks fresh metadata and validates the actual files. |

A missing parent produces one `parent_missing` failure per affected rank. A missing site directory gives `directory_missing`.
Dependent files then report `not_run` with `reason: prerequisite_failed` and `depends_on: ["site_directory"]`.
A missing file, unsafe path, denied access or unsafe permissions produces a separate failure when the directory is available.
Missing evidence gives `not_run`. A passing metadata check cannot replace Prepare or Start checks.
Full validation can also reject invalid formats or mismatched contents. Diagnostics omit the contents and parser output.

### Reading a live report

`--json` returns the standard envelope. A completed check returns `ok: true` even with failures.
Read `result.checks`, `result.host_checks` and, when requested, `result.site_checks.checks`. Each has an outcome of `pass`, `fail` or `not_run`.
Draft checks return `pulsar-flare-check`, schema 1, without a serving spec ID.
[Frozen checks](#check-a-frozen-flare-spec) carry both serving IDs.
Without `--json`, a failed condition exits 1. An incomplete check without a failed condition exits 3.
Both `launch_supported` and `offline_checks_passed` stay false for these host observations.

- `nodes` records each rank's status and host facts. `observed` means a host returned a valid report. Individual facts can remain null.
- `node_reports` contains four [planner inputs](#saved-flare-node-reports) bound to the same plan.
  For a draft, save each object separately. Replay them with `spec plan --topology FILE` and four `--node-report FILE` options.
  Supply the same package and reference files. Compare the plan ID and `preflight.checks` with the live result.
  Only `flare check` evaluates `host_checks` and `fabric`.
- `image_status` distinguishes `inspected`, `missing`, `digest_only` and `unknown`.
  Stack checks the exact local reference against the plan. A digest under another name still fails that check.
  A failed inspection requires a successful Docker listing before Stack reports a missing reference.
  The report uses `{}` for an absent reference and null when Docker cannot establish the result.
- `mem_available_bytes` measures available host memory. Compare it with the rank subtotal in `memory_subtotals`.
  A positive margin excludes dynamic allocations. `space_for_new_copy` compares free bytes after the Stack reserve with one complete snapshot.
  It uses the configured prepared-copy directory or its nearest existing parent. It neither reserves space nor verifies files.
  With a separate copy budget, a known shortfall fails. Otherwise the allowance remains unknown until `pulsar model budget` checks usage.
- `gpu_architecture` checks for one GPU with compute capability 12.1. GPU activity counts visible compute processes.
  A running container with the Pulsar managed label sets `service_absent` to false.
  Complete Docker counts with zero managed containers set it to true, even when other containers run.
  Incomplete counts cannot establish absence. Start also requires a confirmed idle GPU on every rank.
  These checks cannot exclude later GPU use by an idle container. Use `pulsar inventory` to review other workloads.
  The host check grants no authority to stop a service.
- `roce` checks the selected ConnectX-7 devices, their active ports, IPv4 addresses and host device files.
  The probe follows [Flare's address selection](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/helios/src/execution/roce_fabric.rs#L494-L541).
  It checks address index 3 first, then the lowest eligible index on each adapter.
  `fabric.bidirectional` counts saved links that answer interface-bound pings in both directions.
  It remains null if any identity check fails. ICMP replies cannot establish RDMA operation.
- Each peer checks its local route to rank zero. Rank zero checks both kernel TCP tables for port use.
  No socket test establishes bind permission, remote access or firewall policy.
- `host_io_uring` reads the [host kernel setting](https://docs.kernel.org/admin-guide/sysctl/kernel.html#io-uring-disabled).
  A restricted group leaves the outcome unknown. `host_memlock` describes the probe process only.
  Container driver, device, memory and system call access still need separate verification.

Flare diagnostics, disk reads, complete snapshot verification, signing trust, terms and credential contents remain unchecked.
Recheck changing conditions before any later action. A saved report cannot establish current availability.

### Stage a Flare image

#### From a frozen spec

Use the full selected spec ID. Omit `--spec-file candidate.json` from both preview and transfer commands for a catalog entry.
Check `result.serving_engines.flare.image_stage` in `./pulsar contract --json`.
Choose one preview. The default preview checks the local nodes for an exact registry pull.
The export preview requires an existing rank-zero tag in the pinned repository.

```sh
./pulsar image stage "$SPEC" --spec-file candidate.json --plan --json
./pulsar image stage "$SPEC" --spec-file candidate.json --export-tag "$EXPORT_TAG" --plan --json
```

Read `target_ranks`, `image`, `mode` and `export_reference` before approval.
An empty target list needs no action. The preview does not contact the registry.
Each destination must have a confirmed identity and an observable image store.
Stack refuses a digest under another name, conflicting export tags and inconsistent local image IDs.
It checks Linux ARM64, the exact reference, entry point, user, stop signal and container configuration.
An absent image can only be checked after transfer.

Set `STAGE_ID` to the selected staging preview's `result.plan_id`.
The separate `flare_plan_id` identifies the host plan.
The staging ID also covers the transfer source, observed image identity and exact missing ranks.
After explicit approval, use only the matching command.

```sh
./pulsar image stage "$SPEC" --spec-file candidate.json --pull --plan-id "$STAGE_ID" --yes --json
./pulsar image stage "$SPEC" --spec-file candidate.json --export-tag "$EXPORT_TAG" --plan-id "$STAGE_ID" --yes --json
```

A pull uses the exact repository and digest on each missing node, including rank zero.
An export copies from rank zero to missing peers. Neither operation switches source.
Stack checks the plan again before transfer and inspects all four nodes afterward.
A failure can leave partial transfers. Inspect the current state with a new preview before retrying.
A successful stage provides no launch or trust approval.
Discover these options under `serving_engines.flare.image_stage`.

#### From a draft

Use `result.plan_id` from the draft `flare check` and the same input files.
Choose an existing rank-zero tag in the pinned repository.
Preview the operation before you approve any transfer.

```sh
./pulsar image stage --flare-plan "$PLAN_ID" --export-tag "$EXPORT_TAG" \
  --draft draft.json --manifest snapshot.json \
  --publisher publisher.json --inspection inspection.json \
  --image-inspection image.json --seccomp-profile seccomp-io-uring.json --plan --json
```

Stack rebuilds the plan and checks the confirmed ring, local image digest, tag and image ID.
It rejects unknown image status and conflicting destination tags.
Read `target_ranks` for the proposed destinations. An empty list means all four nodes already have the pinned reference.

After approval, replace `--plan` with `--yes`. Stack checks the current targets again.
It streams the named image from rank zero to peers that lack the exact reference.
After a transfer, `ranks` reports the new observations. The original targets remain in `target_ranks`.
If a transfer fails, preview again to identify the remaining work.
This operation never pulls from a registry, copies model files or starts a container.
It cannot establish launch readiness.

## Flare serving prototype

Check `result.serving_engines.flare` in `./pulsar contract --json` before use.
The adapter retains `stage: prototype`. Its separate `catalog_supported: true` flag enables
[catalog admission](CONTRIBUTIONS.md#catalog-admission) for the reviewed Flare 0.7.7 image.
The draft preview and offline plan cannot establish eligibility to serve.
This adapter targets Flare 0.7.4 and 0.7.7 on exactly four GB10 nodes in saved ring order.
Check `serving_engines.flare.supported_versions` before freezing a candidate.
Use a separate image digest for each runtime. Review its build provenance before use.
Stack rejects the [known 0.7.4 image and parent](IMAGE_PROVENANCE_FLARE_0_7_4.md) for 0.7.7.
A digest alone cannot establish the runtime version of another image.
The 0.7.7 template disables persistent scheduler history to keep the home directory read-only.
Both versions use the same [system call filter](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.7/selene-manager/deploy/seccomp-io-uring.json).
Both require complete per-rank TP4 layer files. Packages with shared TP3 and TP4 shards remain unsupported.
The adapter uses one GPU per node, TP4, PP1, two rails per link and the CPU proxy relay.
Catalog membership does not establish qualification or readiness on a particular ring.

Follow the [installation review](OPERATIONS.md#review-a-flare-installation) in order.
Use the catalog ID or frozen candidate for the [host check](#check-a-frozen-flare-spec).
Configure [site files](#prepare-the-site-separately) independently.
Review [image staging](#from-a-frozen-spec), [snapshot access](#prepare-flare-snapshot-access)
and [Start](#check-start-and-recover) separately. Each review covers a different action.

| Review | Use the value from that operation's preview | Apply option |
| --- | --- | --- |
| Frozen image staging | `result.plan_id` from `image stage --plan` | `--plan-id` |
| Prepare with access grants | `result.review_token` from `model prepare --grant-flare-access --plan` | Optional `--review-token` to require that exact plan |
| Start with a settings file | `result.settings_id` from `start --dry-run` | `--settings-id` even for explicit defaults |

None of these values grants authority. Repeat the affected review after a mismatch.

### Freeze a candidate offline

Use the original [draft and publisher profile](#offline-flare-preview) and the [all-rank inspection](#offline-flare-plan).
Pin the ARM64 image repository and digest first. Use the complete manifest for the exported package.

```sh
./pulsar spec freeze --engine flare --draft draft.json --manifest snapshot.json \
  --publisher publisher.json --inspection inspection.json --json
```

Save the envelope's `result` in `candidate.json`. Use its full `spec_id` as `SPEC`.
Development packages require the exact `development-publisher.json` bytes from the manifest.
This operation checks input consistency. A saved inspection cannot establish publisher identity or verify current files.
The draft, preview, offline plan and host report remain ineligible for Start.

The schema-2 recipe uses `engine` and `package` in place of vLLM arguments and environment settings.
The spec ID covers the manifest, image digest, geometry, container settings and typed engine configuration.
It also covers the publisher name, envelope digest, proxy ABI and four memory subtotals.
The engine fixes the verified offline execution mode and the container policy below.
Start refuses arbitrary overrides, replacement, image pulls, memory overrides and skipped preflight.
Keep the core model ID and original rank order. Start defaults to API port 8000.
Use [Flare settings previews](#preview-flare-launch-settings) to check another port, concurrency or shared cache budget.

### Preview Flare launch settings

Read `result.serving_engines.flare.launch_settings` in `./pulsar contract --json`.
Require `preview_only: false` and `review_option: --settings-id` before starting an edited configuration. Use a frozen spec and its full ID.
The following checks contact the selected hosts. Keep their results private.
For a catalog entry, omit `--spec-file candidate.json` from the checks and Start.
The example settings illustrate an override. They do not set catalog defaults.

```sh
printf '{"kind":"pulsar-launch-settings","schema_version":1,"selected_spec_id":"%s","settings":{"api_port":8123,"max_concurrency":4,"kv_cache":{"mode":"shared_tokens","tokens":131072}}}\n' "$SPEC" > settings.json
./pulsar flare check --spec "$SPEC" --spec-file candidate.json --settings-file settings.json --json
./pulsar start "$SPEC" --spec-file candidate.json --settings-file settings.json --dry-run --json
```

Omit a field to keep its recipe or site default. Explicit settings take precedence.

| Field | Accepted values and scope |
| --- | --- |
| `api_port` | Rank zero accepts ports 1 through 65535 except 29800. The rendezvous port stays fixed at 29800. A port change preserves the spec ID. |
| `max_concurrency` | Use a positive integer within the signed limit. The same value applies on all four ranks. |
| `kv_cache` | Use `{"mode":"memory"}`, `{"mode":"context"}`, `{"mode":"concurrency"}` or `{"mode":"shared_tokens","tokens":131072}`. Stack accepts 1 through 2147483647 shared tokens. |

The [Flare cache](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/cli-design.md#runtime-memory-limits)
includes draft storage. Requests share the budget. Page rounding and the prepared prefill chunk can limit usable capacity.
A preview cannot verify capacity. Flare has no per-request `context_tokens` setting here.
The package fixes parser behavior. The adapter locks speculative decoding and rejects other edits.

Compare `launch_settings` and `settings_id` in both results.
The review binds the site directory, source, settings, ordered machines, topology and ports.
It excludes credentials and changing host observations. Repeat the review if a binding changes.
A settings ID does not authorize execution. Image staging has its own review and accepts no settings file.

Changing concurrency or cache changes the effective spec ID.
The recipe keeps `engine.max_concurrency`. A nondefault cache adds `engine.kv_cache_limit`
with `schema_version: 1` and the fields from `kv_cache`.
Omit the extension for the original `memory` mode. Unchanged configurations keep their schema-7 plans.
A changed port, effective recipe or nondefault cache produces a private schema-8 plan.
Stack reconstructs the permitted changes before it accepts that plan.

A dry run cannot create a service record or start a container.
To start with a settings file, review the dry run and use its matching `settings_id`.
This includes files that repeat defaults. Without a file, Start uses the selected recipe and site port.

```sh
./pulsar start "$SPEC" --spec-file candidate.json --settings-file settings.json --settings-id "$SETTINGS_ID" --json
```

`serving_engines.flare.launch_plan_schema_versions` lists both readable formats.
The singular `launch_plan_schema_version` describes the original format.
Observation, logs and Stop use the recorded plan.
Keep a checkout that reads both formats until you stop all schema-8 services.

### Prepare Flare snapshot access

The container runs as user and group 10001. Review the [model preparation](OPERATIONS.md#obtain-prepare-and-start) plan for the selected spec.
For a catalog entry, omit `--spec-file candidate.json` from every Prepare command.
Confirm that host user 10001 is the intended identity on all four nodes.
Anyone who can act as that user can read the granted files through an accessible mount.

```sh
./pulsar model prepare "$SPEC" --spec-file candidate.json --plan --json
./pulsar model prepare "$SPEC" --spec-file candidate.json --grant-flare-access --plan --json
```

Check `result.serving_engines.flare.grant_review` for token support.
Both previews leave model files unchanged. Inspect `result.eligible`, `blockers` and each action's `flare_access`.

| Value | Meaning |
| --- | --- |
| `verify` | The copy already has the exact permissions. Stack checks them again. |
| `grant` | The serving copy needs access. This includes the home when it serves a rank. Without the option the plan is blocked. |
| `blocked` | Stack cannot safely change access. Inspect that node's reported blocker before retrying. |

The preview records no readiness. If the plan is eligible and all actions say `verify`,
apply the approved plan without a grant option or token. Prepare rechecks the copies and records readiness.

```sh
./pulsar model prepare "$SPEC" --spec-file candidate.json --yes
```

If any action needs a grant, use the separate grant preview above.
Each `grant` action includes `flare_grant` with the snapshot path, serving home flag, user ID and exact file and directory rights.
Check each affected copy. An eligible grant preview returns `result.review_token`.
Set `TOKEN` to that value to require the same files, nodes, routes and permissions at apply time.

```sh
./pulsar model prepare "$SPEC" --spec-file candidate.json --grant-flare-access --review-token "$TOKEN" --yes
```

A changed plan blocks the reviewed action before any copy or grant.
Without a token, the existing `--grant-flare-access --yes` authorizes the current eligible plan.
For a private file, use the CLI. The catalog Serve menu cannot select that file.
If a new home needs access after acquisition or restore, review Prepare again.
This option applies only to Flare Prepare. An adoption or a change of rank alone never authorizes a grant.
The option gives user 10001 read access to files and read and search access to directories, including the mount root.
It never grants write access, execution of files, or access to the owning group or other users.

Use node-local storage with Linux access control lists (ACLs).
Prepare checks the host account's [user ID mapping](https://www.man7.org/linux/man-pages/man7/user_namespaces.7.html) before copying.
It refuses an unmapped or remapped user 10001. A read-only preview cannot prove a filesystem will accept a grant.
The preparation account must own each entry. Start with private directories (`0700`) and regular files (`0600`).
Stack accepts an existing exact grant to user 10001. With that grant, the group mode bits show the ACL mask.
The owning group still has no permissions. Stack refuses unexpected ACLs, default ACLs, links and other modes.
A copy shared with another recipe or mounted by a container cannot receive a new grant.

Stack keeps incoming files private. It checks retained staging files before resuming a copy.
It verifies all four copies before granting access on any node. On each node it grants the root last, then rechecks permissions and SHA-256.
If a grant fails, Stack tries to restore only the permissions it changed on that node.
An interruption can leave partial grants. Earlier nodes can retain their grants. Stack withholds readiness until all four copies pass.
Preview again before retrying. Inspect any unexpected permissions or incomplete rollback first.

### Prepare the site separately

Use [image staging](#stage-a-flare-image) and [snapshot preparation](#prepare-flare-snapshot-access) with the pinned inputs.
Each rank needs the exact image and a complete prepared snapshot on local storage.
Keep site inputs outside the model directory. The default is `/etc/pulsar/flare`.
Set `PULSAR_FLARE_DIR` on the controller for a different absolute directory with the same path on each node.
Use letters, digits, dots, underscores and hyphens in its path components.
The host account must have read access. Keep the directory and files free of symlinks and group or other write permissions.
Use nonempty single-link regular files up to 64 KiB.

| File | Requirement |
| --- | --- |
| `flare.toml` | On each node, save its `rank_config_toml` from the frozen check’s `rank_configs` or the offline plan. Preserve its final newline. |
| `seccomp-io-uring.json` | Use the exact [NVIDIA v0.7.4 system call filter](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/selene-manager/deploy/seccomp-io-uring.json). |
| `trust.toml` | Flare must already remember acceptance of the signer and applicable terms on that node. The trusted entry must match the package name, namespace, key and fingerprint. |
| `api-key` | Rank zero only. Supply one nonempty printable ASCII token without spaces, up to 4096 bytes. Allow no access by others outside the owner and group. |

Review the [signer and terms](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/signing.md) before granting trust.
A development signer requires an existing profile acceptance. Other publishers require an existing verified Hugging Face identity.
Stack never approves, imports or rewrites trust. A profile alone cannot start the service.
Limit access to the host network. The API uses plain HTTP on the rank-zero control address.
The rendezvous uses port 29800. Every rank can also bind an ephemeral TCP port.
[Health and metrics](https://github.com/NVIDIA/hyperflare-inference/blob/v0.7.4/docs/api.md#health-and-metrics) remain public.

### Check, start and recover

For a catalog entry, use `./pulsar start "$SPEC" --dry-run --json`.
After review and approval, omit `--dry-run` to start with the defaults.
For a local file, use the verification and Start commands below.

The dry run reads live prerequisites, including the four site configurations and rank-zero key format.
`model info`, `model check` and Start check the exact host ACLs on every prepared snapshot entry, even when content verification uses saved metadata.
Start never changes permissions. The separate site check uses file modes to detect obvious denials.
The dry run cannot confirm identity mapping inside Docker or actual access by the container user.
It never runs an image or sends the key to a server.

```sh
./pulsar spec verify --file candidate.json --json
./pulsar start "$SPEC" --spec-file candidate.json --dry-run --json
```

Check every rank's available memory against its subtotal, the system reserve and the platform minimum.
The subtotal excludes dynamic allocations and any sharded scale bytes. A pass cannot prove that the model fits.
Only run Start with authority to execute the image and the signed package.

```sh
./pulsar start "$SPEC" --spec-file candidate.json --json
```

1. Start repeats the checks with the library locks held. It requests full SHA-256 verification from the model library.
2. Temporary containers run `flare doctor` and `flare inspect` on every node before serving.
   They receive no API key. The inspector has no network.
   Before inspection, the container checks access to the full mounted tree as user 10001.
   Rank reports must match the signed package, devices and distinct GPUs.
   Stack compares reported parser kinds, prompt encoder, token limits and sampling details across ranks.
   Missing details remain unknown. Investigate conflicting values before retrying. Errors omit the raw reports.
3. Stack saves a private schema-7 or schema-8 launch plan. Rank zero starts first, then the three peers join.
   Each container uses `--prestaged --offline --verify-weights`, read-only inputs and root, unlimited locked memory and a 64 MiB writable [temporary cache](https://docs.docker.com/engine/storage/tmpfs/).
   Docker drops all capabilities and prevents privilege escalation. Only rank zero mounts the API key file.
4. After public health responds, Start verifies the four container IDs, recorded plan, effective spec, mounts and runtime settings.
   It requires an unauthenticated `/v1/models` request to return 401.
   It then verifies the authenticated model ID, root, concurrency and sampling metadata.
   One short completion must return nonempty text without overriding temperature. This check gives no quality or throughput result.

Use the full selected ID for both plan formats, even if the effective ID changed.
Keep all observations private.

```sh
./pulsar inventory --json
./pulsar observe "$SPEC" --full --json
./pulsar status "$SPEC" --json
./pulsar logs "$SPEC"
```

Full observation includes `launch_plan_id` and per-rank `container_id`.
Status checks health, authentication and model discovery without generating tokens.
Require both `result.verified` and `result.healthy` to be true before sending a request.
Inventory alone never authorizes a Flare key or health request.
For a service outside the catalog, use the CLI for status and observation.
The menu offers logs, refresh and eligible Stop actions. It withholds Connect,
health, verification, Restart and Switch for that selection.

For a private restart, retain the candidate and reviewed settings.
Confirm ownership and obtain Stop approval before running the following command.

```sh
./pulsar stop "$SPEC" --json
```

Confirm removal. Review a fresh Start with the same file, placement and intended settings.
Flare has no in-place replacement. A failed new Start cannot restore the previous service.

A failed start rolls back the container IDs it received. An interrupt leaves the recorded service available for inspection and Stop.
If cleanup is uncertain, check Inventory and retry Stop with the complete spec ID.
Stop checks the active record, saved membership, names and labels across the entire ring before removal.
It sends SIGTERM to rank zero first and allows [60 seconds per container](https://docs.docker.com/reference/cli/docker/container/run/) before Docker can force termination.
It removes by ID and retires the record only after confirming absence. Stop retains model files.
Menu Stop uses the same procedure. If any reviewed container ID changes or a missing rank returns, review the service again.
An interrupted or failed Stop can leave a partial service. Do not start a replacement until Stop succeeds.

## Required snapshots and speculative decoding

Schema 3 retains `recipe.model` as the serving target and adds the required
`recipe.required_snapshots` object. Its keys are names matching
`[a-z][a-z0-9_-]{0,63}`; `target` is reserved for `recipe.model`. Each value has
the same `model_id`, `model_commit`, and complete `snapshot_manifest` fields as
the target. Every entry is required on every serving rank and contributes to
`spec_id`. Source manifests, homes, and archives retain their existing digests.

Start with `pulsar spec example --schema-version 2`. Draft schema 2 declares the
same names and model commits, without embedding manifests. Freeze with exactly
one named manifest for each declaration, including the target:

```sh
./pulsar spec freeze --draft draft.json \
  --manifest target=target.json --manifest draft=draft.json --json
```

Use `pulsar-snapshot:draft` as the speculative configuration's model value:

```json
["--speculative_config.model", "pulsar-snapshot:draft",
 "--speculative_config.num_speculative_tokens", "3"]
```

The JSON `--speculative-config` form is also supported, with the reference in
its `model` field. Underscore/hyphen spellings of the flag prefix are accepted.
Do not mix JSON and dotted forms, repeat fields, or supply a separate checkpoint
revision. Every additional declaration must have a supported engine reference.
References in unrelated arguments and bare speculative checkpoint locators are
rejected. Other model-loading argument families are not implemented by this
binding rule. Non-checkpoint speculation can still use ordinary engine args.

For a checkpoint bundled inside a snapshot, use
`pulsar-snapshot:target/dflash` or `pulsar-snapshot:draft/dflash`. The optional
suffix selects a canonical relative POSIX directory containing files in the
declared snapshot's complete manifest. Empty or dot segments, absolute paths,
backslashes, control characters, and non-ASCII paths are rejected. Suffixes are
literal paths, never URL-decoded; a file path or a directory absent from the
manifest is rejected. The complete snapshot remains required and verified on
every rank; selecting a subdirectory does not narrow its manifest. A bundled
checkpoint can reference `target` with an empty `required_snapshots` object,
without adding another snapshot declaration or copy. Existing root references
and spec identities retain their original behavior.

Stack resolves each reference to the exact local snapshot path. The target
keeps its existing mount convention; additional Hub directories mount read-only
under `/pulsar/snapshots/<manifest-id>`, and the engine receives the child
`snapshots/<model-commit>` path. Different commits from one Hub repository do
not collide. Actual mounts, resolved arguments, and files must agree on every
rank. Execution overrides cannot introduce undeclared checkpoints.

Freeze validates identity and references without contacting hardware. Complete
preparation and launch require all members. A passing target-only baseline
cannot qualify a speculative variant; the target still determines the served
model name and baseline accuracy policy.

Draft schema 1 and spec schema 2 remain supported with their existing identity
algorithm. Freezing and launch now reject bare Hub IDs or local paths in a
speculative configuration's `model` field, including schema-2 recipes. An
already-frozen schema-2 spec with such a locator remains readable and
schema-valid, but fails launch compatibility and cannot start. This restriction
also applies to explicit execution overrides. N-gram and MTP configurations
without a `model` field retain their exact argument tokens and schema-2 identity.

To reauthor an affected recipe:

1. Change the draft's `schema_version` from 1 to 2 and add
   `recipe.required_snapshots.draft` with the checkpoint's `model_id` and exact
   `model_commit`.
2. Replace the speculative `model` value with `pulsar-snapshot:draft`. Remove any
   separate speculative revision selector; the declared model commit owns it.
3. Freeze with both `--manifest target=target.json` and
   `--manifest draft=draft.json`, plus any other declared members. The result is
   a new schema-3 spec with a distinct `spec_id`.

Retain the earlier spec and evidence unchanged. Prepare and launch the new spec
only within the maintainer's approved scope, and collect new measurements for
that recipe; earlier measurements do not qualify the new spec.

Schema-3 execution uses prepared-set 2, launch-plan 4, observation 3,
identity measurement 2, and baseline run 4. Other measurements remain schema 1.
Existing launch-plan 3/observation 2/run 3 records keep their meaning. Named
snapshot archive verification uses schema 2 with a `snapshots` map of existing
schema-1 per-snapshot proofs. The timestamped archive observation and contribution
package envelopes keep their current formats. No historical evidence is upgraded.

## Container binding inventory

These are the base container binding rules, not a set of mutable launcher defaults.
Changing its meaning requires a contract change and new conformance vectors.

| Input | Docker/engine binding |
| --- | --- |
| `container.network_mode` | Explicit `--network bridge` or `host`; bridge publishes the selected port |
| `container.ipc_mode`, `shm_size_bytes` | Explicit `--ipc`; private IPC also supplies an explicit shared-memory size |
| `container.ulimits` | Explicit soft/hard memlock and stack limits, optionally nofile |
| `container.memory_limit_bytes` | Zero means no cap; positive values are at least 6 MiB and supply `--memory` |
| Memory/swap binding | A positive memory cap supplies combined memory-plus-swap allowance of twice that cap; this preserves Docker's documented default explicitly |
| `container.cpu_limit_nanos` | Zero means no quota; otherwise `--cpus` with the corresponding decimal CPU count |
| CPU binding | Equivalent default-period CFS quota representations normalize to the same cap; additional affinity, shares, reservations, and unsupported constraints are rejected |
| `container.accelerator_access` | `all`, for the current one-accelerator-per-node platform |
| `container.devices` | The `infiniband` identifier exposes the existing device directory for multi-node recipes |
| `container.restart_policy`, `restart_max_retries` | Explicit restart policy; retry counts apply only to `on-failure` |
| `container.healthcheck` | Explicit HTTP path and timing; null explicitly disables inherited image healthchecks |
| Required manifests and prepared set | Read-only mounts selecting every exact verified snapshot |
| `engine_args` and geometry | vLLM engine tokens plus exactly one TP/PP binding and required rank arguments |
| `container_env` | vLLM literal values, including offline/logging/NCCL settings |
| `engine` and `package` | [Flare serving prototype](#flare-serving-prototype) with fixed rank templates and signed package checks |
| Confirmed rank placement | Rank addresses, fabric devices, and control-interface environment bindings |
| Deployment settings | API/rendezvous ports and served model name; recorded in the private launch plan |
| Credentials | vLLM uses the configured environment. Flare mounts a read-only key file on rank zero. Public specs exclude credentials. |
| Lifecycle mechanics | Container name, detach mode, and ownership/plan labels; no Git-commit label |

Docker documents the CPU quota equivalence and default combined swap allowance
in [resource constraints](https://docs.docker.com/engine/containers/resource_constraints/).
The contract fixes these bindings; it does not claim identical timing across
hosts or prove kernel enforcement through synthetic tests. Private observations
record host architecture, kernel, GPU driver, Docker version, resolved environment,
and model mounts when available.

## Operator overrides

### One-launch settings

For a supported vLLM spec, inspect `entries[].serving_requirements` in
`./pulsar models show "$SPEC" --json`. Read `mutable_controls` and
`constraints.settings` there. The integration contract advertises
`result.serving_engines.vllm.launch_settings`. Each spec limits
the available fields. Guarded trials and historical specs have no editor.
Flare has separate [preview controls](#preview-flare-launch-settings).

Use the complete selected spec ID. Keep settings free of credentials and paths.
This example changes the API port for one launch.

```sh
printf '{"kind":"pulsar-launch-settings","schema_version":1,"selected_spec_id":"%s","settings":{"api_port":8100}}\n' "$SPEC" > settings.json
./pulsar start "$SPEC" --settings-file settings.json --dry-run --json
```

Review `result.launch_settings` and the check outcomes. Set `REVIEWED_ID`
to the complete `result.settings_id` from that review. Use the same placement
for Start. The example assumes the default placement.

```sh
./pulsar start "$SPEC" --settings-file settings.json --settings-id "$REVIEWED_ID" --json
```

Start reads the document once. Omitted settings inherit recipe values and
applicable site settings. Explicit values take precedence. Use one JSON object
with exactly the four fields above. The compact encoding limit is 64 KiB.
Unknown fields, duplicate keys, null values and mixed override formats fail.

| Setting | Accepted input and constraints |
| --- | --- |
| `context_tokens` | Positive integer for input and output together. Reduce within known limits. An increase requires an exact reviewed combination. |
| `max_concurrency`, `batch_tokens` | Positive integers. An explicit batch budget must cover the concurrency and, with chunked prefill disabled, the context. |
| `kv_cache` | `{"mode":"auto"}` or `{"mode":"bytes_per_gpu","bytes":1073741824}`. Explicit bytes take priority. Automatic sizing retains the recipe's GPU memory utilization. |
| `api_port`, `served_name` | Integer port 1–65535 or a single public model alias. Each changes the private launch plan only. |
| `prefix_caching`, `automatic_tool_choice` | Boolean when supported. Automatic tool choice requires a tool parser. |
| `speculative_decoding` | String `"on"` or `"off"` only for a [reviewed pair](#reviewed-speculative-decoding). |
| `tool_parser`, `reasoning_parser` | The listed parser name or `{"enabled":false}`. Disable automatic tool choice in the same edit when necessary. |

Counts are at most 2³¹−1 and bytes at most 2⁶³−1. Integers exclude booleans.
These limits describe inputs. Cache capacity remains unverified.
An explicit resident-weight estimate must match the effective recipe ID.

`launch_settings` contains the selected and effective spec IDs, defaults,
resolved values, changed fields, available controls, API key requirement
and review ID. The outer `spec_id` is the effective ID. `pending_checks`
lists checks that Start deferred or could not reach. After a successful
replacement, the original memory and port deferrals remain in `checks`
and leave `pending_checks`. Prerequisite failures after resolution include
the review and checks in `error`. Correct the blockers and repeat the review.

Repeating all defaults preserves the recipe ID, argument order and metadata.
Changing execution settings derives a candidate with its own ID.
Changing only the port or supported served name preserves that ID and
changes the deployment. Neither change edits the selected catalog file.
Use measurements only for the exact recipe and recorded conditions.

The review ID binds the settings, selected source, policy, effective recipe,
deployment, cluster and ordered nodes. It excludes key contents, timestamps
and live memory. A mismatch requires a new preview. The ID grants no
permission. Start checks live prerequisites again. With edited settings and
`--replace`, Start defers a busy API or rendezvous port only if the active
plan assigns that port to the same role and the running head matches
the plan. Start checks both ports again after removal. Any other busy
port or failed probe blocks removal. Review any separate Stop first.

### Reviewed speculative decoding

Speculative decoding proposes tokens for the main model to verify. For a
reviewed vLLM pair, On uses the selected algorithm and all its parameters.
Off removes only that speculative configuration. The shipped policy
currently lists no approved pairs. A named draft snapshot
cannot be left unused. Recipes with no On configuration have no switch.
The Flare adapter keeps speculative decoding fixed.

Check `result.launch_settings.launch_controls.speculative_decoding` in a
settings preview. A matching pair offers only `on` and `off`. To turn it off,
include `"speculative_decoding": "off"` in the settings object. Omit the
field to inherit the selected recipe. An explicit mode requires a review for
the exact execution settings after other edits. A port or served name change
preserves the pair. Changing context can require a different pair.

The settings ID binds the matching record through `mode_review_sha256`.
A changed record requires another preview. A missing or invalid policy
leaves the original recipe available and locks the switch. An alternate
launch records the review digest in its private plan. Start rechecks the
digest before constructing the container command. Observation and Stop
use the recorded plan even after review removal.

See [review records](CONTRIBUTIONS.md#speculative-mode-reviews) for the
approval and evidence requirements.

### Legacy overrides

Do not combine `--override-file` with `--settings-file`. A catalog override
can preserve the speculative configuration or select the exact reviewed
plain recipe. This also applies to catalog IDs selected through `--spec-file`.
A different draft, method, depth or verification setting requires another recipe.

For vLLM, `pulsar start SPEC --override-file overrides.json` accepts a typed partial object
over `engine_args`, `container_env`, and `container`. Arrays replace arrays;
container object fields merge by name. Model, image, and geometry changes require
another spec. There is no arbitrary Docker-argument escape hatch.

Stack freezes the effective spec before launch, shows its ID, and marks changed
recipes as `Modified recipe`. A no-op override keeps the original identity.
Selected-catalog measurements are reference only for a modified recipe. The
selected spec and its metadata remain unchanged; derived metadata starts null.
`--replace` and `--pull-image` retain independent meanings. Neither an override
nor the deprecated `start --yes` grants them.

The private launch record contains selected/effective specs and resolved site
settings. Containers name that immutable record. Later observation uses the
recorded configuration, not today's checkout defaults or deployment overlay.
Compatible code updates alone do not require a container restart. A different
checkout must explicitly use the intended confirmed topology and state location;
a missing launch record is not reconstructed by guessing current defaults.

Observation passes the recorded deployment settings through model-file
verification, so an overlay edited for future launches cannot redirect an
existing service check. Ulimit comparison includes the complete configured map;
extra limits cannot be dropped from compact evidence.

A successful stop retires active service indexes only for the selected spec,
confirmed topology, and fully stopped nodes. Failed stops retain those indexes.
Immutable launch plans remain as history, while subsequent starts get an
unambiguous active service selector.

## Public operations

Operations that only read or write documents, such as `spec` and `evidence`,
need no Docker, topology, model files, or clean checkout.
Execution operations independently check their live prerequisites.

| Command family | Purpose |
| --- | --- |
| `spec example/freeze/verify/show/compare` | Author, validate, read, and compare serving specs |
| `spec preview` | Check a [Flare draft](#offline-flare-preview) and render a four-node preview from local files |
| `spec plan` | [Plan four Flare ranks](#offline-flare-plan) and compare saved prerequisite checks |
| `flare check` | [Check Flare prerequisites](#live-flare-checks) on the four confirmed nodes |
| `models list`, `models show SPEC` | Read the catalog with each spec's saved file and archive state; saved records only, no node is contacted |
| `model acquire/prepare/info/restore/archive` | Existing explicit model-file lifecycle; use `--model-commit` for first acquisition |
| `model check SPEC` | Check a spec's managed model files and archive, and save what it found as the spec's catalog observation |
| `model budget` | Read prepared-copy storage usage, reserve and allowance on every confirmed node |
| `model files [--json]` | Read managed model-file placement across confirmed nodes; preserve partial observations and inspect uncataloged downloads |
| `inventory` | Read the service inventory: the containers, their ownership and the memory of every confirmed node. Each live run saves it on the controller |
| `doctor` | Check this node, membership, every other confirmed node and the catalog; a spec's own launch checks stay with `start` |
| `topology show` | Read the saved membership; no node is contacted |
| `topology check` | Check every saved node and the fabric between them; saves nothing |
| `topology detect [--candidate HOST ...]` | Discover machines without changing membership or SSH trust; with valid saved membership it saves the changes noticed |
| `ssh-trust check` | Check each confirmed node's recorded SSH identity on its control and fabric addresses |
| `configure archive-root show` | Read the archive location, where it is set and whether its directory can be read and written |
| `start`, `status`, `stop` | Serve, inspect, or stop an owned service |
| `logs SPEC [--node NODE \| --rank N] [--tail N] [--follow]` | Print recent output of an owned service's containers, including exited ones; human text only, no `--json`. Exits 1 when none exists and 3 when a node could not be observed |
| `observe --service-id ID` | Verify all ranks and actual container configuration without mutation |
| `resources --service-id ID --jsonl` | Stream private diagnostics for a recorded service |
| `resources --spec-file FILE [--node NODE \| --placement-nodes LIST] [--override-file FILE \| --settings-file FILE --settings-id ID] --jsonl` | Start node sampling before launch; attach only to the matching owned recipe |
| `policy show baseline-v1` / `policy show baseline-v2` | Read the selected fixed policy and digest; the human form explains each gate |
| `evidence measurement/evaluate/verify/summary` | Construct and assess compact evidence, independently of catalog membership |
| `contribution verify --package DIR` | Validate the exact package, identities, hashes, catalog engine policy and publication privacy |
| `privacy check`, `privacy commits` | Check publication files or commit metadata |
| `selftest` | Run deterministic repository checks |
| `job list`, `job show ID` | List controller jobs or inspect one job |
| `job follow ID` | Wait for the recorded operation result |
| `job cancel ID` | Request cancellation of the selected job |

For edited prelaunch sampling, check that the engine's
`launch_settings.operations` includes `resources`. Pass the selected spec,
placement, settings file and `settings_id` from the Start dry run. Stack
checks the review before emitting the stream header. The version 1 header
adds `selected_spec_id` and `settings_id` for this mode. Its `spec_id` names
the effective recipe. The `service_id` still identifies the selected spec on
the ordered nodes. A matching label cannot prove the API port or live settings.
Use `observe` after launch to verify the service.

`model files --json` returns `kind: "pulsar-model-file-inventory"` and
`schema_version: 1` inside the standard result envelope. It is read-only and
does not create model-library records or register discovered files. `nodes`
retains every confirmed node (plus saved locations outside current membership)
with observation times, scan scopes, disk readings, independent file and
container errors, and `records` (`observed`, or `unreadable` when the node's
prepared-copy records could not be read or reconciled). An `unidentified` entry
with `kind: "incomplete"` (an unfinished copy) carries `container_references`
like a location: the containers that mount it, or `null` when the node's
containers could not be read. `snapshots` groups physical locations by manifest identity,
with model identity, manifest payload estimates, bindings, pins, saved archive
records and existing catalog cleanup routes. Shared paths are not duplicated
for each binding. Locations with `bindings_observed: false` retain saved binding
context only; their pin/shared fields are not current observations. A successful
partial result may contain unknown nodes or
scopes; callers must inspect those fields rather than interpret success as
complete visibility. Missing within an observed managed root is distinct from
an unobservable node. These are metadata observations, not content-hash
verification, allocated disk usage, or a reclaimable-byte guarantee.

Storage previews retain additive capacity context without changing recipe identity
or operation eligibility. Single-snapshot preparation plans for both current spec
schemas include `total_bytes`, `file_count` and per-node `budgets`; budget readings
can include their observed `total` and prepared-copy `path`. Restore plans include
the snapshot size/count, `destination_root` and `destination_space` (null when
unobserved). These readings are estimates from the preview invocation, not space
reservations. Callers must still inspect the existing eligibility and blocker
fields and respect the operation's checks when executing.

Preparation, purge and home-removal plans keep `blockers` as messages and add
`blocker_details` beside them, one record per cause: `code`, the `message` it
explains, `node_id` when one node is involved, and `fix`, a sentence for
people. A `container-reference` record also has `container` (`id`, `name`,
`state` of `running`, `stopped` or `unknown`, and `spec_id`, the selected catalog
spec, when Pulsar started it for a spec), the `mount` that covers the files and the files' `path`.
Its `container` carries `earlier_cluster: true` when its labels name an earlier
saved cluster, which Stop refuses; its `fix` then gives the `docker rm -f` that
removes it instead of Stop. An
`unrecorded-destination` record has the `path` of a folder that is already
where Prepare would place a rank's prepared copy and that no record names. Other
codes are `pinned`, `changed-copy`, `insufficient-space`, `reuse-unverified`,
`copy-route`, `dependent-copies` and `incomplete-preparations`. Older plans may contain
`archive-required`, `discard-required` and `catalog-snapshot`; current home
removal no longer requires an archive or distinguishes catalog and lab homes.
The CLI still accepts `--discard-unpromoted` for compatibility, with `--yes`
required to execute removal. A preparation set plan repeats its
snapshots' records with a `snapshot` field. Branch on `code`; the other text is
for people.

Change note, 2026-10-17: plans gained `blocker_details` beside the unchanged
`blockers` messages.

Change note, 2026-11-04: preparation plans gained the `unrecorded-destination`
code; `prepare --yes` with such a plan exits 1 before it copies or records anything.

Change note, 2026-11-09: preparation plans gained the action `rebind`: this
spec's copy on a serving node, made under another `topology_id` or at another
rank, whose files verify, is taken over under the current membership and rank.
Its action carries `previous` (`topology_id` and `rank` it was made under).
Only the records change; no file is copied or deleted, a pin stays, and the
copy needs no budget. A copy that does not verify, does not match its source or
is mounted by a container keeps today's `changed-copy`, `pinned` or
`container-reference` blocker. Prepared-copy records keep their schema and keys.

Change note, 2026-11-09: `model prepare` gained the opt-in flag
`--adopt-unrecorded`, and preparation plans the action `adopt`. Only with the
flag, a folder at a rank's prepared copy path that no record names, whose
layout (`manifest.json` and `snapshots/REVISION` only), manifest, file set and
file sizes match the snapshot, is planned as `adopt` instead of the
`unrecorded-destination` blocker; the action carries the folder's `path`.
`--yes` then hashes every file against the manifest, reusing no earlier
verification, before any rank of that snapshot is copied, and records the
folder as that rank's prepared copy, on its node at once and on the controller
with the other ranks, only when every file matches. A folder that does not
match keeps the `unrecorded-destination` blocker, with the reason in its `fix`;
one whose hashes differ makes `--yes` exit 1 before that snapshot's ranks are
copied or recorded on the controller. A take-over that verified before it, on
another rank, stays recorded on its node alone, as after an interrupted copy,
and the next Prepare reuses it; for a recipe with several required snapshots,
snapshots prepared before the failing one keep their copies. Nothing in the folder is deleted,
moved or written, and an adoption needs no budget. Without the flag plans are
unchanged, except that the blocker's `fix` names the flag. Other operations
refuse the flag as a usage error. Prepared-copy records keep their schema and
keys; an adopted copy is an ordinary prepared copy afterwards.

Cancelled Stack actions return the existing error envelope with a nonzero exit
status. `cancelled` confirms cleanup of the local command and tracked node workers;
`cleanup_incomplete` means worker exit could not be established. Neither result
authorizes stopping a model service. Internal lease/worker receipts do not alter
successful command results or snapshot, prepared-set and evidence schemas.
A `start` interrupted after it launched a service removes nothing: its
`cancelled` envelope leads with that service and holds a `start_interrupted`
record in `details`, described below.

`model info`, `model check` and `observe` accept `--verification-jobs N` (a
positive integer, default 3). Prepared-file verification runs at most N jobs
and at most one per physical node. `1` selects serial execution; `--full`
independently requests full hashes. Every required snapshot and rank must
verify before a prepared set is ready. See [inspection behavior](OPERATIONS.md#inspect-a-running-service)
and [file verification](OPERATIONS.md#verify-model-files).

### Controller jobs and request IDs

Every change accepts `--request-id ID`. Stack generates an ID when omitted.
Use 32 lowercase hexadecimal characters. The first eight encode the creation
time in Unix seconds. The remaining 24 are random. The controller rejects
IDs older than 90 days or more than five minutes ahead of its clock.
Keep the ID before submission to recover from a lost reply.

Within this window, the same ID and request select the original operation,
including after completion. Different inputs or permissions with that ID
cause a `usage_error` before action. An unknown outcome returns
`check_incomplete` and exit 3. Stack never repeats the change automatically.

`--detach` submits a [supported operation](OPERATIONS.md#controller-jobs).
Exit 0 confirms acceptance. The receipt identifies the job by request ID.
Submission preserves all approval flags and review checks.

`job list` and `job show ID` report controller records. `job follow ID --json`
waits for the operation's final envelope and returns its exit status.
Interrupting a follower leaves the job running. `job cancel ID` accepts a
separate request ID. Its receipt confirms the cancellation request.
Inspect the final result to establish cleanup.

Without `--detach`, the command keeps its foreground output and exit
behavior. A foreground interruption still cancels the owned command.
See [guarded serving](GUARDED_SERVING.md) for `--bind-client`.

### Acquisition recovery

Check `contract --json` for `result.acquisition_recovery.schema_version` equal to 1.
In `model files --json`, an identified incomplete acquisition adds `acquisition` to `result.nodes[].unidentified[]`.
It gives the 32-character lowercase hexadecimal `acquisition_id`, `model_id`, `snapshot_revision` and `phase`.
Use the same node's `node_id`. Never infer an ID from a directory name.

Check `result.acquisition_recovery.record_only_cleanup` in the contract before offering cleanup of a remaining record.
Only `true` advertises this feature. Older installations can omit it.
When `phase` is `discarding`, only `discard` is available. A remaining stage still uses the ordinary discard plan.
If the node confirms that the staging directory is absent, `acquisition` also carries
`cleanup_scope: "record_only"` and `stage_state: "absent"`.
The row keeps `kind: "incomplete"`. Its `path` identifies the expected staging directory.
Never use that path as a deletion target. A missing directory in any other phase cannot authorize cleanup.

Use `model acquire --recover ID --node NODE --plan --json` or replace `--recover` with `--discard-acquisition`.
The ordinary plan kind is `pulsar-acquisition-recovery-plan`.
Record removal uses `pulsar-acquisition-record-cleanup-plan`, advertised as `acquisition_recovery.record_only_plan_kind`.
This distinct kind lets earlier clients reject a preview they cannot describe correctly.
Check `action` (`recover` or `discard`), `acquisition_id`, `selected_node`, `model_id` and `snapshot_revision`.
The counts `verified_files`, `missing_files` and `invalid_files` add to `total_files`.
Resume reports `download_bytes` as `total_bytes` minus `verified_bytes`. Discard reports zero download bytes.
Check `available_bytes`, `reserve_bytes` and `blockers`.
The resume estimate `reclaimable_bytes` credits allocated storage in reviewed invalid files and temporary download data.
The node checks actual free space again after cleanup. An error or a nonempty blocker list prevents execution.

For record cleanup, check that the discard plan repeats both `cleanup_scope` and `stage_state` from the inventory.
The record supplies `total_files` and `total_bytes`. The count `missing_files` equals `total_files`.
The plan reports zero for `verified_files`, `invalid_files`, `verified_bytes`, `download_bytes` and `reclaimable_bytes`.
The node still reports available space and the reserve. Resume fails before any Hub request.
Clients that cannot verify the scope should skip this action.

Replace `--plan` with `--review-token TOKEN --yes` after review.
The 64-character hexadecimal `review_token` binds the action, cleanup scope and observed state.
A token for deleting staged files cannot authorize record cleanup. A cleanup token cannot authorize file deletion.
Before removing a remaining record, the node checks the record and directory absence again.
Resume returns `pulsar-acquisition-result` with `manifest` and `home`. Only resume accepts `--manifest-out FILE`.
Discard returns `pulsar-acquisition-discarded` with the acquisition, node, model and revision identifiers.
Record cleanup also returns `cleanup_scope: "record_only"` and `stage_state: "absent"`.
Ordinary recovery keeps the existing version 1 fields and result kinds.
After a lost receipt, [inspect the files again](OPERATIONS.md#recover-an-interrupted-download).

### Output forms

Each operation prints its result in one output form, which
`pulsar contract --json` lists in `operation_outputs`. An operation is named
after its command, with dots for the spaces: `models list` is `models.list`.

| Form | Operations | What the command prints |
| --- | --- | --- |
| `envelope` | Every operation not named in the rows below | Under `--json`, the envelope described next |
| `document` | `models.list`, `models.show`, `inventory`, `doctor`, `topology.show`, `topology.check`, `topology.detect`, `ssh-trust.check`, `configure.archive-root.show` | Under `--json`, the command's own JSON document |
| `text` | `logs` | Text for people; it has no `--json` |
| `stream` | `resources` | JSON lines: a header, then samples or error records |

For an operation whose form is `envelope`, stdout under `--json` is one
envelope with schema version 1, `ok`, and either `result` or `error` (`code`,
`message`, `details`). Human logging goes to stderr. Errors have nonzero exit
status. Do not parse human messages to make lifecycle decisions.

An operation whose form is `document` prints its own JSON document on stdout
under `--json`. Nothing wraps it in the envelope, so a failure has no
`error.code`. `kind` in `operation_outputs` is the `kind` that document
carries, or null for `inventory` and `topology.detect`, whose documents carry
none. `kind` is null for every other form too, also when an envelope's `result`
has a `kind` of its own, as `model files` has. What a failure prints differs
between these commands:

| Operation | Document `kind` | Exit status when it prints its document | Exit status when it prints an error on stderr and no document |
| --- | --- | --- | --- |
| `models.list`, `models.show` | `pulsar-model-catalog` | 0 | 2: the spec is not in the catalog, a catalog spec or a saved record cannot be read, or the command line is wrong |
| `inventory` | none | 0, also when another node did not answer; that node's entry in `nodes` has a `probe_status` other than `ok` | 1: Docker is unavailable on this node, the saved membership is missing or invalid, or the catalog holds an invalid spec. 2: an unknown argument |
| `doctor` | `pulsar-doctor` | 0, or 1 when `result` is `fail` | 2: an unknown argument |
| `topology.show` | `pulsar-topology-observation` | 0, or 1 when `status` is `missing` or `invalid` | 2: the command line is wrong |
| `topology.check` | `pulsar-topology-observation` | 0, or 1 when `status` is `blocked`, `missing` or `invalid` | 2: the command line is wrong |
| `topology.detect` | none | 0, or 1 when discovery found no usable cluster or is incomplete; `result` is `incomplete` when a confirmed node is missing, the fabric check failed or the saved SSH configuration cannot be used | 2: the command line is wrong |
| `ssh-trust.check` | `topology-ssh-trust-check` | 0, or 1 when `ok` is false | 1: the check cannot start, because the saved membership or its SSH configuration cannot be used, SSH trust is not enrolled, or an option is unknown. 2: the check itself stopped with an error, such as a file it cannot read |
| `configure.archive-root.show` | `pulsar-archive-root-configuration` | 0 | 2: the saved setting is not a literal value, or the command line is wrong |

Parse stdout as the document only when it is not empty; an error without a
document is on stderr. None of these commands reports a confirmed node that
did not answer with exit 3. It is reported in the document: `topology check`
(`status` `blocked`), `topology detect` (`result` `incomplete`) and
`ssh-trust check` (`ok` false) then exit 1, `doctor` exits 1 when a check's
`level` is `fail`, and `inventory` exits 0. `doctor`, `topology check` and
`ssh-trust check` also exit 1 with their document when they found a problem,
where a check whose form is `envelope`, such as `image check`, exits 0 with
its report as the result. So read the document's own `status`, `result`, `ok`
or `probe_status`: exit 1 alone does not tell a known "no" from a node that
could not be observed.

From 2026-12-10, each observed inventory node has a `containers` list covering every Docker container, including exited containers.
Each entry reports `id`, `name`, `image`, `status`, `managed` (verified Stack ownership), and `service` (included in the service inventory).
Authorized MCP inventory readers receive the same document as CLI readers.
An unrelated container with no usable Docker state reports `unknown`.
An empty list means Docker found none. A null list means the reading was unavailable or incomplete.
Older saved inventory documents can omit the field. Human output counts containers outside the service inventory, and `--verbose` lists them with 12-character IDs. JSON retains full IDs.
Only the existing service workflow can authorize a stop.

For service inventory, Docker must report a Boolean running state for each
relevant container. An incomplete local container inventory exits 1.
An incomplete remote inventory sets that node's `probe_status` to `docker-error`
and prevents the inventory from authorizing a stop.

When Docker cannot list processes for a running container, its rank reports
`gpu_memory.status` as `unavailable`. Confirmed GPU process matches remain valid.
The optional `unknown_gpu_processes` list holds observed processes with unverified
ownership on that node. Only confirmed unmatched processes appear in
`unmanaged_gpu_processes`. A failed process lookup alone does not change
`safe_to_stop`.

### MCP tool results

The [local MCP server](OPERATIONS.md#use-pulsar-from-an-agent) wraps the
public CLI; it does not change CLI output forms or exit statuses. It exposes
38 operations as inspection tools plus four server tools. The experimental
`spec.preview`, `spec.plan` and `flare.check` operations are CLI-only. The server also excludes
`evidence.measurement` and `evidence.evaluate` (write output files), `selftest`
(a developer check), `resources` (a stream), `stop`, and `guarded.run`,
`guarded.stop`, and `guarded.reconcile` (change service or locator state).
The four `job` operations are CLI-only. MCP command handles remain local
to their session.
The server speaks the MCP stdio handshake for protocol revisions 2025-11-25
and 2025-06-18. It exposes no resources, prompts, or network listener.

An operation result is one object, returned as `structuredContent` and as
the same JSON in an MCP text block. Command handles use the same object
when waiting for or collecting the result of an operation.

| Field | Meaning |
| --- | --- |
| `operation` | The CLI contract operation that ran. |
| `state` | `finished`, `running`, or `cancelled`. A cancelled MCP request gets no reply. Explicit command polling or cancellation can return `cancelled`. |
| `exit_status` | The command's exit status, or null while running. |
| `output_form` | `envelope`, `document`, or `text`, from the CLI contract. |
| `output` | The parsed CLI JSON unchanged, or null when it was not JSON, was saved to a file, or is not yet available. |
| `text` | CLI text, including non-JSON output when JSON was expected, or null if absent or saved to a file. |
| `diagnostics` | Up to the final 4,000 bytes of standard error, or null while running. |
| `saved_to`, `bytes`, `outline` | The private output file path, the original byte count, and a structural outline when output is too large to include, or null. |
| `command_id` | A handle for a running command, otherwise null. |

A nonzero exit status, or missing or invalid JSON when JSON was expected,
sets MCP `isError`. A nonzero status can still carry a valid report.
Interpret an envelope by `ok` and `error.code`, and a document by its own
status fields, as described in [Output forms](#output-forms). A tool call
refused before it starts returns an error text block, not a command result.

When standard output exceeds 32 KiB, the server saves the complete output
and leaves `output` and `text` null. The outline lists the top-level keys
and lengths of lists, without including their entries. For an envelope it
also outlines `result` one level down. A top-level list shows its length,
a scalar its type, and plain text its line count. The file is readable only
by the local account and is normally removed when the server exits. It is not
an MCP resource. Keep the session open to read it.

### Cluster readiness and membership

`doctor --json` keeps `kind: "pulsar-doctor"` and schema version 1. Each check
has `level` (`ok`, `warn` or `fail`), `id` and `message`, which is for people.
The prerequisite checks run on this node with the ids `python`, `flock`,
`rsync`, `hf_cli` and `hf_login`, and on every other confirmed node as
`rank_N_<id>`, such as `rank_2_hf_login`. `python`, `flock` and `rsync`
fail when they are missing. `hf_cli` and `hf_login` are never `fail`: `hf`
matters only on a node that receives a download, so a missing, unusable or
too old `hf`, a missing or rejected login, and a Hub that could not be reached
are each `warn`, and do not make doctor's `result` `fail`. A node that did
not answer the prerequisite check has one `warn` row, `prerequisites` or
`rank_N_prerequisites`, instead. No message carries a token or an account name.
These facts never change what makes a machine a member.

`topology detect --json` adds `changes_noticed`, the body of the saved changes
record below without its `schema_version`, `kind` and `observed_at`, whenever
valid saved membership exists. Each `rejected` entry adds `node_id`, and each
`saved_membership.missing` entry adds `answered` (true when that member's
identity answered but was rejected) and, when it answered, `reasons`.

Saved membership, and the `topology` of `topology detect --json` and
`topology show --json`, names the cluster's shape in `validation.class`:
`roce-full-mesh`, every pair of nodes cabled, or `roce-ring`, four or more
nodes in one closed loop, each cabled to exactly two neighbours. `links` lists
cabled pairs only, the lower rank first and as side `a` of each entry's
`rails`: every pair for a full mesh, and for a ring of N nodes exactly N
entries, `[i, i+1]` for consecutive ranks and `[0, N-1]` for the cable that
closes the loop. Consumers must not assume that every pair of ranks is present
in `links`. A ring has `validation.full_mesh` false, and `min_rails_per_pair`
is the smallest link count over the listed pairs. Field names and the schema
version are unchanged. A Stack without ring support refuses a ring's saved
membership as invalid, because its `links` do not cover every pair.

Whenever discovery found something other than a full mesh, `topology detect
--json` adds `cabling`: every pair of qualified machines that answered and share
at least one RoCE link, as two `node_id`s each, so a ring's changes and the
machines a fallback left out can be explained. Left-out machines keep their
stable `reasons` strings; people read them in plain words.

`topology check --json` adds `fabric_failures` when the fabric check failed:
one entry per saved link that did not answer, with `from` and `to` (the
hostnames of the pinging and the pinged node), `ranks`, `address`, `network`
and `interface`, the pinging node's own interface on that link.

The saved changes record (`.pulsar/cluster-changes.json`, or
`PULSAR_CLUSTER_CHANGES_FILE`) is private local state with
`kind: "pulsar-cluster-changes"` and schema version 1: `observed_at`, stamped
when saved; `topology_id` of the saved membership it was compared with;
`result` (`unchanged`, `changed` or `not-checked`); `issues`, why discovery
could not compare; `found` (`hostname`, `node_id`, `ssh_host`,
`possible_reinstall`); `missing` (`hostname`, `node_id`, `position`,
`answered`, optional `reasons`); `changed` (`hostname`, `node_id`, and
`changes` with `control`, `links` or `position`, each `old` and `new`); and
`untrusted` (`address`, `possible_reinstall`). When discovery produced a
cluster, the record also has `order` (`hostname`, `node_id`), the order a save
keeps, which follows a ring's cables; `shape` (`old` and `new`
`validation.class`) when the shape differs from saved; and `cables` (`gone`
and `new`, hostname pairs) when a ring is saved or found and the cables between
machines that answered differ. A successful `ssh-trust enroll`
rewrites only an `unchanged` record that names the membership from before
enrollment, to the new `topology_id`, keeping `observed_at`.

`topology configure --plan` runs the membership and service checks and reports
storage impact without saving observations, membership, or SSH trust. It exits
with status 1 on a blocker. It refuses `--yes` and `--accept-new-host-keys`.
Combine it with `--remove-missing` to preview retirement of a missing node.

`topology configure --remove-missing` saves membership without confirmed nodes
that did not answer discovery. It refuses with exit 1 when a missing member
answered, when a node left out answers again with its own machine ID, and when
a node that answers runs a Pulsar service.

`topology forget [--plan] [--yes] [--json]` removes the saved membership, the
generated SSH configuration and the saved observations of the cluster after a
private backup copy. It exits 0 when it planned (whatever the plan found),
forgot, or found nothing to forget; 1 when a Pulsar service runs on a node
that answered, or a file changed since its plan; and 2 for a usage mistake or
when it would have to ask off a terminal without `--yes`. Its JSON is
`kind: "pulsar-topology-forget"`, schema version 1: `result` (`planned`,
`nothing` or `forgotten`), `membership` (`saved`, `invalid` or `missing`),
`nodes`, `services` (`hostname` and `state`: `running`, `none` or
`not-observed`), `checked_only_here`, `remove` (`name`, `label`, `path`,
`present`, `sha256`), `keep`, `overlay` (`path`, `present`, and `names`, the
nodes it names for placement, or null when it could not be read) and
`backup_root`; a forgotten result adds `backup` and `removed`.

Change note, 2026-11-09: doctor gained the prerequisite check ids above;
`topology detect --json` gained `changes_noticed`, `rejected[].node_id` and
`saved_membership.missing[].answered` and `reasons`; new `topology configure
--remove-missing` and `topology forget`; new saved changes record. Nothing was
removed or renamed.

Change note, 2026-11-10: saved membership gained the `validation.class` value
`roce-ring`, whose `links` list only its cables; `topology check --json`
gained `fabric_failures`; `topology detect --json` gained `cabling`; the saved
changes record gained `order`, `shape` and `cables`. Nothing was removed or
renamed.

Change note, 2026-11-10: start's launch check judges the recipe's chosen nodes
rather than the cluster's shape: every pair of them must share at least the
links the recipe needs. On a ring a `fabric_incomplete` record for two chosen
nodes that share no link has a null `fix` and a `note`. No code, field or
value was added, removed or renamed.

Change note, 2026-11-10: a copy between two nodes that share no cable passes
through the nodes between them. A preparation plan's `copy` action, and a
home-move, restore or archive plan, then carries `passes_through`: one record
per leg with a node in between, with `copies` (`to` or `from` the node, as
seen from this machine), the far end's `node_id` and the `through` node_ids in
order. A copy with no node in between has no such field. A route that cannot
be made or proven adds a `copy-route` blocker that names the hop and makes the
plan not eligible; a move, restore or archive plan then also carries
`eligible` false, `blockers` and `blocker_details`, which it had no reason to
carry before, and `--yes` exits 1 before it copies anything. `transfer_route`
keeps its values. Nothing was removed or renamed.

Each entry of `models list --json` and `models show SPEC --json` includes
`serving_requirements`. The integration contract advertises
`catalog.serving_requirements_schema_version`. Version 1 describes the
verified spec before site settings or machine checks. It leaves catalog
schema 1, existing fields, spec IDs and launch plans unchanged.

- `engine` identifies `vllm`, `flare` or a `historical` entry. The two Start
  support fields repeat the entry's support and reason. They do not establish
  readiness or grant permission to publish a spec.
- `placement` gives the node count, cabling (`single`, `loop` or `mesh`),
  rails per link and whether the full saved order is required. Flare requires
  four verified machines in saved order, with two rails per link. A vLLM
  loop follows the recipe's container environment.
- `authentication` is `site_configured` for vLLM, `required_rank_zero` for
  Flare and `unknown` for historical specs. Flare's `snapshot_access` gives
  the numeric user ID, file and directory permissions and the separate
  Prepare option. The field is null for other entries.
- `defaults` records declared values or an unknown status with its reason.
  vLLM argument values retain their original spelling and units. Context
  and batch limits count tokens. An explicit vLLM cache size applies per GPU.
  Flare's cache limit names a mode or a shared token count. Its concurrency cannot exceed the signed
  limit. A spec without recorded context or parser information gives no
  assurance about those settings.
- `mutable_controls` lists supported [one-launch settings](#one-launch-settings).
  Flare lists the API port, concurrency and shared cache controls here.
  `constraints` lists limits, site settings, checks and unsupported actions. The object
  contains no site paths, machine identities, credentials or live observations.

Change note, 2026-11-10: each entry of `models list --json` and `models show
--json` gained `container_env`, the recipe's frozen container environment as
its spec holds it, beside the existing `engine_args`. A multi-node recipe whose
`container_env` holds exactly one `NCCL_ALGO` entry whose whole value is `Ring`
passes data around a closed loop of its nodes; Start then needs each of its
nodes cabled to the next and the last to the first instead of every pair, and
records a broken loop as the existing `fabric_incomplete` blocker. No spec,
spec_id, launch plan, label or record changed, and nothing was removed or
renamed.

The saved changes record may carry two optional fields, each written by the
menu and carried forward by every later save for the same `topology_id`; a
save for another `topology_id` drops both. `kept` (`kept_at`, `signature`,
`missing`, the `node_id`s kept) records that members that did not answer are
only down; it is dropped as soon as a discovery's `found`, `missing` or
`changed` differ from what was kept. `check` (`checked_at`, `links` and
`identities`, each `verified`, `failed` or `not-checked`, and `nodes`, each
with `hostname`, `node_id`, `answered` true, false or null, and `failures` and
`warnings` as text for people) records the results of the last
**Check cluster health** report.

Change note, 2026-11-09: the saved changes record gained the optional `kept`
and `check` fields. Nothing was removed or renamed.

### Error codes and exit statuses

Branch on `ok` and `error.code`. Treat an unknown code as a failure: new, more
specific codes may be added within CLI contract 1. `pulsar contract --json`
publishes this table as `error_codes` and `exit_statuses`.

| `error.code` | Exit | Meaning |
| --- | --- | --- |
| `usage_error` | 2 | The command line is invalid: an unknown command or missing or bad arguments. |
| `file_error` | 2 | A file or directory named by the caller could not be read or written. |
| `invalid_spec` | 2 | Spec or document content failed validation. |
| `unsupported_spec_version` | 2 | The document's schema version is not supported. |
| `prerequisite_failed` | 1 | A Stack action was refused or failed; message and details hold its diagnostics. |
| `archive_record_failed` | 1 | Archive files were verified, but saving the archive record could not be confirmed; verify the archive before retrying. |
| `service_absent` | 1 | Status observed every node and found no service for the spec. |
| `privacy_check_failed` | 1 | A publication privacy check ran and found problems; details name the rules. |
| `service_state_unknown` | 3 | Status could not observe every node, so whether a service exists is not established; details name the nodes. |
| `check_incomplete` | 3 | A check could not run or finish, so what it checks is not established; the message says why. |
| `invalid_stack_output` | 3 | A Stack script produced output that is not JSON. This is a Stack defect. |
| `cancelled` | 128+signal | Interrupted; cleanup of the command and its node workers was confirmed. |
| `cleanup_incomplete` | 128+signal | Interrupted; worker exit could not be confirmed. |

Each exit status has one meaning, with or without `--json`:

| Exit | Meaning |
| --- | --- |
| 0 | Success. Under --json a check that ran returns its report as the result, whatever it found. |
| 1 | The answer is no: the action was refused or failed, a check found a problem, or nothing was found. |
| 2 | The request was rejected before any action: a usage, file or document error. |
| 3 | The outcome is not established: a node could not be observed, a check could not run, or Stack found its own defect. |
| 128+signal | Interrupted by the signal; see cancelled and cleanup_incomplete. |

An operation whose output form is `document` prints no envelope and no
`error.code`. [Output forms](#output-forms) lists the exit statuses of each
such command; none of them reports a confirmed node that did not answer with
exit 3.

Without `--json`, `start`, `stop`, `status` and `model` run their operator
scripts directly; they exit with the same statuses.

Under `--json`, these four commands require the complete 64-character spec ID.
A shortened or invalid ID is a `usage_error`, reported before any lock is taken
or node is contacted; its message names the matching catalog spec IDs.

1 is a known "no"; 3 means Stack could not tell. `status` that found no service
exits 1, so starting one is safe; `status` that could not observe a node exits
3, and starting one is not. Under `--json`, an envelope with `ok` true always
exits 0, so `image check --json` and `model check --json` return their report
as the result whatever they found (`result.state`, `result.observation`).
Without `--json`, `model check` exits 1 for missing or changed files and 3 when
it could not observe them; `image check` exits 1 for any state other than `ok`.
Its report's `state` is `ok`, `missing-on-head`, `missing-on-rank`,
`missing-both`, `rank-unreachable`, `rank-docker-error` or `need-topology`, and
each entry of `ranks` has a `state` of `ok`, `missing`, `other-name`,
`unreachable`, `docker-error` or `need-topology`. `other-name` means the node
holds the pinned content, found by its digest, under another repository name
given in `present_as`, but not the pinned reference; it counts as missing, so
the overall state and start's `image_missing` blocker are unchanged.
When either check cannot run at all, such as for an unreadable spec or a busy
model library, it exits 3: without `--json`, and under `--json` as
`check_incomplete`. `observe` that cannot reach a rank's node over SSH is
`check_incomplete` too; a verification that ran and failed is
`prerequisite_failed`.

`--help` prints help and exits 0, with or without `--json`; `image --help --json`
and `guarded --help --json` keep their usage dictionary.

`privacy_check_failed` comes from `privacy check`, `privacy commits` and the
privacy check in `contribution verify`. Each `details` entry has `field`
`privacy`, the `rule`, and where it matched: `path` and `location` for files,
`commit` for commit metadata. It does not repeat the matched text, which the
report on stderr shows; a finding in a file name has `location` `path` and a
null `path`. A `--range` that names no commits is a `usage_error`.

`archive_record_failed` comes from `model archive create --json` when archive
files passed verification (after copying or when verifying an existing archive)
but saving the controller's archive record could not be confirmed. Both plain
and `--json` modes exit 1. Its `details` entry has `field` `archive_record`,
`snapshot_manifest_id`, `snapshot` (the declared snapshot name, or null when
none applies), `archive_verified` true, `record_state` `unconfirmed` (a failure
during directory synchronization can still leave a readable record, and an
earlier record can remain), `verify_command` (a read-only
`./pulsar model archive verify` command for that exact selection, without
`--yes`), and `message`. The underlying storage error stays on stderr. Other
archive creation failures, including a lost reply after publication, remain
`prerequisite_failed` (exit 1); callers must still verify before assuming no
archive exists.

Change note, 2026-12-22: `model archive create` now exits 1 (instead of 2)
without `--json` when saving the archive record cannot be confirmed after a
verified copy or verified existing archive, matching exit 2's meaning of
rejection before any action. Under `--json`, the same failure reports the new
`archive_record_failed` code (exit 1) with structured `details` instead of
generic `prerequisite_failed`, within CLI contract 1. Nothing was removed or
renamed.

Change note, 2026-10-12: exit statuses mean the same with or without `--json`.
`prerequisite_failed` and `service_absent` exit 1 instead of 3. Without
`--json`, `status` that cannot tell whether a service exists and `model check`
that cannot observe its files exit 3 (instead of 1 and 255), and a refusal
from `observe`, `selftest` or another command run through the public CLI exits
1 instead of 3. New `privacy_check_failed` replaces `invalid_spec` for privacy
findings. `guarded stop` refusals (the run already finished, or its controller
exited) are `prerequisite_failed`, not `invalid_spec`; a malformed run record
stays `invalid_spec`. `privacy check --staged` and `privacy commits` without a
Git checkout, and an `--entrypoint-json` that is not JSON, are `usage_error`; a
privacy root that is not a regular directory, or that holds a symlink, is
`file_error`. `image check --json` and
`model check --json` return a report that found a problem as their result
instead of `prerequisite_failed` with the report as text; a check that cannot
run is the new `check_incomplete` (exit 3). A `model` operation without a spec,
or with `--snapshot` where it does not apply or missing where a schema-3 recipe
needs it, is a `usage_error` instead of `prerequisite_failed`. For vLLM, `image stage SPEC` without
`--yes` or `--plan` refuses with exit 1 after checking the nodes and names them.
Flare requires an explicit preview or apply operation. Usage mistakes are `usage_error`. `--help` never fails. A `resources`
stream whose sampler ended names its rank and exits 1 instead of 3. New start
blocker `start_interrupted`.

Change note, 2026-10-11: a shortened spec ID under `--json` is a `usage_error`
for `start`, `stop`, `status` and `model`. Before, `status` could probe every
node and report `service_absent`, and `start` reported `prerequisite_failed`
after taking its lock.

Change note, 2026-10-12: `start --yes` is deprecated and listed in
`deprecated_flags`. Start asks no confirmation, and the flag has granted
nothing since `--pull-image` and `--replace` took over its permissions; it
warns on stderr and is removed in CLI contract 2.
`stop SPEC --yes` is a `usage_error` that says stop of one spec asks no
confirmation. `stop --all` without `--yes` warns that CLI contract 2 requires it.

Change note, 2026-09-29: `invalid_stack_output` exits 3 instead of 2. Without
`--json`, refusals (a serving guard, a historical spec, another platform) exit
1 instead of 2, so 2 always means nothing was attempted. More command-line
mistakes report `usage_error`: `stop` without a spec, retired or conflicting
flags, a bad `--backend`, an option without its value, `model` without an
operation, and an unknown command under `--json`. `stop --retain-weights` and
`observe --spec-file` warn and are listed in the new `deprecated_flags`.

### The contract document

`pulsar contract --json` describes this Stack's integration surface. Check it
before relying on a command or format.

| Field | Meaning |
| --- | --- |
| `schema_version`, `kind` | This document's format, schema 2, and `pulsar-stack-integration-contract`. Added fields keep schema version 2; removing or changing a field needs a new one. |
| `acquisition_recovery` | Optional [acquisition recovery](#acquisition-recovery) version, actions, record cleanup support, plan kind and result kinds. |
| `cli_contract_versions` | The CLI contracts this Stack serves: `[1]`. CLI contract 2 is reserved for breaking envelope or command changes, including removing `deprecated_commands`; it would be announced as `[1, 2]` for a transition period. |
| `draft_schema_versions`, `spec_schema_versions`, `historical_spec_schema_versions` | Draft and spec schemas this Stack reads. Historical specs are readable but cannot start. |
| `engine_previews` | Experimental operations by engine. Flare lists its version, draft, preview, plan, node report and live check formats. `image_stage` identifies the [Flare staging selector](#stage-a-flare-image). Preview documents cannot launch. |
| `serving_engines` | Engine-specific spec versions and [Flare prototype](#flare-serving-prototype) capabilities, placement and limits. `flare.snapshot_access` gives the [preparation option and permissions](#prepare-flare-snapshot-access). vLLM remains the default. |
| `observation_schema_versions`, `measurement_schema_versions`, `run_record_schema_versions`, `memory_estimate_schema_versions`, `serving_guard_schema_versions` | The document schemas this Stack reads and writes. |
| `operations` | Public operations callers may use. Only completed, tested operations are listed. |
| `operation_access` | Maximum authority of each operation, keyed by `operations`. Values are `read` and `change`. Valid `--plan` and `--dry-run` previews use read access. |
| `operation_outputs` | How each operation prints its result, keyed by the names in `operations`. `form` is `envelope`, `document`, `text` or `stream`, as [output forms](#output-forms) describes. `kind` is the `kind` of the JSON document that an operation of the form `document` prints, or null when that document carries none; it is null for the other forms. |
| `baseline_policies`, `baseline_policy_digest` | Supported baseline suites and their fixed policy digests. The legacy field names baseline-v1's digest. |
| `catalog` | The maintainer decides membership (`authority`). Admission version 1 (`admission_schema_version`) adds `engine-policy` to `required_checks`. State, review, evidence and launch compatibility remain independent. |
| `serving_engines.<name>.catalog_supported` | Whether the engine supports catalog publication. Both vLLM and Flare report true. Each recipe must also pass the engine policy. |
| `serving_engines.flare.launch_settings` | [Launch controls](#preview-flare-launch-settings), cache units, review option and changed plan schema. |
| `diagnostics` | Optional assessments; they never change catalog membership. |
| `error_codes`, `exit_statuses` | The tables above. An `exit_status` is an integer, or the string `128+signal`. |
| `start_blocker_codes` | The codes `start --json` reports in `error.details`, described below. |
| `start_check_ids` | The `id` of each check `start --json` reports in `checks`, in the order start runs them, described below. |
| `deprecated_commands` | Aliases that still work, warn on stderr and are removed in CLI contract 2, each with its `replacement`. |
| `deprecated_flags` | Flags that still parse, warn on stderr and change nothing; each `note` says what to do instead. They are removed in CLI contract 2. |

Change note, 2026-11-17: `operations` gained twelve entries, after the earlier
ones: `models.list`, `models.show`, `model.check`, `model.budget`,
`model.files`, `inventory`, `doctor`, `topology.show`, `topology.check`,
`topology.detect`, `ssh-trust.check` and `configure.archive-root.show`. The
contract gained one field, `operation_outputs`. Nothing was removed or renamed,
the contract keeps schema version 2, and no command's output or exit status
changed.

When `start --json` fails, the error is `prerequisite_failed` and `details`
holds one record per start blocker: `field` is `blocker`, plus `blocker` (a
code from `start_blocker_codes` in the contract), `stage`, `node` (hostname) and
`node_id` (stable), `rank`, `message`, `fix`, `note`, `service_id` and
`cleanup`. Fields that do not apply are null.

- `stage` is `check` when start refused before launching anything, and
  `launch` when a launch was attempted after the checks passed:
  `container_start_failed`, `start_incomplete`, `health_probe_failed`,
  `smoke_test_failed`, `flare_readiness_failed`, `health_timeout`, `container_exited` and
  `service_stopped`. `service_id` names that service. `health_probe_failed`
  means the health wait itself failed. `flare_readiness_failed` means Flare answered the health probe
  but failed rank verification, authentication, model metadata or the test completion.
  `start_incomplete` means Start exited
  unexpectedly with no other blocker recorded, after its launcher returned and
  before the test completion was confirmed.
- `fix` is one command that can be run as written, or null when no command
  resolves the blocker (`guard_unsupported`, `historical_spec`, launch
  records whose containers were confirmed removed, and `fabric_incomplete`
  when two of the chosen nodes share no link on a ring, whose `note` says
  what placement could start instead, if any). When removing a failed
  launch's containers cannot be confirmed on every node, `fix` is
  `./pulsar stop` and `note` names those nodes. `note` carries any
  explanation. Suggested start commands repeat the flags start was given, such
  as `--dry-run` or `--pull-image`, and add only the flag the fix is about.

- `port_in_use` includes the integer `port` that failed the check. Earlier clients may omit this field.
  Flare Restart requires this evidence before deferring an occupied port check.

- `cleanup` is set on a failed multi-node launch's record: `removed` when every
  rank's container was observed absent afterwards, and `unconfirmed` when one
  may remain (`fix` is then `./pulsar stop`). It is null otherwise, including
  for a one-node launch failure, whose service is left as it was.

Start runs every independent check before it reports, so one refusal can list
several blockers. Branch on `blocker`, `stage` and `cleanup`; `message`, `fix`
and `note` are for people.

`start --json` also reports what it checked as `checks`: in `result` when it
succeeds (including `--dry-run`), and in `error`, beside `details`, whenever it
fails or is interrupted, with the same error code as before. `details` keeps
only blocker records. Each check has `id`, `outcome`,
`node` (hostname, or null when the check covers every serving node) and
`message`, which is for people. `id` is `spec-review`, `recipe`, `topology`,
`fabric`, `image`, `service`, `model-files`, `memory`, `port`, `preflight` or
`plan`; `fabric` and `preflight` apply only to multi-node specs. `outcome` is
`pass`, `fail`, `info` (shown but not blocking, such as a skipped check, a
memory warning accepted for a dry run, or a missing image `--pull-image` will
stage) or `not_run` (an earlier blocker ended the checks before it). A check
can appear once per node, such as `port`. Checks are listed in the order they
ran, then the ones not run. A start refused before the checks began has an
empty list.

When `start --json` is interrupted after it launched a service, the error is
`cancelled` (or `cleanup_incomplete`) and `details` holds one
`start_interrupted` record with `stage` `launch`: its `service_id`, the node
and, during a multi-node launch, the rank being started. Start removes nothing
on an interrupt. `fix` is the status command, and `note` names the stop command
that removes the service; with `--replace` it also says the previous service
was removed, or may have been. Interrupted before launch, `details` has no
record and nothing was started.

Change note, 2026-10-29: `start --json` gained `checks`, in `result` and in
`error` beside `details`; nothing else changed.

Change note, 2026-12-10: new code `start_incomplete`, a launch-stage blocker:
Start exited unexpectedly after launch and recorded no other blocker. It
covers a one-node service while it loads or runs its test completion, and a
multi-node service after its launcher returns healthy and before the test
completion is confirmed. Its message names the last confirmed phase and the
exit status, and `fix` is the ownership-checked stop command.

Change note, 2026-12-11: a failed health worker now produces a launch-stage
`health_probe_failed` blocker. Previously the launcher could exit without a blocker record.
Its message includes the probe exit status. A one-node launch leaves the service
in place and suggests `status`. A multi-node launch reports its cleanup result.

Change note, 2026-09-29: blocker records gained `stage`, `node_id`, `note` and
`service_id`; `fix` became a runnable command or null (it was prose for
`guard_unsupported` and `historical_spec`); new codes `fabric_incomplete`,
`image_check_failed`, `model_files_check_failed`, `port_in_use`,
`container_start_failed`, `smoke_test_failed`, `health_timeout`,
`container_exited` and `service_stopped`.

Change note, 2026-11-11: `start --placement-nodes` naming nodes that are not
cabled as the recipe needs is reported as a start check: `error.checks` lists
the checks run so far with `fabric` failed, and `error.details` holds the
existing `fabric_incomplete` blocker with a null `fix` and a `note`, as on the
default order. `error.code` stays `prerequisite_failed`; before, `checks` was
empty and `message` carried the launch check's own line. Nothing was removed or
renamed.

Change note, 2026-11-11: a `container-reference` blocker detail's `container`
gained `earlier_cluster`, true when the container's labels name an earlier saved
cluster; it is absent otherwise. Its `fix` then names the Docker removal. Nothing
was removed or renamed.

Change note, 2026-11-10: an ordinary `start --placement-nodes` accepts any
saved members cabled as the recipe needs, on a full mesh as on a ring, and
for any number of nodes; it no longer refuses a placement only because it is
off the first-N order. This widens what start accepts; no field, code or
output shape changed.

Change note, 2026-10-18: blocker records gained `cleanup`, an additive field.
Earlier records lack it, which reads as null.

Change note, 2026-11-12: new code `port_check_failed`, a check-stage blocker
(also from the launcher's recheck): the port probe could not run on the node,
for example because SSH failed, so whether the port is free is not known.
Before, such a node was reported as `port_in_use`. Its `fix` is `./pulsar
topology check`. The port probe also binds as the service does, with
`SO_REUSEADDR`, so a port held only by connections that are closing after a
stop is no longer `port_in_use`; a live listener still is. Nothing was removed
or renamed.

Change note, 2026-11-15: `model acquire --plan --json` results gained `action`
(`download` or `reuse`) and `archive_search`. With `--model-id` and
`--model-commit` and no spec, `archive_search` is the `pulsar-archive-search`
document (`state` is `searched`, `unreadable` or `not-configured`; `archives`
lists what matched; `unread` counts archives whose manifest could not be read,
and with no match they make the state `unreadable`), and a plan with `action` `reuse` carries the `home` it
reuses; with a spec, `archive_search` is null. Without a spec, `--plan` and
`--yes` are now refused with `prerequisite_failed` when an archive holds the
model commit or when its home is on another node than the one named, and a
`--manifest-out` file that exists is refused before any download instead of
after it. Nothing was removed or renamed, and `model acquire SPEC` is unchanged.

Change note, 2026-11-11: new code `start_in_progress`, a check-stage blocker:
another multi-node start of the same service (spec, saved cluster and nodes in
role order) is still running, so this one was refused before it checked
containers or saved a record. Its `fix` is `./pulsar status SPEC`; its `note`
says to wait for that start or interrupt it. Nothing was removed or renamed.

Change note, 2026-11-10: new code `service_recorded_elsewhere`, a check-stage
blocker: an active service record of the same multi-node spec names other
nodes, another order or an earlier saved cluster. Its `fix` is `./pulsar stop
SPEC`, which also clears a record whose containers are gone. A `fix` or `note`
that names stop or status carries `--node` for a one-node service and no
placement for a multi-node one; a suggested start keeps `--placement-nodes`.

`stop --json` returns `completed`, the `spec_id` and `stopped`: `true` when an
owned service was stopped, `false` when none was running. For `stop --all`,
`stopped` is `null` because the result is not established per spec.
`stop --all` stops every Stack-managed service on all confirmed nodes, and
`--yes` approves it. Without `--yes` it warns on stderr and still runs; CLI
contract 2 requires `--yes`. `stop SPEC` asks no confirmation, and `--yes`
with it is a `usage_error`.
`stop SPEC` also stops a guarded trial whose controller has exited, on its recorded
rank-to-node bindings (see [guarded serving](GUARDED_SERVING.md#recover-an-exited-trial));
`stopped` is `true` when it removed the trial.

`status --json SPEC` reports what status established about the spec's service.
`ok` is true whenever a service exists, whatever its state:

- When every rank matches its launch record, the result is the serving
  observation (`kind` `pulsar-serving-observation`) with `state` `running`,
  `verified` `true` and `reason` null.
- Otherwise it is `kind` `pulsar-service-status`, built from the service
  inventory: `state` is the inventory's service state (`running`; `stale` when
  its containers exist but none is running; `partial`; `degraded`), `verified`
  is `false`, `reason` says why the complete observation was unavailable,
  `api_url` is rank 0's API at the port its container runs with, or null when
  that is not observed, and `services` holds the inventory rows.
- For vLLM, `healthy` reports one `GET /health` with a 3-second timeout.
  It is `true` or `false` for a running service with a known API, otherwise null.
  [Flare](#check-start-and-recover) also checks authentication and model metadata. Its inventory fallback returns null for `api_url` and `healthy`.

When no service exists and every node was observed, the error is
`service_absent`; when a node could not be observed, it is
`service_state_unknown`. Each of its `details` entries names such a node in
`node` and `node_id`, which are null when the inventory could not tell which
node it was. A missing spec ID is a `usage_error`, reported before any node is
contacted. `/health` is probed directly, never through an environment proxy or
a redirect, and the API key is sent only to a verified or Stack-owned service.
A verified result must name the requested spec and carry its ranks; anything
else is `invalid_stack_output`.

Change note, 2026-09-29: status results gained `state`, `verified`, `healthy`
and `reason`; `service_absent` and `service_state_unknown` replace
`prerequisite_failed` when status finds no service or cannot tell.

Change note, 2026-09-26: `usage_error`, `file_error` and `invalid_stack_output`
were split out of `invalid_spec`, which previously covered every input failure.
Exit statuses did not change.

Resource streams have a versioned header, then rank samples or explicit error
records. Samplers run until the stream is stopped; a stream stopped by a signal
exits 128+signal. When a rank's sampler ends on its own, the stream stops the
other samplers, writes a `sampler_ended` error record naming that `rank` as its
last record, names its node on stderr and exits 1. Unavailable workload measurements are null, never zero. Stopping a
stream terminates only diagnostic processes, not model services. Resource
sampling does not acquire, prepare, launch, or enroll nodes.

Docker's inspect configuration and OCI process configuration are distinct.
The environment comparison reads `Config.Env`; Docker-generated `HOSTNAME` and
GPU environment additions are applied to the OCI process environment. Do not
ignore arbitrary extra `Config.Env` values to accommodate those additions.
Docker also expands a device-directory mapping into its child device nodes.
See Moby's [environment construction](https://github.com/moby/moby/blob/master/daemon/container/container.go),
[GPU process configuration](https://github.com/moby/moby/blob/master/daemon/devices_nvidia_linux.go),
and [device-directory expansion](https://github.com/moby/moby/blob/master/daemon/pkg/oci/devices_linux.go).

## Measurements and history

Run schema 3 for spec schema 2 binds the effective spec ID, fixed policy digest,
dataset and policy input hashes, measurement hashes, ordered producers, and
before/after rank configuration and boot witnesses. Run schema 4 for spec schema 3 also
requires complete named snapshot coverage on every rank. Commits identify
measurement producers and observers, not recipes. Missing Stack commit metadata
is reported as a provenance limitation rather than a new runtime gate.

Baseline-v2 grades five criteria: snapshot identity, serving smoke, GSM8K,
one-hour soak, and performance completeness. Their thresholds and measurement
parameters are unchanged from baseline-v1. Greedy repeatability is retained as
a diagnostic, including text differences, logprob differences, and source
capture hashes. Differences never affect the grade. Missing or unusable
captures prevent a complete passing campaign; malformed evidence is rejected.
All six measurement documents remain hash-bound to the run, and unchanged
before/after rank and snapshot coverage is still required.

`contract` advertises `baseline_policies`, a map from supported suite names to
fixed policy digests. The legacy `baseline_policy_digest` field continues to
identify baseline-v1. Policy document schema 1 supports either suite; spec and
run schemas are unchanged. Baseline-v1 evaluation remains schema 1 with its
original six outcomes. Baseline-v2 evaluation uses schema 2 and adds `suite`
and `diagnostics`; `diagnostics.compare-captures` contains the validated compact
measurement, or null when missing, without a pass/fail outcome.

Evidence is stored separately at `results/<suite>/<spec_id>/<run_id>/`, where
`suite` is `baseline-v1` or `baseline-v2` and must match the saved `policy.json`.
Only the exact fixed policy digest for that suite is supported.
A later run does not replace an earlier one. Catalog metadata edits do not
invalidate runs for the unchanged recipe. Optional timestamped archive
observations can be attached to summaries; export does not verify archives
implicitly or manufacture an observation time.

Historical schema-1 specs and schema-2 runs retain their original IDs and claims.
`spec show --historical` reads old specs. Existing services remain inspectable
and stoppable, but a new-contract observation can be unavailable for them.
New operations and changed catalog contributions require spec schema 2 or 3;
unchanged historical catalog files are retained. No automatic migration or
qualification of old evidence occurs.
