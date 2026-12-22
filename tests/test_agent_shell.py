import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab import mcp_export, shell_image, shell_tunnel
from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from dirigentenstab.service import SHELL_TAG, Service
from dirigentenstab.store import Store
from dirigentenstab.web_vm import Mods, TerminalSession, XtermSSHSession, arrow, modified

OWNER = {'userid': 'owner', 'type': 1}
AGENT = 'a' * 32
URL = f'http://172.30.0.1:3901/mcp/{"a" * 32}'
CONFIG = hashlib.sha256(json.dumps([[], True, 5, URL, '--init']).encode()).hexdigest()[:32]  # no secrets, sharing on, 5 GiB, tunnel URL, run options


@pytest.fixture
def svc(tmp_path):
    key = tmp_path / 'master'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    for agent_id in (APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT, 'lower', AGENT):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (agent_id, 'Team Alpha' if agent_id == AGENT else agent_id, agent_id + '-d', 'a', 'u', store.seal({})))
    for vm_id, owner in (('vm-main', APP_ROOT_AGENT), ('vm-global', GLOBAL_ADMIN_AGENT), ('vm-lower', 'lower')):
        store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) VALUES(?,?,?,?,?,?)',
                      (vm_id, owner, 'dirigent', store.seal('k'), 'ssh-ed25519 AAAA', 22))
    service = Service(store, SimpleNamespace(origin='https://hub.example', max_output=64))
    service.tags = []

    async def raw(command, params):
        assert command == 'listTags' and params['key'] == SHELL_TAG
        return {'tag': [{'key': SHELL_TAG, 'resourceid': vm} for vm in service.tags]}

    async def cloud_client(agent):
        return SimpleNamespace(raw=raw)

    service.cloud_client = cloud_client
    service.parents = {}

    async def agent_chain(agent):  # root first, the agent itself last
        chain, current = [agent], agent['id']
        while current in service.parents:
            current = service.parents[current]
            chain.insert(0, store.one('SELECT * FROM agents WHERE id=?', (current,)))
        return chain

    service.agent_chain = agent_chain
    return service


def test_host_candidates_are_only_global_admin_or_root_main_agent_vms(svc):
    assert sorted(svc.agent_shell_hosts()) == ['vm-global', 'vm-main']
    svc.save_agent_shell_host(OWNER, 'vm-main')
    with pytest.raises(ValueError):
        svc.save_agent_shell_host(OWNER, 'vm-lower')
    with pytest.raises(PermissionError):
        svc.save_agent_shell_host({'userid': 'x', 'type': 2}, 'vm-main')
    with pytest.raises(PermissionError):
        svc.save_agent_shell_host({'userid': 'x', 'type': 1, '_agent_id': 'lower'}, '')


async def test_setting_is_revalidated_and_tag_path_resolves(svc):
    assert await svc.agent_shell_host(fresh=True) == ''
    svc.save_agent_shell_host(OWNER, 'vm-main')
    assert await svc.agent_shell_host() == 'vm-main'
    svc.store.execute("UPDATE vm_access SET owner_agent='lower' WHERE vm_id='vm-main'")  # stale setting must not be trusted
    assert await svc.agent_shell_host(fresh=True) == ''
    svc.tags = ['vm-global', 'vm-lower']  # a tag on a lower agent's VM never qualifies
    assert await svc.agent_shell_host(fresh=True) == 'vm-global'
    svc.save_agent_shell_host(OWNER, '')
    svc.tags = ['vm-global', 'vm-lower', 'vm-main']
    svc.store.execute("UPDATE vm_access SET owner_agent=? WHERE vm_id='vm-main'", (APP_ROOT_AGENT,))
    with pytest.raises(ValueError, match='Several agent shell hosts tagged'):
        await svc.agent_shell_host(fresh=True)
    svc.save_agent_shell_host(OWNER, 'vm-main')  # the Platform setting wins over ambiguous tags
    assert await svc.agent_shell_host(fresh=True) == 'vm-main'


async def test_open_agent_shell_rejects_bad_ids_and_missing_host(svc):
    for bad in ('', 'x y', 'a;rm -rf /', '$(id)', 'a' * 65, None):
        with pytest.raises(ValueError, match='Invalid agent'):
            await svc.open_agent_shell(OWNER, bad)

    async def authorize(identity, agent_id, **kwargs):
        return await svc.agent(agent_id)

    svc.authorize = authorize
    with pytest.raises(ValueError, match='No agent shell host'):
        await svc.open_agent_shell(OWNER, AGENT)


class FakeConn:
    def __init__(self, existing=None, ready=True):
        self.commands, self.inputs, self.existing, self.ready = [], [], existing, ready
        self.missing_images, self.image_ids, self.build_result, self.tags = set(), {}, (0, ''), []
        self.volumes, self.files, self.subuid, self.fail = {}, {}, '', ()  # volume name -> device option; image path -> bytes

    async def run(self, command, input=None, check=True):
        self.commands.append(command)
        if input is not None:
            self.inputs.append(input)
        out = SimpleNamespace(returncode=0, stdout='', stderr='')
        if not self.ready and ('image inspect' in command or 'network inspect' in command):
            out.returncode = 1
        if 'network inspect' in command and not out.returncode:
            out.stdout = '172.30.0.1\n'
        if 'image inspect -f' in command and not out.returncode:
            tag = command.split()[-1]
            if tag in self.missing_images:
                out.returncode = 1
            else:
                out.stdout = self.image_ids.get(tag, 'sha256:base') + '\n'
        if any(part in command for part in self.fail):
            out.returncode, out.stderr = (2 if 'e2fsck' in command else 1), 'boom'
            return out
        if 'volume inspect' in command:
            name = command.split()[-1]
            out.returncode, out.stdout = (0, self.volumes[name] + '\n') if name in self.volumes else (1, '')
        if ' test -f ' in command:
            out.returncode = 0 if command.split()[-1] in self.files else 1
        if ' stat -c ' in command:
            out.stdout = str(self.files.get(command.split()[-1], 0)) + '\n'
        if ' truncate -s ' in command:
            parts = command.split()
            sz = parts[-2]
            self.files[parts[-1]] = int(sz[:-1]) << 30 if sz.endswith('G') else int(sz)
        if ' touch ' in command:
            self.files[command.split()[-1]] = 0
        if ' rm -f ' in command:
            for item in command.split()[3:]:
                self.files.pop(item, None)
        if 'awk' in command:
            out.stdout = self.subuid
        if 'docker build' in command:
            out.returncode, out.stderr = self.build_result
        if "image ls" in command:
            out.stdout = '\n'.join(self.tags)
        if 'docker inspect -f' in command:
            if self.existing is None:
                out.returncode = 1
            else:
                out.stdout = self.existing + '\n'
        return out


