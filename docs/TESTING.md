# Testing and validation

## Select checks for the change

Choose tests for changed behavior, its callers and the decision the result can
support. Run directly affected tests during iteration, then the relevant
subsystem checks after a coherent change. State the selection in the normal
review or handoff; do not create a new checklist artifact per command.

| Work | Validation to select |
| --- | --- |
| Read-only investigation | Existing evidence and targeted inspection. |
| Prose-only documentation | Links, consistency, privacy and diff checks; no full suite or tests that assert wording. |
| Recipe, catalog or evidence data | Canonical spec/package/evidence validation and affected behavior checks; preserve publication safeguards and separate physical authority. |
| Bounded implementation change | Affected tests and callers' relevant subsystem checks. |
| CI or check-runner change | Workflow/script syntax, event and step selection, argument handling, and execution of affected checks. |
| Broad implementation or dependency change | The full suite when the impact spans subsystem contracts or cannot be bounded by selected coverage. |
| Commit, push or PR with unchanged tested inputs | Reuse the selected results; run the required privacy, staged-content, commit-metadata and diff checks. |

## Run the selected tests quickly

Match the run to the stage of the work:

| Stage | Run |
| --- | --- |
| Fixing one behavior | The affected test IDs, such as `python3 -m unittest tests.test_file_inventory.FileInventory.test_internal_node_state_symlink_is_never_read`, or `-k PATTERN` on one module. Rerun only what failed. |
| After a coherent change | The modules that import or call the changed code: search `tests/` for the changed functions, operations and scripts, not for a subsystem name. Run several at once with `python3 scripts/parallel_unittest.py MODULE...`. A selection that includes `tests.test_model_library_cli` takes as long as the full suite, so run that instead. |
| Before opening a pull request | The tests selected for the branch's changes, as in the row above, and the required checks. CI runs the full suite on the pull request; do not run it locally first. |

`tests.test_model_library_cli` takes most of the serial suite: about 50 of its
60 minutes when measured in November 2026. Select it when the change reaches
the model-library commands it drives, and run it through
`scripts/parallel_unittest.py`.

`scripts/parallel_unittest.py` runs each test in its own process; a class or
module that defines fixtures runs in one process, so its fixtures run once.
Tests without a saved duration start first, then the slowest, using durations
saved in `~/.cache/pulsar/selftest-durations.json` (under `XDG_CACHE_HOME` when
set). Failures print as they happen, then each traceback, the slowest tests and
the summary. Without `--jobs`, `scripts/selftest.sh` runs the same discovery
passes serially.

## Full-suite triggers and evidence reuse

CI runs the full suite on every pull request, so a local run before opening one
repeats it. Selected tests answer most questions in seconds. Run the full
suite, `scripts/selftest.sh --jobs "$(nproc)"`, only for a broad
cross-subsystem behavior change, a dependency change that affects execution, an
interaction risk that selected tests cannot cover, or an explicitly requested
regression check, and say which applies. Editing a shared helper is not alone a reason: inspect the affected
callers and their coverage first. A review comment, approval exchange or new
agent is not a test trigger by itself.

Before repeating a check, identify what changed, which prior evidence it
invalidated, and what decision the rerun can affect. Reuse results while the
relevant source, fixtures, dependencies and execution environment match. A change
invalidates affected coverage, not automatically every test in the repository.
Check the combined result when integrating branches with interacting changes.

Keep the commands, outcomes and relevant input identities in the existing review
or private handoff. Distinguish focused checks, checks-only mode and a completed
full suite; a passing fast check is not evidence that unit tests ran. Previous
failures remain visible until resolved. None of this replaces public-command
validation, contribution integrity, or live readiness at a physical-action boundary.

## Commit selected files

From the repository root, run `python3 scripts/commit_paths.py -m "Commit message" -- path/to/file`.
Name each file, including deletions. The helper checks the staged content and whitespace before committing.
If a check fails, inspect `git diff --cached`, correct the finding, then run the same command again.

## Commands and CI

For example, a storage-verification change can select its affected methods and
these subsystem tests as appropriate:

```sh
python3 -m unittest tests.test_storage_integrity tests.test_verification_process
scripts/selftest.sh --checks-only
```

`--checks-only` runs the existing Python/Bash syntax, catalog and source privacy
checks without unittest discovery. The command without that flag retains the
complete regression suite. Staged privacy, commit-metadata and contribution
checks remain separate publication requirements.

CI runs three kinds of job on every pull request and on `workflow_dispatch`
(through `Public stack checks`), and on pushes to `main` and `integration/**`
branches (through the separate `Branch selftest` workflow): the
checks job (checks-only mode, then the diff, changed-catalog and branch-history privacy
checks of a pull request) and the unit tests, split into shards that each run
`scripts/parallel_unittest.py --shard INDEX/COUNT` with one process per runner
CPU. The test durations committed in `tests/shard-durations.json` split the
tests into shards of about equal time, so every shard of one run computes the
same partition from the commit whatever durations its runner has saved. Each
shard restores the durations it saved last time, from the pull request's own
earlier run or else from a run on `main`, and saves what it measured at the end;
those only set the start order, so the slowest tests start first. `Branch selftest`
runs on pushes to `main` (keeping saved durations seeded for new pull requests)
and `integration/**` (catching semantic regressions after concurrent merges)
under its own `branch-selftest` check so it never overrides the required PR
`selftest` check. The `selftest` job passes only when the checks, every
shard and `ssh-containers` passed; it is the check the `main` and integration
rulesets require, so keep its name. The separate Branch privacy workflow runs on branch pushes. A new push to a pull request cancels the run
for its previous commit; `Branch selftest` and manual dispatches run
independently so an older re-run never cancels a newer commit. Workflow enablement is an operator setting, separate
from these event rules.

