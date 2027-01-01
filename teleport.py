#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run UniFi Teleport headless, with WiFiman Desktop's daemon and without the app.

  teleport run                 start the daemon and keep the tunnel up (the container's command)
  teleport pair <invite-link>  pair with a site, replacing any existing pairing, and connect
  teleport status [--quiet]    show the connection; exits 0 only when connected
"""

import argparse
import asyncio
import datetime
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import uuid

import aiohttp
import watchfiles

DATA_DIR = '/data'
PACKAGE_VERSION = f'{DATA_DIR}/package.version'  # what's installed in DAEMON_DIR
DOWNLOAD_DIR = f'{DATA_DIR}/.download'
DAEMON_DIR = f'{DATA_DIR}/wifiman-desktop'    # what /usr/lib/wifiman-desktop points to
STATE_FILE = f'{DAEMON_DIR}/service.json'      # the daemon's state, including the pairing
LIVE_STATE_FILE = '/dev/shm/wifiman-desktop/service.json'  # where the daemon writes it, in memory
MACHINE_ID = f'{DATA_DIR}/machine-id'
SHARE_DIR = '/usr/share/teleport-headless'
PATCH_DIR = f'{SHARE_DIR}/teleport-mtu-fix/patches'
LAN_ROUTES_FILE = '/etc/wifiman-desktop/lan-routes'
AUTH_SOCKET = '/var/run/wifiman-desktop.sock'
API_URL = 'http://127.0.0.1:63150'
INTERFACE_PREFIX = 'wgwfm'

CHECK_INTERVAL = 10
READY_TIMEOUT = 120
MAX_RETRY_DELAY = 300
PAIR_CONNECT_TIMEOUT = 120
ESTABLISHED = 'connection.state.established'
UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
# What the daemon logs for each connections request, which we send while not
# connected, left out of `docker logs` where it would be noise.
ROUTINE_LOG_LINE_RE = re.compile(
    r'\S+ INFO: (Getting teleport connections|SSO enabled: false|Checking encryption(, OK\.)?'
    r'|Teleport\.Connections with timeout: .*|Found \d+ consoles|console: .*)\n')


class Error(Exception):
    pass


def log(message):
    print(f'teleport-headless: {message}', flush=True)


def read_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


# Talking to the daemon

class Daemon:
    """Client for the daemon's local API; use with `async with`."""

    def __init__(self):
        self.token = None
        self.session = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(API_URL, headers={
            'X-Wifiman-Client': '1',
            'Origin': 'tauri://localhost',
        })
        return self

    async def __aexit__(self, *exc):
        await self.session.close()

    async def get_token(self):
        # The daemon writes a token to every client of its auth socket and then
        # closes the connection. It only does so for seat0's active user, which
        # our loginctl stand-in reports as root.
        data = b''
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_unix_connection(AUTH_SOCKET)
            try:
                data = await reader.read()
            except ConnectionResetError:
                pass
            finally:
                writer.close()
        token = data.decode().strip()
        if not re.fullmatch(r'[0-9a-f]{64}', token):
            raise Error('the daemon refused to hand out an API token')
        return token

    async def request(self, method, path, body=None, timeout=90):
        for attempt in range(2):
            if not self.token:
                self.token = await self.get_token()
            headers = {'Authorization': f'Bearer {self.token}'}
            payload = None
            if body is not None:
                headers['Content-Type'] = 'text/plain;charset=UTF-8'
                payload = json.dumps(body)
            try:
                async with self.session.request(method, path, data=payload, headers=headers,
                                                timeout=aiohttp.ClientTimeout(total=timeout)) as response:
                    status = response.status
                    data = await response.read()
            except (aiohttp.ClientError, TimeoutError) as e:
                raise Error(f'{method} {path}: {e or type(e).__name__}') from e
            if status == 401 and attempt == 0:
                self.token = None
                continue
            try:
                result = json.loads(data)
            except ValueError:
                result = None
            if status != 200:
                error = result.get('error') if isinstance(result, dict) else None
                raise Error(error or f'{method} {path}: HTTP {status}')
            return result

    async def consoles(self):
        return await self.request('POST', '/teleport/connections', {}) or []

    async def status(self):
        return await self.request('GET', '/teleport/connection/status')

    async def add(self, secret):
        return await self.request('POST', '/teleport/consoles/add', {'InvitationSecret': secret})

    async def remove(self, secrets):
        return await self.request('POST', '/teleport/consoles/remove', {'InvitationSecrets': secrets})

    async def on(self, secret):
        return await self.request('POST', '/teleport/on', {'InvitationSecret': secret})

    async def off(self, secret):
        # The daemon gives up after 15 s (SERVICE_TELEPORT_OFF_TIMEOUT), so
        # this waits a little longer for its answer.
        return await self.request('POST', '/teleport/off', {'InvitationSecret': secret}, timeout=20)

    async def wait_until_ready(self):
        deadline = time.monotonic() + READY_TIMEOUT
        while True:
            try:
                return await self.status()
            except (OSError, Error) as e:
                if time.monotonic() > deadline:
                    raise Error(f'the daemon did not become ready: {e}')
            await asyncio.sleep(1)


# Preparing the container

def install_package(version, patches_commit):
    """Install WiFiman Desktop's daemon, unless this version, with these patches, already is."""
    installed = f'{version} {patches_commit}'
    if read_file(PACKAGE_VERSION) == installed:
        return
    url = f'https://desktop.wifiman.com/wifiman-desktop-{version}-amd64.deb'
    log(f'Downloading WiFiman Desktop {version} from {url}')
    # Whatever an interrupted installation left behind.
    shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
    os.makedirs(DOWNLOAD_DIR)
    deb = f'{DOWNLOAD_DIR}/wifiman-desktop.deb'
    with urllib.request.urlopen(url, timeout=60) as response, open(deb, 'wb') as f:
        shutil.copyfileobj(response, f)
    subprocess.run(['dpkg-deb', '-x', deb, f'{DOWNLOAD_DIR}/root'], check=True)
    package_dir = f'{DOWNLOAD_DIR}/root/usr/lib/wifiman-desktop'
    # wg-quick only uses wireguard-go without the WireGuard kernel module, which
    # the host must have.
    os.remove(f'{package_dir}/wireguard-go')
    # Under emulation, qemu can't do the kernel calls wg needs, so use the
    # image's native one.
    os.remove(f'{package_dir}/wg')
    os.symlink('/usr/bin/wg', f'{package_dir}/wg')
    for patch in sorted(os.listdir(PATCH_DIR)):
        if patch.endswith('.patch'):
            result = subprocess.run(
                ['patch', '--batch', '--no-backup-if-mismatch', '-p1', '-d', package_dir, '-i', f'{PATCH_DIR}/{patch}'],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if result.returncode != 0:
                raise Error(f'{patch} does not apply to this version of wg-quick:\n{result.stdout}')
    # The daemon keeps its state next to its binaries, so move the files there
    # one by one. Without the version file, an interrupted installation is
    # redone on the next start, so only write it once everything is on disk.
    if os.path.exists(PACKAGE_VERSION):
        os.remove(PACKAGE_VERSION)
    os.makedirs(DAEMON_DIR, exist_ok=True)
    for name in os.listdir(package_dir):
        os.replace(f'{package_dir}/{name}', f'{DAEMON_DIR}/{name}')
    shutil.rmtree(DOWNLOAD_DIR)
    # Where earlier versions of this image kept the unpatched files.
    shutil.rmtree(f'{DATA_DIR}/package', ignore_errors=True)
    os.sync()
    with open(PACKAGE_VERSION, 'w') as f:
        f.write(installed + '\n')
    log(f'Installed WiFiman Desktop {version}')


def ensure_machine_id():
    # The daemon refuses to start without a machine ID, and its stored secrets
    # depend on it, so it must stay the same across restarts.
    if not read_file(MACHINE_ID):
        with open(MACHINE_ID, 'w') as f:
            f.write(uuid.uuid4().hex + '\n')


def read_state(path):
    """Read a state file of the daemon; return {} if it's missing or broken."""
    try:
        state = json.loads(read_file(path))
    except (TypeError, ValueError):  # missing or broken
        return {}
    return state if isinstance(state, dict) else {}


def write_state(state):
    """Replace the saved state, such that a power cut leaves either the old or the new one."""
    temporary = f'{STATE_FILE}.new'
    with open(temporary, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, STATE_FILE)
    directory = os.open(DAEMON_DIR, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def redirect_state():
    """Make the daemon write its state to memory; only pairing saves it.

    While connected, the daemon rewrites its state every 2 s, for the traffic
    counters, which would wear out an SD card. It loads the state from next to
    its binary, but writes it to the path that the state itself has.
    """
    os.makedirs(os.path.dirname(LIVE_STATE_FILE), mode=0o700, exist_ok=True)
    state = read_state(STATE_FILE)
    if state.get('savePath') != LIVE_STATE_FILE:
        write_state({**state, 'savePath': LIVE_STATE_FILE})


def save_state():
    state = read_state(LIVE_STATE_FILE)
    if not state:
        raise Error("the daemon's state is missing, so the pairing will be lost on restart")
    write_state(state)


def write_lan_routes():
    routes = []
    for item in os.environ.get('LAN_ROUTES', '').replace(',', ' ').split():
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise Error(f'LAN_ROUTES: {item!r} is not a network like 192.168.1.0/24')
        # The firewall rules are iptables rules, which only cover IPv4.
        if network.version != 4:
            raise Error(f'LAN_ROUTES: {item!r} is not an IPv4 network, and only IPv4 is supported')
        routes.append(str(network))
    os.makedirs(os.path.dirname(LAN_ROUTES_FILE), exist_ok=True)
    with open(LAN_ROUTES_FILE, 'w') as f:
        f.write('# Written from LAN_ROUTES on start. Without routes, all traffic uses the tunnel.\n')
        f.writelines(route + '\n' for route in routes)
    log(f'Routing through the tunnel: {", ".join(routes) if routes else "all traffic"}')
    return routes


def tunnel_interfaces():
    return [name for name in os.listdir('/sys/class/net') if name.startswith(INTERFACE_PREFIX)]


def remove_stale_interfaces():
    for name in tunnel_interfaces():
        log(f'Removing leftover tunnel interface {name}')
        subprocess.run(['ip', 'link', 'del', name])


def add_iptables_rule(table, chain, *rule):
    exists = subprocess.run(['iptables', '-t', table, '-C', chain, *rule],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if not exists:
        subprocess.run(['iptables', '-t', table, '-A', chain, *rule], check=True)


def setup_firewall(routes):
    # Only ever send this container's own traffic for LAN_ROUTES through the
    # tunnel. If the site were also reachable another way (e.g. through
    # another VPN on the host), connection setup could choose that path, and
    # the tunnel's routes would then send the tunnel's own packets into itself.
    for route in routes:
        add_iptables_rule('filter', 'OUTPUT', '-d', route, '!', '-o', f'{INTERFACE_PREFIX}+',
                          '-j', 'REJECT', '--reject-with', 'icmp-net-unreachable')


def setup_forwarding():
    """Let other devices use the tunnel, with this container as their gateway."""
    rules = [
        # While the tunnel is down, other devices' traffic would go back to
        # the router, which sends it here again. Only replies to them may
        # leave any other way than through the tunnel.
        ('filter', 'FORWARD', '-m', 'conntrack', '--ctdir', 'REPLY', '-j', 'ACCEPT'),
        ('filter', 'FORWARD', '!', '-o', f'{INTERFACE_PREFIX}+',
         '-j', 'REJECT', '--reject-with', 'icmp-net-unreachable'),
        # The site only accepts the tunnel's own address, so other devices'
        # traffic has to look like it comes from this container.
        ('nat', 'POSTROUTING', '-o', f'{INTERFACE_PREFIX}+', '-j', 'MASQUERADE'),
        # Path MTU discovery doesn't work through the tunnel, so make TCP
        # connections use segments that fit.
        ('mangle', 'FORWARD', '-o', f'{INTERFACE_PREFIX}+', '-p', 'tcp',
         '--tcp-flags', 'SYN,RST', 'SYN', '-j', 'TCPMSS', '--clamp-mss-to-pmtu'),
    ]
    for rule in rules:
        add_iptables_rule(*rule)
    # Forget connections from before these rules. They'd never be masqueraded,
    # so they wouldn't work through the tunnel for as long as they're in use.
    result = subprocess.run(['conntrack', '-F'], capture_output=True, text=True)
    if result.returncode != 0:
        log(f'Forgetting earlier connections failed: {result.stderr.strip()}')
    if read_file('/proc/sys/net/ipv4/ip_forward') != '1':
        log('IP forwarding is off, so only this container can use the tunnel '
            '(set the net.ipv4.ip_forward=1 sysctl to route for other devices)')


class LogCopier:
    """Copies the daemon's log file to stdout, so that it shows up in `docker logs`."""

    def __init__(self, path):
        self.path = path
        self.file = None
        # Skip what was logged before this start.
        self.open(skip_existing=True)

    def open(self, skip_existing=False):
        """Open the file if it's new, or was truncated; return whether it exists."""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return False
        # The daemon truncates its log once a day.
        if (self.file is None or st.st_ino != os.fstat(self.file.fileno()).st_ino
                or st.st_size < self.file.tell()):
            if self.file:
                self.file.close()
            self.file = open(self.path, errors='replace')
            if skip_existing:
                self.file.seek(0, os.SEEK_END)
        return True

    def copy(self):
        if not self.open():
            return
        while line := self.file.readline():
            if line.strip() and not ROUTINE_LOG_LINE_RE.fullmatch(line):
                sys.stdout.write(line)
        sys.stdout.flush()

    async def follow(self):
        # Watching the directory also notices the file being created.
        async for _ in watchfiles.awatch(os.path.dirname(self.path), recursive=False,
                                         watch_filter=lambda change, path: path == self.path):
            self.copy()


class Tunnel:
    """Keeps the tunnel to the paired site up."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.secret = None
        self.told_unpaired = False
        self.retry_at = 0
        self.retry_delay = CHECK_INTERVAL

    async def keep_up(self):
        await self.daemon.wait_until_ready()
        log('Daemon is ready')
        while True:
            try:
                await self.check()
            except (OSError, Error) as e:
                log(f'Checking the connection failed: {e}')
            await asyncio.sleep(CHECK_INTERVAL)

    async def check(self):
        status = await self.daemon.status()
        connected = status.get('state') == ESTABLISHED
        if connected and status.get('invitationSecret') == self.secret:
            # Still connected. Only otherwise ask for the pairing, for which the
            # daemon logs a dozen lines.
            self.retry_delay = CHECK_INTERVAL
            return
        consoles = await self.daemon.consoles()
        if not consoles:
            if not self.told_unpaired:
                log('Not paired: run `teleport pair <invite-link>`')
                self.told_unpaired = True
            self.secret = None
            return
        self.told_unpaired = False
        console = consoles[0]
        if console['invitationSecret'] != self.secret:
            # Newly paired: connect now, without an earlier backoff.
            self.secret = console['invitationSecret']
            self.retry_at = 0
            self.retry_delay = CHECK_INTERVAL
        if connected:
            return
        if time.monotonic() < self.retry_at:
            return
        log(f'Connecting to {describe_console(console)}')
        try:
            state = (await self.daemon.on(self.secret)).get('state')
        except Error as e:
            state = str(e)
        if state == ESTABLISHED:
            log('Connected')
            return
        log(f'Connecting failed ({state}), retrying in {self.retry_delay} s')
        self.retry_at = time.monotonic() + self.retry_delay
        self.retry_delay = min(self.retry_delay * 2, MAX_RETRY_DELAY)


# Commands

def cmd_run(args):
    # First, so that installing also flushes it to disk, before anything is paired.
    ensure_machine_id()
    install_package(os.environ['WIFIMAN_VERSION'], os.environ['TELEPORT_MTU_FIX_COMMIT'])
    redirect_state()
    routes = write_lan_routes()
    remove_stale_interfaces()
    setup_firewall(routes)
    setup_forwarding()
    # The daemon stops the tunnel unless `ps` finds a process named
    # wifiman-desktop (the UI). Natively, the daemon (wifiman-desktopd, cut to
    # 15 characters) finds itself, but under emulation, it may be named after
    # the emulator. So take that name for this process, which runs as long as
    # the daemon.
    with open('/proc/self/comm', 'w') as f:
        f.write('wifiman-desktop')
    return asyncio.run(run_daemon())


async def run_daemon():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    log_copier = LogCopier(f'{DAEMON_DIR}/wifiman-desktop.log')
    following = asyncio.create_task(log_copier.follow())
    command = [f'{DAEMON_DIR}/wifiman-desktopd']
    if platform.machine() != 'x86_64':
        command.insert(0, 'qemu-x86_64')
    process = await asyncio.create_subprocess_exec(*command, cwd='/')

    async with Daemon() as daemon:
        tunnel = Tunnel(daemon)
        keeping = asyncio.create_task(tunnel.keep_up())
        stopping = asyncio.create_task(stop.wait())
        exiting = asyncio.create_task(process.wait())
        await asyncio.wait({keeping, stopping, exiting}, return_when=asyncio.FIRST_COMPLETED)

        # Whatever finished first, stop the rest, including a connection
        # attempt in progress.
        error = None
        if keeping.done():
            error = keeping.exception()
        keeping.cancel()
        stopping.cancel()
        await asyncio.gather(keeping, stopping, return_exceptions=True)
        if exiting.done():
            error = Error(f'the daemon exited with status {process.returncode}')
        else:
            if stop.is_set():
                log('Stopping')
            if tunnel.secret:
                try:
                    await daemon.off(tunnel.secret)
                except (OSError, Error) as e:
                    log(f'Disconnecting failed: {e}')
            process.terminate()
            await asyncio.wait({exiting}, timeout=5)
            if not exiting.done():
                process.kill()
                await exiting

    following.cancel()
    await asyncio.gather(following, return_exceptions=True)
    log_copier.copy()
    if error:
        raise error
    return 0


def cmd_pair(args):
    match = UUID_RE.search(args.invite)
    if not match:
        raise Error('expected an invite link like https://teleport.ui.link/<id>')
    return asyncio.run(pair(match.group(0).lower()))


async def pair(secret):
    async with Daemon() as daemon:
        # On the first start, WiFiman Desktop is downloaded first.
        print('Waiting for the daemon...', flush=True)
        await daemon.wait_until_ready()
        old = [c['invitationSecret'] for c in await daemon.consoles() if c['invitationSecret'] != secret]
        if old:
            try:
                await daemon.off(old[0])
            except Error:
                pass
        try:
            console = (await daemon.add(secret)).get('console') or {}
        except Error as e:
            if str(e) in ('TELEPORT_INVALID_LINK', 'TELEPORT_INVALID_SECRET'):
                raise Error(f'{e}: invite links work only once, and expire; create a new one in UniFi') from e
            raise
        # Right away, since the invite link can't be used again.
        save_state()
        print(f'Paired with {describe_console(console)}')
        if old:
            await daemon.remove(old)
            save_state()
            print('Removed the previous pairing')
        # `teleport run` connects: when both ask the daemon to connect at once,
        # it cancels both.
        print('Connecting...', flush=True)
        deadline = time.monotonic() + PAIR_CONNECT_TIMEOUT
        while time.monotonic() < deadline:
            status = await daemon.status()
            if status.get('invitationSecret') == secret and status.get('state') == ESTABLISHED:
                print('Connected')
                return 0
            await asyncio.sleep(2)
    print('Not connected yet: it keeps trying in the background. See `teleport status` and the container log.')
    return 0


def describe_console(console):
    name = console.get('name') or 'unknown site'
    return f'{name} ({console["model"]})' if console.get('model') else name


def format_bytes(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1000 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1000


async def get_status(with_consoles):
    async with Daemon() as daemon:
        return await daemon.status(), await daemon.consoles() if with_consoles else []


def ip_json(*args):
    return json.loads(subprocess.run(['ip', '-j', *args], capture_output=True, text=True, check=True).stdout)


def cmd_status(args):
    try:
        # The healthcheck only needs the state.
        status, consoles = asyncio.run(get_status(not args.quiet))
    except (OSError, Error) as e:
        if not args.quiet:
            print(f'The daemon is not reachable: {e}')
        return 2
    connected = status.get('state') == ESTABLISHED
    if args.quiet:
        return 0 if connected else 1
    if not consoles:
        print('Not paired: run `teleport pair <invite-link>`')
        return 1
    print(f'Site:      {describe_console(consoles[0])}')
    state = (status.get('state') or 'unknown').rsplit('.', 1)[-1]
    since = status.get('stateChangedAt')
    if since:
        changed = datetime.datetime.fromtimestamp(since / 1000).astimezone()
        state += f' since {changed:%Y-%m-%d %H:%M:%S %Z}'
    print(f'State:     {state}')
    if connected:
        stats = status.get('statistics') or {}
        print(f'Traffic:   {format_bytes(stats.get("rx", 0))} received, {format_bytes(stats.get("tx", 0))} sent')
        for name in tunnel_interfaces():
            link, = ip_json('addr', 'show', 'dev', name)
            addresses = [f'{a["local"]}/{a["prefixlen"]}' for a in link['addr_info'] if a['family'] == 'inet']
            print(f'Interface: {name}, {" ".join(addresses)}, MTU {link["mtu"]}')
            routes = [route['dst'] for route in ip_json('-4', 'route', 'show', 'dev', name)]
            print(f'Routes:    {", ".join(routes) or "all traffic"}')
    return 0 if connected else 1


def main():
    parser = argparse.ArgumentParser(prog='teleport', description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('run', help='start the daemon and keep the tunnel up')
    pair = commands.add_parser('pair', help='pair with a site and connect')
    pair.add_argument('invite', help='the invite link from UniFi, or just its ID')
    status = commands.add_parser('status', help='show the connection')
    status.add_argument('--quiet', action='store_true', help='only set the exit status')
    args = parser.parse_args()
    try:
        return {'run': cmd_run, 'pair': cmd_pair, 'status': cmd_status}[args.command](args)
    except (Error, OSError, subprocess.CalledProcessError) as e:
        print(f'teleport: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
