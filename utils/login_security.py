"""Login transport and credential hardening helpers.

- TLS cert ensure / paths for uvicorn HTTPS
- PBKDF2 password hashing (transparent upgrade from plaintext)
- Per-IP rate limiting for auth endpoints
- Public URL scheme helpers
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from utils import server_options

logger = logging.getLogger(__name__)

_HASH_PREFIX = "pbkdf2_sha256$"
_DEFAULT_ITERATIONS = 260000
_rate_lock = threading.RLock()
# key -> list[monotonic timestamps]
_rate_buckets: dict[str, list[float]] = {}


def options() -> dict[str, Any]:
    return server_options.login_security()


def ssl_enabled() -> bool:
    return bool(options().get("ssl_enabled", False))


def verify_token_enabled() -> bool:
    """Force SDK token checks when configured (or when email login is on)."""
    from config import Config
    from utils import server_options as so

    if bool(options().get("verify_token", True)):
        return True
    if so.email_login_enabled():
        return True
    return bool(getattr(Config, "VERIFY_TOKEN", False))


def public_scheme() -> str:
    return "https" if ssl_enabled() else "http"


def _outbound_ip() -> str:
    """Address a remote player can use when no public host was configured."""
    import socket

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
    except OSError:
        return ""
    if ip and not str(ip).startswith("127."):
        return str(ip)
    return ""


def _usable_client_host(value: str) -> str:
    import ipaddress

    host = str(value or "").strip().split("%")[0]
    if host.startswith("["):
        host = host[1:].split("]")[0]
    else:
        host = host.split(":")[0]
    host = host.strip()
    if not host or host in ("localhost", "1.1.1.1"):
        return ""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return ""
    if addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        return ""
    return str(addr)


def _is_loopback(value: str) -> bool:
    import ipaddress

    host = str(value or "").strip().split("%")[0]
    if not host:
        return False
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def client_reachable_host(request_host: str = "", peer_ip: str = "") -> str:
    """Host embedded in dispatch and update URLs.

    A tunnel client always dials its own hop. A request that arrived over the
    local landing (relay hop forwards to 127.0.0.1, or we host for ourselves)
    must keep the client on loopback: its hop tunnels the game TCP, update, and
    photo CDN traffic onward over TLS. A direct LAN player connects from a real
    address and is told the real gadget IP. Otherwise a loopback default would
    tell a remote player to reach the game on their own PC and then fall back to
    the official CDN.
    """
    from config import Config

    try:
        from utils import game_tunnel

        if game_tunnel.enabled():
            return "127.0.0.1"
    except Exception:
        pass
    if _is_loopback(peer_ip):
        return "127.0.0.1"
    ip = str(getattr(Config, "GAME_SERVER_GADGET_IP", "") or "").strip()
    if ip and ip not in ("127.0.0.1", "localhost", "0.0.0.0", "::1"):
        return ip
    hinted = _usable_client_host(request_host)
    if hinted:
        return hinted
    return _outbound_ip() or "127.0.0.1"


def public_base_url() -> str:
    from config import Config

    return f"{public_scheme()}://{client_reachable_host()}:{Config.HTTP_PORT}"


def min_password_length() -> int:
    try:
        return max(4, int(options().get("min_password_length") or 8))
    except (TypeError, ValueError):
        return 8


def remember_password_allowed() -> bool:
    # Never persist passwords in browser storage (XSS / shared-PC risk).
    return False


def new_user_token() -> str:
    return secrets.token_urlsafe(32)


def hash_password(password: str) -> str:
    """Return a salted PBKDF2-SHA256 hash string."""
    pwd = str(password or "")
    iterations = int(options().get("pbkdf2_iterations") or _DEFAULT_ITERATIONS)
    iterations = max(100_000, iterations)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, iterations)
    return (
        f"{_HASH_PREFIX}{iterations}${salt.hex()}${digest.hex()}"
    )


def _verify_pbkdf2(password: str, stored: str) -> bool:
    try:
        _, iter_s, salt_hex, hash_hex = stored.split("$", 3)
        iterations = int(iter_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except Exception:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password or "").encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(digest, expected)


def verify_password(password: str, stored: str) -> tuple[bool, bool]:
    """Return (ok, needs_rehash).

    Plaintext legacy rows verify with compare_digest and request rehash.
    """
    stored = str(stored or "")
    password = str(password or "")
    if stored.startswith(_HASH_PREFIX):
        return _verify_pbkdf2(password, stored), False
    # Legacy plaintext — constant-time-ish compare then upgrade.
    ok = hmac.compare_digest(stored.encode("utf-8"), password.encode("utf-8"))
    return ok, ok


def client_ip(request) -> str:
    """Best-effort client IP (honors first X-Forwarded-For hop when enabled)."""
    if bool(options().get("trust_x_forwarded_for", False)):
        xff = request.headers.get("x-forwarded-for") or ""
        if xff:
            return xff.split(",")[0].strip() or "unknown"
    if getattr(request, "client", None) and request.client:
        return str(request.client.host or "unknown")
    return "unknown"


def rate_limit_ok(bucket: str, client: str) -> tuple[bool, int]:
    """Return (allowed, retry_after_sec) for an auth action bucket."""
    cfg = options()
    try:
        limit = max(1, int(cfg.get("rate_limit_attempts") or 10))
    except (TypeError, ValueError):
        limit = 10
    try:
        window = max(5, int(cfg.get("rate_limit_window_sec") or 60))
    except (TypeError, ValueError):
        window = 60

    key = f"{bucket}:{client}"
    now = time.monotonic()
    with _rate_lock:
        hits = [t for t in _rate_buckets.get(key, []) if now - t < window]
        if len(hits) >= limit:
            oldest = min(hits) if hits else now
            retry = int(window - (now - oldest)) + 1
            _rate_buckets[key] = hits
            return False, max(1, retry)
        hits.append(now)
        _rate_buckets[key] = hits
        # Opportunistic full prune of idle buckets.
        if len(_rate_buckets) > 2000:
            stale = [
                k
                for k, v in _rate_buckets.items()
                if not v or now - v[-1] > window
            ]
            for k in stale:
                _rate_buckets.pop(k, None)
    return True, 0


def security_headers() -> dict[str, str]:
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    }
    if ssl_enabled():
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers


def cert_paths() -> tuple[Path, Path]:
    cfg = options()
    root = Path(__file__).resolve().parent.parent
    cert = Path(str(cfg.get("ssl_cert_file") or "certs/login.crt"))
    key = Path(str(cfg.get("ssl_key_file") or "certs/login.key"))
    if not cert.is_absolute():
        cert = root / cert
    if not key.is_absolute():
        key = root / key
    return cert, key


def _cert_hostnames() -> list[str]:
    from config import Config

    names: list[str] = []
    extra = options().get("ssl_hostnames") or []
    if isinstance(extra, list):
        names.extend(str(x).strip() for x in extra if str(x).strip())
    ip = str(getattr(Config, "GAME_SERVER_GADGET_IP", "") or "").strip()
    if ip:
        names.append(ip)
    names.extend(["localhost", "127.0.0.1"])
    # de-dupe preserve order
    out: list[str] = []
    seen = set()
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def ensure_ssl_certs() -> tuple[Path, Path]:
    """Return (cert, key), generating a self-signed cert when missing."""
    cert, key = cert_paths()
    if cert.is_file() and key.is_file():
        return cert, key
    if not bool(options().get("ssl_auto_generate", True)):
        raise FileNotFoundError(
            f"SSL enabled but cert/key missing: {cert} / {key}"
        )

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert.parent.mkdir(parents=True, exist_ok=True)
    key.parent.mkdir(parents=True, exist_ok=True)

    hostnames = _cert_hostnames()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])]
    )
    san: list[x509.GeneralName] = []
    for name in hostnames:
        try:
            san.append(x509.IPAddress(ipaddress.ip_address(name)))
        except ValueError:
            san.append(x509.DNSName(name))

    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=True,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
    )
    certificate = builder.sign(private_key, hashes.SHA256())

    key.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    try:
        key.chmod(0o600)
        cert.chmod(0o644)
    except OSError:
        pass
    logger.info(
        "Generated self-signed TLS cert for login HTTPS (%s) hosts=%s",
        cert,
        ", ".join(hostnames),
    )
    return cert, key
