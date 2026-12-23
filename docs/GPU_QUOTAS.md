# GPU quotas and compute offerings

CloudStack owns GPU devices, passthrough, vGPU profiles and resource accounting.
Each Dirigentenstab agent uses its own account's single API key pair. Native
CloudStack account, domain and role permissions decide which APIs it can call;
there is no application API allow/deny list or privileged fallback.

GPU resource type is **16** in the pinned
[CloudStack 4.23 resource enumeration](https://github.com/apache/cloudstack/blob/4.23.0.0/api/src/main/java/com/cloud/configuration/Resource.java).
Some API parameter descriptions still list only older resource types. Configure
GPU limits through CloudStack's supported UI/API, including
`updateResourceLimit domainid=<domain> resourcetype=16 max=0` as an authorized
platform administrator. `-1` means unlimited for that domain; it does not remove
a limit on an ancestor.

[CloudStack checks every non-ROOT ancestor](https://github.com/apache/cloudstack/blob/4.23.0.0/server/src/main/java/com/cloud/resourcelimit/ResourceLimitManagerImpl.java)
and maintains aggregate domain usage. Its native `ROOT` domain is always
unlimited and rejects attempts to set a resource limit. The application's root
agent belongs to the separate `/Agents` domain, whose limits can be set to zero.
Native system/root administrator accounts bypass resource limits; no managed
agent receives one of those account types.

Every generic VM and offering operation uses the calling agent account's one API
key pair. CloudStack authorizes the command and enforces offering visibility,
account/domain limits and reservations. Dirigentenstab does not add a GPU API
policy, query parent credentials to widen access, or route a rejected request
through the privileged host controller. Native-authorized `createServiceOffering`
and `updateServiceOffering` remain available like any other discovered API.

Use modern offerings with a vGPU profile and positive native `gpucount` for native
GPU accounting. Stopped VMs normally retain their GPUs and count toward limits;
CloudStack's `gpu.detach.on.stop` setting changes that behavior. Physical mdev
creation and safe pool transitions are separate human-operated host preparation,
subject to real profile capacity, explicit device ownership and libvirt attachment
checks. Those host controls do not grant or remove the agent's CloudStack APIs.

## Whole GPUs (passthrough)

CloudStack assigns whole cards by itself; the GPU controller is only for vGPU slices and need
not be installed. Use `managed=true` as for every SSH-managed VM: deploy, start, stop and
offering changes then take CloudStack's normal path.

CloudStack 4.21 and later describes a whole card as one more vGPU profile of that card. The hub
treats a compute offering as a whole GPU only if `listServiceOfferings` returns all of these:

| Field | Value |
| --- | --- |
| `gpucount` | 1 or more |
| `gpucardid`, `vgpuprofileid` | present |
| `vgpuprofilename` | exactly `passthrough` |

There is no better marker: CloudStack [creates a profile of this name for every card](https://github.com/apache/cloudstack/blob/4.23.0.0/server/src/main/java/org/apache/cloudstack/gpu/GpuServiceImpl.java),
refuses a second one per card, and its [KVM agent](https://github.com/apache/cloudstack/blob/4.23.0.0/plugins/hypervisors/kvm/src/main/java/com/cloud/hypervisor/kvm/resource/LibvirtComputingResource.java)
reports whole cards under it. Do not rename the profile. Any other GPU offering goes to the
controller, which refuses what it cannot match to a profile of the host.

- **Permissions.** Offering visibility and the GPU quota of every ancestor domain apply always;
  a whole card counts as one GPU. With the controller installed, an agent also needs *Whole GPU
  (passthrough)* among its allowed profiles, and so does every ancestor. It is off until you
  grant it. Agents can ask with `request_gpu_profiles` (profile `passthrough`).
- **Cards that carry slices.** Discovery marks such a card `VGPUOnly`, and CloudStack does not
  assign it as a whole. With the controller installed, the hub also refuses while CloudStack has
  not yet discovered slices that exist on the host. In the other direction, the controller does not
  slice a card that a VM holds as a whole, even while that VM is stopped. An unsliced card of the
  controller can go to a whole-GPU VM, if the agent may use whole GPUs.
- **Stopped VMs** keep their card unless CloudStack's `gpu.detach.on.stop` is set for the domain.
  Unlike a vGPU stop, stopping a whole-GPU VM does not change that setting.
- **Host.** IOMMU must be on. The 4.23 discovery finds the PCI classes *3D controller*,
  *Processing accelerators* and *Display controller*, not *VGA compatible controller*, which many
  desktop cards report.
- **After a rollback** to 0.1.44 or older, remove `passthrough` from the GPU policies before
  changing them: the older controller refuses to save a profile it does not know. Until then the
  permission has no effect there.

### Test with a real card

Whole cards are covered by tests with synthetic data only. To check one, use a card whose loss
from the host you can afford, and no display attached to it:

1. As platform administrator run `discoverGpuDevices id=<host>`, then `listGpuDevices hostid=<host>`.
   The card must be `gpudevicetype=PCI`, `state=Free`, `managedstate=Managed`,
   `vgpuprofilename=passthrough`.
2. Create a small compute offering with that `vgpuprofileid` and `gpucount=1`, visible to one
   agent's domain. Set the domain's GPU quota to 1 and, with the controller installed, allow
   *Whole GPU (passthrough)* for the agent.
3. Ask the agent to deploy a managed VM with it. In the guest, `lspci -nn` must list the card;
   Resources shows it as *Whole GPU* with the VM's name.
4. Ask for a second such VM. It must be refused for the quota (or for lack of a free card).
5. Stop the VM: the card still belongs to it. Start it again and repeat `lspci -nn`.
6. Destroy and expunge the VM. The card must be `Free` again and back with its host driver
   (`lspci -k`).
7. Only on a card that can also be sliced: with one slice in use, try step 3 again. CloudStack must
   refuse, and the VM with the slice must keep running.

## Real acceptance test

After host/application setup, run explicitly on the platform host:

```sh
sudo .venv/bin/python scripts/gpu_acceptance.py --run
```

The test creates owned, tracked administrative domains and compute-offering
metadata beneath the application root. It sets a parent GPU quota to zero and
both a child and grandchild to unlimited. It uses a real discovered GPU profile,
requires the native deployment error to identify a GPU quota violation, and
checks that an offering restricted to a sibling domain is unavailable. These
assertions exercise CloudStack directly with the leaf agent's credentials.

Every attempted test deployment sets `startvm=false`. No GPU assignment, PCI
binding, existing VM shutdown or driver reconfiguration occurs. A failure that
unexpectedly creates a stopped VM records its ID for administrator review. The
test never treats missing GPU hardware or storage capacity as proof of quota
enforcement.

The root-private journal
`/var/lib/dirigentenstab/setup/gpu-acceptance.json` records owned agents,
offerings, API calls and rejection messages. Repeated runs reuse those resources.
The deliberately denied GPU quotas remain on the owned test domains; other
domains' limits remain unchanged. These tests establish quota and authorization
behavior, not successful CUDA/vGPU workloads or licensing compatibility.

The historical CloudStack 4.23.0.0 acceptance run passed with a discovered Tesla P40
passthrough profile and local-storage GPU offerings. Native CloudMonkey calls
returned HTTP 535 for the ancestor GPU quota of zero and HTTP 531 for the
sibling-only offering. That release also had a backend preflight, since removed so native permissions
remain the sole authority. No VM was created by these denied requests and no GPU assignment was attempted.