async def test_ensure_creates_container_with_env_file_over_stdin_only(svc):
    agent = await svc.agent(AGENT)
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 'dsk_secret')
    joined = '\n'.join(conn.commands)
    assert 'dsk_secret' not in joined and conn.inputs == [
        f'DIRIGENTENSTAB_MCP_URL={URL}\nDIRIGENTENSTAB_MCP_KEY=dsk_secret\n']
    install = next(c for c in conn.commands if 'install -D' in c)
    assert install == f'sudo -n install -D -m 600 /dev/stdin /var/lib/dirigentenstab-shells/{AGENT}.env'
    run = next(c for c in conn.commands if c.startswith('sudo -n docker run'))
    assert run.startswith('sudo -n docker run -d --init --name ws-' + AGENT)  # an init reaps ended sessions
    for part in ('--hostname team-alpha', '--restart unless-stopped', '--network dirigentenstab-shells',
                 '--label dirigentenstab.key=key1', f'-v ws-home-{AGENT}:/home/dev',
                 'dirigentenstab-shell:latest'):
        assert part in run
    assert '--add-host' not in run and 'hub.example' not in '\n'.join(conn.commands) + ''.join(conn.inputs)
    for forbidden in ('privileged', 'cap-add', 'docker.sock', '--pid', '--net=host'):
        assert forbidden not in run


async def test_ensure_starts_stopped_reuses_running_recreates_on_new_key_and_requires_setup(svc):
    agent = await svc.agent(AGENT)
    stopped = FakeConn('false key1 sha256:base ' + CONFIG)
    stopped.volumes = {f'ws-home-{AGENT}': SRC}
    await svc.ensure_agent_shell(stopped, agent, 'key1', 't')
    assert stopped.commands[-1] == f'sudo -n docker start ws-{AGENT}' and not stopped.inputs
    running = FakeConn('true key1 sha256:base ' + CONFIG)
    await svc.ensure_agent_shell(running, agent, 'key1', 't')
    assert not any(' start ' in c or ' run ' in c for c in running.commands)
    rotated = FakeConn('true oldkey sha256:base ' + CONFIG)
    await svc.ensure_agent_shell(rotated, agent, 'key2', 't')
    assert any(c.startswith('sudo -n docker rm -f') for c in rotated.commands) and rotated.inputs
    assert any(c.startswith('sudo -n docker run') for c in rotated.commands)
    with pytest.raises(RuntimeError, match='run the agent-shell-host skill'):
        await svc.ensure_agent_shell(FakeConn(ready=False), agent, 'key1', 't')


async def test_a_container_created_without_the_run_options_is_recreated(svc):
    agent = await svc.agent(AGENT)
    before = hashlib.sha256(json.dumps([[], True, 5, URL]).encode()).hexdigest()[:32]  # the label without '--init'
    conn = FakeConn('true key1 sha256:base ' + before)
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    assert any(c.startswith('sudo -n docker rm -f') for c in conn.commands)
    assert any(c.startswith('sudo -n docker run -d --init ') for c in conn.commands)


def test_shell_key_is_minted_once_reused_and_reminted_after_revocation(svc):
    first = mcp_export.shell_key(svc, AGENT, 'owner')
    assert mcp_export.shell_key(svc, AGENT, 'owner') == first
    token = first[1]
    row = svc.store.one('SELECT label,hash FROM mcp_export_keys WHERE id=?', (first[0],))
    assert row['label'] == 'shell' and token not in str(row)
    svc.store.execute('UPDATE mcp_export_keys SET revoked=1 WHERE id=?', (first[0],))
    second = mcp_export.shell_key(svc, AGENT, 'owner')
    assert second[0] != first[0] and second[1] != token


class Fresh:
    """Re-reads the agent row on every use so a grant made mid-test is seen."""
    def __init__(self, svc):
        self.svc = svc

    def __getitem__(self, key):
        return self.svc.store.one('SELECT * FROM agents WHERE id=?', (AGENT,))[key]

    def get(self, key, default=None):
        return self.svc.store.one('SELECT * FROM agents WHERE id=?', (AGENT,)).get(key, default)


@pytest.fixture
def agent(svc):
    return Fresh(svc)


def run_cmd(conn, prefix):
    return next(c for c in conn.commands if c.startswith(prefix))


def grant(svc, names):
    svc.store.execute('UPDATE agents SET enabled_secrets=? WHERE id=?', (json.dumps(names), AGENT))


async def test_granted_secrets_go_into_env_file_only_over_stdin_and_bad_ones_are_skipped(svc, agent):
    for name, value in (('CLAUDE_CODE_OAUTH_TOKEN', 'sk-ant-oat-secret'), ('PATH', 'evilpath-value'), ('DIRIGENTENSTAB_MCP_KEY', 'override-key'),
                        ('MULTI', 'line1\nline2-value'), ('UNGRANTED', 'not-granted-value'), ('GH_TOKEN', 'ghp_abcdefgh')):
        svc.save_secret(OWNER, name, value)
    grant(svc, ['CLAUDE_CODE_OAUTH_TOKEN', 'PATH', 'DIRIGENTENSTAB_MCP_KEY', 'MULTI', 'GH_TOKEN'])
    seen = []
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 'tok', progress=seen.append)
    assert conn.inputs[0] == ('DIRIGENTENSTAB_MCP_URL=' + URL + '\nDIRIGENTENSTAB_MCP_KEY=tok\n'
                              'CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-secret\nGH_TOKEN=ghp_abcdefgh\n')
    joined = '\n'.join(conn.commands)
    assert not any(v in joined for v in ('sk-ant-oat-secret', 'ghp_abcdefgh', 'line1'))
    assert 'DIRIGENTENSTAB_SHARED_LOGINS=1' in joined
    assert 'MULTI' in seen[-1] and 'PATH' in seen[-1] and 'UNGRANTED' not in seen[-1]


