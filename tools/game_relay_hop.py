#!/usr/bin/env python3
"""Local landing for the game.

Listens on 127.0.0.1 and carries those connections to the real server inside
TLS. Other programs are unchanged. The server certificate is pinned on first
use in ~/.config/of-ps/relay-pins.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import socket
import ssl
import sys
import threading
from pathlib import Path

PIN_PATH = Path.home() / ".config" / "of-ps" / "relay-pins.json"
PHOTO_CACHE = Path.home() / ".config" / "of-ps" / "photo-cache"
_CACHE_LIMIT = 32 * 1024 * 1024


def _pipe(left: socket.socket, right: socket.socket) -> None:
    try:
        while True:
            chunk = left.recv(65536)
            if not chunk:
                break
            right.sendall(chunk)
    except OSError:
        pass
    finally:
        for sock in (left, right):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def _pins() -> dict:
    if not PIN_PATH.is_file():
        return {}
    try:
        data = json.loads(PIN_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _check_pin(host: str, port: int, der: bytes) -> None:
    digest = hashlib.sha256(der).hexdigest()
    key = f"{host}:{port}"
    pins = _pins()
    saved = str(pins.get(key) or "")
    if not saved:
        pins[key] = digest
        PIN_PATH.parent.mkdir(parents=True, exist_ok=True)
        PIN_PATH.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")
        print(f"Pinned {key} {digest}", flush=True)
        return
    if saved != digest:
        raise ssl.SSLError(f"Certificate for {key} changed. Refusing the connection.")


def _dial(host: str, port: int, role: bytes) -> ssl.SSLSocket:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    raw = socket.create_connection((host, port), timeout=8)
    tls = ctx.wrap_socket(raw)
    der = tls.getpeercert(binary_form=True)
    if not der:
        tls.close()
        raise ssl.SSLError(f"No certificate from {host}:{port}")
    _check_pin(host, port, der)
    tls.settimeout(None)
    tls.sendall(role)
    return tls


def probe(host: str, port: int) -> None:
    tls = _dial(host, port, b"P")
    try:
        tls.settimeout(8)
        reply = tls.recv(2)
    finally:
        tls.close()
    if reply != b"OK":
        raise SystemExit(f"{host}:{port} did not answer the encrypted landing")


def _is_photo_path(path: str) -> bool:
    clean = path.split("?", 1)[0]
    return clean.startswith("/cn_prod_main/")


def _cache_path(host: str, url_path: str) -> Path | None:
    clean = url_path.split("?", 1)[0]
    if not _is_photo_path(clean) or ".." in Path(clean).parts:
        return None
    return PHOTO_CACHE / host / clean.lstrip("/")


def _cache_read(host: str, url_path: str) -> tuple[bytes, str] | None:
    path = _cache_path(host, url_path)
    if path is None or not path.is_file():
        return None
    kind = "application/octet-stream"
    note = path.with_suffix(path.suffix + ".type")
    if note.is_file():
        kind = note.read_text(encoding="utf-8").strip() or kind
    return path.read_bytes(), kind


def _cache_write(host: str, url_path: str, body: bytes, kind: str) -> None:
    path = _cache_path(host, url_path)
    if path is None or len(body) > _CACHE_LIMIT:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    path.with_suffix(path.suffix + ".type").write_text(kind or "application/octet-stream", encoding="utf-8")


def _http_bytes(status: int, kind: str, body: bytes, head_only: bool) -> bytes:
    head = (
        f"HTTP/1.1 {status} OK\r\n"
        f"Content-Type: {kind}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: public, max-age=86400\r\n"
        "Connection: keep-alive\r\n"
        "\r\n"
    ).encode()
    if head_only:
        return head
    return head + body


class _Reader:
    def __init__(self, sock: socket.socket, buf: bytes = b"") -> None:
        self.sock = sock
        self.buf = bytearray(buf)

    def _fill(self) -> bool:
        chunk = self.sock.recv(65536)
        if not chunk:
            return False
        self.buf += chunk
        return True

    def line(self) -> bytes:
        while b"\r\n" not in self.buf:
            if len(self.buf) > 65536 or not self._fill():
                raise OSError("truncated chunked body")
        idx = self.buf.index(b"\r\n")
        out = bytes(self.buf[:idx])
        del self.buf[: idx + 2]
        return out

    def exact(self, need: int) -> bytes:
        while len(self.buf) < need:
            if not self._fill():
                raise OSError("truncated body")
        out = bytes(self.buf[:need])
        del self.buf[:need]
        return out

    def rest(self) -> bytes:
        while self._fill():
            pass
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _read_chunked(reader: _Reader) -> bytes:
    body = bytearray()
    while True:
        size = int(reader.line().split(b";", 1)[0].strip() or b"0", 16)
        if size == 0:
            while reader.line():
                pass
            return bytes(body)
        body += reader.exact(size)
        reader.line()


def _read_http_message(
    sock: socket.socket, response_to: str | None = None
) -> tuple[str, dict[str, str], bytes, bytes] | None:
    """Read one request, or one response when ``response_to`` holds the request method.

    Responses are re-framed with Content-Length so the game connection stays usable.
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(8192)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > 1024 * 1024:
            return None
    head, rest = buf.split(b"\r\n\r\n", 1)
    text = head.decode("iso-8859-1", errors="replace")
    lines = text.split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()

    reader = _Reader(sock, rest)
    chunked = "chunked" in headers.get("transfer-encoding", "").lower()
    length_text = headers.get("content-length")
    no_body = False
    if response_to is not None:
        parts = lines[0].split(" ")
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        no_body = response_to == "HEAD" or code in (204, 304) or 100 <= code < 200

    if no_body:
        body = b""
    elif chunked:
        body = _read_chunked(reader)
    elif length_text is not None:
        body = reader.exact(int(length_text or "0"))
    elif response_to is not None:
        body = reader.rest()
    else:
        body = b""

    if not (chunked or (response_to is not None and length_text is None and not no_body)):
        return lines[0], headers, body, head + b"\r\n\r\n" + body

    kept = [
        line
        for line in lines[1:]
        if line.split(":", 1)[0].strip().lower() not in ("transfer-encoding", "content-length")
    ]
    kept.append(f"Content-Length: {len(body)}")
    headers.pop("transfer-encoding", None)
    headers["content-length"] = str(len(body))
    new_head = "\r\n".join([lines[0], *kept]).encode("iso-8859-1", errors="replace")
    return lines[0], headers, body, new_head + b"\r\n\r\n" + body


