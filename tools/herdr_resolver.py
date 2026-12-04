#!/usr/bin/env python3
"""Unified dual-track seat-address & environment resolver (Herdr TUI + hc 0.1.23).

Canonical copy lives in home-repo/skills/line-autopilot/scripts/herdr_resolver.py;
identical vendored copies live in personal-agent/chief/ and relay-lite/tools/.
Stdlib-only by design so standalone scripts on every host run without extra deps.
"""
from dataclasses import dataclass
import json
import os
import re
import shutil
import socket

DROP_ENV_RE = re.compile(
    r'^(HERDR_(PANE_ID|TAB_ID|WORKSPACE_ID|SOCKET_PATH|ENV|SESSION|BIN_PATH)|CLAUDE[A-Z_]*)$'
)
IDENTITY_ENV = ('HERDR_PANE_ID', 'HERDR_TAB_ID', 'HERDR_WORKSPACE_ID', 'HC_TERMINAL_ID')
CLAUDE_ENV_RE = re.compile(r'^CLAUDE[A-Z_]*$')
LAYOUT_DOC = 'herdr-app'
NO_SPACE = 'hc-none'


class ResolverError(RuntimeError):
    """Error raised by herdr_resolver RPC or safety checks."""

    def __init__(self, kind, message=None):
        super().__init__(message or kind)
        self.kind = kind


@dataclass(frozen=True)
class SeatEnv:
    runtime: str | None
    in_env: bool
    pane_id: str | None
    terminal_id: str | None
    tab_id: str | None
    workspace_id: str | None
    session: str
    socket_path: str | None
    bin_path: str


def bare_address(target):
    """Strip `hc-<space>:` prefix from a compat pane/tab ID, returning `tN` or raw target."""
    value = (target or '').strip()
    if value.startswith('hc-') and ':' in value:
        return value.rsplit(':', 1)[1]
    return value


def _supports_unix_hc():
    """Return True when this platform supports Unix-domain herdr-core sockets."""
    return os.name != 'nt' and hasattr(os, 'getuid') and hasattr(socket, 'AF_UNIX')


def resolve_socket_path(session='default', socket_path=None, env=None):
    """Resolve the herdr-core Unix socket path without starting a server."""
    if socket_path:
        return str(socket_path)
    if not _supports_unix_hc():
        return None
    source = os.environ if env is None else env
    active_session = source.get('HC_SESSION') or 'default'
    if session == active_session:
        for key in ('HC_SOCKET', 'HC_TERMINAL_SOCKET'):
            val = source.get(key)
            if val:
                return val
    runtime = source.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return os.path.join(runtime, 'herdr-core', f'{session}.sock')


def assert_safe_core_start(env=None):
    """T9 guard: refuse starting herdr-core from inside an active Claude env."""
    source = os.environ if env is None else env
    leaked = sorted(k for k in source if CLAUDE_ENV_RE.match(k) and source.get(k))
    if leaked:
        raise ResolverError(
            'unsafe_core_start',
            'unsafe-core-start: CLAUDE* present in env (' + ', '.join(leaked) + ')',
        )


def clean_child_env(env=None, *, for_launch=False):
    """Strip parent Herdr-TUI and Claude env vars while keeping XDG_* and HC_*.

    When `for_launch=True`, also inject DISABLE_AUTOUPDATER=1 (esc-304) so launched
    CLIs never self-install into shared ~/.local/bin paths.
    """
    source = os.environ if env is None else env
    cleaned = {k: v for k, v in source.items() if not DROP_ENV_RE.match(k)}
    if for_launch:
        cleaned['DISABLE_AUTOUPDATER'] = '1'
    return cleaned


def strip_identity_env(env=None):
    """Strip only seat-identity env vars so supervisors keep session/socket routing."""
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if k not in IDENTITY_ENV}


