#!/usr/bin/env python3
"""Run with the project's Python environment; credentials are read only from private files."""
import argparse
import asyncio
import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tomllib
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import dotenv_values

from dirigentenstab.limits import GLOBAL_ADMIN_AGENT
from dirigentenstab.service import Service
from dirigentenstab.settings import Settings
from dirigentenstab.store import Store
from network_config import load_network

ROOT = Path(__file__).resolve().parent.parent
RELEASE_IMAGE = 'ghcr.io/candlelightner/dirigentenstab:'
RENEW_WITHIN = datetime.timedelta(days=30)


def private(path, content, *, owner=10001):
    if not path.exists():
        with path.open('xb') as file:
            file.write(content)
        path.chmod(0o400)
        os.chown(path, owner, owner)


def match_image(env_path):
    """Point IMAGE at the release of this checkout, whose migrations setup has just applied."""
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    image = dotenv_values(env_path).get('IMAGE') or ''
    released = re.fullmatch(re.escape(RELEASE_IMAGE) + r'(\d+)\.(\d+)\.(\d+)', image)
    older = released and tuple(map(int, released.groups())) < tuple(map(int, version.split('.')))
    if image and not older:
        return
    text, line = env_path.read_text(), f'IMAGE={RELEASE_IMAGE}{version}'
    text, found = re.subn(r'(?m)^IMAGE=.*$', line, text)
    env_path.write_text(text if found else f'{text.rstrip()}\n{line}\n')
    print(f'IMAGE set to {RELEASE_IMAGE}{version}')


def certificate(key, subject, names):
    now = datetime.datetime.now(datetime.UTC)
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(names, critical=False).sign(key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM))


def renew_certificate(cert_path, tls_path, *, owner=10001):
    """Renew setup's own certificate when close to expiry, keeping key and names; never an operator's."""
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    if cert.not_valid_after_utc - datetime.datetime.now(datetime.UTC) <= RENEW_WITHIN:
        # Setup's certificate is self-signed and carries only the alternative names.
        key = None
        if cert.issuer == cert.subject and [type(e.value) for e in cert.extensions] == [x509.SubjectAlternativeName]:
            key = serialization.load_pem_private_key(tls_path.read_bytes(), None)
        if key and key.public_key() == cert.public_key():
            content = certificate(key, cert.subject, cert.extensions[0].value)
            temporary = cert_path.with_name(cert_path.name + '.new')
            temporary.unlink(missing_ok=True)
            private(temporary, content, owner=owner)
            temporary.replace(cert_path)
            cert = x509.load_pem_x509_certificate(content)
            print('TLS certificate renewed. Restart the app to use it: docker compose restart app')
        else:
            print(f'WARNING: the TLS certificate {cert_path} expires soon or has expired. It was not created '
                  'by setup, so replace it yourself.')
    print(f'TLS certificate valid until {cert.not_valid_after_utc:%Y-%m-%d}.')


def configure(args):
    env_path = ROOT / '.env'
    if not env_path.exists():
        raise SystemExit('Copy .env.example to .env and configure the private endpoint and HTTPS origin first.')
    env_path.chmod(0o600)
    values = dotenv_values(env_path)
    origin, api = values['PUBLIC_ORIGIN'], values['CLOUDSTACK_URL']
    settings = Settings(api, origin, instance_name=values.get('INSTANCE_NAME') or '')
    if urlsplit(origin).scheme != 'https':
        raise SystemExit('PUBLIC_ORIGIN must use HTTPS. See docs/INSTALLATION.md.')
    network = load_network(env_path)
    for net in json.loads(subprocess.check_output(['ip', '-json', 'route'])):
        if (net.get('dst') != 'default' and net.get('dst')
                and ipaddress.ip_network(net['dst']).overlaps(ipaddress.ip_network(network['APP_NETWORK']))
                and not net.get('dev', '').startswith('br-')):
            raise SystemExit('Application Docker subnet conflicts with an existing route.')
    port = int(values.get('BIND_PORT', 3000))
    try:
        with socket.socket() as listener:
            listener.bind((values.get('BIND_ADDRESS', '127.0.0.1'), port))
    except OSError:
        containers = json.loads(subprocess.check_output(['docker', 'ps', '--filter',
                                 'label=com.docker.compose.project=dirigentenstab', '--filter',
                                 'label=com.docker.compose.service=app', '--format', '{{json .}}']).decode()
                                .strip() or '{}')
        owned = bool(containers and f':{port}->8088/tcp' in containers.get('Ports', ''))
        if not args.resume or not owned:
            raise SystemExit(f'Application port {port} is occupied. Set BIND_PORT and PUBLIC_ORIGIN to a free port.') from None
    secret_dir = ROOT / 'secrets'
    secret_dir.mkdir(mode=0o700, exist_ok=True)
    master = Path(values.get('MASTER_KEY_PATH', './secrets/master_key'))
    master = master if master.is_absolute() else ROOT / master
    subprocess.run(['docker', 'volume', 'create', 'dirigentenstab_data'], check=True, stdout=subprocess.DEVNULL)
    volume = json.loads(subprocess.check_output(['docker', 'volume', 'inspect', 'dirigentenstab_data']))[0]
    data = Path(volume['Mountpoint'])
    if (data / 'dirigentenstab.db').exists() and not master.exists():
        raise SystemExit('Existing database has no master key. Restore its matching key; no replacement was generated.')
    master.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(master, Fernet.generate_key() + b'\n')
    cert_path = ROOT / values.get('TLS_CERT_PATH', './secrets/tls.crt')
    tls_path = ROOT / values.get('TLS_KEY_PATH', './secrets/tls.key')
    if not cert_path.exists() and not tls_path.exists():
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        host = urlsplit(origin).hostname
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
        names = [x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            names.append(x509.DNSName(host))
        private(tls_path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        private(cert_path, certificate(key, subject, x509.SubjectAlternativeName(names)))
    if not cert_path.exists() or not tls_path.exists():
        raise SystemExit('TLS certificate/key pair is incomplete; restore the missing file before continuing.')
    renew_certificate(cert_path, tls_path)
    settings.database, settings.key_file = str(data / 'dirigentenstab.db'), str(master)
    settings.cmk = '/usr/local/bin/cmk'
    store = Store(settings.database, settings.key_file)
    match_image(env_path)
    service = Service(store, settings)
    if not store.one('SELECT id FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,)):
        credentials_file = args.credentials_file or values.get('CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE')
        if not credentials_file:
            raise SystemExit('Provide a root-private CloudStack administrator API credential JSON file.')
        path = Path(credentials_file)
        if path.stat().st_mode & 0o077:
            raise SystemExit('Bootstrap credentials file must be private (chmod 600).')
        credentials = json.loads(path.read_text())
        asyncio.run(service.bootstrap({key: credentials[key] for key in ('apikey', 'secretkey')}))
    zone_file = Path('/var/lib/dirigentenstab/setup/zone.json')
    if zone_file.exists():
        zone = json.loads(zone_file.read_text())
        if zone.get('template_id'):
            store.execute('INSERT OR IGNORE INTO managed_templates(id,name) VALUES(?,?)',
                          (zone['template_id'], 'Managed Ubuntu cloud-init template'))
    for path in [data, *data.iterdir()]:
        os.chown(path, 10001, 10001)
    print(f'Application configured. Keep {master} backed up separately from the database.')
    print(f'Run docker compose up -d. Browser origin: {origin}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--credentials-file')
    parser.add_argument('--resume', action='store_true')
    options = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit('Run application setup as root to prepare private Docker secrets and volume ownership.')
    configure(options)
