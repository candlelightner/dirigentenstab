#!/usr/bin/env python3
"""Set the app up for an existing CloudStack (--existing), or install CloudStack on this server first (--install).

All checks run before anything on the host is changed. Does not change the host uplink or SSH.
"""
import argparse
import errno
import ipaddress
import json
import os
import pwd
import platform
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if sys.version_info < (3, 12):
    sys.exit(f'ERROR: Setup needs Python 3.12 or newer; python3 is {platform.python_version()} here. Use a system that '
             'has it, for example Ubuntu 24.04 or Debian 13. Nothing was changed.')
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True  # root must not leave files in the checkout
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'  # nor must the Python programs that setup starts
# Standard library only, like everything used before the virtual environment exists.
from dirigentenstab import maintenance  # noqa: E402
from dirigentenstab.settings import Settings, dashboard_endpoint, endpoint  # noqa: E402
from dirigentenstab.signing import sign  # noqa: E402
from network_config import DEFAULTS, load_network  # noqa: E402

try:
    NETWORK_CONFIG, NETWORK_PROBLEMS = load_network(ROOT / '.env'), []
except ValueError as exc:  # reported with all other problems; install_network_config() refuses these values
    NETWORK_CONFIG, NETWORK_PROBLEMS = DEFAULTS, str(exc).splitlines()
STATE = Path('/var/lib/dirigentenstab/setup')
VERSION = '4.23.0.0'
BRIDGE = NETWORK_CONFIG['CLOUDSTACK_BRIDGE']
NETWORK = ipaddress.ip_network(NETWORK_CONFIG['CLOUDSTACK_NETWORK'])
ADDRESS = NETWORK_CONFIG['CLOUDSTACK_GATEWAY']
CREDENTIALS = STATE / 'cloudstack-admin.json'  # written by zone_setup.py
NATIVE_UNITS = ['cloudstack-management.service', 'cloudstack-agent.service', 'mysql.service', 'nfs-server.service',
                'rpcbind.service', 'rpcbind.socket']
# What the agents' domain and accounts are made with. The key-pair APIs are new in CloudStack 4.23.
NEEDED_APIS = {'createDomain', 'createAccount', 'registerUserKeys', 'listUserKeys', 'deleteUserKeys'}


def run(*args, input=None, check=True, quiet=False, owner=None):
    """`owner` is the status of a file: the command then runs as the user it belongs to, not as root."""
    drop = {'user': owner.st_uid, 'group': owner.st_gid, 'extra_groups': [], 'umask': 0o022} if owner else {}
    result = subprocess.run(args, input=input, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=1800, **drop,
                            env={**os.environ, 'DEBIAN_FRONTEND': 'noninteractive',
                                 'NEEDRESTART_MODE': 'l'})
    if STATE.exists():
        with (STATE / 'commands.log').open('a') as log:
            log.write(result.stdout)
    if result.returncode and check:
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode}); see root-private {STATE}/commands.log')
    if not quiet:
        return result.stdout
    return ''


def save(path, text, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text() == text:
        return
    backup = STATE / 'originals' / str(path).lstrip('/')
    if path.exists() and not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup)
    temp = path.with_name(path.name + '.dirigentenstab-tmp')
    temp.write_text(text)
    previous = path.stat() if path.exists() else None
    temp.chmod(mode if mode is not None else (previous.st_mode & 0o777 if previous else 0o644))
    if previous:
        os.chown(temp, previous.st_uid, previous.st_gid)
    temp.replace(path)
    with (STATE / 'changed-files').open('a') as log:
        log.write(str(path) + '\n')


def download(url, destination, fingerprint=None):
    destination = Path(destination)
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    destination.chmod(0o644)
    if fingerprint:
        info = run('gpg', '--show-keys', '--with-colons', str(destination))
        if f'fpr:::::::::{fingerprint}:' not in info:
            destination.unlink()
            raise RuntimeError(f'Signing-key fingerprint mismatch for {url}')


def properties(path, values):
    path = Path(path)
    old = path.read_text() if path.exists() else ''
    for key, value in values.items():
        line = f'{key}={value}'
        pattern = rf'(?m)^\s*#?\s*{re.escape(key)}\s*=.*$'
        old = re.sub(pattern, line, old) if re.search(pattern, old) else old + '\n' + line + '\n'
    save(path, old)


def look(*args):
    """Output of a command that only reads, or None if it is missing or fails. Not logged, unlike run()."""
    return maintenance.run(*args, check=False)


