#!/usr/bin/env python3
"""Idempotent installer for the platform watchdog (run as root; restarts no CloudStack service)."""

import os

from native_setup import ROOT, STATE, install_network_config, maintenance, run, save


def install():
    if os.geteuid() != 0:
        raise PermissionError('Run as platform administrator/root')
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.makedirs(maintenance.PLATFORM, mode=0o755, exist_ok=True)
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
