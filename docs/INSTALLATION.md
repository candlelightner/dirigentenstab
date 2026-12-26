# Installation

There are two ways. **If you already run CloudStack**, connect the app to it: one container, one CloudStack API key, and the rest in the browser. **If you have an empty server**, the [full installation](#full-installation-on-an-empty-server) also installs CloudStack and KVM on it.

## With your CloudStack

You need:

- CloudStack 4.23 or later, and the API key pair of a root administrator. Setup uses it to create the agents' domain and accounts with their own keys; the running app never gets it.
- A Linux host on x86-64 that reaches the CloudStack API, with git, [Docker Engine with the Compose plugin](https://docs.docker.com/engine/install/), Python 3.12 or later with `venv` (`sudo apt install git python3-venv` on Debian and Ubuntu), 1 GiB of available memory and 3 GiB of free disk space. A small VM is enough; it need not be the KVM host.

```sh
git clone https://github.com/candlelightner/dirigentenstab.git
cd dirigentenstab
git reset --keep "$(git describe --tags --abbrev=0)"    # the latest release
mkdir -m 700 secrets
nano secrets/cloudstack-key.json     # {"apikey": "...", "secretkey": "..."}
chmod 600 secrets/cloudstack-key.json
nano .env
```

The development on `main` can be ahead of the latest release, and the published image cannot open a database made by a newer checkout: setup refuses that combination. Stay on the branch `main`, as above, because `.venv/bin/dirigentenstab update` needs it.

These lines are enough for `.env`; [.env.example](../.env.example) lists all settings:

```sh
CLOUDSTACK_URL=https://cloud.example.org/client/api
CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE=./secrets/cloudstack-key.json
# Exactly the address you will open in the browser
PUBLIC_ORIGIN=https://localhost:3000
# The networks of your VMs, separated by commas: the app opens SSH connections only to these
SSH_NETWORKS=10.1.0.0/16
```

```sh
sudo ./setup.sh --install --existing
sudo docker compose up -d
```

Open `PUBLIC_ORIGIN` and sign in as a CloudStack administrator. A short guide on the first page leads from connecting a model to the first message.

The app listens on `127.0.0.1:3000`. If it runs on a remote server, run `ssh -L 3000:127.0.0.1:3000 <server>` on your computer, leave it open, and open `https://localhost:3000` there. To reach it from other devices without SSH, see [HTTPS](#https-cloudflare-tunnel-tailscale-and-consoles). For another port, set `BIND_PORT` and use the same port in `PUBLIC_ORIGIN`.

Setup creates a TLS certificate, the encryption key, the data volume, the Python environment `.venv` in the checkout for the [maintenance commands](RECOVERY.md), and the first agents in CloudStack. It installs no packages or services and does not change CloudStack's zones, storage, networks or hosts. It is safe to run again, and later runs do not need the key file: you can delete it once setup has succeeded. `sudo ./setup.sh --verify --existing` tests the API with that key, so it works only while the file is there; `.venv/bin/dirigentenstab doctor` checks the installation without it.

Register the Linux cloud-init templates that agents may use for managed VMs in CloudStack, and approve them in the app as a platform administrator.

**Several hubs on one CloudStack:** if another Dirigentenstab hub (for example production) already uses this CloudStack, set a unique `INSTANCE_NAME` in `.env` (a-z, 0-9, `-`, up to 20 characters) before the first `setup.sh --install`. It suffixes the fixed Main Agent and Global Admin domain/account names (`ds-global-admin-<name>`). Without it, a fresh install that finds those names already present stops with an error instead of taking over the other hub's accounts and keys. Existing single-hub installs leave it empty; changing it later creates new identities.

### What needs a helper on the KVM host

The app works without these. Each needs a small root service, and the app must run on the KVM host itself:

| Feature | Without it | Install |
| --- | --- | --- |
| Host health: memory, disk space and CloudStack's state, and refusing new VMs when the host's memory would run low | The health display says "unknown"; CloudStack alone decides about capacity | `sudo python3 scripts/install_platform_watchdog.py` ([details](RECOVERY.md#platform-watchdog)) |
| vGPU control: preparing NVIDIA vGPUs for agents | VMs have no vGPUs prepared by the app; everything else is the same. Giving a VM a [whole GPU](GPU_QUOTAS.md#whole-gpus-passthrough) needs no host helper | Save the API key file as `/var/lib/dirigentenstab/setup/cloudstack-admin.json` (mode 600), set `ENABLE_GPU_CONTROL=true`, run setup again ([details](GPU_PREPARATION.md)) |

The watchdog also repairs one known fault of the CloudStack agent and restarts it in some cases. Read its description before you install it on a host that you manage in another way.

## The checks before setup

Both ways begin with checks: `.env`, name resolution, the port, networks, Docker, memory, disk space and, with `--existing`, the CloudStack API and the key; for the full installation also the system and CPU virtualisation. Setup prints **every** problem it finds with what to do about it, and ends with exit code 1 without having changed anything. To run only the checks:

```sh
sudo ./setup.sh --preflight --existing   # with your CloudStack
sudo ./setup.sh --preflight              # full installation
```

## Full installation on an empty server

The native installer targets Ubuntu Server 24.04 LTS on x86-64 with working `/dev/kvm`, at least 8 GiB available RAM and 50 GiB free disk. Allocate more space for guest images. It installs a real KVM environment, never a simulator. Connect to an existing CloudStack instead when the host already has libvirt VMs or MySQL databases: the installer refuses to adopt, delete, or upgrade those resources.

```sh
git clone https://github.com/candlelightner/dirigentenstab.git
cd dirigentenstab
git reset --keep "$(git describe --tags --abbrev=0)"    # the latest release
cp .env.example .env
nano .env
sudo ./setup.sh --preflight
sudo ./setup.sh --install
sudo docker compose up -d
sudo ./setup.sh --verify
```

The application defaults to `127.0.0.1:3000`; on a remote server, reach it through `ssh -L 3000:127.0.0.1:3000 <server>`. If another application owns that port, change both `BIND_PORT` and `PUBLIC_ORIGIN`. Set a single HTTPS `PUBLIC_ORIGIN` that matches the browser URL exactly. The installer sets `IMAGE` in `.env` to the release matching the version in `pyproject.toml` (run `setup.sh` before the first `docker compose` command; for an image of your own, run `sudo docker build -t dirigentenstab:dev .` and set `IMAGE=dirigentenstab:dev` before setup). It creates a local certificate, separate encryption key and persistent application volume, installs the pinned Python environment, and bootstraps the first agent. No source-code edits are required.

This way also installs the [platform watchdog](RECOVERY.md#platform-watchdog), which reports host health, memory and disk space; the hub refuses new VMs when this host's memory would run low.

The native installation creates CloudStack's `admin` human identity and immediately replaces the installation password with a random password. Retrieve it using a local privileged editor on `/var/lib/dirigentenstab/setup/initial-admin.json`, then place it in your password manager. Dirigentenstab never stores this password in SQLite. Use the same identity in either web interface. CloudStack bootstrap API keys remain in a separate root-private installation file; they are not mounted in the application container.

## Versions and upstream support

CloudStack **4.23.0.0** is pinned in APT. It is the current 4.23 patch release verified for this implementation, released September 2026, and a **regular**, not LTS, release. Its support ends at the next regular or LTS release; plan the next supported upgrade rather than treating this pin as permanent. Consult the [release downloads](https://cloudstack.apache.org/downloads/), [4.23 compatibility matrix](https://docs.cloudstack.apache.org/en/4.23.0.0/releasenotes/compat.html), and [upgrade guide](https://docs.cloudstack.apache.org/en/4.23.0.0/upgrading/) before changing the pin.

Native dependencies are Java 17, MySQL 8.4 LTS from Oracle's signed repository, Ubuntu's libvirt/QEMU packages, and NFSv4. The tested MySQL package is 8.4.13 on Ubuntu 24.04. APT continues to supply MySQL 8.4 maintenance releases; review and test these updates. The CloudStack and Oracle keys use dedicated `signed-by` keyrings with fingerprint validation. Python runtime dependencies are pinned with hashes in `requirements.lock`.

CloudStack's 4.23 package intentionally bundles the compatible **4.22.0 system VM template**, which is automatically seeded through CloudStack's supported mechanism. Managed guest deployments use an immutable official Ubuntu 24.04 image from release **20261017**, with its SHA-256 passed to CloudStack. Updating guest images is a platform-administrator action and does not modify existing guest disks.

## What native setup changes

The installer inventories virtualization, routes, listening ports, PCI devices, memory and storage. It creates an isolated bridge `dscloud0`, a `dummyds0` carrier, private subnet `10.253.80.0/24`, and CloudStack's own link-local control bridge. It never attaches the host uplink to that bridge or replaces the default route. A collision with an existing subnet or link-local metadata route stops setup before native configuration.

CloudStack management listens on `10.253.80.1:8080`; MySQL stays on loopback. A dedicated dual-stack nftables input table restricts native management/storage ports to loopback and the private bridge, with only the application container `172.30.253.2` additionally allowed to reach port 8080. A separate scoped IPv4 NAT rule provides guest outbound connectivity. Existing firewall tables are not flushed. The application uses its own Docker bridge `172.30.253.0/24` and exposes only its configured local port.

Primary storage lives in `/var/lib/libvirt/images/dirigentenstab`, accessible to the non-root `libvirt-qemu` identity. Secondary storage is a dedicated directory `/var/lib/dirigentenstab/secondary`, exported with **root squashing** only to the host and system-VM management ranges `.16/28` and `.32/28`. Ordinary guest allocation `.100-.220` is excluded from this export ACL. AppArmor remains enabled; libvirt uses its local Unix socket. The installer does not enable unauthenticated libvirt TCP, public SSH forwarding, root SSH, or host filesystem shares for agents.

The Basic zone uses CloudStack security groups. Managed guest SSH needs ingress TCP 22 from the application's effective internal source, normally `10.253.80.1/32` after Docker NAT. Apply the rule to the managed account/security group, never `0.0.0.0/0`. No guest ports need publication on the physical host. Native setup also installs `dirigentenstab-guest-ssh.timer`: it maintains tagged application-to-guest TCP/22 exceptions and the isolated guest network's routed Internet path ahead of CloudStack bridge drops. Routed guest traffic retains each native VM's source-IP anti-spoof guard and live security-group egress chain; trusted system-VM traffic follows its native chain, and return traffic requires an established/related connection. Unknown guest ports remain blocked. It starts handling the Docker bridge when `docker compose up` creates it. On an existing native installation, apply this prerequisite with `sudo ./setup.sh --guest-ssh`; this narrow mode does not rerun CloudStack/storage setup or restart the application/native services. To undo it, disable `dirigentenstab-guest-ssh.timer` and then run `sudo python3 /usr/local/libexec/dirigentenstab-guest-ssh.py --remove`, which deletes only its own firewall rules; VMs may lose their way to the Internet.

CloudStack 4.23 performs an upstream whole-filesystem VMware VDDK library search during KVM initialization and capability discovery. Hosts with large archive trees may start slowly even when VMware migration is unused. Allow this search to finish before diagnosing KVM failure; it does not imply a need to install proprietary VMware libraries. Installer retries preserve the existing zone and credentials.

## Stopped VM capacity reservations

CloudStack 4.23 defaults `capacity.skipcounting.hours` to **3600 seconds**, despite its name. Stopped VMs retain CPU/RAM reservations during that interval. A deployment with frequent start/stop operations can therefore report `No destination found` while the host has free physical resources. Inspect actual allocated/reserved capacity and the unchanged admission thresholds first; wait for reservation expiry when appropriate.

A platform administrator may explicitly choose a shorter interval, such as 60 seconds, for an owned deployment. This is a **global CloudStack policy**, affecting the entire connected installation. The 4.23 capacity manager reads it at management-server configuration time, so applying or rolling back the change requires restarting only `cloudstack-management`. Record the previous value and obtain the deployment administrator's authorization before changing it through CloudStack Global Settings or its supported `updateConfiguration` API. Do not increase CPU/RAM overcommit ratios or disable capacity thresholds to work around stopped reservations. Neither the installer nor `--existing` changes this policy automatically.

The implementation is visible in Apache's [capacity manager](https://github.com/apache/cloudstack/blob/463f8d0294702a920e8020b62ae3b67f52ae1473/server/src/main/java/com/cloud/capacity/CapacityManagerImpl.java) and [configuration definition](https://github.com/apache/cloudstack/blob/463f8d0294702a920e8020b62ae3b67f52ae1473/server/src/main/java/com/cloud/configuration/Config.java). Recheck these semantics when upgrading CloudStack.

## HTTPS, Cloudflare Tunnel, Tailscale and consoles

For a persistent private route from your devices to the VMs through Tailscale, see [CONSOLE_ACCESS.md](CONSOLE_ACCESS.md). The optional
[Ubuntu XFCE template procedure](DESKTOP_TEMPLATE.md) is future work for new,
explicitly authorized builder VMs; it does not modify running guests. The
[dev VM template](DEV_TEMPLATE.md) preinstalls AI coding CLIs the same way.

The local application serves HTTPS and NiceGUI WebSockets on the same port. Accept the generated development certificate locally or replace the certificate/key secret with a certificate trusted by your clients. The setup-created certificate is valid for 365 days: running setup again within 30 days of expiry renews it with the same key and names (then `docker compose restart app`). Setup prints the expiry date and never replaces a certificate you supplied. `PUBLIC_ORIGIN` must match your actual HTTPS origin, including any non-default port. Secure cookies deliberately do not work over plain HTTP.

For Cloudflare Tunnel, configure a route only when you choose to publish it, targeting the local HTTPS application listener; configure origin certificate trust or an explicit origin TLS policy for that tunnel. Forward WebSocket upgrades and preserve the browser Host/Origin. For Tailscale Serve, target the local HTTPS listener and configure the corresponding tailnet HTTPS origin. Do not overwrite existing tunnel/Serve routes; the installer leaves Cloudflare Tunnel, Tailscale and SSH untouched.

The CloudStack interface and its API remain private. Access the management interface using an SSH local forward or an explicitly configured private HTTPS proxy. Consoles opened from the native CloudStack dashboard use a separate endpoint: the browser needs a route to the CPVM's private address and configured console ports, plus a console-proxy HTTPS certificate/domain it trusts. Dirigentenstab's embedded and popout consoles instead use its session-bound HTTPS/WSS proxy: the browser needs only the application route, while the backend needs private CPVM HTTP/WebSocket access (ports 80/8080 by default), provided by the project forwarding helper. Configure these private routes deliberately. Do not publish management APIs, console VNC ports, NFS, libvirt or guest SSH to the Internet.

Versioned images are published to GHCR when a version change in `pyproject.toml` reaches main, or through an explicit matching version tag. The release workflow creates its tag and release notes using the repository-scoped GitHub Actions token and refuses to repoint an existing version tag. Production deployment is started by you: `.venv/bin/dirigentenstab update` backs up, installs the release and goes back if it is not healthy; see [Updating](RECOVERY.md#updating), also for the first update from a release without this command. There is no push-triggered host deployment.

## Native CloudStack dashboard quicklink

Set optional `CLOUDSTACK_UI_URL` to the native dashboard URL reachable from the **browser**, for example a separately configured private Tailscale HTTPS endpoint ending in `/client`. Do not derive it from the internal `CLOUDSTACK_URL` API address. Blank disables the link. Human platform administrators can override or hide it through **Platform settings**; domain administrators and agents do not receive this setting. Both desktop header and mobile navigation expose the same external link, using ordinary CloudStack login in a separate tab. URLs containing embedded credentials, queries or fragments are rejected.

Creating the private reverse proxy is an operator action. For example, `tailscale serve --bg --https=3002 http://10.253.80.1:8080` adds a route for your tailnet only, with the browser URL `https://<host>.<tailnet>.ts.net:3002/client`; choose a port that has no route yet. Do not enable Funnel or bind CloudStack's management API publicly. A fresh installation leaves the URL blank until its operator supplies a suitable private endpoint.

vGPU control is optional; see [GPU_PREPARATION.md](GPU_PREPARATION.md). Whole GPUs need none; see [GPU_QUOTAS.md](GPU_QUOTAS.md#whole-gpus-passthrough). Set `ENABLE_GPU_CONTROL=true` before standard setup to install its dependencies and persistent private controller automatically. The standard installer requires no imported hierarchy/workspaces and does not automatically install NVIDIA drivers, partition GPUs or grant policies/change quotas. NVIDIA's licensed host manager and any private guest bundle remain operator-supplied prerequisites.

## Network configuration

Set the literal `CLOUDSTACK_BRIDGE`, `CLOUDSTACK_NETWORK`, `CLOUDSTACK_GATEWAY`,
`CLOUDSTACK_SYSTEM_START/END`, `CLOUDSTACK_GUEST_START/END`, `APP_NETWORK`,
`APP_ADDRESS` and `TAILSCALE_INTERFACE` values in `.env` before setup.
`.env.example` shows the defaults. The CloudStack API URL and
application `SSH_NETWORKS` can derive from these values using Compose/dotenv
interpolation. `SSH_SOURCE_CIDR` is retired: managed deployment no longer
creates a security group. Network isolation is an explicit CloudStack decision
by the user/agent; SSH authentication and guest ownership checks still apply.

Existing networks are not moved by changing `.env`. Installers snapshot validated
network values into `/etc/dirigentenstab-network.env` for the host timers; rerun
`sudo python3 scripts/native_setup.py --guest-ssh` and
`sudo python3 scripts/install_console_forwarding.py` to update forwarding.
See [Tailscale VM access](CONSOLE_ACCESS.md) for route and client checks.

## Uninstalling

From the checkout, as its owner:

```sh
.venv/bin/dirigentenstab uninstall
```

Without the virtual environment, use `python3 -m dirigentenstab.maintenance uninstall`. The command lists exactly what it will remove and starts only when you type `uninstall`:

- **Removed:** the app's container and Docker network, the platform watchdog, the GPU controller and the backup schedule, each with its systemd units, its program in `/usr/local/libexec` and its settings, and the schedule's marker file `.dirigentenstab-backup-folder` in the folder with the archives.
- **Kept:** the data volume, `secrets/`, `.env` and the backups. `uninstall --data` deletes these too (with `secrets/` also a CloudStack API key file saved there), after a second question for which you type `delete data`. It can also be run later. The archives of a scheduled backup and secrets stored outside `secrets/` always stay.
- **Kept, because VMs can depend on them:** `dirigentenstab-guest-ssh` (the way of the VMs to the Internet after a full installation) and `dirigentenstab-console` (access to the VMs through Tailscale). `uninstall --vm-network` removes them and their firewall rules.
- **Never touched:** CloudStack with its VMs, networks and the accounts made for the agents, `/var/lib/dirigentenstab/setup` with CloudStack's credentials, Docker, downloaded images, vGPU definitions, and the checkout.

It refuses while a GPU operation is unfinished. After an interruption or a failed installation, run it again: it removes whatever is left. To use the app again with the kept data, run setup again. After `--data`, a new installation on the same CloudStack finds the old agents' accounts: delete the domain `Agents` and the account `ds-global-admin` in CloudStack if you no longer need them, or set an `INSTANCE_NAME`.
