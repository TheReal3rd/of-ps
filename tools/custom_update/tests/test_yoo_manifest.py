"""Offline tests: python -m unittest discover -s tools/custom_update/tests"""
import hashlib
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import of_update  # noqa: E402
import yoo_manifest as ym  # noqa: E402


def sample() -> ym.Manifest:
    m = ym.Manifest(package_version="2026-01-01-00-00-00")
    m.bundles = [
        ym.Bundle("a.bundle", 11, "a" * 32, "00112233", 10, 0, ["t"], [1]),
        ym.Bundle("b.bundle", 22, "b" * 32, "44556677", 20, 0, [], []),
    ]
    m.assets = [
        ym.Asset("", "Assets/ResBundle/x.prefab", "", [], 0),
        ym.Asset("addr", "Assets/ResBundle/y.png", "", ["tag"], 1),
    ]
    return m


class ManifestTests(unittest.TestCase):
    def test_roundtrip(self):
        data = ym.serialize(sample())
        self.assertEqual(ym.serialize(ym.parse(data)), data)

    def test_bad_sign(self):
        with self.assertRaises(ym.ManifestError):
            ym.parse(b"\x00" * 16)

    def test_trailing_bytes(self):
        with self.assertRaises(ym.ManifestError):
            ym.parse(ym.serialize(sample()) + b"x")

    def test_crc_string_matches_client_encoding(self):
        # Real client bundle: zlib crc32 0xf856df87 is stored as "87df56f8".
        self.assertEqual(ym.crc_string(0xF856DF87), "87df56f8")

    def test_file_checks(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x"
            p.write_bytes(b"hello")
            self.assertEqual(ym.md5_file(p), hashlib.md5(b"hello").hexdigest())
            self.assertEqual(ym.crc_file(p), ym.crc_string(zlib.crc32(b"hello")))

    def test_build_replace(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            base = t / "base.bytes"
            base.write_bytes(ym.serialize(sample()))
            new = t / "new.bundle"
            new.write_bytes(b"custom bundle")
            out = t / "out"
            of_update.main([
                "build", "--base-manifest", str(base), "--version", "2026-02-02-02-02-02",
                "--base-version", "2026-01-01-00-00-00", "--replace", f"a.bundle={new}",
                "--out", str(out),
            ])
            m = ym.parse((out / "PackageManifest_DefaultPackage_2026-02-02-02-02-02.bytes").read_bytes())
            self.assertEqual(m.package_version, "2026-02-02-02-02-02")
            b = m.bundle_by_name()["a.bundle"]
            self.assertEqual(b.file_hash, hashlib.md5(b"custom bundle").hexdigest())
            self.assertTrue((out / b.file_name).is_file())
            self.assertEqual(
                (out / "PackageManifest_DefaultPackage_2026-02-02-02-02-02.hash").read_text(),
                hashlib.md5((out / "PackageManifest_DefaultPackage_2026-02-02-02-02-02.bytes").read_bytes()).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()
