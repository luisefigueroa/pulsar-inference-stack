# Review a catalog contribution

Start with [Contributing](../CONTRIBUTING.md) for the participation process and
the maintainer's acceptance requirements. This guide describes catalog formats
and technical checks; passing those checks does not replace maintainer review.

The workbench maintainer decides which specs are published to the catalog.
Publishing places one schema-valid `releases/<spec-id>.json` in this repository;
the filename must equal the document's complete `spec_id`. The stack does not
promote, classify, or infer catalog authority from state, review, evidence,
archive observations, or launch compatibility.

For schema-2 and schema-3 specs, `state` may be `candidate`, `measured`, `released`,
or null. Newly frozen specs default to `state: "candidate"` and `review: null`.
Candidate is the initial maturity state of that specific spec, not its model
repository. It makes no claim of successful qualification, readiness, or active
testing; it can be published with no or partial measurements.

Moving to `measured` or `released` is an explicit maintainer decision.
Measurement success and publication never automatically promote a spec.
`review` may be a valid review object, an empty object, or null, independently
of `state`. Neither field gates catalog membership or serving, while actual
storage and serving actions continue to enforce their live prerequisites.

State and review are outside recipe identity: changing them does not change
`spec_id`. An execution override that changes the recipe creates an effective
spec with `state: "candidate"` and `review: null`; an unchanged recipe preserves
its metadata. Adding evidence and exporting a selected spec preserve its
metadata. Existing null-state specs remain valid and unchanged; do not rewrite
stored specs, hashes, approvals, attempts, or contribution packages to adopt the
new default. Historical schema-1 records retain their original state contract.

Older Stack installations reject `candidate`, even if they advertise support
for spec schemas 2 and 3. Use a Stack installation with candidate-state support
to verify, serve, or accept these specs. Check the explicitly configured public
executable and target catalog checkout; do not silently switch installations or
rewrite a spec to null for compatibility.

Check the complete working catalog and the exact staged changes before commit.

```sh
python3 scripts/check-catalog.py
python3 scripts/check-new-specs.py --staged
python3 scripts/check_publishable_privacy.py --staged
git diff --cached --check
```

For a committed proposal, replace `TARGET_BRANCH` with the intended base reference.

```sh
python3 scripts/check-new-specs.py --base TARGET_BRANCH --merge-base
python3 scripts/check_publishable_privacy.py
git diff --check TARGET_BRANCH...HEAD
```

`check-catalog.py` checks the release-spec schema, regular-file layout, and the
filename-to-`spec_id` binding. `check-new-specs.py` checks the catalog files the
change adds, modifies, or deletes. Respect `catalog-removals.json`. Remove
associated results and mode reviews with a removal. Never restore a removed
ID through a contribution. The privacy scanner remains a separate
mandatory publication safeguard.

### Speculative mode reviews

Publish the default recipe through ordinary catalog admission. No switch
is available without a matching review. The current adapter offers reviewed
switches only for vLLM. Operators can select On or Off. They cannot tune
the method, draft model or token count. A mode review is optional. Add it in a separate reviewed change to
[`policy/speculative-modes.json`](../policy/speculative-modes.json).
Keep raw evidence and approvals outside the public repository. Contribution
packages do not carry mode reviews.

The file has kind `pulsar-speculative-modes`, integer `schema_version` 1 and a
`pairs` array. Each record has the following fields.

| Field | Required value |
| --- | --- |
| `selected_spec_id` | Full ID of the selected catalog recipe with speculation enabled |
| `settings` | Other typed execution edits shared by both modes, or `{}` for the original recipe. Exclude site and mode settings. |
| `approved`, `reviewed_on` | Boolean `true` and calendar date `YYYY-MM-DD` |
| `protocol_sha256`, `hardware_sha256` | Digests of the common predeclared test protocol and exact hardware conditions |
| `on`, `off` | One object per mode with its effective `spec_id`, `accuracy` and `stability` both set to `"pass"`, and `evidence_sha256` |

Use 64 lowercase hexadecimal characters for each digest. Verify the underlying
evidence for each effective ID before approval. The public checks verify
the assertion and both derived IDs. They cannot establish hardware results.
Record a new pair for a changed execution configuration. Remove a pair to
revoke it. Remove all its pairs when removing a catalog selection.