def route_problems(routes, existing=False):
    app = ipaddress.ip_network(NETWORK_CONFIG['APP_NETWORK'])
    for route in routes:
        if route.get('dst') == 'default':
            continue
        subnet, device = ipaddress.ip_network(route['dst'], strict=False), route.get('dev') or ''
        if subnet.overlaps(app) and not device.startswith('br-'):  # br-: Docker's own bridge of an earlier start
            yield (f'APP_NETWORK {app} conflicts with the route {route["dst"]} ({device}). Set APP_NETWORK and '
                   'APP_ADDRESS in .env to a free private network.')
        if existing or device == BRIDGE:
            continue
        if subnet.overlaps(NETWORK):
            yield (f'Private network {NETWORK} conflicts with route {route["dst"]}. Set the CLOUDSTACK_* addresses in '
                   '.env to a free private network.')
        if device != 'cloud0' and subnet.overlaps(ipaddress.ip_network('169.254.0.0/16')):
            yield 'Existing link-local route conflicts with the CloudStack control network; prepare a separate KVM host.'


def complaint(rule, *args, **values):
    """What one of the app's own rules for settings objects to, or None."""
    try:
        rule(*args, **values)
    except ValueError as exc:
        return str(exc)


def setting_problems(env, existing):
    yield from (f'{problem}. Correct it in .env.' for problem in NETWORK_PROBLEMS)
    origin = env.get('PUBLIC_ORIGIN', '')
    if wrong := complaint(endpoint, origin) or complaint(lambda: urllib.parse.urlsplit(origin).port):
        yield f'PUBLIC_ORIGIN must be the address you open in the browser, such as https://localhost:3000. {wrong}.'
    else:
        address = urllib.parse.urlsplit(origin)
        host = f'[{address.hostname}]' if ':' in address.hostname else address.hostname
        exact = f'https://{host}' + (f':{address.port}' if address.port not in (None, 443) else '')
        if address.scheme != 'https':
            yield (f'PUBLIC_ORIGIN must start with https://, because sign-in cookies need it: {exact}. Setup makes a '
                   'certificate by itself.')
        elif origin.rstrip('/') != exact:
            yield f'PUBLIC_ORIGIN must be written exactly as browsers send it, without a path: {exact}'
        yield from name_problems('PUBLIC_ORIGIN', address.hostname)
    url = env.get('CLOUDSTACK_URL', '')
    if wrong := complaint(endpoint, url):
        yield f'CLOUDSTACK_URL must be the API address, such as http://192.0.2.10:8080/client/api. {wrong}.'
    if (interface := env.get('CLOUDSTACK_UI_URL')) and (wrong := complaint(dashboard_endpoint, interface)):
        yield f'CLOUDSTACK_UI_URL: {wrong}. Correct it or leave it empty.'
    if wrong := complaint(Settings, url, origin, instance_name=env.get('INSTANCE_NAME', '')):
        yield f'{wrong}.'
    if wrong := complaint(lambda: Settings(url, origin, session_seconds=int(env.get('SESSION_SECONDS') or 3600))):
        yield f'SESSION_SECONDS must be a positive whole number. {wrong}.'
    for network in filter(None, (value.strip() for value in env.get('SSH_NETWORKS', '').split(','))):
        if wrong := complaint(ipaddress.ip_network, network):
            yield f'SSH_NETWORKS must list networks such as 10.1.0.0/16, separated by commas. {wrong}.'


def name_problems(key, name):
    try:
        socket.getaddrinfo(name, None)
    except OSError:
        yield (f'{key}: this host cannot resolve the name {name}. Correct the name, or add it to your DNS or to '
               '/etc/hosts.')


def port_problems(env, existing):
    address, port = env.get('BIND_ADDRESS') or '127.0.0.1', env.get('BIND_PORT') or '3000'
    if not re.fullmatch(r'[0-9]{1,5}', port) or not 0 < int(port) < 65536:
        yield f'BIND_PORT must be a port number from 1 to 65535, not {port!r}.'
        return
    try:
        with socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET) as listener:
            # Without this, connections that were just closed count as a busy port.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((address, int(port)))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            yield f'BIND_ADDRESS {address} is not usable on this host: {exc.strerror}.'
        elif f':{port}->8088/tcp' not in (look('docker', 'ps', *maintenance.APP_CONTAINER, '--format', '{{.Ports}}') or ''):
            yield (f'Port {port} on {address} is used by another program (`sudo ss -ltnp` shows it). Set a free '
                   'BIND_PORT in .env, and the same port in PUBLIC_ORIGIN.')


