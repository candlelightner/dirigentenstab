# Backups

A server with Dirigentenstab and CloudStack has two kinds of data, and a full recovery needs both:

| What | Covered by |
| --- | --- |
| The app: conversations, agents, credentials, settings, master key, TLS files, transferred files | `.venv/bin/dirigentenstab schedule` |
| CloudStack's databases (`cloud`, `cloud_usage`) and settings (`/etc/cloudstack/management`, `/etc/cloudstack/agent`), if they are on this host | `.venv/bin/dirigentenstab schedule`, in the same archive |
| The disks of the VMs | CloudStack's own backups, into a second folder |
| Copies away from this server | an upload tool of your choice, for both folders |

Not covered by any of these: templates and ISO images in CloudStack's secondary storage. Add that folder to the upload if you cannot register them again. With a CloudStack on another machine, back up its databases and settings there.

The intended flow, each step after the previous one has had time to finish:

1. 01:00: `schedule` writes **one archive** into a folder, for example `/mnt/backup/dirigentenstab`.
2. 02:00: CloudStack writes the VM backups into a second folder, for example `/mnt/backup/vm`.
3. 05:00: the upload tool **encrypts** and uploads both folders.

Use a drive other than the one with the app and the VMs: then a failed drive does not take the backups with it, even before the upload.

## 1. The app and CloudStack's databases

Mount the drive first. The folder must belong to root, and nobody else may write to it:

```sh
sudo install -d -m 700 /mnt/backup/dirigentenstab
.venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab --keep 7
sudo systemctl start dirigentenstab-backup.service    # make the first backup now
.venv/bin/dirigentenstab schedule                     # time, folder, keep, last and next run
```

Run it from the checkout as its owner, like the other commands. Repeat it with another time, `--to` or `--keep` to change the schedule; what you leave out stays as it is. `schedule off` removes the schedule and leaves the archives.

A network share that maps root to another user is refused, because the folder would not belong to root: write to a local folder and let the upload tool copy the archives to the share.