class HcRpcClient:
    """Line-delimited JSON-RPC 2.0 client over herdr-core's AF_UNIX socket."""

    def __init__(self, session='default', *, socket_path=None, timeout=8.0, env=None):
        self.session = session or 'default'
        self.socket_path = resolve_socket_path(self.session, socket_path, env=env)
        self.default_timeout = float(timeout)
        if not _supports_unix_hc() or not self.socket_path:
            raise ResolverError(
                'unavailable',
                f'herdr-core unix socket unsupported on this platform (session {self.session})',
            )
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.default_timeout)
        try:
            self.sock.connect(self.socket_path)
        except OSError as exc:
            self.sock.close()
            raise ResolverError('unavailable', f'herdr-core session {self.session}: {exc}') from exc
        self.file = self.sock.makefile('rwb')
        self.next_id = 0

    def call(self, method, params=None, timeout=None):
        self.next_id += 1
        req_id = self.next_id
        self.sock.settimeout(self.default_timeout if timeout is None else float(timeout))
        msg = {'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}
        try:
            self.file.write((json.dumps(msg) + '\n').encode('utf-8'))
            self.file.flush()
            while True:
                line = self.file.readline()
                if not line:
                    raise ResolverError('unavailable', 'herdr-core closed the connection')
                reply = json.loads(line.decode('utf-8'))
                if reply.get('id') != req_id:
                    continue
                if 'error' in reply:
                    err = reply['error']
                    kind = (err.get('data') or {}).get('kind') or 'error'
                    raise ResolverError(kind, err.get('message') or 'herdr-core RPC error')
                return reply.get('result')
        except socket.timeout as exc:
            raise TimeoutError(f'herdr-core RPC {method} timed out') from exc
        except OSError as exc:
            raise ResolverError('unavailable', f'herdr-core RPC {method} failed: {exc}') from exc

    def close(self):
        try:
            self.file.close()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def list_terminals_with_labels(
    session='default',
    *,
    socket_path=None,
    include_finished=False,
    client=None,
    env=None,
):
    """Query `terminal.list` RPC because `hc ls --json` omits labels (T11)."""
    owned = client is None
    rpc = client or HcRpcClient(session, socket_path=socket_path, env=env)
    try:
        res = rpc.call('terminal.list', {'all': bool(include_finished)})
        terminals = (res or {}).get('terminals')
        return list(terminals) if isinstance(terminals, list) else []
    finally:
        if owned:
            rpc.close()


def _layout_where(layout, addr):
    for sp in (layout or {}).get('spaces') or []:
        ws = f"hc-{sp.get('id')}"
        for tb in sp.get('tabs') or []:
            tab_id = f"{ws}:{tb.get('id')}"
            if addr in _terminals_in(tb.get('root')):
                return ws, tab_id
    return None, None


def _terminals_in(node):
    if not isinstance(node, dict):
        return
    content = node.get('content') or {}
    if isinstance(content, dict) and content.get('terminal'):
        yield content['terminal']
    for child in node.get('children') or []:
        yield from _terminals_in(child)


def resolve_seat(
    target=None,
    *,
    session='default',
    socket_path=None,
    line=None,
    role=None,
    client=None,
    terminals=None,
    env=None,
):
    """Resolve a live hc terminal by address, legacy_pane, name/label, or (line, role)."""
    if terminals is None:
        terminals = list_terminals_with_labels(
            session, socket_path=socket_path, client=client, env=env
        )
    live = [t for t in terminals if isinstance(t, dict) and t.get('state') == 'live']
    if target:
        raw = target.strip()
        bare = bare_address(raw)
        for t in live:
            if t.get('address') == bare:
                return t
        for t in live:
            if (t.get('labels') or {}).get('legacy_pane') == raw:
                return t
        for t in live:
            lbs = t.get('labels') or {}
            if t.get('name') == raw or lbs.get('name') == raw:
                return t
    if line and role:
        for t in live:
            lbs = t.get('labels') or {}
            if lbs.get('line') == line and lbs.get('role') == role:
                return t
    return None


def resolve_env(env=None, *, lookup_labels=False, socket_path=None, client=None):
    """Resolve caller seat identity and transport settings across TUI and hc 0.1.23."""
    source = os.environ if env is None else env
    tui_pane = source.get('HERDR_PANE_ID') or None
    hc_term = (source.get('HC_TERMINAL_ID') or '').strip() or None
    if hc_term and not tui_pane:
        session = source.get('HC_SESSION') or 'default'
        sock = socket_path or resolve_socket_path(session, env=source)
        bin_path = source.get('HC_BIN') or shutil.which('hc') or 'hc'
        ws_id = None
        tab_id = None
        pane_id = hc_term
        if (lookup_labels and _supports_unix_hc()) or client is not None:
            owned = client is None
            rpc = client or HcRpcClient(session, socket_path=sock, env=source)
            try:
                terminals = list_terminals_with_labels(session, client=rpc, env=source)
                term = resolve_seat(hc_term, terminals=terminals)
                labels = (term or {}).get('labels') or {}
                sp = labels.get('herdr.space') or labels.get('space')
                tb = labels.get('herdr.tab')
                if not sp:
                    try:
                        layout = (rpc.call('doc.get', {'name': LAYOUT_DOC}) or {}).get('value') or {}
                    except ResolverError:
                        layout = {}
                    ws_id, tab_id = _layout_where(layout, hc_term)
                if sp:
                    ws_id = sp if sp.startswith('hc-') else f'hc-{sp}'
                    tab_id = f'{ws_id}:{tb}' if tb else None
                if ws_id:
                    pane_id = f'{ws_id}:{hc_term}'
                else:
                    ws_id = NO_SPACE
                    pane_id = f'{NO_SPACE}:{hc_term}'
            finally:
                if owned:
                    rpc.close()
        return SeatEnv(
            runtime='hc',
            in_env=True,
            pane_id=pane_id,
            terminal_id=hc_term,
            tab_id=tab_id,
            workspace_id=ws_id,
            session=session,
            socket_path=sock,
            bin_path=bin_path,
        )

    if tui_pane or source.get('HERDR_ENV') == '1':
        ws_id = source.get('HERDR_WORKSPACE_ID') or None
        if not ws_id and tui_pane and ':' in tui_pane:
            ws_id = tui_pane.split(':', 1)[0]
        return SeatEnv(
            runtime='tui',
            in_env=True,
            pane_id=tui_pane,
            terminal_id=None,
            tab_id=source.get('HERDR_TAB_ID') or None,
            workspace_id=ws_id,
            session=source.get('HERDR_SESSION') or 'default',
            socket_path=source.get('HERDR_SOCKET_PATH') or None,
            bin_path=source.get('HERDR_BIN_PATH') or 'herdr',
        )

    return SeatEnv(
        runtime=None,
        in_env=False,
        pane_id=None,
        terminal_id=None,
        tab_id=None,
        workspace_id=None,
        session=source.get('HC_SESSION') or source.get('HERDR_SESSION') or 'default',
        socket_path=source.get('HC_SOCKET') or source.get('HC_TERMINAL_SOCKET') or source.get('HERDR_SOCKET_PATH') or None,
        bin_path=source.get('HERDR_BIN_PATH') or source.get('HC_BIN') or 'herdr',
    )


def herdr_bin(env=None, *, runtime=None):
    """Resolve the active CLI binary path (TUI `HERDR_BIN_PATH` or hc `HC_BIN`)."""
    source = os.environ if env is None else env
    if runtime == 'hc' or (runtime is None and (source.get('HC_TERMINAL_ID') or '').strip() and not source.get('HERDR_PANE_ID')):
        return source.get('HC_BIN') or shutil.which('hc') or 'hc'
    return source.get('HERDR_BIN_PATH') or 'herdr'


def herdr_cmd(machine=None, local_label='', local_session='', env=None):
    """Build the base TUI herdr argv prefix using resolved env + local session fallback."""
    source = os.environ if env is None else env
    where = ['--machine', machine] if machine and machine != '-' and machine != local_label else []
    if not where and not source.get('HERDR_SESSION') and local_session:
        where = ['--session', local_session]
    return [source.get('HERDR_BIN_PATH') or 'herdr', *where]
