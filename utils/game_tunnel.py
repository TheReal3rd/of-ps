"""Game-only WireGuard split tunnel.

The game keeps using plain HTTP and TCP. When the tunnel is on, those ports
bind the WireGuard address and each player reaches them through a localhost
hop. Client AllowedIPs is only that address, so other programs keep the
normal route.

Keys live in data/tunnel/ (gitignored). server_options.json holds the on/off
switch and the public endpoint only.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any

from utils import server_options

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
TUNNEL_DIR = Path(os.environ.get("OF_TUNNEL_DIR") or (ROOT / "data" / "tunnel"))
STATE_PATH = TUNNEL_DIR / "state.json"
SERVER_CONF_PATH = TUNNEL_DIR / "wg0.conf"
CLIENTS_DIR = TUNNEL_DIR / "clients"
HOP_SOURCE = ROOT / "tools" / "game_tunnel_hop.py"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# Public TCP port for first contact. Game ports stay on the tunnel address.
ENROLL_PORT = 21001
_MAX_PEERS = 512
_enroll_lock = threading.Lock()


def settings() -> dict[str, Any]:
    cfg = dict(server_options.game_tunnel())
    # The launcher sets OF_GAME_TUNNEL=0 for local play without touching the saved flag.
    if os.environ.get("OF_GAME_TUNNEL", "").strip() == "0":
        cfg["enabled"] = False
    return cfg


def enabled() -> bool:
    return bool(settings().get("enabled", False))


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _load_state() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return {"server_private_key": "", "server_public_key": "", "peers": []}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"server_private_key": "", "server_public_key": "", "peers": []}
    if not isinstance(data, dict):
        return {"server_private_key": "", "server_public_key": "", "peers": []}
    peers = data.get("peers")
    if not isinstance(peers, list):
        data["peers"] = []
    return data


def _save_state(state: dict[str, Any]) -> None:
    _write_private(STATE_PATH, json.dumps(state, indent=2) + "\n")


def wg_keypair() -> tuple[str, str]:
    """Return (private_b64, public_b64) WireGuard keys."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    key = X25519PrivateKey.generate()
    raw_priv = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    raw_pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return (
        base64.b64encode(raw_priv).decode("ascii"),
        base64.b64encode(raw_pub).decode("ascii"),
    )


def _network(cfg: dict[str, Any]) -> ipaddress.IPv4Network:
    raw = str(cfg.get("network") or "10.66.0.0/24")
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        net = ipaddress.ip_network("10.66.0.0/24")
    if not isinstance(net, ipaddress.IPv4Network):
        net = ipaddress.ip_network("10.66.0.0/24")
    return net


def _listen_ip(cfg: dict[str, Any]) -> ipaddress.IPv4Address:
    net = _network(cfg)
    try:
        ip = ipaddress.ip_address(str(cfg.get("listen_ip") or ""))
    except ValueError:
        ip = next(net.hosts())
    if (
        not isinstance(ip, ipaddress.IPv4Address)
        or ip not in net
        or ip == net.network_address
        or ip == net.broadcast_address
        or ip.is_unspecified
    ):
        ip = next(net.hosts())
    return ip


def _address_is_local(ip: str) -> bool:
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((ip, 0))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def ensure_server_keys() -> dict[str, Any]:
    state = _load_state()
    if state.get("server_private_key") and state.get("server_public_key"):
        return state
    priv, pub = wg_keypair()
    state["server_private_key"] = priv
    state["server_public_key"] = pub
    state.setdefault("peers", [])
    _save_state(state)
    return state


def _next_peer_ip(cfg: dict[str, Any], peers: list[dict[str, Any]]) -> str:
    net = _network(cfg)
    used = {_listen_ip(cfg)}
    for peer in peers:
        try:
            used.add(ipaddress.ip_address(str(peer.get("ip") or "")))
        except ValueError:
            continue
    for host in net.hosts():
        if host not in used:
            return str(host)
    raise RuntimeError("No free address left in the tunnel network")


def _check_name(name: str) -> str:
    cleaned = str(name or "").strip()
    if not _NAME_RE.match(cleaned):
        raise ValueError(
            "Player name must be 1-32 letters, digits, '_' or '-', starting with a letter or digit"
        )
    return cleaned


def _check_endpoint(host: str) -> str:
    endpoint = str(host or "").strip()
    if not endpoint or any(ch in endpoint for ch in " /\\"):
        raise ValueError("Set the dedicated server's public host or IP first")
    try:
        ipaddress.ip_address(endpoint)
        return endpoint
    except ValueError:
        pass
    if not re.match(r"^[A-Za-z0-9.-]{1,253}$", endpoint):
        raise ValueError("Public endpoint must be a hostname or IP address")
    return endpoint