def docker_problems(env, existing):
    if not shutil.which('docker'):
        if existing:
            yield ('Docker is not installed. Install Docker Engine with its Compose plugin: '
                   'https://docs.docker.com/engine/install/')
        elif shutil.which('containerd'):
            yield ('Existing containerd detected. Install a compatible Docker Engine/Compose without replacing that '
                   'service, then retry.')
        return
    if look('docker', 'version', '--format', '{{.Server.Version}}') is None:
        yield 'Docker does not answer. Start it: sudo systemctl start docker'
    if look('docker', 'compose', 'version') is None:
        yield ('Docker has no Compose plugin. Install docker-compose-plugin from Docker, or docker-compose-v2 from '
               'Ubuntu.')


def app_database():
    """The database of an earlier installation, or None."""
    data = maintenance.volume() if shutil.which('docker') else None
    path = Path(data or '/nonexistent', maintenance.DATABASE)
    return path if path.exists() else None


def data_problems(env, existing):
    """An earlier installation's data must still have its keys: setup never replaces them."""
    paths = {name: ROOT / (env.get(key) or default) for name, (key, default) in maintenance.SECRETS.items()}
    if app_database() and not paths['master_key'].exists():
        yield (f'The volume {maintenance.VOLUME} holds a database, but its master key {paths["master_key"]} is missing. '
               'Restore the key or a backup.')
    present = [paths[name] for name in ('tls.crt', 'tls.key') if paths[name].exists()]
    if len(present) == 1:
        yield f'Only {present[0]} exists of the TLS certificate and its key. Restore the other file, or move this one away.'


def release_problems(env, existing):
    """Setup makes the database with this checkout's migrations; an older published image refuses to open it."""
    if (image := env.get('IMAGE')) and not maintenance.released(image):
        return
    release = f'v{maintenance.checkout_version()}'
    # Reads Git's objects only. None in a copy without them, or while this release has no tag yet.
    known = look('git', 'ls-tree', '--name-only', release, 'dirigentenstab/migrations/')
    here = {path.name for path in (ROOT / 'dirigentenstab/migrations').glob('*.sql')}
    if known and here - {Path(line).name for line in known.splitlines()}:
        yield (f'This checkout is newer than release {release}, whose image could not open the database that setup would '
               f'make. Go to the release: git reset --keep {release}. Or build the image from this checkout and name it in '
               'IMAGE: sudo docker build -t dirigentenstab:dev .')


def needs_credentials():
    """Whether the agents' accounts in CloudStack are still to be made; later runs do without the administrator's key."""
    if not (path := app_database()):
        return True
    with maintenance.open_read_only(path) as conn:
        try:
            # limits.GLOBAL_ADMIN_AGENT, whose module needs installed packages: the last account setup makes
            return not conn.execute("SELECT 1 FROM agents WHERE id='00000000000000000000000000000002'").fetchone()
        except sqlite3.OperationalError:  # no tables yet
            return True


def credentials_path(env):
    return ROOT / (env.get('CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE') or CREDENTIALS)


