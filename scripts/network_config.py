"""Validated deployment network values; usable before Python dependencies are installed."""
import ipaddress
import os
from pathlib import Path
import re
import shlex

DEFAULTS = {
    'CLOUDSTACK_BRIDGE': 'dscloud0',
    'CLOUDSTACK_NETWORK': '10.253.80.0/24',
    'CLOUDSTACK_GATEWAY': '10.253.80.1',
    'CLOUDSTACK_SYSTEM_START': '10.253.80.20',
    'CLOUDSTACK_SYSTEM_END': '10.253.80.40',
    'CLOUDSTACK_GUEST_START': '10.253.80.100',
    'CLOUDSTACK_GUEST_END': '10.253.80.220',
    'APP_NETWORK': '172.30.253.0/24',
    'APP_ADDRESS': '172.30.253.2',
    'TAILSCALE_INTERFACE': 'tailscale0',
    # Limits of the platform watchdog; empty chooses a default for the size of the host.
    'HOST_MIN_AVAILABLE_MEMORY_MB': '',
    'HOST_MIN_FREE_DISK_GB': '',
    'HOST_MAX_SWAP_USED_PCT': '',
}


def problems(values):
    """Everything that is wrong with these values, one line each."""
    for key in ('HOST_MIN_AVAILABLE_MEMORY_MB', 'HOST_MIN_FREE_DISK_GB', 'HOST_MAX_SWAP_USED_PCT'):
        if values[key] and not re.fullmatch(r'[0-9]+', values[key]):
            yield f'{key} must be a whole number'
    for key in ('CLOUDSTACK_BRIDGE', 'TAILSCALE_INTERFACE'):
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}', values[key]):
            yield f'{key} must be a Linux interface name'
    if values['CLOUDSTACK_BRIDGE'] == values['TAILSCALE_INTERFACE']:
        yield 'CloudStack and Tailscale interfaces must differ'
    parsed, broken = {}, False
    for key in ('CLOUDSTACK_NETWORK', 'APP_NETWORK', 'CLOUDSTACK_GATEWAY', 'CLOUDSTACK_SYSTEM_START',
                'CLOUDSTACK_SYSTEM_END', 'CLOUDSTACK_GUEST_START', 'CLOUDSTACK_GUEST_END', 'APP_ADDRESS'):
        try:
            parse = ipaddress.ip_network if key.endswith('_NETWORK') else ipaddress.ip_address
            parsed[key] = parse(values[key])
        except ValueError as exc:
            broken = True
            yield f'{key}: {exc}'
    if broken:  # the rest compares these addresses with each other
        return
    cloud, app = parsed.pop('CLOUDSTACK_NETWORK'), parsed.pop('APP_NETWORK')
    private = [ipaddress.ip_network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
    if any(net.version != 4 or net.prefixlen > 29
           or not any(net.subnet_of(block) for block in private) for net in (cloud, app)):
        yield 'CloudStack and application networks must be private IPv4 subnets with usable hosts'
        return
    if cloud.overlaps(app):
        yield 'CloudStack and application networks must not overlap'
    outside = False
    for key, address in parsed.items():
        net = app if key == 'APP_ADDRESS' else cloud
        if address not in net or address in (net.network_address, net.broadcast_address):
            outside = True
            yield f'{key} must be a usable address in {net}'
    if outside:
        return
    system = [parsed['CLOUDSTACK_SYSTEM_' + bound] for bound in ('START', 'END')]
    guests = [parsed['CLOUDSTACK_GUEST_' + bound] for bound in ('START', 'END')]
    if system[0] > system[1] or guests[0] > guests[1] or not (system[1] < guests[0] or guests[1] < system[0]):
        yield 'System and guest address ranges must be ordered and disjoint'
    if any(start <= parsed['CLOUDSTACK_GATEWAY'] <= end for start, end in (system, guests)):
        yield 'Gateway must be outside the allocation ranges'


def load_network(path=None):
    """The validated values. A ValueError names every problem, one per line."""
    values, found = DEFAULTS.copy(), []
    path = Path(path) if path else Path(__file__).resolve().parent.parent / '.env'
    if path.is_file() and os.access(path, os.R_OK):
        for line in path.read_text().splitlines():
            key, separator, value = line.strip().removeprefix('export ').partition('=')
            key = key.strip()
            if separator and key in values:
                # Network values are literal scalars, never shell code or interpolated secrets.
                try:
                    [values[key]] = shlex.split(value, comments=True)
                except ValueError:  # not exactly one, or an open quote
                    found.append(f'{key} must be one literal network value')
    values.update({key: os.environ[key] for key in values if key in os.environ})
    found += problems(values)
    if found:
        raise ValueError('\n'.join(found))
    return values