Both catalog checkers validate the entire policy. A missing file grants no
switches. Duplicate pairs or invalid records fail verification. See
[operator behavior](CONTRACT.md#reviewed-speculative-decoding).

### Catalog admission

The catalog checker, changed-file checker, `pulsar contribution verify` and
`scripts/verify-contribution.py` apply the same engine policy after schema and
identity checks. Freezing, spec verification and evidence verification stay
independent of admission.

Inspect `./pulsar contract --json` on the verifying installation and the
target checkout. Read `result.catalog.admission_schema_version` (currently 1)
and `result.catalog.required_checks`. Check the spec version against both
`result.spec_schema_versions` and `result.serving_engines.<name>.spec_schema_versions`.
Check `catalog_supported` for that engine. Run the target
verifier on the exact package. Earlier installations can still require all
three vLLM settings. Never insert flags or change the identity to pass a check.

For vLLM, you can omit all three settings. Use either parser independently
or combine them.

- `--tool-call-parser NAME` and `--reasoning-parser NAME` each need a nonempty name.
- `--enable-auto-tool-choice` requires `--tool-call-parser NAME`.
  It does not require a reasoning parser.
- Automatic tool choice switches take no value. Specify at most one switch.
  Dash and underscore spellings count as the same option. Do not repeat a parser.
- Omit the standalone `--` separator. It stops parsing before Stack's launch options.

Stack leaves omitted settings unchanged. Check parser availability against
the selected model and serving image separately. Clients supply the available
tools and request choices at request time. A parser interprets model output.

The [Flare prototype](CONTRACT.md#flare-serving-prototype) keeps its parsers
in the signed deployment. Its schema-2 recipe uses `engine` and `package`.
Do not add vLLM arguments. This Stack advertises `catalog_supported: true` for Flare.
Each Flare contribution requires a publisher namespace other than `local-development`.
The [engine policy](../release_spec/catalog_policy.py) checks the runtime version,
image repository and manifest digest together. It admits only the
[listed Flare 0.7.7 Linux ARM64 image](IMAGE_PROVENANCE_FLARE_0_7_7.md#image-identity).
A tag cannot replace the digest. A mirror needs separate review even when the spec ID stays the same.

Private serving and draft verification do not use the catalog image list.
A Flare 0.7.4 spec can pass offline verification and still fail admission.

The offline check compares declared identities. It cannot verify registry
access, attest to the publisher's identity or authenticate package bytes.
Check image provenance and independent retrieval before approving an entry.
Keep signature and trust checks in the serving workflow.

Select additional tests for the changed behavior using
[validation guidance](TESTING.md#select-checks-for-the-change). A catalog-only
contribution needs its spec, package and applicable evidence checks; publication
alone does not require the full implementation suite. Reuse matching validation,
and check the exact staged content and commit metadata before publishing.

## Package verification and optional assessments

New publications support schema-2 and schema-3 specs. Historical files already in
the catalog remain readable; CI rejects adding or editing schema-1 specs for new operations.
A schema-2 contribution package can contain a schema-2 or schema-3 spec.
Check the enclosed spec version separately. A spec-only package can pass
technical checks without measurements. Maintainer acceptance still requires
the [validation evidence](../CONTRIBUTING.md#propose-a-serving-spec).
Use the public package verifier for an exported contribution. It checks the
exact package's identities, paths, hashes, catalog engine policy, included
evidence integrity, and publication privacy:

```sh
./pulsar contribution verify --package PACKAGE_DIRECTORY --json
```

Compact evidence is separate from the spec at
`results/<suite>/<spec-id>/<run-id>/`, with `baseline-v2` for new campaigns
and `baseline-v1` for retained historical campaigns. The directory must match
the saved policy. Baseline-v2 packages retain the greedy comparison as an
ungraded diagnostic alongside the five graded criteria. Verify a run explicitly:

```sh
./pulsar evidence verify --spec-file releases/SPEC_ID.json \
  --evidence-root . --run results/baseline-v2/SPEC_ID/RUN_ID/run.json --json
```

The result distinguishes document consistency from the baseline outcome. Failed
or incomplete outcomes do not remove catalog membership. A new run can be added
for an existing recipe without replacing old evidence or catalog metadata.
Optional timestamped archive observations belong to evidence summaries and do
not establish present archive availability.

Assess static launch support separately with
`python3 scripts/check-launch-compatibility.py --spec releases/SPEC_ID.json`.

These diagnostics report only what they checked. Evidence consistency does not
prove that physical measurements occurred, and static launch compatibility does
not prove that model files, the image, topology, memory, ports, or services are
currently ready. `./pulsar start` performs the authoritative live checks.

Raw captures, detailed logs, topology, local paths, credentials, and private
workbench state do not belong in the public contribution. Publication never
downloads weights, launches or stops a model, or changes archives.

A later metadata change, including withdrawal, does not alter spec identity and
does not automatically stop services or remove files or archives.

## Remove a catalog entry

Prefer withdrawal, which keeps the recipe visible with its reason. When the
maintainer explicitly decides that a spec should leave the catalog, remove it
in one change:

1. Delete `releases/SPEC_ID.json` and every `results/*/SPEC_ID/` directory.
2. Append an entry to `catalog-removals.json` with the complete `spec_id`, the
   `removed_at` date (`YYYY-MM-DD`) and a public `reason`. Keep the reason free
   of private paths, addresses, node identities and credentials.

```json
{"schema_version": 1, "kind": "pulsar-catalog-removals", "removals": [
  {"spec_id": "SPEC_ID", "removed_at": "2026-09-26", "reason": "Superseded by SPEC_ID"}
]}
```

`scripts/check-new-specs.py` rejects a deletion that is not recorded in the
ledger or that leaves evidence behind, and rejects a changed or dropped ledger
entry. `scripts/check-catalog.py` rejects a recorded spec that still has catalog
or evidence files. Git history retains the removed documents.

Removal does not stop services or remove model files, prepared copies or
archives. Installations that still hold the recipe's storage can manage it with
the retained spec document through `--spec-file`.
