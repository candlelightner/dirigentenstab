# P40 guest build preparation

The final GPU image build and workload acceptance must be started by the human through **Main Agent in the web UI**. Preparation includes disposable native GPU allocation/lifecycle tests, but does not build a GPU-worker image, install guest NVIDIA software, or run a GPU workload.

## Verified host and CloudStack prerequisites

On the reference host (2026-10-25), NVIDIA vGPU Manager **535.309.01 / vGPU 16.14** remains installed on Tesla P40 `0000:07:00.0`. The GPU uses the NVIDIA driver, IOMMU group 12, a 32 GiB BAR1 aperture, and 24 GiB framebuffer. No driver, PCI, BAR, kernel or storage configuration was changed. The manager is active.

The host exposes these real mediated profiles: Q-series 1/2/3/4/6/8/12/24 GiB, A-series 1/2/3/4/6/8/12/24 GiB, B-series 1/2 GiB, P40-1B4 and P40-2B4. Profile capacities are alternatives on one physical GPU, not additive independent pools.

CloudStack 4.23's installed `gpudiscovery.sh` enumerates **instantiated** mdevs. Initially none existed; rediscovery therefore exposed only passthrough. Its `createGpuDevice` API registers inventory records; it does not instantiate a Linux mdev ([implementation](https://github.com/apache/cloudstack/blob/4.23.0.0/server/src/main/java/org/apache/cloudstack/gpu/GpuServiceImpl.java#L460)). The optional controller uses standard `mdevctl` persistent automatic definitions, then native rediscovery. The installer also supplies `xmlstarlet`: without it, native discovery incorrectly reported an attached mdev as Free. The controller independently checks actual libvirt attachments and fails closed on disagreement. No inventory entry is fabricated.

| Prerequisite | Reference deployment |
| --- | --- |
| Real profiles | `nvidia-47` / P40-2Q (up to 12), `nvidia-51` / P40-8Q (up to 3), `nvidia-53` / P40-24Q (1) |
| Original 2Q offering | `dc76eb30-18e9-4046-a14f-ddc8c3fc3058`, 2 CPUs / 4 GiB RAM |
| Small 8Q offering | `fa8a6b79-ac61-4a99-9fdf-db8a3f7114b2`, 1 CPU / 1 GiB RAM |
| Small 24Q offering | `bfb6f638-5d75-4a17-bff8-fc6b634a2bc4`, 1 CPU / 1 GiB RAM |
| Offering settings | `gpucount=1`, actual native mdev profile, 20 GiB local root disk; platform administrator creates offerings in the agent's Configure dialog (GPU section) |
| Scope | Main Agent domain `44752458-45ae-4821-a6a2-bb112ab31754` (and authorized descendants); verified visible with Main Agent's native account key |
| GPU quotas | Main domain explicitly capped at 3 through native resource type 16; account limit remains 20. Native CloudStack quota applies to agent API calls; separate operator policies constrain host pool preparation |
| Approved Ubuntu build base | `c2d0a60b-460d-46d5-bf75-85cce3a8b4c0`, private Ubuntu 22.04, immutable Canonical release 20261020 |
| Base SHA-256 | `2099e63da0b822ef8e05e3d596c1b402eaaae658fc08ab919cb8495bfcdc488b` |

The pristine base contains no NVIDIA components. Registration used Canonical's immutable image URL and CloudStack's `{SHA-256}` checksum syntax. An administrator recorded a guest sudo approval for this build template, and private templates derived through the controlled creation path inherit the recorded value. The value is stored but not enforced today: every VM deployed with `managed=true` gets passwordless guest sudo, whatever its template. SSH still uses a non-root identity and a unique per-VM key and host-key pin.

Primary/secondary storage on the host's root filesystem has approximately 58 GiB available at preparation time; the existing archive primary pool has approximately 1.5 TiB available. Check actual free space and CloudStack placement before the later build and clone, allowing room for image copies and package installation. No disk, pool or existing volume was reformatted or moved.

## Pin the kernel and the driver

vGPU branch **16** (host driver 535) is the last NVIDIA branch that supports the Tesla P40, and its maintenance ends in **July 2026**. No newer release will follow a kernel that stops building the module, so keep both the vGPU Manager and the kernel where they work. On Ubuntu 24.04, with the manager installed as `nvidia-vgpu-ubuntu-535`:

