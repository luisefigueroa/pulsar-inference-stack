# Pulsar TUI — Consolidated navigation specification

**Approved navigation baseline · 2026-12-12**

This document specifies the interactive terminal user interface (TUI), its
navigation, and its workflows. The examples illustrate the approved design.
Section 16 defines acceptance criteria. Operator assessment remains pending.

The action map uses [commit `bd05750`](https://github.com/luisefigueroa/pulsar-inference-stack/commit/bd057502001356176f3496f36b8d81731b569392).
For the current interface, see the [menu reference](OPERATIONS.md#menu-reference)
and the [public contract](CONTRACT.md). All screen examples use synthetic data.

## 1. Design objectives

Organize Pulsar around the tasks that operators want to complete.

| User question | Menu |
| --- | --- |
| How do I start a model? | Serve a model |
| What is running, and how do I use it? | Running services |
| What models are available, and which ones do I have? | Models |
| What occupies my disks, and how do I manage it? | Storage |
| How do I manage my machines and configuration? | Cluster |
| Why is something failing, and how does Pulsar work? | Help and troubleshooting |

### Design principles

1. Give each operation one primary location.
2. Provide shortcuts where the same operation supports another workflow.
3. Keep frequent operations near the top of the hierarchy.
4. Preserve access to individual technical operations.
5. Keep users in their current workflow when they correct a problem.
6. Distinguish saved information from live observations.
7. Make the consequences of an operation clear before execution.
8. Preserve all existing operational safeguards.
9. Provide consistent navigation, terminology, and screen layouts.
10. Keep the interface usable on small terminals and remote connections.

### Success criteria

- Every existing interactive operation has a destination.
- Users can complete routine workflows without entering Advanced operations.
- Users can browse the catalog without contacting cluster machines.
- Users can distinguish service, model, storage, and cluster operations.
- Users can recover from common failures without restarting their workflow.
- Every existing safety check remains effective.
- Existing command-line interfaces remain compatible.

## 2. Final menu hierarchy

An ellipsis (`…`) indicates that a selection opens another screen or requires additional input.

### 2.1 Home — Before cluster setup

```text
Pulsar Inference Stack

  Set up this cluster…

  Browse catalog (read-only)…
  View saved cluster information

  Help and troubleshooting…

  Exit
```

Read saved membership and SSH trust on each Home visit to choose the first action.
Do not contact machines or infer progress from discovery.

| Saved state | Primary action |
| --- | --- |
| No saved membership | Set up this cluster… |
| Invalid saved configuration | Forget invalid cluster configuration… |
| Confirmed membership, required SSH trust incomplete | Complete SSH setup… |
| Confirmed membership, SSH trust recorded or unnecessary | Display the configured Home menu. |

Reserve **Resume cluster setup…** for a saved checkpoint that identifies the next step.
The current format has no such checkpoint. Omit this choice.
An unset archive location does not block setup.
For invalid configuration, retain the [Forget safeguards](#86-forget-this-cluster),
including the preview, refusal conditions, backup and cancellation default.

Hide **View saved cluster information** when no saved information exists.
Keep the catalog available before setup. Users can evaluate models and
published results before configuring machines.

### 2.2 Home — After cluster setup

```text
Pulsar Inference Stack

  Serve a model…
  Running services…

  Models…
  Storage…

  Cluster…

  Help and troubleshooting…

  Exit
```

Keep the six functional destinations stable. Use blank lines to group the
choices without adding another menu level.

| Group | Purpose |
| --- | --- |
| Serve a model, Running services | Daily operation |
| Models, Storage | Model and file management |
| Cluster | Infrastructure and configuration |
| Help and troubleshooting | Guidance and recovery |
| Exit | Session control |

### 2.3 Complete menu tree

Every ordinary submenu also includes **Back**. The tree omits these repeated
entries. Offer actions when their prerequisites permit them. Explain why
important operations are unavailable.

```text
Home
│
├── Serve a model…
│   ├── Select a model and recipe
│   │   ├── Search by model name
│   │   ├── Filter by machine count
│   │   └── Clear filters
│   ├── Select machines
│   └── Review plan
│       ├── Cancel
│       ├── Start model / Restart service / Switch model
│       ├── Prepare without starting
│       ├── Change plan…
│       │   ├── Serving machines…
│       │   ├── Original file location…
│       │   ├── Download or restore files…
│       │   └── Serving image source…
│       ├── Recipe details…
│       │   ├── View recipe
│       │   ├── Published results
│       │   ├── Compare recipes…
│       │   └── Check model files now
│       └── Diagnose startup problems…
│
├── Running services…
│   ├── [Service]…
│   │   ├── Check health
│   │   ├── How to connect
│   │   ├── View logs
│   │   ├── Verify running service
│   │   ├── Open in catalog…
│   │   ├── Refresh service information
│   │   ├── Restart…
│   │   ├── Switch to another model…
│   │   └── Stop service…
│   ├── Refresh services
│   ├── Detailed inventory…
│   │   ├── [Service or workload]…
│   │   │   ├── Detailed status
│   │   │   ├── View logs
│   │   │   ├── Stop service…
│   │   │   ├── Open in catalog…
│   │   │   └── Refresh inventory
│   │   ├── Show full inventory
│   │   └── Refresh inventory
│   └── Stop all services…
│
├── Models…
│   ├── Browse catalog…
│   │   ├── Search by model name
│   │   ├── Filter by machine count
│   │   ├── Clear filters
│   │   ├── [Catalog spec]…
│   │   │   ├── Serve model…
│   │   │   ├── Prepare without starting…
│   │   │   ├── View recipe
│   │   │   ├── Published results
│   │   │   ├── Compare recipes…
│   │   │   ├── Verify files…
│   │   │   │   ├── Check model files
│   │   │   │   ├── Full file audit
│   │   │   │   └── Verify backup
│   │   │   ├── Diagnose startup problems…
│   │   │   └── Advanced operations…
│   │   │       ├── Download files…
│   │   │       ├── Restore files…
│   │   │       ├── Prepare serving copies…
│   │   │       ├── Start only…
│   │   │       ├── Live status
│   │   │       ├── Verify running service
│   │   │       ├── Service logs
│   │   │       ├── Stop service…
│   │   │       ├── Launch options…
│   │   │       │   ├── Check launch prerequisites
│   │   │       │   ├── Check serving image
│   │   │       │   └── Stage serving image…
│   │   │       └── Storage and archive…
│   │   │           ├── Full file audit
│   │   │           ├── Move original files…
│   │   │           ├── Create backup…
│   │   │           ├── Verify backup
│   │   │           ├── Protect serving copies…
│   │   │           ├── Remove protection…
│   │   │           ├── Remove serving copies…
│   │   │           └── Remove original files…
│   │   ├── Check running services
│   │   ├── Check model files on machines
│   │   └── Status labels
│   │
│   ├── Models on this cluster…
│   │   └── [Model]…
│   │       ├── Files and locations
│   │       ├── Open in catalog…
│   │       ├── Serve model…
│   │       ├── Prepare without starting…
│   │       ├── Move files…
│   │       ├── Protect serving copies…
│   │       ├── Remove protection…
│   │       ├── Create backup…
│   │       ├── Verify backup
│   │       └── Free up space…
│   ├── Download a model without a recipe…
│   ├── Register existing model files…
│   └── Refresh model information
│
├── Storage…
│   ├── Disk usage by machine
│   ├── File inventory…
│   │   ├── [File set]…
│   │   │   ├── Files and locations
│   │   │   ├── Select associated spec…
│   │   │   ├── Stop service…
│   │   │   ├── Remove protection…
│   │   │   ├── Remove serving copies…
│   │   │   └── Remove original files…
│   │   └── Refresh inventory
│   ├── Free up space…
│   ├── Move model files…
│   ├── Archives…
│   │   ├── Back up a model…
│   │   ├── Restore a model…
│   │   ├── Verify backups…
│   │   └── Archive location…
│   │       ├── Set archive location…
│   │       └── Disable archives…
│   ├── Review unregistered files…       [conditional]
│   └── Refresh storage information
│
├── Cluster…
│   ├── Check cluster health
│   ├── Run diagnostics
│   ├── Review detected changes…         [conditional]
│   ├── Manage machines…
│   │   ├── Show saved machines
│   │   ├── Check machines and network
│   │   ├── Discover machines…
│   │   ├── Look for a machine by address…
│   │   ├── Review membership changes…
│   │   ├── Check SSH identities
│   │   ├── Record SSH identities…
│   │   └── Run guided setup…
│   ├── Settings…
│   │   ├── Archive location…
│   │   └── API key information
│   └── Forget this cluster…
│
├── Help and troubleshooting…
│   ├── Diagnose startup problems…
│   ├── Run diagnostics
│   ├── How serving works
│   ├── Glossary
│   ├── Status labels
│   └── Command reference
│
└── Exit
```

## 3. Home screen

### 3.1 Standard layout

Show a compact operational summary each time the user returns to Home.

```text
╭──────────────────────────────────────────────────────────────╮
│ Pulsar Inference Stack                                       │
╰──────────────────────────────────────────────────────────────╯

  Cluster     4 machines                    Checked 2 min ago
  Services    1 running                     Checked 30 sec ago
  Storage     2.1 TB available              Checked 5 min ago

  Attention
  Two machines have less than the configured disk reserve.
  Review under Storage → Free up space.

  › Serve a model…
    Running services…

    Models…
    Storage…

    Cluster…

    Help and troubleshooting…

    Exit

  ↑↓ Navigate    Enter Select    Esc Exit
```

- Read existing local observations when Home opens.
- Display the age of each observation.
- Avoid network checks when users return to Home.
- Keep the summary visible after returning from a submenu.
- Identify the destination for each actionable warning.
- Collapse secondary information when terminal height is limited.
- Give menu choices priority over supplementary information.

### 3.2 Missing information

```text
  Cluster     4 saved machines
  Services    Not checked
  Storage     Information unavailable

  Attention
  Run Cluster → Check cluster health to update this information.
```

Never present missing observations as successful checks.

### 3.3 Attention routing

| Condition | Recommended destination |
| --- | --- |
| Machine unavailable | Cluster → Check cluster health |
| Membership change detected | Cluster → Review detected changes |
| SSH identity problem | Cluster → Manage machines |
| Disk reserve exceeded | Storage → Free up space |
| Unregistered files | Models → Register existing model files |
| Failed service | Running services → Selected service |
| Missing model files | Models → Browse catalog → Catalog spec → Verify files |
| Archive unavailable | Storage → Archives → Archive location |
| Startup failure | Help and troubleshooting → Diagnose startup problems |

When a warning supports selection, open the relevant workflow directly.

## 4. Serve a model

Guide users from model selection to a running service. Keep the existing
guided serving workflow and its safety checks.

### 4.1 Selecting a model and recipe

Each entry selects a serving specification (**spec**). Its **recipe** describes
how Pulsar runs the model. Use the recipe to help users distinguish entries.

```text
Home › Serve a model

  Select a model and recipe

  Search by model name…
  Filter by machine count…
  Clear filters

  Model A
  › Recipe A1     1 machine     Files prepared
    Recipe A2     2 machines    Download required

  Model B
    Recipe B1     2 machines    Backup available

  Model C
    Recipe C1     4 machines    Files not checked

  Back

  ↑↓ Navigate    Enter Select    Esc Back
```

- Group catalog specs by model.
- Give each spec one selectable entry and keep its `spec_id` with the selection.
- Show the differences between recipes.
- Preserve machine requirements and eligibility information.
- Use the same local search and filter controls in Serve and Browse catalog.
- Preserve filters when users return from the selected spec.
- Explain why a recipe cannot run.

Serve retains the existing cluster change check when due and the required
service inventory checks. Users who only want information can open
**Models → Browse catalog** without these checks.

If serving cannot reach the cluster, offer **Browse catalog** directly.

### 4.2 Machine selection

```text
Home › Serve a model › Select machines

  Model A · Recipe A1
  Requires 1 machine

  › machine-1    Available       Recommended
    machine-2    Available
    machine-3    Running Model B
    machine-4    Unavailable

  Back
```

Preserve existing machine eligibility, available memory checks, Docker
availability, service conflicts, and idle machine recommendations. Preserve
neighboring machine pairs where the network layout requires them. Keep the
machine role order for distributed recipes.

Explain the recommendation. Allow users to change an eligible machine or
machine pair from the plan review screen.

### 4.3 Plan review

```text
Home › Serve a model › Review plan

  Model          Model A
  Selected spec  ab12cd34ef56
  Recipe         Recipe A1
  Serve on       machine-1
  Original files machine-2

  Required actions

  1. Restore model files from the archive.
  2. Prepare serving copies on machine-1.
  3. Copy the serving image to machine-1.
  4. Start Model A.

  No running services will stop.

  › Cancel
    Start model
    Prepare without starting

    Change plan…
    Recipe details…
    Diagnose startup problems…

  ↑↓ Navigate    Enter Select    Esc Cancel
```

Replace **Go ahead** with the operation name. Keep **Cancel** as the initial selection.

| Context | Execution label |
| --- | --- |
| Start a new service | Start model |
| Restart an existing service | Restart service |
| Replace a running model | Switch model |
| Prepare files and image | Prepare without starting |

Show only the required steps in execution order.

1. Reuse, restore, or download files.
2. Prepare serving copies.
3. Stage the required serving image.
4. Stop named conflicting services, if authorized.
5. Start the selected model.

Show estimated transfers, affected machines, and relevant storage consequences
when available. Stop conflicting services as late as the existing operation permits.

### 4.4 Change plan

```text
Home › Serve a model › Review plan › Change plan

  Serving machines…
  Original file location…
  Download or restore files…
  Serving image source…

  Back
```

The user can pull the exact image from its registry or copy the exact image
from this machine. Never substitute one source silently.

Rebuild the plan after any material change. Require a new review.

### 4.5 Serving and preparation operations

| Action | Behavior |
| --- | --- |
| **Serve model** | Obtain files, prepare copies, stage the image, and start the service as required. |
| **Prepare without starting** | Obtain files, prepare copies, and stage the image. Never stop or start a service. |
| **Prepare serving copies** | Perform the individual file preparation operation. |
| **Start only** | Run normal startup checks against existing resources. Do not arrange missing prerequisites. |

The last two operations belong under the selected spec's Advanced operations.

### 4.6 Successful start

```text
Home › Serve a model › Started

  ✓ Model A is running on machine-1.

  › How to connect
    View logs
    Open running service…

    Back
```

Give users access to the service endpoint directly from the result.

## 5. Running services

Use this menu to inspect, use, diagnose, and control deployed models.

### 5.1 Always display the service list

```text
Home › Running services

  2 services running
  Checked just now

  › Model A
      machine-1 · Running

    Model B
      machine-2, machine-3 · Running

    Refresh services
    Detailed inventory…

    Stop all services…

    Back
```

Always display the list. When only one service exists, preselect it.
This adds one Enter keypress for single-service clusters. It keeps navigation
consistent and separates global operations from individual services.

### 5.2 Service details

```text
Home › Running services › Model A

  State        Running
  Machines     machine-1
  Health       Healthy · checked 45 sec ago
  API          Available

  › Check health
    How to connect
    View logs
    Verify running service
    Open in catalog…
    Refresh service information

    Restart…
    Switch to another model…

    Stop service…

    Back
```

| Action | Question it answers |
| --- | --- |
| Check health | Does the service API respond? |
| Refresh service information | Where is this service running, and what is its current state? |
| Verify running service | Do the recipe, containers, and model files match the effective spec recorded at launch? |
| View logs | What is the service reporting? |

The **effective spec** is the specification Pulsar recorded for the launch.
An [override](CONTRACT.md#operator-overrides) that changes the recipe gives
the effective spec a new ID. The selected catalog spec stays unchanged.
Show **Modified recipe** and both IDs in this case.
An override that changes nothing keeps the original ID.

Verify the service against its recorded launch configuration.
Never infer a missing launch record from current defaults.

### 5.3 How to connect

Display the API endpoint, model identifier, authentication requirement, and
a working first-request example. Explain machine access restrictions, including
endpoints accessible only from the API machine. Never print a secret or embed
one in the example.

### 5.4 Service states

| State | Behavior |
| --- | --- |
| Running and recognized | Offer all eligible operations. |
| Stopped or exited | Offer applicable inspection, cleanup, and recovery actions. |
| Outside the current catalog | Offer logs and an eligible safe stop. Explain that the spec is missing from this catalog. |
| Unmanaged workload | Show information. Do not offer unsupported control operations. |
| Partial inventory | Identify the machines that did not respond. |
| Inventory unavailable | Offer Refresh services and diagnostics. |
| No services | Offer Serve a model and Refresh services. |

Display the empty state only after a successful inventory confirms the result.

```text
Home › Running services

  No running Pulsar services were found.

  › Serve a model…
    Refresh services
    Detailed inventory…

    Back
```

### 5.5 Stop operations

**Stop service** appears on the selected service screen.
**Stop all services** appears only on the Running services list within the
new Home hierarchy.

Apply the same rules to every stop in the TUI. This includes restart, switch,
blocker recovery, storage and membership review. A file operation must never
stop a service implicitly.

**Before confirmation**

- Refresh the required inventory without using cached observations.
- Verify Pulsar ownership. If required inventory is incomplete or targets are ambiguous, send no stop command.
- Name each affected service and machine. Explain which resources remain.
- Default to **Cancel**. Obtain separate approval for the stop.

**At execution**

After approval, the menu passes the reviewed targets to the stop operation.
The menu holds no lifecycle lock while prompting, calling the operation or
waiting for its result.

For both individual and global stops, the stop operation owns the lock.

1. It acquires its existing exclusive lifecycle lock once.
2. Under that lock, it compares the current targets with the approved targets
   before the first change. If the scope changed or required evidence is
   missing, it refuses the stop without making changes.
3. It keeps the same lock through removal. It removes only approved containers
   and never adds new or replacement containers to the target set.
4. It releases the lock before returning on success, refusal or failure.

After a scope refusal, the menu refreshes the plan and requests a new review.
After a partial failure, it identifies completed changes and uncertain results.
Require inspection before retrying.

Use the identity checks in [§11.4](#114-preserve-context-without-preserving-authorization).
Preserve eligible stops and ownership checks for services outside the catalog.
Keep direct command-line behavior unchanged, including the standalone
inventory command and its controls.

## 6. Models

Users can explore available models and manage models already present on the cluster.

```text
Home › Models

  › Browse catalog…
    Models on this cluster…

    Download a model without a recipe…
    Register existing model files…

    Refresh model information

    Back
```

### 6.1 Browse catalog

Keep the catalog available before setup and during cluster failures.

```text
Home › Models › Browse catalog

  Showing all catalog specs
  File information from saved observations

  Search by model name…
  Filter by machine count…
  Clear filters

  Model A
  › Recipe A1    1 machine     Files prepared · 2 hours ago
    Recipe A2    2 machines    Backup last verified yesterday

  Model B
    Recipe B1    2 machines    Files not checked

  Check running services
  Check model files on machines
  Status labels

  Back
```

Opening the catalog, searching, filtering, comparing, and viewing published
results must issue no new machine probes. The user explicitly requests a live
check. **Check model files on machines** opens the file inventory scan.
**Refresh model information** updates the cluster file information.

Retain historical specs, published results, existing eligibility restrictions,
withdrawal warnings, and saved file observations. Base recommendations on
available evidence. Distinguish verified and unverified information.

An incomplete saved record must not prevent an otherwise valid download or restore.

### 6.2 Selected catalog spec

```text
Home › Models › Browse catalog › Model A

  Selected spec   ab12cd34ef56
  Recipe          Recipe A1
  Machines        1
  Files           Prepared at last check · 2 hours ago
  Backup          Verified yesterday
  Service         Not checked

  Suggested next step
  Check the model files before serving.

  › Serve model…
    Prepare without starting…

    View recipe
    Published results
    Compare recipes…
    Verify files…

    Diagnose startup problems…
    Advanced operations…

    Back
```

Display a suggested next step when the current evidence supports one.
A suggestion does not authorize execution.

Use the same rules in the catalog and under **Serve a model → Recipe details**.

- **View recipe** shows the selected spec's execution configuration.
- **Published results** shows measurements for the selected catalog spec.
  For a modified recipe, label those measurements as reference only.
- **Compare recipes** identifies both specs and shows which recipe fields
  differ. Keep the original spec selected when the user returns.

#### Verify files

| Action | Purpose |
| --- | --- |
| Check model files | Refresh saved information for the selected spec and placement. |
| Full file audit | Read and hash every required file to verify its contents. |
| Verify backup | The catalog action checks all archives declared by the selected spec. |

Warn users that a full audit can take substantial time. Keep it in normal
navigation so users can investigate file integrity directly.

### 6.3 Advanced operations

Place individual technical operations under the selected spec. Remove the
separate Advanced hierarchy from Help. Keep the model, recipe, and applicable
machine context visible.

```text
Home › Models › Browse catalog › Model A › Advanced operations

  Download files…
  Restore files…
  Prepare serving copies…
  Start only…

  Live status
  Verify running service
  Service logs
  Stop service…

  Launch options…
  Storage and archive…

  Back
```

Preserve the existing operation previews, validation, confirmations, and
recovery choices.

#### File selection and operation scope

A **file set** contains the required files for one model revision. Pulsar calls this a snapshot.
Apply the same scope to each operation in Models and Storage.
If several specs share the files, select the relevant spec before a spec operation.

| Operation | Selection and preview |
| --- | --- |
| Download, restore, move, create a backup or remove original files | Use one file set per command. Schema 2 has one set. For schema 3, select the required set by name, such as target or draft. Show its exact revision and original location. Offer missing sets first during recovery. |
| Guided backup or restore | List the included sets and the action for each. Check each set separately and report partial completion by set. |
| Verify backup | Identify the named set or all declared archives. Without a selector, verify all declared archives. |
| Prepare, check, audit, protect, remove protection or remove serving copies | Identify the selected spec and all affected sets, machines and shared files for the complete recipe. Selecting one row cannot narrow these operations. |
| Remove a model from the cluster | List every affected spec, file set and dependency. Distinguish released references from deleted copies. Show which originals stay and which are removed. |
| Manage files without a recipe | Match the exact manifest. Preserve eligible moves, backups, verification and removal. Omit actions that require a spec. |

For example, opening the draft file set cannot limit removal of serving
copies to that set. A protected copy or a container using the target set
blocks removal for the recipe.

### 6.4 Models on this cluster

```text
Home › Models › Models on this cluster

  › Model A
      Original files on machine-2
      Serving copies on machine-1
      Backup verified

    Model B
      Original files on machine-3
      No serving copies

    Model C @ revision
      Downloaded without a recipe

    Refresh model information

    Back
```

Selecting a model opens its management screen.

```text
Home › Models › Models on this cluster › Model A

  Files and locations
  Open in catalog…

  Serve model…
  Prepare without starting…

  Move files…
  Protect serving copies…
  Remove protection…

  Create backup…
  Verify backup

  Free up space…

  Back
```

When several specs share files, ask which spec to use for operations that require one.
Return to the selected model after an operation while it still exists.

A recorded unfinished download appears separately on its original machine.
Offer **Resume download…**, **Discard unfinished download…** and **Back** until discard starts.
If discard started and the staging directory still exists, offer **Continue discard…** and **Back**.
If only the acquisition record remains, offer **Finish cleanup…** and **Back**.
Start on **Back** in each case.

Request a fresh plan for the selected action. Match the ID, machine, model, revision and action.
Show the file counts, remaining transfer and deletion scope. Block a mismatched or incomplete plan.
Default to **Cancel** before **Resume download** or **Permanently discard files**.

For **Finish cleanup…**, the inventory and plan must both confirm that the staging directory is absent.
Both must limit cleanup to the acquisition record.
Explain that no model files will change. Offer **Cancel** and **Remove acquisition record**.
Start on **Cancel**.
Use the same review after **Check model files** on an interrupted download.
After an attempt, refresh the inventory. Never retry automatically.

### 6.5 Download a model without a recipe

Retain the ability to download a Hugging Face model without a catalog recipe.

```text
Download a model without a recipe

  Step 1 of 4    Model identifier
  Step 2 of 4    Revision
  Step 3 of 4    Destination machine
  Step 4 of 4    Review download
```

- Accept a model identifier such as `organization/model`.
- Accept a commit, tag, or branch.
- Resolve the revision to an exact commit.
- Show reusable files and required downloads.
- Preserve the existing file manifest.
- Return to the same input after a validation error.
- Preserve valid previous entries.
- Allow users to move back one step.
- Invalidate the preview when an earlier input changes.

A **manifest** describes the files that belong to a particular model revision.

After download, offer **Manage downloaded model**. When a matching manifest
exists, preserve eligible move, backup, verification, and removal operations.

When the manifest is missing, explain how downloading the same revision to
the same machine can reuse verified files.

After interruption, offer **Check model files**.
Route a unique recorded match to the same unfinished download choices in **Models on this cluster…**.
Never offer recovery for an unrecorded folder.

### 6.6 Register existing model files

Provide one recovery workflow for the following cases.

- Existing original files without saved registration.
- Serving copies that Pulsar can validate and adopt.
- Files recovered after loss of controller records.
- Files that require additional recovery steps.

Show the affected machines, expected files, and validation results.
Explain which files Pulsar cannot register and why.
Never initiate a download silently during registration.

## 7. Storage

Use Storage to inspect physical disk usage, recover space, move files, and manage backups.

### 7.1 Storage landing screen

```text
Home › Storage

  Machine       Used        Available     Reserve
  machine-1     640 GB      310 GB        OK
  machine-2     890 GB       60 GB        Below reserve
  machine-3     520 GB      430 GB        OK

  Checked 2 minutes ago

  › Disk usage by machine
    File inventory…

    Free up space…
    Move model files…

    Archives…

    Review unregistered files…
    Refresh storage information

    Back
```

Combine the storage overview and operational menu on one screen.
Remove the mandatory transition through the `m` key. Standard arrow and
Enter navigation must reach every storage operation.

Preserve the existing background storage collection and its direct fallback.
Display collection progress, observation age, unavailable machines, and partial results.

### 7.2 Disk usage by machine

Show total capacity, used space, available space, configured reserve, model
file consumption when known, machine availability, and observation age.
Explain space calculations in operator terminology.

### 7.3 Free up space

Show eligible cleanup actions directly. Selecting an action opens its preview.
Only a separate [confirmation](#109-confirmation-screens) can authorize removal.

```text
Home › Storage › Free up space

  machine-2 is below its configured reserve.

  Available actions

  › Remove Model C from the cluster
      Recover 130 GB on machine-2
      Verified backup available

    Remove serving copies of Model A
      Recover 85 GB on machine-2
      Original files remain available

    Clear 2 unfinished copies of Model B
      machine-2 · Space to recover is unknown

  Protected or unavailable

    Model D     Serving copies are protected
    Model E     Used by a running service

  Back
```

Sort eligible choices by estimated space recovered, largest first.
List unknown amounts last and exclude them from numeric totals.
Label lower bounds and distinguish a measured zero from an unknown amount.
For unfinished copies, show the recorded count even when the size is unknown.

Identify affected machines, remaining files, dependencies and recovery requirements.
Show backup availability and verification. Explain why an operation is blocked.
Apply the [file selection rules](#file-selection-and-operation-scope) to every preview.

Offer **Back up first, then remove** when the existing plan supports it.
If the requested backup fails or remains incomplete, report progress and delete nothing.
After success, refresh the evidence and rebuild the removal plan.
Require new approval if the consequences change.

#### Distinct removal operations

| Action | Effect |
| --- | --- |
| Clear unfinished copies | Remove only recorded unfinished copies. Refuse a preview that includes a completed copy. |
| Remove serving copies | Check all file sets for the selected recipe. Keep originals and files still in use by other recipes. |
| Remove original files | Remove the selected registered file set's originals, subject to existing checks. |
| Remove model from cluster | Remove eligible serving copies and original files. |
| Remove files without a recipe | Remove eligible files associated with their manifest. |
| Remove protection | Permit future removal. This does not delete files. |

Never offer deletion of unregistered files. Never delete archives.
Keep backup optional where the existing operation permits removal without one.
Warn users about the recovery consequences.

### 7.4 Move model files

Support moving original files to another eligible machine and relieving a
machine with less than its configured disk reserve. Show the source,
destination, size, available capacity, and remaining dependencies.
Apply the existing verification and movement safeguards.

### 7.5 File inventory

Provide the existing detailed file inventory as a normal Storage destination.
Use the [file selection rules](#file-selection-and-operation-scope) for each operation.

Show the model and revision, original file location, serving copy locations,
related specs, registration status, protection status, and eligible cleanup actions.

Show when releasing a recipe's reference leaves a shared copy on the machine.

### 7.6 Archives

```text
Home › Storage › Archives

  Archive location
  /configured/archive/path

  › Back up a model…
    Restore a model…
    Verify backups…

    Archive location…

    Back
```

#### Backup workflow

```text
Select model
  → Review required file sets
  → Review backup plan
  → Confirm
  → Show result
  → Verify backup / Manage model
```

#### Restore workflow

```text
Select catalog spec
  → Select required archived files
  → Select destination machine
  → Review restore plan
  → Confirm
  → Show result
  → Prepare model / Inspect files
```

Support recovery of catalog models after controller record loss through the
existing archive lookup capabilities. Do not require an old local backup
receipt when the existing restore operation can locate the files.

#### Missing archive configuration

```text
Archives are not configured.

    Set archive location…
  › Back
```

Return users to the operation they originally selected after configuration.
Revalidate the operation. Never resume a pending file change automatically.
Use the same archive editor under Cluster settings.

## 8. Cluster

Use Cluster to manage machine membership, connectivity, infrastructure health,
and configuration.

```text
Home › Cluster

  › Check cluster health
    Run diagnostics
    Review detected changes…

    Manage machines…
    Settings…

    Forget this cluster…

    Back
```

### 8.1 Check cluster health

Preserve the existing comprehensive check. The report covers saved membership,
machine availability, newly detected machines, cluster network links, SSH
identities, host prerequisites, running services, and storage, where applicable.

```text
  Review detected changes…
  Show report again
  Check again
  Back
```

**Show report again** reopens the captured report. **Check again** performs
a new live check.

### 8.2 Review detected changes

| Situation | Available response |
| --- | --- |
| A machine is temporarily unavailable | Keep it in the saved cluster. |
| A machine was permanently removed | Save the cluster without that machine. |
| A valid new configuration exists | Review and save the configuration. |
| Observations are incomplete | Check again. |
| Serving can proceed safely | Continue with the saved cluster. |
| A running service prevents an eligible change | Review the named service and required stop. |

Only the existing eligible serving workflow may offer the combined stop,
save, and continue route. Keep separate authorizations for consequential
operations. Never stop services during a preparation-only workflow.

### 8.3 Manage machines

```text
Home › Cluster › Manage machines

  › Show saved machines
    Check machines and network
    Discover machines…
    Look for a machine by address…

    Review membership changes…

    Check SSH identities
    Record SSH identities…

    Run guided setup…

    Back
```

Move these controls from Help → Advanced to Cluster.
Preserve the discovery review workflow.

```text
Review discovered machines

  Continue to membership review
  Add a hostname or IP address…
  Remove an added address…
  Retry discovery
  Machine still missing? SSH help
  Back
```

Entering an address adds a discovery candidate. It does not establish
membership or trust.

### 8.4 Guided cluster setup

```text
Set up this cluster

  Step 1 of 5    Identify this machine
  Step 2 of 5    Discover and review machines
  Step 3 of 5    Check machine requirements
  Step 4 of 5    Review and save membership
  Step 5 of 5    Review and record SSH identities
```

SSH identities identify the remote machines that Pulsar trusts.
Preserve explicit fingerprint review, confirmation, and verification.

On completion or cancellation, reread the [saved setup state](#21-home--before-cluster-setup).
If the user cancels before saving new membership, leave the previous state intact.
With no saved membership, start setup again on the next attempt.
After saving, reuse confirmed membership for **Complete SSH setup…** when required.
Offer archive configuration as an optional follow-up.

### 8.5 Settings

```text
Home › Cluster › Settings

  Archive location…
  API key information

  Back
```

#### Archive location

- Display the effective location.
- Explain any environment override.
- Set an existing valid directory.
- Allow users to correct an invalid path.
- Disable archive use without deleting archive contents.

#### API key information

Show the existing configuration source and its effect on future launches.
Distinguish that configuration from the authentication requirements of a
running service. Do not collect or display secret values.

### 8.6 Forget this cluster

Keep this action at the bottom, visually separated.

- Identify the saved cluster before confirmation.
- Explain which local records Pulsar will remove.
- Explain which machine resources remain.
- Preserve the existing private backup behavior.
- Default to cancellation.

After completion, reevaluate setup state and display the correct Home menu.

## 9. Help and troubleshooting

Use Help to explain Pulsar and help users resolve problems.

```text
Home › Help and troubleshooting

  › Diagnose startup problems…
    Run diagnostics

    How serving works
    Glossary
    Status labels
    Command reference

    Back
```

Before setup, expose only the applicable diagnostics and documentation.
Remove **Advanced: single operations** from Help after relocating its controls.

### 9.1 Diagnose startup problems

```text
Home › Help and troubleshooting › Diagnose startup problems

  Model       Model A
  Machines    machine-1

  Startup checks

  ✓ Cluster configuration
  ✓ SSH access
  ✓ Serving image
  ✗ Model files missing

  Recommended action
  Restore the missing model files.

    Restore files…
    Download files…
    Check again
    Review serving plan…

  › Back
```

Preserve the selected spec ID and machine placement across diagnosis and recovery.
Use the same diagnosis workflow from Help, the selected catalog spec, the
serving plan, and a failed start.

### 9.2 Diagnostic recovery actions

Show remedies according to the actual failure.

| Detected problem | Recovery route |
| --- | --- |
| Invalid membership | Manage machines |
| Network failure | Check machines and network |
| SSH problem | Check or record SSH identities |
| Host prerequisites | Run diagnostics |
| Missing original files | Download or restore files |
| Missing serving copies | Prepare serving copies |
| Missing serving image | Stage serving image |
| Conflicting service | Inspect or stop the named service |
| Ambiguous inventory | Detailed inventory |
| Failed container | View logs |
| Unclear startup failure | Repeat startup checks with full diagnostics |
| Corrected problem | Check again or review serving plan |

Offer a memory-warning retry only after Start refuses solely because of that warning.
A dry run or diagnostic result cannot authorize it. Insufficient memory or any other blocker prevents the retry.
Require explicit acknowledgment for one retry with the same spec and ordered machines.
Never preselect the override. Discard the acknowledgment after that attempt or a plan change. It grants no other permission.
Require a separate choice to restart a previous service.
Apply the [safe recovery defaults](#11-workflow-continuity-and-recovery) in both guided and catalog workflows.

## 10. Navigation and interaction specification

### 10.1 Keyboard behavior

| Key | Behavior |
| --- | --- |
| `↑` / `↓` | Move the selection. |
| `Enter` | Select the highlighted action. |
| `Esc` | Return one level or cancel the current input. |
| `Esc` at Home | Exit Pulsar. |
| `q` | Close a report viewer. |
| `/` | Search within a supported report viewer. |
| `Ctrl+C` | Interrupt according to existing command and signal handling. |

Preserve exit status `130` for interrupted menu prompts.
Do not introduce global shortcuts that interfere with text entry or report navigation.

### 10.2 Back and Home

- Include a visible **Back** action on every ordinary submenu.
- Make Esc and Back equivalent on menu screens.
- Offer **Home** on deeply nested screens, generally from the third submenu onward.
- Exclude Home from active execution and confirmation prompts.
- Return to the actual calling screen after a shortcut.
- Preserve the selected item, position, and filters.

A user can reach a recipe through a running service.

```text
Running services
  → Model A
    → Open in catalog
      → View recipe
```

Back follows the original route in reverse, without redirecting the user
to the Models hierarchy.

```text
View recipe
  → Model A catalog screen
    → Model A running service
      → Running services
```

### 10.3 Screen titles

Show a location path on ordinary screens.

```text
Home › Models › Browse catalog › Model A
```

On narrow terminals, shorten the path while retaining the current screen and selected object.

```text
… › Browse catalog › Model A
```

### 10.4 Menu grouping

Use this general order.

1. Recommended or frequent actions.
2. Inspection and information.
3. Related management operations.
4. Destructive operations.
5. Back and Home.

Use blank lines to distinguish groups. Keep destructive actions visually separate.

### 10.5 Terminology

Use consistent language across normal navigation, hints, documentation, and results.
Follow the [Pulsar glossary](OPERATIONS.md#terms) for spec and recipe.

| Term or existing label | Wording and usage in the TUI |
| --- | --- |
| Spec | Use **spec** for the serving specification the operator selects. Identify it by its spec ID. |
| Recipe | Use **recipe** for the spec's execution configuration, including the image, engine arguments, container settings, and hardware geometry. |
| Node | Machine |
| Topology | Cluster machines and network |
| Fabric | Cluster network |
| Home | Original model files |
| Snapshot | File set |
| Pin | Protect serving copies |
| Unpin | Remove protection |
| Purge | Remove serving copies |
| Remove home | Remove original files |
| Acquire | Download files |
| Archive | Backup, when describing the operation |
| Observe | Verify running service |
| Look again | Refresh services, models, or storage |
| Check it now | Check health |
| Go ahead | Name the operation |
| What the words mean | Glossary |
| What the labels mean | Status labels |

Retain technical terms where useful in Advanced operations, diagnostic reports,
and command equivalents.

### 10.6 Saved and live information

Every observation should communicate its reliability.

| Display | Meaning |
| --- | --- |
| Running · checked just now | A recent live check confirmed the service. |
| Running at last check · 2 hours ago | Saved service observation. |
| Files prepared · checked yesterday | Saved file verification. |
| Backup found | Pulsar has evidence that a backup exists. |
| Backup verified · yesterday | A verification established its integrity at that time. |
| Not checked | No applicable check has run. |
| Unknown | Current information is inconclusive. |
| Unavailable | Pulsar could not obtain the information. |
| Partial results | Some machines supplied information. |

Do not use an old successful file check as proof that startup will succeed now.
Do not use color as the only indicator of state.

### 10.7 Forms and input

- Identify the current step.
- Explain the expected input.
- Validate the current field.
- Preserve previously valid fields.
- Return to the invalid field after an error.
- Allow users to move back.
- Provide cancellation of the entire workflow.
- Discard dependent previews when earlier values change.

### 10.8 Reports and long output

Use the existing report viewer for long reports.
After closing a report, return to the associated action screen.

Offer **Show report again** or **Show plan again** when the underlying
information is still available. Reopening a captured report must not trigger
new machine checks.

Avoid unnecessary **Press Enter to continue** prompts. Retain them when
immediate navigation would conceal important output.

### 10.9 Confirmation screens

Keep the decision and its consequences together.

```text
Confirm removal

  Model            Model A
  Machine          machine-2
  Remove           Serving copies
  Recover          85 GB
  Original files   Kept
  Backup           Verified yesterday

  › Cancel
    Remove serving copies

    Show full plan
```

Keep a concise summary above the choices, including on small terminals.
Identify the action, target, machines, changes and retained resources.
Keep these details visible together with the selected **Cancel** or **No**.

Remove hints and blank lines first. Move long paths and details to the full
preview. Keep similar names distinguishable without color.
After closing the viewer or resizing the terminal, redraw the summary and
restore the safe default. If essential details cannot fit together, disable
approval and explain why.

For example, the short view at 80 × 12 can show the same decision in fewer rows.

```text
Remove serving copies of Model A on machine-2?
  Recover 85 GB. Keep original files and backup.
  Backup verified yesterday.

  › Cancel
    Remove serving copies
    Show full plan
```

## 11. Workflow continuity and recovery

Keep the user close to the task they are trying to complete.

On every recovery screen, select **Back**, **Cancel** or **No** by default.
This rule takes precedence over restoring the previous cursor position.
Pressing Enter on the default, Esc or Ctrl+C must never retry, restart or accept an override.
Preserve exit status `130` for interrupted prompts.

### 11.1 Successful operations

| Completed action | Suggested follow-up actions |
| --- | --- |
| Cluster setup | Check cluster health, Serve a model, Browse catalog |
| Model download | Manage downloaded model, Prepare model when eligible |
| File registration | Review registered files |
| Model restoration | Prepare model, Inspect files |
| Model preparation | Serve model, Inspect files |
| Model start | How to connect, View logs, Open running service |
| Backup | Verify backup, Manage model |
| File movement | Review new location |
| Service stop | Refresh services, Serve another model |
| Archive configuration | Return to the originating archive workflow |
| Corrective action | Check again, Review serving plan |

Follow-up actions require explicit selection. Do not execute them automatically.

### 11.2 Failed operations

A failure screen should answer four questions.

1. What failed?
2. What did Pulsar complete?
3. What remains uncertain?
4. What can the user do next?

```text
Model A could not start.

  Completed
  ✓ Model files prepared
  ✓ Serving image available

  Problem
  Another service occupies machine-1.

    Inspect conflicting service…
    Stop Model B…
    Select another machine…
    Review full report
    Check again

  › Back
```

### 11.3 Interrupted operations

| Interrupted operation | Recommended recovery |
| --- | --- |
| Download | Check model files, then rebuild the download plan. |
| Restore | Inspect files and verify the remaining requirements. |
| Preparation | Check serving copies. |
| Image staging | Check the serving image. |
| Start | Refresh service information. |
| Stop | Refresh service inventory. |
| Storage removal | Refresh file inventory. |
| Switch | Inspect both the original and requested services. |

Do not assume that an interrupted operation changed nothing.
Offer a retry only after the required state is known.
If a failed switch stopped a previous service, preserve the existing eligible
option to start that service again.

### 11.4 Preserve context without preserving authorization

Maintain the selected spec ID, model revision and file manifest, service
identity, machine or ordered machine pair, filters, search, file set, and calling screen.

Do not retain permission to execute an obsolete plan. A material change to
machines, files, service conflicts, or operation consequences requires a new review.

For [stop operations](#55-stop-operations), bind approval to the operation,
saved cluster, exact service set and ordered placement. Compare selected and
effective spec IDs, recorded launch plan IDs and observed container IDs where
available. Require enough evidence to distinguish a replacement under the same
spec ID. If the launch cannot be identified safely, refuse the stop.

Reading recipe details or published results should preserve the existing plan.
An explicit file check that changes the plan's evidence requires revalidation.

After execution, Back returns to the last valid selection screen.
It must never reopen a completed executable plan.

## 12. Complete existing action migration map

The following tables map the interactive actions at the reviewed commit to
their destinations in the approved hierarchy.

### 12.1 Home and existing Advanced hierarchy

| Existing location or action | Destination |
| --- | --- |
| Serve a model | Home → Serve a model |
| Running services | Home → Running services |
| Models and disk space | Split between Models and Storage |
| Cluster | Home → Cluster |
| Help and troubleshooting | Home → Help and troubleshooting |
| Exit | Home → Exit |
| Set up this cluster | Pre-setup Home → Set up this cluster or Complete SSH setup, according to saved membership |
| Start over with invalid configuration | Pre-setup Home → Forget invalid cluster configuration |
| Browse the catalog (read-only) | Pre-setup Home → Browse catalog |
| Advanced → Catalog and storage | Models → Browse catalog |
| Advanced → Model files and disk space | Storage → File inventory |
| Advanced → Live service inventory | Running services → Detailed inventory |
| Advanced → Cluster topology | Cluster → Manage machines |
| Advanced → Cluster topology (read-only) | Pre-setup Home → View saved cluster information |
| Advanced → Archive storage configuration | Storage → Archives → Archive location |
| Advanced: single operations | Remove this grouping after relocating its actions. |

### 12.2 Guided serving operations

| Existing action | Destination |
| --- | --- |
| Select catalog recipe | Serve → Select a model and recipe |
| Select serving machine | Serve → Select machines |
| Select neighboring pair | Serve → Select machines |
| Go ahead | Review plan → Start model, Restart service, or Switch model |
| Get it ready, but do not start | Review plan → Prepare without starting |
| Change | Review plan → Change plan |
| Serve it on another machine | Change plan → Serving machines |
| Select another eligible pair | Change plan → Serving machines |
| Download instead of restoring | Change plan → Download or restore files |
| Restore instead of downloading | Change plan → Download or restore files |
| Keep files on another node | Change plan → Original file location |
| Pull image from registry | Change plan → Serving image source |
| Copy image from this machine | Change plan → Serving image source |
| Details | Review plan → Recipe details |
| Recipe details | Recipe details → View recipe |
| Published results | Recipe details → Published results |
| Compare with another recipe | Recipe details → Compare recipes |
| Serve on the cluster as saved | Review detected changes → Continue with saved cluster |
| Stop, save, then continue | Eligible serving change review |
| Plan again from current state | Recovery → Review updated plan |
| Check files after interruption | Recovery → Check model files |
| Check service after interruption | Recovery → Refresh service information |
| Start previous model again | Failed switch → Restore previous service |
| Acknowledge limited free memory | Eligible memory-warning recovery |
| Cancel | Cancel current plan |

### 12.3 Running services and inventory

| Existing action | Destination |
| --- | --- |
| Select running service | Running services → Service |
| Check it now | Service → Check health |
| How to connect | Service → How to connect |
| Logs | Service → View logs |
| Restart | Service → Restart |
| Switch to another model | Service → Switch to another model |
| Stop | Service → Stop service |
| Stop every service | Running services → Stop all services |
| Look again | Running services → Refresh services |
| Serve a model from empty list | Empty service list → Serve a model |
| Select inventory service | Detailed inventory → Service |
| Detailed status | Detailed inventory → Service → Detailed status |
| Service logs | Detailed inventory → Service → View logs |
| Inventory stop | Detailed inventory → Service → Stop service |
| Open in catalog | Selected service → Open in catalog |
| Refresh inventory | Detailed inventory → Refresh inventory |
| Show full inventory | Detailed inventory → Show full inventory |
| Stop every Pulsar service from inventory | Running services → Stop all services |

### 12.4 Catalog operations

These paths start from the selected catalog spec. **Advanced** means **Advanced operations**.
The identifiers come from [catalog_menu.py](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/model_library/catalog_menu.py#L37-L65).

| Identifier | Existing action | Destination |
| --- | --- | --- |
| `check` | Check now | Verify files → Check model files |
| `acquire` | Download | Advanced → Download files |
| `restore` | Restore | Advanced → Restore files |
| `prepare` | Prepare | Advanced → Prepare serving copies |
| `start` | Start | Advanced → Start only |
| `status` | Live status | Advanced → Live status |
| `observe` | Verify running service | Advanced → Verify running service |
| `logs` | Service logs | Advanced → Service logs |
| `stop` | Stop | Advanced → Stop service |
| `readiness` | Check launch prerequisites | Advanced → Launch options → Check launch prerequisites |
| `image-check` | Check serving image | Advanced → Launch options → Check serving image |
| `image-stage` | Stage serving image | Advanced → Launch options → Stage serving image |
| `audit` | Full file audit | Verify files → Full file audit |
| `move` | Move home | Advanced → Storage and archive → Move original files |
| `archive` | Create archive | Advanced → Storage and archive → Create backup |
| `verify` | Verify archive | Verify files → Verify backup |
| `pin` | Pin prepared copies | Advanced → Storage and archive → Protect serving copies |
| `unpin` | Unpin prepared copies | Advanced → Storage and archive → Remove protection |
| `purge` | Purge prepared copies | Advanced → Storage and archive → Remove serving copies |
| `remove` | Remove home | Advanced → Storage and archive → Remove original files |

The storage submenu also provides shortcuts to Full file audit and Verify backup.
Running services provides routine access to the applicable live service operations.

#### Additional catalog navigation

| Existing action | Destination |
| --- | --- |
| Show details | Catalog spec → View recipe |
| Published results | Catalog spec → Published results |
| Compare catalog specs | Catalog spec → Compare recipes |
| Check running services | Browse catalog → Check running services |
| Model files and disk space | Browse catalog → Check model files on machines |
| What the labels mean | Browse catalog → Status labels |
| Select required snapshot | Applicable operation → Select required file set |
| Pull exact digest | Stage serving image → Pull from registry |
| Copy exact digest | Stage serving image → Copy from this machine |
| Show full blocked preview | Recovery → Show full plan |
| Stop named blocker | Recovery → Stop conflicting service |
| Open inventory from blocked plan | Recovery → Detailed inventory |
| Select recipe for cleanup | File inventory → Select associated spec |

### 12.5 Models and storage plan operations

The storage plan identifiers come from [models_page.py](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/models_page.py#L1380-L1398).

| Identifier | Existing purpose | Destination |
| --- | --- | --- |
| `purge` | Remove prepared copies | Storage → Free up space |
| `clear` | Clear unfinished copies | Storage → Free up space |
| `cluster` | Remove eligible model files from cluster | Storage → Free up space |
| `files` | Remove files without recipe | Storage → Free up space |
| `move` | Move registered model files | Storage → Move model files |
| `move-files` | Move files without recipe | Storage → Move model files |
| `keep` | Protect prepared copies | Models on this cluster → Protect serving copies |
| `unkeep` | Remove protection | Models on this cluster → Remove protection |
| `backup` | Back up catalog model | Storage → Archives → Back up a model |
| `backup-files` | Back up files without recipe | Storage → Archives → Back up a model |
| `check` | Verify catalog model backup | Storage → Archives → Verify backups |
| `check-files` | Verify backup without recipe | Storage → Archives → Verify backups |
| `find` | Register discovered files | Models → Register existing model files |

#### Additional models and storage navigation

| Existing action | Destination |
| --- | --- |
| Storage overview | Storage landing screen |
| `m` Check and manage | Integrated Storage menu |
| Download a model that has no recipe yet | Models → Download a model without a recipe |
| Get a model with a recipe ready to serve | Catalog spec → Prepare without starting |
| Move a model to another node | Storage → Move model files |
| Keep a model on the cluster | Selected local model → Protect serving copies |
| Back up a model to the archive | Storage → Archives → Back up a model |
| Check the archive copies | Storage → Archives → Verify backups |
| Record model files found on the nodes | Models → Register existing model files |
| Look again | Refresh model or storage information |
| Select file destination | Applicable workflow → Destination machine |
| Back up before removal | Removal plan → Back up first, then remove |
| Refresh detailed file inventory | Storage → File inventory → Refresh inventory |

### 12.6 Cluster, configuration, and Help

| Existing action | Destination |
| --- | --- |
| Check the cluster now | Cluster → Check cluster health |
| Review what changed | Cluster → Review detected changes |
| Show the report again | Cluster health → Show report again |
| Check again | Cluster health → Check again |
| Save current cluster | Change review → Save current configuration |
| Keep missing machine | Change review → Keep saved machine |
| Save without missing machines | Change review → Save without missing machines |
| Settings | Cluster → Settings |
| Archive location | Cluster → Settings → Archive location |
| Set archive location | Archive location → Set archive location |
| Disable archives | Archive location → Disable archives |
| API key | Cluster → Settings → API key information |
| Start over: forget this cluster | Cluster → Forget this cluster |
| Show saved membership | Manage machines → Show saved machines |
| Check saved nodes and fabric | Manage machines → Check machines and network |
| Check SSH trust | Manage machines → Check SSH identities |
| Detect cluster candidates | Manage machines → Discover machines |
| First-use setup | Manage machines → Run guided setup |
| Configure membership or add a machine | Manage machines → Review membership changes |
| Enroll SSH trust | Manage machines → Record SSH identities |
| Add hostname or IP | Discovery → Look for a machine by address |
| Remove added address | Discovery → Remove an added address |
| Retry discovery | Discovery → Retry discovery |
| Machine still missing? SSH help | Discovery → SSH help |
| Continue to membership review | Discovery → Review membership |
| Why will a model not start? | Help → Diagnose startup problems |
| Run diagnostics | Help or Cluster → Run diagnostics |
| What the words mean | Help → Glossary |
| What the labels mean | Help → Status labels |
| How serving works | Help → How serving works |
| Command reference | Help → Command reference |

Keep all existing Back, Cancel, retry, confirmation, and applicable failure
recovery branches under the common interaction rules.

## 13. Missing workflows to address

Some gaps require new navigation. Others require coordination between existing
workflows. **P0** identifies requirements for the initial redesign. **P1**
identifies retained improvements that can follow the primary restructuring.

| Priority | Missing or fragmented workflow | Resolution |
| --- | --- | --- |
| P0 | Browse the catalog after setup without opening Advanced | Models → Browse catalog |
| P0 | Find models already present on the cluster | Models → Models on this cluster |
| P0 | Manage machines without navigating through Help | Cluster → Manage machines |
| P0 | Restore a backup through a normal storage workflow | Storage → Archives → Restore a model |
| P0 | Connect immediately after starting a model | Start result → How to connect |
| P0 | Return to a failed operation after fixing its cause | Preserve task context and offer a new check. |
| P0 | Distinguish saved information from current observations | Show observation age and explicit refresh actions. |
| P0 | Separate individual stop and stop-all operations | Use service details and the service list respectively. |
| P1 | Find a recipe in a large catalog | Share search and machine-count filters. |
| P1 | Change machine pairs without restarting serving selection | Change plan → Serving machines |
| P1 | Verify running services through normal navigation | Service → Verify running service |
| P1 | Run a full model integrity audit without knowing Advanced operations | Catalog spec → Verify files |
| P1 | Configure archives while performing a backup or restore | Open the shared archive editor and return. |
| P1 | Recover existing files after controller record loss | Register existing model files |
| P1 | Manage a downloaded model without a recipe | Models on this cluster |
| P1 | Correct a download input without repeating the entire form | Preserve valid fields between steps. |
| P1 | Access storage management without discovering a special key | Integrate management into the Storage landing screen. |
| P0 | Understand a confirmation after reading a long preview | Keep the consequences and safe default visible together. |

### Remaining capability gap

Restoring models without a catalog recipe after losing their local manifest
remains a separate recovery problem. Retain existing command-line capabilities
where applicable. Defer a new interactive manifest recovery system. It requires
additional design beyond navigation.

## 14. User-task assessment matrix

The routes and outcomes define the usability evaluation. Operator performance
remains unmeasured.

| User task | Expected first selection | Successful outcome |
| --- | --- | --- |
| Start a model | Serve a model | Service starts after plan approval. |
| Prepare a model for later | Models or Serve a model | Pulsar prepares required resources without starting. |
| Find available models | Models | Catalog opens without a live cluster check. |
| Compare two recipes offline | Models | Comparison identifies both specs and shows recipe differences without machine probes. |
| Find downloaded models | Models | Cluster model list identifies local files. |
| Download a model without a recipe | Models | Correct revision reaches the selected machine. |
| Refresh saved file information | Models | Selected spec receives an updated observation. |
| Perform a full file audit | Models | User finds the audit without Advanced operations. |
| Identify the running model | Running services | Current service and machines are visible. |
| Find an API endpoint | Running services | Connection instructions are available. |
| Check API health | Running services | Current health result appears. |
| Verify the deployed service | Running services | Pulsar checks the recipe, containers, and files against the recorded effective spec. |
| Read service logs | Running services | Correct service logs appear. |
| Restart one service | Running services | Selected placement remains correct. |
| Stop one service | Running services | Only the selected service stops. |
| Stop all services | Running services | Confirmation identifies every affected service. |
| Find a full disk | Storage | Machine usage and reserve are visible. |
| Free disk space safely | Storage | Preview identifies files removed and retained. |
| Move a model | Storage | Original files reach an eligible destination. |
| Create a backup | Storage | Backup completes and users can verify it. |
| Restore a backup | Storage | Files reach the selected machine. |
| Register recovered files | Models | Existing files register after validation. |
| Add a machine | Cluster | Discovery and membership review complete. |
| Investigate a missing machine | Cluster | Health check and discovery provide recovery choices. |
| Configure an archive location | Cluster or Storage | The same editor updates the effective configuration. |
| Investigate startup failure | Help and troubleshooting | Diagnosis identifies a corrective action. |
| Resume after an interrupted download | Models | Verify retained files and request only missing or invalid files. |
| Discard an unfinished download | Models | An independent review protects unrelated files. |
| Recover from a failed switch | Running services or failure screen | User can inspect and restore an eligible service. |

### Usability targets

Evaluate the following targets with representative operators.

- At least **90%** of assigned tasks should reach the correct destination.
- At least **80%** should begin with an appropriate Home selection.
- No participant should select Stop all services while attempting to stop one service.
- Routine tasks should require no knowledge of Advanced operations.
- Users should correctly identify retained and removed files before approving deletion.

## 15. Implementation requirements

Reuse the existing Bash, Python, and Gum architecture. Implement the redesign
incrementally without new dependencies.

### 15.1 Retain existing operational code

Reuse the serving planner, service inventory, ownership checks, model catalog,
storage planner, archive operations, cluster discovery and enrollment,
diagnostics, saved observations, terminal formatting utilities, and background
storage collection.

### 15.2 Share common screens

Use one implementation for screens with several entry points. This keeps
validation and confirmation behavior consistent.

| Shared screen | Entry points |
| --- | --- |
| Recipe selection | Serve, Models, Startup diagnosis |
| Recipe details | Serve, Models, Running services |
| Machine selection | Serve, Startup diagnosis, applicable file operations |
| Serving plan | Serve, Models, Running services, Recovery |
| Archive location | Storage, Cluster settings, Archive recovery |
| Diagnostics | Cluster, Help, Startup recovery |
| Service details | Running services, Serving result, Recovery |
| File registration | Models, Storage warning |
| Model management | Models, Download result, Registration result |

### 15.3 Use stable action identifiers

Dispatch the selected action through its internal identifier. Examples include
`serve`, `services`, `models`, `storage`, `cluster`, and `help`.
Use labels for presentation. This allows wording changes without breaking
operation selection or tests of execution behavior.

### 15.4 Preserve command-line compatibility

Retain the existing public command interfaces, including the following entry points.

```bash
./pulsar
./pulsar models
./pulsar models menu
./pulsar models menu --read-only
./pulsar models files
./pulsar inventory menu
./pulsar topology menu
./pulsar configure archive-root menu
```

Preserve noninteractive commands, JSON output, exit codes, signal handling,
behavior when Gum is unavailable, and applicable **Same as** command equivalents.
Keep existing configuration and saved-record formats. Do not require migration.

### 15.5 Scope of this redesign

The following capabilities remain outside the navigation redesign.

- A new TUI framework.
- A replacement service-state caching system.
- New persistent user preference storage.
- Automatic machine enrollment.
- Automatic SSH trust.
- Automatic destructive cleanup.
- Archive deletion.
- Recipe authoring and experimental trial management.
- New backend recovery capabilities for missing manifests.

## 16. Acceptance tests

Use these cases when testing the corresponding requirements below.

- **NAV-02, DATA-01, SAFE-08** — Cancel setup before saving membership. Repeat after saving but before recording SSH trust.
  Check Home after each cancellation, completed setup and Forget. Check invalid membership separately.
  Verify that Home sends no probes.
- **SAFE-01, ACT-10** — In guided and catalog recovery, test Enter on the default, Esc and Ctrl+C.
  Repeat with and without a previous stop. Verify one deliberate memory-warning retry and no inherited permission.
- **SAFE-03, SAFE-04** — Simulate partial inventory even when the inventory command succeeds.
  For both stop actions, verify that the menu holds no lifecycle lock during dispatch.
  Check that the stop operation acquires the lock once and holds it from comparison through removal.
  Verify release on success, refusal and failure before any new prompt.
  Change membership, service set, machine order or launch identity between approval and execution.
  Verify zero removals on a mismatch, including a replacement under the same spec ID.
  Add a container after the final check and verify that it survives.
- **SAFE-06, SAFE-07, DATA-05** — Enter through each file set of a two-set recipe.
  Test a protected set and a shared copy. Verify that a failed or incomplete backup prevents the requested removal.
  Refuse any attempt to clear a completed copy as unfinished.
  Check order and totals with positive, zero and unknown estimates.

### 16.1 Navigation

| ID | Acceptance requirement |
| --- | --- |
| NAV-01 | Configured Home contains the six approved destinations and Exit. |
| NAV-02 | Home follows the four saved states in §2.1. Before setup it offers only applicable setup, inspection and Help actions. |
| NAV-03 | Every ordinary submenu provides Back. |
| NAV-04 | Esc returns one level from an ordinary submenu. |
| NAV-05 | Cross-menu shortcuts return to the actual caller. |
| NAV-06 | The selected spec ID and filters survive a return from details or comparison. |
| NAV-07 | Running services displays a list when exactly one service exists. |
| NAV-08 | Help contains no unrelated operational hierarchy. |
| NAV-09 | Storage management requires no special navigation key. |
| NAV-10 | Completed operations cannot execute again through Back. |

### 16.2 Functional parity

| ID | Acceptance requirement |
| --- | --- |
| ACT-01 | All 20 existing catalog operation identifiers remain reachable. |
| ACT-02 | All 13 existing storage plan identifiers remain reachable. |
| ACT-03 | Existing cluster management operations remain accessible. |
| ACT-04 | Existing service inventory operations remain accessible. |
| ACT-05 | Existing individual image and launch operations remain accessible. |
| ACT-06 | Comparison and published results work before setup. Results stay with the selected catalog spec, even when a service runs a modified recipe. |
| ACT-07 | Eligible models without recipes retain their management operations. |
| ACT-08 | Guided preparation never starts or stops a service. |
| ACT-09 | Direct command-line interfaces retain compatible behavior. |
| ACT-10 | Existing startup and interruption recovery branches remain reachable. |

### 16.3 Safety

| ID | Acceptance requirement |
| --- | --- |
| SAFE-01 | Every consequential confirmation defaults to Cancel or No. Recovery defaults never execute a change. |
| SAFE-02 | An individual service screen cannot invoke Stop all services. |
| SAFE-03 | A stop confirmation identifies every affected service and machine. Incomplete required inventory prevents dispatch. |
| SAFE-04 | Changed consequences invalidate approval. The stop operation enforces the approved targets under the lifecycle lock. |
| SAFE-05 | Missing inventory cannot appear as an empty cluster. |
| SAFE-06 | Cleanup checks protection and dependencies across all affected file sets. |
| SAFE-07 | A removal preview distinguishes retained files, released references and deleted files for every affected spec and file set. |
| SAFE-08 | SSH enrollment requires explicit identity review. |
| SAFE-09 | API key information never exposes secret values. |
| SAFE-10 | Image staging never changes its source silently. |
| SAFE-11 | Interrupted operations do not report unverified success. |
| SAFE-12 | An unavailable machine cannot produce an unsafe storage plan. |

### 16.4 Information and recovery

| ID | Acceptance requirement |
| --- | --- |
| DATA-01 | Home uses saved observations without initiating new checks. |
| DATA-02 | Catalog browsing initiates no live machine checks. |
| DATA-03 | Search and filtering initiate no live checks. |
| DATA-04 | Saved observations display their age. |
| DATA-05 | Unavailable, unknown, partial, and unchecked information remain distinct. List unknown amounts last and exclude them from totals. |
| DATA-06 | Show report again reuses captured information. |
| DATA-07 | Check again performs a new check. |
| DATA-08 | A corrected startup problem returns to the same spec and placement. |
| DATA-09 | Archive configuration returns to the originating workflow. |
| DATA-10 | Disappearing models and services return users to a valid refreshed list. |

### 16.5 Terminal compatibility

Test the screens using simulated terminal dimensions.

| Terminal size | Expected behavior |
| --- | --- |
| `120 × 40` | Full descriptions, summaries, and grouped menus. |
| `80 × 24` | Standard interactive layout. |
| `44 × 24` | Compact descriptions and wrapped content. |
| `32 × 24` | Keep essential actions distinct. Without color, users can distinguish **Download a model without a recipe** from **Register existing model files**. |
| `80 × 12` | After paging or resizing, the target, machine, consequences and safe default remain visible together. Choices remain reachable by scrolling. |

Also test long model and machine names, similar recipe names, large catalogs,
output without color, unavailable machines, and empty catalogs and service lists.
Cover partial inventories, interrupted operations, narrow confirmation screens,
missing Gum, and noninteractive execution.

Update the existing menu coverage and vocabulary tests to reflect the new
hierarchy. Preserve their enforcement of menu coverage and user-facing terminology.

## 17. Recommended implementation sequence

| Phase | Work | Completion condition |
| --- | --- | --- |
| **1. Navigation foundation** | Home by saved state, Models and Storage separation, Back behavior, screen paths, shared confirmations | All existing operations remain reachable. Confirmations keep consequences visible and recovery defaults are safe. |
| **2. Models and Storage** | Catalog promotion, local models, integrated storage menu, archives, registration | Model and storage tasks work without the old Advanced hierarchy. |
| **3. Services and serving** | Consistent service list, service details, plan labels, machine selection, post-start actions | Operators can start, use, inspect, and stop services through consistent screens. |
| **4. Cluster and recovery** | Machine management, setup progress, diagnostic shortcuts, context-preserving recovery | Operators can resolve common problems without restarting their workflows. |
| **5. Validation and documentation** | Terminal layouts, menu coverage, compatibility, safety tests, operator evaluation, documentation | Acceptance requirements pass and documentation matches the interface. |

Preserve working command-line behavior and operational safeguards in every
phase. Check each affected requirement when its route changes.
Verify stop enforcement before moving the first stop control, even if it moves before Phase 3.
Keep each previous route until its replacement passes the applicable checks.

## 18. Verification of the specification

The following counts come from static inspection of the reviewed commit.
They describe the source inventory and migration coverage at that commit.
These counts measure neither runtime behavior nor operator task completion.

| Verification | Result |
| --- | --- |
| Existing interactive menu call sites examined | 53 |
| Distinct script and menu-title combinations | 37 |
| Existing menu classifications accounted for | 37 of 37 |
| Catalog operation identifiers mapped | 20 of 20 |
| Storage plan identifiers mapped | 13 of 13 |
| Existing Advanced entry points relocated after setup | 5 of 5 in the design |

Primary sources at the reviewed commit include the following files.

- [Home and Help implementation](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/home.sh)
- [Serving workflow](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/serve-menu.sh)
- [Running services](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/services-menu.sh)
- [Models and storage](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/models-menu.sh)
- [Detailed catalog operations](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/model-storage.sh)
- [Cluster management](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/scripts/cluster-menu.sh)
- [Existing menu coverage tests](https://github.com/luisefigueroa/pulsar-inference-stack/blob/bd057502001356176f3496f36b8d81731b569392/tests/test_cluster_menu.py#L404-L470)

## 19. Approved navigation decisions

1. Keep the six primary destinations.
2. Separate Models from Storage.
3. Promote catalog browsing to normal navigation.
4. Move operational controls out of Help.
5. Make Running services the central location for deployed models.
6. Preserve user context through related workflows and failure recovery.
7. Retain precise individual operations under the selected catalog spec.
8. Make data freshness and operational consequences visible.
