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
from concurrent.futures import ThreadPoolExecutor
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


# One player opens an HTTP stream and a game stream. Both share a relay group
# instead of receiving their own threads. 200 players is the planned cap.
_PLAYER_CAPACITY = int(os.environ.get("OF_PLAYER_CAPACITY", "200"))
_MAX_STREAMS = _PLAYER_CAPACITY * 2
_GROUP_COUNT = max(1, int(os.environ.get("OF_RELAY_GROUPS", "8")))
_HANDSHAKE_WORKERS = max(1, int(os.environ.get("OF_RELAY_HANDSHAKES", "8")))
_active_streams = 0
_active_lock = threading.Lock()


def _acquire_stream() -> bool:
    global _active_streams
    with _active_lock:
        if _active_streams >= _MAX_STREAMS:
            return False
        _active_streams += 1
        return True


def _release_stream() -> None:
    global _active_streams
    with _active_lock:
        _active_streams = max(0, _active_streams - 1)


class _Stream:
    __slots__ = (
        "tls",
        "remote",
        "to_remote",
        "to_tls",
        "tls_read",
        "remote_read",
    )

    def __init__(self, tls: ssl.SSLSocket, remote: socket.socket) -> None:
        self.tls = tls
        self.remote = remote
        self.to_remote = bytearray()
        self.to_tls = bytearray()
        self.tls_read = True
        self.remote_read = True

    def finished(self) -> bool:
        return (
            not self.tls_read
            and not self.to_tls
            and not self.remote_read
            and not self.to_remote
        )


class _RelayGroup:
    """One thread copies bytes for many players."""

    def __init__(self, index: int) -> None:
        self.index = index
        self.streams: list[_Stream] = []
        self.lock = threading.Lock()
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        threading.Thread(
            target=self._run, daemon=True, name=f"relay-group-{index}"
        ).start()

    def add(self, stream: _Stream) -> None:
        with self.lock:
            self.streams.append(stream)
        try:
            self.wake_w.send(b"\0")
        except OSError:
            pass

    def _run(self) -> None:
        while True:
            with self.lock:
                streams = list(self.streams)
            readable_set = [self.wake_r]
            writable_set = []
            for stream in streams:
                if stream.tls_read:
                    readable_set.append(stream.tls)
                if stream.to_tls:
                    writable_set.append(stream.tls)
                if stream.remote_read:
                    readable_set.append(stream.remote)
                if stream.to_remote:
                    writable_set.append(stream.remote)
            try:
                readable, writable, _ = select.select(readable_set, writable_set, [], 1.0)
            except (OSError, ValueError):
                for stream in streams:
                    stream.tls_read = False
                    stream.remote_read = False
                    stream.to_tls.clear()
                    stream.to_remote.clear()
                self._drop_closed(streams)
                continue
            if self.wake_r in readable:
                try:
                    self.wake_r.recv(65536)
                except OSError:
                    pass
            for stream in streams:
                try:
                    self._pump(stream, readable, writable)
                except OSError:
                    stream.tls_read = False
                    stream.remote_read = False
                    stream.to_tls.clear()
                    stream.to_remote.clear()
            self._drop_closed(streams)

    def _pump(self, stream: _Stream, readable, writable) -> None:
        if stream.tls in readable and stream.tls_read:
            self._read_tls(stream)
        if stream.remote in readable and stream.remote_read:
            self._read_plain(stream)
        if stream.tls in writable and stream.to_tls:
            self._write_tls(stream)
        if stream.remote in writable and stream.to_remote:
            self._write_plain(stream)

    def _read_tls(self, stream: _Stream) -> None:
        try:
            chunk = stream.tls.recv(65536)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return
        if not chunk:
            stream.tls_read = False
            self._half_close(stream.remote)
            return
        stream.to_remote.extend(chunk)

    def _read_plain(self, stream: _Stream) -> None:
        try:
            chunk = stream.remote.recv(65536)
        except BlockingIOError:
            return
        if not chunk:
            stream.remote_read = False
            self._half_close(stream.tls)
            return
        stream.to_tls.extend(chunk)

    def _write_tls(self, stream: _Stream) -> None:
        try:
            sent = stream.tls.send(stream.to_tls)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return
        if sent:
            del stream.to_tls[:sent]
        if not stream.remote_read and not stream.to_tls:
            self._half_close(stream.tls)

    def _write_plain(self, stream: _Stream) -> None:
        try:
            sent = stream.remote.send(stream.to_remote)
        except BlockingIOError:
            return
        if sent:
            del stream.to_remote[:sent]
        if not stream.tls_read and not stream.to_remote:
            self._half_close(stream.remote)

    def _half_close(self, sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _drop_closed(self, streams: list[_Stream]) -> None:
        done = [stream for stream in streams if stream.finished()]
        if not done:
            return
        with self.lock:
            for stream in done:
                if stream in self.streams:
                    self.streams.remove(stream)
        for stream in done:
            for sock in (stream.tls, stream.remote):
                try:
                    sock.close()
                except OSError:
                    pass
            _release_stream()


def _least_loaded(groups: list[_RelayGroup]) -> _RelayGroup:
    def size(group: _RelayGroup) -> int:
        with group.lock:
            return len(group.streams)

    return min(groups, key=size)


def _handshake(
    client: socket.socket,
    ctx: ssl.SSLContext,
    http_addr: tuple[str, int],
    game_addr: tuple[str, int],
    groups: list[_RelayGroup],
) -> None:
    try:
        client.settimeout(10)
        tls = ctx.wrap_socket(client, server_side=True)
        tls.settimeout(8)
        role = tls.recv(1)
    except (ssl.SSLError, OSError) as exc:
        logger.debug("Game relay handshake closed: %s", exc)
        try:
            client.close()
        except OSError:
            pass
        _release_stream()
        return
    if role == b"P":
        try:
            tls.sendall(b"OK")
        except OSError:
            pass
        tls.close()
        _release_stream()
        return
    if role == b"H":
        target = http_addr
    elif role == b"G":
        target = game_addr
    else:
        tls.close()
        _release_stream()
        return
    try:
        remote = socket.create_connection(target, timeout=5)
    except OSError:
        logger.warning("relay cannot reach %s:%s", target[0], target[1])
        tls.close()
        _release_stream()
        return
    remote.settimeout(None)
    remote.setblocking(False)
    tls.setblocking(False)
    try:
        remote.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    _least_loaded(groups).add(_Stream(tls, remote))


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
        groups = [_RelayGroup(index) for index in range(_GROUP_COUNT)]
        handshakes = ThreadPoolExecutor(
            max_workers=_HANDSHAKE_WORKERS, thread_name_prefix="relay-hs"
        )
        logger.info(
            "Game relay TLS on 0.0.0.0:%s -> http %s:%s, game %s:%s. "
            "%s players share %s relay groups. Fingerprint %s",
            RELAY_PORT,
            http_addr[0],
            http_addr[1],
            game_addr[0],
            game_addr[1],
            _PLAYER_CAPACITY,
            _GROUP_COUNT,
            fingerprint(cert),
        )
        while True:
            try:
                client, _addr = server.accept()
            except OSError:
                break
            if not _acquire_stream():
                logger.warning("Game relay is full (%s streams)", _MAX_STREAMS)
                try:
                    client.close()
                except OSError:
                    pass
                continue
            handshakes.submit(_handshake, client, ctx, http_addr, game_addr, groups)

    threading.Thread(target=_serve, name="game-relay", daemon=True).start()
