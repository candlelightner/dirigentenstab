# Sharing agent setups

An agent's setup can be saved as one readable JSON file and used by someone else to create a similar agent.

## Export

Open the agent menu in the header and choose the share icon (**Export agent setup**). The dialog shows everything the file contains; **Download** saves it. Read the prompt and the skills first: they are free text and can hold private information the hub cannot recognise.

The file contains the name, prompt, custom skills (the agent's own, those shared with it and global ones), names of built-in skills, the switches for escalation requests and owner SSH public key access, MCP servers by name with the allowed tool names, model name and thinking level, and the most common VM size in the agent's own domain.

It never has a field for provider or MCP keys, headers, addresses, CloudStack identities, SSH keys, secret names, conversations, saved context summaries or local ids. Provider selection, compaction, shell image and GPU settings are left out too, because they only make sense on this installation. If a known key, SSH public key, private address or id appears inside a text, it is replaced by `[redacted]` and the dialog says so.

## Import

Select the parent agent, then **Create subgroup** in the agent menu and **Import from file**. The form is filled in from the file. Check the prompt and open every skill: they come from someone else and will instruct your agent. Change or untick what you do not want, then create the subgroup as usual.

- The new agent gets nothing the parent does not have. A switch or MCP tool the parent may not use stays off.
- What this installation lacks (model, thinking level, MCP server or tool, built-in skill, matching compute offering) is listed and stays at the default for a new subgroup. MCP servers are matched by name; set up a missing one yourself and assign its tools afterwards.
- MCP servers the file does not mention are inherited from the parent, as for every new subgroup. The form lists them.
- A skill whose name is already used for other content is offered under a new name. Existing skills are never changed.
- An agent has no setting for a VM size. **Add this size to the system prompt** adds it as one sentence.

If the agent was created but a later step failed, a message names the part to set by hand.

## File format

```json
{
  "format": "dirigentenstab-agent-setup",
  "version": 1,
  "name": "Research",
  "prompt": "Work on research tasks.",
  "skills": [{"name": "Weekly report", "description": "Use for the weekly report.", "text": "1. Collect the data."}],
  "builtin_skills": ["workspace"],
  "tools": {
    "request_escalation": true,
    "owner_ssh_public_key": false,
    "mcp_servers": [{"name": "Tavily", "tools": ["tavily_search"]}]
  },
  "model": {"name": "example-model", "thinking": "high"},
  "vm_size": {"cpu": 2, "memory_mib": 4096, "disk_gib": 20}
}
```

Only `format`, `version` and `name` are required. `tools` of an MCP server is a list or `"all"`. A file may have at most 1 MiB and 50 skills. Unknown fields are refused rather than ignored, so nobody believes a setting was used when it was not. Control characters, text direction overrides and invisible tag characters are refused because they can hide text. A file with a newer version needs a newer Dirigentenstab.