async def test_config_label_changes_on_grant_value_or_setting_and_holds_no_values(svc, agent):
    async def label(conn_existing=None):
        conn = FakeConn(conn_existing)
        await svc.ensure_agent_shell(conn, agent, 'key1', 't')
        run = run_cmd(conn, 'sudo -n docker run')
        return run, run.split('dirigentenstab.config=')[1].split()[0] if 'dirigentenstab.config=' in run else None
    svc.save_secret(OWNER, 'GH_TOKEN', 'ghp_abcdefgh')
    _, none = await label()
    grant(svc, ['GH_TOKEN'])
    run, granted = await label()
    assert 'ghp_abcdefgh' not in run and len(granted) == 32 and granted != none
    assert (await label())[1] == granted
    svc.store.execute("UPDATE secrets SET updated=updated+1 WHERE name='GH_TOKEN'")  # value replaced
    changed = (await label())[1]
    assert changed != granted
    svc.save_agent_shell_storage(OWNER, False, 5)
    assert (await label())[1] != changed
    # matching label: container kept; differing label or none (phase-1/2 container): recreated
    svc.save_agent_shell_storage(OWNER, True, 5)
    stale = FakeConn(f'true key1 sha256:base {granted}')
    await svc.ensure_agent_shell(stale, agent, 'key1', 't')
    assert any(c.startswith('sudo -n docker rm -f') for c in stale.commands)
    legacy = FakeConn('true key1 sha256:base ' + CONFIG)
    await svc.ensure_agent_shell(legacy, agent, 'key1', 't')
    assert any(c.startswith('sudo -n docker rm -f') for c in legacy.commands)
    current = (await label())[1]
    keep = FakeConn(f'true key1 sha256:base {current}')
    await svc.ensure_agent_shell(keep, agent, 'key1', 't')
    assert not any(' rm ' in c or ' run ' in c for c in keep.commands)


async def test_logins_volume_follows_the_setting(svc, agent):
    on = FakeConn()
    await svc.ensure_agent_shell(on, agent, 'key1', 't')
    assert '-v ws-logins:/home/dev/.logins' in run_cmd(on, 'sudo -n docker run')
    svc.save_agent_shell_storage(OWNER, False, 5)
    off = FakeConn()
    await svc.ensure_agent_shell(off, agent, 'key1', 't')
    run = run_cmd(off, 'sudo -n docker run')
    assert 'ws-logins' not in run and 'SHARED_LOGINS' not in run


def test_storage_settings_validate_and_need_platform_admin(svc):
    assert svc.shell_share_logins() and svc.shell_home_gib() == 5
    svc.save_agent_shell_storage(OWNER, False, 12)
    assert not svc.shell_share_logins() and svc.shell_home_gib() == 12
    for bad in (0, 51, 2.5, '5', True, None):
        with pytest.raises(ValueError):
            svc.save_agent_shell_storage(OWNER, True, bad)
    with pytest.raises(PermissionError):
        svc.save_agent_shell_storage({'userid': 'x', 'type': 2}, True, 5)


IMG = f'/var/lib/dirigentenstab-shells/homes/{AGENT}.img'
MNT = f'/var/lib/dirigentenstab-shells/homes/{AGENT}.mnt'
SRC = MNT + '/.dshome'  # bind source inside the filesystem: an unmounted image leaves it missing
BIND = f'--driver local --opt type=none --opt o=bind --opt device={SRC}'


async def test_new_home_is_a_sparse_ext4_image_owned_by_the_remapped_dev_user(svc, agent):
    conn = FakeConn()
    conn.subuid = '100000\n'
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    cmds = conn.commands
    steps = [next(i for i, c in enumerate(cmds) if marker in c) for marker in (
        f'truncate -s 5G {IMG}', 'mkfs.ext4 -q -F -E root_owner=101000:101000 ' + IMG, 'docker volume create', 'docker run -d')]
    assert steps == sorted(steps)
    assert f'sudo -n docker volume create {BIND} ws-home-{AGENT}' in cmds
    assert any(c.startswith('sudo -n sh -c') and 'loop,nofail' in c and c.endswith(f'{IMG} {MNT}') for c in cmds)
    assert f'sudo -n chmod 600 {IMG}' in cmds


async def test_home_without_remap_uses_uid_1000_and_format_failure_removes_image(svc, agent):
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    assert any('root_owner=1000:1000' in c for c in conn.commands)
    bad = FakeConn()
    bad.fail = ('mkfs.ext4',)
    with pytest.raises(RuntimeError, match='e2fsprogs'):
        await svc.ensure_agent_shell(bad, agent, 'key1', 't')
    assert f'sudo -n rm -f {IMG}' == bad.commands[-1] and not any('docker run' in c for c in bad.commands)


async def test_plain_volume_is_copied_before_the_old_one_is_removed(svc, agent):
    conn = FakeConn()
    conn.volumes = {f'ws-home-{AGENT}': '<no value>'}
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    cmds = conn.commands

    def index(marker):
        return next(i for i, c in enumerate(cmds) if marker in c)
    copy = index('--entrypoint cp')
    assert f'-v ws-home-{AGENT}:/from -v ws-home-{AGENT}-new:/to dirigentenstab-shell:latest -a /from/. /to/' in cmds[copy]
    assert '--user 0' in cmds[copy] and '--network none' in cmds[copy]
    old_rm = next(i for i, c in enumerate(cmds) if c == f'sudo -n docker volume rm ws-home-{AGENT}')
    recreate = max(i for i, c in enumerate(cmds) if 'docker volume create' in c)
    assert copy < old_rm < recreate < index('docker run -d')
    assert f'sudo -n mv -f {IMG}.new {IMG}' in cmds and cmds.index(f'sudo -n mv -f {IMG}.new {IMG}') < old_rm
    assert f'device={SRC} ws-home-{AGENT}' in cmds[recreate]


async def test_failed_copy_keeps_the_old_volume(svc, agent):
    conn = FakeConn()
    conn.volumes = {f'ws-home-{AGENT}': ''}
    conn.fail = ('--entrypoint cp',)
    with pytest.raises(RuntimeError, match='Could not copy the old home'):
        await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    assert f'sudo -n docker volume rm ws-home-{AGENT}' not in conn.commands
    assert f'sudo -n docker volume rm ws-home-{AGENT}-new' in conn.commands and not any('docker run -d' in c for c in conn.commands)


async def test_migration_resumes_when_only_the_image_is_left(svc, agent):
    conn = FakeConn()
    conn.files = {IMG: 5 << 30}
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    assert not any('mkfs' in c or 'truncate' in c for c in conn.commands)  # existing image reused, volume re-attached
    assert any(c.endswith(f'ws-home-{AGENT}') and 'volume create' in c for c in conn.commands)


