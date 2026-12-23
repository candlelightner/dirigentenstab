<p align="center"><img src="dirigentenstab/static/signet.svg" width="96" alt="Dirigentenstab signet"></p>

# Dirigentenstab

A small, self-hosted hierarchical AI agent manager backed by **Apache CloudStack 4.23.0.0**. MIT licensed. One Python/NiceGUI application, Pydantic AI, SQLite, encrypted credentials, and AsyncSSH.

CloudStack owns domains, permissions, quotas, KVM, storage, templates, consoles, snapshots and backups. Dirigentenstab owns independent conversations, autonomous background work and model configuration. Only the owner assigns tasks; the hierarchy defines administrative scope. It does not replace CloudStack's infrastructure management.

## Screenshots

<p align="center">
  <img src="docs/screenshots/workspace.png" width="720" alt="Workspace with the agent hierarchy and a conversation">
</p>
<p align="center">
  <img src="docs/screenshots/login.png" width="420" alt="Sign-in page">
  <img src="docs/screenshots/mobile.png" width="200" alt="Conversation on a phone">
</p>

## Install

With an existing CloudStack 4.23 or later you need a Linux host with Docker, a CloudStack API key and four lines in `.env`:

```sh
git clone https://github.com/candlelightner/dirigentenstab.git
cd dirigentenstab
# create .env and the key file as shown in docs/INSTALLATION.md
sudo ./setup.sh --install --existing
sudo docker compose up -d
```

[Installation](docs/INSTALLATION.md) describes this step by step, and the full installation of CloudStack and the app on an empty Ubuntu 24.04 server. Setup first checks everything, names all problems at once and changes nothing until they are solved.

The default application address is **https://localhost:3000**, bound to **127.0.0.1:3000**. Choose a free port in `.env` when another service uses 3000. Setup creates a local TLS certificate, a separate encryption master key, a persistent Docker volume, a dedicated CloudStack domain administrator Main Agent, and a separate Global Admin with its own native root administrator account. Use the CloudStack human administrator identity to sign in. There is no public registration.

Existing installations can add Global Admin without rotating Main Agent keys or changing its history:
`sudo .venv/bin/python scripts/admin.py provision-global-admin` (authenticate as the human CloudStack root administrator).
Global Admin appears above the existing tree and initially copies Main Agent's model/thinking/compaction settings while enabling all central provider, MCP server/tool and owner SSH access. Save individual settings to narrow these defaults; running provisioning again preserves them. Native APIs, including `createServiceOffering` and `updateServiceOffering` with `domainid=public`, run with the selected agent's own identity. Host GPU policies remain enforced.

Configure a provider in the web UI, set an optional **Request timeout (seconds)** (10–1800 s, default 60 s for slow local inference), run **Test tool calling**, and assign its model to an agent. OpenAI-compatible Chat Completions, OpenAI Responses and Claude's own API (Anthropic Messages, with prompt caching) are supported; presets for OpenAI, Claude, OpenRouter, Ollama and llama.cpp fill in protocol and address. After the first sign-in, a short guide leads from the first provider to the first message and VM. If the test fails, it names the cause and quotes the provider's message. Local inference is a separate service; see the [tested llama.cpp example](docs/LOCAL_INFERENCE.md) and [troubleshooting](docs/TROUBLESHOOTING.md). No commercial API is required.

## Agent prompts, skills and external tools

Select an agent and open **Configure** to edit its **System prompt**. The owner can configure any visible agent; a parent agent can configure descendants within its own provider/MCP allowance. An agent can edit its own prompt, but cannot change its own model or enabled tools. Configuration changes pause affected active conversations, apply the settings, and resume saved work. System prompts do not change CloudStack permissions. A root administrator can delete model providers and MCP servers that no agent uses directly. Revoking an agent keeps its conversations: their owner can read, search and export them through the sidebar view **Revoked**. Built-in global skills (`dirigentenstab/skills/*.md`, including `workspace` and `agent-shell-host`) are synced automatically as read-only procedures; agents and the owner can create custom skills under **Skills** (see [skills guide](docs/SKILLS.md)) and inspect per-agent **Usage** telemetry inside any skill dialog. Agents can also inspect other conversations belonging to the same agent and owner via read-only `list_conversations` and `get_conversation_context` (cached per message fingerprint). The conversation Run details menu supports **Export Markdown**, **Export JSON**, **Compact now** / **Compaction summary**, and **Search messages** (single-agent or **All visible agents**, also reachable from `Ctrl/Cmd+K`); the escalation inbox supports Agent/Command/Age filters and **Dismiss filtered**.