def cloudstack_problems(env, existing):
    path = credentials_path(env)
    if not existing:
        if path != CREDENTIALS and not path.exists():
            yield (f'CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE names {path}, which does not exist. Leave it empty: setup '
                   'makes the key itself.')
        return
    url, credentials = env.get('CLOUDSTACK_URL', '').rstrip('/'), None
    if needs_credentials():
        example = '{"apikey": "...", "secretkey": "..."}'
        try:
            credentials = json.loads(path.read_text())
            credentials = {key: credentials[key] for key in ('apikey', 'secretkey')}
        except FileNotFoundError:
            yield (f'The CloudStack API key is missing. Write the key pair of a root administrator to {path} as '
                   f'{example}, or name another file in CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE.')
        except (ValueError, KeyError, TypeError):
            credentials = None
            yield f'{path} must have exactly this form: {example}'
        else:
            if path.stat().st_mode & 0o077:
                yield f'{path} can be read by other users. Run: sudo chmod 600 {path}'
    if complaint(endpoint, url):
        return  # already reported
    host = urllib.parse.urlsplit(url).hostname
    if host in ('localhost', '::1') or host.startswith('127.'):
        yield (f'CLOUDSTACK_URL uses {host}, which inside the container is the container itself. Use an address of the '
               'CloudStack management server in your network.')
        return
    if unknown := list(name_problems('CLOUDSTACK_URL', host)):
        yield from unknown
        return
    for level, text in maintenance.cloudstack_api(url):
        if level == 'fail':
            yield (f'CloudStack at {url}: {text}. Check CLOUDSTACK_URL (it usually ends in /client/api), the management '
                   'server and firewalls.')
            return
    if not credentials:
        return
    request = urllib.request.Request(url, headers=maintenance.CLIENT, data=urllib.parse.urlencode(
        sign({'command': 'listApis', 'response': 'json'}, credentials)).encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            allowed = {api['name'] for api in json.load(reply)['listapisresponse'].get('api', [])}
    except urllib.error.HTTPError as exc:
        yield (f'CloudStack does not accept the API key in {path} (status {exc.code}). Check both parts of it, and that '
               'the clocks of both hosts agree.')
        return
    if missing := NEEDED_APIS - allowed:
        yield (f'The API key in {path} cannot be used for setup: missing {", ".join(sorted(missing))}. Use the key of a '
               'root administrator; CloudStack must be 4.23 or later.')


def gpu_problems(env, existing):
    import install_gpu_helper
    if not install_gpu_helper.enabled(env):
        return
    try:
        install_gpu_helper.gpu_parent(env)
    except RuntimeError as exc:
        yield f'{exc}. Set ENABLE_GPU_CONTROL=false if you do not need vGPUs; it can be added later.'
    if existing and not CREDENTIALS.exists():
        yield f'GPU control reads the CloudStack administrator API key from {CREDENTIALS}. Save it there (chmod 600).'


def host_problems(env, existing):
    memory = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
    available = int(memory['MemAvailable'].split()[0]) // 1024
    x86 = platform.machine() in {'x86_64', 'amd64'}
    if existing:
        image = env.get('IMAGE', '')
        if not x86 and (not image or maintenance.released(image)):
            yield (f'The published image is for x86-64, this host is {platform.machine()}. Build the image here and name '
                   'it in IMAGE.')
        if not (ROOT / '.venv/bin/python').exists() and look(sys.executable, '-c', 'import ensurepip') is None:
            yield 'Python cannot create virtual environments. On Debian and Ubuntu: sudo apt install python3-venv'
        # A running app already has its memory.
        if available < 1024 and not look('docker', 'ps', '--quiet', *maintenance.APP_CONTAINER):
            yield f'Only {available} MiB of memory are available; the app needs 1 GiB.'
        folder = Path(look('docker', 'info', '--format', '{{.DockerRootDir}}') or '/var/lib/docker')
        if (disk := maintenance.free(folder)) < 3 * maintenance.GIB:
            yield f'Only {maintenance.size(disk)} are free at {folder}; the app and its image need 3 GiB.'
        return
    osinfo = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    if osinfo.get('ID', '').strip('"') != 'ubuntu' or osinfo.get('VERSION_ID', '').strip('"') != '24.04':
        yield 'Native installation supports Ubuntu 24.04 LTS. Use --existing for another CloudStack host.'
    if not x86:
        yield 'This native installer pins the x86-64 system templates. Use --existing with a separately prepared host.'
    if not Path('/dev/kvm').exists() or not re.search(r'\b(vmx|svm)\b', Path('/proc/cpuinfo').read_text()):
        yield 'Hardware KVM is unavailable; enable CPU virtualization in firmware.'
    # Once CloudStack runs, it and its VMs have taken their share.
    if not (STATE / 'services.done').exists():
        disk = shutil.disk_usage('/var/lib').free // 2**30
        if available < 8192:
            yield f'Insufficient memory: {available} MiB are available, CloudStack needs 8 GiB (8192 MiB).'
        if disk < 50:
            yield f'Insufficient disk space: {disk} GiB are free at /var/lib, CloudStack needs 50 GiB.'
    if (STATE / 'packages.done').exists():
        return
    if shutil.which('virsh') and look('virsh', '-c', 'qemu:///system', 'list', '--all', '--name'):
        yield 'Existing libvirt VMs detected; use an empty KVM host or --existing. No VM is adopted or deleted.'
    for unit in NATIVE_UNITS:
        override = maintenance.UNITS / unit
        if override.exists() and not (override.is_symlink() and os.readlink(override) == '/dev/null'):
            yield f'Existing override {override}; inspect it manually before native installation.'
    if (STATE / 'packages.started').exists():
        return
    mysql_data = Path('/var/lib/mysql')
    if mysql_data.is_dir() and any(mysql_data.iterdir()):
        yield ('Existing MySQL data detected. Use --existing or a separately prepared CloudStack host; no database is '
               'adopted or upgraded.')
    for service in ['nfs-server', 'rpcbind']:
        if maintenance.active(service):
            yield f'Existing {service} service detected; use --existing or a separate CloudStack host to preserve it.'


def network_problems(env, existing):
    if not NETWORK_PROBLEMS:  # otherwise the defaults stand in for the operator's addresses
        yield from route_problems(json.loads(maintenance.run('ip', '-json', 'route')), existing)


def problems(existing):
    """Every reason known in advance why setup would fail. Only looks, and one failed check hides no other."""
    path, found = ROOT / '.env', []
    env = maintenance.env_values(path.read_text()) if path.exists() else {}
    checks = {'This host': host_problems, 'Docker': docker_problems}
    if env:
        checks |= {'.env': setting_problems, 'The port': port_problems, 'The network': network_problems,
                   'Existing data': data_problems, 'The release': release_problems,
                   'CloudStack': cloudstack_problems, 'GPU control': gpu_problems}
    else:
        found.append('There is no .env, or it is empty. docs/INSTALLATION.md shows what belongs in it.')
    for subject, probe in checks.items():
        try:
            for problem in probe(env, existing):
                found.append(problem)
        except Exception as exc:
            found.append(f'{subject} could not be checked: {exc or type(exc).__name__}')
    return found


def preflight(existing=False):
    if found := problems(existing):
        raise RuntimeError(f'Setup cannot start; nothing was changed. Correct {"this" if len(found) == 1 else "these"} '
                           'and run it again:\n' + '\n'.join(f'  {i}. {text}' for i, text in enumerate(found, 1)))
    print('All checks passed.')
    if existing:
        return
    print('Existing virtualization:', (look('pgrep', '-a', 'qemu-system') or 'none').split(' -')[0])
    print('Existing ports:', look('ss', '-lnt'))
    print('PCI/NVIDIA inventory:', look('lspci', '-nn'))
    print(f'Native plan: dedicated {BRIDGE} {ADDRESS}/{NETWORK.prefixlen}, local storage, private native CloudStack services.')
    print('Host uplink, SSH, Incus, NVIDIA/vGPU, Cloudflare Tunnel and Tailscale are preserved.')


def step(name, action):
    marker = STATE / f'{name}.done'
    if marker.exists():
        print(f'{name}: already completed', flush=True)
        return
    print(f'{name}: starting', flush=True)
    (STATE / f'{name}.started').touch(mode=0o600)
    action()
    marker.touch(mode=0o600)
    print(f'{name}: complete', flush=True)


def repositories():
    download('https://download.cloudstack.org/release.asc', '/usr/share/keyrings/dirigentenstab-cloudstack.asc',
             fingerprint='549A7B269985045A6CA8F3343D62B837F100E758')
    download('https://repo.mysql.com/RPM-GPG-KEY-mysql-2025', '/usr/share/keyrings/dirigentenstab-mysql.asc',
             fingerprint='BCA43417C3B485DD128EC6D4B7B3B788A8D3785C')
    save('/etc/apt/sources.list.d/dirigentenstab-cloudstack.list',
         'deb [signed-by=/usr/share/keyrings/dirigentenstab-cloudstack.asc] https://download.cloudstack.org/ubuntu noble 4.23\n')
    save('/etc/apt/sources.list.d/dirigentenstab-mysql.list',
         'deb [signed-by=/usr/share/keyrings/dirigentenstab-mysql.asc] https://repo.mysql.com/apt/ubuntu noble mysql-8.4-lts\n')
    save('/etc/apt/preferences.d/dirigentenstab-cloudstack',
         'Package: cloudstack-*\nPin: version 4.23.0.0\nPin-Priority: 1001\n')
    run('apt-get', 'update')
    candidate = run('apt-cache', 'policy', 'cloudstack-management')
    if f'Candidate: {VERSION}' not in candidate:
        raise RuntimeError('Pinned CloudStack release is unavailable in the signed native repository.')


def packages():
    for unit in NATIVE_UNITS:  # preflight() refuses to start over an operator's own unit files
        run('systemctl', 'mask', unit)
    run('apt-get', 'install', '-y', '--no-install-recommends',
        f'cloudstack-management={VERSION}', f'cloudstack-agent={VERSION}',
        f'cloudstack-common={VERSION}', 'mysql-community-server', 'nfs-kernel-server',
        'python3.12-venv', 'curl', 'ca-certificates', 'nftables', 'jq', 'xmlstarlet', 'bridge-utils')
    mysql = run('mysql', '--version')
    if '8.4.' not in mysql:
        raise RuntimeError('MySQL 8.4 is required by the pinned CloudStack compatibility matrix.')


def network():
    save('/etc/systemd/network/80-dirigentenstab.netdev', f'[NetDev]\nName={BRIDGE}\nKind=bridge\n')
    save('/etc/systemd/network/80-dirigentenstab.network',
         f'[Match]\nName={BRIDGE}\n\n[Network]\nAddress={ADDRESS}/{NETWORK.prefixlen}\nConfigureWithoutCarrier=yes\nLinkLocalAddressing=no\n')
    save('/etc/systemd/network/81-dirigentenstab-anchor.netdev', '[NetDev]\nName=dummyds0\nKind=dummy\n')
    save('/etc/systemd/network/81-dirigentenstab-anchor.network',
         f'[Match]\nName=dummyds0\n\n[Network]\nBridge={BRIDGE}\nLinkLocalAddressing=no\n')
    if not Path(f'/sys/class/net/{BRIDGE}').exists():
        run('ip', 'link', 'add', BRIDGE, 'type', 'bridge')
    if not Path('/sys/class/net/dummyds0').exists():
        run('ip', 'link', 'add', 'dummyds0', 'type', 'dummy')
    run('ip', 'link', 'set', 'dummyds0', 'master', BRIDGE)
    run('ip', 'link', 'set', 'dummyds0', 'up')
    run('ip', 'address', 'replace', f'{ADDRESS}/{NETWORK.prefixlen}', 'dev', BRIDGE)
    run('ip', 'link', 'set', BRIDGE, 'up')
    # Separate chain: never flush an existing firewall or alter its default policy.
    save('/etc/dirigentenstab-network.nft',
         'table ip dirigentenstab {\n'
         ' chain nat { type nat hook postrouting priority srcnat; policy accept;\n'
         f'  ip saddr {NETWORK} ip daddr != {NETWORK} masquerade\n }}\n'
         '}\n'
         'table inet dirigentenstab_private {\n'
         ' chain private_services { type filter hook input priority -10; policy accept;\n'
         f"  ip saddr {NETWORK_CONFIG['APP_ADDRESS']} ip daddr {ADDRESS} tcp dport 8080 accept\n"
         f'  iifname != "lo" iifname != "{BRIDGE}" tcp dport {{ 111, 2049, 3306, 8080, 8250, 9090, 16509, 16514, 33060 }} drop\n'
         f'  iifname != "lo" iifname != "{BRIDGE}" udp dport {{ 111, 2049 }} drop\n'
         ' }\n}\n')
    save('/etc/systemd/system/dirigentenstab-network.service',
         '[Unit]\nDescription=Dirigentenstab isolated CloudStack network rules\nAfter=network-online.target\n'
         'Before=cloudstack-management.service cloudstack-agent.service\n\n[Service]\nType=oneshot\nRemainAfterExit=yes\n'
         'ExecStart=/usr/sbin/nft -f /etc/dirigentenstab-network.nft\n'
         'ExecStop=/usr/sbin/nft delete table ip dirigentenstab\n'
         'ExecStop=/usr/sbin/nft delete table inet dirigentenstab_private\n\n[Install]\nWantedBy=multi-user.target\n')
    for unit in ['cloudstack-management.service', 'cloudstack-agent.service', 'nfs-server.service', 'rpcbind.socket']:
        save(f'/etc/systemd/system/{unit}.d/dirigentenstab-network.conf',
             '[Unit]\nRequires=dirigentenstab-network.service\nAfter=dirigentenstab-network.service\n')
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', 'dirigentenstab-network')


def install_network_config():
    if NETWORK_PROBLEMS:
        raise RuntimeError('Correct .env first: ' + '; '.join(NETWORK_PROBLEMS))
    save(maintenance.LIBEXEC / 'network_config.py', (ROOT / 'scripts/network_config.py').read_text(), 0o644)
    save(maintenance.NETWORK_CONFIG,
         ''.join(f'{key}={value}\n' for key, value in NETWORK_CONFIG.items()), 0o600)


def guest_ssh():
    """Install scoped SSH and native-SG routed guest forwarding without restarting native services."""
    install_network_config()
    unit = maintenance.GUEST_SSH_UNIT
    save(maintenance.program(unit), (ROOT / 'scripts/guest_ssh_forwarding.py').read_text(), 0o755)
    for path in maintenance.unit_files(unit):
        save(path, (ROOT / f'scripts/guest-ssh-forwarding{path.suffix}').read_text())
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', f'{unit}.timer')
    run('systemctl', 'start', f'{unit}.service')


def gpu_control():
    result = subprocess.run([str(ROOT / '.venv/bin/python'), str(ROOT / 'scripts/install_gpu_helper.py'), '--auto'], check=False)
    if result.returncode:
        raise RuntimeError('GPU controller setup incomplete; no policy was granted. Resolve the reported prerequisite and retry.')


def platform_watchdog():
    if subprocess.run([sys.executable, str(ROOT / 'scripts/install_platform_watchdog.py')], check=False).returncode:
        raise RuntimeError('Platform watchdog installation failed; resolve the reported problem and rerun setup.')


def database():
    save('/etc/mysql/mysql.conf.d/dirigentenstab.cnf',
         '[mysqld]\nbind-address=127.0.0.1\nmysqlx-bind-address=127.0.0.1\n'
         'server-id=1\ninnodb_rollback_on_timeout=1\ninnodb_lock_wait_timeout=600\n'
         'max_connections=350\nlog_bin=mysql-bin\nbinlog_format=ROW\n'
         'sql_mode=STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION\n')
    run('systemctl', 'unmask', 'mysql')
    run('systemctl', 'enable', '--now', 'mysql')
    run('systemctl', 'restart', 'mysql')
    schema = run('mysql', '-NBe', "SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME='cloud'")
    if schema.strip():
        raise RuntimeError('Existing cloud database found without completion marker; inspect it before recovery. Never overwrite it.')
    secret_file = STATE / 'database-secrets.json'
    if not secret_file.exists():
        save(secret_file, json.dumps({name: secrets.token_hex(24) for name in ['password', 'management_key', 'database_key']}), 0o600)
    creds = json.loads(secret_file.read_text())
    run('cloudstack-setup-databases', f'cloud:{creds["password"]}@localhost', '--deploy-as=root:',
        '-i', ADDRESS, '-e', 'file', '-m', creds['management_key'], '-k', creds['database_key'])


def services():
    logging = Path('/etc/cloudstack/management/log4j-cloud.xml')
    save(logging, logging.read_text().replace('level="DEBUG"', 'level="INFO"'))
    logging = Path('/etc/cloudstack/agent/log4j-cloud.xml')
    save(logging, logging.read_text().replace('level="DEBUG"', 'level="INFO"'))
    properties('/etc/cloudstack/management/server.properties', {'bind.interface': ADDRESS, 'http.port': '8080'})
    properties('/etc/cloudstack/management/db.properties', {'cluster.node.IP': ADDRESS})
    for path in ['/var/lib/libvirt/images/dirigentenstab', '/var/lib/dirigentenstab/secondary']:
        Path(path).mkdir(parents=True, exist_ok=True)
    os.chown('/var/lib/libvirt/images/dirigentenstab', 0, pwd.getpwnam('libvirt-qemu').pw_gid)
    Path('/var/lib/libvirt/images/dirigentenstab').chmod(0o750)
    # Keep libvirt on its authenticated Unix socket: no unauthenticated TCP listener.
    properties('/etc/cloudstack/agent/agent.properties', {
        'host': f'{ADDRESS}@static', 'private.network.device': BRIDGE, 'public.network.device': BRIDGE,
        'guest.network.device': BRIDGE, 'hypervisor.uri': 'qemu:///system',
        'local.storage.path': '/var/lib/libvirt/images/dirigentenstab',
        'local.storage.uuid': str(__import__('uuid').uuid4()), 'image.server.listen.address': ADDRESS,
        'guest.cpu.mode': 'host-passthrough',
    })
    Path('/etc/cloudstack/agent/agent.properties').chmod(0o600)
    run('systemctl', 'unmask', 'cloudstack-management')
    run('systemctl', 'enable', '--now', 'cloudstack-management', 'libvirtd')
    for _ in range(120):
        try:
            with urllib.request.urlopen(f'http://{ADDRESS}:8080/client/', timeout=5) as result:
                if result.status == 200:
                    print('Private native CloudStack management UI is ready.')
                    break
        except (OSError, TimeoutError):
            time.sleep(3)
    else:
        raise RuntimeError('Management server did not become ready; inspect journalctl -u cloudstack-management.')


def verify():
    for service in ['cloudstack-management', 'cloudstack-agent', 'mysql', 'libvirtd']:
        if run('systemctl', 'is-active', service, check=False).strip() != 'active':
            raise RuntimeError(f'{service} is not active; see docs/RECOVERY.md')
    run('virsh', '-c', 'qemu:///system', 'capabilities')
    print('Native services and real libvirt/KVM are running.')
    if (STATE / 'cloudstack-admin.json').exists():
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/zone_setup.py'), '--verify'], check=False)
        if result.returncode:
            raise RuntimeError('CloudStack API/zone verification failed.')


def prepare_application():
    if subprocess.run([sys.executable, '-c', 'import ensurepip'], capture_output=True, check=False).returncode:
        run('apt-get', 'update')
        run('apt-get', 'install', '-y', 'python3.12-venv')
    if not shutil.which('docker'):
        if shutil.which('containerd'):
            raise RuntimeError('Existing containerd detected. Install a compatible Docker Engine/Compose without replacing that service, then retry.')
        run('apt-get', 'update')
        run('apt-get', 'install', '-y', 'docker.io', 'docker-compose-v2', 'python3.12-venv')
        run('systemctl', 'enable', '--now', 'docker')
    run('docker', 'compose', 'version')
    environment = ROOT / '.venv'
    # The checkout's owner uses it for `dirigentenstab update` and the like; made by root, it would be closed to them.
    if environment.exists():
        maintenance.own_environment(ROOT)
    owner = (environment if environment.exists() else ROOT).stat()
    if not (environment / 'bin/python').exists():
        run(sys.executable, '-m', 'venv', str(environment), owner=owner)
    run(str(environment / 'bin/pip'), 'install', '--require-hashes', '-r', str(ROOT / 'requirements.lock'), owner=owner)
    run(str(environment / 'bin/pip'), 'install', '--no-deps', '--no-build-isolation', '-e', str(ROOT), owner=owner)
    # The application owns .env, master-key creation and its CloudStack identity bootstrap.
    result = subprocess.run([str(environment / 'bin/python'), str(ROOT / 'scripts/configure_app.py')], check=False)
    if result.returncode:
        raise RuntimeError('Application configuration incomplete. Correct .env/prerequisites and rerun --existing; CloudStack is preserved.')


def verify_existing():
    python = ROOT / '.venv/bin/python'
    if not python.exists():
        raise RuntimeError('Run --install --existing to prepare the application first.')
    code = '''import asyncio,json,sys
from pathlib import Path
from dotenv import dotenv_values
from dirigentenstab.cloud import Cloud
from dirigentenstab.settings import Settings
v=dotenv_values('.env')
p=Path(sys.argv[1])
if p.stat().st_mode & 0o077: raise SystemExit('Bootstrap credentials must remain private (chmod 600).')
k=json.loads(p.read_text())
c=Cloud(Settings(v['CLOUDSTACK_URL'],v['PUBLIC_ORIGIN']),{n:k[n] for n in ('apikey','secretkey')})
asyncio.run(c.raw('listCapabilities'))
print('Existing CloudStack API verified; native services were not changed.')
'''
    path = credentials_path(maintenance.env_values((ROOT / '.env').read_text()))
    if not path.exists():
        raise RuntimeError(f'This check needs the API key of a root administrator, and {path} does not exist. The app itself '
                           'does not need it; `.venv/bin/dirigentenstab doctor` checks the installation without it.')
    if subprocess.run([str(python), '-c', code, str(path)], cwd=ROOT, check=False).returncode:
        raise RuntimeError('Existing CloudStack API verification failed; check the private endpoint and bootstrap credential validity.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    for name in ['preflight', 'install', 'verify', 'guest-ssh']:
        modes.add_argument('--' + name, action='store_true')
    parser.add_argument('--existing', action='store_true', help='Connect to an existing private CloudStack installation')
    args = parser.parse_args()
    if not any([args.preflight, args.install, args.verify, args.existing, args.guest_ssh]):
        parser.error('Choose --preflight, --install, --verify, --guest-ssh or --existing')
    if os.geteuid() != 0:
        parser.error('Run with sudo. Preflight reads protected virtualization and network state.')
    os.umask(0o077)
    sys.stdout.reconfigure(line_buffering=True)  # keeps the order with the output of other programs in a log
    if not args.verify and not args.guest_ssh:
        preflight(existing=args.existing)
        if args.preflight:
            return
    STATE.mkdir(parents=True, exist_ok=True)
    if args.guest_ssh:
        guest_ssh()
    elif args.verify:
        verify_existing() if args.existing else verify()
    elif args.existing:
        print('Existing mode: CloudStack services and networking are not modified.')
        # The watchdog also repairs the agent it was set up with, so only our own native installation gets it unasked.
        if (STATE / 'services.done').exists():
            platform_watchdog()
        else:
            print('Host health is not set up; the app works without it. On the KVM host itself you can add it: '
                  'sudo python3 scripts/install_platform_watchdog.py.')
        prepare_application()
        gpu_control()
    else:
        for name, action in [('repositories', repositories), ('packages', packages), ('network', network),
                             ('database', database), ('services', services)]:
            step(name, action)
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/zone_setup.py')], check=False)
        if result.returncode:
            raise RuntimeError('Zone setup incomplete; safe to retry after resolving the reported prerequisite.')
        verify()
        platform_watchdog()  # before the app starts: it creates the status directory the container mounts
        prepare_application()
        guest_ssh()
        gpu_control()


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, maintenance.Problem, OSError, subprocess.TimeoutExpired) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        sys.exit(1)
