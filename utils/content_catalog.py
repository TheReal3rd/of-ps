"""Optional content packs the launcher may download.

An absent manifest, or one with no packs, means the launcher changes nothing.
Pack files are served only when the manifest names them. Paths in the manifest
are relative to the game directory and are checked again by the launcher
before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SHA = re.compile(r"^[0-9a-fA-F]{64}$")


def content_dir() -> Path:
    return _ROOT / "data" / "content"


def manifest_path() -> Path:
    return content_dir() / "manifest.json"


def manifest() -> dict:
    """Static packs plus the gacha-ball banner the server builds for this month."""
    path = manifest_path()
    if not path.is_file():
        data: dict = {"version": 1, "packs": []}
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"content manifest is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("content manifest must be an object")
        data = {"version": 1, "packs": list(data.get("packs") or [])}
    pack = _gacha_pack()
    if pack is not None:
        data["packs"] = [item for item in data["packs"] if item.get("id") != pack["id"]]
        data["packs"].append(pack)
    return validate_manifest(data)


def _gacha_pack() -> dict | None:
    """The monthly banner. None when ball rotation is off or the tables are unavailable."""
    try:
        from utils import gacha_ball

        if not gacha_ball.ball_rotation_enabled():
            return None
        document = gacha_ball.banner_document()
        blob = gacha_ball.banner_bytes()
    except Exception:
        return None
    balls = document.get("balls") or []
    if len(balls) < 1:
        return None
    return {
        "id": f"gacha-balls-{document['month']}",
        "files": [
            {
                "path": "of-content/gacha-balls.json",
                "file": "gacha-balls.json",
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
        ],
    }


def generated_bytes(name: str) -> bytes | None:
    """Bytes for a file the server builds, such as this month's gacha banner."""
    if name != "gacha-balls.json":
        return None
    try:
        from utils import gacha_ball

        if not gacha_ball.ball_rotation_enabled():
            return None
        return gacha_ball.banner_bytes()
    except Exception:
        return None


def validate_manifest(data: object) -> dict:
    if not isinstance(data, dict):
        raise ValueError("content manifest must be an object")
    packs = data.get("packs") or []
    if not isinstance(packs, list):
        raise ValueError("packs must be a list")
    clean_packs = []
    seen_paths: set[str] = set()
    seen_files: set[str] = set()
    for pack in packs:
        if not isinstance(pack, dict):
            raise ValueError("each pack must be an object")
        pack_id = str(pack.get("id") or "")
        if not _ID.match(pack_id):
            raise ValueError(f"bad pack id {pack_id!r}")
        files = pack.get("files") or []
        if not isinstance(files, list) or not files:
            raise ValueError(f"pack {pack_id} has no files")
        clean_files = []
        for item in files:
            if not isinstance(item, dict):
                raise ValueError(f"pack {pack_id} has a bad file entry")
            rel = str(item.get("path") or "").replace("\\", "/")
            name = str(item.get("file") or "")
            digest = str(item.get("sha256") or "").lower()
            if not _safe_relative(rel):
                raise ValueError(f"pack {pack_id} path is not relative: {rel!r}")
            if not _ID.match(name):
                raise ValueError(f"pack {pack_id} file name is not allowed: {name!r}")
            if not _SHA.match(digest):
                raise ValueError(f"pack {pack_id} sha256 must be 64 hex characters")
            if rel in seen_paths:
                raise ValueError(f"path listed twice: {rel}")
            seen_paths.add(rel)
            seen_files.add(name)
            clean_files.append({"path": rel, "file": name, "sha256": digest})
        clean_packs.append({"id": pack_id, "files": clean_files})
    return {"version": 1, "packs": clean_packs, "_files": seen_files}


def file_for(name: str) -> Path:
    """Absolute path of a pack file named by the current manifest."""
    if not _ID.match(name):
        raise FileNotFoundError(name)
    listed = manifest().get("_files") or set()
    if name not in listed:
        raise FileNotFoundError(name)
    root = (content_dir() / "files").resolve()
    path = (root / name).resolve()
    if path != root and root not in path.parents:
        raise FileNotFoundError(name)
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def _safe_relative(rel: str) -> bool:
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return False
    parts = Path(rel).parts
    return bool(parts) and ".." not in parts and not any(":" in part for part in parts)