async def test_home_grows_on_recreation_and_never_shrinks(svc, agent):
    svc.save_agent_shell_storage(OWNER, True, 8)
    conn = FakeConn()
    conn.volumes, conn.files = {f'ws-home-{AGENT}': SRC}, {IMG: 5 << 30}
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    cmds = conn.commands
    grow = [cmds.index(c) for c in (f'sudo -n truncate -s 8G {IMG}', f'sudo -n e2fsck -fy {IMG}', f'sudo -n resize2fs {IMG}')]
    assert grow == sorted(grow) and grow[-1] < next(i for i, c in enumerate(cmds) if 'docker run -d' in c)
    assert not any('volume create' in c or 'mkfs' in c for c in cmds)
    assert any('mountpoint' in c and 'mount "$1"' in c for c in cmds)
    svc.save_agent_shell_storage(OWNER, True, 2)
    smaller = FakeConn()
    smaller.volumes, smaller.files = {f'ws-home-{AGENT}': SRC}, {IMG: 8 << 30}
    await svc.ensure_agent_shell(smaller, agent, 'key1', 't')
    assert not any('truncate' in c or 'resize2fs' in c for c in smaller.commands)
    fsck_failing = FakeConn()
    fsck_failing.volumes, fsck_failing.files, fsck_failing.fail = {f'ws-home-{AGENT}': SRC}, {IMG: 1 << 30}, ('e2fsck',)
    with pytest.raises(RuntimeError, match='filesystem check failed'):
        await svc.ensure_agent_shell(fsck_failing, agent, 'key1', 't')
    assert f'sudo -n truncate -s {1 << 30} {IMG}' in fsck_failing.commands  # rolled back before resize2fs

    failing = FakeConn()
    failing.volumes, failing.files, failing.fail = {f'ws-home-{AGENT}': SRC}, {IMG: 1 << 30}, ('resize2fs',)
    with pytest.raises(RuntimeError, match='Could not resize'):
        await svc.ensure_agent_shell(failing, agent, 'key1', 't')
    assert f'sudo -n truncate -s {1 << 30} {IMG}' not in failing.commands  # never truncate once resize2fs started
    assert failing.files == {IMG: 2 << 30, f'{IMG}.resize': 0}

    retried = FakeConn()
    retried.volumes, retried.files = {f'ws-home-{AGENT}': SRC}, dict(failing.files)
    await svc.ensure_agent_shell(retried, agent, 'key1', 't')
    assert f'sudo -n resize2fs {IMG}' in retried.commands
    assert f'{IMG}.resize' not in retried.files

    rollback_failed = FakeConn()
    rollback_failed.volumes, rollback_failed.files = {f'ws-home-{AGENT}': SRC}, {IMG: 1 << 30}
    rollback_failed.fail = ('e2fsck', f'truncate -s {1 << 30}')
    with pytest.raises(RuntimeError, match='filesystem check failed'):
        await svc.ensure_agent_shell(rollback_failed, agent, 'key1', 't')
    assert rollback_failed.commands.index(f'sudo -n touch {IMG}.resize') < rollback_failed.commands.index(f'sudo -n truncate -s 2G {IMG}')
    assert f'{IMG}.resize' in rollback_failed.files  # failed rollback keeps .resize so next boot retries resize2fs
    assert f'sudo -n rm -f {IMG}.resize' not in rollback_failed.commands


def test_login_script_links_heals_and_never_touches_configs(tmp_path):
    script = Path(__file__).parent.parent / 'docker' / 'agent-shell' / 'dirigentenstab.sh'
    home = tmp_path / 'home'
    store = home / '.logins'
    (store / 'codex').mkdir(parents=True)
    (home / '.codex').mkdir()
    (home / '.config/gh').mkdir(parents=True)
    (home / '.gemini').mkdir()
    (home / '.codex/config.toml').write_text('keep')
    (home / '.gemini/settings.json').write_text('keep')
    (store / 'codex/auth.json').write_text('stored')
    (home / '.config/gh/hosts.yml').write_text('local-gh')  # logged in before the link existed, store empty
    (home / '.gemini/oauth_creds.json').write_text('old-gemini')
    (store / 'gemini').mkdir()
    (store / 'gemini/oauth_creds.json').write_text('new-gemini')
    os.utime(home / '.gemini/oauth_creds.json', (1, 1))  # older than the stored one: discarded

    def login(shared='1'):
        env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'DIRIGENTENSTAB_SHARED_LOGINS': shared}
        if not shared:
            del env['DIRIGENTENSTAB_SHARED_LOGINS']
        subprocess.run(['bash', '-c', f'. {script}'], env=env, check=True, capture_output=True)
    login()
    codex, gh, gemini = home / '.codex/auth.json', home / '.config/gh/hosts.yml', home / '.gemini/oauth_creds.json'
    assert codex.is_symlink() and codex.resolve() == store / 'codex/auth.json' and codex.read_text() == 'stored'
    assert gh.is_symlink() and (store / 'gh/hosts.yml').read_text() == 'local-gh'
    assert gemini.is_symlink() and gemini.read_text() == 'new-gemini'
    assert not (home / '.gemini/google_accounts.json').exists() and not (home / '.local').exists()
    assert (home / '.codex/config.toml').read_text() == 'keep' and not (home / '.codex/config.toml').is_symlink()
    assert not (store / 'codex/config.toml').exists() and not (store / 'gemini/settings.json').exists()
    assert stat.S_IMODE((store / 'gh/hosts.yml').stat().st_mode) == 0o600
    # atomic rename replaced the link with a newer real file: moved into the store and re-linked
    codex.unlink()
    codex.write_text('refreshed')
    os.utime(store / 'codex/auth.json', (1, 1))
    login()
    assert codex.is_symlink() and (store / 'codex/auth.json').read_text() == 'refreshed'
    # an older real file never overwrites the store
    codex.unlink()
    codex.write_text('stale')
    os.utime(codex, (1, 1))
    login()
    assert codex.is_symlink() and (store / 'codex/auth.json').read_text() == 'refreshed'
    login()  # idempotent
    assert (store / 'codex/auth.json').read_text() == 'refreshed'
    # sharing off: links into the store that would dangle are removed, real files untouched
    shutil.rmtree(store)
    login(shared='')
    assert not codex.is_symlink() and not codex.exists()


