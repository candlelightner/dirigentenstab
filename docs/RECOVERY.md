# Recovery and migration

Keep the SQLite database and its encryption master key in **independent backups**. Losing the key makes encrypted credentials and conversations unrecoverable. Store a protected copy of `.env`, the TLS key/certificate, and root-private native installation state separately from public source code. Use your normal encrypted backup system; never commit these files. [BACKUP.md](BACKUP.md) describes regular backups of the app, CloudStack and the VM disks, their upload, and restoring to an empty server.

## Application backup and restore

Run these on the host from the installation's checkout, as its owner and without sudo; they ask for sudo for the single steps that need it. Only one update, backup or restore can run at a time; a scheduled backup waits up to an hour for its turn.

```sh
.venv/bin/dirigentenstab backup            # to /var/lib/dirigentenstab/backups, readable by root only
.venv/bin/dirigentenstab backup /media/usb # to a file or existing folder of your choice, owned by you
.venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab   # regularly; see BACKUP.md
.venv/bin/dirigentenstab restore FILE
.venv/bin/dirigentenstab doctor            # read-only checks; --no-sudo skips those that need root
```

If the virtual environment is broken, use `python3 -m dirigentenstab.maintenance` instead of `.venv/bin/dirigentenstab`; `restore` then needs Ubuntu's `python3-cryptography`.

**`backup`** writes one archive (mode 0600) while the app keeps running: a consistent, checked copy of the database, `.env`, the master key, the TLS certificate and key, and from the data volume `guest-assets` (binaries you approved for guests) and `transfers` (files agents fetched from guests). It prints the size of both folders; `--no-files` leaves them out. Links in them are skipped. **The archive contains the master key: whoever has it can read every stored credential and conversation.** Encrypt it before it leaves the host, and keep a copy elsewhere. These archives are never deleted automatically; `doctor` shows how many there are and their size. The archive does not contain CloudStack's databases, guest disks, `/var/lib/dirigentenstab/setup` or the GPU controller's state (see below). [`schedule`](BACKUP.md) does the same at set times, adds CloudStack's databases and settings, and keeps a limited number of archives; `restore` accepts those too and takes only the app's part from them.

**`restore`** first checks the whole archive in a private folder: only the expected files and no links or outside paths, an intact database, a master key that opens it, a matching TLS pair, and a schema the installed release knows. Then it asks for confirmation, stops the app, replaces the current state, starts the app and checks its health. The installed release stays: only `IMAGE` is kept from the current `.env`, everything else comes from the backup. After restoring on another host, check the addresses and paths in `.env`. Everything written after the backup is gone from the running app, and unfinished conversations continue from their state in the backup, so check what their agents did since then.

What a restore or a rollback replaces is kept in `maintenance/replaced-<UTC time>` beside the volume's `_data` folder (`sudo ls /var/lib/docker/volumes/dirigentenstab_data/maintenance`). `restore` also accepts such a folder. It holds secrets: delete it once you no longer need it.

On a new host, clone the repository, prepare it as in [INSTALLATION.md](INSTALLATION.md), and run `restore`; it creates the data volume if necessary. Without a current `.env` it uses the release of the checkout.

The master key is never in the Docker image or the database. Do not generate a replacement key over an existing database. Sessions can be revoked; restore does not require recovering human passwords because CloudStack remains authoritative.

## Updating

```sh
.venv/bin/dirigentenstab update            # latest published release, or: update 0.1.43
```

It checks first and changes nothing if a check fails: a clean checkout on `main`, free disk space, an intact database, no unfinished GPU operation, a healthy app (`--allow-unhealthy` skips only this) and the image download. Then it stops the app, writes a backup without the two folders, moves the checkout to the release's tag, sets only `IMAGE` in `.env`, starts the app and waits up to three minutes for `/healthz` through `PUBLIC_ORIGIN`. Only when that succeeds does it bring the virtual environment, an installed GPU helper, an installed, changed platform watchdog and the program of an installed backup schedule to the same release.

If the new release is not healthy, `update` returns to the previous image and checkout, and restores the database only if the new release had migrated it. The replaced database is kept as described above. The command then checks the previous release and exits with code 1.

**`Permission denied`?** The setup of releases up to 0.1.44 made `.venv` as root and closed it to everyone else, so its owner cannot run any `.venv/bin/dirigentenstab` command, and updating to 0.1.45 does not repair that. Do it once by hand, in the checkout, as its owner:

