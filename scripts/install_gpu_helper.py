#!/usr/bin/env python3
"""Explicit optional installation of the scoped GPU controller, never an NVIDIA driver installer."""
import argparse
import grp
import json
import os
from pathlib import Path
import subprocess
import shutil
import asyncio
import socket

from native_setup import ROOT, STATE, maintenance, save, run

LIB = maintenance.program(maintenance.GPU_UNIT)


def install_code():
    """Root runs only its own copy: never code or packages from the checkout, which its owner can rewrite."""
    LIB.mkdir(parents=True, exist_ok=True)
    LIB.chmod(0o755)
    if not (LIB / 'venv/bin/pip').exists():
        run('/usr/bin/python3', '-m', 'venv', str(LIB / 'venv'))
    run(str(LIB / 'venv/bin/pip'), 'install', '--require-hashes', '-r', str(ROOT / 'requirements.lock'))
    new = LIB / 'app.new'
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(ROOT / 'dirigentenstab', new / 'dirigentenstab', ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('gpu_helper.py', 'admin.py'):
        shutil.copyfile(ROOT / 'scripts' / name, new / name)
    for path in (new, *new.rglob('*')):
        path.chmod(0o755 if path.is_dir() else 0o644)
    shutil.rmtree(LIB / 'app', ignore_errors=True)
    new.rename(LIB / 'app')


def install(parent, host_id):
    if os.geteuid() != 0:
        raise PermissionError('Run as platform administrator/root')
    from dirigentenstab.gpu_control import native_host
    native_host(parent).profiles()
    missing = [name for name in ('mdevctl', 'xmlstarlet') if not shutil.which(name)]
    if missing:
        run('apt-get', 'install', '-y', '--no-install-recommends', *missing)
    try:
        backend_group = grp.getgrgid(10001).gr_name
    except KeyError:
        run('groupadd', '--system', '--gid', '10001', maintenance.GPU_GROUP)
        backend_group = grp.getgrgid(10001).gr_name
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    install_code()
    socket_unit, service_unit = maintenance.unit_files(maintenance.GPU_UNIT)
    save(maintenance.GPU_CONFIG, json.dumps({'parent': parent, 'host_id': host_id, 'root': str(ROOT)}), 0o600)
    save(socket_unit, f'''[Unit]
Description=Private Dirigentenstab GPU backend socket

[Socket]
ListenStream=/run/dirigentenstab-gpu/control.sock
SocketUser=root
SocketGroup={backend_group}
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=true

[Install]
WantedBy=sockets.target
''')
    save(service_unit, f'''[Unit]
Description=Scoped Dirigentenstab GPU policy and lifecycle controller
Requires=dirigentenstab-gpu.socket
After=cloudstack-management.service cloudstack-agent.service

[Service]
ExecStart={LIB}/venv/bin/python {LIB}/app/gpu_helper.py
WorkingDirectory={LIB}/app
User=root
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=read-only
ProtectSystem=full
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
ReadWritePaths=/etc/mdevctl.d
Restart=on-failure
''')
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', 'dirigentenstab-gpu.socket')
    run('systemctl', 'is-active', 'dirigentenstab-gpu.socket')
    # Socket activation keeps the inode stable across helper upgrades and container binds.
    active = subprocess.run(['systemctl', 'is-active', '--quiet', 'dirigentenstab-gpu.service'], check=False)
    if active.returncode == 0:
        run('systemctl', 'restart', 'dirigentenstab-gpu.service')
    env = ROOT / '.env'
    from dotenv import dotenv_values
    files = (dotenv_values(env).get('COMPOSE_FILE') or 'compose.yaml').split(':')
    if 'compose.gpu.yaml' not in files:
        files.append('compose.gpu.yaml')
    lines = [line for line in env.read_text().splitlines()
             if not line.startswith(('COMPOSE_FILE=', 'ENABLE_GPU_CONTROL='))]
    save(env, '\n'.join([*lines, 'ENABLE_GPU_CONTROL=true', 'COMPOSE_FILE=' + ':'.join(files)]) + '\n', 0o600)
    print('Private GPU socket installed. Recreate only the app container to enable its scoped socket mount.')


def enabled(values):
    return str(values.get('ENABLE_GPU_CONTROL', '')).lower() in {'true', '1', 'yes'}


def gpu_parent(values):
    """The managed GPUs as PCI addresses separated by commas: GPU_PARENT, or the only GPU that can be sliced."""
    devices = Path('/sys/bus/pci/devices')
    parents = [p.parent.name for p in devices.glob('*/mdev_supported_types') if any(p.iterdir())]
    parent = ','.join((values.get('GPU_PARENT') or '').replace(',', ' ').split()) or (parents[0] if len(parents) == 1 else '')
    wanted = parent.split(',')
    # One of several cards may be with a VM as a whole at this moment and then offers no profiles.
    if (not set(wanted) & set(parents) or len(set(wanted)) != len(wanted)
            or not all((devices / name).is_dir() for name in wanted)):
        raise RuntimeError('GPU control needs an installed licensed vGPU Manager and explicit local GPU_PARENT addresses when ambiguous')
    return parent


def automatic():
    from dotenv import dotenv_values
    values = dotenv_values(ROOT / '.env')
    if not enabled(values):
        print('Optional GPU control disabled. Set ENABLE_GPU_CONTROL=true before installation to enable it.')
        return
    parent = gpu_parent(values)
    from admin import service
    async def detect():
        app = service()
        credentials = json.loads((STATE / 'cloudstack-admin.json').read_text())
        cloud = app.client({k: credentials[k] for k in ('apikey', 'secretkey')})
        hosts = (await cloud.raw('listHosts', {'type': 'Routing'})).get('host', [])
        matches = [h for h in hosts if h.get('name') in {socket.gethostname(), socket.getfqdn()} and h.get('state') == 'Up']
        if len(matches) != 1:
            raise RuntimeError('Cannot uniquely verify this local CloudStack KVM host; specify --parent and --host-id explicitly')
        return matches[0]['id']
    install(parent, asyncio.run(detect()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--auto', action='store_true')
    parser.add_argument('--parent', help='PCI address of the managed GPU; several are separated by commas')
    parser.add_argument('--host-id')
    options = parser.parse_args()
    if options.auto:
        automatic()
    elif options.parent and options.host_id:
        install(options.parent, options.host_id)
    else:
        parser.error('Choose --auto or provide --parent and --host-id')