def test_ctrl_alt_transform_and_arrows():
    assert modified('c', True, False) == '\x03'
    assert modified('C', True, False) == '\x03'
    assert modified('[', True, False) == '\x1b'
    assert modified('1', True, False) == '1'
    assert modified('x', False, True) == '\x1bx'
    assert modified('d', True, True) == '\x1b\x04'
    assert modified('hello', True, False) == 'hello'
    assert modified('c', False, False) == 'c'
    assert arrow('D', False, False) == '\x1b[D'
    assert arrow('A', True, False) == '\x1b[1;5A'
    assert arrow('C', True, True) == '\x1b[1;7C'


async def test_install_skill_is_idempotent_and_updates_outdated_text(svc):
    async def authorize(identity, agent_id, **kwargs):
        return await svc.agent(agent_id)

    async def human_call(identity, command, params=None):
        return {'domain': []}

    svc.authorize, svc.human_call = authorize, human_call
    first = await svc.install_agent_shell_skill(OWNER)
    again = await svc.install_agent_shell_skill(OWNER)
    assert again['id'] == first['id'] and again['revision'] == first['revision']
    svc.store.execute('UPDATE skills SET text=? WHERE id=?', (svc.store.seal('old'), first['id']))
    assert (await svc.install_agent_shell_skill(OWNER))['revision'] == first['revision'] + 1
    assert len(svc.store.all("SELECT id FROM skills WHERE builtin=1")) == 5
    assert len(svc.store.all("SELECT id FROM skills WHERE name='agent-shell-host'")) == 1
    assert first['builtin'] is True and first['global_shared'] is True and first['can_edit'] is False
    with pytest.raises(PermissionError):
        await svc.install_agent_shell_skill({'userid': 'x', 'type': 2})


async def test_ensure_treats_concurrent_creation_as_success(svc):
    agent = await svc.agent(AGENT)

    class Racing(FakeConn):
        async def run(self, command, input=None, check=True):
            out = await super().run(command, input, check)
            if 'docker run' in command:
                out.returncode, out.stderr = 125, 'name already in use'
                self.existing = 'true key1 sha256:base ' + CONFIG
            return out

    conn = Racing()
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    with pytest.raises(RuntimeError, match='Could not create'):
        class Wrong(Racing):
            async def run(self, command, input=None, check=True):
                out = await FakeConn.run(self, command, input, check)
                if 'docker run' in command:
                    out.returncode, out.stderr = 125, 'boom'
                    self.existing = 'true otherkey sha256:base ' + CONFIG
                return out
        await svc.ensure_agent_shell(Wrong(), agent, 'key1', 't')


def test_mods_one_shot_double_tap_lock():
    m = Mods()
    m.tap('Ctrl', 0)
    assert m.state['Ctrl'] == 'armed' and m.active('Ctrl')
    assert m.release() == ['Ctrl'] and not m.active('Ctrl')
    m.tap('Ctrl', 10)
    m.tap('Ctrl', 10.2)
    assert m.state['Ctrl'] == 'locked'
    assert m.release() == [] and m.active('Ctrl')
    assert m.release() == [] and m.active('Ctrl')
    m.tap('Ctrl', 20)
    assert m.state['Ctrl'] == 'off'
    m.tap('Alt', 30)
    m.tap('Alt', 30.5)  # too slow: unarms
    assert m.state['Alt'] == 'off'


def is_mount(command):
    return command.startswith('sudo -n sh -c') and 'mountpoint -q' in command and 'mount "$1"' in command


async def test_home_directory_is_created_after_every_mount_and_before_the_volume_binds(svc, agent):
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    cmds = conn.commands
    mount = next(i for i, c in enumerate(cmds) if is_mount(c))
    prepare = next(i for i, c in enumerate(cmds) if '.dshome.tmp' in c and c.endswith(MNT))
    assert 'lost+found' in cmds[prepare] and '[ -d "$d" ]' in cmds[prepare]  # idempotent, skips lost+found
    assert mount < prepare < next(i for i, c in enumerate(cmds) if 'docker volume create' in c) < next(
        i for i, c in enumerate(cmds) if 'docker run -d' in c)


async def test_first_layout_volume_bound_to_the_root_is_replaced_by_the_subdirectory_volume(svc, agent):
    conn = FakeConn()
    conn.volumes, conn.files = {f'ws-home-{AGENT}': MNT}, {IMG: 5 << 30}
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    cmds = conn.commands
    assert cmds.index(f'sudo -n docker volume rm ws-home-{AGENT}') < next(i for i, c in enumerate(cmds) if f'device={SRC}' in c)


async def test_stopped_container_gets_its_mount_back_before_docker_starts_it(svc, agent):
    stopped = FakeConn('false key1 sha256:base ' + CONFIG)
    stopped.volumes = {f'ws-home-{AGENT}': SRC}
    await svc.ensure_agent_shell(stopped, agent, 'key1', 't')
    cmds = stopped.commands
    mount = next(i for i, c in enumerate(cmds) if is_mount(c))
    assert mount < cmds.index(f'sudo -n docker start ws-{AGENT}')
    assert any('.dshome.tmp' in c for c in cmds[mount:])
    running = FakeConn('true key1 sha256:base ' + CONFIG)  # nothing to mount for a container that is already running
    await svc.ensure_agent_shell(running, agent, 'key1', 't')
    assert not any(is_mount(c) for c in running.commands)
    broken = FakeConn('false key1 sha256:base ' + CONFIG)
    broken.volumes = {f'ws-home-{AGENT}': SRC}
    broken.fail = ('mount "$1"',)
    with pytest.raises(RuntimeError, match='Could not mount the home image'):
        await svc.ensure_agent_shell(broken, agent, 'key1', 't')
    assert f'sudo -n docker start ws-{AGENT}' not in broken.commands  # fails closed: never starts on a bare mount point


async def test_stopped_container_on_a_legacy_home_is_recreated_and_migrated(svc, agent):
    legacy = FakeConn('false key1 sha256:base ' + CONFIG)
    legacy.volumes, legacy.files = {f'ws-home-{AGENT}': MNT}, {IMG: 5 << 30}
    await svc.ensure_agent_shell(legacy, agent, 'key1', 't')
    cmds = legacy.commands
    assert f'sudo -n docker rm -f ws-{AGENT}' in cmds and f'sudo -n docker volume rm ws-home-{AGENT}' in cmds
    assert cmds.index(f'sudo -n docker rm -f ws-{AGENT}') < next(i for i, c in enumerate(cmds) if '.dshome.tmp' in c)


