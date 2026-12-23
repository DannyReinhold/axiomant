"""Browser MCP administration. Only public names/status/tool names leave the server."""
from dataclasses import replace
import ipaddress
import re
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException

from .config import MCPServerConfig, _expand_env, _ENV_VAR_RE
from .config_io import add_mcp_server_to_file, remove_mcp_server_from_file, set_mcp_server_enabled
from .mcp_manager import MCPManager


def inventory(ws):
    states = ws.mcp.public_status() if ws.mcp else {}
    tools = ws.mcp.tool_map if ws.mcp else {}
    return dict(disabled=ws.cfg.mcp_disabled, stdio=ws.allow_stdio, servers=[
        dict(name=s.name, transport='http' if s.url else 'stdio', enabled=s.enabled,
             status=states.get(s.name, 'not started') if s.enabled else 'disabled',
             tools=sorted(tool for name, tool in tools.values() if name == s.name))
        for s in ws.cfg.mcp_servers])


def _pairs(text, http):
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_-]*', key):
            raise ValueError('Use one NAME=value per line')
        if http and key.lower() in ('host', 'content-length', 'transfer-encoding', 'connection'):
            raise ValueError('Reserved HTTP header')
        if any(k.lower() == key.lower() for k in result):
            raise ValueError('Duplicate key')
        result[key] = value.strip()
    return result


def _expand(text):
    # Web-supplied templates must not forward unrelated process secrets.
    if any(not key.startswith('AXIOMANT_MCP_') for key in _ENV_VAR_RE.findall(text)):
        raise ValueError('Only ${AXIOMANT_MCP_...} variables may be referenced here')
    result = _expand_env(text)
    if '${' in result or any(ord(c) < 32 or ord(c) == 127 for c in result):
        raise ValueError('Unset variable or invalid control character')
    return result


def _new_server(name, body):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', name):
        raise ValueError('Use 1-48 letters, digits, underscores or hyphens for the name')
    target = body.get('value', '').strip()
    if not target or '${' in target or any(ord(c) < 32 or ord(c) == 127 for c in target):
        raise ValueError('Enter a literal URL or executable')
    http = body.get('transport') == 'http'
    pairs = _pairs(body.get('pairs', ''), http)
    token = body.get('token', '').strip()
    if http and token:
        if any(k.lower() == 'authorization' for k in pairs):
            raise ValueError('Use either the API key field or an Authorization header, not both')
        # Keep padding characters and environment references intact in TOML.
        token = re.sub(r'^(?:authorization\s*[:=]\s*)?bearer +', '', token, flags=re.I)
        if not token or any(c.isspace() for c in token):
            raise ValueError('Enter only the token, or use custom headers for other authentication')
        pairs['Authorization'] = 'Bearer ' + token
    live_pairs = {k: _expand(v) for k, v in pairs.items()}
    if http:
        url = urlsplit(target)
        if (not url.hostname or url.username is not None or url.fragment or '\\' in target
                or not target.startswith(('http://', 'https://')) or any(c.isspace() for c in target)):
            raise ValueError('Enter an HTTP(S) MCP endpoint without embedded credentials')
        if url.scheme == 'http':
            try:
                local = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                local = url.hostname == 'localhost'
            if not local:
                raise ValueError('Use HTTPS for remote servers (HTTP is only for loopback)')
        raw = MCPServerConfig(name=name, url=target, headers=pairs)
        return raw, replace(raw, headers=live_pairs)
    if body.get('transport') != 'stdio':
        raise ValueError('Choose HTTP or stdio')
    args = body.get('args', '').splitlines()
    raw = MCPServerConfig(name=name, command=target, args=args, env=pairs)
    return raw, replace(raw, args=[_expand(v) for v in args], env=live_pairs)


def manage_mcp(ws, body):
    cfg = ws.cfg
    if cfg.mcp_disabled:
        raise HTTPException(403, 'MCP disabled by --no-mcp')
    if ws.turns:
        raise HTTPException(409, 'Wait for the current turn to finish')
    action, name = body.get('action'), body.get('id', '')
    old = next((s for s in cfg.mcp_servers if s.name == name), None)
    if action == 'add':
        if old:
            raise ValueError('Name already registered')
        raw, server = _new_server(name, body)
    elif old and action in ('enable', 'disable', 'remove', 'reconnect'):
        if action == 'reconnect' and not old.enabled:
            raise ValueError('Enable this connector first')
        server = replace(old, enabled=action in ('enable', 'reconnect'))
    else:
        raise ValueError('Unknown connector or action')
    if server.enabled and not server.url and not ws.allow_stdio:
        raise HTTPException(403, 'Starting local programs requires --allow-stdio-mcp')
    try:
        if action == 'add':
            add_mcp_server_to_file(cfg.config_path, raw)
        elif action == 'remove':
            if not remove_mcp_server_from_file(cfg.config_path, name):
                raise HTTPException(409, 'Connector no longer in the config file')
        elif action != 'reconnect':
            if not set_mcp_server_enabled(cfg.config_path, name, server.enabled):
                raise HTTPException(409, 'Connector no longer in the config file')
    except (ValueError, OSError) as exc:
        raise HTTPException(409, 'Cannot save connector. Check the name and server config.') from exc
    if old:
        cfg.mcp_servers.remove(old)
    if action != 'remove':
        cfg.mcp_servers.append(server)
    if ws.mcp:
        ws.mcp.update_server(server)
    elif server.enabled:
        ws.mcp = MCPManager(cfg.mcp_servers, call_timeout=cfg.mcp_call_timeout)
        ws.mcp.start(connect_timeout=cfg.mcp_connect_timeout, wait=False)
    return inventory(ws)