def set_enabled(on: bool) -> None:
    server_options.set_flat("GAME_TUNNEL_ENABLED", bool(on))


def set_endpoint(host: str) -> str:
    endpoint = _check_endpoint(host)
    server_options.set_flat("GAME_TUNNEL_ENDPOINT", endpoint)
    return endpoint


def server_conf_text(state: dict[str, Any] | None = None) -> str:
    cfg = settings()
    state = state if state is not None else _load_state()
    listen = _listen_ip(cfg)
    net = _network(cfg)
    lines = [
        "# of-ps game tunnel. Peer routes are only each player's tunnel address.",
        "# sudo wg-quick up " + str(SERVER_CONF_PATH),
        "# sudo wg-quick down " + str(SERVER_CONF_PATH),
        "[Interface]",
        f"PrivateKey = {state.get('server_private_key') or ''}",
        f"Address = {listen}/{net.prefixlen}",
        f"ListenPort = {int(cfg.get('wg_port') or 51820)}",
        "",
    ]
    for peer in state.get("peers") or []:
        if not isinstance(peer, dict):
            continue
        lines.extend(
            [
                f"# {peer.get('name')}",
                "[Peer]",
                f"PublicKey = {peer.get('public_key') or ''}",
                f"AllowedIPs = {peer.get('ip')}/32",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def client_conf_text(peer: dict[str, Any]) -> str:
    cfg = settings()
    state = _load_state()
    listen = _listen_ip(cfg)
    endpoint = _check_endpoint(str(cfg.get("public_endpoint") or ""))
    port = int(cfg.get("wg_port") or 51820)
    # /32 of the game server only. Never a default route.
    allowed = f"{listen}/32"
    if allowed.startswith("0.0.0.0"):
        raise RuntimeError("Refusing a tunnel route that would catch all traffic")
    return "\n".join(
        [
            "# Split tunnel. Only the game server address is routed here.",
            "# Other programs keep the normal internet route.",
            "# sudo wg-quick up ./wg.conf",
            "# python hop.py",
            "[Interface]",
            f"PrivateKey = {peer.get('private_key') or ''}",
            f"Address = {peer.get('ip')}/32",
            "",
            "[Peer]",
            f"PublicKey = {state.get('server_public_key') or ''}",
            f"Endpoint = {endpoint}:{port}",
            f"AllowedIPs = {allowed}",
            "PersistentKeepalive = 25",
            "",
        ]
    )


def client_hop_config() -> dict[str, Any]:
    cfg = settings()
    from config import Config

    return {
        "enabled": True,
        "listen_ip": "127.0.0.1",
        "http_port": int(Config.HTTP_PORT),
        "game_port": int(Config.GAME_SERVER_PORT),
        "target_ip": str(_listen_ip(cfg)),
    }


def refresh_server_conf() -> Path | None:
    state = _load_state()
    if not state.get("server_private_key"):
        return None
    _write_private(SERVER_CONF_PATH, server_conf_text(state))
    return SERVER_CONF_PATH


def export_player(name: str) -> Path:
    cleaned = _check_name(name)
    state = _load_state()
    peer = next(
        (
            p
            for p in state.get("peers") or []
            if isinstance(p, dict) and p.get("name") == cleaned
        ),
        None,
    )
    if peer is None:
        raise KeyError(cleaned)
    folder = CLIENTS_DIR / cleaned
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    _write_private(folder / "wg.conf", client_conf_text(peer))
    hop_cfg = client_hop_config()
    (folder / "client_tunnel.json").write_text(
        json.dumps(hop_cfg, indent=2) + "\n", encoding="utf-8"
    )
    if HOP_SOURCE.is_file():
        shutil.copyfile(HOP_SOURCE, folder / "hop.py")
        os.chmod(folder / "hop.py", stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return folder


def add_player(name: str) -> Path:
    cleaned = _check_name(name)
    cfg = settings()
    _check_endpoint(str(cfg.get("public_endpoint") or ""))
    state = ensure_server_keys()
    peers = [p for p in state.get("peers") or [] if isinstance(p, dict)]
    if any(p.get("name") == cleaned for p in peers):
        raise ValueError(f"Player '{cleaned}' already has a tunnel key")
    priv, pub = wg_keypair()
    peers.append(
        {
            "name": cleaned,
            "ip": _next_peer_ip(cfg, peers),
            "private_key": priv,
            "public_key": pub,
        }
    )
    state["peers"] = peers
    _save_state(state)
    refresh_server_conf()
    return export_player(cleaned)


def canonical_public_key(value: str) -> str:
    """Accept a WireGuard public key and return its standard base64 form."""
    import base64

    text = str(value or "").strip()
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        raw = base64.b64decode(text + pad, validate=True)
    except Exception as exc:
        raise ValueError("public_key must be a WireGuard public key") from exc
    if len(raw) != 32:
        raise ValueError("public_key must be a WireGuard public key")
    return base64.b64encode(raw).decode("ascii")


def _peer_name_for_key(public_key: str) -> str:
    import hashlib

    digest = hashlib.sha256(public_key.encode("ascii")).hexdigest()[:10]
    return f"c{digest}"


def _wg_set_peer(public_key: str, ip: str) -> None:
    """Add one peer to the running interface. Does not change the default route."""
    iface = SERVER_CONF_PATH.stem
    cmd = ["wg", "set", iface, "peer", public_key, "allowed-ips", f"{ip}/32"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError("wireguard-tools is not installed on the server") from exc
    if proc.returncode != 0:
        proc = subprocess.run(
            ["sudo", "-n", *cmd], capture_output=True, text=True, check=False
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            "The server could not add this player to WireGuard. "
            "Allow the server user to run wg set without a password. "
            + detail
        )


def _endpoint_for_client(cfg: dict[str, Any], seen_host: str = "") -> str:
    """Address a player’s WireGuard should dial.

    The address that accepted the enroll connection wins. A saved endpoint is
    only used when the player reached this process through loopback.
    """
    seen = str(seen_host or "").strip().split("%")[0]
    if seen.startswith("[") and "]" in seen:
        seen = seen[1 : seen.index("]")]
    saved = str(cfg.get("public_endpoint") or "").strip()
    if seen not in ("", "127.0.0.1", "localhost", "0.0.0.0", "::1"):
        return _check_endpoint(seen)
    if saved:
        return _check_endpoint(saved)
    raise ValueError("Set the public endpoint before players can join")


def enroll_client(public_key: str, seen_host: str = "", *, apply_live: bool = True) -> dict[str, Any]:
    """Register a client public key and return the non-secret tunnel settings.

    The client's private key is never sent or stored. Repeating the same public
    key returns the same tunnel address.
    """
    from config import Config

    key = canonical_public_key(public_key)
    cfg = settings()
    if not cfg.get("enabled"):
        raise RuntimeError("Game tunnel is off on this server")
    listen = str(_listen_ip(cfg))
    endpoint = _endpoint_for_client(cfg, seen_host)
    with _enroll_lock:
        state = ensure_server_keys()
        peers = [p for p in state.get("peers") or [] if isinstance(p, dict)]
        peer = next((p for p in peers if p.get("public_key") == key), None)
        if peer is None:
            if len(peers) >= _MAX_PEERS:
                raise RuntimeError("The server is not accepting more tunnel peers")
            peer = {
                "name": _peer_name_for_key(key),
                "ip": _next_peer_ip(cfg, peers),
                "private_key": "",
                "public_key": key,
            }
            peers.append(peer)
            state["peers"] = peers
            _save_state(state)
            refresh_server_conf()
        if apply_live:
            _wg_set_peer(key, str(peer["ip"]))
    return {
        "server_public_key": state.get("server_public_key") or "",
        "endpoint": endpoint,
        "wg_port": int(cfg.get("wg_port") or 51820),
        "client_ip": str(peer["ip"]),
        "server_tunnel_ip": listen,
        "http_port": int(Config.HTTP_PORT),
        "game_port": int(Config.GAME_SERVER_PORT),
    }


def client_conf_for_enrollment(private_key: str, info: dict[str, Any]) -> str:
    """Build a split-tunnel client config. AllowedIPs is only the game server."""
    allowed = f"{info.get('server_tunnel_ip')}/32"
    if not private_key or allowed.startswith("0.0.0.0") or allowed.startswith("/"):
        raise RuntimeError("Refusing a tunnel route that would catch all traffic")
    return "\n".join(
        [
            "# Split tunnel fetched at join. Only the game server address is routed here.",
            "[Interface]",
            f"PrivateKey = {private_key}",
            f"Address = {info.get('client_ip')}/32",
            "",
            "[Peer]",
            f"PublicKey = {info.get('server_public_key')}",
            f"Endpoint = {info.get('endpoint')}:{int(info.get('wg_port') or 51820)}",
            f"AllowedIPs = {allowed}",
            "PersistentKeepalive = 25",
            "",
        ]
    )


def start_enroll_listener() -> None:
    """Serve only the enroll request on the public port. Game ports stay on the tunnel."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from utils import login_security

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/api/tunnel/enroll":
                self._send(404, {"ok": False, "error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length < 0 or length > 4096:
                self._send(413, {"ok": False, "error": "Request is too large"})
                return
            client_ip = self.client_address[0]
            allowed, retry = login_security.rate_limit_ok("tunnel_enroll", client_ip)
            if not allowed:
                self._send(429, {"ok": False, "error": f"Try again in {retry}s"})
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send(400, {"ok": False, "error": "Expected JSON"})
                return
            if not isinstance(payload, dict):
                self._send(400, {"ok": False, "error": "Expected JSON"})
                return
            arrived = ""
            try:
                arrived = str(self.connection.getsockname()[0])
            except OSError:
                arrived = ""
            host = arrived or str(self.headers.get("Host") or "").split(":")[0].strip()
            try:
                info = enroll_client(str(payload.get("public_key") or ""), host)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except RuntimeError as exc:
                logger.warning("tunnel enroll failed: %s", exc)
                self._send(503, {"ok": False, "error": str(exc)})
                return
            logger.info("tunnel enroll %s -> %s", client_ip, info.get("client_ip"))
            self._send(200, {"ok": True, **info})

        def do_GET(self):  # noqa: N802
            self._send(404, {"ok": False, "error": "Not found"})

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            logger.debug("tunnel enroll " + fmt, *args)

    server = ThreadingHTTPServer(("0.0.0.0", ENROLL_PORT), Handler)
    threading.Thread(
        target=server.serve_forever, name="tunnel-enroll", daemon=True
    ).start()
    logger.info(
        "Tunnel enroll listening on 0.0.0.0:%s. Players fetch a tunnel on join. "
        "Game ports stay on the tunnel address.",
        ENROLL_PORT,
    )


def remove_player(name: str) -> None:
    cleaned = _check_name(name)
    state = _load_state()
    peers = [
        p
        for p in state.get("peers") or []
        if isinstance(p, dict) and p.get("name") != cleaned
    ]
    state["peers"] = peers
    _save_state(state)
    refresh_server_conf()
    folder = CLIENTS_DIR / cleaned
    if folder.exists():
        shutil.rmtree(folder)


def init_server() -> Path:
    ensure_server_keys()
    path = refresh_server_conf()
    if path is None:
        raise RuntimeError("Could not write the server tunnel config")
    return path


def apply_runtime() -> None:
    """Point listen and advertised addresses. Call before the servers bind.

    Enabled: game ports bind the tunnel address and the client is told to use
    127.0.0.1. Disabled: leave the existing all-interface listen and OF_GATE_IP.
    """
    from config import Config

    cfg = settings()
    if not cfg.get("enabled"):
        logger.info("Game tunnel off. Listening on %s", Config.HTTP_HOST)
        return
    listen = str(_listen_ip(cfg))
    if listen in ("0.0.0.0", "::"):
        raise SystemExit("Game tunnel is on, but the listen address is every interface")
    if not _address_is_local(listen):
        raise SystemExit(
            "Game tunnel is on, but "
            f"{listen} is not on this machine. "
            f"Bring up {SERVER_CONF_PATH} with wg-quick, or turn the tunnel off."
        )
    Config.HTTP_HOST = listen
    Config.GAME_SERVER_IP = listen
    Config.GAME_SERVER_GADGET_IP = "127.0.0.1"
    Config.RES_URL = f"http://127.0.0.1:{Config.HTTP_PORT}/Resources"
    logger.info(
        "Game tunnel on. Ports bind %s. Players dial 127.0.0.1 through the local hop.",
        listen,
    )


def status_text() -> str:
    cfg = settings()
    state = _load_state()
    peers = [p for p in state.get("peers") or [] if isinstance(p, dict)]
    lines = [
        f"enabled: {bool(cfg.get('enabled'))}",
        f"listen_ip: {_listen_ip(cfg)}",
        f"client_hop: 127.0.0.1",
        f"public_endpoint: {cfg.get('public_endpoint') or '(unset)'}",
        f"wg_port: {cfg.get('wg_port')}",
        f"server_key: {'yes' if state.get('server_public_key') else 'no'}",
        f"peers: {len(peers)}",
    ]
    for peer in peers:
        lines.append(f"  {peer.get('name')} {peer.get('ip')}")
    if SERVER_CONF_PATH.is_file():
        lines.append(f"server_conf: {SERVER_CONF_PATH}")
    return "\n".join(lines) + "\n"