async def test_second_ensure_on_a_migrated_home_changes_nothing(svc, agent):
    conn = FakeConn()
    conn.volumes, conn.files = {f'ws-home-{AGENT}': SRC}, {IMG: 5 << 30}
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    assert not any('volume create' in c or 'volume rm' in c or 'mkfs' in c for c in conn.commands)


async def test_shell_url_uses_the_tunnel_gateway_and_changes_the_config_label(svc):
    agent = await svc.agent(AGENT)
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 'tok')
    assert conn.inputs[0].startswith(f'DIRIGENTENSTAB_MCP_URL={URL}\n')
    assert f'--label dirigentenstab.config={CONFIG}' in next(c for c in conn.commands if c.startswith('sudo -n docker run'))
    old = hashlib.sha256(json.dumps([[], True, 5]).encode()).hexdigest()[:32]  # config of a container made before the tunnel
    stale = FakeConn('true key1 sha256:base ' + old)
    await svc.ensure_agent_shell(stale, agent, 'key1', 'tok')
    assert any(c.startswith('sudo -n docker rm -f') for c in stale.commands)


def test_shell_script_preserves_codex_sections_mtime_and_stays_quiet_noninteractive(tmp_path):
    script = Path(__file__).parent.parent / 'docker' / 'agent-shell' / 'dirigentenstab.sh'
    home = tmp_path / 'home'
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    stub = bin_dir / 'codex'
    stub.write_text('#!/bin/sh\nexit 0\n')
    stub.chmod(0o755)
    (home / '.codex').mkdir(parents=True)
    (home / '.codex/config.toml').write_text(
        'model = "o3"\n\n[mcp_servers.dirigentenstab]\nurl = "http://old:3901/mcp/a"\n\n[mcp_servers.other]\ncommand = "echo"\n')
    (home / '.codex/config.toml').chmod(0o600)
    # Cross-volume login migration must preserve source mtime so an older local file never beats a newer one later.
    (home / '.logins').mkdir()
    (home / '.codex/auth.json').write_text('older-login')
    os.utime(home / '.codex/auth.json', (1000, 1000))
    env = {'HOME': str(home), 'PATH': f"{bin_dir}:{os.environ['PATH']}",
           'DIRIGENTENSTAB_MCP_URL': URL, 'DIRIGENTENSTAB_MCP_KEY': 'dsk_dummy',
           'DIRIGENTENSTAB_SHARED_LOGINS': '1'}
    non_interactive = subprocess.run(['bash', '-c', f'. {script}'], env=env, check=True, capture_output=True, text=True)
    assert non_interactive.stdout == '' and non_interactive.stderr == ''
    assert int((home / '.logins/codex/auth.json').stat().st_mtime) == 1000
    assert stat.S_IMODE((home / '.codex/config.toml').stat().st_mode) == 0o600
    toml = (home / '.codex/config.toml').read_text()
    assert 'model = "o3"' in toml and '[mcp_servers.other]' in toml and 'command = "echo"' in toml
    assert 'http://old:3901' not in toml and URL in toml

    # Interactive shell prints the login banner.
    interactive = subprocess.run(['bash', '-ic', f'. {script}'], env=env, check=True, capture_output=True, text=True)
    assert 'Hub MCP registered.' in interactive.stdout

    # Failed rewrite must leave previous config.toml and 0600 permissions intact without leftover temp files.
    (bin_dir / 'awk').write_text('#!/bin/sh\nexit 1\n')
    (bin_dir / 'awk').chmod(0o755)
    before = (home / '.codex/config.toml').read_text()
    fail_env = dict(env, DIRIGENTENSTAB_MCP_URL='http://newer:3901/mcp/a')
    subprocess.run(['bash', '-c', f'. {script}'], env=fail_env, check=False, capture_output=True, text=True)
    assert (home / '.codex/config.toml').read_text() == before
    assert stat.S_IMODE((home / '.codex/config.toml').stat().st_mode) == 0o600
    assert not list((home / '.codex').glob('config.toml.tmp.*'))


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
def test_shell_script_parses_jsonc_opencode_config_and_ignores_broken_json(tmp_path):
    script = Path(__file__).parent.parent / 'docker' / 'agent-shell' / 'dirigentenstab.sh'
    home = tmp_path / 'home'
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    stub = bin_dir / 'opencode'
    stub.write_text('#!/bin/sh\nexit 0\n')
    stub.chmod(0o755)
    (home / '.config/opencode').mkdir(parents=True)
    (home / '.config/opencode/opencode.json').write_text(
        '{\n  // JSONC comment with "https://x"\n  "theme": "dark", /* block */\n  "arr": [1, 2,],\n}\n')
    env = {'HOME': str(home), 'PATH': f"{bin_dir}:{os.environ['PATH']}",
           'DIRIGENTENSTAB_MCP_URL': URL, 'DIRIGENTENSTAB_MCP_KEY': 'dsk_dummy'}
    subprocess.run(['bash', '-c', f'. {script}'], env=env, check=True, capture_output=True, text=True)
    opencode = json.loads((home / '.config/opencode/opencode.json').read_text())
    assert opencode['theme'] == 'dark' and opencode['mcp']['dirigentenstab']['url'] == URL

    (home / '.config/opencode/opencode.json').write_text('{not valid json')
    broken = subprocess.run(['bash', '-c', f'. {script}'], env=env, check=True, capture_output=True, text=True)
    assert broken.stderr == '' and (home / '.config/opencode/opencode.json').read_text() == '{not valid json'


def test_dockerfile_and_host_skill_harden_sudoers_and_default_docker_bridge():
    dockerfile = (Path(__file__).parent.parent / 'docker' / 'agent-shell' / 'Dockerfile').read_text()
    assert 'chmod 0440 /etc/sudoers.d/dev' in dockerfile
    skill = (Path(__file__).parent.parent / 'dirigentenstab' / 'skills' / 'agent-shell-host.md').read_text()
    assert '172.17.0.0/16' in skill and 'docker0' in skill


