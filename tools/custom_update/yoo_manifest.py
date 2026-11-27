"""Read / write YooAsset package manifests (binary ``.bytes``, format "2.0.0").

The OverField client ships its remote content as a YooAsset package
("DefaultPackage"). This module implements just enough of the binary manifest
layout to inspect, diff, verify and rebuild manifests for a *private server*.

The layout below was derived empirically from the manifests in
``OverField/launcher_Data/yoo/DefaultPackage/ManifestFiles`` (parsed to the last
byte, and re-serialised byte-identically -- see ``tests/test_yoo_manifest.py``).
All integers are little-endian; strings are ``uint16 length + UTF-8``.

    uint32  sign            0x00594F4F ("OOY\\0")
    string  file_version    "2.0.0"
    bool    enable_addressable
    bool    location_to_lower
    bool    include_asset_guid
    int32   output_name_style   (opaque here; preserved verbatim)
    string  build_pipeline  "BuiltinBuildPipeline"
    string  package_name    "DefaultPackage"
    string  package_version "2026-11-23-15-53-19"
    int32   asset_count
      asset: string address, string asset_path, string asset_guid,
             uint16 tag_count + string tags[], int32 bundle_id
    int32   bundle_count
      bundle: string bundle_name, uint32 unity_crc, string file_hash (md5 hex),
              string file_crc (see crc_string), int64 file_size, uint8 flags,
              uint16 tag_count + string tags[],
              uint16 dep_count + int32 depend_ids[]

``file_hash`` is also the on-disk / on-CDN file name (``<file_hash>.bundle``).
"""
from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass, field
from typing import List

MANIFEST_SIGN = 0x00594F4F
PACKAGE_NAME = "DefaultPackage"


class ManifestError(ValueError):
    pass


@dataclass
class Asset:
    address: str
    asset_path: str
    asset_guid: str
    tags: List[str]
    bundle_id: int


@dataclass
class Bundle:
    bundle_name: str
    unity_crc: int
    file_hash: str
    file_crc: str
    file_size: int
    flags: int
    tags: List[str]
    depend_ids: List[int]

    @property
    def file_name(self) -> str:
        """Name of the file as stored on disk / served by the CDN."""
        return f"{self.file_hash}.bundle"


@dataclass
class Manifest:
    file_version: str = "2.0.0"
    enable_addressable: int = 0
    location_to_lower: int = 0
    include_asset_guid: int = 0
    output_name_style: int = 0
    build_pipeline: str = "BuiltinBuildPipeline"
    package_name: str = PACKAGE_NAME
    package_version: str = ""
    assets: List[Asset] = field(default_factory=list)
    bundles: List[Bundle] = field(default_factory=list)

    def bundle_by_name(self) -> dict:
        return {b.bundle_name: b for b in self.bundles}

    def bundle_for_asset(self, asset: Asset) -> Bundle:
        return self.bundles[asset.bundle_id]