The third kind, `ssh-containers`, runs the
[tests over real SSH](#test-failures-between-nodes-over-real-ssh).

`tests/shard-durations.json` lists the tests that take a second or more; any
other test counts as 0.2 seconds. A file that is out of date still runs every
test once, but the shards become less even. Refresh it after a change that adds
or slows long tests: run the full suite, then write the file from the durations
that run saved and commit it.

```sh
scripts/selftest.sh --jobs "$(nproc)"
python3 scripts/parallel_unittest.py --write-shard-durations
```

The written durations come from the machine that ran the suite; only their
ratios matter for the split.

## Test failures between nodes over real SSH

`tests/ssh_container_tests.py` starts four containers that reach each other over
real SSH. Each has its own `sshd`, its own files and the Docker double. Use them
for behavior that the SSH double cannot show: a node without power, an SSH
session killed during a command, or a network split two against two.
The tests also check connection reuse, idle expiry and cancellation while
another command uses the same connection.

```sh
python3 -m unittest -v tests.ssh_container_tests
```

The full suite leaves this module out, because it starts containers and installs
packages. Without a usable Docker it is skipped with the reason. The
`ssh-containers` CI job sets `PULSAR_REQUIRE_CONTAINER_TESTS=1`, which turns that
skip into a failure.

A run creates one image, one internal network and its containers, each limited to
256 MB of memory and one CPU. It removes them by its own label, also after a
failure or Ctrl-C. If the test process was killed outright, list what is left with
`docker ps -a --filter label=io.pulsar.test.ssh-containers.run`, and use the same
filter with `docker network ls` and `docker image ls`.

In a new test, use the controls of `tests/support/ssh_containers.py`: `power_off`
and `power_on`, `split` and `heal_split`, `kill_session` and `reconnect`. Each one
raises an error when its effect did not appear.

## Existing regression coverage

`scripts/selftest.sh` runs canonical-spec tests, standalone Stack subsystem
tests, Python/Bash syntax checks, catalog checks, and publication privacy.
Use `shellcheck --severity=error` for affected shell scripts as well. Fixtures
are synthetic and do not authorize real downloads or service mutations.

`python3 -m unittest tests.test_ui_confirm` checks confirmation defaults,
explicit choices, and Escape/Ctrl-C for choose, input and confirmation prompts
against the bundled Gum in a pseudo-terminal.
These tests run on Linux arm64 and are skipped on other platforms. They only
answer fixture prompts and never perform operator actions.
Archive and topology caller tests preserve cancellation status without saving
configuration. Catalog tests cover returning to the containing submenu, recorded
check findings, interrupted operations and a signal arriving with a zero exit;
their operation doubles never contact serving hardware.

The refactor removes tests that required a shell profile projector, launch
commit labels, or runtime commit equality. Their replacement checks recipe
identity, direct container bindings, actual configuration drift, stored launch
plans, all-rank boot continuity, and catalog schema and engine policy checks. Storage,
archive, topology, ownership, privacy, and historical-reader coverage remains.

New catalog tests distinguish unchanged historical blobs from newly contributed
or edited specs and inspect the selected Git commit/index, not unrelated dirty
working files. Pure document-command tests run without a cluster. Compact
evidence tests re-evaluate measurements independently and reject forged claims.

Resource tests cover confirmed pre-launch placement, unavailable container
metrics, attachment only to the expected owned recipe, and diagnostic cleanup.
Workbench separately tests its private stream retention and summary workflow.

The checked-in contract vectors live in `tests/fixtures/contracts/`. Additional
synthetic Docker inspect vectors and CLI scenarios are generated by the focused
runtime, evidence, resource, and integration tests. Baseline criteria and
existing golden measurement documents are unchanged.

Physical acceptance remains separate: launch a new spec with explicit authority,
inspect its actual configuration, observe the unchanged service through another
compatible checkout, and exercise explicit overrides. Run each needed geometry;
passing synthetic one-node and multi-node tests is not physical qualification.


Required-snapshot cases extend the existing spec, container-runtime, model-library
CLI, current-evidence, and integration-contract suites. Synthetic two-rank cases
cover different homes, combined storage budgets, interrupted preparation, exact
mounts, retention, and complete archive/evidence coverage. Schema-2 golden
fixtures remain compatibility checks; these tests do not qualify a physical
speculative-decoding engine or image.

Compatibility regressions cover schema-2 recipes with bare speculative model
locators: freezing, launch compatibility, and launch planning reject them while
existing frozen specs remain readable. N-gram and MTP configurations without a
model field retain their exact argument tokens through freezing and launch
planning. Reauthoring with named manifests produces a distinct schema-3 spec.

## Branch privacy checks

Topic branch pushes and pull requests run `python3 scripts/check_branch_privacy.py --base origin/main --head HEAD`.
On the default branch, the push scan starts at the previous tip or scans all reachable history when that tip is unavailable.
The check scans the tip, changed content in intermediate commits, and commit metadata.
Failures report a commit, a Git object ID and a rule. To locate the affected path locally, use `git ls-tree -r <commit>`.
Keep matching text out of issue descriptions and CI logs. Remove exposed data from the branch history and rotate any real credential.
For a false positive, use synthetic fixture data or submit a narrowly tested scanner correction.
