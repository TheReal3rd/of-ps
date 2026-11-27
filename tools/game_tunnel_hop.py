#!/usr/bin/env python3
"""Local hop for the game ports only.

Listens on 127.0.0.1 and forwards the HTTP and game TCP ports to the tunnel
address. It does not change routes. Other programs are unaffected.

  python hop.py          # run when client_tunnel.json enabled is true
  python hop.py --on     # turn the hop on and run
  python hop.py --off    # turn the hop off and exit
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import sys
import threading
from pathlib import Path


def _config_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    return Path(__file__).resolve().with_name("client_tunnel.json")


def _load(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"Missing {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"{path} must be a JSON object")
    return data


def _save(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _loopback(value: str) -> str:
    try:
        ip = ipaddress.ip_address(str(value or "127.0.0.1"))
    except ValueError as exc:
        raise SystemExit("listen_ip must be 127.0.0.1") from exc
    if not ip.is_loopback or ip.version != 4:
        raise SystemExit("The hop only listens on 127.0.0.1")
    return str(ip)


def _target(value: str) -> str:
    try:
        ip = ipaddress.ip_address(str(value or ""))
    except ValueError as exc:
        raise SystemExit("target_ip must be the tunnel address") from exc
    if ip.is_unspecified or ip.is_multicast or ip.is_loopback:
        raise SystemExit("target_ip must be the game server's tunnel address")
    return str(ip)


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


def _serve(
    listen: tuple[str, int],
    target: tuple[str, int],
    stop: threading.Event,
    failed: threading.Event,
) -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(listen)
    except OSError as exc:
        print(
            f"Game hop cannot listen on {listen[0]}:{listen[1]}: {exc}",
            file=sys.stderr,
        )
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
            try:
                remote = socket.create_connection(target, timeout=10)
            except OSError:
                client.close()
                continue
            threading.Thread(target=_pipe, args=(client, remote), daemon=True).start()
            threading.Thread(target=_pipe, args=(remote, client), daemon=True).start()
    finally:
        server.close()


def run(data: dict) -> None:
    if not data.get("enabled"):
        print("Game hop is off. Start it with: python hop.py --on")
        return
    listen_ip = _loopback(str(data.get("listen_ip") or "127.0.0.1"))
    target_ip = _target(str(data.get("target_ip") or ""))
    http_port = int(data.get("http_port") or 21000)
    game_port = int(data.get("game_port") or 11033)
    stop = threading.Event()
    failed = threading.Event()
    threads = []
    for port in (http_port, game_port):
        thread = threading.Thread(
            target=_serve,
            args=((listen_ip, port), (target_ip, port), stop, failed),
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(timeout=0.2)
    if failed.is_set():
        stop.set()
        raise SystemExit(
            "Game hop failed to listen. Official update redirects would miss the server."
        )
    print(
        f"Game hop on {listen_ip}:{http_port} and :{game_port} -> {target_ip}. "
        "Other programs are unchanged."
    )
    try:
        while any(thread.is_alive() for thread in threads):
            for thread in threads:
                thread.join(timeout=0.5)
    except KeyboardInterrupt:
        stop.set()
        print("Game hop stopped.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Local hop for the game ports only")
    parser.add_argument("--config", help="Path to client_tunnel.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--on", action="store_true", help="Turn the hop on and run")
    mode.add_argument("--off", action="store_true", help="Turn the hop off and exit")
    args = parser.parse_args(argv)
    path = _config_path(args.config)
    data = _load(path)
    if args.off:
        data["enabled"] = False
        _save(path, data)
        print("Game hop off.")
        return
    if args.on:
        data["enabled"] = True
        _save(path, data)
    run(data)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
