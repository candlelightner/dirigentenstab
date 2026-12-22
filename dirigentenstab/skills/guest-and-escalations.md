Name: guest-and-escalations

Description: Guest SSH execution, long-running background jobs, file transfers, secret sinks, credential boundaries, owner escalations, and subgroup creation.

Text:

Use this for guest operations, escalations, and subgroup administration.

1. Guest commands (`run_vm_command`):
   - Verify the VM is `Running` and managed before running commands.
   - Batch dependent steps with `&&` to avoid partial success.
   - Output is capped at 32 KiB per command (8 KiB from the beginning, 24 KiB from the end; the middle is cut, the command keeps running). Expect more? Redirect to a file, then read parts with `grep`, `head`, `tail` or `sed -n`.
   - Timeout is 1–600 s (default 120 s). For builds/installs that may exceed 600 s, run detached with an exit marker and poll:
     `sudo nohup sh -c '<cmd>; echo "EXIT:$?"' > /tmp/job.log 2>&1 &`
     Then poll with `tail -n 15 /tmp/job.log; pgrep -f '<pattern>'` until `EXIT:` appears and the process exits.
2. File transfers (`transfer_vm_file`):
   - Specify `direction: "upload"` or `"download"`. Limit is 8 MiB per transfer (use `source: "asset:<ID>"` to upload an approved larger guest asset).
3. Secrets and credential boundaries:
   - `secret_names` shows granted names only. Inject secrets ONLY via `{{secret:NAME}}`, `{{mcp_key}}`, `{{mcp_url}}`, and `{{mcp_hosts}}` inside `run_vm_command` `env` or `write_vm_secret_file` `content` (mode 600). Never place secrets in commands, chat, logs, or skills.
   - `[redacted]` marks scrubbed output; never treat it as an empty string, error, or value to reconstruct.
   - Never run interactive user logins (`claude`, `codex login`, `gh auth login`, `gemini`, `opencode auth login`) or read/print/transfer guest credential files (`~/.claude*`, `~/.codex/auth.json`, `~/.gemini`, `~/.local/share/opencode/auth.json`, `~/.config/gh`).
4. Escalations (`request_escalation`) and `pause_work`:
   - Check open escalations and `escalation_limit` in `execution_state` first.
   - Supply a concise goal, permission limitation, and exact native command + params (note: `userdata` is base64-decoded for the owner's review and stays redacted for agents).
   - Keep working on unblocked tasks; call `pause_work` only when truly blocked waiting for the owner.
5. Subgroups (`create_subgroup`):
   - Parents configure descendants (`configure_agent`, native CloudStack `updateResourceLimit` / roles) but NEVER assign work to them. Act on descendants' resources using your own identity.
