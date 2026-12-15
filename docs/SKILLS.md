# Skills Guide

Skills give agents reusable, step-by-step operational procedures without inflating the system prompt on every turn. Context includes only each eligible skill's name and short description; an agent loads full text on demand via `get_skill`.

## Built-in vs. Custom Skills

- **Built-in skills (`builtin=1`)** live in `dirigentenstab/skills/*.md` and are synced automatically by `Service.sync_builtin_skills()` under Main Agent as globally shared, read-only skills:
  - `agent-shell-host`: deploy or repair the agent shell host VM, Docker userns-remap, image, network, sshd drop-in, and firewall.
  - `workspace`: deploy and configure a workspace or dev VM with optional persistent `workspace-home` volume, hub MCP export, and SSH/noVNC access.
  - `cloudstack-vm-lifecycle`: CloudStack VM preflight, Basic vs. Advanced zones, capacity thresholds, storage fit, enrollment, tagging, and lifecycle actions.
  - `cloudstack-triage-and-recovery`: error evidence, `platform_status`, capacity/quota/disk checks, `execution_state`, and `recover_operation` / GPU recovery.
  - `guest-and-escalations`: `run_vm_command` batching and backgrounding, `transfer_vm_file`, secret sinks, credential boundaries, `request_escalation`, and `create_subgroup`.
- Built-in skills cannot be edited, re-shared, or deleted by agents or the owner—updates ship with the hub. To customize one, create a new custom skill (`save_skill` or **New skill** in the UI) with your own name.
- **Custom skills (`builtin=0`)** can be created and edited by their creator, ancestor agents, or the owner, shared with selected descendants via `share_skill`, or queued for global sharing/removal via `request_skill_global` / `remove_skill` (or approved/deleted directly by the platform administrator).

## File Format (`dirigentenstab/skills/*.md`)

```markdown
Name: short-kebab-or-title

Description: One-sentence summary (1–500 chars) explaining when to load this skill and what it covers.

Text:

Numbered, verifiable procedure (1–60000 chars) with exact tool calls, preconditions, and verification checks.
```

## Authoring Rules

**Good skills:**
- State clear trigger conditions ("Use this when...") and ask only genuinely missing questions.
- Name exact tools, parameters, and verification commands (`listZones`, `templatefilter='executable'`, `findmnt`, `curl`).
- Separate irreversible/destructive steps behind explicit owner confirmation.
- Keep secrets, passwords, tokens, and ephemeral IDs out of skill text—use `{{secret:NAME}}`, `{{mcp_key}}`, `{{mcp_url}}`, and `{{mcp_hosts}}` placeholders instead.

**Avoid:**
- Hardcoding installation-specific IDs, temporary IPs, or secret values.
- Duplicating the same procedure across multiple skills (keep one canonical skill and cross-reference by name).
- Assuming an unverified command succeeded without checking live CloudStack or guest state.