```sh
sudo chown -R "$USER" .venv
.venv/bin/dirigentenstab update
```

Later releases give `.venv` to the owner of the checkout themselves, when you run setup again and at each update that is started from them.

**Interrupted?** After Ctrl+C, a lost connection or a power cut, run the same command again (`update`, or `restore` with the same archive). `update` remembers in `.work/maintenance.json` how far it was and finishes, or returns to the previous release. `doctor` shows an unfinished run. To give up a restore that had not replaced anything, delete that file and run `docker compose up -d app`.

If only the host tools fail, the new release keeps running; fix the cause and run `update` again.

**First update from a release without this command** (up to 0.1.42): run the new release's copy from the old checkout, so that a rollback still finds the old one.

```sh
git fetch origin main tag v0.1.43
mkdir -p .work && git show v0.1.43:dirigentenstab/maintenance.py > .work/maintenance.py
.venv/bin/python -I .work/maintenance.py update 0.1.43
```

These commands never upgrade CloudStack. Plan its upgrades with the upstream release notes and do not enable unattended ones; see [versions](INSTALLATION.md#versions-and-upstream-support).

### Going back later

To leave a release that has already been used, set `IMAGE` in `.env` to the previous release and restore the backup made before the update; this sets aside everything written since. Then run `git reset --keep v<previous>` and, if installed, refresh the GPU helper with `sudo .venv/bin/python scripts/install_gpu_helper.py --auto`. A release that does not know the database's schema refuses to open it (releases up to 0.1.42 do not check). An installed [backup schedule](BACKUP.md) keeps running on a release that does not have this command.

### Updating by hand

Migrations run from numbered SQL files. The version check, the copy described here and all pending migrations are one step under the database's write lock: a failed migration leaves the database as it was, and of two processes that start together only one migrates. Before migrating an existing database, the application itself copies it through SQLite's backup interface to `dirigentenstab.db.backup-<UTC time>-v<old schema version>` next to the database (mode 0600). If the copy fails, for example because the disk is full, nothing is migrated and the application does not start. The newest copy per schema version is kept, for at most three versions. These copies are encrypted with the same master key and live in the same volume: they are a way back from an upgrade, not a replacement for independent backups.

1. Check that no GPU operation is unfinished, back up `.env`, the database and the secrets, and note the current `IMAGE`.
2. `git pull --ff-only`, `docker pull` the release image, set only `IMAGE`, then `docker compose up -d app`.
3. Check `/healthz` through `PUBLIC_ORIGIN`.
4. Only then refresh the GPU helper and the watchdog with their installers, if installed, and repeat `.venv/bin/dirigentenstab schedule` with its time if `doctor` says that the scheduled backup is not the checkout's version. The helper opens the same database: a newer one would migrate it under the old app, an older one refuses a newer schema.

To go back over a migration by hand, which discards everything written after the upgrade:

1. `docker compose stop app`. If the GPU helper is installed, also run `sudo systemctl stop dirigentenstab-gpu.service` (leave its socket running).
2. In the volume directory (`docker volume inspect -f '{{.Mountpoint}}' dirigentenstab_data`, as root), move `dirigentenstab.db`, and `dirigentenstab.db-wal` and `dirigentenstab.db-shm` if present, into a protected folder outside the volume. A leftover WAL file must never be combined with a restored database.
3. Copy the backup made by that upgrade (the `-v<n>` suffix is the old schema version) to `dirigentenstab.db`, owned by 10001:10001 with mode 0600: `install -o 10001 -g 10001 -m 600 dirigentenstab.db.backup-<UTC>-v<n> dirigentenstab.db`
4. Set `IMAGE` in `.env` back to the previous release, then `docker compose up -d app`.
5. Once it is healthy, return the checkout to the previous release and run the GPU helper's installer again.

## Interrupted conversations

Accepted work runs independently of the browser and human session. After an application restart, the runtime resumes the latest active execution in each conversation under its agent’s own credentials. Explicit owner stops and agent pauses are preserved. Full transcripts, known tool outcomes and uncertain action details remain encrypted in SQLite.

The runtime never silently replays an interrupted tool call. It gives the agent the saved action details and an unknown-outcome result so it can inspect actual infrastructure state. The agent can use native API tools and `recover_operation` for its own saved managed VM/template operations; that recovery tool inspects and binds existing resources without creating another resource. A lost response or missing result does not prove a mutation failed. For saved GPU actions, `execution_state` reads the controller’s known outcome; `recover_operation` can explicitly resume an existing pre-dispatch preparation plan under current authority without resubmitting an uncertain VM dispatch. The agent decides whether further inspection, an explicit retry, safe remaining work or owner input is appropriate. Administrator commands below remain available for exceptional repair; routine conversation recovery does not require them.

## Interrupted native installation

Native state is root-private under `/var/lib/dirigentenstab/setup`:

- `*.started` / `*.done` record installation stages.
- `originals/` retains the original versions of changed configuration files.
- `changed-files` identifies files written by setup.
- `commands.log` holds protected native package/setup diagnostics.
- `database-secrets.json`, `initial-admin.json` and `cloudstack-admin.json` are credentials, not public diagnostics.
- `zone.json` records actual CloudStack resource IDs and the pinned trusted guest image.

Rerun `sudo ./setup.sh --install` after resolving an interrupted package download or service prerequisite. Completed database initialization is skipped. If a `cloud` database exists without the completion marker, setup **stops**: inspect the native setup result and restore a database backup or validate the completed stage before continuing. Do not drop that database or remove markers merely to force a retry.

Use `sudo ./setup.sh --verify` for native service, KVM and actual API/zone checks. `--verify --existing` tests the configured existing CloudStack API without modifying native services. Verification requires the protected setup/bootstrap credentials to remain valid; rotate that installation credential deliberately when revoking it.

Useful service checks are `systemctl status cloudstack-management cloudstack-agent mysql libvirtd` and `virsh -c qemu:///system list --all`. Inspect native logs locally as an administrator. Keep API/debug logging disabled: verbose CloudStack request logging can expose credential material. Redact diagnostic exports before sharing them.

KVM launch failures reporting UID 64055 permission errors often indicate that a parent storage directory is not traversable by `libvirt-qemu`. Keep the dedicated primary directory owned by root with the QEMU primary group and mode 0750. Do not solve this by running all QEMU processes as root or disabling AppArmor. The native installer preserves AppArmor, verifies guest disk ownership through libvirt, and keeps libvirt on its Unix socket.

If strict HTTPS template validation fails, verify that the agent JKS contains both the CloudStack private CA/client key and the maintained system CA trust anchors. Do not disable certificate verification. The installer imports the system Java trust store while preserving the client key. CloudStack manages native certificate lifecycle; platform administrators must test renewal and refresh CA trust during upgrades.

### KVM host Disconnected after an agent restart

Symptom: the host stays Disconnected after `cloudstack-agent` restarts (for example from an unattended upgrade). The agent log shows "Broken pipe" and the management log shows "Certificate ownership verification failed".

Cause: the agent certificate only covers the `dscloud0` bridge address (`CLOUDSTACK_GATEWAY`, normally `10.253.80.1`), but the management server pushes the global setting `host` to agents, and CloudStack auto-detects that as the default-route NIC address. Setup now sets `host` to the bridge address and restarts `cloudstack-management` only when it differs.

Fix on an existing install: set global `host` to the bridge address (`updateConfiguration name=host value=10.253.80.1`), restart `cloudstack-management`, then confirm `/etc/cloudstack/agent/agent.properties` has `host=10.253.80.1@static` and the host returns to Up (`listHosts`). Rerunning `sudo ./setup.sh --install` does the same.

## Partial subgroup and VM provisioning

Subgroup creation has durable SQLite stages because CloudStack and SQLite cannot share a transaction. Retry the recorded operation after correcting the cause; inspect its phase and native resource IDs. Do not manually create a second account/domain with the same intended name. If an issued key could not be committed locally, reconcile it before retrying. The parent's one API key pair performs provisioning using its current CloudStack account/domain/role permissions; a denial never triggers a more privileged fallback.

Use `sudo .venv/bin/python scripts/admin.py status` to list incomplete operations. `recover-deployments` only queries CloudStack and binds a uniquely named Running or Stopped VM in the agent's exact account/domain to its prepared SSH record; it never creates another VM. Failed asynchronous jobs can leave VM records, so `failed` operations remain blocked until reconciled. Error, Destroyed, Expunging and transient VM states are never marked complete. Missing or ambiguous VMs remain unresolved for investigation; missing SSH records must be restored or governed access established. If an administrator confirms a definitive server rejection in private logs, verifies no VM/job exists, and needs to clear that attempt, use `resolve-rejection OP_ID --confirmed-rejection`. This explicit recovery action marks the operation `rejected`; it never automatically retries a deployment. Newly captured definitive API validation rejections also use the `rejected` terminal phase. The agent can also close an unresolved managed deployment itself with `recover_operation(..., abandon=true)`: after the normal recovery check it re-lists the exact-name VMs in its own account, refuses while any match is not Destroyed, Expunging, Expunged or Error, and otherwise marks the operation `rejected` and drops the unused prepared SSH identity. It only reads CloudStack; nothing is deleted or redeployed.

The hub also does this on its own, so a stale row never needs a human or an explicit agent action. At startup, every 5 minutes, and inline when an agent requests another managed VM (for that agent's row, using that agent's own CloudStack identity), it applies the same read-only checks to every `prepared`/`dispatched`/`failed` deployment: a unique Running or Stopped VM is bound; otherwise, if the saved job is finished (success or failure) or purged by CloudStack and no owned VM of that name is live (anything except Destroyed, Expunging, Expunged or Error), the row is marked `rejected`, the pending SSH identity is dropped and an audit row `deployment-auto-reconciled` is written. A running job, a live or transient VM, an unknown state or any other CloudStack error leaves the row unchanged. A `prepared` row with no saved job (the request may or may not have reached CloudStack) is closed only when it is older than 30 minutes and no VM matches. A failure for one row or agent (for example expired credentials) is logged and the others continue. Nothing is ever created, deleted or redeployed.

`repair-provisioning OP_ID` retries a subordinate operation with credential reconciliation; for an agent added to an existing domain it uses the session of the human who runs it. `rotate AGENT_ID` and `revoke AGENT_ID` authenticate a human administrator and check domain access. Rotation replaces the single pair only after exact native ownership and access validation; revocation disables execution first and includes keys from interrupted rotations. Rerun recovery if remote revocation was interrupted. Schema migration preserves the active credential and archives the retired provisioning pair encrypted; inspect and clean up legacy remote pairs explicitly after a backup. A human platform administrator can explicitly adopt an exact replacement key for the same native owner; no newest-key selection or root fallback is used.

Guest SSH keys are unique per VM and encrypted in the application database. Restore that database and key together. Existing VMs without a stored managed SSH identity remain inaccessible through the SSH tools until an administrator establishes governed access. Host-key changes require administrator investigation and re-enrollment; never disable SSH host-key checking to recover access.

A failed asynchronous deployment can still leave a real Stopped VM. Reconcile its exact UUID, operation name, account and domain through `recover-deployments`; bind only the original pending encrypted SSH record. Do not create another VM or generate replacement keys merely because a job reported failure. For `No destination found`, inspect stopped-VM reservations as described in [INSTALLATION.md](INSTALLATION.md#stopped-vm-capacity-reservations). If an authorized administrator shortened the reservation policy, restore the recorded prior value through the supported configuration API and restart only the management server to roll it back. Existing native guests and host administrative services do not need to stop.

Failed creation can instead leave an `Error` VM, which CloudStack cannot start. A platform administrator must verify its exact operation/account/domain/UUID, terminal failed job, never-booted state, absent workspace copy and absent usable disks before expunging that empty placeholder through CloudStack's supported API. Preserve a private recovery receipt and the original encrypted SSH record. After confirming VM/volume absence and no pending job, use `resolve-rejection` to close that failed attempt; an explicit new attempt creates a new VM with its own SSH keypair. Existing workload VMs require their own data recovery procedure.

## Native rollback

Do not run a blanket uninstall on a host with guests. Stop new deployments, take CloudStack database and guest-disk backups, and export the current CloudStack configuration before maintenance. Original configuration copies and the changed-files ledger identify the limited native files introduced by Dirigentenstab. Review and restore individual files only after confirming which running VMs depend on them. Restart only the affected native service. Keep the host uplink, SSH and existing tunnel/Serve routes unchanged.

The installer deliberately provides no automatic destructive rollback: removing storage, MySQL, bridges or firewall rules while guests run can lose data or expose management endpoints. CloudStack management/database upgrades must follow the upstream supported sequence and include the relevant System VM template upgrade. A VM disk snapshot alone is not a backup of the management database or the application's encryption master key.

## Moving existing agents to one native account key

Back up the database and master key before changing remote credentials. The schema upgrade keeps the old active pair and archives the retired provisioning pair encrypted; it does not issue, widen or revoke CloudStack keys. After reviewing the managed account's current native role, a human administrator can explicitly migrate all agents in their visible scope:

```sh
sudo .venv/bin/python scripts/admin.py migrate-keys
```

Use `migrate-key AGENT_ID` for one account, or `adopt-key AGENT_ID --key-id CLOUDSTACK_KEY_PAIR_UUID` to select an existing replacement. Adoption preserves that key's native CloudStack permissions. To replace legacy per-key restrictions with account-role authentication, use `rotate` or `migrate-key`, which issues a fresh pair through the human session. `listUserKeyRules` returns effective permissions, including inherited role rules, so its rule count cannot identify explicit key restrictions. Migration validates a single-user managed account and replacement access, commits the one active pair, then cleans up the superseded keys owned by that account. Ambiguous ownership or failure stops with recovery state; no privileged key is substituted. Native role/domain changes thereafter take effect without editing application policy.

## Migrating from Agentor

Run Dirigentenstab alongside Agentor on a different local port until authentication, native account permissions, domain isolation, VM lifecycle, guest SSH and file transfer pass against real CloudStack. Existing Incus VMs and Agentor conversations are not automatically imported or deleted. Record every old VM, disk, workload, mount, network and external route, and back them up before moving a workload.

Recreate a workload as a CloudStack-managed VM, transfer application data at its own supported consistency boundary, validate the new workload, and cut over only that workload's endpoint. Maintain a tested route back to the old instance until its data has been reconciled. An image conversion/import needs CloudStack's supported import tools and an explicit administrator review of guest hardware, networking and data consistency. Group agents must never recreate legacy arbitrary host directory shares.

Retire Agentor/Incus only after all workloads are verified and backups/recovery have been exercised. Installing Dirigentenstab leaves existing containers, VMs, tunnels and host SSH as they are; deploying it alone does not mean that the migration has finished.

The approved workspace-and-history import follows [MIGRATION.md](MIGRATION.md) and [HISTORY_MIGRATION.md](HISTORY_MIGRATION.md). It retains legacy operating-system disks for rollback. Include the migration manifest, dedicated external CloudStack primary pool, encrypted original archives and per-file verification reports in the backup inventory. The application's SQLite database alone does not contain guest workspace disks. Restore the native CloudStack databases and every corresponding primary-storage filesystem together; never format or replace the external filesystem while recovering a management service.

### Legacy inventory

`sudo python3 scripts/migration_inventory.py` collects metadata only and writes a root-private inventory under native setup state. It reads container mounts, Incus device/volume metadata, disk file sizes, and SQLite schema/row counts. It does not read conversation rows, credential contents, guest files or shared-directory contents, and does not stop, snapshot, export, mount or modify a legacy VM.

A safe cutover must inventory each workload's root disk **and every attached custom volume**, retain the unattached volumes (they are not automatically disposable) and original backups, establish a workload-specific consistency boundary, and transfer the approved workspace/application datasets into guest-owned storage. Importing only root disks can omit required data, and reproducing host-mounted credential or data directories would violate the new guest boundary. Legacy sessions and account records are not CloudStack identities: reconfigure providers and human identities through the new platform rather than copying host credential directories into guests. Validate the workload and its data in CloudStack, then change only its endpoint while retaining a rollback route. A workload that is still needed for administration requires its own tested replacement before shutdown.

## Platform watchdog

`scripts/platform_watchdog.py` runs every minute as root (systemd timer `dirigentenstab-platform-watchdog.timer`) so agents and administrators learn about host-side outages without anyone noticing by hand. It reads, never writes, the CloudStack database through root's MySQL socket:

- **Hosts** (`type='Routing'`, not removed): status and resource state. Healthy means every host is `Up` and `Enabled`.
- **System VMs** (SecondaryStorageVm, ConsoleProxy, DomainRouter): all must be `Running`. The secondary storage and console proxy VMs also run an agent, which must be `Up` (`agentstate` in `listSystemVms`); one that is not for 3 minutes is reported, never repaired. The symptom, for example after a restart of `cloudstack-management`, is a `Running` VM whose agent stays `Disconnected` or `Alert`: snapshots, templates and backups cannot be managed, or consoles do not open. Restart the system VM in CloudStack, or only the service `cloud` inside it: `sudo ssh -i /root/.ssh/id_rsa.cloud -p 3922 root@<link-local address> systemctl restart cloud`.
- **Management API**: `GET http://<CLOUDSTACK_GATEWAY>:8080/client/` must return 200.
- **Java runtime**: `cloudstack-agent` and `cloudstack-management` are stale when their running JVM maps deleted files under `/usr/lib/jvm/` (unattended-upgrades replaced the JDK under it). A stale JVM cannot spawn processes (`Failed to exec spawn helper`), so e.g. the virtual router DHCP apply fails and CloudStack reports it as insufficient capacity. Healthy is false.
- **Capacity**: allocated CPU and memory and local-storage use from `op_host_capacity` (capacity types 0 memory, 1 CPU, 9 local storage; allocated is used plus reserved over total, summed per cluster, worst cluster reported) against `cluster.cpu.allocated.capacity.disablethreshold` and `cluster.memory.allocated.capacity.disablethreshold` from `configuration`. `op_host_capacity.total_capacity` is the raw total, so CPU and memory totals are multiplied by the cluster's `cpuOvercommitRatio` / `memoryOvercommitRatio` from `cluster_details` (default 1.0), as CloudStack's allocator does. Per-cluster threshold overrides in `cluster_details` are not consulted, and local storage is `null` when no local pool reports capacity.

- **Host resources**: `MemAvailable` and swap from `/proc/meminfo`, and free space of the VM storage (`local.storage.path` from `agent.properties`, else `/var/lib/libvirt/images`), database (`/var/lib/mysql`) and Docker (`data-root`, else `/var/lib/docker`) file systems; folders on one file system are reported together.
- **GPU operations**: every operation in the GPU controller's journal (`/var/lib/dirigentenstab/gpu-control.db`, opened read-only) that has been `preparing`, `dispatching` or `reconciliation` for more than an hour, for example `GPU operation open for 35 d: start of a VM. It blocks new GPU work and updates. Resources → GPUs → Reconcile.` It sets `healthy` to false, so the owner banner and `doctor` show it. VMs and agents are not named, because every agent can read this status. Without a journal nothing is reported; a locked or damaged one is only noted in the watchdog's own log.
- **Scheduled backup**: when a [schedule](BACKUP.md) is installed and two runs in a row have brought no good backup (at least six hours), the issue `Scheduled backup overdue: ...` sets `healthy` to false. Every run stores in `/var/lib/dirigentenstab/backup-schedule.json` until when the next good one is due. The message names neither the folder nor the cause, because every agent can read this status; `.venv/bin/dirigentenstab schedule` shows both. Without a schedule nothing is reported.

**Low resources** are only reported, never acted on: the watchdog kills, stops and frees nothing. A value past its limit is listed first in `issues`, sets `healthy` to false (so the owner banner and `doctor` show it), and for memory makes the hub refuse new VM deployments, starts and scale-ups that would not fit.

| Limit | Default | Override in `.env` |
| --- | --- | --- |
| Available memory to keep | a tenth of the host, at least 2 GB (a quarter below 8 GB of RAM), at most 8 GB | `HOST_MIN_AVAILABLE_MEMORY_MB` |
| Swap in use (warning only, and only while available memory is below twice the memory limit) | 75% | `HOST_MAX_SWAP_USED_PCT` |
| Free disk space (warning only) | a tenth of the file system, at most 20 GB | `HOST_MIN_FREE_DISK_GB` |

Linux leaves idle pages in swap, so high swap use alone is not reported; `HOST_MAX_SWAP_USED_PCT`, even when set explicitly, changes only the percentage and does not bypass the memory condition.

After changing a limit, run the installer below again; it takes effect at the next run of the timer. When a refusal is wrong for your host, lower `HOST_MIN_AVAILABLE_MEMORY_MB` (0 disables the reserve, not the check that the VM fits). Stop and delete are never refused.

**What it fixes.** Only when the host it runs on has not been `Up` for 3 minutes (matched by name or by the management address; another host being down is reported, never repaired from here): if `/etc/cloudstack/agent/agent.properties` `host=` does not start with the management address (`CLOUDSTACK_GATEWAY`), it saves `agent.properties.bak-<UTC timestamp>` and sets `host=<address>@static` (an unattended upgrade can leave the default-route address there, which the agent certificate does not cover); then it restarts `cloudstack-agent`, at most once per 15 minutes. Separately, a service whose JVM runs deleted Java files (see above) is restarted (`restart-stale-jvm`, `cloudstack-agent` or `cloudstack-management`, per unit at most once per 15 minutes), but only while no CloudStack async job created in the last 30 minutes is in progress; the issue text then says `restart deferred: N CloudStack jobs running`. It never restarts `nfs-server` and never touches VMs, volumes or the database. An unreachable API or non-running system VMs are reported only. Actions go to the journal (`journalctl -u dirigentenstab-platform-watchdog`) and to `actions`.

**Install** (root; restarts no CloudStack service): `setup.sh --install` does it, as does `setup.sh --existing` on a host that `--install` set up; on any other KVM host run `sudo python3 scripts/install_platform_watchdog.py`. `.venv/bin/dirigentenstab update` keeps an installed watchdog current. Re-running is safe. Preview without changing anything: `sudo python3 scripts/platform_watchdog.py --dry-run`.

**Read status.** `/var/lib/dirigentenstab/platform/status.json` (0644, no secrets, replaced atomically; `state.json` beside it is root-only):

```json
{"version": 1, "updated": 1767225600.0, "healthy": false,
 "hosts": [{"name": "kvm-host", "status": "Disconnected", "resource_state": "Enabled", "since": 1767225000.0}],
 "management_api": {"reachable": true},
 "system_vms": [{"name": "s-1-VM", "type": "SecondaryStorageVm", "state": "Running"}],
 "capacity": {"cpu_allocated_pct": 87.0, "memory_allocated_pct": 40.0, "local_storage_used_pct": null,
              "cpu_threshold_pct": 85.0, "memory_threshold_pct": 85.0},
 "issues": ["Host kvm-host Disconnected since 06:39"],
 "resources": {"memory": {"available_mb": 13253, "total_mb": 31941, "min_available_mb": 3194},
               "swap": {"used_mb": 0, "total_mb": 8191, "max_used_pct": 75},
               "disks": [{"name": "VM storage, database, Docker", "free_mb": 54575, "total_mb": 478562,
                          "min_free_mb": 20480}],
               "local_host_ids": ["<CloudStack host id>"], "only_local_host": true},
 "actions": [{"at": 1767225180.0, "action": "restart-cloudstack-agent", "result": "restarted"}]}
```

`secondary_nfs` is `{"nfsd_threads": <configured>, "blocked": <nfsd threads in D state>, "stuck": <bool>}`. `healthy` is false whenever `issues` names a host, API, system-VM (or its agent), stale-JVM, stuck-NFS, low-resource, open GPU operation or overdue backup problem; capacity issues alone do not flip it. `since` is when the watchdog first saw that host status. A stale `updated` (older than a few minutes) means the watchdog itself is not running. If the database cannot be read, `issues` says so and no remediation is attempted.

## Template or snapshot copy hangs on secondary storage

**Symptom.** `createTemplate` (or any copy into secondary storage) stalls for many minutes; `dmesg` shows `nfs: server 10.253.80.1 not responding`; most or all `nfsd` kernel threads are in D state (`ps -eo stat,comm | grep '^D.*nfsd'`).

**Cause.** Secondary storage is a loopback NFS mount of this host, so a writer holding a file's inode lock waits on an NFS commit that needs a free `nfsd` thread, while the other threads queue on that lock; with too few threads the server deadlocks itself. Setup configures `threads=32` in `/etc/nfs.conf.d/dirigentenstab.conf`.

**Manual fix** (immediate, no restart; the copy then finishes): `echo 32 | sudo tee /proc/fs/nfsd/threads`. On a host set up before this change, also add `threads=32` under `[nfsd]` in `/etc/nfs.conf.d/`.

**Watchdog.** When at least 75% of `nfsd` threads are blocked on two consecutive runs, it reports the issue (`healthy` false, `secondary_nfs.stuck` true) and raises `/proc/fs/nfsd/threads` by 16, capped at 64, at most once per 15 minutes (journal and `actions`). It never restarts `nfs-server`, unmounts, or kills processes. The dmesg message is only a supporting hint in the issue text.

**Hung nfsd control.** The watchdog never touches `/proc/fs/nfsd/threads` itself; it reads and writes it through a `cat`/`tee` child with a 5 s timeout and never waits for a timed-out child (a D-state process cannot be killed). A timeout, or a leftover D-state reader from an earlier run, is reported at once as stuck NFS (`secondary_nfs.nfsd_threads` null, issue "nfsd control interface hung"), `healthy` false, and no thread raise is attempted. Status keeps updating. The unit uses `KillMode=process` so systemd does not wait on an unkillable reader.

### Loopback NFS deadlock under memory pressure

An nfsd thread that holds an ext4 inode lock can enter direct reclaim and wait on an NFS COMMIT for the loopback mount while the other threads block on that lock. An `nfs-server` restart in this state (for example by needrestart after an upgrade) can hang in `svc_set_num_threads` holding the nfsd mutex, so `/proc/fs/nfsd/threads` blocks forever.

1. Confirm via nfsd thread stacks (`sudo cat /proc/<pid>/stack`): one in `nfs_wb_folio`/`wait_on_commit` under `ext4_buffered_write_iter`, the rest in `ext4_buffered_write_iter`.
2. `sudo umount -f <secondary mount under /mnt/>`. It answers "device is busy" but aborts the pending RPCs and clears the deadlock.
3. Check `nfs-server` is active, kill leftover CloudStack agent `find / -type d -name vmware-vix-disklib-distrib` processes, then `sudo systemctl restart cloudstack-agent`.

Optional host hardening, which setup does not apply:

- A needrestart drop-in in `/etc/needrestart/conf.d/` that keeps `nfs-server`, `nfs-*`, `rpcbind`, `cloudstack-*` and `libvirt*` from being restarted automatically.
- More reclaim headroom, for example `vm.min_free_kbytes = 262144` in a file under `/etc/sysctl.d/`.
- `vddk.lib.dir` in `agent.properties` pointing to a directory that contains `lib64/libvixDiskLib.so` (an empty stub is enough). CloudStack 4.23 runs `find /` for VDDK on every agent connect; without a valid directory it can hang on a wedged NFS mount, the management server times out after 120 s and the host stays Alert.

## Private templates and optional GPU preparation

Managed deployment and private-image recovery apply to operations explicitly requested with `managed=true`. Ordinary native API calls preserve supplied parameters and do not enroll managed SSH or approve derived images automatically. Never repeat a failed managed operation through the native path to bypass reconciliation.

`admin.py status` includes template creation IDs. Use `recover-templates` to bind a uniquely named, ready private template in the saved agent's exact native account/domain. It never creates or deletes an image. The agent can request the same read-only inspection/binding through `recover_operation` and continue from its saved conversation. The legacy `repair-execution RUN_ID --deployment-id TEMPLATE_OPERATION_ID` command remains available for explicit administrator repair. Missing/ambiguous images or failed jobs remain unresolved; absence alone does not justify repeating creation.

Compatible new managed VMs receive guest-admin access by default. The centrally configured owner SSH public key is added alongside agent access. Existing VMs are not modified; changing an existing guest requires its own authorized guest operation. Remove an approved asset's manifest entry as platform administrator to prevent future transfers; already delivered guest files require their own cleanup.

For GPU control, also use SQLite's backup interface on root-owned `/var/lib/dirigentenstab/gpu-control.db` and preserve `/var/lib/dirigentenstab/setup/gpu-controller.json`, `/etc/mdevctl.d`, the GPU systemd units and `.env` Compose/opt-in settings. Do not restore only the controller journal while native VM/device allocations continue changing. Reconcile native CloudStack inventory and actual libvirt attachments before resuming operation. Existing persistent mdev definitions restore through `mdevctl`; never stop/undefine an allocated or reserved device.

The platform-administrator **Platform settings → GPU → GPU operation recovery** lists durable operations, unfinished ones first; the GPU card in **Resources** shows the unfinished ones with the same two actions. Reconcile performs read-only proof of the original VM dispatch/result; Resume is limited to a saved pre-dispatch plan. Saved conversations retain the corresponding action details for investigation; legacy execution repair commands remain available to administrators. Definitive native rejection is closed only after the existing `resolve-rejection` checks prove absence of its exact VM and pending jobs. No recovery path creates a replacement for an uncertain dispatch. A missing/foreign pool owner or disagreement between native Free state and libvirt attachments must be corrected by an administrator, never by bypassing policy.

The private dashboard route can be removed independently with `tailscale serve --https=3002 off`; retain the other Serve routes. See [GPU_PREPARATION.md](GPU_PREPARATION.md) for scope and identifiers.

When CloudStack returns a vague error for a well-known case (for example 533 insufficient capacity, resource limits, invalid parameters, unavailable APIs, VM state), the agent sees the native error text first, followed by a labelled hint (`ERROR_HINTS` in `dirigentenstab/diagnostics.py`). A hint lists likely causes to check; it is never a verified cause, since the precise reason often appears only in the CloudStack management log. Every error shown to a user or agent carries its category, a `Reference` ID and the real message, redacted of credentials, keys, tokens and user-data and capped at 1,000 characters; tracebacks in the admin log stay payload-free.
