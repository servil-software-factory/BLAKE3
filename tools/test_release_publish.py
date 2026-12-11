"""Unit tests and planted-fault controls for tools/release_publish.py."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import release_publish  # noqa: E402


class TestReleasePublish(unittest.TestCase):
    def test_parse_version_commit_accepts_stamped_and_rejects_dev(self) -> None:
        base, sha = release_publish.parse_version_commit(
            '[package]\nname = "blake3-servil-core"\nversion = "0.18.0+' + ("a" * 40) + '"\n'
        )
        self.assertEqual(base, "0.18.0")
        self.assertEqual(sha, "a" * 40)
        with self.assertRaises(ValueError):
            release_publish.parse_version_commit('[package]\nversion = "0.18.0+dev"\n')

    def test_digest_bound_tag_and_url_encoding(self) -> None:
        tag = release_publish.digest_bound_tag("0.18.0", "f" * 64)
        self.assertEqual(tag, "v0.18.0+blake3-" + ("f" * 64))
        url = release_publish.release_tag_url("servil-software-factory", "BLAKE3", tag)
        self.assertEqual(
            url,
            "https://github.com/servil-software-factory/BLAKE3/releases/tag/v0.18.0%2Bblake3-" + ("f" * 64),
        )
        with self.assertRaises(ValueError):
            release_publish.digest_bound_tag("0.18.0", "not-64-hex")

    def test_extract_changelog_section_and_hygiene(self) -> None:
        cl = (
            "# blake3-servil 0.18.0+" + ("a" * 40) + ", against blake3-servil 0.17.0\n\n"
            "## Added\n\n- Z3-proved SME2 Merkle16 kernel for single-threaded speed.\n\n"
            "# blake3-servil 0.17.0\n\nOlder release.\n"
        )
        sec = release_publish.extract_changelog_section(cl, "0.18.0")
        self.assertIn("SME2 Merkle16", sec)
        self.assertNotIn("Older release", sec)
        release_publish.check_notes_hygiene(sec)

        for bad in ("trusted build", "untrusted input", "trustworthy crate", "zero-trust"):
            with self.assertRaises(ValueError):
                release_publish.check_notes_hygiene(f"Release note with {bad}.")

    def test_verify_dist_inventory_rejects_corrupted_missing_and_png(self) -> None:
        full_ver = "0.18.0+" + ("b" * 40)
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td)
            for crate in release_publish.CRATES_ORDER:
                raw = f"archive:{crate}".encode()
                (dist / f"{crate}-{full_ver}.crate").write_bytes(raw)
                (dist / f"{crate}-{full_ver}.crate.sha256").write_text(
                    f"{hashlib.sha256(raw).hexdigest()}  {crate}-{full_ver}.crate\n",
                    encoding="utf-8",
                )
                (dist / f"{crate}-{full_ver}.crate.b3").write_text(
                    ("0" * 64) + f"  {crate}-{full_ver}.crate\n",
                    encoding="utf-8",
                )
            self.assertEqual(len(release_publish.verify_dist_inventory(dist, full_ver)), 9)

            # Planted fault 1: corrupted sha256 sidecar
            bad_sha = dist / f"blake3-servil-core-{full_ver}.crate.sha256"
            orig_sha = bad_sha.read_text(encoding="utf-8")
            bad_sha.write_text(("e" * 64) + "  bad\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                release_publish.verify_dist_inventory(dist, full_ver)
            bad_sha.write_text(orig_sha, encoding="utf-8")

            # Planted fault 2: forbidden .png asset
            png = dist / "bench.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n")
            with self.assertRaises(ValueError):
                release_publish.verify_dist_inventory(dist, full_ver)
            png.unlink()

            # Planted fault 3: missing crate archive
            missing = dist / f"blake3-servil-{full_ver}.crate"
            missing.unlink()
            with self.assertRaises(ValueError):
                release_publish.verify_dist_inventory(dist, full_ver)

    def test_self_test_entrypoint(self) -> None:
        self.assertEqual(release_publish.run_self_test(), 0)


if __name__ == "__main__":
    unittest.main()