async def test_concurrent_open_agent_shell_mints_only_one_shell_key(svc, monkeypatch):
    import asyncio
    svc.save_agent_shell_host(OWNER, 'vm-main')

    async def authorize(identity, agent_id, **kwargs):
        return await svc.agent(agent_id)

    async def vm_address(owner_agent, host):
        return '10.50.0.2', {}

    async def ssh_connect(address, record, **options):
        assert options['keepalive_interval']  # a dead link to the shell host must be noticed
        return FakeConn()

    monkeypatch.setattr(svc, 'authorize', authorize)
    monkeypatch.setattr(svc, 'vm_address', vm_address)
    monkeypatch.setattr(svc, 'ssh_connect', ssh_connect)
    monkeypatch.setattr(svc.shell_tunnel, 'follow', lambda host: asyncio.sleep(0))
    monkeypatch.setattr(svc.shell_tunnel, 'wait_ready', lambda: asyncio.sleep(0, result=''))
    (_, command), _ = await asyncio.gather(svc.open_agent_shell(OWNER, AGENT), svc.open_agent_shell(OWNER, AGENT))
    # One fixed command: nothing but the validated agent id varies.
    assert command == (f"sudo -n docker exec -it --detach-keys 'ctrl-\\,ctrl-@,ctrl-^' -u dev -w /home/dev ws-{AGENT} "
                       f'bash -lc {shlex.quote(shell_image.ATTACH)}')
    assert svc.store.one("SELECT COUNT(*) AS n FROM mcp_export_keys WHERE agent_id=? AND label='shell'", (AGENT,))['n'] == 1


IMAGE_DIR = Path(__file__).parent.parent / 'docker' / 'agent-shell'


def view(svc, vm_id, agent):
    ended = []
    session = TerminalSession('owner', vm_id, None, None, None, agent=agent, on_end=ended.append)
    svc.register_terminal_session(session)
    return session, ended


def test_takeover_ends_only_the_other_views_of_that_agent_and_never_a_vm_terminal(svc):
    old, old_ended = view(svc, AGENT, True)
    other, other_ended = view(svc, APP_ROOT_AGENT, True)
    vm, vm_ended = view(svc, AGENT, False)  # even a VM terminal whose id matched
    new, new_ended = view(svc, AGENT, True)
    svc.close_agent_terminal_sessions(AGENT, 'elsewhere', keep=new)
    assert old.closed and old_ended == ['elsewhere']
    assert not any(s.closed for s in (other, vm, new)) and other_ended == vm_ended == new_ended == []
    assert sorted(map(id, svc._terminal_sessions.values())) == sorted(map(id, (other, vm, new)))


async def test_vm_terminal_path_has_no_lasting_session_options(svc, monkeypatch):
    """VM terminals stay a plain SSH shell: no command, no keepalive, no takeover."""
    seen = []

    async def target_vm(identity, vm_id):
        return '10.50.0.2', {'username': 'dirigent'}, {'id': vm_id}

    async def ssh_connect(*args, **options):
        seen.append((len(args), options))
        return 'conn'

    monkeypatch.setattr(svc, 'target_vm', target_vm)
    monkeypatch.setattr(svc, 'ssh_connect', ssh_connect)
    assert await svc.open_vm_terminal_connection(OWNER, 'vm-main') == ('conn', {'id': 'vm-main'})
    assert seen == [(2, {})]


def test_channel_loss_is_told_apart_from_the_program_ending():
    lost = XtermSSHSession(None, lambda error: None)
    ended = XtermSSHSession(None, lambda error: None)
    ended.exit_status_received(0)
    assert not lost.exited and ended.exited


async def test_grants_label_marks_secret_versions_and_shared_logins_without_names_or_values(svc, agent):
    svc.save_secret(OWNER, 'GH_TOKEN', 'ghp_abcdefgh')
    grant(svc, ['GH_TOKEN'])
    conn = FakeConn()
    await svc.ensure_agent_shell(conn, agent, 'key1', 't')
    run = run_cmd(conn, 'sudo -n docker run')
    marks = run.split('dirigentenstab.grants=')[1].split()[0].split(',')
    assert marks == shell_image.grants((await svc.shell_secrets(agent))[2], True)
    assert len(marks) == 2 and marks[1] == 'logins' and 'GH_TOKEN' not in marks[0] and 'ghp_' not in run


async def test_recreating_a_running_container_says_the_session_is_new(svc, agent):
    seen = []
    await svc.ensure_agent_shell(FakeConn('true oldkey sha256:base ' + CONFIG), agent, 'key1', 't', progress=seen.append)
    assert 'New session: the shell image or its settings changed' in seen
    seen.clear()
    await svc.ensure_agent_shell(FakeConn(), agent, 'key1', 't', progress=seen.append)
    assert not any(text.startswith('New session') for text in seen)


class SweepConn:
    """A shell host with containers as {name: grants label}."""

    def __init__(self, containers):
        self.containers, self.commands = containers, []

    async def run(self, command, check=True):
        self.commands.append(command)
        out = SimpleNamespace(returncode=0, stdout='', stderr='')
        if ' ps ' in command:
            out.stdout = '\n'.join(self.containers) + '\n'
        elif ' inspect ' in command:
            out.stdout = self.containers[command.split()[-1]] + '\n'
        return out

    def removed(self):
        return [c.split()[-1] for c in self.commands if 'docker rm -f' in c]


async def test_withdrawn_secret_or_login_removes_the_container_and_ends_its_views(svc):
    svc.save_secret(OWNER, 'GH_TOKEN', 'ghp_abcdefgh')
    svc.save_secret(OWNER, 'OTHER', 'other-value-1')
    grant(svc, ['GH_TOKEN'])
    agent = await svc.agent(AGENT)
    label = ','.join(shell_image.grants((await svc.shell_secrets(agent))[2], True))
    name = 'ws-' + AGENT

    async def swept(label=label, name=name):
        conn = SweepConn({name: label})
        session, ended = view(svc, AGENT, True)
        await shell_tunnel.retire_withdrawn(svc, conn)
        assert ended == (['withdrawn'] if conn.removed() else [])
        svc.unregister_terminal_session(session)
        return conn

    assert not (await swept()).removed()
    grant(svc, ['GH_TOKEN', 'OTHER'])  # a new grant waits for the next open
    assert not (await swept()).removed()
    grant(svc, [])  # revoked
    conn = await swept()
    assert conn.removed() == [name] and f'sudo -n rm -f /var/lib/dirigentenstab-shells/{AGENT}.env' in conn.commands
    grant(svc, ['GH_TOKEN'])
    svc.store.execute("UPDATE secrets SET updated=updated+1 WHERE name='GH_TOKEN'")  # rotated: the old value is withdrawn
    assert (await swept()).removed() == [name]
    svc.delete_secret(OWNER, 'GH_TOKEN')
    assert (await swept()).removed() == [name]
    assert not (await swept('logins')).removed()
    svc.save_agent_shell_storage(OWNER, False, 5)  # sharing off withdraws every other agent's logins
    assert (await swept('logins')).removed() == [name]
    svc.save_agent_shell_storage(OWNER, True, 5)
    svc.store.execute('UPDATE agents SET enabled=0 WHERE id=?', (AGENT,))  # the agent itself was revoked
    assert (await swept('logins')).removed() == [name]
    for label_, name_ in (('', name), ('logins', 'ws-unknown-agent'), ('logins', 'other-container')):
        assert not (await swept(label_, name_)).removed()


