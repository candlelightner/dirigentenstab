Name: cloudstack-triage-and-recovery

Description: Diagnose CloudStack placement, host, quota, and interrupted/uncertain execution failures using platform_status, execution_state, and recover_operation.

Text:

Use this when a CloudStack call fails, times out, or is interrupted.

1. Preserve exact evidence: quote native CloudStack error codes and `errortext` verbatim; never guess or fabricate causes without checking live state.
2. Placement, capacity, or host errors (`533`, "No destination found", "Unable to create a deployment", VR/host failures):
   - Call `platform_status` BEFORE retrying. If a host is not `Up` or watchdog `issues` indicate a host/management fault, stop and report to the owner instead of resizing or retrying.
   - If hosts are healthy, check `listCapacity` (85% threshold; stopped VMs still count for `capacity.skipcounting.hours`, default 3600 s), domain/account quotas (`listResourceLimits`), offering/storage compatibility (shared vs local storage, offering tags), and template-to-root-disk size fit.
3. Permission denials (`432`, `531`, authorization errors):
   - Never retry under another identity or assume `search_api` absence equals denial; `execute_api` tests actual CloudStack authority.
   - Check open requests in `execution_state` before filing `request_escalation` (and check `escalation_limit`).
4. Timeouts, interruptions, and uncertain operations:
   - `execute_api` times out at 90 s; if CloudStack returned a `jobid` or a mutation became `uncertain`, call `execution_state` first.
   - For async jobs, poll `queryAsyncJobResult` with the `jobid`.
   - For saved managed VM/template/GPU operations (`deployment_id` or `gpu_operation_id`), inspect live VMs/templates first (`listVirtualMachines`, `listTemplates`), then call `recover_operation(operation_id)`. Only pass `abandon=true` after list APIs prove no usable VM exists; never resubmit an uncertain GPU operation before inspecting `execution_state` / `recover_operation`.
5. Stop rule: stop retrying after 2 identical failures without new evidence (excluding bounded post-deploy SSH readiness polling). Report verified findings, live IDs, and concrete options to the owner.
