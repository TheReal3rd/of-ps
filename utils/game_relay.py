"""Encrypted landing between a player's PC and this server.

The game keeps talking to 127.0.0.1. A landing process on that PC opens TLS
to this port and carries the HTTP and game streams. The open web only sees
the TLS port.
"""
from __future__ import annotations

import hashlib
import logging
import os
import select
import socket
import ssl
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

RELAY_PORT = int(os.environ.get("OF_RELAY_PORT", "21011"))
_CERT_DIR = Path(__file__).resolve().parents[1] / "data" / "relay"


def _backend_host(host: str) -> str:
    if host in ("", "0.0.0.0", "::"):
        return "127.0.0.1"
    return host


def ensure_cert(directory: Path | None = None) -> tuple[Path, Path]:
    directory = directory or _CERT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    cert = directory / "cert.pem"
    key = directory / "key.pem"
    if cert.is_file() and key.is_file() and cert.stat().st_size > 0 and key.stat().st_size > 0:
        return cert, key
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "3650",
            "-subj",
            "/CN=of-ps-relay",
        ],
        check=True,
        capture_output=True,
    )
    try:
        os.chmod(key, 0o600)
    except OSError:
        pass
    return cert, key


def fingerprint(cert_path: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
    return hashlib.sha256(der).hexdigest()


def _tls_call(tls: ssl.SSLSocket, ssl_lock: threading.Lock, send: bytes | None):
    """One SSL read or write. The lock is released while the socket is waited on.

    A read and a write must not run on the same SSL object together. Doing that
    on the external relay repeated game packets until the client disconnected.
    Local play never opens this TLS socket, which is why it did not loop.
    """
    while True:
        try:
            with ssl_lock:
                if send is None:
                    return tls.recv(65536)
                return tls.send(send)
        except ssl.SSLWantReadError:
            select.select([tls], [], [], 1.0)
        except ssl.SSLWantWriteError:
            select.select([], [tls], [], 1.0)


def _tls_sendall(tls: ssl.SSLSocket, chunk: bytes, ssl_lock: threading.Lock) -> None:
    view = memoryview(chunk)
    while len(view):
        sent = _tls_call(tls, ssl_lock, bytes(view))
        if not sent:
            raise ConnectionError("tls send closed")
        view = view[sent:]


def _pipe(src: socket.socket, dst: socket.socket, state: dict, src_is_tls: bool) -> None:
    """Copy one direction and only half-close when it ends."""
    tls: ssl.SSLSocket = state["tls"]
    ssl_lock: threading.Lock = state["ssl_lock"]
    try:
        while True:
            chunk = _tls_call(tls, ssl_lock, None) if src_is_tls else src.recv(65536)
            if not chunk:
                break
            if src_is_tls:
                dst.sendall(chunk)
            else:
                _tls_sendall(tls, chunk, ssl_lock)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        with state["lock"]:
            state["done"] += 1
            last = state["done"] >= 2
        if last:
            for sock in state["socks"]:
                try:
                    sock.close()
                except OSError:
                    pass


def _handle(tls: ssl.SSLSocket, http_addr: tuple[str, int], game_addr: tuple[str, int]) -> None:
    tls.settimeout(8)
    try:
        role = tls.recv(1)
    except OSError:
        tls.close()
        return
    tls.settimeout(None)
    if role == b"P":
        try:
            tls.sendall(b"OK")
        except OSError:
            pass
        tls.close()
        return
    if role == b"H":
        target = http_addr
    elif role == b"G":
        target = game_addr
    else:
        tls.close()
        return
    try:
        remote = socket.create_connection(target, timeout=5)
    except OSError:
        logger.warning("relay cannot reach %s:%s", target[0], target[1])
        tls.close()
        return
    remote.settimeout(None)
    tls.setblocking(False)
    state = {
        "lock": threading.Lock(),
        "done": 0,
        "socks": (tls, remote),
        "tls": tls,
        "ssl_lock": threading.Lock(),
    }
    threading.Thread(target=_pipe, args=(tls, remote, state, True), daemon=True).start()
    threading.Thread(target=_pipe, args=(remote, tls, state, False), daemon=True).start()


def start() -> None:
    """Listen on the public TLS port and forward to the local game ports."""
    from config import Config

    try:
        cert, key = ensure_cert()
    except (OSError, subprocess.CalledProcessError) as exc:
        logger.error("Game relay certificate was not created: %s", exc)
        return
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    http_addr = (_backend_host(Config.HTTP_HOST), int(Config.HTTP_PORT))
    game_addr = (_backend_host(Config.GAME_SERVER_IP), int(Config.GAME_SERVER_PORT))

    def _serve() -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("0.0.0.0", RELAY_PORT))
        except OSError as exc:
            logger.error("Game relay cannot listen on 0.0.0.0:%s: %s", RELAY_PORT, exc)
            server.close()
            return
        server.listen(128)
        logger.info(
            "Game relay TLS on 0.0.0.0:%s -> http %s:%s, game %s:%s. Fingerprint %s",
            RELAY_PORT,
            http_addr[0],
            http_addr[1],
            game_addr[0],
            game_addr[1],
            fingerprint(cert),
        )
        while True:
            try:
                client, _addr = server.accept()
            except OSError:
                break
            try:
                tls = ctx.wrap_socket(client, server_side=True)
            except ssl.SSLError:
                client.close()
                continue
            threading.Thread(
                target=_handle, args=(tls, http_addr, game_addr), daemon=True
            ).start()

    threading.Thread(target=_serve, name="game-relay", daemon=True).start()