async def test_grant_sweep_leaves_the_container_when_the_grants_cannot_be_verified(svc):
    async def unreachable(agent):
        raise ConnectionError('CloudStack unreachable')

    svc.shell_secrets = unreachable
    conn = SweepConn({'ws-' + AGENT: 'abc,logins'})
    await shell_tunnel.retire_withdrawn(svc, conn)
    assert not conn.removed()


def run_attach(tmp_path, stubs, stdin=''):
    """The hub's fixed command in a container stand-in: stub programs first on PATH, an empty home."""
    for name, body in stubs.items():
        (tmp_path / name).write_text('#!/bin/sh\n' + body + '\n')
        (tmp_path / name).chmod(0o755)
    return subprocess.run(['bash', '-c', shell_image.ATTACH], input=stdin, capture_output=True, text=True, timeout=30,
                          env={'PATH': f'{tmp_path}:/usr/bin:/bin', 'HOME': str(tmp_path)})


@pytest.mark.skipif(shutil.which('dirigentenstab-terminal') is not None, reason='running inside an agent shell')
def test_attach_falls_back_to_a_plain_shell_with_a_hint_on_an_older_image(tmp_path):
    old = run_attach(tmp_path, {}, 'echo plain-shell-runs\n')
    assert 'shell image is outdated' in old.stdout and old.stdout.count('\n') >= 2 and 'plain-shell-runs' in old.stdout
    new = run_attach(tmp_path, {'dirigentenstab-terminal': 'echo attached'})
    assert new.stdout.strip() == 'attached'


def test_attach_script_detaches_earlier_clients_before_it_attaches_the_one_session(tmp_path):
    log = tmp_path / 'calls'
    for name in ('pkill', 'pgrep', 'zellij'):
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n' + ('exit 1\n' if name == 'pgrep' else ''))
        (tmp_path / name).chmod(0o755)
    subprocess.run(['sh', str(terminal_script(tmp_path))], check=True, timeout=30, env={'PATH': f'{tmp_path}:/usr/bin:/bin'})
    calls = log.read_text().splitlines()
    client = '^zellij --config /etc/dirigentenstab/zellij.kdl attach '
    assert calls[0] == f'pkill -HUP -f {client}' and calls[1] == f'pgrep -f {client}'
    assert calls[-1] == 'zellij --config /etc/dirigentenstab/zellij.kdl attach --create dirigentenstab'


def terminal_script(tmp_path):
    """The attach script with its lock and pid file in the test's own directory."""
    script = tmp_path / 'dirigentenstab-terminal'
    text = (IMAGE_DIR / 'dirigentenstab-terminal').read_text()
    script.write_text(text.replace('run=/tmp/dirigentenstab-terminal ', f'run={tmp_path}/run '))
    return script


def test_attaches_take_turns_and_end_the_one_that_has_not_become_zellij_yet(tmp_path):
    # pgrep and pkill find nothing: only the lock and the recorded pid can end the earlier attach. (No exec in the
    # zellij stub: its command line must keep naming zellij.kdl, as zellij's does.)
    for name, body in (('pkill', 'exit 1'), ('pgrep', 'exit 1'), ('zellij', 'sleep 10')):
        (tmp_path / name).write_text(f'#!/bin/sh\n{body}\n')
        (tmp_path / name).chmod(0o755)
    script = terminal_script(tmp_path)
    env = {'PATH': f'{tmp_path}:/usr/bin:/bin'}
    attaches = [subprocess.Popen(['sh', str(script)], env=env) for _ in range(8)]
    try:
        deadline = time.monotonic() + 20
        while sum(p.poll() is None for p in attaches) > 1 and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        running = [p for p in attaches if p.poll() is None]
        assert [p.pid for p in running] == [int((tmp_path / 'run.pid').read_text())]
    finally:
        for p in attaches:
            p.kill()
            p.wait()
    # The lock went with its holders: the next attach does not wait for it.
    assert subprocess.run(['flock', '-n', str(tmp_path / 'run.lock'), 'true']).returncode == 0


def test_image_pins_verified_zellij_and_its_config_takes_nothing_from_the_programs_inside():
    dockerfile = (IMAGE_DIR / 'Dockerfile').read_text()
    assert 'releases/download/v0.46.1/zellij-no-web-$arch-unknown-linux-musl.tar.gz' in dockerfile
    assert 'sha256sum -c -' in dockerfile and 'tmux' not in dockerfile and 'procps' in dockerfile
    for arch in ('x86_64', 'aarch64'):
        assert re.search(arch + r'\) sum=[0-9a-f]{64} ;;', dockerfile)
    config = (IMAGE_DIR / 'zellij.kdl').read_text()
    for line in ('default_mode "locked"', 'keybinds clear-defaults=true {\n}', 'session_serialization false',
                 'on_force_close "detach"', 'scroll_mode_sync false', 'show_startup_tips false', 'show_release_notes false',
                 'default_layout "zellij-layout"', 'layout_dir "/etc/dirigentenstab"'):
        assert line in config
    layout = (IMAGE_DIR / 'zellij-layout.kdl').read_text()
    assert 'plugin' not in layout and 'close_on_exit=true' in layout and 'action write 0' in layout
    assert 'LANG=C.UTF-8' in dockerfile
    skill = (Path(__file__).parent.parent / 'dirigentenstab' / 'skills' / 'agent-shell-host.md').read_text()
    for name in ('dirigentenstab-terminal', 'zellij.kdl', 'zellij-layout.kdl'):
        assert name in skill  # the setup downloads the build context file by file