Use **Thinking level** in the same dialog to select the model's reasoning effort. The choices use advertised model capabilities when available; the hint identifies documented fallbacks or unavailable capability information. **Model default** preserves the provider's default behavior. Changes resume active work with the new configuration. Messages can include up to four images (PNG, JPEG, GIF or WebP, 5 MiB each) via the attach button, paste or drag and drop; in SSH terminals the image upload button, paste or drop saves the image under `/tmp/dirigentenstab-pastes` and pastes its path. The chat shows an animated **Thinking…** status while a reply is in progress; this indicates activity rather than exposing the model's private reasoning.

Conversations run independently, including multiple conversations with the same agent. Work continues when you select another conversation, close the browser, sign out, or your login expires. Accepted work uses the agent’s own CloudStack credentials and resumes after an application restart. Stopped or agent-paused work stays paused. There are no overall task runtime, request-count or tool-call budgets; provider/native limits, bounded outputs, network timeouts and finite execution capacity still apply.

A new message interrupts only its current conversation and continues from saved progress. **Stop conversation** also stops only the current conversation. A submitted remote operation may still finish; the agent receives saved action details and inspects actual infrastructure state before deciding whether to retry, continue or ask for help. The hub shows saved progress, completion and blocked/paused status.

Open **Configure → Advanced → Context compaction** to choose a separate compaction provider/model and an automatic compaction percentage (disabled by default). The percentage measures estimated input usage against the model's context window after reserving response space: up to 8,192 tokens, or one quarter of a smaller window. Context limits use provider metadata when available; enter a manual token limit when unavailable. The chat meter appears when automatic compaction or a manual context limit is configured. Usage is an estimate from message, instruction and tool metadata size, not an exact provider token count.

Compaction summarizes completed older exchanges only in the context sent to the model; the full encrypted transcript and saved operation state remain intact. The latest user request, system instructions and recent tool exchanges stay available. Summaries use the selected model with no tools. Choose a compaction model large enough for the prefix being summarized: an oversized input, failed request or unusable summary stops the invocation with the original history retained. Changing these settings resumes affected active work under the new configuration without restarting the application.

