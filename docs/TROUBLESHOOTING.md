# Troubleshooting

## 1. Three Prompt Layers

Every hub agent run receives three ordered layers:
1. **Editable agent prompt** (`agents.instructions`, seeded from `DEFAULT_INSTRUCTIONS` / `GLOBAL_ADMIN_INSTRUCTIONS`) — workflow, CloudStack footguns, retry rules, reporting format. Editable or clearable per agent.
2. **Always-pinned runtime tool rules** (`TOOL_RULES` in `dirigentenstab/runtime.py`) — trust boundaries, secret sinks, delegation prohibition, `execution_state`/`recover_operation` rules, `managed=True/False` semantics, agent-shell rules, skill lock-down, plus conditional GPU request clauses. Cannot be cleared by editing an agent prompt.
3. **Runtime environment context** (`Service.context()` + runtime additions) — `date_utc`, `app_version`, `agent`, `cloudstack` (`domain_id`, `domain_name`, `domain_path`, `account_id`, `zones`, `quotas` limits), `available_api_count`, `skills` metadata, `secret_names`, `tools`, `owner_ssh_public_key`, active-conversation count, pending/uncertain `Saved execution state`, and `Execution recovery`.

## 2. Error Categories (`diagnostics.py`) → First Action

| Category | Typical Cause | First Action |
| --- | --- | --- |
| `authorization` | CloudStack role/domain denial (`432`, `531`) or expired session | Do not retry under another identity; check `search_api` or file `request_escalation`. Re-sign in if human session expired. |
| `authentication` | Invalid provider API key (`401`/`403`) or invalid agent CloudStack key | Check provider credentials in **Model providers**; for agent CloudStack 401, reconcile keys via admin. |
| `cloudstack` | Placement (`533`), quota (`532`/`535`), invalid param (`431`), bad VM state | Call `platform_status` on placement/host errors; check `listCapacity`, quotas, `describe_api`, and live VM state. |
| `model-provider` | Provider 404/429/5xx, malformed tool call, bad model ID | Run **Test tool calling** in **Model providers**: it names the cause and quotes the provider's message. Then check Model ID, Base URL and protocol. |
| `timeout` | Inference, catalogue, or remote call timed out | Raise **Request timeout (seconds)** on the provider (10–1800 s, default 60) for slow local models; for CloudStack `execute_api` 90 s timeouts, inspect `execution_state` and poll `queryAsyncJobResult`. |
| `compaction` | Compaction model failed or returned unusable summary | Original history is preserved; check compaction provider/model health or raise provider timeout. |
| `provisioning` | Run interrupted with `running`/`uncertain` mutation | Inspect `execution_state` and live CloudStack state; use `recover_operation(id)` (`abandon=true` only after confirming no usable VM exists). |
| `configuration` | Invalid model/provider/param setting | Fix the named parameter or agent setting; logged at `WARNING` without stack traces. |
| `budget` | Single-step usage limit hit (e.g., provider test) | Progress is saved; continue or inspect provider tool-calling behavior. |

## 3. "MCP tunnel unavailable" Checklist

1. **Host designation & ownership:** Verify **Platform settings → Shells → Agent shell host** (or tag `dirigentenstab-agent-shell-host`) points to a managed VM owned by `Main Agent` or `Global Admin` with `host_key` recorded.
2. **sshd drop-in:** On the shell host, confirm `/etc/ssh/sshd_config.d/60-dirigentenstab-shells.conf` contains `GatewayPorts clientspecified`, `sudo sshd -t` passes, and `sudo systemctl reload ssh` ran.
3. **Listening socket:** Run `sudo ss -ltn 'sport = :3901'` on the shell host — it must listen on `<gateway>:3901` (default `172.30.0.1:3901`), not `127.0.0.1:3901`.
4. **Firewall (`INPUT` & `DOCKER-USER`):** Ensure `INPUT` accepts `-s 172.30.0.0/24 -d <gateway> -p tcp --dport 3901` **before** dropping container traffic to host addresses, and `DOCKER-USER` blocks RFC1918/CGNAT/link-local for both `172.30.0.0/24` and `172.17.0.0/16` (`docker0`).
5. **Tunnel probe:** Run `sudo docker run --rm --network dirigentenstab-shells --entrypoint curl dirigentenstab-shell:latest -sS -m 5 http://<gateway>:3901/healthz` (must return `{"status":"ok"}`) and re-run the `agent-shell-host` skill if any step is missing.