```sh
dkms status    # the nvidia module must be listed as installed for the running kernel (uname -r)
sudo apt-mark hold nvidia-vgpu-ubuntu-535 linux-generic linux-image-generic linux-headers-generic
apt-mark showhold
```

Holding the three kernel meta-packages keeps APT and unattended upgrades from bringing in a newer kernel; use the meta-packages your host actually has (`dpkg -l 'linux-*generic*'`). A newer kernel that is already installed still boots at the next restart, so check that `dkms status` lists the module for it too, or remove it or select the working kernel in GRUB before rebooting. Guests must stay on a driver of the same 16.x branch.

The price is that the host no longer receives kernel security updates on its own. Treat that as a reason to keep this host and its management network private, and lift the holds (`apt-mark unhold`, same names) only as a planned change with a tested way back to the old kernel.

## Private driver delivery

The matching **535.309.01** guest `.run` installer is staged by an operator in the existing application's private volume. Neither the archive nor any binary payload is committed, included in the container image, sent to a provider, or served over HTTP. No extra host mount or public endpoint is introduced.

Main Agent's approved asset ID is `nvidia-grid-535-309-01`, size **347,794,609 bytes**, SHA-256 `a5fa966d2de4953b4e7cb8016064bc23a8f9a0cd23f56e10cd122a785426d5ff`. The backend streams it only to an authorized managed guest through pinned-key SFTP:

```text
transfer_vm_file(vm_id=AUTHORIZED_VM_ID,
                 source="asset:nvidia-grid-535-309-01",
                 destination="/tmp/nvidia-guest.run", direction="upload")
```

The model receives metadata/receipts, not binary contents or host paths. The normal workspace upload/download limit stays **8 MiB**. Only explicitly approved assets may exceed it (hard maximum 512 MiB); the backend verifies the staged file's digest and size before opening the remote destination. Symlink sources, unrelated-agent assets and tampered payloads fail closed. The operator owns the staged read-only directory/files.

To prepare another installation, use `scripts/stage_guest_asset.py --source PRIVATE_LOCAL_BUNDLE --id ASSET_ID --name DISPLAY_NAME --agent-id APPROVED_AGENT_ID --sha256 EXPECTED_SHA256` as root. Verify acquisition and licensing through your authorized supplier. Never put license credentials in the command line or chat. This setup requires no Agentor imports.

## Agent capabilities and administrator boundary

CloudStack's native account, domain and role decide every infrastructure API an agent may use, including `createServiceOffering`, `updateServiceOffering`, `createTemplate` and `changeServiceForVirtualMachine`. Search, description and execution use that account's one API key pair with no extra allow/deny rules. A denied API call is never retried with a parent or platform identity. Explicit managed GPU lifecycle requests use the private controller for permitted mdev preparation and pool reconfiguration. Ordinary native API dispatch remains unchanged; it never retries a denied operation with a privileged identity.

Credential rotation replaces the account's single pair after native owner/access validation. A human platform administrator may explicitly adopt a selected replacement key for that exact agent user/account/domain. Existing credentials are preserved during schema migration; retired provisioning credentials are archived encrypted for deliberate cleanup rather than revoked automatically. `approve-template --guest-admin` records a template as a trusted managed build base with guest sudo. That value is stored but not enforced today; all managed VMs get guest sudo with or without it:

```sh
sudo .venv/bin/python scripts/admin.py rotate AGENT_ID
sudo .venv/bin/python scripts/admin.py approve-template TRUSTED_TEMPLATE_ID --guest-admin
```

Opt into private managed-image creation with `execute_api(command='createTemplate', params=..., managed=True)`. This enrollment workflow accepts only an owned, stopped managed VM's root volume and keeps the image private; default native API calls still permit every parameter authorized by the CloudStack role, without automatic image approval. The app verifies native account/domain ownership and readiness before approving the result for managed deployment. Creation intent/result is encrypted and durable; unresolved dispatches block repetition. `recover-templates` only locates and binds existing ready private templates; it never creates another image. The agent can inspect and bind the same saved operation through `recover_operation`; legacy `repair-execution RUN_ID --deployment-id TEMPLATE_OPERATION_ID` remains available for administrator repair.

Before creating a reusable image, the agent must remove temporary installers and machine-specific secrets, remove the source's authorized SSH keys/host keys, run `cloud-init clean --logs --machine-id`, and stop the source. Subsequent deployment with `managed=true` receives fresh backend-generated guest credentials; native deployment otherwise preserves caller-supplied user-data. Do not bake licensing tokens into a reusable image.