Each compaction has its own bounded model request (using the compaction provider's configured timeout, default 60 seconds, and up to 4,096 output tokens); it does not impose an overall task budget. When the conversation model also summarizes, its smaller response reserve applies to the summary too.

Open **Configure → Tools → MCP tools** to connect an optional remote HTTPS / Streamable HTTP MCP server, such as a web-search service. Saving or selecting a server automatically detects its tools; check the tools you want to assign and select **Save assigned tools**. Use **Refresh tools** to reload the catalogue. The human owner centrally manages endpoints and encrypted bearer credentials. A blank credential field retains the stored value; use the clear option to remove it. New subgroups inherit their parent’s selected providers and MCP tools; the parent can narrow these selections. A provider or MCP tool must remain enabled at every ancestor. Disabling ancestor access prevents subsequent calls while preserving descendant selections for re-enabling later. Local stdio servers and process execution are unavailable.

For **Tavily**, select the main agent, then **Configure → Tools → MCP tools → New server**. Enter name `Tavily`, endpoint `https://mcp.tavily.com/mcp/`, and your `tvly-...` key in **API key / bearer token**. Keep the key out of the URL; the backend sends it using [Tavily’s supported bearer authentication](https://github.com/tavily-ai/tavily-mcp#remote-mcp-server). Save the server, then check `tavily_search` in the detected tools and save its assignments on the main agent and every ancestor/target agent that should use it. Optionally select the extract, crawl, map or research tools; see the [current tool catalogue](https://docs.tavily.com/documentation/mcp). Registering a server grants no agent access until tools are assigned. Tavily uses the same generic MCP integration.

**MCP export.** Use a hub agent's own tools from Claude Code, Codex, Gemini CLI or opencode: **Configure → Tools → MCP export → Create key** (global keys: **Platform settings → MCP**) shows the token once with ready-to-copy client snippets for `{PUBLIC_ORIGIN}/mcp`. A per-agent key acts as that agent (descendants at `/mcp/<agent_id>`); a global key acts as Global Admin or any agent; sealed `shell` and `{{mcp_key}}` keys act only as their own agent. Calls run with the agent's own CloudStack permissions, are durable, and appear in an "MCP · label" conversation. Agents can configure a harness inside a VM without seeing the token via `{{mcp_key}}`, `{{mcp_url}}` and `{{mcp_hosts}}` (an `/etc/hosts` line for guests that cannot resolve the hub name) in `run_vm_command` `env` or `write_vm_secret_file`.

External tool results are untrusted data. Generic MCP calls use the existing durable execution tracking; uncertain outcomes are returned to the agent for investigation rather than silently replayed. Only assign tools and send queries to services you intend to trust with that data. See [security](docs/SECURITY.md) for the boundaries.

CloudStack `execute_api` calls use native behavior by default, preserving caller-supplied names, user-data and publication settings. For application-managed SSH enrollment, explicitly set `managed=true` when deploying from a cloud-init-compatible template. A managed deployment keeps a caller-supplied `name` (which must be unique among the account's VMs) and otherwise uses `ds-vm-<id>`. Compatible managed deployments receive agent guest-admin access and the centrally configured owner SSH public key; enrollment does not remove privileges or secrets already baked into an image. The selected offering's root disk must fit the template; fixed disk offerings may ignore `rootdisksize`. The same option on `createTemplate` selects the durable private-template workflow; it does not restrict ordinary native template creation.

Set the owner’s public key once in **Platform settings → General → Owner SSH public key**. Managed enrollment needs no owner private key and does not modify existing VMs. The hub stores no owner private key: the in-browser SSH terminal connects as the VM’s managed `dirigent` user with that VM’s managed key after CloudStack authorizes the signed-in owner for the owning agent, so it is available for managed VMs. The VM overview shows status, available SSH details and CloudStack links; lifecycle actions remain in chat and CloudStack. In the sidebar, select VMs to open a VM with SSH (default) or its CloudStack console, embedded or in a new tab. Sidebar Agents/VMs selections and Show aliases are saved per user in this browser across refreshes. Console access uses the signed-in owner’s native CloudStack permissions and a fresh endpoint ticket per connection. The **Files** mode browses the VM over SFTP on the same managed connection, with per-file download and upload (100 MiB per file) into the current directory.

**Agent shells:** each agent can have its own terminal container (Claude Code, Codex, opencode) on a dedicated host VM, behind a **Chat | Terminal** toggle. The terminal is one lasting session (zellij): closing the tab only detaches, so a running agent keeps working and the next opening, on any device, picks it up. Pick the host in **Platform settings → Shells → Agent shell host**, tag a managed VM `dirigentenstab-agent-shell-host`, or press **Set up with Main Agent** and let the built-in [`agent-shell-host` skill](dirigentenstab/skills/agent-shell-host.md) deploy one. The image is built from [`docker/agent-shell`](docker/agent-shell). Agents (and the owner in Configure agent -> Advanced -> Shell image) can extend an agent's shell image through a structured spec: catalog harnesses (gemini, qwen, aider) and Ubuntu apt packages apply immediately, extra apt repositories, npm, pip and downloaded URLs need owner approval in the escalation queue; subagents inherit the nearest ancestor's spec and the hub builds and recreates the container (home is kept). Logins: store a `claude setup-token` token as the secret `CLAUDE_CODE_OAUTH_TOKEN` and grant it to agents (granted secrets become environment variables in the agent's shell; `GH_TOKEN`, `GEMINI_API_KEY`, `OPENAI_API_KEY` work the same way); file logins (Codex, Gemini, opencode, gh) are shared by all agents through a `ws-logins` volume (Platform settings -> Shells -> Share harness logins across agents; two agents refreshing one token at once can log it out, log in again). Each agent's home is a fixed-size ext4 image (Platform settings -> Shells -> Agent shell home size, 5 GiB by default); the host needs `e2fsprogs` and disk for the homes. Touch screens get a key bar (Esc, Tab, Ctrl, Alt, arrows) above SSH terminals.

**Push notifications:** a platform administrator can switch on **Settings → Push notifications on this device** to learn on a locked phone or closed browser that an agent needs a decision. On iPhone and iPad, first add the hub to the Home Screen and open it from there. The message names only the agent and travels encrypted through the push service of the browser's vendor (for example Google, Apple or Mozilla), so the application needs outgoing HTTPS to it. Browsers accept push only over a certificate they trust, not the generated development one; see [security](docs/SECURITY.md#push-notifications).

With the optional GPU controller installed, `managed=true` also selects its GPU lifecycle workflow. An authorized agent can prepare permitted profiles from its unused owned pool and deploy using its own CloudStack identity. Existing ancestor policies, native quotas, device ownership and attachment checks apply; policy changes and pool ownership grants remain human platform-administrator actions. Use `managed=true` for GPU start/stop and offering changes to retain controller recovery and release-on-stop behavior. Offerings that give a VM whole GPUs work without the controller; see [GPU quotas](docs/GPU_QUOTAS.md#whole-gpus-passthrough).

## Update, back up, restore

On the host, from the checkout, as its owner (the commands ask for sudo where needed):

```sh
.venv/bin/dirigentenstab doctor        # read-only checks of the installation
.venv/bin/dirigentenstab update        # latest release; goes back by itself if it is not healthy
.venv/bin/dirigentenstab backup        # one archive, including the master key: keep it protected
.venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab   # the same every night, with CloudStack's databases
.venv/bin/dirigentenstab restore FILE
```

See [recovery](docs/RECOVERY.md) for what each command does and how to continue after an interruption, and [backups](docs/BACKUP.md) for regular backups of the app and the VMs, a complete upload example, and restoring to an empty server.

## Health and metrics

`/healthz` is the unauthenticated, cheap liveness check used by compose and deploy verification. Set `METRICS_TOKEN` in `.env` (for example `openssl rand -hex 32`) to enable two more endpoints, both requiring `Authorization: Bearer <token>` and answering 404 while the token is unset: `/readyz` returns JSON checks (database writable, CloudStack API reachable with a cached 3 s probe, platform `status.json` fresh/healthy, per-provider last success/error from run history) and answers 503 when the database or CloudStack API fails; `/metrics` serves Prometheus text (build version, active runs, runs by status, pending escalations, provider errors, cluster CPU/memory allocation from `status.json`).

## Security boundaries

- Human passwords remain with CloudStack. Application sessions are server-side, expiring and revocable; cookies use HttpOnly, Secure and SameSite Strict.
- Each managed agent account uses one encrypted CloudStack API key pair. Its native account, domain and role determine every available API; Dirigentenstab adds no API allow/deny list.
- API search, description and execution use the same agent credentials, including native-authorized service-offering operations. Denials are returned without retrying as a parent or platform administrator. Local shell access and `@file` parameter values remain unavailable.
- Guest SSH uses a dedicated non-root user, a unique per-VM client key and a verified host-key pin. Transfers are confined to the agent's application workspace. No Docker socket or arbitrary host directories are mounted in the application.
- Infrastructure operations can change or delete resources within the agent's CloudStack permissions. Only configure agents and providers you intend to authorize.

Read [architecture](docs/ARCHITECTURE.md), [security](docs/SECURITY.md), [skills guide](docs/SKILLS.md), [sharing agent setups](docs/AGENT_SETUPS.md), [troubleshooting](docs/TROUBLESHOOTING.md), [recovery](docs/RECOVERY.md), and [testing](docs/TESTING.md) before operating a cloud containing valuable data.

Moving from Agentor: the operator-only [workspace migration](docs/MIGRATION.md) and [conversation import](docs/HISTORY_MIGRATION.md) retain the original VMs and volumes for rollback. Imported conversations are read-only references; continuing starts a fresh model conversation.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock -r requirements-test.lock
.venv/bin/pip install --no-deps --no-build-isolation -e .
.venv/bin/ruff check .
.venv/bin/pytest -q -m 'not browser and not live'
```

CI runs unit and integration checks and builds the image. Chromium browser tests run in their own job. Merging a version change in `pyproject.toml` publishes `ghcr.io/candlelightner/dirigentenstab:<version>` and creates its release tag; an explicit version tag is also supported. Pushing or publishing an image never deploys it to your host.

CloudStack 4.23 is a regular release supported until the next regular or LTS release. Its native API roles and domain permissions are used directly; schedule upgrades using the upstream release notes rather than enabling unattended CloudStack upgrades. Third-party components retain their own licenses; see [third-party notices](docs/THIRD_PARTY.md).