# ---------------------------------------------------------------- checksums
def md5_file(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def crc_string(crc32_value: int) -> str:
    """Manifest ``file_crc`` encoding: CRC32 as little-endian bytes, hex.

    e.g. zlib.crc32 == 0xF856DF87  ->  "87df56f8" (verified against the client).
    """
    return struct.pack("<I", crc32_value & 0xFFFFFFFF).hex()


def crc_file(path) -> str:
    value = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            value = zlib.crc32(chunk, value)
    return crc_string(value)


def manifest_md5(data: bytes) -> str:
    """Content of ``PackageManifest_<pkg>_<ver>.hash`` (md5 of the .bytes)."""
    return hashlib.md5(data).hexdigest()


# ------------------------------------------------------------------- reader
class _Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.o = 0

    def _take(self, fmt: str):
        size = struct.calcsize(fmt)
        if self.o + size > len(self.d):
            raise ManifestError("unexpected end of manifest")
        (v,) = struct.unpack_from(fmt, self.d, self.o)
        self.o += size
        return v

    def u8(self):
        return self._take("<B")

    def u16(self):
        return self._take("<H")

    def i32(self):
        return self._take("<i")

    def u32(self):
        return self._take("<I")

    def i64(self):
        return self._take("<q")

    def string(self) -> str:
        n = self.u16()
        if self.o + n > len(self.d):
            raise ManifestError("string runs past end of manifest")
        v = self.d[self.o : self.o + n].decode("utf-8")
        self.o += n
        return v


def parse(data: bytes) -> Manifest:
    r = _Reader(data)
    sign = r.u32()
    if sign != MANIFEST_SIGN:
        raise ManifestError(f"bad manifest signature 0x{sign:08x}")
    m = Manifest()
    m.file_version = r.string()
    if m.file_version != "2.0.0":
        raise ManifestError(
            f"unsupported manifest version {m.file_version!r} (only 2.0.0 is known)"
        )
    m.enable_addressable = r.u8()
    m.location_to_lower = r.u8()
    m.include_asset_guid = r.u8()
    m.output_name_style = r.i32()
    m.build_pipeline = r.string()
    m.package_name = r.string()
    m.package_version = r.string()
    for _ in range(r.i32()):
        address = r.string()
        path = r.string()
        guid = r.string()
        tags = [r.string() for _ in range(r.u16())]
        bundle_id = r.i32()
        m.assets.append(Asset(address, path, guid, tags, bundle_id))
    for _ in range(r.i32()):
        name = r.string()
        unity_crc = r.u32()
        file_hash = r.string()
        file_crc = r.string()
        size = r.i64()
        flags = r.u8()
        tags = [r.string() for _ in range(r.u16())]
        deps = [r.i32() for _ in range(r.u16())]
        m.bundles.append(
            Bundle(name, unity_crc, file_hash, file_crc, size, flags, tags, deps)
        )
    if r.o != len(data):
        raise ManifestError(f"{len(data) - r.o} trailing bytes after manifest body")
    for a in m.assets:
        if not 0 <= a.bundle_id < len(m.bundles):
            raise ManifestError(f"asset {a.asset_path!r} has bad bundle id {a.bundle_id}")
    return m


# ------------------------------------------------------------------- writer
def _s(v: str) -> bytes:
    raw = v.encode("utf-8")
    if len(raw) > 0xFFFF:
        raise ManifestError("string too long for manifest")
    return struct.pack("<H", len(raw)) + raw


def serialize(m: Manifest) -> bytes:
    out = bytearray()
    out += struct.pack("<I", MANIFEST_SIGN)
    out += _s(m.file_version)
    out += struct.pack(
        "<BBBi",
        m.enable_addressable,
        m.location_to_lower,
        m.include_asset_guid,
        m.output_name_style,
    )
    out += _s(m.build_pipeline) + _s(m.package_name) + _s(m.package_version)
    out += struct.pack("<i", len(m.assets))
    for a in m.assets:
        out += _s(a.address) + _s(a.asset_path) + _s(a.asset_guid)
        out += struct.pack("<H", len(a.tags))
        for t in a.tags:
            out += _s(t)
        out += struct.pack("<i", a.bundle_id)
    out += struct.pack("<i", len(m.bundles))
    for b in m.bundles:
        out += _s(b.bundle_name)
        out += struct.pack("<I", b.unity_crc)
        out += _s(b.file_hash) + _s(b.file_crc)
        out += struct.pack("<qB", b.file_size, b.flags)
        out += struct.pack("<H", len(b.tags))
        for t in b.tags:
            out += _s(t)
        out += struct.pack("<H", len(b.depend_ids))
        for d in b.depend_ids:
            out += struct.pack("<i", d)
    return bytes(out)


# ------------------------------------------------------------ file naming
def manifest_file_names(package_name: str, version: str) -> dict:
    """Standard YooAsset manifest file names for a package version."""
    base = f"PackageManifest_{package_name}"
    return {
        "bytes": f"{base}_{version}.bytes",
        "hash": f"{base}_{version}.hash",
        "version": f"{base}.version",
    }