## 4. GPU Uncertain-Operation Recovery

- Never resubmit a GPU deploy/start/stop/scale after a lost response or timeout.
- Call `execution_state`: for GPU operations it queries the host controller for `gpu_operation_id` and updates completed/failed outcomes automatically.
- If still unresolved, call `recover_operation(gpu_operation_id)` to resume/bind the saved operation.
- Only call `recover_operation(gpu_operation_id, abandon=true)` after `listVirtualMachines` proves no usable VM exists; platform admins can also reconcile or resume saved GPU plans in **Platform settings → GPU → GPU operation recovery** or in the GPU card of **Resources**.

## 5. Local Inference: Timeouts & Tool Calling

- Slow local models (e.g. `llama.cpp` on large prompts or reasoning models) may exceed the 60 s default; raise **Request timeout (seconds)** in **Settings → Model providers** (up to 1800 s).
- Always run **Test tool calling** after changing provider, protocol, or model ID — it verifies a live nonce round-trip through the `probe` tool.
- If `context_window` is not advertised by `/v1/models`, enter it manually in **Configure → Advanced → Context compaction** so automatic compaction and the usage meter work accurately.

## 6. Claude (Anthropic protocol)

- An existing provider with the address `https://api.anthropic.com/v1` and an OpenAI protocol keeps working, but without prompt caching. To switch, set **Protocol** to **Anthropic Messages (Claude)**; address and key stay the same.
- **Thinking level** offers the levels the model list reports. Models that only accept a token budget for thinking (for example Claude Haiku 4.5) offer **Model default** only.
- Anthropic keeps a cached prompt for five minutes. A longer pause, a changed system prompt, other tools, or a new day (the agent's context contains the date) makes the next request write the cache again.
- A single `400` about a thinking block that is bound to a different conversation is handled by the hub: it repeats the request without the old thinking.

## 7. Agent Terminals (lasting sessions)

- **"No lasting session: this shell image is outdated":** the shell host still has an image without zellij, so the tab holds a plain shell. Update the hub first, then **Platform settings → Shells → Re-run setup with Main Agent** (or rebuild `dirigentenstab-shell:latest` from `docker/agent-shell/` at the hub's tag). Each agent's container is recreated from the new image on its next terminal open; homes and logins stay, running programs do not.
- **A running session disappeared:** it ends when the shell exits, when the container is recreated (new image, changed grants, login sharing, home size, shell key or tunnel URL), at once when a secret or shared login is withdrawn or the agent holding one is revoked (audit `retire-agent-shell`), and when the container, Docker or the shell host restarts. Closing tabs and restarting the hub do not end it.
- **The session hangs or looks broken:** typing `exit` in the shell ends it. Otherwise, on the shell host, `sudo docker exec -u dev ws-<agent id> pkill zellij` ends the session; the next open starts a new one.
- **Keys and copying:** zellij takes no key bindings. A lone `Alt+P`, `Alt+_` or `Alt+Esc` arrives after about a second. A lone `Ctrl+\` arrives with the next key (it starts Docker's detach sequence): press it twice to send `SIGQUIT`. Drag copies to the clipboard (needs HTTPS); Shift+drag selects with the browser terminal.

## 8. `Permission denied` from `.venv/bin/dirigentenstab`

The setup of releases up to 0.1.44 left `.venv` to root alone. Repair it once, in the checkout, as its owner: `sudo chown -R "$USER" .venv`, then `.venv/bin/dirigentenstab update`. See [Updating](RECOVERY.md#updating).
