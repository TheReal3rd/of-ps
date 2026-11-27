#!/usr/bin/env python3
"""Build, stage and check custom remote-content updates for a local of-ps server.

Sub-commands (run ``of_update.py <cmd> -h`` for details):

  info          Show how this checkout advertises updates (RES_VERSION, URLs, dirs)
  init          Create the directories the update routes serve from
  inspect       Summarise a YooAsset manifest (.bytes)
  diff          Compare two manifests (changed / added / removed bundles)
  verify        Check manifest bundles exist and match size / md5 / crc
  new-version   Print a fresh package version string (YYYY-MM-DD-HH-MM-SS)
  build         Make a custom package version from a base manifest + your bundles
  check         Validate staged files; optionally probe a running of-ps over HTTP
  codepatch     Stage / inspect a CodePatchTest ``*.patch.bytes`` file

For maintainers hosting content on their *own* of-ps instance only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import yoo_manifest as ym  # noqa: E402

SERVER_ROOT = Path(__file__).resolve().parents[2]  # .../of-ps-main
WORKSPACE = SERVER_ROOT.parent
RESOURCES = SERVER_ROOT / "resources"
ASSETS_DIR = RESOURCES / "assets"  # served at /Resources/<version>/<file>
PACKAGES_DIR = RESOURCES / "Packages"  # served at /Packages/<file>
CODEPATCH_DIR = RESOURCES / "CodePatchTest"  # served at /CodePatchTest/<file>
VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$")
DEFAULT_PATCH_NAME = "Assembly-CSharp.patch.bytes"


# ------------------------------------------------------------------ helpers
def die(msg: str, code: int = 1):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def find_client(arg: str | None) -> Path | None:
    for cand in ([Path(arg)] if arg else []) + [WORKSPACE / "OverField"]:
        if (cand / "launcher_Data").is_dir():
            return cand
    return None


def configured_res_version() -> tuple[str, str]:
    """Return (value, source). Mirrors Config.RES_VERSION without importing proto."""
    env = os.environ.get("OF_RES_VERSION")
    if env:
        return env, "env OF_RES_VERSION"
    text = (SERVER_ROOT / "config.py").read_text(encoding="utf-8")
    m = re.search(
        r'^\s*RES_VERSION\s*=\s*(?:os\.environ\.get\(\s*"OF_RES_VERSION",\s*)?"([^"]+)"',
        text,
        re.M,
    )
    if not m:
        die("could not find RES_VERSION in config.py")
    return m.group(1), "config.py"


def split_res_version(v: str) -> tuple[str, str]:
    """RES_VERSION = '<base/app version>_<package version>'."""
    if "_" not in v:
        return "", v
    base, pkg = v.rsplit("_", 1)
    return base, pkg


def advertised_urls() -> dict:
    ip = os.environ.get("OF_GATE_IP", "127.0.0.1")
    port = os.environ.get("OF_HTTP_PORT", "21000")
    scheme = "http"
    try:
        opts = json.loads((SERVER_ROOT / "server_options.json").read_text("utf-8"))
        if (opts.get("login_security") or {}).get("ssl_enabled"):
            scheme = "https"
    except (OSError, ValueError):
        pass
    base = f"{scheme}://{ip}:{port}"
    return {"base": base, "hotOssUrl": f"{base}/Resources"}


def new_version_string() -> str:
    return datetime.now().strftime("%Y-%m-%d-%H-%M-%S")


def client_manifest_dir(client: Path | None) -> Path | None:
    if not client:
        return None
    d = client / "launcher_Data" / "yoo" / ym.PACKAGE_NAME / "ManifestFiles"
    return d if d.is_dir() else None


def client_package_version(client: Path | None) -> str | None:
    d = client_manifest_dir(client)
    f = d / f"PackageManifest_{ym.PACKAGE_NAME}.version" if d else None
    return f.read_text().strip() if f and f.is_file() else None


def bundle_sources(client: Path | None, extra: list[str]) -> list[Path]:
    srcs = [Path(p) for p in extra]
    if client:
        srcs.append(client / "launcher_Data" / "StreamingAssets" / "yoo" / ym.PACKAGE_NAME)
        srcs.append(client / "launcher_Data" / "yoo" / ym.PACKAGE_NAME / "CacheFiles")
    return [p for p in srcs if p.is_dir()]


def locate_bundle(file_hash: str, sources: list[Path]) -> Path | None:
    for s in sources:
        for cand in (
            s / f"{file_hash}.bundle",
            s / file_hash[:2] / file_hash / "__data",  # YooAsset cache layout
        ):
            if cand.is_file():
                return cand
    return None


def load_manifest(path: Path) -> ym.Manifest:
    try:
        return ym.parse(path.read_bytes())
    except (OSError, ym.ManifestError) as e:
        die(f"{path}: {e}")


def resolve_base_manifest(arg: str | None, client: Path | None, version: str | None) -> Path:
    if arg:
        return Path(arg)
    d = client_manifest_dir(client)
    if not d:
        die("no base manifest: pass --base-manifest or --client")
    ver = version or client_package_version(client)
    p = d / f"PackageManifest_{ym.PACKAGE_NAME}_{ver}.bytes"
    if not p.is_file():
        die(f"base manifest not found: {p}")
    return p


# ------------------------------------------------------------------- info
def cmd_info(a):
    res, src = configured_res_version()
    base_v, pkg_v = split_res_version(res)
    urls = advertised_urls()
    client = find_client(a.client)
    print("== of-ps advertisement (dispatch_handler.py) ==")
    print(f"RES_VERSION          {res}   (from {src})")
    print(f"  base/app part      {base_v or '-'}")
    print(f"  package part       {pkg_v}")
    print(f"hotOssUrl            {urls['hotOssUrl']}")
    print(f"client files expected under  {urls['hotOssUrl']}/{res}/<file>   [assumed layout]")
    print(f"ForceUpdateConfig    {urls['base']}/Packages/ForceUpdateConfig.json")
    print(f"CodePatch            {urls['base']}/CodePatchTest/{DEFAULT_PATCH_NAME}")
    print("\n== server directories ==")
    for label, d in (("assets", ASSETS_DIR), ("Packages", PACKAGES_DIR), ("CodePatchTest", CODEPATCH_DIR)):
        n = sum(1 for _ in d.rglob("*") if _.is_file()) if d.is_dir() else 0
        print(f"{label:14} {d}  {'(missing)' if not d.is_dir() else f'{n} file(s)'}")
    staged = ASSETS_DIR / res
    print(f"staged for RES_VERSION: {'yes' if staged.is_dir() else 'NO'}  ({staged})")
    print("\n== client ==")
    if not client:
        print("client dir not found (pass --client)")
        return
    print(f"client dir           {client}")
    vf = client / "version"
    print(f"client 'version'     {vf.read_text().strip() if vf.is_file() else '-'}")
    print(f"installed pkg ver    {client_package_version(client) or '-'}")
    d = client_manifest_dir(client)
    if d:
        vers = sorted(p.name[len("PackageManifest_DefaultPackage_") : -len(".bytes")] for p in d.glob("PackageManifest_*_*.bytes"))
        print("cached manifests     " + ", ".join(vers))


# ------------------------------------------------------------------- init
def cmd_init(a):
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    CODEPATCH_DIR.mkdir(parents=True, exist_ok=True)
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
    fu = PACKAGES_DIR / "ForceUpdateConfig.json"
    if not fu.exists():
        fu.write_text(json.dumps({"ChannelForceUpdateConfigs": []}, indent=2) + "\n")
        print(f"created {fu}")
    print(f"ready: {ASSETS_DIR}, {PACKAGES_DIR}, {CODEPATCH_DIR}")


# --------------------------------------------------------------- inspect
def cmd_inspect(a):
    p = Path(a.manifest)
    m = load_manifest(p)
    data = p.read_bytes()
    total = sum(b.file_size for b in m.bundles)
    print(f"file            {p}  ({len(data)} bytes, md5 {ym.manifest_md5(data)})")
    print(f"format          {m.file_version}  pipeline={m.build_pipeline}")
    print(f"package         {m.package_name}  version={m.package_version}")
    print(f"flags           addressable={m.enable_addressable} lower={m.location_to_lower} "
          f"guid={m.include_asset_guid} name_style={m.output_name_style}")
    print(f"assets          {len(m.assets)}")
    print(f"bundles         {len(m.bundles)}  ({total / 1e6:.1f} MB total)")
    if a.bundle:
        for b in m.bundles:
            if a.bundle in b.bundle_name or a.bundle == b.file_hash:
                print(f"\n{b.bundle_name}\n  file     {b.file_name}\n  size     {b.file_size}"
                      f"\n  fileCRC  {b.file_crc}\n  unityCRC {b.unity_crc}\n  deps     {len(b.depend_ids)}")
                for x in m.assets:
                    if m.bundles[x.bundle_id] is b:
                        print(f"  asset    {x.asset_path}")
    if a.asset:
        for x in m.assets:
            if a.asset.lower() in x.asset_path.lower():
                b = m.bundles[x.bundle_id]
                print(f"{x.asset_path}\n    -> {b.bundle_name}  ({b.file_name})")


# ------------------------------------------------------------------ diff
def cmd_diff(a):
    old, new = load_manifest(Path(a.old)), load_manifest(Path(a.new))
    ob, nb = old.bundle_by_name(), new.bundle_by_name()
    changed = [n for n in nb if n in ob and nb[n].file_hash != ob[n].file_hash]
    added = [n for n in nb if n not in ob]
    removed = [n for n in ob if n not in nb]
    oa = {x.asset_path: old.bundles[x.bundle_id].bundle_name for x in old.assets}
    na = {x.asset_path: new.bundles[x.bundle_id].bundle_name for x in new.assets}
    print(f"version  {old.package_version} -> {new.package_version}")
    print(f"bundles  changed={len(changed)} added={len(added)} removed={len(removed)}")
    for tag, names in (("~", changed), ("+", added), ("-", removed)):
        for n in names[: a.limit]:
            b = nb.get(n) or ob.get(n)
            print(f"  {tag} {n}  ({b.file_size} B)")
        if len(names) > a.limit:
            print(f"  {tag} ... {len(names) - a.limit} more")
    ca = [p for p in na if p not in oa]
    ra = [p for p in oa if p not in na]
    ma = [p for p in na if p in oa and na[p] != oa[p]]
    print(f"assets   added={len(ca)} removed={len(ra)} remapped={len(ma)}")


# ---------------------------------------------------------------- verify
def cmd_verify(a):
    m = load_manifest(Path(a.manifest))
    client = find_client(a.client)
    sources = [Path(p) for p in a.dir] + (bundle_sources(client, []) if not a.no_client else [])
    if not sources:
        die("no bundle directories: pass --dir and/or --client")
    missing = bad = ok = 0
    deep_set = None
    if a.deep and a.sample:
        import random

        deep_set = set(random.Random(0).sample(range(len(m.bundles)), min(a.sample, len(m.bundles))))
    for idx, b in enumerate(m.bundles):
        p = locate_bundle(b.file_hash, sources)
        if not p:
            missing += 1
            if missing <= a.limit:
                print(f"MISSING  {b.file_name}  ({b.bundle_name})")
            continue
        problems = []
        if p.stat().st_size != b.file_size:
            problems.append(f"size {p.stat().st_size} != {b.file_size}")
        elif a.deep and (deep_set is None or idx in deep_set):
            if ym.md5_file(p) != b.file_hash:
                problems.append("md5 mismatch")
            if ym.crc_file(p) != b.file_crc:
                problems.append("crc mismatch")
        if problems:
            bad += 1
            print(f"BAD      {b.file_name}: {', '.join(problems)}")
        else:
            ok += 1
    print(f"{ok} ok, {missing} missing, {bad} bad of {len(m.bundles)} bundles"
          f"{'' if a.deep else '  (size check only; use --deep for md5/crc)'}")
    raise SystemExit(0 if missing == bad == 0 else 2)


# ----------------------------------------------------------- new-version
def cmd_new_version(a):
    print(new_version_string())


# ----------------------------------------------------------------- build
def _kv(items: list[str], what: str) -> list[tuple[str, str]]:
    out = []
    for it in items or []:
        if "=" not in it:
            die(f"{what} expects NAME=VALUE, got {it!r}")
        k, v = it.split("=", 1)
        out.append((k.strip(), v.strip()))
    return out


def _fingerprint(path: Path) -> tuple[str, str, int]:
    return ym.md5_file(path), ym.crc_file(path), path.stat().st_size


def cmd_build(a):
    client = find_client(a.client)
    res, _ = configured_res_version()
    cfg_base, _cfg_pkg = split_res_version(res)
    base_path = resolve_base_manifest(a.base_manifest, client, a.base_package_version)
    m = load_manifest(base_path)
    base_pkg_ver = m.package_version

    version = a.version or new_version_string()
    if not VERSION_RE.match(version):
        print(f"warning: version {version!r} is not YYYY-MM-DD-HH-MM-SS; client parsing is unverified")
    if version == base_pkg_ver:
        die("new version equals base version; pick a different --version")
    base_prefix = a.base_version or cfg_base
    if not base_prefix and client and (client / "version").is_file():
        base_prefix = (client / "version").read_text().strip()
    res_version = f"{base_prefix}_{version}" if base_prefix else version

    # Gather replacements: bundle_name -> file
    repl: dict[str, Path] = {}
    by_name = m.bundle_by_name()
    by_hash = {b.file_hash: b for b in m.bundles}
    for key, f in _kv(a.replace, "--replace"):
        b = by_name.get(key) or by_hash.get(key)
        if not b:
            die(f"--replace: no bundle named {key!r} in base manifest (see `inspect --bundle`)")
        repl[b.bundle_name] = Path(f)
    if a.overlay:
        for f in sorted(Path(a.overlay).glob("*.bundle")):
            if f.name in by_name:
                repl[f.name] = f
            else:
                print(f"note: overlay file {f.name} is not a base bundle name; use --add-bundle to add it")
    for n, f in repl.items():
        if not f.is_file():
            die(f"replacement file not found: {f}")

    out_dir = Path(a.out) if a.out else ASSETS_DIR / res_version
    files_to_write: dict[str, Path] = {}  # out file name -> source
    changes = []

    for name, f in repl.items():
        b = by_name[name]
        md5, crc, size = _fingerprint(f)
        changes.append({"op": "replace", "bundle": name, "old": b.file_hash, "new": md5, "size": size})
        b.file_hash, b.file_crc, b.file_size = md5, crc, size
        if a.unity_crc == "zero":
            b.unity_crc = 0
        files_to_write[b.file_name] = f

    new_names = set()
    for name, f in _kv(a.add_bundle, "--add-bundle"):
        f = Path(f)
        if name in by_name or name in new_names:
            die(f"--add-bundle: bundle name {name!r} already exists")
        if not f.is_file():
            die(f"bundle file not found: {f}")
        md5, crc, size = _fingerprint(f)
        m.bundles.append(ym.Bundle(name, 0, md5, crc, size, 0, [], []))
        new_names.add(name)
        by_name[name] = m.bundles[-1]
        files_to_write[f"{md5}.bundle"] = f
        changes.append({"op": "add-bundle", "bundle": name, "new": md5, "size": size})
    existing_assets = {x.asset_path for x in m.assets}
    for path, spec in _kv(a.add_asset, "--add-asset"):
        bname, _, address = spec.partition(",")
        if bname not in by_name:
            die(f"--add-asset: unknown bundle {bname!r}")
        if path in existing_assets:
            die(f"--add-asset: asset {path!r} already in manifest (use --replace instead)")
        m.assets.append(ym.Asset(address, path, "", [], m.bundles.index(by_name[bname])))
        changes.append({"op": "add-asset", "asset": path, "bundle": bname})

    if not changes:
        print("note: no changes requested -- building a version-bump-only package")

    m.package_version = version
    data = ym.serialize(m)
    ym.parse(data)  # self-check
    names = ym.manifest_file_names(m.package_name, version)

    if out_dir.exists() and any(out_dir.iterdir()) and not a.force:
        die(f"{out_dir} is not empty (use --force to add into it)")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / names["bytes"]).write_bytes(data)
    (out_dir / names["hash"]).write_text(ym.manifest_md5(data))
    (out_dir / names["version"]).write_text(version)

    def place(name: str, src: Path):
        dst = out_dir / name
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        if a.link:
            dst.symlink_to(src.resolve())
        else:
            shutil.copy2(src, dst)

    for name, src in files_to_write.items():
        place(name, src)

    carried = 0
    if a.full:
        sources = bundle_sources(client, a.bundle_dir)
        if not sources:
            die("--full needs bundle sources (--client or --bundle-dir)")
        lost = []
        for b in m.bundles:
            if b.file_name in files_to_write:
                continue
            src = locate_bundle(b.file_hash, sources)
            if src:
                place(b.file_name, src)
                carried += 1
            else:
                lost.append(b.file_name)
        if lost:
            print(f"warning: {len(lost)} unchanged bundle(s) not found locally (e.g. {lost[0]})")

    record = {
        "res_version": res_version,
        "package_version": version,
        "base_manifest": str(base_path),
        "base_package_version": base_pkg_ver,
        "manifest_md5": ym.manifest_md5(data),
        "unity_crc": a.unity_crc,
        "changes": changes,
    }
    (out_dir / "custom_update.json").write_text(json.dumps(record, indent=2) + "\n")

    for alias in a.alias or []:
        dst = out_dir.parent / alias
        if dst.exists() or dst.is_symlink():
            print(f"alias {dst} already exists; leaving it")
        else:
            dst.symlink_to(out_dir.name, target_is_directory=True)
            print(f"alias  {dst} -> {out_dir.name}")

    print(f"built {out_dir}")
    print(f"  manifest  {names['bytes']}  md5={record['manifest_md5']}")
    print(f"  bundles   {len(files_to_write)} written, {carried} carried from client")
    print(f"  changes   {len(changes)}")
    print("\nactivate with:")
    print(f'  OF_RES_VERSION="{res_version}" python main.py')
    print("or set RES_VERSION in config.py to that value.")


# ----------------------------------------------------------------- check
def _http(url: str, data: bytes | None = None, limit: int | None = None):
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, (r.read(limit) if limit else r.read())


def cmd_check(a):
    res, src = configured_res_version()
    problems = 0

    def bad(msg):
        nonlocal problems
        problems += 1
        print(f"FAIL  {msg}")

    def good(msg):
        print(f"ok    {msg}")

    print(f"RES_VERSION = {res} ({src})")
    _base, pkg = split_res_version(res)
    d = Path(a.dir) if a.dir else ASSETS_DIR / res
    vfile = d / f"PackageManifest_{ym.PACKAGE_NAME}.version"
    if a.dir and vfile.is_file():
        pkg = vfile.read_text().strip()  # checking an arbitrary dir: trust its own version
    names = ym.manifest_file_names(ym.PACKAGE_NAME, pkg)
    if not d.is_dir():
        bad(f"no staged directory {d}  (run `of_update.py build`, or this is the stock client package)")
    else:
        mf = d / names["bytes"]
        if not mf.is_file():
            bad(f"missing {mf.name}")
        else:
            data = mf.read_bytes()
            try:
                m = ym.parse(data)
                good(f"{mf.name} parses ({len(m.bundles)} bundles, {len(m.assets)} assets)")
                if m.package_version != pkg:
                    bad(f"manifest PackageVersion {m.package_version!r} != RES_VERSION package part {pkg!r}")
                hf = d / names["hash"]
                if not hf.is_file():
                    bad(f"missing {hf.name}")
                elif hf.read_text().strip() != ym.manifest_md5(data):
                    bad(f"{hf.name} does not match md5 of {mf.name}")
                else:
                    good(f"{hf.name} matches")
                vf = d / names["version"]
                if not vf.is_file():
                    bad(f"missing {vf.name}")
                elif vf.read_text().strip() != pkg:
                    bad(f"{vf.name} says {vf.read_text().strip()!r}, expected {pkg!r}")
                else:
                    good(f"{vf.name} matches")
                present = sum(1 for b in m.bundles if (d / b.file_name).exists())
                good(f"{present}/{len(m.bundles)} bundles are served from this directory "
                     "(rest must already be on the client: Streaming/cache)")
                for b in m.bundles:
                    f = d / b.file_name
                    if f.exists() and (f.stat().st_size != b.file_size or ym.crc_file(f) != b.file_crc):
                        bad(f"{f.name} fails size/crc against manifest")
            except ym.ManifestError as e:
                bad(f"{mf.name}: {e}")
    fu = PACKAGES_DIR / "ForceUpdateConfig.json"
    try:
        cfg = json.loads(fu.read_text("utf-8"))
        if isinstance(cfg.get("ChannelForceUpdateConfigs"), list):
            n = len(cfg["ChannelForceUpdateConfigs"])
            good(f"ForceUpdateConfig.json valid ({n} channel entries)" + ("" if n == 0 else "  -- non-empty can force the client to update/quit"))
        else:
            bad("ForceUpdateConfig.json lacks a ChannelForceUpdateConfigs list")
    except (OSError, ValueError) as e:
        bad(f"ForceUpdateConfig.json: {e}")
    cp = CODEPATCH_DIR / DEFAULT_PATCH_NAME
    print(f"info  CodePatchTest/{DEFAULT_PATCH_NAME}: " + (f"present ({cp.stat().st_size} B)" if cp.is_file() else "absent (client logs 'no data'; normal)"))

    if a.url:
        base = a.url.rstrip("/")
        try:
            _, body = _http(f"{base}/dispatch/client_hot_update", b"{}")
            hot = json.loads(body)
            oss, cur = hot["hotOssUrl"].rstrip("/"), hot["currentVersion"]
            good(f"POST /dispatch/client_hot_update -> hotOssUrl={oss} currentVersion={cur}")
            if cur != res:
                bad(f"server advertises {cur!r} but this shell resolves {res!r} (restart server with same OF_RES_VERSION?)")
            _b, cpkg = split_res_version(cur)
            nm = ym.manifest_file_names(ym.PACKAGE_NAME, cpkg)
            # Rewrite advertised host to --url so the probe works from any machine.
            path_prefix = oss.split("/", 3)[3] if oss.count("/") >= 3 else "Resources"
            for key in ("version", "hash", "bytes"):
                url = f"{base}/{path_prefix}/{cur}/{nm[key]}"
                try:
                    _s, blob = _http(url)
                    if key == "bytes":
                        ym.parse(blob)
                        good(f"GET {nm[key]} ({len(blob)} B, parses)")
                    else:
                        good(f"GET {nm[key]} -> {blob.decode().strip()}")
                except Exception as e:  # noqa: BLE001
                    bad(f"GET {url}: {e}")
            try:
                _http(f"{base}/Packages/ForceUpdateConfig.json")
                good("GET /Packages/ForceUpdateConfig.json")
            except Exception as e:  # noqa: BLE001
                bad(f"GET /Packages/ForceUpdateConfig.json: {e}")
        except Exception as e:  # noqa: BLE001
            bad(f"probe {base}: {e}")
    print("\nall checks passed" if not problems else f"\n{problems} problem(s)")
    raise SystemExit(0 if not problems else 2)


# -------------------------------------------------------------- codepatch
def cmd_codepatch(a):
    src = Path(a.file)
    if not src.is_file():
        die(f"{src} not found")
    head = src.read_bytes()[:8]
    if not head.startswith(b"UnityFS"):
        print("warning: file does not start with 'UnityFS' -- the stock patch is a Unity AssetBundle "
              "(see tools/inspect_hotpatch.py)")
    CODEPATCH_DIR.mkdir(parents=True, exist_ok=True)
    dst = CODEPATCH_DIR / (a.name or DEFAULT_PATCH_NAME)
    shutil.copy2(src, dst)
    sha = hashlib.sha256(dst.read_bytes()).hexdigest()
    print(f"staged {dst}  sha256={sha}")
    print(f"served at /CodePatchTest/{dst.name}")
    if a.inspect:
        sys.path.insert(0, str(SERVER_ROOT / "tools"))
        try:
            import inspect_hotpatch  # type: ignore

            inspect_hotpatch.inspect(dst)
        except ImportError as e:
            print(f"cannot inspect ({e}); `pip install cramjam`")


# ------------------------------------------------------------------ main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        p = sub.add_parser(name, help=help_, description=help_)
        p.set_defaults(fn=fn)
        return p

    p = add("info", cmd_info, "show advertised versions/URLs and local dirs")
    p.add_argument("--client", help="OverField client dir (default: ../OverField)")

    add("init", cmd_init, "create resources/{assets,Packages,CodePatchTest}")

    p = add("inspect", cmd_inspect, "summarise a manifest .bytes")
    p.add_argument("manifest")
    p.add_argument("--bundle", help="show bundles whose name contains this (or exact file hash)")
    p.add_argument("--asset", help="find assets whose path contains this")

    p = add("diff", cmd_diff, "compare two manifests")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--limit", type=int, default=20)

    p = add("verify", cmd_verify, "check a manifest's bundles exist and match")
    p.add_argument("manifest")
    p.add_argument("--dir", action="append", default=[], help="extra bundle dir (flat <hash>.bundle or cache layout)")
    p.add_argument("--client")
    p.add_argument("--no-client", action="store_true", help="do not search the client's built-in/cache bundles")
    p.add_argument("--deep", action="store_true", help="also md5 + crc every file (the full package is ~27 GB)")
    p.add_argument("--sample", type=int, help="with --deep: only hash N randomly chosen bundles")
    p.add_argument("--limit", type=int, default=20)

    add("new-version", cmd_new_version, "print a new package version string")

    p = add("build", cmd_build, "create a custom package version")
    p.add_argument("--client", help="OverField client dir (default: ../OverField)")
    p.add_argument("--base-manifest", help="manifest .bytes to start from (default: client's installed version)")
    p.add_argument("--base-package-version", help="pick this installed manifest version from the client")
    p.add_argument("--version", help="new package version (default: now)")
    p.add_argument("--base-version", help="'base/app' half of RES_VERSION (default: from config.py)")
    p.add_argument("--replace", action="append", metavar="BUNDLE=FILE", help="replace an existing bundle's content")
    p.add_argument("--overlay", metavar="DIR", help="dir of *.bundle named exactly like manifest bundle names")
    p.add_argument("--add-bundle", action="append", metavar="NAME=FILE", help="add a brand-new bundle")
    p.add_argument("--add-asset", action="append", metavar="ASSET_PATH=BUNDLE[,ADDRESS]", help="map a new asset path to a bundle")
    p.add_argument("--unity-crc", choices=("keep", "zero"), default="keep",
                   help="UnityCRC of replaced bundles: keep stale value or zero (0 = no CRC check in Unity)")
    p.add_argument("--out", help="output dir (default: resources/assets/<RES_VERSION>)")
    p.add_argument("--force", action="store_true", help="allow writing into a non-empty --out")
    p.add_argument("--full", action="store_true", help="also place every unchanged bundle (self-contained CDN dir)")
    p.add_argument("--bundle-dir", action="append", default=[], help="extra bundle source for --full")
    p.add_argument("--link", action="store_true", help="symlink instead of copy")
    p.add_argument("--alias", action="append", help="also expose the output under this sibling dir name (symlink)")

    p = add("check", cmd_check, "validate staged update files; optional live probe")
    p.add_argument("--dir", help="staged dir to check (default: resources/assets/<RES_VERSION>)")
    p.add_argument("--url", help="running of-ps base URL to probe, e.g. http://127.0.0.1:21000")

    p = add("codepatch", cmd_codepatch, "stage a CodePatchTest patch file")
    p.add_argument("file")
    p.add_argument("--name", help=f"served file name (default {DEFAULT_PATCH_NAME})")
    p.add_argument("--inspect", action="store_true", help="dump IFix contents (needs cramjam)")

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