def _http_client(client: socket.socket, host: str, relay_port: int) -> None:
    """Serve photo GETs from this PC when they were fetched once already."""
    client.settimeout(30)
    try:
        while True:
            message = _read_http_message(client)
            if message is None:
                break
            start, headers, _body, raw = message
            parts = start.split(" ")
            if len(parts) < 2:
                break
            method, url_path = parts[0].upper(), parts[1]
            cached = _cache_read(host, url_path) if method in ("GET", "HEAD") else None
            if cached is not None:
                payload, kind = cached
                client.sendall(_http_bytes(200, kind, payload, method == "HEAD"))
            else:
                tls = _dial(host, relay_port, b"H")
                try:
                    tls.sendall(raw)
                    remote = _read_http_message(tls, response_to=method)
                finally:
                    tls.close()
                if remote is None:
                    break
                status_line, resp_headers, resp_body, resp_raw = remote
                code = status_line.split(" ")[1] if " " in status_line else ""
                if method == "GET" and code == "200" and _is_photo_path(url_path):
                    _cache_write(
                        host,
                        url_path,
                        resp_body,
                        resp_headers.get("content-type", "application/octet-stream"),
                    )
                client.sendall(resp_raw)
            if headers.get("connection", "").lower() == "close":
                break
    except OSError as exc:
        print(f"Photo cache: {exc}", file=sys.stderr, flush=True)
    finally:
        try:
            client.close()
        except OSError:
            pass


def _serve(
    listen: tuple[str, int],
    host: str,
    relay_port: int,
    role: bytes,
    stop: threading.Event,
    failed: threading.Event,
) -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(listen)
    except OSError as exc:
        print(f"Local landing cannot listen on {listen[0]}:{listen[1]}: {exc}", file=sys.stderr)
        failed.set()
        server.close()
        return
    server.listen(128)
    server.settimeout(0.5)
    try:
        while not stop.is_set():
            try:
                client, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if role == b"H":
                threading.Thread(
                    target=_http_client, args=(client, host, relay_port), daemon=True
                ).start()
                continue
            try:
                remote = _dial(host, relay_port, role)
            except OSError as exc:
                print(f"Landing to {host}:{relay_port} failed: {exc}", file=sys.stderr, flush=True)
                client.close()
                continue
            threading.Thread(target=_pipe, args=(client, remote), daemon=True).start()
            threading.Thread(target=_pipe, args=(remote, client), daemon=True).start()
    finally:
        server.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--relay-port", type=int, default=21011)
    parser.add_argument("--http-port", type=int, default=21000)
    parser.add_argument("--game-port", type=int, default=11033)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    if args.probe:
        probe(args.host, args.relay_port)
        print(f"Relay OK {args.host}:{args.relay_port}")
        return 0
    stop = threading.Event()
    failed = threading.Event()
    threading.Thread(
        target=_serve,
        args=(("127.0.0.1", args.http_port), args.host, args.relay_port, b"H", stop, failed),
        daemon=True,
    ).start()
    threading.Thread(
        target=_serve,
        args=(("127.0.0.1", args.game_port), args.host, args.relay_port, b"G", stop, failed),
        daemon=True,
    ).start()
    if failed.wait(2):
        return 1
    print(
        f"Local landing 127.0.0.1:{args.http_port} and :{args.game_port} "
        f"-> {args.host}:{args.relay_port}",
        flush=True,
    )
    try:
        while not failed.is_set():
            stop.wait(0.5)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
