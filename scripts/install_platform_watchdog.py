#!/usr/bin/env python3
"""Idempotent installer for the platform watchdog (run as root; restarts no CloudStack service)."""

import os

from native_setup import ROOT, STATE, install_network_config, maintenance, run, save

AGENT = maintenance.CLOUDSTACK / 'agent'


def install():
    if os.geteuid() != 0:
        raise PermissionError('Run as platform administrator/root')
    if not AGENT.is_dir():  # its service cannot even start then
        raise SystemExit(f'The watchdog belongs on the KVM host with the CloudStack agent, and there is no {AGENT} here. '
                         'Nothing was changed.')
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.makedirs(maintenance.PLATFORM, mode=0o755, exist_ok=True)
    # `doctor` reads the status without sudo; setup's umask had closed the folder above to everyone but root.
    os.chmod(maintenance.PLATFORM.parent, 0o711)
    os.chmod(maintenance.PLATFORM, 0o755)
    install_network_config()
    unit, files = maintenance.WATCHDOG_UNIT, maintenance.unit_files(maintenance.WATCHDOG_UNIT)
    save(maintenance.program(unit),
         (ROOT / 'scripts/platform_watchdog.py').read_text(), 0o755)
    for path in files:
        save(path, (ROOT / f'scripts/platform-watchdog{path.suffix}').read_text(), 0o644)
    run('systemctl', 'daemon-reload')
    run('systemd-analyze', 'verify', *map(str, files))
    run('systemctl', 'enable', '--now', f'{unit}.timer')
    run('systemctl', 'start', f'{unit}.service')
    print(f'Platform watchdog installed; status in {maintenance.PLATFORM_STATUS}.')


if __name__ == '__main__':
    install()
