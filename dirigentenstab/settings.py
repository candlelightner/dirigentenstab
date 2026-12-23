import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

try:
    from dotenv import load_dotenv
except ImportError:  # setup checks .env with the rules below before any package is installed
    load_dotenv = None


def endpoint(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Use an HTTP(S) URL without embedded credentials')
    if parsed.query or parsed.fragment or any(c in url for c in '\r\n'):
        raise ValueError('Endpoint URLs cannot contain queries, fragments or newlines')
    return url.rstrip('/')


def dashboard_endpoint(url: str) -> str:
    value = endpoint(url)
    if urlsplit(value).scheme != 'https':
        raise ValueError('CloudStack Dashboard URL must use HTTPS')
    # Tomcat's slashless directory redirect can infer HTTP behind a private reverse proxy.
    return value + '/' if urlsplit(value).path.endswith('/client') else value


@dataclass
class Settings:
    cloudstack_url: str
    origin: str
    database: str = '/data/dirigentenstab.db'
    key_file: str = '/run/secrets/master_key'
    workspace: str = '/data/transfers'
    session_seconds: int = 3600
    max_output: int = 65536
    ssh_networks: str = '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16'
    cloudstack_ui_url: str = ''
    guest_assets: str = '/data/guest-assets'
    gpu_helper_socket: str = ''
    platform_status: str = '/platform/status.json'
    instance_name: str = ''

    def __post_init__(self):
        if type(self.session_seconds) is not int or self.session_seconds <= 0:
            raise ValueError('SESSION_SECONDS must be a positive integer')
        if not re.fullmatch(r'[a-z0-9-]{0,20}', self.instance_name):
            raise ValueError('INSTANCE_NAME must be at most 20 lowercase letters, digits or hyphens')
        if self.cloudstack_ui_url:
            self.cloudstack_ui_url = dashboard_endpoint(self.cloudstack_ui_url)

    @classmethod
    def load(cls):
        load_dotenv()
        origin = endpoint(os.environ['PUBLIC_ORIGIN'])
        if urlsplit(origin).scheme != 'https':
            raise ValueError('PUBLIC_ORIGIN must use HTTPS for Secure session cookies')
        return cls(endpoint(os.environ['CLOUDSTACK_URL']), origin,
                   database=os.getenv('DATABASE', '/data/dirigentenstab.db'),
                   key_file=os.getenv('MASTER_KEY_FILE', '/run/secrets/master_key'),
                   workspace=os.getenv('TRANSFER_WORKSPACE', '/data/transfers'),
                   session_seconds=int(os.getenv('SESSION_SECONDS', '3600')),
                   ssh_networks=os.getenv('SSH_NETWORKS', '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16'),
                   cloudstack_ui_url=os.getenv('CLOUDSTACK_UI_URL', ''),
                   guest_assets=os.getenv('GUEST_ASSETS', '/data/guest-assets'),
                   gpu_helper_socket=os.getenv('GPU_HELPER_SOCKET', ''),
                   platform_status=os.getenv('PLATFORM_STATUS_FILE', '/platform/status.json'),
                   instance_name=os.getenv('INSTANCE_NAME', ''))
