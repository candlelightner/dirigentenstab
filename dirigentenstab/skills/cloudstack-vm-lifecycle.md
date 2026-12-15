Name: cloudstack-vm-lifecycle

Description: Preflight, deploy, enroll, tag, resize, and destroy CloudStack VMs safely, handling Basic vs Advanced zones, capacity thresholds, and storage compatibility.

Text:

Use this for CloudStack VM deployments and lifecycle changes.

1. Preflight before deploying:
   - Check zone (`cloudstack.zones` in context or `listZones`): `zoneid` is required. In a Basic zone (`networktype: "Basic"`), NEVER pass `networkids`.
   - Check templates with `execute_api('listTemplates', {'templatefilter': 'executable'})` (not `'self'`, which hides shared templates).
   - Check offerings (`listServiceOfferings`) and storage compatibility: the root disk must fit the template size, and fixed offerings ignore `rootdisksize`. On a native installation with local-only primary storage, prefer `Dirigentenstab-small` when available (default shared-storage Small/Medium offerings fail placement on local storage).
   - Check `listCapacity` (or `platform_status` if denied) and domain quotas (`cloudstack.quotas` or `listResourceLimits`): do not exceed CloudStack's 85% allocation threshold. Remember stopped VMs still count toward capacity for `capacity.skipcounting.hours` (default 3600 s); destroying with expunge frees capacity immediately.
2. Deploy & enroll:
   - Prefer `execute_api('deployVirtualMachine', params, managed=true)` for cloud-init-compatible templates so `dirigent` (passwordless sudo) and the owner's SSH public key are enrolled. Never pass custom `userdata` when `managed=true`.
   - Give VMs a meaningful hostname-style `name` (unique in the account) and `displayname`.
   - Wait for readiness: `run_vm_command` `{"vm_id":"<id>","command":"cloud-init status --wait"}`. Initial SSH failures for 1–2 minutes while cloud-init boots are normal; retry every 10–15 seconds up to ~2 minutes before treating SSH as failed.
3. Tagging & listing:
   - `createTags` requires indexed parameters: `{"resourceids": "<id>", "resourcetype": "UserVm", "tags[0].key": "<k>", "tags[0].value": "<v>"}` (never a `tags` object/array).
   - `listVirtualMachines` and `listTags` take boolean `listall: true` (e.g. `{"listall": true, "tags[0].key": "<k>"}`) to include descendant domains' resources.
4. Lifecycle & safety:
   - Inspect live VM state (`listVirtualMachines`) before and after `startVirtualMachine`, `stopVirtualMachine`, `scaleVirtualMachine`, or `destroyVirtualMachine`.
   - For GPU VMs, pass `managed=true` on deploy, start, stop, and offering changes so the GPU controller manages device release/recovery.
   - Confirm destructive or irreversible actions (`destroyVirtualMachine`, volume deletion, template deletion) with the owner unless explicitly requested, and never modify resources you did not create unprompted.