**Time.** `01:00` means daily. For anything else, put a [systemd calendar expression](https://www.freedesktop.org/software/systemd/man/latest/systemd.time.html#Calendar%20Events) in quotes. `systemd-analyze calendar "..."` explains one. All times are the host's local time.

```sh
.venv/bin/dirigentenstab schedule "*-*-* 00/6:00:00" --keep 28   # every six hours, reaching back a week
.venv/bin/dirigentenstab schedule hourly --keep 48
```

A run can start up to a minute after its time. One that was missed while the server was off is made up after it starts. Runs never overlap: one that becomes due while the previous one is still working is left out. If an `update`, `backup` or `restore` is running, a run waits for up to an hour; after that it fails, which only `journalctl -u dirigentenstab-backup` shows, until the backup is overdue.

**Keep.** `--keep` is a number of archives, not days. Seven daily archives reach back a week, but seven archives every six hours less than two days. The command shows how far your choice reaches and how much space to plan: about `keep` times the size of one archive, plus one more archive and a second copy of the databases while a run is working.

> **Match the upload to the schedule.** An archive that `--keep` deletes before the next upload never leaves the server. With a run every six hours and one upload a day, keep clearly more than four archives, or upload more often.

**What a run does.** It checks the folder and the free space, writes the archive under a temporary name, reads it back completely, and only then gives it its final name. After that it deletes its own archives beyond `--keep`. If anything fails, no older archive is deleted. Backups you made with `backup` and those of `update` are never touched.

- Final name: `dirigentenstab-scheduled-<UTC time>.tar`, for example `dirigentenstab-scheduled-20260102T010000123456Z.tar`, mode 0600, owned by root.
- Temporary: everything whose name starts with `.dirigentenstab-`. **Exclude this in the upload tool**: `.dirigentenstab-*`. The small file `.dirigentenstab-backup-folder` must stay: it is how a run recognises the folder. If the drive is not mounted, the file is missing and the run stops instead of filling the system drive.
- Content: the same as `backup` ([details](RECOVERY.md#application-backup-and-restore)), plus `cloudstack/databases.sql` and `cloudstack/etc/`. Links are left out. The dump is made as root through MySQL's local socket; if your MySQL wants a password from root, put it into `/root/.my.cnf` (mode 0600).

**The archive contains the master key and CloudStack's keys: whoever has it can read every stored credential and conversation.** Never upload it unencrypted.

The run is a systemd service started by root. It executes a root-owned copy of the program in `/usr/local/libexec`, not the checkout; `.venv/bin/dirigentenstab update` keeps that copy current.

Tested on 2026-12-23 in a virtual machine with Ubuntu 24.04 (systemd 255) and without a local CloudStack: runs started by the timer and by hand, deleting beyond `--keep`, a drive that was not mounted (with and without an entry in `/etc/fstab`), a run that waited longer than the interval, and `schedule off`.

## 2. The disks of the VMs

CloudStack can do this itself with its **NAS** backup provider (KVM only). The steps below follow its documentation for the [NAS plugin](https://docs.cloudstack.apache.org/en/latest/adminguide/nas_plugin.html) and for [backup and recovery](https://docs.cloudstack.apache.org/en/4.22.0.0/adminguide/backup_and_recovery.html); read both before you start. Sign in to CloudStack as its root administrator. The API calls are written for [CloudMonkey](https://github.com/apache/cloudstack-cloudmonkey) (`cmk`).

You need an NFS, CIFS or CephFS share that every KVM host can mount, and the matching tools on the hosts (`nfs-common`, `cifs-utils` or `ceph-common`). The hosts write to it as root.

1. **Turn it on.** *Global Settings*: set `backup.framework.enabled` to `true` and `backup.framework.provider.plugin` to `nas`. Restart the management server; running VMs are not affected.

   ```sh
   cmk update configuration name=backup.framework.enabled value=true
   cmk update configuration name=backup.framework.provider.plugin value=nas
   sudo systemctl restart cloudstack-management
   ```

   Then check under *Infrastructure → Zones → your zone → Settings* that `backup.framework.enabled` is `true` there.
2. **Add the share.** *Infrastructure → Backup Repository → Add Backup Repository*: name, address (NFS: `<server>:/<path>`), type, mount options, zone.

   ```sh
   cmk add backuprepository name=vm-backups provider=nas type=nfs address=<server>:/<path> zoneid=<zone>
   ```
3. **Import an offering.** *Service Offerings → Backup Offerings → Import Backup Offering*: choose the zone and, as external ID, the repository; allow user-driven backups, otherwise VMs cannot have a schedule.

   ```sh
   cmk list backupproviderofferings zoneid=<zone>      # shows the external ID
   cmk import backupoffering name=vm-backups description="VM backups" zoneid=<zone> externalid=<external ID> allowuserdrivenbackups=true
   ```
4. **Optional: incremental backups.** Set `nas.backup.incremental.enabled` to `true` in the zone's settings. A full backup is then made every `nas.backup.full.every` backups. The setting is off by default. It exists in 4.23.0.0, but is not in the documentation of 4.22.

   ```sh
   cmk update configuration name=nas.backup.incremental.enabled value=true zoneid=<zone>
   ```
5. **Assign each VM** to the offering, on the VM's page.

   ```sh
   cmk assign virtualmachinetobackupoffering virtualmachineid=<vm> backupofferingid=<offering>
   ```
6. **Give each VM a schedule** with *Configure Backup Schedule*: interval, time zone, time and the maximum number of backups. `0` keeps all of them. For daily at 02:00 (the format is `MM:HH`):

   ```sh
   cmk create backupschedule virtualmachineid=<vm> intervaltype=DAILY schedule=00:02 timezone=<Area/City> maxbackups=7
   ```

A new VM is not backed up until you do steps 5 and 6 for it. Without incremental backups, every backup is a full copy of the disks, so plan the space for `maxbackups` copies of every VM.

Limits:

- Volumes cannot be attached to or detached from a VM while it has backups.
- A VM must be stopped to be restored.
- Without *quiesce* (which needs the QEMU guest agent in the VM), a backup is like the disk after a power cut. Databases inside VMs deserve their own dumps.
- **Use a share on another machine.** An NFS share that a server mounts from itself can hang when memory runs low ([what that looks like](RECOVERY.md#template-or-snapshot-copy-hangs-on-secondary-storage)). If you do it anyway, export it only to the host's own address, and with the `mp` option, so that nothing is exported while the drive is not mounted:

  ```
  # /etc/exports, where /mnt/backup is the mount point of the drive
  /mnt/backup/vm <host address>(rw,sync,no_subtree_check,no_root_squash,mp=/mnt/backup)
  ```

What was tested, on 2026-12-22 and 2026-12-23 with CloudStack 4.23.0.0 on one KVM host with local qcow2 storage, and an NFS share on a separate drive that the host exports to its own address with the options above:

| Step | Tested |
| --- | --- |
| Steps 1 to 6 through the API, with one VM and a daily schedule | yes; the API was back about 70 seconds after the restart, and running VMs were not affected |
| A first full backup of a running VM with a vGPU and two disks | yes: 107 GB in 19 minutes, the VM kept running, status `BackedUp`, and `qemu-img check` found no errors in either file |
| Incremental backups of a running Ubuntu 24.04 VM with one 30 GB disk, about 14 GB of it used | yes: the first, full backup had 14.7 GB and took 86 seconds; the next one, after a change of 50 MB, was incremental, with 58 MB in 11 seconds |
| An incremental backup by the daily schedule, of the VM with a vGPU and two disks | yes: 647 MB in the night after the full backup; this VM was not restored |
| Restoring the Ubuntu VM from its incremental backup: stop it, `restoreBackup`, start it | yes, in 86 seconds: the VM booted and had exactly the files of that moment, with equal checksums and nothing written later |
| Restoring the same VM afterwards from the older, full backup | yes, in 232 seconds, with the same result for the state of that backup |
| Restoring to a new VM, restoring a single volume, restoring a VM with a GPU | **no** |
| CIFS and CephFS | **no** |

**By chat.** The Global Admin agent has its own CloudStack root administrator account, so it can do the CloudStack part for you: settings, repository, offering, assigning VMs and schedules. For example:

> Assign all running VMs that have no backup offering yet to the offering "vm-backups", and give each a daily backup at 02:00 Europe/Berlin that keeps 7 backups. Then list each VM with its schedule.

It makes such calls directly, without a request for your approval, so say exactly what you want. It cannot do the steps on the host: preparing the folder, exporting the share, restarting the management server and setting up the upload tool. Its access to these calls was checked in the code; doing it by chat was **not tested**.

## 3. The upload: a complete example

Any tool that encrypts and can leave out `.dirigentenstab-*` will do: restic, rclone with its crypt remote, Borg, the backup program of a NAS and so on, to any provider. It must run as root to read the archives. This example uses Duplicati; **Duplicati with Google Drive has been shown to work with this flow.**

`compose.yaml` in a folder of its own, for example `/opt/duplicati`. Change the time zone and the two source paths:

```yaml
services:
  duplicati:
    image: duplicati/duplicati:latest
    container_name: duplicati
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
      DUPLICATI__DISABLE_DB_ENCRYPTION: "false"
      SETTINGS_ENCRYPTION_KEY: ${SETTINGS_ENCRYPTION_KEY:?}
      DUPLICATI__WEBSERVICE_PASSWORD: ${WEBSERVICE_PASSWORD:?}
    ports:
      - "127.0.0.1:8200:8200"
    volumes:
      - ./data:/data
      - /mnt/backup/dirigentenstab:/source/dirigentenstab:ro
      - /mnt/backup/vm:/source/vm:ro
```

```sh
cd /opt/duplicati
(umask 077; for name in SETTINGS_ENCRYPTION_KEY WEBSERVICE_PASSWORD; do echo "$name=$(openssl rand -hex 24)"; done > .env)
docker compose up -d
```

Open `http://127.0.0.1:8200` (from another machine through `ssh -L 8200:127.0.0.1:8200 <server>`), sign in with the password from `.env`, and add a backup:

| Step | Setting |
| --- | --- |
| General | a name, encryption *AES-256*, and a long passphrase |
| Destination | for example *Google Drive*: a folder of its own, then the *AuthID* link to sign in |
| Source data | `/source/dirigentenstab/` and `/source/vm/` |
| Filters | exclude `*/.dirigentenstab-*` |
| Schedule | daily at 05:00, after the VM backups; or as often as the archives are made |
| Options | *Custom backup retention* `1W:1D,4W:1W,12M:1M`: one a day for a week, one a week for four weeks, one a month for a year |

**Keep the passphrase outside this server**, for example in a password manager. Without it nobody can read the backup, and a copy that exists only on the lost server is lost too. The same goes for the access to the cloud account.

The same job as one command, for example to try it out. It asks for the passphrase; an unattended job can read it from the environment variable `PASSPHRASE` instead. Never write it into the command line.

```sh
docker compose exec duplicati duplicati-cli backup "googledrive://<folder>?authid=<AuthID>" \
  /source/dirigentenstab/ /source/vm/ "--exclude=*/.dirigentenstab-*" --retention-policy=1W:1D,4W:1W,12M:1M
```

The options are described in Duplicati's documentation: [command line](https://docs.duplicati.com/duplicati-programs/command-line-interface-cli), [filters](https://docs.duplicati.com/security-and-secrets/filters-in-duplicati), [retention](https://docs.duplicati.com/configuration-and-management/retention-settings), [Docker](https://docs.duplicati.com/platform-specific-guides/using-duplicati-from-docker), [Google Drive](https://docs.duplicati.com/backup-destinations/file-synchronization-providers/googledrive-destination).

Two pitfalls:

- **A port bound to a VPN address.** If you replace `127.0.0.1` with the address of a VPN interface, that address may not exist yet when Docker starts at boot. The container then fails to start and may stay down, without anyone noticing. Keep `127.0.0.1`, or check `docker ps` after a restart of the server.
- **A drive mounted later.** If the backup drive is mounted after the container started, the container still sees the empty folder below it. Mount the drive through `/etc/fstab` and restart the container after mounting it by hand.

## 4. Checking that it works

- `.venv/bin/dirigentenstab schedule` shows the last good backup, its path, and why the last run failed. `journalctl -u dirigentenstab-backup` has the history.
- When two runs in a row have brought no good backup, the [platform watchdog](RECOVERY.md#platform-watchdog) reports it, and platform administrators see it in the app's banner. The limit follows your schedule: about two days for a daily one, two weeks for a weekly one, never less than six hours. `.venv/bin/dirigentenstab doctor` reports it too, and already a single failed run. On a host without the watchdog only `doctor` does.
- CloudStack shows the state of the VM backups on each VM's *Backups* tab (`cmk list backups`). Dirigentenstab does not watch them, nor the upload tool: turn on that tool's own notification.

**Test a restore**, at least once now and then a few times a year. A backup that was never restored is only a hope.

1. Download one archive with the upload tool into an empty folder, using the passphrase from your password manager rather than the one stored on the server. With Duplicati: *Restore*, one file, *Pick location*.
2. Compare it with the original, if that still exists: `sudo sha256sum FILE`.
3. List it: `sudo tar -tvf FILE` must show `dirigentenstab.db`, `env`, `master_key` and, with a local CloudStack, `cloudstack/databases.sql`.
4. For the app, run `restore` on a test machine **without any network**, as described below, not on the server in use: it replaces the current state.
5. For a VM, create a new VM from its backup in CloudStack (*Backups → Create Instance from Backup*), look into it and delete it. This way was **not tested**; restoring a stopped VM in place was ([section 2](#2-the-disks-of-the-vms)), but that replaces its current disks.

> **A restored copy of the app is a second, working hub.** It has the real keys and starts at once: it would act on the real CloudStack, continue unfinished conversations, open SSH connections to the VMs and send push messages. The test machine must have no way to reach the real CloudStack, the VMs or the internet.

One way is a new virtual machine whose network you disconnect before `restore`:

1. While it is still online, install Docker, git and `python3-cryptography`, clone the repository, and get the release that you use and its image. Copy the archive into the machine.

   ```sh
   git reset --keep v<release>
   sudo docker pull ghcr.io/candlelightner/dirigentenstab:<release>
   ```
2. Disconnect all its network adapters in the hypervisor and go on in its console. `ip -brief address` must show an address only for `lo` and for Docker's own interfaces.
3. In the checkout, restore the archive and ask the app itself:

   ```sh
   python3 -m dirigentenstab.maintenance restore FILE
   curl -k https://127.0.0.1:3000/healthz     # with your BIND_PORT; {"status":"ok"}
   ```

   `restore` checks the app through `PUBLIC_ORIGIN`. If that address does not lead to this machine, it ends with "not healthy" although the app works; then only the second command counts. If the `.env` in the backup turns on GPU control, the app does not start on a machine without the GPU helper.
4. Signing in is not possible, because it needs CloudStack. Afterwards delete the machine with its disk and never connect it again: the app also starts after a reboot, and the disk has the master key.

These steps have **not** been run exactly like this. The table in [section 5](#5-restoring-to-an-empty-server) says what was tested.

## 5. Restoring to an empty server

In this order: CloudStack's databases and settings, the VM disks, the app. Use the same releases of CloudStack and Dirigentenstab as before, the same host name, and the same network addresses.

What was tested, with release 0.1.45:

| Step | Tested |
| --- | --- |
| Unpacking the archive, importing `databases.sql` into an empty MySQL 8.4 | yes, with CloudStack's own table definitions but not with a CloudStack running on it |
| Decrypting the database password and setting it in MySQL | yes, with test values |
| `restore` of the app from an archive with a CloudStack part | yes |
| `restore` of the app from an archive that the timer had written, without a CloudStack part, on the same host | yes, in a virtual machine: a conversation written after the backup was gone, the older one was there, and the app was healthy after 12 seconds |
| `restore` of the app in a separate, clean virtual machine, with the documented steps | yes |
| Unpacking a production archive of 4.8 GB on 2026-12-23, with the release's own restore code but not with the `restore` command | yes: all 4683 encrypted values opened with the key from the archive, and all conversations loaded |
| Starting the app from that production archive, in a container without a network (`--network none`) | yes: `/healthz` and `/login` answered after about 35 seconds in total |
| The CloudStack dump in that production archive | only that it is complete and has the same tables as the live databases; it was **not** loaded |
| Uploading that production archive with Duplicati to Google Drive | yes, without errors |
| The `restore` command with a production archive on a machine without a network | **no** |
| Starting CloudStack with the imported databases and settings on a new server | **no** |
| Restoring VM disks on a new server | **no** |

Practise the untested steps on spare hardware before you rely on them, cut off from the real systems as in [section 4](#4-checking-that-it-works).

**a) Get the archive.** Install Docker and the upload tool on the new server, or use another computer, and download the newest archive and the folder with the VM backups.

**b) Install the same releases.** Clone the repository, check out the old release, and use the `.env` from the archive, so that the network stays the same. Then install as in [INSTALLATION.md](INSTALLATION.md). This creates a new, empty CloudStack, which the next step fills with the old state.

```sh
git reset --keep v<release>
(umask 077; sudo tar -xOf FILE env > .env)
sudo ./setup.sh --install
```

**c) CloudStack's databases and settings.** Only on this new server: it deletes the databases that setup has just created.

```sh
sudo systemctl stop cloudstack-management cloudstack-agent
sudo systemctl stop cloudstack-usage                       # if installed
sudo install -d -m 700 /root/cloudstack-restore
sudo tar -xf FILE -C /root/cloudstack-restore cloudstack
sudo mysql -e 'DROP DATABASE cloud; DROP DATABASE IF EXISTS cloud_usage'
sudo sh -c 'mysql < /root/cloudstack-restore/cloudstack/databases.sql'
sudo cp -a /root/cloudstack-restore/cloudstack/etc/management/. /etc/cloudstack/management/
sudo cp -a /root/cloudstack-restore/cloudstack/etc/agent/. /etc/cloudstack/agent/
sudo chown root:cloud /etc/cloudstack/management/db.properties /etc/cloudstack/management/key
```

The MySQL accounts are not in the archive, and the restored `db.properties` has the old password of the account `cloud`, encrypted with the restored `key`. Give the new account that password. In a root shell (`sudo -i`):

```sh
cd /etc/cloudstack/management
password=$(java -classpath /usr/share/cloudstack-common/lib/cloudstack-utils.jar com.cloud.utils.crypt.EncryptionCLI \
  -d -p "$(cat key)" -i "$(sed -n 's/^db.cloud.password=ENC(\(.*\))$/\1/p' db.properties)")
mysql <<< "ALTER USER 'cloud'@'localhost' IDENTIFIED BY '$password'"
unset password
systemctl start cloudstack-management cloudstack-agent
```

If there is also an account `'cloud'@'%'`, change it in the same way. Sign in to CloudStack with your old password and wait until the host is *Up*. Afterwards delete `/root/cloudstack-restore`.

**d) The VM disks.** CloudStack now knows all VMs, but their disks are missing. Make the VM backups available under the same address as before (*Infrastructure → Backup Repository*). Delete the system VMs under *Infrastructure → System VMs*, so that CloudStack creates new ones, and register missing templates again. Then restore each VM while it is stopped (`cmk restore backup id=<backup>`), or create a new VM from its backup. VMs without a backup are lost.

**e) The app**, from the checkout, as its owner:

```sh
.venv/bin/dirigentenstab restore FILE
.venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab   # the schedule is not in the archive
```

`restore` accepts scheduled archives from release 0.1.45 on, and takes only the app's part from them.

**Not in the archive: the administrator logins** that setup keeps in `/var/lib/dirigentenstab/setup`. You do not need the old files:

- `initial-admin.json` has the first password of CloudStack's `admin`. The accounts themselves are in CloudStack's database, so your current password works. If nobody knows it, another root administrator can set a new one in CloudStack under *Accounts → admin → Users*.
- `cloudstack-admin.json` has an API key of `admin`, used by `setup.sh --verify` and the GPU controller. After step c, the file that setup wrote on the new server no longer matches the restored database. Create a new key for `admin` in CloudStack (*Accounts → admin → Users → Generate keys*) and put it into the fields `apikey` and `secretkey` of the file, with that user's ID as `user_id` (mode 0600, root). `zone.json` beside it describes the zone that setup made before the import, so `setup.sh --verify` can fail.
- `database-secrets.json` has the MySQL password and keys of the first installation. CloudStack itself reads `/etc/cloudstack/management`, which is in the archive.

The state of the GPU controller is separate as well; see [GPU control](RECOVERY.md#private-templates-and-optional-gpu-preparation).
