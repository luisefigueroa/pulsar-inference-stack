# Operate the inference stack

Start with the [README walkthrough](../README.md#serve-a-catalog-recipe) for the
short path from a fresh checkout to a service. This guide explains each task,
its prerequisites, and what to inspect when it cannot complete. Run commands
from the Stack checkout; replace angle-bracket placeholders before using them.

## Contents

- [Installation prerequisites](#installation-prerequisites)
- [Terms](#terms)
- [Catalog labels](#catalog-labels)
- [Configure topology and storage](#configure-topology-and-storage)
- [Browse and check](#browse-and-check)
- [Obtain, prepare and start](#obtain-prepare-and-start)
  - [Controller jobs](#controller-jobs)
  - [Review a Flare installation](#review-a-flare-installation)
  - [Recipe identity and deployment settings](#recipe-identity-and-deployment-settings)
- [Send your first API request](#send-your-first-api-request)
- [Inspect a running service](#inspect-a-running-service)
- [Use Pulsar from an agent](#use-pulsar-from-an-agent)
- [Move, archive and restore](#move-archive-and-restore)
- [Stop and reclaim storage](#stop-and-reclaim-storage)
- [Troubleshooting](#troubleshooting)
- [Menu reference](#menu-reference)
- [Verify model files](#verify-model-files)
- [Output and messages](#output-and-messages)
- [Historical specs and current observations](#historical-specs-and-current-observations)
- [Recipes requiring a draft checkpoint](#recipes-requiring-a-draft-checkpoint)
- [Maintainer experiments and migration](#maintainer-experiments-and-migration)

## Installation prerequisites

Run commands from the public Stack checkout on the controller machine. The
[README walkthrough](../README.md#serve-a-catalog-recipe) starts with obtaining
that checkout. Catalog browsing and document commands need no configured cluster.

| Where | Required tools and access |
| --- | --- |
| Controller | Python 3.11 or newer, Bash, Git, util-linux `flock`, and curl for service checks and requests |
| Serving nodes | Python 3.11 or newer, Bash, util-linux `flock`, NVIDIA DGX Spark GB10, Docker with NVIDIA GPU access, and node-local storage for homes and prepared copies |
| Inter-node operations | OpenSSH, rsync, iproute2, working key-based SSH login, and confirmed control and RoCE endpoints as required by the recipe |
| Node receiving a download | A modern `hf` CLI and local Hub authentication when the source requires it |

For a frozen Flare spec, also check the [four-node installation requirements](#review-a-flare-installation).
Pulsar enrolls SSH host identities. You must set up key-based login on each peer.
Choose a recipe whose hardware geometry matches the available confirmed nodes.
Inspect storage with `./pulsar model budget` after setup and with each operation's
preview before copying files.

`./pulsar doctor` checks these prerequisites on this machine and on every
confirmed node, each in its node's section: Python 3.11 or newer, `flock`,
`rsync`, and the `hf` CLI. A missing Python 3.11, `flock` or `rsync` is a
blocking issue. It finds `hf` as Download does: `hf` on the login user's
`PATH`, else `~/.hf-cli/venv/bin/hf`. It then asks the Hub, once and with a
short timeout, whether that node's own `hf` login is accepted, using the
Python of that `hf` installation; nothing is forwarded between nodes. `hf`
matters only on a node that receives a download, so every `hf` finding is a
warning that says what it affects, never a blocking issue. Without a usable
`hf` (missing, only the older `huggingface-cli`, unable to load its library,
or lacking what Download uses), models cannot be downloaded to that node; it
can still serve and hold prepared copies, and the row names the fix. Without
a login, public models still download; `hf auth login` on that node adds one.
A login the Hub rejected may make downloads to that node fail until you log in
there again. A Hub that cannot be reached is reported as not checked, never as
failed. The rows never print the token or the account name. These facts are
only reported: they never decide whether a machine can be a member, and
discovery, `topology check` and start never contact the Hub. Pulsar installs
nothing.

### Interactive and noninteractive commands

Menus and confirmation prompts draw with Gum: the repository bundles it for the
arm64 Linux nodes (`third_party/gum/`); elsewhere install `gum` from the
package manager or point `GUM_BIN` at it. `NO_COLOR` or
`PULSAR_COLOR=never` draws them without color; see
[output and messages](#output-and-messages) for text styles. A menu lists every option on one
page when the terminal has room for it, and its labels use the whole row after
the cursor. A repeated label gets a numbered suffix such as `(2)`.
A long choice wraps and takes one cursor stop. If it exceeds a page,
`…` marks the omitted middle so you can still see the action and the ending.
The catalog's spec list gives each spec several lines and one cursor stop; when the
specs do not fit, it pages so the menu title stays on screen, into pages of
even length that each start with a model's name where the models allow it. A
key line under the menu title reads `↑/↓ move · enter choose · esc back`; on
the home menu Esc exits.

A Yes or No confirmation shows the whole question with the two answers.
Resizing the terminal resets the selection to **No**. If the question
cannot fit, Pulsar declines the action. Enlarge the terminal and try again.

Without Gum or an interactive terminal, a menu lists the equivalent
commands and exits with status 2. Each line shows a `./pulsar …` command
and a `#` comment that explains the action. A command that would ask for
confirmation names its `--yes` form. `pulsar models` without a subcommand shows the catalog list instead, with
a warning when the terminal lacks Gum. Diagnostic output reports missing prerequisites instead of silently
choosing other tools or transport.

### Storage locations

Operator overrides `PULSAR_HOME_ROOT` and `PULSAR_HOT_ROOT` select storage roots;
a spec's deployment-overlay `cache_root` selects its home acquisition root.
Default roots are under each node user's `.cache/pulsar-inference-stack/`.
Known homes remain explicit records, including homes created with another
root. Changing a configured path does not migrate existing files. Use a shared
controller state directory for one cluster; contribution worktrees do not
operate serving resources.

Live homes and prepared copies must be on node-local serving storage. Runtime
checks reject known network filesystems such as NFS for those paths. Recovery
archives may use the operator's mounted storage; archive configuration never
prescribes mount options or claims failure-domain independence. Archive locations
must not overlap directories managed as removable homes or prepared copies.

## Terms

Commands and guides use these terms. Public flags, environment variables,
JSON fields, and container labels retain their existing names. The menu's
**Help and troubleshooting… → Glossary** and `./pulsar help terms` show this table.

| Term | Meaning |
| --- | --- |
| spec | The serving specification you select: a catalog spec published under `releases/`, or a candidate passed with `--spec-file`. Shown as its spec ID or a 12-character prefix. |
| recipe | The spec's execution configuration includes the model files, image, engine settings, container and geometry. Changing that configuration produces a modified recipe. |
| model files | The model's bytes, verified against the spec's snapshot manifest. |
| snapshot | An exact set of model files from one model commit. Its manifest lists the files, sizes, and hashes used to verify that set. |
| home | The one verified source copy of a snapshot, on a confirmed member. |
| prepared copies | The per-rank copies or bindings that serving reads. |
| pin | Protection of prepared copies from purge, until they are unpinned. |
| serving image | The recipe's container image, identified by its exact digest. Image command output calls it the pinned image. |
| service | The model server Pulsar started for a spec: one container per rank, answering requests at its API URL. |
| archive, archive location | The verified recovery copy, and the directory that holds archives. |
| node | A confirmed machine, named by its hostname. |
| rank | A serving slot in the spec's geometry, always shown with its node, such as `spark-2 (rank 1)`. |
| controller | The machine that runs `./pulsar` from this checkout and keeps its saved records. It may also be a node. |
| service inventory | A record of the services, containers and memory that `./pulsar inventory` observed on each machine. Home shows the age of the last saved inventory. Running services… and Check cluster health save a new one. |
| storage budget | The free space, reserve, Pulsar files and room for copies that `./pulsar model budget` observed on each machine. Home shows the age of the last saved budget. Storage… and Check cluster health can save a new budget. |
| membership | The nodes you confirmed for this checkout and saved. A saved node may not be reachable now; `./pulsar topology check` tests each one. |
| changes noticed | The machines, addresses and links that differed from saved membership at the last discovery. Check cluster health saves its findings alongside the discovery results. Cluster… → Review detected changes… shows the differences. Membership changes only after confirmation. |
| SSH trust | The SSH host identities Pulsar records for each member after you confirm them. Pulsar does not install login keys; key-based SSH login must already work. |
| fabric | The RoCE (RDMA) links between nodes, which multi-node recipes need. `./pulsar topology check` tests every pair of cabled nodes. |
| full mesh | A cluster in which every node connects directly to every other node. Three machines in a loop form a full mesh. Multi-node vLLM recipes use the first nodes in saved order or the nodes you name with `--placement-nodes`. |
| ring | A closed loop of four or more nodes. Each node connects directly to two neighbours. Pulsar saves the nodes in cable order. Copies to other nodes pass through neighbours. A one-node recipe can use any prepared node. A two-node recipe uses neighbours. Larger vLLM recipes need `NCCL_ALGO=Ring` and the whole loop in cable order. Flare requires exactly four nodes in saved order. |
| cable | One physical connection between two neighbours. On a ring each cable carries two links. |
| neighbour | A node at the other end of one of this node's cables. |

## Catalog labels

The catalog list, a spec's frame and `./pulsar models list` describe each spec
with these words; the **Model files and disk space** page and `./pulsar model
files` describe each model's files with the *Model files* rows. The home
screen's status uses the *Cluster*, *Serving*, *Disk* and *Attention* rows, and
the **Cluster…** frame the *Checked*, *Changes* and *Issues* rows.
Each label uses `Field: words`. The field identifies where the label appears.

To read this table, choose **Help and troubleshooting… → Status labels**
or run `./pulsar help labels`. From **Models… → Browse catalog…**, choose
**Status labels**. In the standalone catalog (`./pulsar models menu`),
choose **What the labels mean**. JSON output keeps its own values
(`local_state`, `archive_state`, `state`).

| Label | Meaning |
| --- | --- |
| Files: not checked yet | Pulsar has no saved check of this spec's model files. It does not mean they are missing. Choose **Check now** to look; it only reads the nodes. |
| Files: prepared on every serving node (list: files prepared) | The last saved check found the model files on every node the spec serves from. The age in brackets says when; **Check now** refreshes it. |
| Files: not prepared on every serving node (list: files not prepared) | The last saved check found a serving node without its copy of the files. **Prepare** copies them from the *home*; **Download** comes first when there is no home. |
| Files: the same files are prepared for … on … | Each named node holds other specs' prepared copies of every snapshot this spec requires, and no saved check has found this spec prepared. A node holding only some of them is not named, because **Prepare** would still copy the rest there. Where this spec serves from the named nodes, **Prepare** binds it to those files and copies nothing there; serving nodes without them still receive a copy. A catalog spec is named first where one holds them, and `and … more` counts the rest; a spec this checkout does not publish, for example one an experiment started with `--spec-file`, is only counted, as `outside the catalog`. |
| Files: changed since they were verified (list: files changed) | The last saved check found files that differ from what was verified. **Prepare** replaces them with verified copies. |
| Files: unknown (list: files unknown) | The last check could not see the files, for example because a node was unreachable. Fix the access, then choose **Check now**. |
| Files: checked … ago | How old the saved check is. Files can change after a check; **Check now** replaces it. |
| Files: prepared in this session | **Prepare** finished in this menu session. Prepare saves no check, so the older saved check is shown after it. |
| Archive: not checked yet | No saved check has looked for an *archive* of this spec. Choose **Check now**. Archives are optional. |
| Archive: verified … ago | An archive copy was checked against the files' hashes at that time. **Restore** can rebuild the home from it. |
| Archive: present at last check, not verified | The last check found an archive but did not compare its hashes. **Verify archive** compares them. |
| Archive: not found at last check | The archive location has no copy of this spec's files. **Create archive** makes one if you want a recovery copy. |
| Archive: unavailable at last check | The archive location could not be read, or the copy there was incomplete. Check that the location is reachable. |
| Archive: archive location not configured at last check | No archive location was set. Archives are optional; **Cluster… → Settings… → Archive location…** sets one. |
| Archive: unknown | The last check could not establish anything about the archive. |
| List: not checked yet | The short form of **Files: not checked yet** in the catalog list. |
| List: start unsupported | This Stack cannot start the spec, for example because it needs a serving guard or is a historical schema-1 spec. The spec's **Not shown** line says why. |
| List: candidate, measured or released | The spec's **State**, after the saved state. See the State rows. |
| Running?: not checked here | This menu has not looked for a running *service* of the spec. **Live status** looks. |
| Running?: running, partly running or degraded | A service was seen with all, some, or unhealthy containers. **Live status** shows each node; **Service logs** shows output. |
| Running?: exited containers or stopped containers | The service's containers exist but are not running. **Stop** removes them; model files are kept. |
| Running?: service exists, service seen … ago | A service of this spec was seen by **Live service inventory**; the age says when. |
| Running?: last seen … ago | A service observation older than ten minutes. It may have changed since; **Live status** looks again. |
| Lifecycle: ✓ | That step is done according to saved records: Download → Prepare → Start. The bracketed step is the next one. |
| Lifecycle: files not checked | The files have a home, but no check says whether every serving node is prepared. Choose **Check now**. |
| Lifecycle: not offered here | The files are ready, but this Stack cannot start the spec. See **List: start unsupported**. |
| Lifecycle: running | The service was seen running in this menu session. |
| Cluster: … machines, all answered … ago | Home shows the number of machines and how many answered the last check or discovery. Use **Cluster… → Check cluster health** to check again. |
| Cluster: … of … answered | Some machines did not answer the last check or discovery. When space permits, **Attention** names them. Use **Cluster… → Review detected changes…** to review a membership change. |
| Cluster: not observed | The last check could not tell whether a machine answered. For example, the membership check might have failed to run. **Check cluster health** checks again. |
| Cluster: Not checked | Home has no saved cluster check or discovery for this membership. Choose **Cluster… → Check cluster health**. |
| Cluster: not checked yet | Pulsar has no saved check or discovery for this membership. Choose **Cluster… → Check cluster health** to check each machine. |
| Cluster: not checked since membership was saved | The saved check describes the membership before its last save, so it is not shown as current. **Check cluster health** checks the membership as it is. |
| Cluster: the last discovery did not finish | Discovery stopped before it could compare the machines with saved membership. The report gives the reason. Choose **Check cluster health** to try again. |
| Cluster: issues | The last discovery found changes or could not finish, or a cluster check found a problem. Open **Cluster…** for details. |
| Cluster: saved check unreadable | The saved changes record could not be read. The next **Check cluster health** replaces it. |
| Checked: links verified, links failed | Whether the last check found working RoCE links between every pair of cabled nodes. Failed links name their fix in the check's report. |
| Checked: SSH identities verified, SSH identities did not match | Whether each node presented the SSH identity Pulsar recorded for it at the last check. A mismatch means a reinstalled machine or a changed host key; the report says how to verify and record it again. |
| Checked: SSH identities recorded, SSH identities not recorded | Recorded SSH identities (*SSH trust*) still need verification. For missing identities, choose **Complete SSH setup…** or **Cluster… → Manage machines… → Record SSH identities…**. |
| Changes: none noticed | The last discovery found the machines exactly as saved, with its age. |
| Changes: did not answer | A saved machine did not answer the last discovery. Pulsar cannot tell whether it is down or gone. **Review detected changes…** lets you keep the machine or save the cluster without it. |
| Changes: kept as only down | You chose to keep a node that did not answer. It stays under **Attention** until it answers, and Pulsar asks again only when a later check sees different changes. |
| Changes: found …, not a member | Discovery found a machine that qualifies and is not in saved membership. **Review detected changes…** can add it. A machine with the hostname of a node that did not answer may be that node reinstalled: Pulsar knows a node by its OS machine ID, so it joins as a new node. |
| Changes: answered but cannot be a member | A node in saved membership answered but no longer qualifies, for the reasons given. Fix it on that machine; Pulsar never leaves out a node that answered. |
| Changes: address, links or position changed | A node's control address, its RoCE links or its position in the saved order differs from saved membership. **Review detected changes…** shows old against new before it saves. |
| Changes: cluster shape changed | Discovery found the machines cabled in another shape than saved: for example a full mesh that is now a *ring*, after a machine was added and the cables close the loop. **Review detected changes…** shows the new order around the ring and saves it. |
| Changes: share no link now, are cabled now | Two machines the saved cluster has cabled share no RoCE link now, or two machines that were not cabled are now. On a ring this is a *cable* that is dead or was moved; **Review detected changes…** shows each one, and a machine that answered but no longer fits the cluster blocks the save until its cables are back. |
| Changes: SSH on this machine does not trust it yet | A machine answered, but OpenSSH on this machine does not trust its host key, so Pulsar could not check it. Verify the key with `ssh -o StrictHostKeyChecking=ask HOST`; Pulsar never accepts a host key for you. |
| Issues: … | A blocking issue the last check found on a node, with its fix. Warnings, such as a missing `hf` CLI, are in the check's report, not here. |
| Serve: running on … | The service inventory **Serve a model…** took on entry saw this recipe running on those nodes. Choosing it says there is nothing to do when the machines chosen are the ones it runs on, in that role order. For other machines it says that a recipe runs as one service: **Running services…** → select the service → **Stop service…** first, then serve it there; **Restart…** starts it again where it runs. |
| Serve: ready to start (checked … ago) | The last saved check found its files prepared on every serving node; the age is that check's. The list repeats no check, so an old age is a reason to choose **Check now** in the catalog menu or `./pulsar models check SPEC` first. Its plan is Start alone, after whatever is in the way is stopped. `check time unknown` stands for the age when the saved check's time cannot be read. |
| Serve: needs copying to … · … | Its files are on the cluster, but not on every serving node yet: the plan copies them to that many nodes, about that much in all. A copy already there that still verifies is taken over, not copied again. On a *ring* it names the machines a copy goes to instead of counting them. |
| Serve: needs its files checked | Its files are where it serves, but no saved check has found them prepared. The plan checks and records them; nothing is copied. |
| Serve: ready to start on … (checked … ago) | On a saved *ring*, a recipe on one or two nodes can serve on several machines, so its phrase names the ones it is about: for a one-node recipe the machine saved records name (its home, else a prepared copy); for a two-node recipe this machine and its neighbour at rank 1, which Start uses when no machines are named. Here this saved cluster's records show their copies complete and the last saved check found the files ready. A pair is named in role order, `first + second`: the first serves the API. |
| Serve: needs its files checked on … | On a *ring*: the machines named, chosen as for `ready to start on …`, hold its files, but no saved check has found them prepared, or the copies there were recorded for an earlier saved cluster and must be taken over. The plan checks and records them; nothing is copied. |
| Serve: needs its files checked on … or … | On a *ring*: the machines named first, chosen as for `ready to start on …`, and the other machines or pairs after them are in the same state. Each has a complete copy of its files recorded for this saved cluster, in that role order, and no saved check has found them prepared. A pair is `first + second`: the first serves the API. A one-node recipe names up to two other machines, then how many more; a two-node recipe names one other pair, then how many more. The plan for the machines you choose checks and records the copies; nothing is copied. |
| Serve: copies recorded on … | On a *ring*, when the machines named first are not ready to start and their own copies are not recorded for this saved cluster (only the home, a copy from an earlier saved cluster, or none): saved records of this saved cluster show a complete copy of its files on these other machines, in this role order, and the first of a pair serves the API. `and N more` counts the other machines or pairs. A record is not a check: no saved check has said these copies are ready, and a plan that serves there checks them first. Copies recorded for an earlier saved cluster never count. |
| Serve: needs restoring from its archive | No home (the copy Pulsar keeps) is recorded, and its archive is there: the plan restores the files from it, without the internet. |
| Serve: needs downloading · … | No home is recorded and no archive can restore it: the plan downloads that much from Hugging Face. **Change plan…** on the plan can pick the node it goes to. |
| Serve: needs …; the cluster has … | The recipe serves on more nodes than the cluster has, so it cannot be served here. |
| Serve: needs every machine cabled to every other machine; the cluster is a ring | Each machine in a *ring* connects directly to its two *neighbours*. This recipe requires a direct cable between every pair of serving machines. Start cannot run it here. |
| Serve: needs … cabled in a closed loop; the ring has … | The recipe passes data around a closed loop of its nodes, each cabled to the next and the last to the first: its spec sets `NCCL_ALGO=Ring`. On a *ring* three or more machines form such a loop only when they are all of its machines, so a recipe on more than two and fewer than all of them does not start here. |
| Serve: Flare needs the verified four-machine ring in its saved order with two rails per link | Confirm four GB10 nodes in saved ring order. Run `./pulsar flare check --spec ID --check-site` with the full catalog spec ID before serving. |
| Serve: files ready · Flare access and site checks still required | For a Flare catalog entry, a saved file check cannot establish site readiness. Check access, trust and the private API key separately. |
| Serve: size unknown | The recipe's spec file could not be read, so how much would be copied or downloaded is not known. |
| Services: issues, others unknown | A service ran only in part or had a problem. An incomplete inventory leaves other services unknown. Open **Running services…** for details. |
| Services: containers remain | The last inventory found exited or stopped containers. Open **Running services…** to inspect them. |
| Services: Not checked | Home has no saved *service inventory*. Services can still be running. Choose **Running services…** to check the machines. |
| Services: running on … · port … | Each Pulsar *service* in the last saved service inventory, in the words of the **Running?** rows, with the nodes it runs on and its port. The saved inventory holds no API URL; **Running services…** has the details. |
| Services: outside the catalog | A Pulsar-managed service whose spec this checkout does not publish, for example one an experiment started or one started with `--spec-file`. **Running services…** shows it and offers Stop. |
| Services: seen … ago | When the saved service inventory was taken. Past ten minutes the service may have started, stopped or changed since; **Running services…** looks again. |
| Services: exited containers of … remain | No container of that service is running, but its exited or stopped containers are still on the node. **Stop** removes them; model files are kept. |
| Services: none running | Every node answered the last saved service inventory, and none ran a Pulsar service. Exited or stopped containers that remain are named after it. |
| Services: unknown; … not observed | The inventory could not observe a machine or predates its membership. Services there are unknown. |
| Services: saved inventory unreadable | The saved inventory could not be read, so it is left out. **Running services…** replaces it. |
| Services: by the service inventory … ago | The inventory reports the model, state, machines, port and served model name. **Running services…** can reuse the observation for one minute. **Refresh services** requests a new inventory. |
| Services: Not checked. Choose Check health. | From Home, open **Running services…** and select a service. Choose **Check health** to test its API. This requires a confirmed endpoint. |
| Services: Healthy, Did not pass the API health check | The Home service card shows the last health result and its age. A service may still be loading. Select **View logs** to inspect its output. |
| Services: not checked here; choose Check it now | The standalone service card uses **Check it now** to request current status and check the API. |
| Services: from its launch record | The launch record states whether this service needs a key. Changing the key for a future launch leaves running services unchanged. |
| Services: only from … | The API address is a loopback address (`127.0.0.1`), because the service's first node is this machine. It works from that node only; from another machine use an address that reaches it. |
| Services: not in the service inventory; choose Check it now | The inventory did not record the model name for requests. On the standalone card, choose **Check it now** to look for the name. |
| Services: the model name requests use | The served model name: what a client puts in the request's `model` field. **How to connect** shows a first request with it. |
| Services: none: the API accepts requests without a key | The service was started without an API key, according to its launch record. |
| Services: required: requests send the key the service was started with | The service requires the key from its launch. **Cluster… → Settings… → API key information** explains the source for future launches. Pulsar never shows the key. |
| Services: not recorded: add the key header if the service was started with one | The service has no launch record that says whether it needs a key, for example one started before launch records existed. |
| Services: answered /health, did not answer /health | The standalone card shows the result and age of one API health request. Select **Logs** to inspect service output. |
| Services: running, with no API address to ask | Pulsar found a running service but could not establish an API address for the health request. |
| Services: Check it now found no service, Check it now could not tell | The standalone check found no matching service or could not check every machine. Use **Check it now** again before you act. |
| Services: did not answer the service inventory | A node did not answer the inventory, so what runs there is unknown, not absent. Stop and Restart need every node to answer. |
| Services: No Pulsar service is running, No Pulsar service was seen | Every node answered and none runs a Pulsar service; or none was seen on the nodes that answered, and the others are named as unknown. |
| Services: processes Pulsar did not start, read-only | GPU work and containers on the nodes that Pulsar did not start. The page names them and offers nothing for them. |
| Services: Started outside this catalog, for example by an experiment | A Pulsar-managed service whose spec this checkout does not publish. The page can show its logs and stop it; it has no recipe to check, restart or switch from. |
| Services: not offered | The card explains each unavailable action. For example, **Restart…** requires a matching catalog recipe and serving machines. |
| Services: Pulsar cannot see everything the service runs | A machine did not answer. **Stop service…** needs a complete inventory to identify every container. Choose **Refresh service information** when the machine answers. |
| Why: not run: an earlier blocker ended the checks | **Diagnose startup problems…** lists the checks that Start skipped after a blocker. These checks have no result. Correct the problem and select **Check again**. |
| Why: Nothing blocks it | Start's checks all passed without starting. **Serve a model…** starts it, after its plan. |
| Why: Start's checks could not run | The dry run gave no answer Pulsar could read, for the reason given. **Run diagnostics** checks Docker, the GPUs and every node's prerequisites. |
| Models: free, room for … of copies | Under **Storage…**, a node's free disk space from the model files scan, then what it can still copy from the storage budget: the smaller of disk free after the reserve and the copy budget left. |
| Models: past its reserve | The node's disk is below its storage budget's reserve by that amount. **Free up space…** offers to move a home off it when another node has room. |
| Models: not checked, so its files and room are unknown | The machine did not answer the scan. Removing, moving or protecting copies requires a complete scan. Choose **Refresh storage information** when the machine answers. |
| Models: home on, (also its copy there) | Where the model's *home* is: the copy Pulsar downloaded or restored and keeps, from which serving nodes are given copies. *also its copy there* means that node serves straight from the home. |
| Models: copies on, no copies on serving nodes | The serving machines that hold prepared copies, or an indication that none exist. Select the recipe and choose **Prepare without starting…** to make copies. |
| Models: ready to start (checked … ago) | **Serve a model…**'s *ready to start*, with the same age of the saved check it comes from. The scan on this page lists the files and does not repeat that check, so the age in the page's first line is the scan's, not the check's. `./pulsar models check SPEC` (**Check now** in the catalog menu) saves a new check. `check time unknown` stands for the age when the saved check's time cannot be read. |
| Models: files not found on …, files could not be checked on … | The scan could not find or check the recorded files. A machine outside saved membership does not count. An unreadable folder leaves the result unknown. Choose **Refresh model information** when the machine answers. Serving and preparation check the files again before proceeding. |
| Models: kept, not kept | **Protect serving copies…** pins the copies. **Free up space…** excludes them and Purge refuses them. Use **Remove protection…** to unpin the copies. |
| Models: archived, verified … ago | Pulsar recorded a successful check for each required file set. The age shows the oldest of those checks. A backup can change later. Use **Storage… → Archives… → Verify backups…** to check it again. |
| Models: partly archived, archive seen, not verified, no archive recorded | Only some sets have a verification record, verification is pending, or Pulsar has no record. Use **Storage… → Archives… → Back up a model…** or **Verify backups…**. |
| Models: in use by a container | A container mounts the model's files, even a stopped one. **Free up space…** does not offer them; **Running services…** stops a Pulsar service, and Pulsar never removes a container it did not start. |
| Models: no recipe in this catalog uses these files | No catalog recipe needs the files. With a matching manifest, **Models on this cluster…** offers eligible file operations. Use `./pulsar model remove --manifest FILE --plan` or `./pulsar model archive create --manifest FILE --plan` for a preview. |
| Models: size unknown | The size could not be read, for example of a copy that never finished. It is not zero. |
| Storage: least room for copies | The smallest amount that any one machine could still copy at the last check. |
| Storage: over limit, partial, room partly unknown, room unknown | Some machines exceeded their reserve or copy budget, or the budget did not cover every machine. Open **Storage…** to check the limits. |
| Storage: room for … on … | What each node can still copy in the last saved storage budget, the smaller of disk free after the reserve and the copy budget left, with the budget's age. Nodes with the same room share a part. **Storage…** shows the whole table. |
| Storage: past its reserve or copy budget by, headroom not observed | The node is past its reserve or its copy budget by that amount, or the budget could not tell what it can still copy. |
| Storage: Not checked | Home has no saved storage budget. Choose **Storage…** to check the machines. |
| Storage: saved budget unreadable | Pulsar could not read the saved storage budget. Choose **Storage… → Refresh storage information**. |
| Attention: the archive location setting could not be read | The archive location setting in `.env` or the environment is not a readable literal path. **Cluster…** → **Settings…** says where it is set. |
| Attention: and … more | More items need attention than home shows; **Cluster…** shows them all. |
| Attention: no model has files recorded yet | No recipe in the catalog has a *home* recorded, from Pulsar's saved records alone; the nodes may still hold model files, for example after the controller's records were lost. **Models… → Register existing model files…** scans the nodes and records what verifies. |
| State: candidate | A label the maintainer sets: the spec is published with no claim yet about its quality or readiness. It is not a test result and does not affect serving. |
| State: measured or released | A label the maintainer set by hand after review. It is not a test result itself; **Published results** shows the measurements. |
| Review: experimental, stable, validated or failed | An advisory review the maintainer recorded, with its date. Launch checks still apply. |
| Review: withdrawn | The maintainer advises against this spec and gives a reason. Serving remains possible when the checks pass. |
| Model files: home | The node has this model's *home*, the downloaded files that prepared copies are made from. Pulsar compared file names and sizes, not contents. |
| Model files: copy (detail: prepared copy) | The node has a *prepared copy*: the files a *service* reads there. |
| Model files: home missing or copy missing (detail: home not found, prepared copy not found) | A saved record says the files should be on this node, but the folder is gone. **Prepare** recreates a missing copy; a missing home needs **Download** or **Restore**. |
| Model files: home unknown or copy unknown | The check found the folder but could not confirm its files, or could not read the node. Choose **Refresh** to look again. |
| Model files: shared | More than one spec uses these files, so they are stored once. Clearing one spec's copies keeps them for the others. |
| Model files: pinned | Kept from Purge until unpinned. **Unpin prepared copies** removes the protection. |
| Model files: in use (detail: in use by a container) | A container mounts the files, even a stopped one. **Stop** removes the containers and keeps the files. |
| Model files: pins unknown | The node's pin records could not be read, so it is not known whether the files are pinned or shared. Choose **Refresh** when the node is reachable. |
| Model files: use unknown (detail: container use unknown) | The containers on the node could not be listed, so it is not known whether the files are in use. |
| Model files: shared (saved record), pinned (saved record) | Pulsar's saved records say so, but the node could not confirm it now. Every cleanup rechecks before it removes anything. |
| Model files: — (detail: none in Pulsar's folders on this node) | No copy of this model is in the homes or copies folder on that node. It does not mean the files are absent from the machine. |
| Model files: ? | The node, or part of its folders, could not be checked, so it is not known whether the model is there. |
| Model files: not in Pulsar's records | The files are in a Pulsar folder, but no saved record owns them. The menu offers no cleanup for them. |
| Model files: checked | Pulsar read the folder and compared the names and sizes of what it found. |
| Model files: none on this node | The folder does not exist on that node, so nothing is stored there yet. |
| Model files: partly checked | Pulsar read the folder, but some items in it were not recognized; see the **Not recognized** lines. |
| Model files: could not be checked | Pulsar could not read the folder; the reason follows the line. Fix the access, then choose **Refresh**. |
| Model files: Unfinished download | A recorded acquisition with an ID. Review it before resuming or discarding its files. Once discard starts, only discard can continue. |
| Model files: Interrupted download cleanup | The staging directory is absent after discard. Choose **Finish cleanup…** to review removal of the acquisition record. |
| Model files: Unfinished copy | A download or preparation that has not finished: still running, or interrupted. Pulsar doesn't serve from it. When the line names a spec, the node recorded that preparation and Purge on that spec removes it; otherwise no Pulsar command removes it. |
| Model files: Not recognized | An item in a Pulsar folder that is not a model snapshot Pulsar can identify; the reason follows its path. Pulsar changes nothing. |
| Model files: view only | No catalog spec uses these files, so Pulsar has no cleanup for them. Nothing was changed. |
| Model files: Size per copy | The model's listed size for one complete copy. Shared copies are stored once, so it is not what deleting would free. |
| Model files: would free | On a snapshot's page, for each spec that can clean it up: the listed size of the prepared copies that spec's **Purge** deletes, added up across nodes. A shared copy and a home used as a prepared copy are only released, so they free nothing. Purge removes nothing while any of the spec's copies, in any of its snapshots, or an unfinished copy it recorded, is pinned or in use, so the line then says it is blocked and names what clears it. A confirmed node whose files, records or containers could not be read makes the figure a minimum; a node outside confirmed membership counts only where it holds the spec's copies. A snapshot choice shows `frees N GiB` when one spec can clean it up and the whole figure is known. |
| Model files: Storage budget | Under the nodes, one row per node from `./pulsar model budget`: disk free, the reserve, Pulsar files, and what the node can still copy. **not observed** gives the reason the budget could not be read; the files above are still current. Each budget read is also saved on the controller for the home screen's **Disk** rows. |

## Configure topology and storage

### Confirm membership and SSH trust

Confirmed topology determines membership and physical node identity. On a
terminal, `./pulsar` reads saved membership and SSH identities each time Home
opens. The first choice depends on those records.

| Saved state | First choice | Command |
| --- | --- | --- |
| No membership | **Set up this cluster…** | `./pulsar topology setup` |
| Invalid membership | **Forget invalid cluster configuration…** | `./pulsar topology forget` |
| Saved membership includes remote machines without recorded SSH identities | **Complete SSH setup…** | `./pulsar topology setup` |
| Confirmed membership with only this machine or with SSH identities recorded | **Serve a model…** | `./pulsar start SPEC --dry-run` previews a start |

If you cancel before saving membership, start setup again. If you cancel
after saving, setup reuses that membership. Local serving needs no SSH.
Guided setup and `./pulsar topology check` still check SSH identities,
even for one machine. To record identities later, choose
**Cluster… → Manage machines… → Record SSH identities…**.
Review the fingerprints before confirming. Archives are optional.

Home reports a failed setup step before it displays the menu again.
Opening Home reads local files without contacting nodes. After setup, choose
**Cluster… → Manage machines…** to check machines or review membership.
The [Cluster](#cluster) commands also work directly.

```sh
./pulsar topology setup
./pulsar topology show
./pulsar topology check --json
./pulsar topology detect --json
./pulsar topology detect --candidate HOST
./pulsar topology configure
./pulsar topology configure --remove-missing
./pulsar topology forget --plan
```

`show` and `check` name each node by hostname with its position, the saved
order that start uses for ranks; JSON keeps the stable `node_id` and `rank`.

Start with `setup` on a fresh checkout. It shows five numbered steps and checks
every prerequisite before it can fail later; it installs nothing:

1. **This machine**: Docker and GPU access, its RoCE links, and its
   prerequisites (Python 3.11 or newer, `flock`, `rsync`, the `hf` CLI and its
   Hub login), each missing one with its fix.
2. **Find the machines**: the discovery review below. A machine that answers
   with a host key SSH on this machine does not trust is listed with the check
   to run (`ssh -o StrictHostKeyChecking=ask HOST`); it is not added.
3. **Check each machine**: each machine discovery found, whose Docker, GPU and
   links to the machines it is cabled to discovery verified, is asked for the same
   prerequisites over SSH with discovery's strict host-key policy.
4. **Save**: configuration's fresh checks and its question.
5. **Identities**: the SSH identity check, and recording them
   (`./pulsar ssh-trust enroll`) with its own question, `Record these SSH
   identities?`, after the fingerprints, when identities are missing.

Setup then finishes with a topology readiness check and lists what is still to
fix on each machine. A missing prerequisite never blocks saving; only the
platform facts discovery checks decide whether a machine can be a member. A
missing `hf` CLI or Hub login is a warning that says what it affects: models
cannot be downloaded to that node, and it can still serve. The `hf` login check
asks the Hub once from each machine, with that machine's own login; a Hub that
cannot be reached is reported as not checked, never as failed. Healthy existing
setup is reused: with membership already saved, setup checks this machine,
says it uses the saved membership, and goes on to step 5. Cancellation or
failed enrollment cannot report success. This applies to single-node clusters
too. **Set up this cluster…**, **Complete SSH setup…** and the topology menu's
**Change membership… → First-use setup** run this same command.

After discovery, review the machines found. From Home, choose **Look for a
machine by address…**. The standalone setup command calls this **Add a machine
by hostname or IP**. Enter one management address at a time. The review lists
each added address once. Choose **Remove an added address…** to repeat
discovery without that address. **Retry discovery** keeps the remaining
addresses for this review.
**Back** leaves setup without
saving and exits with status 1; Escape from address entry returns to the review,
and Ctrl-C exits setup.
If discovery fails, you can still enter an address, retry, open SSH help or go back.
After discovery succeeds, choose **Review membership** (**Continue to membership
review** in standalone setup). Pulsar checks the machines again and asks whether
to save the membership. **No** is the default. Only you know which machines you intend to include: if fewer appear,
add the missing addresses or explicitly confirm the smaller membership. Declining
a fresh setup's save returns to discovery review with your candidates retained.

**SSH help** (**Machine still missing? SSH help** in standalone setup) explains
how to check the address, network
and normal SSH access (`ssh -o StrictHostKeyChecking=ask HOST`). Discovery does not reliably distinguish these
failures. Before accepting a new or changed OpenSSH host key, verify its fingerprint
independently using the machine's console or its administrator, then retry.
This initial OpenSSH trust is separate from Pulsar's later fingerprint review and
identity confirmation (step 5); the menu never accepts new host keys for you.

Initial key-based SSH login must already work; this flow verifies and records
host identities, rather than installing remote login keys. No step starts or
stops a model. For noninteractive agents, use configuration and SSH enrollment
as separate explicitly approved commands; guided setup itself requires an
interactive terminal with Gum.

### Inspect or change membership

`show` reads saved membership without probing. `check` checks every saved node's
identity, confirmed control endpoint, platform readiness and the connectivity of
every saved link, each ping bound to the link's own interface. Its JSON distinguishes missing, invalid and blocked state from
ready; a saved row alone does not establish current readiness. These observations
do not prepare files, choose model geometry or promise a model can start.

Discovery saves one of two shapes. A *full mesh* has every node cabled to
every other. A *ring* is four or more nodes in a closed loop, each cabled to
its two *neighbours*; its ranks follow the cables from this node, and a later
discovery keeps their direction while the cables still match. Anything else,
such as an open chain or a ring with a dead *cable*, is saved as the largest
group in which every node is cabled to every other, and the report names each
machine that answered but was left out, with the reason.

By default, vLLM requires a direct cable between each pair of serving nodes.
On a ring, a two-node recipe uses this machine and its neighbour at rank 1 by default.
You can [name any two neighbours](#start-on-named-nodes).
A larger recipe with this requirement cannot start on a ring.
Start identifies the first pair without a cable.

A vLLM recipe can request a closed loop with exactly one `NCCL_ALGO`
entry in `container_env` whose whole value is `Ring`, in any case. Any other
value, such as `Ring,Tree`, keeps the rule above. Start then needs only each of
the recipe's nodes cabled to the next and the last to the first, in role order.
On a ring that is every machine of the ring in an order that follows the
cables, such as the default order, or two neighbours, which are a loop of their
own. Three or more machines that are not the whole ring, or an order that skips
a cable, are refused, and Start names the first two machines in role order that
share no cable. Each rank uses the
adapters on both of its cables, and preflight checks only the pairs of the
loop. On a full mesh such a recipe starts like any other.

[Flare](#review-a-flare-installation) requires a four-node ring in saved order.
Keep the original membership until Stop confirms that all four containers are gone.

Copies of model files follow the cables. Prepare, Move, Archive and Restore
copy to or from a node that is not this node's neighbour through the
neighbours between them: still one copy over SSH, with one SSH connection per
cable, each on that cable's own addresses and checked against the cluster's
recorded host keys. Nothing is staged on a neighbour, no key or agent is passed
to it, and a copy never falls back to the control network. Their plans and the
copy's log say so: "copies to echo pass through bravo". Before the plan offers
the copy, and again before the copy starts, Pulsar checks each cable's route on
both of its ends and connects once through each hop. If one fails, the plan is
blocked and names the hop; a neighbour whose SSH server does not allow
forwarding (`AllowTcpForwarding`) is named as such. A copy between two other
nodes streams through this node, so each of its two legs may pass through a
neighbour.

`detect` probes local, advertised, explicitly supplied and previously confirmed
nodes without saving membership or enrolling new SSH trust. Repeat `--candidate`
for more addresses. Missing confirmed nodes remain visible and make discovery
incomplete; a partial scan cannot silently remove them. Invalid saved state also
blocks automatic replacement. Investigate identity, trust or connectivity before
retrying. The saved configuration remains untouched.

Except for `configure --plan`, discovery against valid saved membership (`detect`, `configure`
and setup's review) saves what it noticed, so a later screen can show it
without probing: the **changes noticed** record, `.pulsar/cluster-changes.json`
beside the saved inventory and storage budget. It holds when it was observed,
the saved membership's `topology_id`, and a result: `unchanged`, `changed`, or
`not-checked` when discovery itself failed (with why). It lists machines found
that are not members; members that did not answer, and members that answered
but were rejected, with the reasons; members whose control address, links or
position changed, old against new; and candidates that answered with a host key
SSH on this machine does not trust yet. Such candidates are listed but do not
make a change by themselves, since discovery cannot tell whether they are GB10
machines. Pulsar identifies a node by its OS machine ID, so a reinstalled
machine is one node gone and one new: a found machine or untrusted address with
the hostname or address of a member that did not answer is marked
`possible_reinstall`; a candidate that is the other mDNS name or address of a
member that answered is not listed. A successful save rewrites the record as
unchanged. Recording SSH identities changes the `topology_id` but not the
nodes, so it carries an `unchanged` record that names the membership from
before enrollment forward to the new `topology_id`, keeping its time; it leaves
any other record as it is. A record that names another `topology_id` than the
saved membership describes an earlier membership.
`detect --json` carries the same body as `changes_noticed`. Saving the record
never changes discovery's output or exit status; it holds hostnames and
addresses and stays private under the ignored `.pulsar/` folder.

`configure` displays discovered membership and changes, then asks before saving.
Noninteractive use requires explicit `--yes`. Active services or an unobservable
required node block replacement; the check repeats after confirmation. It never
stops services for you. If the cluster includes remote machines, record SSH
identities separately before serving. Local serving on this machine alone needs
no SSH. Guided setup still checks identities before it reports success.
Use **Cluster… → Manage machines… → Record SSH identities…** or run
`./pulsar ssh-trust enroll`. Choose **Cluster… → Review detected changes…**
to inspect changes. To add an address, choose **Cluster… → Manage machines…
→ Look for a machine by address…**. Review the candidates before saving.
Pulsar runs `topology configure --candidate HOST` with your added addresses.
After saving, Home checks whether remote machines still require SSH setup.
`topology setup` reuses valid saved membership and never adds machines to it.
Candidates apply only to a fresh setup or to diagnostic discovery for invalid
saved membership. With valid saved membership, `setup --candidate HOST` exits
with status 2 before running anything, says that HOST was not added, and names
`topology configure --candidate HOST`. Cancelling configuration does not add a
machine or start enrollment. Explicit `--accept-new-host-keys` is
available only on configuration through this CLI, not on read-only detection.
Before the prompt, configuration reports homes, prepared views, and pins affected
by the proposed topology. The report is advisory and read-only; saving membership
does not silently move, purge, unpin, or rewrite model-library records.

Any save changes the membership's `topology_id`, and prepared-copy records bind
the `topology_id` and position they were made under, so start does not use them
until Prepare records them again. Prepare takes over a copy made before the
membership changed when it is on a node that still serves the spec and its
files still verify: the plan shows the action `rebind` ("take over verified
files prepared before the cluster's membership changed"), and only the records
change, on the node and on this controller. Prepare takes over a copy the same
way when only the role order changed: the same nodes were prepared under the
same saved cluster in another order. The plan and Prepare's progress then say
"prepared for these nodes in another role order" instead. Nothing is copied or deleted, the
copy needs no free space, and a pin stays. A copy whose files no longer verify,
or that a container still mounts, is reported as before (`changed-copy`,
`pinned` or `container-reference`), to be purged before it is prepared again.
When the container that mounts it is left from an earlier saved cluster, which
Stop refuses, the blocker's Fix gives the `docker rm -f` that removes it on its
node instead of Stop, and the menu offers no Stop for it; a container of the
current saved cluster keeps the Stop fix. A copy on a node that no longer serves the spec is left as it is; purge removes
it with the spec's other copies. A save also writes membership without recorded
SSH identities, so every node, not only a new one, is enrolled again with
`./pulsar ssh-trust enroll`.

A confirmed node that does not answer keeps membership from being saved, because
Pulsar cannot tell a node that is down from one that is gone. When it is gone,
`./pulsar topology configure --remove-missing --plan` previews retirement. It
reports the missing identity, the risk of a service remaining there, and affected
storage. It checks reachable nodes without changing membership, SSH trust or
saved observations. Inspect the identity, then run
`./pulsar topology configure --remove-missing` to confirm. The
flag leaves out only confirmed nodes that did not answer discovery; a member
that answered but no longer qualifies still blocks the save. Each node left out
is asked once more who it is, at its saved address: if it answers with its own
machine ID, the save is refused (run discovery again); if another machine
answers there, as after a reinstall, that machine is checked for running
services like any node, and joins as a new node after the saved ones. If
something answers there but cannot be identified, because SSH on this machine
does not trust its host key, it refuses SSH access, or its identity check fails,
the save is refused too, naming the node: Pulsar cannot ask it whether a service
runs there. Fix SSH access to it, or run discovery again. Only a node that SSH
cannot reach at all is left out.
Nodes that answer are checked for running Pulsar services as before, and a
running one still blocks. The output names each node left out and says that it
could not be asked whether a Pulsar service runs there. The storage impact
prints first, naming the homes recorded on the node left out and the prepared
copies and pins to reconcile; then the question names what is left out and
starts on No, such as `Save cluster membership with 2 machines, without
<node-3>, which did not answer?`. `--yes` answers it for automation. The
remaining nodes keep their relative order. Without the flag nothing changes,
except that the refusal names it. There is no manual removal of a node that
answers.

`./pulsar topology forget` starts this checkout's cluster state over, for
example when the nodes are gone, the checkout should point at another cluster,
or the saved membership is invalid. `--plan` lists what it would remove and
keep and changes nothing. It removes the saved membership, the generated SSH
configuration and the saved observations that describe the cluster (service
inventory, storage budget and changes noticed). It keeps `.env`, the site
overlay, the model-library records, model files on the nodes, archives and
OpenSSH's own `known_hosts`. The site overlay can name a node for placement;
the plan says which nodes it names. Before removing anything, forget copies the
files into a private folder under `.pulsar/` (owner-only permissions, named by
time, such as `forgotten-cluster-20261109T120000Z`) and prints where. It
refuses while a Pulsar service runs on a node that answers; a node that cannot
be asked is named as not observed and does not block, since forget is the way
out when a node is gone. With invalid saved membership, or an SSH configuration
that cannot be used, it asks only this machine and says so. On a terminal it
asks first, starting on No, and asks the nodes again after a yes, so a service
started meanwhile still refuses; off a terminal it needs `--yes`, and `--json`
prints the plan or the result. Afterwards the setup status reads as before
first use; run `./pulsar topology setup`.

Show, check, detection and forget support `--json`. `./pulsar topology menu` opens just
this menu; opening either menu performs no probes. The topology menu opens with
a summary of saved membership, read from `topology show --json`: the nodes by
hostname, when the discovery behind it ran and when enrolled host keys were
read. Both are stamped before the save is confirmed. Setup and configuration
never replace invalid saved membership, so the summary says to inspect it or
start over with `./pulsar topology forget`. The summary is drawn again only after an action
changes saved membership or SSH trust. Where the terminal is wide enough, each
choice says what it does to the nodes: *(saved, no probes)* reads saved files,
*(checks nodes now)* contacts the nodes, and *(asks before saving)* asks before
changing anything. The changing actions are grouped under **Change
membership…**. Every menu choice runs one of the commands above or `./pulsar
ssh-trust check` or `enroll`. Low-level manifest utilities remain available
under `pulsar topology` with their existing arguments. From the private
workbench, invoke the configured public Stack executable by absolute path;
Workbench creates no second topology implementation.

Topology and SSH files stay private in the selected stack checkout. Host and
fabric diagnostics are also available through `./pulsar doctor`. Catalog
browsing works before topology is configured.

Pulsar can reuse an enrolled SSH management connection for up to 60 idle
seconds. Set `PULSAR_SSH_REUSE=0` to open a fresh connection for each call.

### Archive location

A **home** is the complete local copy of one exact snapshot on a confirmed member. Serving
nodes use prepared copies. The library records their explicit
locations; a snapshot manifest supplies the expected file list and hashes.
Files on every participating node must match before serving starts.

Select an existing archive location with:

```sh
./pulsar configure archive-root
./pulsar configure archive-root show
./pulsar configure archive-root set <existing-directory> --yes
```

**Storage… → Archives…** and **Cluster… → Settings…** use the same editor.
Archives shows the effective path, source and current access.
If the location is unavailable, **Back** is selected.
Choose **Set archive location…** to correct the setting.
A backup requested from a local model returns to a new review after setup.
Saving the location never starts the backup. `PULSAR_COLD_ROOT` is the explicit configuration
variable: process value first, then the repository's `.env`; empty disables
archives. Pulsar does not create, mount or administer the selected directory.
The operator owns its access controls and choice of independent storage.
Existing non-Pulsar content stays untouched. Archive storage is never mounted
into serving containers. Disabling this configuration does not delete archives.
Unless a process value overrides the saved one, the catalog menu then leaves
out **Restore**, **Create archive** and **Verify archive** until a location is
set again. If the setting cannot be read, such as a malformed value or an
unreadable `.env`, the home screen says so with the reason and where to fix it,
instead of reporting archives as not configured.

## Browse and check

Browse the catalog before or after configuring a cluster. Reading it does not probe nodes.
Pulsar lists verified specs in `releases/` whose filenames match their complete spec IDs.
[Catalog admission](CONTRIBUTIONS.md#catalog-admission) also checks the engine policy.
State, review and measurements do not control membership or serving.
A local `--spec-file` selection leaves the catalog unchanged.

Commands typed by a person accept a unique catalog spec ID prefix of at least
12 characters, as `models list` shows it, and print the complete ID they
selected. An ambiguous or unknown prefix fails and names the matching IDs.
`--json`, `--spec-file`, `model purge` and `model remove` require the complete
64-character ID, so scripts and the workbench never depend on a prefix. Under
`--json`, a shortened ID fails as a `usage_error` before any lock or node
contact. Human
output names machines by their saved hostname; JSON keeps the stable `node_id`.

Image commands require the complete ID too. Using complete IDs throughout a
workflow avoids changing selectors when moving between command families.
`models show` accepts the prefix from the listing and prints a complete
`Spec ID` field to copy for subsequent operations.

```sh
./pulsar models list
./pulsar models list --json
./pulsar models show <spec-id>
./pulsar models results <spec-id>
```

`pulsar status` without a spec prints the same list, then how to check one
spec live. `pulsar release show <spec-id>` prints a catalog spec's complete
JSON and `pulsar release verify <spec-id>` its state and review; both need the
complete ID.

### Read recipe details

The selected-spec menu shows a frame of aligned fields: **Recipe**,
**Settings** and **Image** describe the spec; **Files**, **Archive** and
**Running?** give saved and session observations with their age;
**Lifecycle** marks where the spec stands in Download → Prepare → Start from
those records (only a current running observation marks Start done);
**Results** summarizes published results on one line; **Next** is always the
last line. A value that needs explaining says what to do on the same line, such
as `Files  not checked yet; choose Check now (read-only)`, and the
[catalog labels](#catalog-labels) explain every status word.
On a terminal too short for the frame and every choice, the frame keeps only
its first line and Next. Recipe geometry and explicitly recorded
context, sequence and quantization settings describe intended execution; the
menu does not infer engine defaults or resolve repeated arguments. The image
digest is abbreviated here; **Show details** retains the complete identity and
arguments. Maintainer reviews are advisory and keep their dates separate from
measurement dates. Saved file checks retain their age, and the summary explicitly says
that it has not observed the live service. Each recorded home and prepared copy
shows when it was last verified, and a blocker naming a rank's recorded copy
gives that age, so an old record can be weighed against the check.

For a catalog spec, inspect `serving_requirements` in the entry from
`./pulsar models show <spec-id> --json`. Check the engine, placement,
authentication and defaults. An unknown value gives no assurance about runtime behavior.
`start_supported` describes Stack support. A [dry run](#check-prerequisites-and-start)
checks the selected machines. Use [launch settings](#recipe-identity-and-deployment-settings)
to review changes for one launch.

### Read published results and compare recipes

**Published results** (also `models results SPEC`) reads only this catalog's
`results/` records for the selected spec and uses the existing evidence verifier.
It shows recorded run times, run and policy outcomes, benchmark token counts and
concurrency, accuracy sample scope, soak results, and the command for the full
public evidence summary. Each gate's outcome is followed by one sentence saying
what it checked, rendered from the thresholds the run recorded, and benchmark
levels form a rounded table: concurrency, requests, total and median decode
tok/s, and p95 time to first token in ms. `policy show NAME` explains the same
gates for a fixed policy; its `--json` form is unchanged. The compact view shows the most recent dated verified
run regardless of outcome and counts undated or unverified records separately.
Missing, inconsistent or unsupported evidence is explicit and never removes a
spec or blocks its operations. Historical schema-1 evidence retains its format;
the results view gives the command to inspect its bound references.

These are historical results for the exact published recipe and workloads, not
a current health or suitability score. Run dates are measurement dates, not
publication dates. Workbench continues to own authoring, qualification and
publication. Private experiments and approvals are not read by these views.
The existing `models list --json`, `models show --json` and integration contract
are unchanged; `models results` is a human report with a separate JSON evidence
command for each verified run.

**Compare catalog specs** invokes the existing `pulsar spec compare` for the
selected spec and another published schema-2 or schema-3 spec. The output names
both identities and every changed recipe field. Comparison leaves the current
selection unchanged and makes no claim that their results are comparable across
different workloads. Both inspection actions are available in the read-only
catalog menu before cluster setup.

### Refresh saved file and archive observations

```sh
./pulsar models check <spec-id> --node <node>
```

Omit `--node` for a multi-node recipe. This explicitly checks known managed
locations and saves an observation; ordinary browsing reads those saved results.

The catalog includes every released recipe even when no local files are
present. Each spec is one block that leads with its saved state: recipe
geometry, files, archive and, when saved records point to one, the
**Suggested** next step as a command to paste. State and review rows appear
only when the spec sets them; State says it is a maintainer label, not a test
result. The archive line reconciles the last check with
the archive verification record and shows the strongest fact with its age,
such as `verified 13 hours ago` or `not found at last check (verified 19 days
ago before that)`. Details add exact identity, the image digest, engine
arguments, the home, per-rank prepared copies, pins and blockers. A **rank** is
this job's slot in the serving group; rank 0 provides the API and need not
hold the home.

Recovery suggestions use those same archive facts for the next snapshot that
needs a home. An archive observed as present is not described as verified;
older verification keeps its age visible, and a newer missing or unavailable
observation takes precedence. When timestamps cannot establish their order,
the display says so. A Restore suggestion always notes that Restore rechecks
contents before copying. With several required snapshots, the suggestion names
one snapshot and does not imply that the other archives are available.

In the catalog list, a withdrawal or unsupported-start warning leads its
spec's line, right after the spec prefix. The selected-spec menu repeats a
withdrawal's reason and recorded review date, when supplied, before its
suggested action. Start
and the memory-warning retry show the same wrapped notice before their existing
confirmation. These are advisory maintainer metadata: they do not change
catalog membership, launch checks or the number of confirmation steps.

Normal browsing reads saved observations and shows their age. Unobserved
state is unknown. A saved successful check is not a promise that the next
launch will work. `models check` (**Check now** in the menu) checks the
selected managed locations; it does not search arbitrary cache trees, download
files or start a server. Files prepared on every serving node does not mean a
service is running. Use [live service inspection](#inspect-a-running-service) to check
the service itself.

### Withdrawal and catalog removal

Withdrawn recipes remain visible with their reason. They are not recommended,
but their exact configuration can still run when operational checks pass.
Withdrawal never stops services or removes model files or archives. A spec
removed from the catalog is listed in `catalog-removals.json`; manage any
remaining local storage for it with `--spec-file` and its retained document.

## Obtain, prepare and start

These procedures use a vLLM catalog spec with ordinary launch support.
For a local Flare spec, follow [Review a Flare installation](#review-a-flare-installation).
Replace `<spec-id>` with its complete ID and `<node>` with a confirmed hostname
or node ID. Run one action at a time, and continue only after its result is
understood. A spec with a guard uses [guarded serving](GUARDED_SERVING.md).

The menu's **Serve a model…** composes these steps into one plan for a chosen
model and runs them in this order, each after its own preview; see
[Serve a model…](#serve-a-model). The commands below are the same steps one at
a time.

For a one-node recipe, `--node` selects the serving node. For a multi-node
recipe, omit it from preparation, image, start, status, and stop commands;
ordinary serving uses the first required number of confirmed nodes. Acquisition
and restoration still use `--node` to choose the home, which may be outside the
serving group. Geometry comes from the spec, not from all discovered machines.

### Controller jobs

Add `--detach` to an approved command to keep it running on the controller
after SSH disconnects. All normal preview, approval and review steps apply.
The menu and commands without `--detach` keep their foreground behavior.

Supported operations are `model acquire`, `model prepare`, `model restore`,
`model archive create`, `model archive verify`, `image stage`, `start` and
`guarded run`. Full verification also supports `model info --full`,
`model check --full` and `observe --full`.

Choose a fresh request ID before submission. Keep it with your operation
records. After reviewing a one-node preparation plan, use these commands.

```sh
request_id=$(python3 -c 'import secrets,time; print(f"{int(time.time()):08x}" + secrets.token_hex(12))')
./pulsar model prepare SPEC --node NODE --yes --detach --request-id "$request_id" --json
./pulsar job list
./pulsar job show "$request_id" --json
./pulsar job follow "$request_id" --json
```

Submission confirms acceptance. Wait for the final result before the next
step. After a lost reply, inspect the same ID or repeat the identical
request with that ID within the [retry window](CONTRACT.md#controller-jobs-and-request-ids).
If the outcome is unknown, inspect the affected files or services before
considering a new request.

To interrupt the operation, run `./pulsar job cancel ID`. Check the final
result for `cancelled` or `cleanup_incomplete`. Earlier changes can remain.
An interrupted Start can leave a running service. Inspect it with `status`.
Use `stop` separately when removal is authorized.

If the controller cannot reserve a request ID, it refuses the change.
For an emergency, `stop` and `guarded stop` without `--request-id` can
still run. Stack warns when it cannot record the request. Inspect the
service before repeating an unrecorded Stop.

Stack stores controller jobs under `.pulsar/controller-jobs/`. The current
user must own `.pulsar/`. If group or other users can write to `.pulsar/`,
review that directory’s permissions before retrying.

To return to foreground execution, omit `--detach` on subsequent commands.
Check existing jobs before changing the controller installation.

### Acquire or restore every required snapshot

Download the exact target snapshot to its home:

```sh
./pulsar model acquire <spec-id> --snapshot target --node <node> --yes
```

If a verified archive is available, [configure its location](#archive-location)
and restore instead:

```sh
./pulsar model restore <spec-id> --snapshot target --node <node> --plan
./pulsar model restore <spec-id> --snapshot target --node <node> --yes
```

`--snapshot target` works for spec schemas 2 and 3. For schema 3, repeat the
selected operation for every additional named snapshot in the spec before
preparing. See [recipes requiring a draft checkpoint](#recipes-requiring-a-draft-checkpoint).
A checkpoint bundled inside the target requires only that complete target copy.
Successful acquisition or restoration establishes a verified home; neither
operation prepares the other ranks or launches a service.

Acquisition resolves the exact source commit, checks the complete upstream
Git/LFS inventory, downloads into private staging and verifies content before
publishing a home without replacing another directory. Matching verified
bytes can be reused. Missing files or a different revision do not trigger
an alternate download path.

Before fetching anything, acquisition looks on every confirmed node for a home
folder of the same snapshot. When it finds one, `acquire --plan` shows
`reuse matching existing files`, and `--yes` verifies the folder against the
spec manifest and records it as the home without downloading; the menu asks
`Register the existing verified files of … Nothing is downloaded.` This
discovery has limits:

- It reads one home root on each node: the spec's home acquisition root (its
  overlay `cache_root`, else `PULSAR_HOME_ROOT`, else the default). A folder
  under another root, which the Model files page can still show, is not found,
  and acquisition downloads instead.
- When no record names the folder, it hashes every file, which can take many
  minutes for a large model.
- It refuses when the folder is on another node than the one chosen with
  `--node`; choose the node that holds it.
- It stops when a second matching folder exists on any node.

### Download a model before it has a spec

Acquisition does not need a spec. Name the Hugging Face model and the exact
commit instead, and the command runs the same flow as above (the complete
upstream inventory, private staging, the SHA-256 of every file, the snapshot
manifest and the home record), then stops. It prepares nothing, freezes no
spec and starts nothing.

```sh
./pulsar model acquire --model-id <org>/<name> --model-commit <ref> --node <node> --plan
./pulsar model acquire --model-id <org>/<name> --model-commit <commit> --node <node> \
  --manifest-out <file> --yes
```

`--plan` accepts a branch or tag and prints the exact 40-character commit; `--yes`
requires that exact commit. `--manifest-out` saves the verified snapshot manifest
to a new file (it never replaces one); the model library also keeps the manifest
and the home record, keyed by model and commit. A `--manifest-out` file that
exists stops the run before anything is fetched.

Before it downloads, the command looks for the same model and commit on the
cluster and in the archive location, so the files are not fetched twice. With
an exact commit it looks before it asks Hugging Face; a branch or tag is
resolved first. `--plan` and `--yes` answer the same way:

| Where the files are | What happens |
| --- | --- |
| A home on the node named, or on any node when `--node` is left out | Nothing is downloaded. The home is checked against the upstream file list and recorded, and `--manifest-out` saves its manifest. The plan says `reuse matching existing files`. |
| A home on another node than the one named | Refused. The message names that node; run the command with `--node` for it. |
| An archive in the archive location | Refused. The message names the archive and the restore that uses it: `./pulsar model restore --manifest <archive>/manifest.json --node <node> --plan`. |
| Nowhere | The plan says `download from Hugging Face`, and `--yes` downloads. |

The archive search reads each archive's manifest and hashes no model file. When
the archive location, or the manifest of an archive in it, cannot be read and
no archive that could be read holds the files, whether it holds them is
unknown, not absent: the plan says the archive was not read in full, and
`--yes` warns and downloads. This check applies only when no spec is named. `model acquire
<spec-id>` is unchanged, so a download chosen in place of a restore still runs.

While no spec names the files, select them with the saved manifest:
`./pulsar model archive create --manifest <file> --plan` backs them up,
`./pulsar model archive verify --manifest <file>` checks that archive,
`./pulsar model move --manifest <file> --node <hostname> --plan` moves the home
and `./pulsar model remove --manifest <file> --plan` removes it. In the menu,
**Models… → Models on this cluster…** offers the same four for a home whose manifest is
saved under `.pulsar/manifests/` of the checkout; see
[files that no recipe uses](#files-that-no-recipe-uses).

Choose **Models… → Download a model without a recipe…**.
Enter the Hugging Face model identifier and a commit, branch or tag.
Select a destination machine. Review the exact commit, files and destination.
The cursor starts on **Cancel**. Press Esc to go back one step.
Esc at the model identifier leaves the form. Previous entries remain editable.
Each visit to the review step requests a fresh preview.

After approval, Pulsar checks the plan again with the exact commit.
It stops if the plan changes. A plan to keep existing files never becomes a download.
After success, choose **Manage downloaded model…** to open the matching files.
If Pulsar cannot confirm the manifest, refresh model information.
To recover a missing manifest, select the same revision and machine to reuse verified files.

After a failure or interruption, choose **Check model files**.
Pulsar checks the original machine and the saved manifest.
If both match the registered files, choose **Manage downloaded model…**.
If the scan is incomplete, refresh model information first.
For an identified unfinished download, [review the recorded files](#recover-an-interrupted-download).
Otherwise, **Review download again…** requests a new plan for the exact commit.
The cursor starts on **Back** during recovery and **Cancel** on the new plan.

The form saves the manifest under
`.pulsar/manifests/<org>/` in the checkout, which Git ignores. It never
replaces a file there, and it uses a file already there only when that file is
a valid manifest of the same model and commit; any other file stops the plan.

The hand-off to a later spec is by identity, not by path. A spec whose snapshot
names the same model and commit embeds the same manifest, so
`./pulsar model acquire <spec-id> --snapshot target --node <node> --plan` then
shows `reuse matching existing files` and `--yes` records the reuse without a
download. The saved manifest file is the input for the spec's
`snapshot_manifest`. A spec whose manifest differs from the verified files is
refused rather than downloaded again.

### Recover an interrupted download

Use **Models… → Models on this cluster…** or **Check model files** after an interruption.
Select the unfinished download on its original machine.
Before discard starts, choose **Resume download…** or **Discard unfinished download…**.
Each review starts on **Cancel**.
Check the model, exact commit, node, file counts and remaining transfer before confirming.

From the command line, find the acquisition ID and node. Preview only the intended action.

```sh
./pulsar model files
./pulsar model acquire --recover ID --node NODE --plan
./pulsar model acquire --discard-acquisition ID --node NODE --plan
```

Wait for the previous writer to stop. If the staging directory still exists, the preview checks the retained files and their hashes.
Resume also checks the pinned upstream inventory, other homes, archives, free space and storage reserve.
A verified file stays in place. Pulsar downloads missing or invalid files in full.
The cleanup estimate credits allocated space from invalid files and old download data.
Pulsar checks actual free space again after cleanup. The byte estimate excludes new temporary download storage. The downloader can need more space.
A completed transfer still requires verification and registration.

If the plan has no blockers and you accept it, replace `--plan` with `--review-token TOKEN --yes`.
Use the token from that action. Resume accepts an optional new `--manifest-out FILE`.
A changed review requires a new preview. An interrupted retry keeps the same ID.
**Permanently discard files** deletes the recorded stage, its private download cache and its record.
Discard does not contact the Hub. It cannot remove a published home.

If discard stops partway, run `./pulsar model files` again. Resume stays blocked after deletion starts.

- If the staging directory still exists, choose **Continue discard…** to review the remaining files.
- If **Interrupted download cleanup** appears, only the acquisition record remains. Choose **Finish cleanup…** on the original node.
  Check the model, commit and acquisition ID. Choose **Remove acquisition record** to finish. No model files change.

Both cases use the same `--discard-acquisition ID --node NODE --plan` command.
Review the new scope before confirming with the new token and `--yes`. A previous token cannot approve a different scope.
If Pulsar cannot confirm directory absence, leave the record in place. A missing directory alone does not authorize cleanup.

Pulsar refuses recovery for an unrecorded folder, an unexpected file, a link, a nested mount or a container reference.
It also refuses when the filesystem cannot check for writers with Linux file leases.
Legacy stages remain untouched. If publication finished before registration failed, preview the original acquisition again.
Check for `reuse` before confirming. This registers the existing home without another download.

### Prepare all serving nodes

```sh
./pulsar model prepare <spec-id> --node <node> --plan
./pulsar model prepare <spec-id> --node <node> --yes
```

Read the preview's reuse, copy, and capacity results before applying it. The
completed operation makes every required snapshot available on every selected
serving rank. It does not start a model. See [prepared copies and storage
estimates](#prepared-copies-and-storage-estimates) for sharing and retry behavior.

Each node keeps its own records of the prepared copies on it, beside the
controller's. After the controller's records are lost, Prepare finds the copies
through the nodes' records and reuses them. When a node's records are lost as
well, a prepared copy left on that node has no record, and Pulsar never deletes
files it did not record. The preview is then blocked: it names the node and the
folder where Prepare would place the copy, and `prepare --yes` stops before it
copies or records anything. Purge cannot help, since it removes only what
records name.

To keep the files, take the folder over:

```sh
./pulsar model prepare <spec-id> --node <node> --adopt-unrecorded --plan
./pulsar model prepare <spec-id> --node <node> --adopt-unrecorded --yes
```

With `--adopt-unrecorded` the preview shows `take over the folder no record
names` for that rank when the folder holds exactly one prepared copy of the
snapshot (`manifest.json` and its snapshot folder) with the expected files and
sizes; otherwise it stays blocked and says why. `--yes` hashes every file of
each such folder before it copies anything else, which can take many minutes
for a large model, and records the folder as that rank's prepared copy only
when every file matches. A folder that does not match is left as it is: nothing
in it is deleted, moved or written, and Prepare exits 1. If the run is
interrupted after a node recorded the folder, the next Prepare reuses that
record, as after an interrupted copy. In the menu, **Models… → Register existing model files…** lists each such folder as its
own step; Serve and Get ready never take a folder over on their own. When the
folder is not needed, remove it outside Pulsar, then prepare again, which copies
and verifies the files.

Control SSH, inference traffic and model transfer use distinct configured
paths. Multi-node preparation preserves the selected transfer contract and
does not silently change networks.

### Check and stage the image

Image commands require the complete spec ID. First inspect the exact pinned
image on the selected serving nodes:

```sh
./pulsar image check <spec-id> --node <node>
```

A node can hold the pinned content under another repository name, such as a
local tag, without the pinned name; the check then names that tag and still
fails, since start needs the pinned reference. Where the image store makes the
image ID the manifest digest, as Docker's containerd store does, the check
finds it by digest. A pull adds the pinned name and reuses the content already
there. A verified local tag can also supply a named export. For an image available from a registry, select a
registry pull explicitly, review its preview, and then apply the same
selection:

```sh
./pulsar image stage <spec-id> --node <node> --pull --plan
./pulsar image stage <spec-id> --node <node> --pull --yes
```

Without `--plan` or `--yes`, staging checks the nodes and changes nothing: an
image already present on every node is reported as such, and a missing one is
refused with the nodes that lack it and the `--plan` command to run next.
Staging finishes by checking the exact image reference on every selected node.
It does not start or replace a service. Without `--pull` it copies the image
from this machine. On a node whose Docker uses the containerd image store, a
copy can arrive without the pinned name; the `--plan` preview warns of this on
stderr. Staging then exits 1 and says the content arrived on those nodes and
only the pinned name is missing. When the controller holds a verified local
tag, the message recommends `--export-tag repository:tag --yes` with the
same placement. Otherwise it recommends `--pull --yes`, which requires
registry access on the destination. For a verified image held on the
controller, `--export-tag repository:tag` instead of `--pull` selects a named export to
the other serving nodes. A bare tag is refused. The tag must be in the pinned image's repository and
resolve to that exact digest and image ID. A destination tag conflict fails;
the export never falls back to a registry pull. See the [image contract](CONTRACT.md#documents-and-identity).

For a remote one-node service, `./pulsar image stage <spec-id> --node <node> --yes`
streams the exact image from the controller, including registry-published images.
The controller must report the pinned repository digest and ARM64 image identity.
The destination must report that same repository digest after loading.
An image store that drops this metadata can make offline staging impossible.
In that case staging fails. An explicit registry pull needs registry access on that destination.

The [Inkling 2 Mini specs](IMAGE_PROVENANCE_VLLM_NIGHTLY_647A7686.md#catalog-image)
pin an upstream vLLM nightly that Pulsar does not mirror. If upstream removes
the pinned digest, a fresh pull will fail, including a pull to add the missing
pinned name. An existing copy may still be usable if it passes the exact
reference check on the selected nodes. Do not substitute a newer nightly.

The [Qwen4-35B-A3B-FP8 spec](IMAGE_PROVENANCE_VLLM_QWEN4_63A160DA.md#catalog-image)
pins an upstream vLLM image named by the mutable tag `qwen4`, which Pulsar does
not mirror. If upstream removes the pinned digest, a fresh pull will fail,
including a pull to add the missing pinned name. An existing copy may still be
usable if it passes the exact reference check on the selected nodes. Do not
substitute another image that the tag names later.

### Check prerequisites and start

If the service should require authentication, configure `VLLM_API_KEY` (or
the `API_KEY` fallback) in its private launch environment before starting.
Use the same key for clients and subsequent authenticated checks. Keys belong
in private configuration, never a published spec or example. See
[your first API request](#send-your-first-api-request).

```sh
./pulsar start <spec-id> --node <node> --dry-run
./pulsar start <spec-id> --node <node>
```

The dry run checks prerequisites without launching or staging an image. It
identifies checks deferred to actual start, including the multi-node preflight.
For a multi-node spec it shows the `fabric` check, judged from the saved links
between the serving nodes; an actual start's preflight then pings those links
and, without `--verbose`, prints one line under `preflight cluster OK` with how
many of them answered both ways between each pair of serving nodes.
Actual start rechecks its prerequisites; ordinary start prints `READY` only
after the service answers a test completion. Its output includes the served
model name and API URL. A refusal or failed launch needs inspection before a
retry; see [troubleshooting](#troubleshooting).

Start does not replace an existing exact-name service and does not pull a
missing image by implication. After inspecting the current service, pass
`--replace` only with explicit replacement approval. Pass `--pull-image` only
when staging the selected digest-pinned image is also approved. Start asks no
confirmation: `start --yes` is deprecated, grants neither permission and is
removed in CLI contract 2.

#### Start on named nodes

A multi-node vLLM recipe normally places rank N on the node at saved
position N, with this machine first. You can also name one node per rank
in role order. The first node runs the API.

```sh
./pulsar start <spec-id> --placement-nodes <node>,<node>[,<node>…]
```

The named nodes must be cabled as the recipe needs, which the launch check
reads from saved membership: on a full mesh any nodes are; on a ring a two-node
recipe needs two neighbours, a recipe that sets `NCCL_ALGO=Ring` needs each node
cabled to the next and the last to the first, in the order named, and any other
recipe on three or more nodes cannot start. On a ring, **Serve a model…** asks
for the pair of a two-node recipe and passes it to Prepare and Start in the same
order (see [Serve a model…](#serve-a-model)); on a full mesh the menu serves on
the default order, and the command line names other nodes. The named nodes may
leave out this node, or make it a rank other than the first. Every check, the
preflight and the launch then run on those nodes only; a node outside them that
does not answer does not block it. Start refuses, before any node is contacted
and with the reason, nodes that are not cabled as the recipe needs, a node that
is not a saved member, and a spec with a serving guard, which runs only as a
guarded trial. Nodes that are not cabled as the recipe needs fail the `fabric`
check, which names them, and are reported like any other blocker
(`fabric_incomplete`, with no fix and a note), in a dry run too. Each node's prepared copy serves one rank, so the same nodes in
another order need **Prepare** again in that order (`./pulsar model prepare
<spec-id> --placement-nodes <node>,<node> --yes`), after stopping a service
that still runs on the copies.

A spec runs as one service. Start reads the saved service records first: when
the spec is recorded on other nodes, in another order or under an earlier saved
cluster, it refuses (`service_recorded_elsewhere`) and names those nodes and
`./pulsar stop <spec-id>`, which stops that service or clears a record whose
containers are gone. A failed multi-node start retires its service's record
after it confirms every container is gone. You can retry on the same nodes.
`--replace` requires the default node order. For other placements, review
and stop the existing service before a new Start.

The service's API is on its first node. Start checks health, sends its test
completion and reports `url` at that node's own control address, and uses the
loopback address only when the first node is this machine, so another service
listening here on the same port can never answer for it. The API key, when set,
goes only to the first node, in the command that starts its container. Status
and stop find the service from its record: suggested `status` and `stop`
commands take no `--placement-nodes`, and a suggested start keeps it.

### Review a Flare installation

Select a Flare entry in **Browse catalog…** or **Serve a model…**.
For a [private schema-2 spec](CONTRACT.md#freeze-a-candidate-offline), use the CLI.
A draft, inspection or host report cannot start a service.
Check `result.serving_engines.flare` in `./pulsar contract --json`.
The `supported_versions` list includes both 0.7.4 and 0.7.7 for local files.
[Catalog admission](CONTRIBUTIONS.md#catalog-admission) covers the reviewed 0.7.7 image.

Use the Stack checkout on the controller. [Confirm membership and SSH trust](#confirm-membership-and-ssh-trust)
for exactly four GB10 nodes in saved ring order. Each cable needs two RoCE links.
Use IPv4 for control and RoCE on separate networks. Keep rank zero on the controller.
Each node needs one GPU, local storage and the same absolute path for the site directory.
Keep local candidates, site files, reports and logs private.

For a catalog entry, set `SPEC` to its complete ID. Run the [live host check](CONTRACT.md#check-a-frozen-flare-spec).

```sh
./pulsar flare check --spec "$SPEC" --check-site --json
```

For a private file, set `SPEC` to the complete ID in `candidate.json` and use these commands instead.

```sh
./pulsar spec verify --file candidate.json --json
./pulsar flare check --spec "$SPEC" --spec-file candidate.json --check-site --json
```

Read [the results for every rank](CONTRACT.md#reading-a-live-report), including failures and skipped checks.
A successful command can report blockers. `--check-site` inspects metadata only.
Repeat this check after configuring the site.
Resolve each blocker before the operation it affects.
For a catalog entry, omit `--spec-file candidate.json` from the linked examples.
For a private file, keep that option on the image, model and Start commands.

1. [Configure each node](CONTRACT.md#prepare-the-site-separately) with its own rank configuration,
   the required system call filter and the publisher trust record.
   Review the signer and terms separately. Pulsar cannot accept them for you.
   Only rank zero needs the private API key. Limit network access to the HTTP service.
2. [Preview image staging](CONTRACT.md#from-a-frozen-spec) for the pinned image.
   Choose a registry pull or a verified tag from rank zero.
   Review the missing ranks. For an approved transfer, pass the staging
   preview's `result.plan_id` with `--plan-id` and `--yes`. The host check has a different plan ID.
   Repeat the preview after a partial transfer.
3. [Acquire or restore](#acquire-or-restore-every-required-snapshot) the complete target snapshot on a confirmed home node.
   [Preview Prepare](CONTRACT.md#prepare-flare-snapshot-access) for all four ranks without `--node`.
   Check each `flare_access` action, including the serving home.
   The preview leaves readiness unchanged. For an eligible plan with only `verify` actions,
   [apply Prepare without grants](CONTRACT.md#prepare-flare-snapshot-access) after approval.
   If a copy needs a grant, confirm that host user 10001 should read those files.
   Preview `--grant-flare-access` separately. Review the paths and permissions before approval.
   Apply an approved grant with `--grant-flare-access --yes`.
   Pass the preview's `result.review_token` with `--review-token` to require the same plan.
   Without a token, approval applies to the current eligible plan.
   An interruption can leave partial grants. Inspect each affected node before another preview.
4. [Review any launch changes](CONTRACT.md#preview-flare-launch-settings).
   You can change the API port, concurrency within the signed limit and the cache shared by requests and draft storage.
   The model name, parsers and speculative decoding stay fixed.
   This adapter has no per-request context control.
   If you use a settings file, compare the settings IDs from `flare check` and the Start dry run.
   Follow [the settings review](#recipe-identity-and-deployment-settings) before Start.
5. [Check and start](CONTRACT.md#check-start-and-recover) with the selected spec.
   A dry run checks site contents, prepared files, images and host memory.
   Other containers can keep running if none has the Pulsar managed label and all serving GPUs are idle.
   Check their resource needs first. An idle application can later claim GPU or host memory.
   Menu Restart still requires only the recorded Flare container on each rank before Stop.
   Only an authorized Start runs container diagnostics and checks a completion.
   Start cannot grant access, pull an image, replace a service, bypass preflight or override memory checks.

#### Inspect and recover a Flare service

Keep a Stack installation that can read both private launch plan schemas.
The original configuration uses schema 7. Stack uses schema 8 for a port
other than 8000, a changed effective recipe or a nondefault cache mode.
Both use the same [inspection and Stop commands](CONTRACT.md#check-start-and-recover).
Use the full selected ID even when the effective ID differs.
Pulsar reads the recorded plan. You do not need the original settings file for inspection or Stop.

- Check `./pulsar inventory --json` after an interruption or failure.
  A failed launch attempts cleanup. An interruption can leave a partial service.
  Restore access to any missing node before deciding what remains.
- Use `./pulsar observe "$SPEC" --full --json` to verify the effective recipe, files and four containers.
  Check `./pulsar status "$SPEC" --json` for health, authentication and model discovery.
  Require both `result.verified` and `result.healthy` to be true before using the [Flare request example](#send-a-flare-request).
  A running service can have a URL even when the API check fails.
- For services outside the catalog, **Running services…** offers a refresh, logs and an eligible Stop.
  Use `./pulsar logs "$SPEC"` to inspect the recorded containers from the CLI.
  **Restart…** requires a catalog selection. Review a separate Stop before a fresh launch.
- Use `./pulsar stop "$SPEC" --json` only after confirming ownership and permission to stop.
  All four original nodes must answer, even if a rank never started.
  A retained service record blocks Start. If Stop fails, refresh inventory and review the remaining containers again.
  Stop retires the record after it confirms absence. It keeps the model files.

### Recipe identity and deployment settings

The selected spec identifies the original recipe. The effective spec identifies
the recipe that Start uses. Execution changes create a new effective spec ID.
Changing only the API port or a vLLM served name preserves that ID.
The deployment overlay provides site defaults. Explicit launch settings take precedence.
The private launch plan records the resolved deployment settings.
The catalog and published measurements stay unchanged.

For vLLM, check `serving_requirements.mutable_controls` and `serving_requirements.constraints.settings`
in the [catalog entry](#read-recipe-details). The available controls depend on the recipe.
Guarded trials and historical specs have no launch editor.

For a supported vLLM recipe, open **Serve a model… → Change plan… →
Launch settings…**. Check the available context, concurrency, cache per GPU,
port and served name. **Advanced settings…** can include batch, caching,
parser and automatic tool choice controls. **Review launch** checks the
combination. Inspect the changes, effective spec ID and pending checks before Start. **Cancel** discards
the current edit. **Reset changes** restores the recipe and site defaults.
A fresh Serve always starts from these defaults.

Speculative decoding proposes tokens for the main model to verify.
**Advanced settings… → Speculative decoding…** requires a
[reviewed pair](CONTRACT.md#reviewed-speculative-decoding) for the exact execution settings.
This checkout ships an empty [review list](../policy/speculative-modes.json), so the switch stays locked.
Without a match, leave the recipe default in place.
For a matching pair, **On** uses the fixed algorithm and **Off** selects plain decoding.
A context edit can remove the match. Restore **On** or undo that edit.
A port or served name change preserves the match.

Follow the [vLLM](CONTRACT.md#one-launch-settings) or [Flare](CONTRACT.md#preview-flare-launch-settings)
procedure for command-line settings. Add `--settings-file FILE --dry-run --json`
to the Start command for your selected spec and placement.
Review the resolved settings, effective ID, checks and pending checks.
Keep the same `--settings-file` and omit `--dry-run` for an approved Start.
Pass the complete `result.settings_id` with `--settings-id`, even if the file repeats the defaults.
Repeat the preview if the settings, deployment, policy or node order changes.
A matching ID grants no approval and cannot establish cache capacity.

For vLLM, use [legacy overrides](CONTRACT.md#legacy-overrides) separately from launch settings.
Do not combine `--override-file` with `--settings-file`.
With `--replace`, Start can defer a port that the recorded service uses.
Check the listener before replacement. Another process could still hold
the port after removal and prevent the new launch. Review any separate
Stop first. Restart can replay only a matching recipe and
endpoint. Use a fresh Serve to review changes.

Observation checks the recorded configuration. A Stack commit change alone requires no restart.

## Send your first API request

For Flare, follow [Send a Flare request](#send-a-flare-request).

For vLLM, use the `url` and `served` values printed by a successful ordinary start.
`./pulsar status <spec-id> --node <node>` also reports the observed API URL.
The URL already includes `/v1`; the model name is the served name, not the spec
ID. Use a client machine that can reach that endpoint. The loopback URL below
is an example for a client running on the API node; replace it with the reported
URL for your service, and replace `SERVED_MODEL` inside the JSON.

For a service without API authentication:

```sh
PULSAR_API_URL='http://127.0.0.1:8000/v1'
curl --fail-with-body --silent --show-error \
  "$PULSAR_API_URL/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"SERVED_MODEL","prompt":"Write one sentence about the Moon.","max_tokens":32}'
```

For an authenticated service, make the key configured at launch available in
the client's `VLLM_API_KEY` environment variable. Use this request instead,
again replacing the URL and `SERVED_MODEL`:

```sh
PULSAR_API_URL='http://127.0.0.1:8000/v1'
curl --fail-with-body --silent --show-error \
  "$PULSAR_API_URL/completions" \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${VLLM_API_KEY:?Set the service API key in this shell}" \
  -d '{"model":"SERVED_MODEL","prompt":"Write one sentence about the Moon.","max_tokens":32}'
```

If the client uses `API_KEY` instead, substitute that variable in the header. A key
loaded by Pulsar from its private `.env` is not automatically loaded into the
shell running curl. Changing a client variable does not change the running
service's configured key.

A successful request returns JSON with generated text in `choices[0].text`.
This small completion demonstrates API use; it is not an accuracy benchmark or
qualification result. A connection failure calls for checking the reported
endpoint and live status; an HTTP authentication error calls for checking that
the client and running service use the same key. See [troubleshooting](#troubleshooting).

### Send a Flare request

For Flare, verify the [recorded service](#inspect-and-recover-a-flare-service) first.
Use the rank-zero control address and the core model name from the verified service.
Set `PULSAR_API_URL` to the URL from `./pulsar status "$SPEC"`, including `/v1`.
If you read `api_url` from Status JSON, append `/v1` once.
Make the rank-zero key available privately as `FLARE_API_KEY` on the client.
Replace `SERVED_MODEL` with the core model name.

```sh
printf 'Authorization: Bearer %s\n' "${FLARE_API_KEY:?Set the Flare API key in this shell}" | \
  curl --disable --noproxy '*' --fail-with-body --silent --show-error -H @- \
  "${PULSAR_API_URL:?Set the verified API URL}/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"SERVED_MODEL","prompt":"Write one sentence about the Moon.","max_tokens":32}'
```

## Inspect a running service

For a distributed service, omit `--node` from Status.
For a frozen Flare spec, use the [recorded service checks](#inspect-and-recover-a-flare-service).

```sh
./pulsar status <spec-id> --node <node> --json
./pulsar logs <spec-id>
./pulsar inventory
./pulsar inventory menu
```

`status` leads with its answer, for example `spec 139908cf23bb: running and
healthy on spark-1; recipe and files verified`.
For vLLM, it requests `/health` once.
When the complete observation is unavailable, such as for a
service started before launch records existed, it reports the inventory's view
and says it is not verified, and why. It tells "no service exists" apart from
"a node could not be observed".

`logs` prints the recent output of the spec's containers, the last 200 lines
of each by default (`--tail N`), under a heading such as `spark-2 (rank 1) ·
exited`. It reads every rank, including containers that have exited, but only
containers the Stack owns, and it changes nothing. `--node` or `--rank` selects
one container, even of a multi-node service, and `--follow` keeps printing one
container's new output until Ctrl-C. It exits 1 when no container of the spec
exists and 3 when a node could not be observed; the other nodes' logs are still
printed. It has no `--json` form; `status --json` reports the service's state.
When a failed multi-node start removes its containers, only the logs that Start printed remain.

`inventory` lists each service with one section per container, headed by its
node's hostname. A multi-node service's nodes are listed in role order, each
with its rank, and the first is marked `serves the API`, as in
`spark-3 · rank 0, serves the API`. `inventory --json` keeps its own order.

By default, `inventory` reads Docker through `/var/run/docker.sock` on each node.
It uses the Docker CLI for custom connections, command overrides and unsupported API versions.
To use the Docker CLI on every node, run `PULSAR_INVENTORY_DOCKER_CLI=1 ./pulsar inventory --json`.

Open [Running services…](#running-services) and select a service.
The card gives the machines, model and observed port with the age of the inventory.
Pulsar checks that the inventory matches the launch record before offering
**Check health** and **How to connect**. The launch record states whether
the service needs a key. **Check health** requests the API's current status.
**View logs** opens the container output. **Verify running service** checks
the running service and its files against the recorded launch.
These health, connection and verification actions require a catalog entry.
For services outside the catalog, use the CLI to check status and verify the recorded service.

**Restart…**, **Switch to another model…** and **Stop service…** each require
a separate review of the services and machines to stop.
For independent launches of one recipe, **Stop service…** asks which machine.
Check the container state beside each machine name. An exited container
can still appear because Stop also removes it.
The cursor starts on **Back**. The confirmation starts on **No**.
Only the service list offers **Stop all services…**.

**Running services… → Detailed inventory…** opens the inventory menu.
Select a service and choose **Detailed status**, **View logs** or **Stop service**.
**Open in catalog…** shows the selected recipe with this inventory.
After local browsing, **Back** returns to the same service without another check.
After a catalog operation, Pulsar refreshes the inventory. If the service
has disappeared, Pulsar returns to the list.

If the selected spec ID conflicts with the service record, choose
**Refresh inventory**. Detailed inventory withholds service actions until
the IDs agree.

The standalone command `./pulsar inventory menu` uses the label **Service logs**.
It refreshes the inventory on return from the catalog.
The frame shows how long ago the inventory was taken and its UTC time, and
**Refresh inventory** obtains a new observation. Each service row names its
observed node count and the API port its rank 0 container runs with; nodes are
listed in rank order.

Catalog services come first. A Pulsar-managed service whose spec is not in
this catalog, for example one an experiment started, follows as its own row
ending `outside the catalog`. You can view logs and stop that service.
**Detailed status** and **Open in catalog…** require a catalog spec.
The standalone Stop runs `./pulsar stop` with the full spec ID,
which finds the containers by their Pulsar labels on every node, and its
question adds `This service was started outside this catalog.` It is offered
only when the inventory established safe ownership and every confirmed node
answered.

Inventory and Stop ask the same ownership question of every container. For a
service whose saved launch record places it off the default node order (see
[Stop and reclaim storage](#stop-and-reclaim-storage)), each container is
judged against that record: its name, launch plan and spec, and the node and
saved cluster its labels name. A service that matches reads as running on the
nodes its record names, and Stop is offered; one that does not is a mismatch,
with the reason in `inventory --json`.

The frame names, one line each, the containers this menu cannot act on, by
what they serve, their state and their owner, such as `vllm-port80 · running ·
not started by Pulsar · read-only`, and the unmanaged GPU processes with
their memory on each node. These stay read-only.

From Home, the inventory and catalog stop only the selected service.
Each stop has its own [target check](#stop-and-reclaim-storage).
If the scope changes, the new question starts on No.
Stopping a service that blocks file cleanup never resumes the removal.
Use **Running services…** for a global stop.

In the standalone inventory menu, **Stop every Pulsar service…** runs
`stop --all --yes` after a fresh inventory: its question lists each service
with the Pulsar-managed label and its nodes, says containers Pulsar does not
manage are untouched and files are kept, and defaults to No. **Open in catalog** opens the service's recipe in the catalog
menu with that inventory, so its frame and suggestion already know the
service; **Back** returns to the service with a refreshed inventory. **Show full inventory** retains the existing read-only view
of all detected workloads, including those outside the catalog.

Stop refreshes the inventory and shows the current scope before confirmation.
The catalog menu's **Stop** does the same, and both ask one question that names
the nodes the service was seen on and says model files, pins and archives are
kept. For a one-node recipe the catalog menu stops on one machine: where the
refreshed inventory saw the service, without asking, when it saw it on exactly
one confirmed machine; otherwise the machine chosen next. Its question names
that machine, and adds where the inventory saw the service when that is
elsewhere. Outcomes name the model and its spec.
It is unavailable when inventory has not established safe ownership and
observability, or a one-node service has ambiguous placement. The stop command
still rechecks ownership and can refuse; the menu does not bypass its guards.
After stop, the menu prints the outcome and how long it took, then waits for
**Continue**, as the catalog menu does (see
[operation outcomes](#operation-outcomes)). **Detailed status** and **Show full
inventory** open in the pager when their output is long. Detailed status adds
an outcome only when status answers no (exit 1) or cannot tell (exit 3).
Model files, pins and archives are retained. The ordinary `inventory` and
`inventory --json` commands remain read-only toward the cluster and change
nothing on a node; each run saves its observation on the controller for the
home menu's Serving line.

### Verify the recorded service and files

`pulsar observe --service-id ID --json` verifies the effective recipe, container
configuration and continuity on every rank, using normal metadata-based file
verification. Add `--full` to request a fresh full content audit. Archive
verification and verification of newly copied bytes remain full audits.
Creating, publishing or migrating an archive hashes its files in full as part
of publication and records that result as the archive's verification instead
of hashing the published archive again. `model archive verify` hashes the
archive in full.
Prepared-copy inspection in `model info`, `model check` and `observe` uses up to
three verification workers, with at most one per physical node. The batch covers
homes and prepared copies for every required snapshot; shared references to the
same physical copy are verified once. `--verification-jobs N` sets the bound;
use `--verification-jobs 1` for serial inspection. The mode is independent of
`--full`: normal calls still reuse valid metadata, and full audits still hash
every file. Final preparation checks use the same prepared-set inspection.
Copies, archive audits and publication keep their existing sequence.

A failed verification stops queued work and cancels active peer workers through
the same owned-worker cleanup used for interruption. Stack retains the original
failure and reports unconfirmed cleanup separately. Caller cancellation is tracked
separately from worker signal failures and node lease expiry, whose diagnostics
remain in the command's error response. Successful individual verifications may
refresh their records, but incomplete snapshot/rank coverage
cannot produce a ready prepared set. Results use a fixed snapshot and rank order,
independent of worker completion order.

Qualification uses normal Stack verification; legacy `files_verified` fields
remain in serialized records for compatibility but do not gate current
qualification or determine whether the serving runtime changed.

### Sample resources

`pulsar resources --service-id ID --jsonl` samples private node/container metrics.
To sample before launch, pass the original `--spec-file FILE` and the same
`--node NODE` or ordered `--placement-nodes LIST` as Start. For launch settings,
also pass `--settings-file FILE --settings-id ID` from the Start dry run.
Use legacy `--override-file FILE` separately. Repeat the dry run if the review
changes. Sampling never starts the model. Container metrics remain
unavailable until the matching owned recipe appears. Stop the stream to end
sampling; model services are unaffected. Each node's sampler runs until then:
if one ends on its own, such as when its SSH session drops, the stream writes
an error record naming its rank, says which node it was on stderr and exits 1.

### Measure where the time goes

`PULSAR_TRACE_TIMING` records where the time of a command goes. Set it to the
absolute path of a new file, or of a file that already holds timing traces. The
command's output and exit status do not change, and the trace is written shortly
after the command ends. Any other value stops with exit 2 before the command
runs.

```sh
PULSAR_TRACE_TIMING="$HOME/pulsar-trace.jsonl" ./pulsar inventory
python3 scripts/trace_timing.py report "$HOME/pulsar-trace.jsonl"
```

A trace holds times, counts, script names and node numbers. It holds no host
name, address, argument or other path. Time in programs that it does not follow,
such as `hf`, counts for the program that started them.

`scripts/benchmark_read_commands.py` runs the read commands many times and
reports the median and the spread. It contacts every confirmed node and changes
no saved record. Do not run it during a download, a preparation or a start.
Each timed read command starts with no open benchmark connection. Separate
empty-command measurements show the cost of reusing a connection.

`scripts/measure-ssh-latency.sh TARGET` runs on the computer that you connect
from, and needs no other file there. It compares an empty SSH command over a new
connection with one over a connection that is already open.

## Use Pulsar from an agent

On Linux, a local agent harness can start `pulsar mcp` as a Model Context
Protocol (MCP) server over standard input and output. Register a local stdio
server in the harness. Set its command to the absolute path of the
`pulsar` executable in the checkout you want to use, and set its arguments
to `["mcp"]`. For a harness that uses an `mcpServers` JSON section:

```json
{
  "mcpServers": {
    "pulsar": {
      "command": "/path/to/pulsar-inference-stack/pulsar",
      "args": ["mcp"]
    }
  }
}
```

Use `pulsar_mcp_server_info` to confirm the CLI path and its public contract.
Use `pulsar_models_list`, `pulsar_models_show`, or `pulsar_topology_show`
to read saved information without contacting nodes. Live inspection tools
name what they contact; for example, `doctor` can contact the local serving
API and the Hugging Face Hub. An acquisition preview may also contact the Hub
for metadata, but never downloads model files.

The tools inspect, check, or preview. They cannot change model files, services,
membership, SSH trust, or configuration. Start is always a dry run; model
acquisition, preparation, restore, and image staging are always previews.
Use the CLI directly to make changes. Some inspections take Stack's normal
coordination locks or refresh saved information:

| Tool | What it can save |
| --- | --- |
| `pulsar_inventory` | Service inventory on the controller |
| `pulsar_topology_detect` | Cluster changes noticed when valid membership is saved |
| `pulsar_model_budget` | Disk space and allowance observation on the controller |
| `pulsar_model_info`, `pulsar_observe`, `pulsar_start_dry_run` | Model-file verification records on the controller and relevant prepared-file nodes |
| `pulsar_status` | Verification records; if full observation fails, it can probe all confirmed nodes and save the fallback inventory |
| `pulsar_model_check` | Catalog observation, storage-menu freshness and verification records; a full check can also save archive verification |

A **running command** is a CLI process owned by this MCP session. A call
waits up to 60 seconds by default. If the answer is `running`, give its
`command_id` to `pulsar_command_get` to wait for the result, or to
`pulsar_command_cancel` to end the inspection. A result is returned once.
`pulsar_command_list` lists both running commands and finished ones with
uncollected results. The server runs at most four commands at once. It ends
its commands when the session closes, and cancellation does not undo records
the CLI has already saved.

Results can contain private paths, logs, or node details. Only enable the
server for an agent session where that access is appropriate. See
[MCP tool results](CONTRACT.md#mcp-tool-results) for how to read results and
find large outputs.

## Move, archive and restore

Choose the operation needed; these commands are not a required sequence.
The examples select `target`; for schema 3, repeat archive or recovery work
for each required snapshot using its declared name.

### Move a home or create an archive

```sh
./pulsar model move <spec-id> --snapshot target --node <destination-node> --yes
./pulsar model archive create <spec-id> --snapshot target --yes
./pulsar model archive verify <spec-id>
```

Recipes using identical model bytes share one snapshot archive. Movement
verifies existing bytes or a transfer before changing the home record.
A move, restore or archive copy to another node checks the source's file
list and sizes before sending, without reading the files. The received copy
is hashed in full before it is published as a home or archive; if its bytes
differ, nothing is published and the original home remains.
Archive and restore commands run in the foreground by default.
For detached execution, inspect the [job result](#controller-jobs).
If saving the controller's archive record cannot be confirmed after the archive
files pass verification, `model archive create` exits 1, keeps the verified
archive, and prints the read-only `model archive verify` command for that file
set. Under `--json`, it reports `archive_record_failed` (exit 1) with the
manifest ID, `record_state: "unconfirmed"`, and the verification command.
Correct the recording error and rerun archive creation to verify and record the
existing copy without replacing it.

Choose **Storage… → Archives… → Back up a model…**. The plan skips sets
with a verified backup on record at the active location. Each remaining
set needs its original files. Pulsar checks each step again before it runs.
If it finds an existing archive for that step, it verifies the archive
and never replaces it.

Choose **Verify backups…** to check the recorded backups against their
expected hashes. The result names any sets without a recorded backup.

Both operations require an archive location. If it is missing or
unavailable, choose **Set archive location…**. The same editor opens from
**Cluster… → Settings… → Archive location…**. Review the active location
after you return. Saving a location alone never starts a backup or restore.
Changing the location leaves the previous archives on disk.
A receipt from a different location cannot confirm that the current one holds a backup.
Use **Storage… → Move model files…** to move files between eligible machines.

### Restore after controller loss

Choose **Storage… → Archives… → Restore a model…**.
Select a catalog recipe. Pulsar searches the active archive location for its exact manifests.
A previous receipt on the controller is optional.
Select the file sets and a destination machine.
Review the revision, archive location, size and destination of each set.
The plan starts on **Cancel**.

A matching manifest identifies the files. Restore verifies their hashes before copying.
If a step fails, earlier restores remain. Select **Inspect files** to check each reviewed destination.
The scan reports registered originals and unconfirmed sets. It does not verify hashes or retry the restore.
Open **Restore a model…** again for a new review of the remaining sets.
Restore never starts a service.

After a successful restore, Pulsar checks the files again. Choose **Inspect files…** to see their locations.
**Prepare model…** opens a separate plan when the recipe and machines permit it.
After a backup, choose **Verify backup…** or **Manage model…**.
After a move, choose **Review new location…**.
These choices require a matching file scan. **Back** is selected first.

After controller loss, use a fresh public stack checkout, configure the
archive location and confirmed topology, select the catalog spec and restore.
The restored bytes must match the spec manifest before local records are
rebuilt. Restoration first checks the archive's manifest, file list and file
sizes, without reading the files. It does not hash the archive separately:
a copy on the controller's node compares every byte with the manifest, and
the new home is hashed in full before it is published on any node, so a
damaged archive never becomes a home. Use `./pulsar model archive verify` to
audit the archive itself. Prepare and start are subsequent explicit
operations. Restoration requires neither the private workbench nor access to
Hugging Face.

```sh
./pulsar model restore <spec-id> --snapshot target --node <node> --plan
./pulsar model restore <spec-id> --snapshot target --node <node> --yes
```

`restore --plan` and the menu's Restore preview show the selected snapshot's
file count and full payload size, the destination home root and observed free
space there. Restore plans a full snapshot copy with no existing bytes reused.
The displayed disk space after copying is an estimate, without filesystem
overhead or a reservation. Failure to observe free space leaves capacity
unknown; it does not bypass or replace the archive check, home-absence checks
or the explicit confirmation before restoration.

The nodes' homes can outlive the controller's records: a separate controller
machine, a deleted checkout, or control moved to another node. When they
survived, **Download** registers them without fetching anything: its plan
finds the home folder, and `--yes` verifies it against the spec manifest and
records it, offline. **Restore** always copies the whole snapshot from the
archive, so try Download's preview first. Download's discovery has the
[limits listed under acquisition](#acquire-or-restore-every-required-snapshot):
one home root per node, every file hashed when no record names the folder, a
refusal when the folder is on another node than the one chosen, and a stop at
a second matching folder.

```sh
./pulsar model acquire <spec-id> --snapshot target --node <node> --plan
```

Prepared copies on the serving nodes can survive too. While each node keeps
its own records, Prepare reuses them once the home is recorded again. When a
node's records were lost with the controller's, Prepare stops at that folder;
`./pulsar model prepare <spec-id> --adopt-unrecorded` takes it over after
hashing every file, and never changes a folder that does not match (see
[Prepare all serving nodes](#prepare-all-serving-nodes)).

Choose **Models… → Register existing model files…**.
When the scan finds files to review, **Storage… → Review unregistered files…** opens the same review.
Choose a recipe if several match. Review its expected files and machines.
Pulsar lists the folders it cannot register and explains why.
If the originals are on another recipe’s serving machine, choose the suggested recipe to register them.
If a machine did not answer or several original folders exist, check **Storage… → File inventory…** first.
When a complete scan finds no originals for a set, review **Prepare without starting…** for its restore or download.
Then review the serving copies for the first recipe again.
Pulsar checks original files before offering registration.
It checks serving copies after any required originals are registered.
Registration stops if a step would copy, download, replace or delete files.
Completed registrations remain if a later step fails.
Refresh model information before trying again.

After success, **Review registered files…** checks each registered folder again.
Select a file set when several were registered. The model menu opens for those exact files.

The standalone catalog (`./pulsar models menu`) works one spec at a time.
Choose **Model files and disk space
(checks nodes now)** in the catalog list first. When that scan found the home folder of a
required snapshot with no recorded home, the recipe's Files field reads `files
found on <host>, not in Pulsar's records; Download checks them`, and the
suggestion is **Download**, ahead of **Restore**. It needs no saved or current
check, since **Check now** reads homes from records only and cannot see that
folder; an outcome from this session, such as an interrupted operation, still
comes first.
Download's machine question then starts on that machine, labelled `files found
here, not in Pulsar's records`. The choice stays **Download**: its preview
says whether the files are reused. Only a scan from this catalog session
counts. **Models… → Models on this cluster…** and **Storage…** use a separate scan.

### Check archive integrity

The catalog's last archive-verification time is saved information, not current
archive health. Use **Verify archive** to perform a fresh, read-only integrity
check. Use **Check now** with full verification when the resulting observation
should also be recorded in local catalog state.

## Stop and reclaim storage

A menu that uses a reviewed stop names the affected services and machines.
After approval, the stop operation checks the saved membership, launch
records and exact container identities under the lifecycle lock.
A partial service can have fewer containers than expected.
The review lists the remaining containers by machine.
Every saved machine must answer. A changed or ambiguous placement blocks the stop.
If a target changed, refresh the service list and review the new selection.
After a partial failure, inspect the services before retrying.
The direct commands below select their targets at execution time.

Stop a service independently of storage cleanup:

```sh
./pulsar stop <spec-id> --node <node>
```

Omit `--node` for a multi-node service: it stops on all its nodes together.
For a guarded trial, follow its
[owned stop procedure](GUARDED_SERVING.md#observe-and-stop).

[Flare Stop](#inspect-and-recover-a-flare-service) requires the original saved ring.
If membership changes, Pulsar keeps the Flare record and refuses removal.

By default, vLLM places rank N on the node at saved position N, with
this machine first. Stop finds such a
service's containers there by their labels. A service whose saved launch
record places it on other nodes is stopped on exactly the nodes that record
names. Stop first checks that every confirmed node answers. On each recorded
node it removes only the container with the recorded name and launch plan
whose labels name that node and the saved cluster. It removes nothing when a
node does not answer, membership changed, or such a container does not match
its record, and says why. It retires the service's record only after each
recorded node shows its container gone; a record with no container left is
retired, and the output says so. A container with the service's name but
another launch plan is left and named, and `--node` is refused for such a
service.

For vLLM, a record saved under an earlier saved cluster, a one-node or multi-node
service's or a guarded trial's whose controller has exited, names containers
whose labels name that cluster, so Pulsar never removes them. Stop looks on
every node of the current cluster for the recorded container: its recorded
name and launch plan, and for a guarded trial its guard-run as well. When every
node answers and none has it, Stop retires that record only and says so; a
guarded trial's run directory keeps its own result. When one is found, Stop
removes nothing, keeps the record, and names the container, its node, the
`docker rm -f` command that removes it, and the stop to rerun. When a node does
not answer, nothing changes. A record, one-node or multi-node, that names a
machine no longer in the saved cluster is retired the same way when no node of
the saved cluster has its container; Stop warns that it did not check that
machine and to remove any container left there with Docker. A running guarded
controller is still refused first.

Stopping one spec asks no confirmation. To stop every Stack-managed service on
all confirmed nodes, run `./pulsar stop --all --yes`; without `--yes` it warns
and still runs until CLI contract 2 requires it. It stops each service recorded
off the default node order first, as above, then every other Stack-managed
container. A container off the default order that no record names is left:
the output names it, its node and the reason, and stop exits with status 1. So
is a container whose labels name an earlier saved cluster: the output says it
is left from an earlier saved cluster, that Pulsar does not remove it, and the
`docker rm -f` that removes it on its node. Inventory's page says the same
under that container.
While a guarded trial is recorded off the default order or under an earlier
saved cluster, `stop --all` refuses and names it with the `./pulsar stop` that
clears it.

From Home, select a service in **Running services…** for **Stop service…**.
For **Stop all services…**, stay on the list. Both ask for a separate
decision, starting on **No**. A new inventory identifies each service,
its machines and the containers to remove. The operation checks the same
targets under the lifecycle lock. If they changed, review the new list
before deciding again. Model files, pins, archives and evidence stay.
**Restart…** there is Stop then Start of the same recipe on the same nodes,
shown as a two-step plan that starts on **Cancel**; neither it nor **Switch to
another model…** passes `--replace`. Stopping removes containers only; no
model files are deleted.

Open **Storage… → Free up space…** to review cleanup options.
The menu lists the largest estimated gains first. Options include removing a
model from its serving nodes (Purge), removing it from the cluster (Purge, then
Remove home, with its archive state said and an offer to back it up first),
moving a home off a node past its reserve, and clearing unfinished copies.
The list explains why a model cannot be removed. For example, a service
may still use its files or another recipe may share a copy.
To pin or unpin copies, choose **Models… → Models on this cluster…**.
Select a model and use **Protect serving copies…** or **Remove protection…**.
See [Storage](#models-and-disk-space) for the full list of operations.

The full preview identifies each affected spec and file set, the revision,
the manifest and where the original files are. Protection and removal
of serving copies cover the complete recipe. Releasing a reference can
leave files for another spec. The preview names those shared copies.

The menu checks a download again under the storage lock. The selected machine,
revision and source files must match the review. Registration reuses the exact
files on the selected machine. If they disappear, registration stops before
it contacts the download source.

Preparation checks all required file sets and the work on each machine
before it makes changes. A reviewed registration cannot switch from
checking an existing folder to copying files into a missing folder.

For menu actions that pin, unpin, purge, move, back up files or remove originals,
Pulsar checks the reviewed step again while it holds the storage lock.
When several recipes can move the same files, select a recipe for the move.
A move must still use the selected file set, machines and transfer route.
If the destination files appear or disappear, review the move again.
Backup and restore must still select the same files and archive location.
Restore also checks the destination and whether the estimated space is
sufficient, insufficient or unknown. If the records
changed, the step stops. Check the files again before you proceed.
Earlier steps that completed stay in effect.

If you choose **Back it up first, then remove it**, Pulsar checks the files
again after the backups finish. Every required file set needs a verified
backup at the reviewed location. A failed backup, missing verification or
incomplete scan of the saved machines prevents removal. If removal would
change, review the new plan before continuing.

### Pin or reclaim prepared copies

The commands below are alternatives, not a sequence to run together. Pinning
protects prepared copies; unpinning permits their later removal. Use the complete
spec ID for `purge` and `remove`. Preview the intended cleanup before applying it.

```sh
./pulsar model pin <spec-id> --yes
./pulsar model unpin <spec-id> --yes
./pulsar model purge <spec-id> --plan
./pulsar model purge <spec-id> --yes
```

Stop retains files, pins and evidence. Purge refuses active or pinned prepared
copies and preserves homes and archives. It releases only the selected spec's
prepared copies: a copy another spec also uses is a shared copy, and its files
stay while any other spec uses it, even unpinned. A home used as a prepared copy
is released the same way. Only a prepared copy no other spec uses is deleted with
its files, after the usual ownership, container and incomplete-operation checks.
The menu's preview and question say how many prepared copies Purge deletes, with
their size when the plan records it, how many shared copies it releases, and how
many unfinished copies it clears, leaving out what it does not do. The result
counts the prepared copies released, the prepared copies whose files were deleted
and the unfinished copies removed (`bindings_removed`, `copies_removed` and
`preparations_removed` in JSON); when all three are zero it says **Nothing to
purge**. Container references
to a shared path, including stopped containers, still block purge. A container
that mounts any directory containing the copy, such as a whole home directory,
counts. The plan names each such container, its node, whether it is running,
and the mount, with a fix: Stop for a service Pulsar started, otherwise remove
the container or its mount. Pulsar never removes a container it did not start.
In the catalog menu, a blocked plan offers **Stop** for that Pulsar service
(asked first) and **Open Live service inventory**.

### Model files across the nodes

Use **Storage… → File inventory…** to inspect files by machine.
**Models… → Browse catalog… → Check model files on machines** opens the same list.
Choose **Refresh inventory** to repeat the file and disk checks.
The file set ID precedes the name. Select a row to see its full revision and ID.
If several specs use those files, choose **Select associated spec**.
Removing serving copies affects the complete recipe. Removing originals
affects only the selected file set. Review the machines before you confirm.
For a single model, choose **Models… → Models on this cluster…**.
The standalone catalog also offers **Model files and disk space (checks nodes now)**. The Model files page
lists model snapshots across every confirmed node,
including managed downloads that have no catalog recipe. You do not need to open
each recipe to see placement. Entering this menu always checks nodes and their
managed filesystems now; it does not present saved placement as current. The equivalent commands are:

```sh
./pulsar models files       # interactive overview
./pulsar model files        # read-only report
./pulsar model files --json
```

The overview shows each node's free space and folders, then the storage budget
table (see [prepared copies and storage estimates](#prepared-copies-and-storage-estimates)),
then one model-by-node table when it fits; narrow screens use stacked entries.
The budget is read after the file scan because it takes the shared storage lock,
as the cluster overview does; when it cannot be read, its line says **not
observed** with the reason and the files stay shown. The cells use words
(`home`, `copy`, `shared`, `pinned`, `in use`). Only when the words do not fit
do short codes (`H`, `P`, `used`) take their place, with a key under the table
that explains just what is shown. Pins, shared copies and container use are
marked separately; `in use` includes stopped containers. `?` means the node
could not be checked and `—` means the model is not in Pulsar's folders on that
node, never that it is absent from the whole machine. The
[Model files rows](#catalog-labels) of `./pulsar help labels` explain every
word. A node failure keeps observations from the other nodes. If only container
inspection fails, file placement remains visible and container use is unknown.
When a node or its pin records cannot be read, pins are unknown; saved pins or
shared copies in details are explicitly labeled as saved records.

Discovery reads immediate children of the configured home and prepared-copy
namespaces, explicitly configured overlay home roots, and locations named by
saved records. It does not search the filesystem broadly, follow internal
symlinks, register discovered files, or change model-library records; a home
folder no record names is a reason to try **Download**, whose plan registers it
(see [Restore after controller loss](#restore-after-controller-loss)). A download
with a valid acquisition record appears as an [Unfinished download](#recover-an-interrupted-download).
After an interrupted discard, a record without its staging directory appears as **Interrupted download cleanup**.
Other staging, including an unfinished preparation, appears as
an **Unfinished copy** under its node, and an unidentified managed path as
**Not recognized**; this page changes neither. When the node recorded an
unfinished preparation, its line names the spec, and Purge on that spec removes
it. A preparation record can outlast its staging directory. The scan lists
that record separately when it can confirm the directory is absent. Purge
clears the record and any matching files at its destination.
When two disks hold the same kind of folder, each **Free space** line gives
its paths. Declared file names and sizes are checked without hashing model
contents; presence is not proof of complete verified model identity or
readiness to serve. The **Checked** line gives the
age of the observations and each node's folder lines say what was read.
**Refresh** collects new observations; viewing details reuses the captured
result.

**Size per copy** is the model's listed size from its manifest for one complete
copy, not allocated disk usage or promised reclaimable space. A home used as a prepared copy and a
prepared copy shared by several specs each remain one physical location.
Archive information comes from saved verification records, with its time; archive
storage is not scanned by this overview and is never a cleanup target.

Close the page, then choose a snapshot for its paths and cleanup. That page
says, for each spec that can clean it up, what its Purge would free: the listed
size of the copies it deletes, leaving out shared copies and the home; or that
Purge is blocked, with what clears it: **Stop** for this spec's own service,
stopping another service from its own recipe or **Live service inventory**,
removing a container Pulsar did not start outside Pulsar, or **Unpin prepared
copies**. Purge covers every snapshot the spec has copies of and the unfinished
copies it recorded, so a pin or a container on another of its snapshots, or a
container that mounts its unfinished copy, blocks it too, and the line names
where. Each node is named once. The figure is a minimum when a confirmed node, or its records or
containers, could not be fully checked; a node outside confirmed membership
counts only where it holds the spec's copies. The snapshot
choice adds `frees N GiB` when one spec can clean it up and the figure is
complete. Purge's own preview rechecks every node before anything is deleted.

In the standalone `./pulsar models files` command, a registered snapshot
with one catalog spec opens that spec's existing **Stop**, **Unpin
prepared copies**, **Purge prepared copies** and **Remove home** menu. With
several specs, **Clean up through which spec?** asks first. Purge still covers
the selected spec's prepared copies; **Remove home** selects a snapshot. Every
mutation keeps its existing plan, confirmation and protections. Uncataloged or
unregistered files with no catalog spec are *view only*: the page is all the
menu shows for them, and discovery does not authorize deletion. A prepared copy
whose records were lost appears as a copy marked *not in Pulsar's records*.
Pulsar never deletes it; if Prepare for its spec is blocked by that folder,
**Models… → Register existing model files…** takes it over after checking
every file, or remove it outside Pulsar when it is not needed (see
[Prepare all serving nodes](#prepare-all-serving-nodes)).

To discard a downloaded model after trying it, stop its service, unpin and purge
its prepared copies, then choose **Remove home** and confirm. Both catalog and
lab homes can be removed without an archive. All protections apply to the shared
snapshot, not only the selected recipe; dependent copies from other recipes must
also be cleared. Recipes and experiment results remain.

### Remove an unused home

Removal deletes the downloaded model files in a home after its prepared-copy
dependencies are cleared. An archive is neither required nor checked, so removal
also works when archive storage is unconfigured, disabled or unavailable.
Review the preview and explicitly confirm:

```sh
./pulsar model remove <spec-id> --snapshot target --plan
./pulsar model remove <spec-id> --snapshot target --yes
```

For schema 3, name the snapshot whose home you intend to remove. Removal still
refuses container references (including stopped containers), unknown node state,
incomplete preparations and files that do not match managed ownership. Existing
archives are preserved. Recovery requires a usable archive or an available
download source; without either, the deleted files cannot be recovered through
Stack. The former lab-only flag `--discard-unpromoted` remains accepted for
compatibility but is no longer required; `--yes` confirms removal for every home.

### Shared-record compatibility

Sharing upgrades the affected private prepared-copy records to schema 3 during
the approved preparation. Their keys, paths and pins are preserved, and retries
reconcile partial controller/node upgrades. Older Stack code rejects these
records. Finish older model-library operations before the first shared prepare
and use the updated Stack for subsequent storage operations; downgrading its
code does not downgrade shared ownership. A preview never converts records.

There is no archive-deletion command. Catalog edits and ordinary cleanup never
delete archives; permanent removal belongs to deliberate storage administration.

## Troubleshooting

Read the affected node, blocker, and `Next:` command in the failed operation's
output. Investigate the reported condition before retrying. The table starts
with inspection; flags that allow downloads, replacement, or a memory warning
remain explicit decisions.

The image, memory and launch examples below assume vLLM. For Flare, check the [installation](#review-a-flare-installation).
If a Flare service might remain, [recover it](#inspect-and-recover-a-flare-service) before changing membership.

| Symptom | First check | Next action |
| --- | --- | --- |
| A model will not start | **Help and troubleshooting… → Diagnose startup problems…**, or `./pulsar start SPEC --dry-run` | Review each blocker. Use an available correction or follow the guidance for problems outside Pulsar. |
| Setup incomplete or a node unreachable | `./pulsar topology show`, then `./pulsar topology check` | Repair membership, SSH trust, or connectivity using [topology setup](#configure-topology-and-storage). |
| A confirmed node is gone for good | `./pulsar topology detect`, which names it as missing | Save membership without it with `./pulsar topology configure --remove-missing`; see [Inspect or change membership](#inspect-or-change-membership). |
| Saved membership is invalid, or this checkout should start over | `./pulsar topology forget --plan` | `./pulsar topology forget` keeps a private backup copy; then run `./pulsar topology setup`. |
| Download to a node fails, or doctor warns about `hf` there | `./pulsar doctor`, in that node's section | Install the `hf` CLI, or run `hf auth login`, on that node as the login user. These are warnings: the node can still serve. A Hub that could not be reached is not checked, not failed. |
| Docker unavailable | `./pulsar doctor` | Resolve the reported Docker or GPU-access prerequisite on the affected node. |
| Pinned image missing | `./pulsar image check <spec-id> --node <node>` | Review [image staging](#check-and-stage-the-image) for the same spec and nodes. |
| Model files missing or not prepared | `./pulsar model info <spec-id> --node <node>` | Acquire or restore missing homes, then prepare every required snapshot and rank. |
| Too little storage | `./pulsar model budget` and the operation's `--plan` | Review [storage cleanup](#stop-and-reclaim-storage); a preview does not reserve capacity. |
| Prepare blocked by a folder that no Pulsar record names | `./pulsar model prepare <spec-id> --plan`, which names the node and the folder | Inspect the folder on that node. To keep its files, prepare with `--adopt-unrecorded` (in the menu, **Models… → Register existing model files…**), which records it only if every file matches; if it is not needed, remove it outside Pulsar, then prepare again. Purge cannot remove it; see [Prepare all serving nodes](#prepare-all-serving-nodes). |
| Insufficient memory or a memory warning | `./pulsar inventory` and the failed start's memory report | Insufficient memory blocks start. `--accept-memory-warn` acknowledges only a warning; see [memory estimates](MEMORY_ESTIMATES.md) for the optional exact-spec estimate. |
| Existing service or port in use | `./pulsar inventory` and `./pulsar status <spec-id>` | Identify the owner; stopping, replacement, and a deployment-port change are separate choices. |
| `guard_unsupported` | `./pulsar models show <spec-id>` | Use the separately scoped [guarded serving](GUARDED_SERVING.md) procedure. |
| `historical_spec` | `./pulsar models show <spec-id>` | Read [historical compatibility](#historical-specs-and-current-observations); use a current spec for a new launch. |
| Launch or test completion failed | `./pulsar status <spec-id>`, `./pulsar logs <spec-id>` and `./pulsar inventory` | Inspect the reported remaining containers and their logs before retrying; failure does not always mean nothing is running. |
| API request fails | Reported API URL, served name, authentication, and `./pulsar status <spec-id>` | Follow [the request example](#send-your-first-api-request); distinguish endpoint, authentication, and service failures. |
| Interrupted operation or `cleanup_incomplete` | Retained command output; live status for serving, model info for files, image check for staging | Establish what remains before a conflicting retry. Unconfirmed cleanup is not proof that remote workers stopped. |

Replace placeholders and omit one-node placement flags for multi-node service
checks. A check that cannot observe a node does not establish absence. Catalog
observations are saved information; use the live checks above when state matters.
For JSON codes and exit statuses, see [the contract](CONTRACT.md#error-codes-and-exit-statuses).

### What start reports after a refusal or failure

For Flare, follow [Inspect and recover a Flare service](#inspect-and-recover-a-flare-service).
A failed Flare readiness check can trigger cleanup even after the API answers.

For vLLM, Start checks the topology first, then runs every independent check (image,
existing service, model files, memory, port) before it reports. It prints one
line per blocker with the affected node and one next step that can be pasted as
written, for example
`BLOCKED node_unreachable: spark-2 (rank 1): the node is unreachable over SSH. Next: ./pulsar topology check`.
Suggested start commands keep the flags you used. An incomplete topology or
fabric, an unreachable node, unavailable Docker or an existing service ends the
checks early, because later checks need every node or would be distorted by
the running service. A check that could not run is reported as such
(`*_check_failed`), never as the condition it checks. With `--pull-image`, the
image is staged only after every other check passes, so a start that is
blocked anyway changes nothing. It then copies the image from this machine
when this machine holds it, whichever nodes lack it, and calls the registry
only to add the pinned name on a node where the copy did not keep it (a node
that already holds the content under another name gets that call and no
copy). When this machine does not hold it, each node that lacks it pulls it
from its registry. The dry run's `image` line says which it would do. When
the pinned image is missing on a serving node and this machine holds it, the
`image_missing` line also offers a copy
from this machine on the same nodes: `./pulsar image stage <spec-id>
[--node <node> | --placement-nodes <list>] --plan`, then the same command with
`--yes`.

With `--replace`, start rechecks the image, removes the previous service
(ownership still proven), then rechecks memory and the port before launching.
Start's port check binds the port as the service does: a port held only by
connections that are still closing after a stop, for about a minute, counts as
free, and one a program still listens on counts as `port_in_use`. A node where
the check cannot run, for example because SSH fails, is `port_check_failed`:
whether its port is free is not known.
If a recheck or the launch then fails, nothing is running for the spec, and
start says so. After launch, start releases its locks while the service loads,
so `stop`, `status` and model-file work are not blocked; the containers'
references protect their files. READY is printed only after a test completion
succeeds. A launch failure prints a `FAILED` line (`container_start_failed`,
`start_incomplete`, `health_probe_failed`, `smoke_test_failed`,
`health_timeout`, `container_exited` or
`service_stopped`) that says what remains: a failed test completion leaves the
service running, a one-node service keeps its container for its logs, and a
multi-node start that never became healthy removes its containers. Where a
container remains, the note names `./pulsar logs <spec-id>` for more than the
last lines printed. It says
they were removed only after confirming it on every node; otherwise it names
the nodes left and suggests `./pulsar stop`. A multi-node start saves its
service record before its first container, or points the service's existing
record (a retry, or `--replace`) at its new plan. When it then fails and
confirms every container gone on every node the record names, it retires that
record and says so in one line; a record that names another plan by then is
kept, and the line says so. When a node could not be checked or a container
remains, the record is kept, and one line says so, why, and names `./pulsar
stop <spec-id>`, which clears it. An interrupted start removes nothing and keeps its record.
If the health probe fails, one-node start leaves the service in place and suggests checking its status.
Multi-node start reports whether cleanup succeeded on every rank.
If start exits unexpectedly for another reason after its launcher returned and
before the test completion succeeded, it reports `start_incomplete`: the
service may still run, and the line names `./pulsar stop`, which checks the
service's identity before it removes anything.

One multi-node start at a time launches a service: the same spec, saved
cluster and nodes in role order, which share one record and one container
name. Its launcher holds the service from the container check until it exits,
through the record save, every rank's start, the health wait and a failed
launch's clean-up. A second start of the same service at the same time is
refused before it checks containers or saves anything, with `BLOCKED
start_in_progress` and `./pulsar status <spec-id>`, and an error line that
names the start that holds the service. Wait for its readiness result.
To interrupt it, use its terminal or [cancel its controller job](#controller-jobs).
A start that comes after the service's containers exist is
refused by its checks as `service_exists`, as before. `--replace` also waits
for the start that holds the service: while that start still waits for its
service to become healthy, `--replace` is refused with `start_in_progress` and
removes nothing.

When a failed rank's container log (its last 400 lines, read once before the
clean-up removes the container; the last 80 or 120 are shown, as before) holds
the engine's own refusal for free GPU memory at its startup
(vLLM's `Free memory on device … on startup is less than desired GPU memory
utilization`), Start quotes that line once with the node and rank and says
that the engine measures free GPU memory when it starts, that the reading
varies from one start to the next, and that a retry can pass. Start's own
memory check before launch is separate and unchanged. The same blockers appear in `start --json`
error details; see [the public contract](CONTRACT.md). A spec with a serving
guard is refused by ordinary start before any check as `guard_unsupported`.
Use the separately owned [bounded guarded serving](GUARDED_SERVING.md) path
for an explicitly scoped trial. Read-only `start --dry-run` remains
available for its prerequisite planning.

### Interrupt a start

Ctrl-C interrupts a foreground start. Use `job cancel ID` for a detached start.
Neither action removes a service. Before launch, start
says `Interrupted before launch; nothing was started.` After launch, an
`INTERRUPTED start_interrupted` line names the service's node and what start
was doing, for example
`INTERRUPTED start_interrupted: spark-1: start was interrupted while the service was loading; it keeps loading. Next: ./pulsar status <spec-id> --node spark-1`,
followed by the stop command that removes it. A multi-node start interrupted
while its ranks were starting names the rank; that cluster is incomplete and
cannot serve until it is stopped and started again. Removing a service is
`stop`'s job: it takes the lock, probes every rank and confirms the containers
are gone. `start --json` reports the same record in its `cancelled` error.

## Menu reference

### Home

Each visit to Home reads saved records without contacting any machines.
After setup, Home shows a summary, six destinations and Exit.
When space permits, blank lines separate groups. They have no cursor stops.
Returning from a destination selects that choice again if it is still available.

| Choice | Opens | Same as |
| --- | --- | --- |
| **Serve a model…** | The steps the model still needs. Review each required stop separately. See [Serve a model…](#serve-a-model). | The plan lists the commands. The result shows which commands ran. |
| **Running services…** | What runs, how to connect, and Restart, Switch and Stop; see [Running services…](#running-services). **Detailed inventory…** opens the inventory menu. | `./pulsar inventory`, then the commands each choice names |
| **Models…** | [Browse catalog](#models) from saved records, or choose **Models on this cluster…** to check files and disk space. | `./pulsar models list`, or `./pulsar model files` and `./pulsar model budget` |
| **Storage…** | [Disk usage and file management](#models-and-disk-space). Select a task with the arrow keys and Enter. | `./pulsar model files` and `./pulsar model budget`, then the commands each plan lists |
| **Cluster…** | The cluster's one place; see [Cluster…](#cluster). | `./pulsar topology show`, then the commands below |
| **Help and troubleshooting…** | [Startup diagnosis, diagnostics and guides](#help-and-troubleshooting). | `./pulsar help` |
| **Exit** | Leaves the menu; Esc does too. | |

The [summary](#catalog-labels) shows the age of each saved observation.
Returning to Home updates the ages even when the records have not changed.
Ages stay fixed until you leave the screen.

- **Cluster** gives the saved machine count and the result of the last check or discovery.
  **Cluster… → Check cluster health** checks again.
  **Review detected changes…** shows changes to the machines or network.
- **Services** describes the last [service inventory](#terms).
  **Running services…** checks again and shows how to connect.
  Only a complete inventory can establish that no service was running.
- **Storage** shows how much each machine could still copy at the last [storage budget](#terms) check.
  **Storage… → Free up space…** shows options when a machine exceeds its reserve or copy budget.
- **Attention** identifies the destination for changes, failed checks or an unreadable archive setting.
  When the catalog has recipes but no recorded original files, it suggests
  **Models… → Register existing model files…**.
  An empty or unreadable catalog gives no such suggestion.

On smaller screens, Home shows counts and shorter ages such as `2 min ago`.
A machine missing from the inventory or budget has unknown results.
The summary gives the least room for copies only when each machine has a known amount.
When space is limited, Home folds warnings into the summary and omits secondary details.
Use the arrow keys to reach choices on another page.

Every `./pulsar inventory` and `./pulsar model budget` run, including those
from **Running services…**, **Models on this cluster…**, **Storage…** and
**Check cluster health**, saves its observation on the controller in
`.pulsar/service-inventory.json` and `.pulsar/storage-budget.json`; every
discovery and cluster check saves `.pulsar/cluster-changes.json`. None is ever
tracked. Home shows `Not checked` when it has no saved observation.
If a saved record is unreadable, run the indicated check to replace it.
A lock beside each record prevents an older inventory from replacing a newer one.

Without Gum the menu does not open; `./pulsar` names the commands behind its
choices instead.

### Serve a model…

**Serve a model…** answers with a plan: the steps the chosen model still
needs, which the operator approves once.

1. **The cluster change check.** On entry it runs one discovery (`./pulsar
   topology detect --json`, which saves the changes noticed) unless the saved
   record is for the saved membership and under ten minutes old. With no
   change, or only nodes kept as only down, the list follows at once. A change
   opens [Review detected changes…](#cluster). You can choose **Serve on
   the cluster as saved**. If running services prevent an otherwise valid
   save, the menu can offer to stop them, save the change and continue.
   The plan starts on **Cancel**. **Stop services and save membership**
   leads to separate confirmations for Stop, saving membership and
   recording SSH identities. **Prepare without starting…** never offers a stop.
   If the stop is declined, refused or incomplete, the menu skips the save
   and enrollment. After a successful stop, those services stay down until
   you start a model. The next plan reuses each file copy that still verifies.
   A plan whose serving nodes include one that did not answer the last
   discovery says so and does not run.
2. **The list.** Each recipe of each model, told apart by what differs
   (context, node count, an 8-character image digest, or `recipe 1 of 2` when
   nothing differs), with one readiness phrase: `running on …`, `ready to
   start`, `needs copying to … · …`, `needs its files checked`, `needs
   restoring from its archive`, `needs downloading · …` or `needs …; the
   cluster has …` (see the [Serve labels](#catalog-labels)). On a saved ring
   a recipe on one or two nodes names its machines, such as `needs its files
   checked on … · copies recorded on …`. The phrases come
   from saved records and one service inventory, which the menu reuses while
   it is under a minute old.
3. **The machine.** For a one-machine recipe, **Serve a model…**,
   **Switch to another model…** and **Prepare without starting…** ask
   which machine to use. For Serve and Switch, the list includes reachable
   machines with working Docker and sufficient cold-start memory. If none pass,
   a machine can still appear, marked `stop required`, when stopping a running
   service the plan can stop would release memory. Start then rechecks memory.
   Switch stops the service it switches from anyway, so that service's machine
   appears as `stop required` even when other machines pass, and the new model
   can replace it in place. **Prepare without starting…** starts and stops
   nothing, so it lists every reachable machine with working Docker. A machine
   without the memory to start the model now comes after the others, marked
   `files only; not enough free memory to start now`, and still receives the
   files; a later Start checks memory there again. The chooser names the
   machines it could not check, and says so when none qualify or when running
   services could not be checked.
   **Restart…** asks no machine question: it starts the service again on the
   node it runs on, and Start runs its own checks there. The menu allows 15
   seconds per node for the memory check. It skips a node that times out and
   checks the next one. Each choice shows available memory, occupancy and any
   memory warning. The cursor prefers an idle node. Among equally eligible
   nodes, it prefers the recorded files location. Start repeats the selected
   node's checks before launch. On a saved ring, a two-node recipe asks which
   two neighbouring machines serve it, one choice per cable: this machine
   and its neighbour at rank 1 first, which is what Start uses when no
   machines are named and where the cursor starts; then this machine and its
   other neighbour; then the other pairs in cable order. Each choice names
   both machines and the one that serves the API: the one earlier in the
   saved order, unless this saved cluster's records show the recipe's copies
   complete only in the other order, which Prepare used; that order is
   offered instead, so Start finds each rank's copy. Each choice also says
   what saved records and the service inventory taken on entry already show
   there: its copies recorded in that order, its model files on one of them,
   a service running. The plan's first line names the pair again, and its
   Prepare, serving image and Start steps name it with `--placement-nodes`,
   in that order, unless it is the pair Start uses without naming machines. **Back**
   or Esc returns to the list with nothing planned. Any other multi-node
   recipe, a recipe that passes data around a loop of its nodes
   (`NCCL_ALGO=Ring`), and every recipe on a full mesh serve on the saved
   node order, as `./pulsar start` does, and ask nothing; serving nodes are
   never chosen from discovery.
4. **The plan.** The previews that can run now, in order: a model files scan
   when a required snapshot has no home, the restore plan, the `hf`
   prerequisites of the node a download goes to (one Hub request; a missing or
   unusable CLI blocks that node and **Change plan…** offers another, a rejected
   login warns, an unreachable Hub is not checked), the prepare plan once
   every snapshot has a home, the image plan and Start's dry run. Missing
   files come from files found on a node that no record names, then the
   archive, then a download to the first serving node. Download and Restore
   take a multi-node recipe's home only on a saved rank below its node
   count, so for a pair at other saved ranks of a ring the files go to the
   first of those nodes and Prepare copies them to the pair. The steps follow in a
   fixed order: files, copies (Prepare takes over copies that still verify and
   counts them as not copied; where another recipe's prepared copy already
   holds the same files on a serving node, Prepare records it for this recipe
   too, nothing is copied, and the two recipes share it; the step is left out
   only when every copy is already recorded for this recipe), the serving
   image, then **Stop** of whatever is
   in the way, then **Start**, so a failed download or copy leaves the running
   service running. Stopping a service and pulling an image from its registry
   are always their own steps; nothing passes `--replace` or `--pull-image`.
   On a serving node, a service this plan cannot stop (containers Pulsar did
   not start, or a Pulsar service the inventory found unsafe to stop) blocks
   the plan while any of its containers runs or the inventory could not say.
   Containers Pulsar did not start that have all exited hold no port and no
   GPU memory, so the plan names them in a note, leaves them alone and stays
   runnable. Start checks the port and memory itself. A planned Stop answers
   Start's port or memory refusal or warning only when the stopped service runs
   on a serving node: the service **Switch to another model…** leaves, when it
   runs elsewhere, frees no port or memory there, so the plan stays blocked. Pulsar also
   reports other GPU processes. **Prepare without starting** does not start or stop
   services. It can prepare files while another service uses the API port.
   Steps whose preview cannot run yet (Prepare before a home exists, Start
   after a blocking check) are named as estimates. A memory warning that
   Start's dry run accepted is shown before approval: Start itself refuses on
   it, and no plan passes `--accept-memory-warn`. The screen says what a failure leaves
   and whether the API will require a key. Commands name the spec by its
   complete ID; the outcome shows a catalog spec's 12-character prefix where
   the command accepts one. Each plan starts on **Cancel**.
   From Home, check the selected spec, recipe, machines and original file locations.
   Choose **Start model**, **Switch model** or **Restart service** as applicable.
   A stop requires a separate review. **Prepare without starting** runs only the
   reviewed preparation steps. Confirm each image transfer separately. Check
   the source, destination machines and exact image digest before you confirm.
   If the transfer plan changes, review it again. Declining leaves completed
   steps in place and prevents later steps, including stops and starts.
   Check the original file revision and any archive location. A different file
   set, source, placement or copy operation requires another review. After a
   download or restore, review any proposal to share or take over existing copies.
   The standalone menu keeps **Go ahead** and
   **Get it ready, but do not start**.

   From Home, **Change plan… → Serving machines…** reopens the machine or neighboring
   pair selection at the current choice. The first machine serves the API.
   A change rebuilds the plan for review. Restart keeps the service's machines.
   Pulsar checks the saved machine order before each step. If the cluster
   changes, review a new plan. Check any completed steps before you continue.
   Other changes include the archive or a download, the node that keeps the files, and the serving
   image's source. When both sources are possible, choose **Pull the serving
   image from its registry instead** or **Copy the serving image from this
   machine instead**. **Recipe details…** shows recipe details, published results, and
   **Compare with another recipe**. Compare lists the other recipes and shows
   `./pulsar spec compare` of the two in the pager.

   If the full plan and its choices cannot fit together, the pager opens
   first. Close it to review the changes with **Cancel** selected.
   **Show full plan** reopens the same preview. Resizing also resets the
   choice to **Cancel**. If the changes still cannot fit, enlarge the
   terminal to approve. **Recipe details…** and any available **Change plan…** stay
   accessible. The stop before saving a cluster change uses the same
   review and keeps the affected services visible with **Cancel**.

   In the Home menus, approving a plan does not approve a stop. Before
   Stop, a fresh inventory must agree with the plan. Review the named
   services and machines together. **No** is selected. The operation
   rechecks the group under one lifecycle lock before removing any
   container. Switch keeps the previous service until the last stop.
   If a service changed, make a new plan. After a partial stop, inspect
   **Running services…** before you retry. Start does not run in either case.
5. **The run.** Each step runs its own preview when its turn comes, then its
   command. A step that is blocked, or would do what the plan did not say,
   stops the run before it changes anything and offers **Plan again from the
   state as it is now**. The result lists completed steps.
   From Home, an unsuccessful Start checks the requested service and any previous
   service. Incomplete inventory leaves the current state unknown. To restore
   a service, select its previous recipe and machine order when offered.
   Pulsar needs a matching unmodified launch record and a current catalog recipe.
   It rechecks the machines and inventory after your choice.
   If only the memory warning prevented Start, review the warning.
   Home can offer **Start MODEL with less free memory than recommended**
   only after it confirms the recipe and obtains a complete inventory.
   The recipe must have no remaining containers. The selected machines must
   have no managed containers. The retry adds `--accept-memory-warn` to
   `./pulsar start SPEC`. Approving the initial plan never approves this retry.
   After an interruption, inspect the result before any retry.
   After an interrupted file operation, choose **Check model files**.
   After interrupted image staging, choose **Check serving image**.
   Both checks use the reviewed machines in the same order. Neither repeats the transfer.
   After an interrupted Start, choose **Check the service now (read-only)**.
   After an interrupted Stop, reopen **Running services…**.
   The outcome lists the commands that ran, in order, under
   `Same as:`. The cursor starts on **Back**. Press Enter or Esc to leave
   the outcome without another action. Select the memory warning override
   or a previous service restart explicitly. The override applies to one
   attempt with the same spec and machine order.

Startup diagnostics, blocked catalog plans and cluster change reviews also
start on **Back**. A plan to stop services before saving membership starts
on **Cancel**. After a failed check, use **Refresh services** or
**Refresh storage information** to check the affected machines again.
**Try another path?** starts on **No** after an archive location error.
Ctrl+C leaves a prompt with status 130.

### Running services…

**Running services…** takes a new inventory on entry (`./pulsar inventory
--json`). The list selects the first service even when only one exists.
Press Enter to inspect it. Back returns to the same row while it still exists.

The list reuses its observation for up to one minute. **Refresh services**
and **Refresh service information** request a new one. **Detailed inventory…**
opens the inventory menu. The list refreshes on return because that menu
can stop a service. A Stop or Start also invalidates the previous observation.

`No Pulsar service is running` requires a complete inventory. Otherwise
the list names any machines that did not answer. An incomplete or unreadable
inventory offers **Run diagnostics** (`./pulsar doctor`). Closing the report
returns to the same choices. Use **Refresh services** to check again or
open **Detailed inventory…**.
See the [Services labels](#catalog-labels).

The service list identifies a running service by its model and machines.
For example, `MODEL running on NODES · port PORT` includes a port only if
Pulsar observed it on the API machine. `exited containers of MODEL remain
on NODES` identifies stopped containers. A long name keeps its end.
When the catalog contains recipes, the list adds `· outside the catalog`
to a service without a matching recipe. If the catalog is empty, open the
service card to check for **Started outside this catalog**.

```
<model> running on <node-1>, <node-2> · port 8000
  Seen       by the service inventory less than a minute ago
  Recipe     Selected and effective spec [abcdef123456]
  Model      <served name> · name for requests
  API        http://<address>:8000/v1
  API key    No key required for this service
  Health     Not checked. Choose Check health.
```

Pulsar compares the observed machines, container IDs and launch labels with
the active launch record. The observed port must match the recorded port.
A loopback address works only on the API machine. The API key requirement
comes from the recorded launch. The example reads a required key from
`VLLM_API_KEY`. Pulsar never prints the key.

If Pulsar cannot establish these facts, it withholds the request example
and health check. You can still inspect logs and review an eligible stop.
The card also lists GPU work and containers outside Pulsar's control.

| Choice | Does | Same as |
| --- | --- | --- |
| **Check health** | Check the API and show the age of the response. | The `/health` request used by `./pulsar status SPEC` |
| **How to connect** | Confirm the launch and show a first request. | Recorded service and current inventory |
| **View logs** | Show output from the listed containers. Press **q** to return. | Only the selected container IDs. The command `./pulsar logs SPEC` can also show a replacement. |
| **Verify running service** | Check the recorded effective recipe, containers and model files on every serving machine. | `./pulsar observe --service-id ID --json` with inventory checks before and after |
| **Refresh service information** | Update the observed state and placement. | `./pulsar inventory --json` |
| **Show report again** | When the service report does not fit above the choices, reopen it in the viewer. | Uses the captured report. |
| **Open in catalog…** | Open the selected spec with the captured service information. | `./pulsar models show SPEC` |
| **Restart…** | Review a Stop followed by a Start with the same recipe and machine order. The plan starts on **Cancel**. The card explains when Restart is unavailable. | For one machine, `./pulsar stop SPEC --node NODE`, then `./pulsar start SPEC --node NODE`. For a distributed service, see the plan for the machine order. |
| **Switch to another model…** | The Serve list; the plan it builds stops this service directly before Start, even when the new recipe uses other nodes. | the plan's commands |
| **Stop service…** | Review the selected service and its machines. Only the approved containers can be removed. | `./pulsar stop SPEC --node NODE` for one independent launch. Omit `--node` for a distributed service. The menu also checks container identities. |
| **Stop all services…** (list only) | Review every managed service and machine together. | `./pulsar stop --all --yes` with the same additional check |

Without `--node`, `./pulsar stop SPEC` can stop every independent launch of the same recipe.
The direct command acts immediately. Check the machine before you run it.

An override can change the recipe used at launch.
**Modified recipe** shows the selected and effective spec IDs when the inventory records both.
Published results apply to the selected spec. Use them only as a reference for a modified recipe.
When you use **Open in catalog…**, reading a recipe or its results keeps the
service inventory, even after a minute. Under **Advanced operations…**,
**Service logs** reads only the selected containers. **Verify running service**
and **Stop service…** check the original selection again, even after preparation.
If the service changes, return to **Running services…** and select it again.

For a service outside the catalog, you can refresh its information,
read **View logs** and use **Stop service…** when eligible. Stop and
Restart are left out while the inventory has not established that Pulsar can
stop the service; the card says why, naming a node that did not answer:
`Stop not offered while <node-3> does not answer, because Pulsar cannot see
everything the service runs`.
None of these choices passes `--replace`, `--pull-image` or
`--accept-memory-warn`. When a complete inventory shows no services,
the list offers **Serve a model…**, **Refresh services**,
**Detailed inventory…** and **Back**.

### Models…

**Models…** opens a menu without contacting machines or starting a storage check.
**Browse catalog…** uses saved observations. Search for a model, filter by
machine count, compare recipes and read published results without checking
machines. **Check running services** reads the service inventory.
**Check model files on machines** opens the file inventory and disk budget.

Select a recipe. **View recipe** is the default and shows its saved configuration.
For supported recipes, **Serve model…** and **Prepare without starting…** open
the planner for that exact recipe. Preparation never stops or starts a service.
**Published results** describe the selected catalog recipe. If the service
uses a modified recipe, use these measurements for reference only.
**Diagnose startup problems…** runs Start's checks without starting the model.
Each shortcut checks the selected recipe before it contacts machines.

**Verify files…**
offers a file check, a full audit and backup verification where available.
An audit hashes every required file and can take many minutes. Backup
verification covers all declared archives.

After an interrupted restore, choose **Verify files… → Check model files**
before retrying. If **Create backup…** fails (exit 1), including when Pulsar
cannot confirm that it saved the backup record, the backup may already exist.
Keep the current archive location while verifying it:

- To check every backup, use **Verify files… → Verify backup (all declared archives)**.
  In the standalone catalog, use **Storage and archive… → Verify archive**.
- To check one named file set, run `./pulsar model archive verify SPEC --snapshot NAME`.
  The command output and menu outcome show this read-only command under
  **Verify this file set** after a failed or interrupted backup of a named set,
  below the command that ran.
  The full check stops at the first failure.
  For example, a missing target can prevent the check of the draft.

Verification does not save a backup record. If the copy verifies, correct the
recording error. Then review **Create backup…** again for that same file set.
Pulsar verifies the existing copy before recording it. It never replaces the copy.

**Advanced operations…** groups the eligible operations for this recipe.
**Launch options…** checks prerequisites and serving images. It can also
stage an exact image after approval. **Storage and archive…** includes
the file audit and backup verification shortcuts.

Download, restore, move, backup and removal of original files each use one
file set. For recipes with several sets, select the name, such as target
or draft. Check the full revision and the recorded original location.
Recovery lists sets without a recorded location first.
From file inventory, **Remove original files…** stays on the selected
file set. If only another set has recorded originals, this action stays hidden.

Preparation, protection and removal of serving copies apply to the entire
recipe. Review the affected machines for each set. Releasing a reference
can leave the original files or a shared copy on the machine.

See the
[standalone catalog](#before-cluster-setup) for read-only browsing before setup.

**Models on this cluster…** lists the files and machines from the last scan.
It checks files and disk space when fresh observations are unavailable.
**Refresh model information** requests another scan.
A recorded [unfinished download](#recover-an-interrupted-download) has a separate entry for recovery.

Choose a model revision. **Files and locations** shows the full revision,
manifest and locations. When several recipes use the same files, select the
recipe for the operation. Review all affected file sets before confirmation.
After a change, the menu looks for that model, revision and manifest again.
**Protect serving copies…** pins copies. **Remove protection…** unpins them.
Neither action deletes files. Use **Move files…** to change the machine
that holds the originals. **Create backup…** and **Verify backup** use
the same location and reviews as **Storage… → Archives…**.

Files without a recipe can still move, receive a backup, have that backup
verified or be removed when the saved manifest matches. If that manifest is
missing, **Download a model without a recipe…** can recover it. Choose the
same revision and machine. Review what will be reused before you approve.

**Register existing model files…** checks original files and serving copies
that lack records. The plan shows what can be registered and what needs
further recovery. Registration never requests a download.

**Browse catalog…** and **Serve a model…** share three controls above the recipes.
**Search by model name…** matches part of the model or organization name, ignoring case.
**Filter by machine count…** uses the number of machines the recipe requires.
**Clear filters** removes both restrictions. These controls use the local catalog.
They never check machines. Serving keeps its usual checks when you enter and when you select a recipe.
Returning from a recipe keeps both filters. Clearing them keeps the selected recipe when it still exists.

When you enter the catalog, file management, running services, serving,
Cluster or Help from Home, the title shows your route. A narrow terminal shortens the
beginning of the route. From the third submenu, **Home** follows **Back**.
It returns directly to Home and selects the destination you opened.
Confirmation screens do not offer this shortcut.

Back returns to the recipe, service or file choice you opened if it is
still listed, even when another item now occupies its old row. For example,
leaving **Switch to another model…** without running a plan takes you back
to the service that opened the list. A plan always starts on **Cancel**.

Several catalog recipes can share one local model. In **Models on this cluster…**,
choose **Open in catalog…** and select a recipe. After you read the recipe or
its results, **Back** returns to the same recipe in the list. After an operation,
Pulsar refreshes the model information.

### Models and disk space

**Storage…** shows the latest file scan and storage budget with their ages.
Opening this overview starts background checks for the rest of the menu session.
Use the arrow keys and Enter to select an action. Choose **Back** or press Esc
to return to Home. Pressing `q` also leaves the overview.

- **Disk usage by machine** shows capacity, available space, the reserve and
  the copy limit. Use the arrows to scroll. Press Esc to return.
  **Used or reserved** is capacity minus space available to your account.
  The operating system can reserve some space. **Copy files** counts file
  sizes in the serving-copy folder. Several folders can share the same disk.
- **File inventory…** checks the machines and shows the detailed file list.
- **Free up space…** and **Move model files…** open the existing plan choices.
- **Archives…** offers backup, restoration, verification and archive configuration.
- **Review unregistered files…** appears when the scan finds files to review.
- **Refresh storage information** requests a new file scan and budget check.

Storage reuses each result if it is less than a minute old when requested.
A storage change makes both checks due. A service change makes the file scan due.
If another session is checking the same data, the menu shares its results.
A slow check can finish even if the other result ages past a minute during the wait.
If the shared cache is unavailable, the controls check the nodes directly.
**Refresh storage information** requests new observations. Each operation
checks its plan against the machines before changing storage.

Start in **Models…** to work with one model. Start in **Storage…** to
compare disk usage, inspect files or work with backups. A file set can
belong to more than one recipe. Check the list of affected recipes and
machines before you approve any change.

| Choice | Effect | Command |
| --- | --- | --- |
| **Models on this cluster… → Resume download…** | Check retained files and review the remaining transfer. | `./pulsar model acquire --recover ID --node NODE --plan` |
| **Models on this cluster… → Discard unfinished download…** or **Continue discard…** | Review permanent removal of the selected stage. | `./pulsar model acquire --discard-acquisition ID --node NODE --plan` |
| **Models on this cluster… → Finish cleanup…** | Review removal of the acquisition record after discard removed the staging directory. | `./pulsar model acquire --discard-acquisition ID --node NODE --plan` |
| **Models… → Download a model without a recipe…** | Resolve the revision, review reusable files and save a manifest for the selected machine. | `./pulsar model acquire --model-id ORG/NAME --model-commit COMMIT --node NODE --manifest-out FILE --plan` |
| **Models… → Browse catalog… → Prepare without starting…** | Review the original files, serving copies and image. Preparation never stops or starts a service. | `./pulsar model acquire`, `model restore`, `model prepare`, `image stage` as needed |
| **Models on this cluster… → Protect serving copies…** or **Remove protection…** | Pin or unpin a recipe's copies. Its original files stay in place. | `./pulsar model pin SPEC --plan` or `./pulsar model unpin SPEC --plan` |
| **Models… → Register existing model files…** or **Storage… → Review unregistered files…** when available | Check originals and serving copies before recording them for a selected recipe. | Use the menu for registration alone. Standalone commands can download or copy files. |
| **Storage… → Move model files…** | Select the original files and a destination. A dependent copy, mounted folder or incomplete scan can block a move. | `./pulsar model move SPEC --snapshot NAME --node NODE --plan` |
| **Archives… → Back up a model…** | Review the sets without a verified backup on record. Use **Verify backups…** to recheck existing backups. | `./pulsar model archive create SPEC --snapshot NAME --plan` |
| **Archives… → Restore a model…** | Select the archived sets for a catalog recipe and the machine that will hold them. | `./pulsar model restore SPEC --snapshot NAME --node NODE --plan` |
| **Archives… → Verify backups…** | Read each recorded archive and check its hashes. | `./pulsar model archive verify SPEC --snapshot NAME` |
| **Storage… → Free up space…** | Review estimates, affected files and recovery options. Select one option to open its plan. | `./pulsar model purge SPEC --plan`, `./pulsar model remove SPEC --snapshot NAME --plan` or the move preview above |
| **Refresh storage information** or **Refresh model information** | Request a new file scan and budget. | `./pulsar model files` and `./pulsar model budget` |

Commands with `--plan` preview the change. Check the machines and files.
Replace `--plan` with `--yes` only when you approve the change.
Use `--snapshot NAME` for a named file set. Use `target` for the serving model.
For files without a recipe, see [Files that no recipe uses](#files-that-no-recipe-uses).

For [downloads without a recipe](#download-a-model-before-it-has-a-spec),
review the resolved commit and destination. Before downloading, Pulsar
compares the files, machine, manifest and archive state with the approved
preview. Changes require a new review. **Show full plan** includes the
manifest path when the short view omits it.

**Free up space…** groups the choices by what they would remove or move.

- `Remove MODEL from NODES: frees SIZE` deletes the copies only that recipe
  uses (Purge). Pulsar keeps the original files and any copies another recipe
  still uses. The size estimate excludes those files. Purge also clears the
  unfinished copies recorded for that recipe.

  Check the original files and backups for each set, including the draft.
  If a set has no usable originals or backup, you may need to download it again.
- `Remove MODEL from the cluster: frees SIZE` deletes the copies of every
  recipe that uses those files, then each home (Purge, then Remove home).
  The plan identifies other recipes that need the same original files.
  Review the last backup verification for each set before confirming removal.
  It is offered only when every recipe that uses the files can be purged and
  needs no other files. A copy two of those recipes share frees nothing
  through either one's estimate, though both Purges together delete it, so
  the figure then reads `frees at least`. A recipe served from its home only
  releases the reference to that home. The plan lists this step.
  Restoring a backup requires an accessible archive location.
- `Move the files of MODEL from NODE to NODE: frees SIZE on NODE` is offered
  only when a node is past its storage budget's reserve, another node's homes
  folder has room for the files after its reserve, and nothing depends on the
   home. A move needs your approval. **Move model files…** lets you select
   an eligible destination even when the current machine has enough space.
- **Clear unfinished copies** names the model, machines and number of recorded
  copies that never finished. The scan does not measure their sizes.

**Space to recover is unknown** sorts after measured estimates, including
**0 bytes**. An estimate marked **at least** counts only the known part.
A plan can also clear unfinished copies or release the last reference to a
shared file. Overlapping options are alternatives. Do not add their estimates.

**Free up space…** also explains why some files must stay.

- For a serving model, check **Running services…** before considering a stop.
- For protected serving copies, **Remove protection from MODEL** opens a separate
  plan. Removing protection leaves the files in place.
- Shared files stay while another recipe needs them. The report also names
  containers outside Pulsar that use the files.
- If Pulsar cannot check every copy, it cannot offer removal or estimate the space.
  Refresh the storage information and review the result again.

Unrecorded downloads and files without a recipe can also appear here.
Pulsar keeps unrecorded files and never deletes an archive.

#### Files that no recipe uses

A download can have no recipe yet. A recipe can also leave the catalog.
Pulsar identifies the remaining files by model, commit and manifest.
**Models… → Download a model without a recipe…** saves a manifest under
`.pulsar/manifests/` in this checkout. File operations require a valid
manifest for those exact files. The commands use `--manifest FILE`
in place of a spec.

- **Free up space…** shows the estimated space you can recover and the
  last recorded backup check. **Back up first, then remove…** opens a
  new review. It can recheck a recorded backup or create a missing one.
- **Move model files…** lets you select a machine with enough room.
- **Archives… → Back up a model…** offers eligible originals.
  **Verify backups…** checks the recorded archive.

Each step checks its manifest again. A change to the selected files stops
the plan. Pulsar preserves originals that a serving copy or container uses.
It also preserves them when the file or container checks are incomplete.

If the manifest is missing, select the same model, commit and machine in
**Download a model without a recipe…**. Check that the preview will reuse
the files. The saved manifest survives removal of the model files.
To recover removed files, select the same model and commit. When Pulsar
finds an existing backup, it refuses the download and shows the restore preview command.

#### Register existing files

Use **Models… → Register existing model files…** if records are missing
on the controller or a serving machine. Home may suggest registration
when the catalog has recipes but no recorded originals. **Storage… →
Review unregistered files…** opens the same review from the file scan.
Select a recipe when several match. Check the folders and machines for
each step.

- `Record the files of MODEL found on NODE (SIZE) as its home`, one step per
  home folder of a required snapshot that no record names: Download's own
  reuse (`model acquire SPEC [--snapshot NAME] --node NODE`). The step holds
  only if Download's preview answers `reuse` for that node; it never
  downloads. A recipe that serves on several nodes keeps its home on one of
  them that is on a saved rank below its node count (on a ring, a pair at
  other ranks keeps it on such a node instead), so the folder must be there.
- `Take over the copies of MODEL found on NODES after checking every file`, one
  step per recipe: `model prepare SPEC --adopt-unrecorded` (see [Prepare all
  serving nodes](#prepare-all-serving-nodes)), the only place the menu passes
  that flag. It comes after any step that records the model's home, since
   Prepare needs a registered original. The plan marks the step as an
   estimate until it can check the new record. Registration rejects a
   preview that would copy files to another machine.

Registration checks the files against their expected hashes. Large sets
can take time. An interrupted step leaves completed registrations intact.
Review these files before you try again. Registration does not download,
copy, move or delete model files.

The plan explains incomplete folders, duplicate originals and copies that
do not match a serving machine. A missing response leaves the files on
that machine unknown. Inspect **Storage… → File inventory…** and refresh
the scan when all machines answer. If a recipe needs new files, choose
**Prepare without starting…** and review the separate transfer plan.

#### Review a storage plan

Each storage plan shows its steps, what changes, what stays, and what
happens if a step fails. The cursor starts on **Cancel**.

If the full plan and its choices cannot fit together, Pulsar opens the
plan in the pager. Close the pager to see the changes and **Cancel**
together. **Show full plan** opens the same plan again. Resizing the
terminal restores **Cancel**. If the changes still cannot fit with the
choices, enlarge the terminal before approving the operation.

From Home, each approval names its operation. **Backup recorded** shows
when a previous verification succeeded. A failed check can leave that
record in place. Recovery may still require a download.

To check the backups before removing originals, choose **Back up first, then remove…**.
You can choose it even if every set has a record. This choice opens
the archive settings if the location needs attention. After setup,
Pulsar checks the selected files again. If a cleanup step would now delete
more copies, review the files again.
The revised plan starts on **Cancel**. Confirm the combined operation
separately. Pulsar checks every required set, including
sets with saved backup records. It verifies existing backups and creates
missing ones. If any required backup fails or remains incomplete, Pulsar
reports progress and removes nothing.

After backup, Pulsar scans the files again. If the files or their use change,
review the new removal plan before proceeding. If you interrupt the first
cleanup preview, the completed backups remain. No removal has run.

Pulsar runs the available previews before showing the plan. The preview
for removing the home must wait for Purge, so the plan marks it as an
estimate. Before each change, Pulsar checks the step again with
`--plan --json`. It stops if the step is blocked or would exceed the
approved changes. Backup verification reads files without a preview.

The outcome lists the commands that ran under `Same as:` when an equivalent
command exists. Registration omits this list. On their own, `model acquire`
can download files and `model prepare --adopt-unrecorded` can copy files.

Without Gum the page does not open; it names the commands behind its choices.

### Before cluster setup

Home shows the [next setup step](#confirm-membership-and-ssh-trust) first.
**Browse catalog (read-only)…**, **Help and troubleshooting…** and **Exit**
are always available.

When remote machines still require SSH setup, **View saved
cluster information** appears below the catalog. It runs `./pulsar topology show`
to display saved machine names, positions and control addresses without
contacting any machine. Close the report with Esc or `q` to return to Home.
The cursor stays on this choice while it remains available.

For invalid membership, **Forget invalid cluster configuration…** opens the
existing preview. Review what Pulsar removes and keeps. The question starts
on **No**. After a confirmed Forget, Home offers **Set up this cluster…** again.

**Browse catalog (read-only)…** lets you select a published spec, inspect
its summary, details and published results, or compare it with another
catalog spec, then return with **Back** or Esc. It offers no storage or
serving operations. The same catalog browser is available directly as
`./pulsar models menu --read-only`. Command-level prerequisites and
confirmations still apply to all operational actions after setup.

### Cluster…

**Cluster…** opens on a frame from saved records only: the nodes, how many
answered the last check and when, whether the links and SSH identities were
verified, and the changes noticed with their age, then the blocking issues the
last check found. Opening it probes nothing. The frame is drawn again only
when a saved record changed. Its choices:

- **Check cluster health** runs one read-only report, each source under its
  own spinner: discovery (`./pulsar topology detect`, which saves the changes
  noticed), the membership check (`./pulsar topology check`), the SSH identity
  check (`./pulsar ssh-trust check`), diagnostics with every node's
  prerequisites (`./pulsar doctor`), the service inventory (`./pulsar
  inventory`) and the storage budget (`./pulsar model budget`, last, because
  it takes the shared storage lock). The report shows the changes noticed, then
  every saved node by hostname: its status, SSH identity, its checks (each
  warning and blocking issue with its fix; `hf` findings are warnings),
  memory, disk and services, then the archive and API key settings, the
  sources that could not be observed, and a verdict. A long report opens in
  the pager. When the pager closes, one line for this check stays on screen,
  for example
  `Checked   16:13:05 · no blocking issue · 4 of 4 answered · 3 warnings`:
  when it started and what the verdict counts, with the nodes that did not
  answer named. Blocking issues, nodes that did not answer or were not
  observed, and checks not observed come first, and when a node or a check
  was not observed the line does not say "no blocking issue". So the frame
  above, which still shows the check saved before, is not the only result in
  view. **Check again** prints a new line; **Show report again** does
  not, because the line is still on screen when the pager closes. Its findings are
  saved beside the changes noticed, so home and this frame show them later.
  The report offers **Show report again**, **Check again** and **Back**.
  **Review detected changes…** also appears if discovery found changes
  or did not finish.
- **Run diagnostics** checks the machines with `./pulsar doctor`.
- **Review detected changes…** appears when discovery found changes or
  did not finish. If discovery did not finish, choose **Check cluster health**
  to try again. Pulsar cannot save membership from an incomplete discovery.
  When discovery finds changes, compare the saved machines with the results.
  A long report opens in the pager. The choices depend on which machines answered.
  - every member answered: **Save the cluster as it is now** (`./pulsar
    topology configure`);
  - a member did not answer: **Keep NODE; it is only down**, which records
    the answer beside the changes so the question is asked again only when a
    later discovery sees different changes (the node stays under Attention),
    or **Save the cluster without NODE** (`./pulsar topology configure
    --remove-missing`), whose question lists the files recorded on that node
    first;
  - a member that answered but cannot be a member is never left out: fix it
    on that machine;
  - while the saved inventory shows a Pulsar service, saving is refused with
    the service named and how to stop it (`./pulsar stop SPEC`).

  When a save would change the nodes' positions, as when a reinstalled machine
  joins after the saved nodes, the screen shows each node's old and new
  position: multi-node recipes use the first nodes in that order. Configure
  asks its own question; this menu's choice leads there. After a save, Pulsar
  records the nodes' SSH identities with their own question and fingerprints
  (`./pulsar ssh-trust enroll`), and says that Prepare takes over each copy
  that still verifies, with nothing copied again.
- **Manage machines…** shows saved machines and lets you check machines,
  network links and SSH identities. **Discover machines…** and
  **Look for a machine by address…** show candidates. Neither saves a machine
  automatically. **Review membership changes…** shows a fresh proposal.
  Review it before you confirm. You can also choose **Record SSH identities…**
  or **Run guided setup…**.
- **Settings…** includes **Archive location…** and **API key information**.
  The first opens the shared editor (`./pulsar configure archive-root menu`).
  The second reports where a future launch reads `VLLM_API_KEY` or `API_KEY`.
  It checks the environment and this checkout's `.env` file without running
  shell expressions. It never requests or displays the key. Running services
  keep the authentication settings from their launch.
- **Forget this cluster…** opens the `./pulsar topology forget` plan. It lists
  what Pulsar will remove and keep. The confirmation starts on **No**.
  After you forget the cluster, Home offers setup again.

### Help and troubleshooting…

Help offers diagnostics and guides before and after setup. Startup diagnosis requires a configured cluster.

| Choice | Same as |
| --- | --- |
| **Diagnose startup problems…** | `./pulsar start SPEC --dry-run` for the selected machines |
| **Run diagnostics** | `./pulsar doctor` |
| **How serving works** | `./pulsar help workflow` |
| [Glossary](#terms) | `./pulsar help terms` |
| [Status labels](#catalog-labels) | `./pulsar help labels` |
| **Command reference** | `./pulsar help` |

Close a guide to return to Help. **Back** or Esc returns to Home.

**Diagnose startup problems…** lists recipes from saved records. Select a
recipe and, when needed, a machine or an ordered pair. Pulsar checks startup
without starting a service. The report distinguishes passed, failed and skipped
checks. See the [Why labels](#catalog-labels).

Choose an available correction. Some problems, such as a missing cable,
require work outside Pulsar. Returning to the report shows the previous result.
**Check again** repeats the checks for the same selection.
Review any new plan before proceeding. Pulsar asks separately before it stops a service.

### Catalog operations and confirmations

Open **Models… → Browse catalog…** and choose a recipe. **Advanced operations…**
contains individual actions for that recipe. **Back** or Esc returns to the
previous screen. **Home** skips intermediate screens.

The standalone catalog (`./pulsar models menu`) stays open until **Back**
or **Exit**. Each operation returns to the same recipe with its
result and any recovery guidance. It lists operations in lifecycle order and keeps storage
maintenance under **Storage and archive**. Where the terminal is wide enough,
each choice adds what it does, such as **Prepare — copy files to every serving
node** or **Pin prepared copies — protect from purge**. **Verify running
service**, after **Live status**, opens `observe` for the spec in the pager: it
rechecks the running service's recipe, container configuration and prepared
files on every rank. **Service logs** opens `logs` for the spec. **Storage and
archive → Full file audit (slow; hashes every file)** opens `model info --full`,
which hashes every prepared file and can take many minutes. All three only read,
so they ask nothing; a one-node recipe first asks which machine. An operation is left out only when
saved records rule it out, and a **Not shown** line names it, the reason and
what makes it available: a location set in **Cluster… → Settings…** on
the home menu, or a home that **Download** or **Restore** records. A serving
guard points to a guarded trial (`./pulsar guarded --help` and
[guarded serving](GUARDED_SERVING.md)); a historical spec has no such fix. **Check now** records file
observations only, so it never changes what is shown.
**Download** remains available when a home is recorded, and **Restore** remains
available when an archive location is configured. A home record can outlive its
files; these operations' live previews decide whether recovery or reuse is
possible. For a recipe with required snapshots, every snapshot remains
selectable for recovery, with unregistered homes listed first.
**Start** is also left out for a spec with a serving guard, which this Stack
cannot run through ordinary start. `models show` marks it
`Start not supported by this Stack`, and no suggested step leads toward Start.
One **suggested** next step comes from the same saved records and this menu
session; it is a starting point, not a readiness check. `models list` and
`models show` print the same step as a command. A download or restore names
the node the saved records already use; without one it leaves `--node` out and
goes to the default destination (the deployment overlay's placement, or this
node), while the menu asks for a node. Its question says what the machine is
for, such as "Which machine should hold the model files?", and each machine
is named by hostname with what saved records place there: "home recorded
here", "prepared copy recorded here", or "same files prepared here for
<spec>" where another spec's prepared copy of the same snapshot is recorded.
Nothing is probed to build the list.
For a one-node recipe the cursor starts on the machine saved records name
(the home, else a prepared copy); **Download**, **Restore** and **Move home**
start on no machine, because choosing where the files go is the decision.
**Live status** asks no machine question: status uses the service's recorded
node. **Stop** takes its service inventory first and asks only when that
inventory did not see the one-node service on exactly one confirmed machine,
because Stop without a node removes the service's containers on every node.
The catalog list groups the specs by model, in catalog order: the model's
name once, in bold, then a line for each spec that starts with its 12-character
prefix, and a blank line after each model. A withdrawn spec stays at the end,
under a second heading of its model. A spec's line names, in this order, any
warning (`withdrawn`, `start unsupported`), the facts that tell recipes of one
model apart, the spec's node count, a service seen in this menu session, the
same short saved state as `models list` and the spec's state. Another spec's
prepared copies of the same files are named in the recipe instead, with the
nodes that hold them. The node count is left out only where a fact or the
service's words give the same count: a 3-node spec seen on all its nodes reads
`running on 3 nodes`, and one seen on a single node reads
`3 nodes · running on 1 node`. State is metadata, never a gate. No part is
cut: a part that does not fit on the line starts the next one, two columns
further in. With the cursor on a model's
first spec, the model name belongs to that choice and is selected with it.
When the catalog has several recipes of one model, each of their lines names,
after the spec prefix, the first recorded fact that differs: the node count
(`2 nodes`), the context (`context 1M` for `--max-model-len 1048576`, `context
500K`), `max sequences`, `quantization`, or else a short image digest; where
that leaves recipes alike, the next fact that differs is added. No fact is ever
cut. Only a model name longer than its line is cut: without its organization
where no other model reads the same, then in the middle so its end stays. The
Start question names the same fact after the model,
such as "Start deepseek-ai/DeepSeek-V4.1-Flash-1017 (context 1M) on …?", except
a node count, since it already names the nodes. Any other model name that does
not fit is cut the same way. Storage mutations run the
operation's own `--plan` preview and show a one-to-three-line summary of it:
what changes, where, how much, and the headroom left, or that nothing would be
copied, deleted or changed. A question then names the model, nodes and
consequence, and says so when nothing would change. Choose **Yes**, **Show full
preview** or **No, change nothing**; No is selected first, and Esc also changes
nothing. **Show full preview** shows the complete plan with exact byte
counts. After you close the preview or resize the terminal, Pulsar shows
the question again with **No** selected. If the question and choices
cannot fit together, **Yes** is unavailable. Enlarge the terminal to
review the decision.

A blocked plan names its first blockers and their fixes. It offers
**Show full preview**, **Stop** and **Open Live service inventory** when a
Pulsar service's container blocks it, and **Back**. **Back**
or Esc leaves the current menu or cancels an action prompt to its containing
menu. Cancelling a launch or storage sub-action keeps its submenu open. Archive
configuration also stays open after a saved or declined change until **Back**.
Long read-only output opens in a pager when it runs past a few lines: **Show
details**, **Published results**, a comparison, a full storage preview,
the **Help and troubleshooting…** pages, **Run diagnostics**, **Host diagnostics**, **Detailed status**, the full inventory, and
saved membership or its check.
↑/↓ scroll, `/` searches, and q or Esc returns to the menu; shorter output
prints in place. Ctrl-C at a choose, input, confirmation, **Continue** or pager
prompt exits the menu with status `130`, including membership and SSH
enrollment confirmations.

Opening the catalog probes no node. The spec list always ends with **What the
labels mean**, which opens the [catalog labels](#catalog-labels) and also
appears in read-only browsing. **Check running services (service
inventory)** in the spec list runs `inventory --json` once and keeps the
result while the catalog menu is open; like every inventory run, it is also
saved for the home menu's Serving line. Leaving it for the root menu starts
over. The list then says when it was observed and which nodes were not, and
each spec's line names its service, such as `running on 3 nodes`. The recipe frame's **Running?** field gives the state, nodes, source
and age; **Live status**, **Start** and **Stop** in the same catalog menu
update it, and the newest observation wins. Live status exit 0 means a service exists, not
that it is running. A node that was not observed, or a failed node probe,
makes the state unknown, never "not running". Stop for a one-node recipe acts
on the selected node only, so other nodes read as not observed since. A
request rejected before it ran (exit 2) keeps the earlier observation. After 10 minutes an observation reads "last seen", never
as current. A spec with a service seen in the session suggests **Live
status**; while its service state is unknown, or not observed since a Start
or Stop, Live status is suggested before Start. Before setup, the read-only
catalog does not offer the check.

After a successful **Start** or **Live status** in the catalog menu, and
after inventory's **Detailed status**, a **Connect** card follows the
command's output when the service is running. It shows the API URL with
`/v1`, the served model name, and whether the service was started with an API
key, read from its recorded launch plan ("not recorded" when Live status saw
the service only in the inventory). It ends with a copyable request like the
ones in [Send your first API request](#send-your-first-api-request), with the
URL and model filled in. The key is never printed: the request reads it from
the client's `VLLM_API_KEY`. A loopback URL works only on the API node, and
the card says so.

### Operation outcomes

Each operation ends with an outcome worded by its
[exit status](CONTRACT.md#error-codes-and-exit-statuses), then an indented line
with the status, the time taken and where to look. The outcome stays on screen
until **Continue** (Esc also continues), so the command's output can be read
before the menu redraws. A preview that fails waits the same way; a blocked
plan waits at its own choices, and a declined confirmation returns at once.
`✓` is success. A "no"
(exit 1) reads by action: after **Live status**, `▲ … is not running` means no
node runs it, so starting it won't conflict; after **Create backup**, the backup
may already exist on disk (for example, if recording could not be confirmed), so
verify the copy before retrying; a refused Start, a failed check or a blocked
launch check is marked `✗` and its reasons are in the output above.
`?` marks an outcome Stack could not establish (exit 3). After Live status it
means a node could not be observed, so do not start the model yet; after an
action it names the inspection to run before retrying. A request rejected
before it ran (exit 2) changed nothing. A refused `--plan` preview changes nothing. In the catalog menu, a command ended by a signal
(128+signal) is reported as an interruption, as described next.

Each outcome shows the command that ran, such as `Same as:
./pulsar model restore 139908cf23bb --node spark-1 --yes`, so it can be
repeated or scripted. It is the command the menu ran, in its operator form:
the spec as a 12-character prefix where the command accepts one, and nodes by
hostname. `--yes` and `--accept-memory-warn` appear only when the menu passed
them; a failed preview names its `--plan` command. A command that fits the
line stays on one line. A longer command breaks only between its arguments,
never between an option and its value, and every line but the last ends with
` \`, so the lines paste as one command:

```text
Same as:
  ./pulsar start 139908cf23bb \
    --placement-nodes node-a,node-b,node-c,node-d
```

### Interruptions and recorded checks

During a catalog operation, Ctrl-C requests interruption from the existing
command; the menu resumes when that command exits. The menu does not infer
confirmed cleanup, absence of a service, or unchanged files from the exit code.
It labels the interruption even when a concurrent command completion returned
zero and retains the command's output. After backup creation, verify the
backup. For a named set, use the command under **Verify this file set**.
The standalone catalog suggests **Check now** for other storage changes,
**Live status** for Start or Stop, and **Check serving image** for image staging.
You decide when to run the check. Existing
backend cleanup and retry behavior continues to own retained staging and service
resources. Other command menus retain their command's interrupt exit status.

A nonzero **Check now** that saved an observation is reported as recorded
findings, rather than an execution failure. Missing or changed files can be a
completed check's result; an interrupted or unrecorded check still needs a retry.

A recent check that found missing or changed files suggests acquisition,
restoration or preparation even when it recorded blockers. A check that found
the files prepared, with no blocker, suggests **Start** at any age, because
Start rechecks the files, image, nodes and memory before launching; the Files
line shows how old that check is. Unknown file observations, and missing,
changed or blocked ones more than a day old, still suggest **Check now**,
except where this session's Model files scan found the home folder of a
snapshot with no recorded home: that suggests **Download** with or without a
check (see [Restore after controller loss](#restore-after-controller-loss)). A
check that records a result clears the previous operation's pending check; one
that could not record a result does not turn earlier readiness into a new
Start suggestion.

Operations that verify what they record move straight to the next step. After
a successful **Download** or **Restore**, which verify the files before
recording the home (a Download that reuses a recorded home checks it as Check
now does), the suggestion is the next required snapshot without a home, then
**Prepare** once every snapshot has one. After a successful
**Prepare**, which ends by verifying the prepared copy on every serving rank,
the suggestion is **Start**, which rechecks its prerequisites. Prepare saves no
observation, so the frame's Files field reads `prepared in this session (…);
saved check: …` until the next Check now. Other storage changes still suggest
**Check now**. A failed storage change can have partial effects.
After a backup fails, verify the files in the archive before retrying.
Each operation keeps its own preview and confirmation.

### Launch options

**Launch options** provides shortcuts for the selected published catalog spec:

- **Check launch prerequisites** runs the existing `start --dry-run` checks.
  It does not launch or stage images. Its output identifies checks, such as the
  multi-node preflight, that will run only during an actual Start. After it,
  and after **Start**, one line sums up the checks: `✓` passed, `✗` failed,
  `•` shown but not blocking, and `–` not run because an earlier blocker ended
  the checks. `start --json` reports the same list as `checks`.
- **Check serving image** runs `image check` on the selected serving nodes.
- **Stage serving image** previews `image stage` before confirmation.
  For vLLM, choose between pulling the exact catalog digest from its registry and copying the
  serving image from this node. Copying never silently falls back to a pull.
  Staging does not start or replace a service or select a different image.
  From Browse catalog, the confirmation names the exact image, source and
  destination machines. Before transferring anything, Pulsar compares the
  current image, cluster, ordered machines and image states with that review.
  If they differ, request a new preview.

**Start** continues to run its existing checks. If it refuses the start only
because of a memory warning, the menu offers one separately confirmed retry
with `--accept-memory-warn`, for the same spec and node selection. Insufficient
memory and other blockers still prevent start. This acknowledgement is not
remembered for later starts and does not authorize image pulls or replacement.
From Home, **Start only…** checks the reviewed machines and their order again
after confirmation. A change closes the request, including a memory retry.
Review the cluster before you select the recipe again.

For any other refusal or failure, and when **Check launch prerequisites**
finds a blocker, the menu offers a choice for each menu operation that
addresses a recorded blocker code. The choices are built from the recorded
codes, not the printed text. A choice is offered once, however many blockers
lead to it:

| Blocker | Choice |
| --- | --- |
| `topology_incomplete` | Open Cluster topology, where membership can be set up or changed |
| `fabric_incomplete`, `node_unreachable`, `port_check_failed` | Check saved nodes and fabric; none when two of the chosen nodes of a ring share no cable, which no check or menu operation changes |
| `docker_unavailable`, `container_start_failed` | Host diagnostics |
| `image_missing` | Stage serving image |
| `model_files_not_ready` | Download, Restore or Prepare, as the saved records indicate |
| `memory_insufficient`, `port_in_use` | Stop, for each Pulsar-managed service on the serving nodes, named with its nodes, port and GPU memory from one service inventory the menu takes first; then Open Live service inventory |
| `service_exists` | Live status; Stop |
| `start_incomplete`, `health_probe_failed`, `smoke_test_failed`, `health_timeout`, `container_exited` | Live status; Service logs; Stop |
| A failed launch whose containers may remain (`cleanup` is `unconfirmed`) | Live status; Stop, added to the choices above |
| `image_check_failed`, `model_files_check_failed`, `memory_check_failed`, `preflight_failed` | Rerun the checks with full diagnostics (`start --dry-run --verbose`) |

Start cannot say what holds a busy port or the memory, so for
`port_in_use` and `memory_insufficient` the menu takes one service inventory
before the choices (Ctrl-C there leaves the menu). It offers **Stop** for
each Pulsar-managed service with a container on the refused spec's serving
nodes: the selected node of a one-node spec, or the first saved nodes, which
ordinary start uses. A choice names the catalog model, or the served name of a
service started outside this catalog, then its nodes, port and the most GPU
memory one of its containers uses, such as `Stop org/model on spark-1,
spark-2 (port 8000 · 89 GiB per node)`; a service on the busy port comes
first. Where a choice does not fit, its nodes become a count and the model
name is cut from its start, keeping its end, before the port and memory give
way. That Stop takes the same refresh and question as any Stop and removes
the service's containers on every node; for a service outside the catalog,
the question says so. The refused spec's own service is `service_exists`,
with its own choices. Containers Pulsar does not manage, managed services the
inventory could not establish as safe to stop, and GPU processes Pulsar did
not start are named above the choices, read-only, with no choice. Containers
Pulsar did not start that have all exited are named with `they hold no port
or GPU memory`, since they cannot be what refused the start. When the
inventory cannot be taken or read, the choices are the ones in the table.

In **Browse catalog…**, a failed **Start only…** can offer **Service logs**.
This recovery action reads only the containers from that attempt.
If Pulsar cannot identify them, open **Running services…** to inspect the current service.
The separate **Service logs** action in **Advanced operations…** reads the current containers for the spec.

Each choice runs the existing operation with its own selections, preview and
confirmation, and none adds `--replace` or `--pull-image`. A failed
multi-node launch whose containers were all seen removed offers no Live
status, Service logs or Stop. The inventory, Cluster topology, topology check,
host diagnostics, Service logs and a declined confirmation return to the same
choices. The diagnostics rerun replaces them with its own. After a finished
Stop, Stage serving image, Download, Restore or Prepare, and after the
inventory menu, the choices return with **Start again** first (**Start now**
after **Check launch prerequisites**); after a Stop or the inventory menu,
the menu takes the service inventory again. Start again asks Start's own
question for the same spec, node and snapshot, so Stop and Start keep
separate confirmations. Live status, a failed or interrupted operation, and
Back return to the recipe after the outcome. An interrupted Start offers no
choices; its outcome names the next inspection. `memory_warning` keeps its own
retry above. `guard_unsupported`, `historical_spec` and `service_stopped` have
no menu choice; their printed note gives the supported path.

These menu choices operate on catalog specs and the services in their way;
they do not author or override recipes. Historical schema-1 specs do not offer
the new launch shortcuts.

The catalog menu exposes **Download**, **Restore**, **Move home**, **Prepare**,
**Start**, pinning and cleanup through the same command boundaries. It asks
for confirmation before mutations and never chains restoration into preparation
or launch. The menu needs Gum; every action is also a command.

## Verify model files

### Prepared copies and storage estimates

**Prepare** copies or links verified files to the required ranks; it does not
start the server. Prepared files retain metadata stamps so unchanged files
can avoid unnecessary full rehashing. A changed tree requires verification.
When another recipe already has the same manifest on a selected physical node,
preparation can bind the new recipe to that prepared copy. Its existing path,
files and verification stamp are reused; recipe, rank and topology bindings
remain distinct. Earlier recipes keep their bindings and pins. The home rank
still uses its registered home directly. Only nodes missing suitable content
need a transfer, and the complete required snapshot set must be ready.
An owned incomplete transfer resumes its staging rather than silently discarding
it to create a shared binding.
`prepare --plan` reports which ranks will reuse a binding, bind existing files,
or copy files. Before Prepare runs, the recipe's Files field says from saved
records which nodes hold other specs' prepared copies of every required
snapshot: `the same files are prepared for <spec> on <hosts>; Prepare binds
them there without copying`. The named spec is a
catalog member where one holds the files; others may be outside the catalog,
such as experiment specs started with `--spec-file`, and are only counted.
A recipe change still requires preparation of its own bindings.

The full preparation preview also shows the unique snapshot payload and, for each node,
the new copy size, existing files used, prepared-copy root, observed disk free
space, reserve and copy allowance. Named snapshots with the same manifest are
counted once per physical node. The projected headroom subtracts all new copies
from the smaller of disk space after reserve and unused copy allowance. If
snapshot checks observed different budgets, the preview retains those readings
and uses the lowest observed headroom. Unknown readings stay **not observed**;
negative headroom is shown as a deficit. These estimates exclude filesystem
overhead and do not reserve space. Existing preparation checks remain authoritative.
For a retry, the transfer estimate excludes verified files. The allowance
credits the sizes of incomplete files that Prepare will remove. The disk
estimate credits only their allocated blocks, up to the expected file size.

The **Model files and disk space** page shows the `./pulsar model budget`
inspection for every confirmed node under the nodes. It shows one row
per node in human units: disk free, the reserve, Pulsar files, and what the
node can still copy, which is the smaller of disk free after the reserve and the
copy budget left. A node past either limit is named with the amount. Narrow
terminals drop the reserve column first. The command uses the same reserve and
allowance settings as preparation, requires no confirmation, and changes no
spec's saved file-check state. It changes nothing on a node; each complete run
saves the budget on the controller, stamped with the time it finished, for the
home menu's Disk line. This budget describes prepared-copy storage;
home and archive locations may use other filesystems. The page's payload
estimates for [model files](#model-files-across-the-nodes) are separate from
this prepared-copy budget.

### Verification reuse and full audits

Routine acquisition of registered copies, preparation re-entry, inspection and
serving observation reuse earlier verification while the complete file set,
directory identity and file metadata still match. A new invocation does not
invalidate that proof. Each new prepared copy is fully hashed before accepting
staging; planning, source checks, the final rename and all-rank readiness can
reuse valid results. Changed metadata triggers full hashing; corruption fails
verification. Reuse preserves the timestamp of the last actual full hash. The
temporary preparation cache is removed on exit. On a filesystem without an
atomic no-replace rename, such as NFSv3, publication reserves the destination
and renames the staged directories into it, which keeps their identity, so
reuse still applies. Any change of directory identity requires another full
scan. A new archive is hashed in full before publication; the check after it
reuses that result while the files are unchanged. Metadata reuse
does not detect silent corruption that leaves metadata unchanged; use
`./pulsar model info <spec-id> --full` for a full content audit.

Stack hashes up to four files at a time per snapshot. Set `PULSAR_VERIFY_THREADS`
to `1`, `2`, `3` or `4` on the controller. Use `1` for serial hashing. An invalid
value selects one thread. The `--verification-jobs` option separately limits the
number of prepared copies under inspection.

On Linux, hashing threads request idle priority and use slower cores when
available. After each chunk, Stack asks the kernel to release those pages from
the file cache. Verification still checks every byte if the system cannot apply
these settings.

### Cancellation and worker cleanup

Cancelling a verification command stops its owned workers and waits for cleanup.
The node renews its controller lease over the existing SSH connection every two
seconds; a disconnected or silent control channel expires after 30 seconds.
Workers receive two seconds to terminate gracefully before forced cleanup.
These are liveness and cleanup limits, not an audit-duration limit: a quiet,
healthy hash may run as long as needed. Earlier valid verification remains;
cancelled work cannot publish a partial verification as complete.

The public JSON wrapper reports `cancelled` when cleanup of its local command
and tracked node workers is confirmed, and
`cleanup_incomplete` when it cannot establish completion. A disconnected node
also performs its own lease cleanup. An unconfirmed response is not evidence
that every remote worker has already stopped; reconcile it before retrying a
conflicting operation. Cancellation never invokes the model service's stop
command or changes confirmation of cluster membership.

## Output and messages

Stdout carries a command's result and what it is doing: tables, check lines,
steps and final state. Stderr carries `warning: …` and `error: …` lines, each
leading with the affected object, and the phase lines of long storage
operations. With `--json`, stdout carries only JSON. Start reports
refusals as `BLOCKED <code>: … Next: …` lines. `start --verbose`, or
`PULSAR_VERBOSE=1` for any command, adds the internal script name to step,
warning and error lines for debugging; check rows keep their layout. Deprecated aliases (`pulsar gum`, `pulsar wizard`,
`pulsar release list`) print one warning naming the replacement.

On a terminal, `./pulsar help` and its pages style their text: headings in
bold and the menu accent, menu choices in bold, [terms](#terms) in the accent,
commands, options and paths in cyan, and placeholders such as `SPEC`
underlined. Each command's `--help` styles its usage lines and option names
the same way and leaves descriptions plain; help that Python's argparse
formats, for `contract` and contributor subcommands such as
`evidence verify`, stays plain. Check results mark what needs attention:
`warn` in yellow, `FAIL` and `NOT READY` in bold red, `READY` in bold green;
`ok` stays plain. `./pulsar doctor` groups its checks under this node, cluster
membership, each other node by hostname and the catalog, then counts warnings
and blocking issues in its verdict; its `--json` output keeps its checks
without that grouping. Each node's section ends with its
[prerequisites](#installation-prerequisites). Every
styled part also reads without color. `NO_COLOR` removes the colors and keeps
bold and underline; `PULSAR_COLOR=never` prints no styles;
`PULSAR_COLOR=always` keeps them in output that is not a terminal. With either
setting that turns colors off, a yes/no question still marks the answer Enter
gives: it is bold and underlined, and the keys are named under the question;
a menu marks its choice with `>`; a text prompt shows where typing goes with a
reverse-video block and gives its example above the field as `Example: …`,
never inside it. The menu's
pager runs its pages with `always`, so they keep their styles there. Without
`always`, piped output stays plain; `--json` output never carries styles.
Menus set `PULSAR_COLOR=always` for the commands they run, unless it is
`never`, so the home status, catalog views, previews, inventory, topology
reports and outcomes keep their styles; the recipe frame's text stays plain
because Gum draws it, and in the catalog list only the model names are bold.
`error:` and `warning:` labels are styled only on a terminal.

Long storage operations report each phase on stderr, such as
`[acquire 3/4] verifying SHA-256 of every downloaded file`. Previews stay quiet
and stdout, including `--json` results, is unchanged.

While a started service loads, Start says how many health checks it allows
and how far apart they are: by default 240 checks 5 s apart on one node and
120 checks 10 s apart on several, about 20 minutes either way, since a first
load on a node reads every model file. A service that answers, or a container
that exits, ends the wait at once. On a terminal, one stderr line then updates
after each check, for example `loading: 2:14 elapsed · health check 14 of
240 · container running`. For a multi-node service it shows each rank's container
state, or `all 3 ranks running` when they agree. Each check also waits for its
probes, so the limit is a number of checks, not a time. The line is cleared
before any later message. Captured or piped output gets the same text as a
plain line about once a minute, and `start --json` results are unchanged.

## Historical specs and current observations

Old catalog specs remain readable. New preparation/start operations require
schema 2 or 3; reauthoring does not relabel old measurements. Existing containers
remain running through code updates and retain ownership-based inventory and
stop support. Status reports inventory only when complete new-contract
observation is unavailable, rather than claiming recipe verification.

Schema-2 recipes with a bare speculative checkpoint ID or path can no longer
freeze or start. Reauthor them with draft schema 2, declare the checkpoint and
its exact model commit in `required_snapshots`, and freeze with every named
manifest to produce a schema-3 spec. Keep earlier specs and measurements intact.
See the [compatibility boundary and reauthoring steps](CONTRACT.md#required-snapshots-and-speculative-decoding).

See [live inspection](#inspect-a-running-service) for current observations and
[verification behavior](#verify-model-files) for file audits.

## Recipes requiring a draft checkpoint

The target and draft are snapshots used by one serving recipe. Acquire each
exact commit through the existing acquisition command and retain separate source
manifests. After freeze, schema-3 home operations select a named snapshot:

```sh
./pulsar model acquire <spec-id> --snapshot draft --node <node> --yes
./pulsar model archive create <spec-id> --snapshot target --yes
./pulsar model archive create <spec-id> --snapshot draft --yes
./pulsar model archive verify <spec-id>
./pulsar model restore <spec-id> --snapshot draft --node <node> --yes
```

For private specs, add `--spec-file <file>` to the same commands. `move` and
`remove` also require `--snapshot` for schema 3. The model-storage menu provides
the same snapshot choice. Each choice says what the snapshot is for (the served
model or the speculative-decoding checkpoint) and where its home is recorded,
with the model ID and commit where the row has room; snapshots without a home
come first, then the target. No command silently selects only the target for these
operations. Archive creation, acquisition, and restoration remain individual
operations; sequence them as required. The menu suggests the next snapshot
without a home after each successful download or restore. Verification without `--snapshot` covers
all declared archives, is read-only, and fails if any member does not verify.

`prepare`, `info`, `check`, `pin`, `unpin`, and `purge` cover the complete recipe.
Preparation checks combined storage capacity before mutation. Each snapshot's
home must belong to confirmed membership; different snapshots may have different
homes. Every selected rank receives every required snapshot. A failed transfer
retains its owned staging record. Run `pulsar model prepare` again for the same
recipe. Prepare checks the SHA-256 of each retained file that has the expected
size. It copies only missing or incomplete files and checks the entire snapshot
before publication. The plan counts verified retained bytes toward the copy
budget. Direct and relayed copies leave interrupted writes under the expected
file name. Older rsync versions of this workflow could leave a temporary file
with a generated name after a receiver crash. Inspect unexpected files and
move them out of staging before retrying. A replaced stage requires inspection.

Pinning remains explicit and covers the recipe's known prepared copies. Neither
freeze nor launch silently changes retention policy. Purge preserves homes and
archives and respects references to either target or draft, including stopped
containers. `check` records per-snapshot preparation and archive observations;
aggregate readiness requires every member. These observations are separate from
catalog membership and from a running service.

## Maintainer experiments and migration

Stack owns spec verification, model storage, preparation, image staging and the service lifecycle.
Use `--spec-file` for local preparation and launch. This leaves the catalog unchanged.
Workbench owns drafts, experiment records, qualification and contribution export.
The maintainer approves each experiment variant before launch.
Operators need only Stack for the procedures in this guide.
The maintainer decides which contributions to publish.
[Catalog admission](CONTRIBUTIONS.md#catalog-admission) checks the engine policy separately from spec verification.
Neither a successful launch nor catalog publication establishes qualification.

Existing bytes may be brought forward with the explicit verified-reuse
migration tool, `scripts/migrate-model-storage.sh --help`. Preview first.
Previous records locate candidates; complete manifests and actual bytes must
agree before new records are created. Migration never automatically stops
services, downloads replacements or deletes unmatched files. Previous metadata
remains available until acceptance; normal operation uses only the new records.