## Persistent installation and GPU policies

On a compatible host with its licensed NVIDIA vGPU Manager already installed, set `ENABLE_GPU_CONTROL=true` in `.env` **before the standard installer**. `setup.sh --install` (or `--existing`) installs `mdevctl`/`xmlstarlet`, detects the single local mdev-capable GPU and verified native KVM host, installs the socket-activated root controller, and adds the private Compose socket mount. With multiple candidate GPUs, specify `GPU_PARENT`; to manage several, separate their PCI addresses by commas (see [Several GPUs](#several-gpus)). Existing Compose override files are preserved. No Agentor import or manual package installation is needed. The licensed NVIDIA manager and private guest bundle are supplied by the operator, not redistributed by this repository.

The helper has no public listener or generic host-command API. The socket accepts only root/the backend UID, and the backend verifies the root peer. Root-owned `/var/lib/dirigentenstab/gpu-control.db` stores policies, explicit pool owners and operation receipts. CloudStack remains authoritative for hierarchy, accounts, authorization, GPU quotas and reservations. Persistent mdev definitions live in `/etc/mdevctl.d`; systemd and mdevctl restore service/device state after boot. An actual host reboot is not part of this update's validation. The helper runs as root from its own copy in `/usr/local/libexec/dirigentenstab-gpu/` (application code plus a private virtual environment built from `requirements.lock`, root-owned and writable by nobody else), never from the checkout; only `.env`, the master key and the database are still read from their usual places. Pulling a release therefore changes nothing until the installer runs again. `dirigentenstab update` runs it for each release once the new app is healthy. By hand, never run it earlier (it would migrate the database under the old app) or while a GPU operation is in progress, and run it from the checkout: `sudo .venv/bin/python scripts/install_gpu_helper.py --auto` (or with the same `--parent` and `--host-id` as at installation). It refreshes the copy, needs access to the Python package index when dependencies changed, and restarts `dirigentenstab-gpu.service` if it is running.

Use the **GPU** section of an agent's Configure dialog as a human platform administrator to set profiles, native maximum allocations, release on stop, unused-pool reconfiguration and subgroup capacity permissions. Every ancestor must grant permission; a child only narrows it, so saving a wider policy first shows exactly which ancestors would widen and saves them top-down after confirmation. Agents can ask for missing profiles with `request_gpu_profiles`; the owner approves it in the escalation queue, where the same widening plan is shown. Existing free devices require an explicit administrator ownership claim. Agents cannot invoke local host-policy, device-claim or host-credential operations. They can create or update native CloudStack offerings whenever their own role permits it. A requesting group may change only devices owned by itself or descendants, with the device owner's policy also enforced. Unknown owners, foreign devices, allocated/reserved devices and actual libvirt attachments prevent reconfiguration. Because native allocation offers no domain-specific device selector, ambiguous same-profile capacity in other pools/hosts is rejected rather than risking a foreign assignment.

The managed host-controller workflow is serialized and uses stable server-side run/tool-call identifiers tied to the authenticated human conversation owner. Its VM mutations still use the selected agent's own credentials; a native rejection never falls back to the controller's platform key. Set `managed=true` on GPU deployment and lifecycle calls to use this controller; ordinary native calls follow CloudStack directly. Stop applies the authorized domain-scoped native `gpu.detach.on.stop`; stopped GPU-to-CPU offering changes release quota. Resource resizing on a stopped VM may retain the exact same profile/count. Profile changes require release to CPU first. Unused, owned homogeneous pools can then transition from three 8Q devices to one 24Q device when every effective policy, native reservation and physical constraint permits it. No unrelated VM is stopped. A pool change first waits up to 30 seconds for running CloudStack jobs; if they do not finish, the request is refused and nothing is changed. A job that appears during the change makes the controller hand the unused devices back to CloudStack before it gives up.

After interruption, the agent uses `execution_state` to read the controller’s saved outcome and inspect actual infrastructure. A preparation that fails or is interrupted before anything changed is closed as failed and does not block later GPU work; the request can simply be made again. `recover_operation` explicitly resumes an existing pre-dispatch preparation plan under the active conversation’s current authority; it never resubmits an uncertain VM dispatch. Accepted active work resumes automatically after application restart, while owner-stopped and agent-paused conversations stay paused. Administrators can also inspect/reconcile saved GPU operations in Platform settings (GPU operation recovery) or beside the operation in the GPU card of **Resources**. The controller also runs that same check by itself when it starts and every five minutes after: it closes a sent operation, or a VM start interrupted during its preparation, only when CloudStack proves the outcome, and leaves every other one (including saved deployment plans) to the owner. A start is proven when the VM is Running and either its CloudStack job succeeded or CloudStack has allocated it exactly the slices its offering calls for.

**Resources** in the sidebar shows every mdev-capable GPU of the host with its slices, their holders and unfinished operations. The total memory is what the GPU's largest profile layout provides; the memory in use is the sum of the slices held by VMs, not a measurement inside the guests. The controller prepares, assigns and allocates slices only on the GPUs named by `GPU_PARENT`; the card marks others as not managed. A card that a VM holds as a whole is shown as such. Back up both SQLite databases, their matching app key/configuration and mdev definitions before upgrades; see [RECOVERY.md](RECOVERY.md).

For repeatable hardware acceptance, `scripts/gpu_lifecycle_acceptance.py --run --cleanup` uses a real CloudStack-backed human login, Main Agent, the normal web UI, durable conversation continuation, native result verification and desktop/mobile screenshots. It stops before any NVIDIA installation/image/workload. Supply root-private `/var/lib/dirigentenstab/setup/gpu-lifecycle-test.json` with `origin`, `zone_id`, `template_id`, `offering8`, `offering24`, and `cpu_offering`; these identify already approved resources, not credentials. Human login is read only from the protected setup file (or `--credentials-file`), never a fixture/provider key. The optional manual private-cloud CI input enables this test on an already prepared acceptance runner with Playwright; it defaults off. Its saved receipt prevents resubmission after interruption. Managed agent calls can prepare unused owned pools and transition between allowed profiles under every ancestor policy; the controller rejects allocated, reserved, foreign or unknown capacity. Cleanup is a separately authorized root-operator action using protected maintenance credentials: the cleanup identity is selected explicitly, never as a fallback for a rejected agent request. Cleanup verifies the exact four IDs, native account/domain, test names and stopped CPU-only offerings, excludes every baseline VM, and checks the original inventory afterward. Archive a completed receipt deliberately before starting a new acceptance run.

### Several GPUs

`GPU_PARENT=0000:07:00.0,0000:41:00.0` lets the controller manage both GPUs; run the installer again after a change. The GPUs must not use one profile id for different profiles, because policies name a profile by its id. For new slices the controller first uses GPUs that have room without any change. Only if that is not enough does it switch the unused slices of another GPU, under the same checks as before, and it skips a GPU with foreign, allocated or attached slices if another one can be switched. Slices and VMs of the remaining GPUs are not touched. A GPU that a VM holds as a whole is left out until the VM gives it back.

Operations stay serialized over all managed GPUs, and an unfinished one blocks new vGPU work on all of them. CloudStack chooses a slice by profile, not by GPU, and a lost outcome is proven against all running CloudStack jobs, so separate locks would weaken the recovery.

Release 0.1.44 and older know only one address: before a rollback, set `GPU_PARENT` back to one GPU and reinstall the older controller.

Whole GPUs do not need this controller; see [GPU_QUOTAS.md](GPU_QUOTAS.md#whole-gpus-passthrough).

## Licensing is separate from assignment

The operator will handle licensing inside the future guests. This update does not deploy a license service, transfer tokens, bypass enforcement or validate entitlement. A P40 Q-series profile requires the appropriate NVIDIA vWS entitlement and authorized NVIDIA License System configuration; successful mdev assignment alone does not prove licensing or usable CUDA. See [NVIDIA's licensing requirements](https://docs.nvidia.com/vgpu/sizing/virtual-workstation/latest/overview.html) and [release matrix](https://docs.nvidia.com/vgpu/index.html). The 16.x branch's listed vendor support period ended July 2026; the working host installation was intentionally preserved. Any future upgrade is a separate platform-administrator decision.

## Remaining acceptance gate

The final GPU-worker image and GPU workload have **not** been built or tested. Start the later task in the normal web UI. Require the selected real 2Q offering, approved Ubuntu build base, private bundle delivery, authorized guest licensing, driver/device verification, creation of a private reusable template, a second deployment and actual GPU workload evidence. Select a guest CUDA/application stack compatible with Pascal and the installed 535 driver. Preserve all pre-existing VMs and stop on ambiguous outcomes rather than replaying creation.
