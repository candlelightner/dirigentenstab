<p align="center"><img src="dirigentenstab/static/signet.svg" width="96" alt="Dirigentenstab signet"></p>

# Dirigentenstab

**Give every AI agent its own corner of your private cloud. CloudStack enforces what it may touch.**

Dirigentenstab is a self-hosted web app. You give AI agents work in plain language, and they do it on real virtual machines: they create VMs, run commands in them, and report back. Each agent has its own [Apache CloudStack](https://cloudstack.apache.org) domain, account and API key. So CloudStack's roles and limits decide what an agent can do, not a prompt. Open source under the [MIT license](LICENSE).

<p align="center">
  <a href="docs/screenshots/workspace.png"><img src="docs/screenshots/workspace.png" width="100%" alt="The workspace. Left: a tree of seven agents, for example Online Shop and Data Science. Right: the Online Shop agent has repaired a slow order search and now asks for one more virtual machine, because its CloudStack limit is reached."></a>
</p>

## What it does

- **Agents in a tree.** Each agent works in its own CloudStack domain and can manage the domains below it. Model providers and external tools that a parent does not have are not available below it either.
- **Work that continues.** Conversations run in the background, also when you close the browser. After a restart of the app, they continue from the saved progress.
- **Approvals, also on the phone.** An agent that lacks a permission asks for one exact action, for example a CloudStack command. You approve or dismiss it. Push notifications can tell you about it when the app is closed.
- **Lasting terminals.** Each agent can have its own terminal with Claude Code, Codex or opencode. It keeps running when you close the tab, and you can continue on another device.
- **Access to the VMs.** Open the console of a VM in the browser, or a terminal and the files of the VMs that the app set up for your agents.
- **The model you choose.** Use Claude through its own API with prompt caching, OpenAI, OpenRouter, or a local model with Ollama or llama.cpp.
- **GPUs.** Give a VM a whole GPU, or a slice of an NVIDIA vGPU card. An overview shows which slices are in use and which are free. Slices need a [small helper on the KVM host](docs/GPU_PREPARATION.md); whole GPUs do not.
- **Tools in both directions.** Agents can use remote MCP servers, and coding tools such as Claude Code can use an agent's tools through MCP.
- **Agent setups to share.** Save the prompt, skills and tool choices of an agent as a file, without keys, and [import it](docs/AGENT_SETUPS.md) somewhere else.
- **Scheduled backups and safe updates.** [One command](docs/BACKUP.md) sets up regular backups of the app and of CloudStack's databases on the same host. An update that does not start correctly goes back to the old version by itself.

## A closer look

Select an image to enlarge it.

<table>
  <tr>
    <td align="center"><a href="docs/screenshots/vms.png"><img src="docs/screenshots/vms.png" width="320" alt="The VMs and Workspaces view: virtual machines below the agents they belong to, and the files of the VM shop-web-1 with download and upload."></a><br>VMs and workspaces</td>
    <td align="center"><a href="docs/screenshots/terminal.png"><img src="docs/screenshots/terminal.png" width="320" alt="The terminal of the Shop Testing agent: a coding session writes a failing test, repairs the code, runs all tests and commits the change."></a><br>The terminal of an agent</td>
    <td align="center" rowspan="2"><a href="docs/screenshots/mobile.png"><img src="docs/screenshots/mobile.png" width="190" alt="A conversation on a phone: the Office Services agent confirms last night's backup and restores a file."></a><br>On the phone</td>
  </tr>
  <tr>
    <td align="center"><a href="docs/screenshots/approval.png"><img src="docs/screenshots/approval.png" width="320" alt="A request that waits for a decision: the Online Shop agent wants five virtual machines instead of four. It shows the goal, the reason, the exact CloudStack command, and the buttons Approve and Dismiss."></a><br>An approval</td>
    <td align="center"><a href="docs/screenshots/gpus.png"><img src="docs/screenshots/gpus.png" width="320" alt="The GPU overview in Resources: two GPUs with two slices each. Three slices are in use by named VMs, one is free."></a><br>GPUs in use and free</td>
  </tr>
</table>

## Quick start

**You already have CloudStack 4.23 or later.** You need a Linux host with git, [Docker Engine with the Compose plugin](https://docs.docker.com/engine/install/) and Python 3.12 or later with `venv`, and the API key of a root administrator:

```sh
git clone https://github.com/candlelightner/dirigentenstab.git
cd dirigentenstab
git reset --keep "$(git describe --tags --abbrev=0)"    # the latest release
# create .env (four lines) and the key file, see docs/INSTALLATION.md
sudo ./setup.sh --install --existing
sudo docker compose up -d
```

Then open `https://localhost:3000` and sign in with your CloudStack administrator account. If the host is a remote server, first run `ssh -L 3000:127.0.0.1:3000 <server>` on your computer and leave it open. A short guide leads from the first model to the first VM. The [installation guide](docs/INSTALLATION.md#with-your-cloudstack) explains every step.

**You have an empty server.** The [full installation](docs/INSTALLATION.md#full-installation-on-an-empty-server) also sets up CloudStack and KVM on Ubuntu Server 24.04.

Setup first checks the system and lists all problems at once. It changes nothing until they are solved.

## Who it is for

It is for one person who runs a private cloud, at home, in a lab or in a small company, and wants agents to do real work there without giving them everything.

- It does not replace CloudStack. You still manage networks, storage and hosts there.
- It is not a chat platform for a team. It is built for one owner, who signs in with a CloudStack administrator account.
- Agents do not give work to each other. Only you do.
- It contains no AI model. You connect a provider or your own server.
- Inside its own domain, an agent can change and delete things. Set limits in CloudStack and keep backups. Read [Security](docs/SECURITY.md) before you use it with valuable data.

## Documentation

- **Start:** [Installation](docs/INSTALLATION.md) · [User guide](docs/USER_GUIDE.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)
- **Agents:** [Skills](docs/SKILLS.md) · [Sharing agent setups](docs/AGENT_SETUPS.md) · [Local models](docs/LOCAL_INFERENCE.md)
- **VMs and GPUs:** [Console and network access](docs/CONSOLE_ACCESS.md) · [Development template](docs/DEV_TEMPLATE.md) · [Desktop template](docs/DESKTOP_TEMPLATE.md) · [vGPU preparation](docs/GPU_PREPARATION.md) · [GPU quotas and whole GPUs](docs/GPU_QUOTAS.md)
- **Operation:** [Backups](docs/BACKUP.md) · [Updates and recovery](docs/RECOVERY.md) · [Security](docs/SECURITY.md) · [Health and metrics](docs/ARCHITECTURE.md#health-and-metrics)
- **Development:** [Contributing](CONTRIBUTING.md) · [Architecture](docs/ARCHITECTURE.md) · [Testing](docs/TESTING.md) · [Specification](spec.md) · [Third-party notices](docs/THIRD_PARTY.md)
- **Moving from Agentor:** [Workspaces](docs/MIGRATION.md) · [Conversations](docs/HISTORY_MIGRATION.md)
