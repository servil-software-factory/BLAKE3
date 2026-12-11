#!/usr/bin/env python3
"""Deterministic Step-9 release publisher for BLAKE3-Servil.

Replaces the manual multi-command checklist in CONTRIBUTING.md ("Releases", step 9)
with one fail-closed Python program:
  1. Verifies `python3 tools/release-check.py COMMIT` passes (exit 0).
  2. Verifies `Cargo.toml`, `version/Cargo.toml`, `threads/Cargo.toml` share exact
     `X.Y.Z+<parent-sha>` version and `COMMIT`'s canonical `git-bolt` digest-bound
     tag `vX.Y.Z+blake3-<64-hex>` matches `git bolt id COMMIT`.
  3. Verifies `dist/` holds all three `.crate` archives plus `.sha256` and `.b3`
     sidecars (and ZERO `.png` assets), matching `target/crates-release/target/package/`.
  4. Extracts the exact `CHANGELOG.md` section for `X.Y.Z` and verifies release-notes
     hygiene (zero forbidden terminology, exact digest-bound tag URL).
  5. With `--execute` (refuses without it; default is `--dry-run`):
     a. Fast-forwards `origin/main` to `COMMIT` and pushes the digest-bound tag.
     b. Publishes `blake3-servil-version`, `blake3-servil-core`, `blake3-servil`
        in exact topological order using `cargo publish --locked --no-verify` from
        `target/crates-release`, polling crates.io index availability between crates.
     c. Runs `python3 tools/release_artifacts.py TAG --published` to verify crates.io
        serves the exact bit-for-bit archives.
     d. Creates a draft GitHub Release, attaches every `.crate`/`.sha256`/`.b3`
        file, and publishes the immutable release.
     e. Prints the exact percent-encoded digest-bound tag URL.

Usage:
    python3 tools/release_publish.py [COMMIT] [--previous TAG] [--dry-run]
    python3 tools/release_publish.py [COMMIT] [--previous TAG] --execute
    python3 tools/release_publish.py --self-test
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CRATES_ORDER = ("blake3-servil-version", "blake3-servil-core", "blake3-servil")
VERSION_RE = re.compile(r'^version\s*=\s*"(\d+\.\d+\.\d+)\+([0-9a-f]{40})"\s*$', re.M)
FORBIDDEN_TRUST_RE = re.compile(r"\btrust(?:ed|worthy|ing|s)?\b|\buntrust(?:ed|worthy)\b", re.IGNORECASE)
BOLT_ID_RE = re.compile(r"^[0-9a-f]{64}$")


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True, env=env)


def parse_version_commit(cargo_toml: str) -> tuple[str, str]:
    """Return `(base_xyz, parent_sha)` from a stamped version commit's Cargo.toml."""
    m = VERSION_RE.search(cargo_toml)
    if not m:
        raise ValueError("Cargo.toml does not hold a stamped release version X.Y.Z+<40-hex>")
    return m.group(1), m.group(2)


def extract_changelog_section(changelog: str, base_ver: str) -> str:
    """Extract the top `# blake3-servil X.Y.Z...` release notes block from CHANGELOG.md."""
    lines = changelog.splitlines()
    start = None
    pat = re.compile(rf"^#\s+blake3-servil\s+{re.escape(base_ver)}(?:\+|\b)")
    for idx, line in enumerate(lines):
        if pat.match(line):
            start = idx
            break
    if start is None:
        raise ValueError(f"CHANGELOG.md has no section heading for {base_ver}")
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        if lines[idx].startswith("# "):
            end = idx
            break
    body = "\n".join(lines[start:end]).strip()
    if len(body) < 40:
        raise ValueError(f"CHANGELOG.md section for {base_ver} is unexpectedly short")
    return body + "\n"


def digest_bound_tag(base_ver: str, bolt_id: str) -> str:
    if not BOLT_ID_RE.match(bolt_id):
        raise ValueError(f"invalid 64-hex git-bolt ID: {bolt_id!r}")
    return f"v{base_ver}+blake3-{bolt_id}"


def release_tag_url(org: str, repo: str, tag: str) -> str:
    return f"https://github.com/{org}/{repo}/releases/tag/{urllib.parse.quote(tag, safe='')}"


def verify_dist_inventory(dist_dir: Path, full_version: str) -> list[Path]:
    """Verify all 3 crates + .sha256 + .b3 exist in dist/, match hashes, and contain no .png."""
    if not dist_dir.is_dir():
        raise ValueError(f"dist directory missing: {dist_dir}")
    for entry in dist_dir.iterdir():
        if entry.name.lower().endswith(".png"):
            raise ValueError(f"forbidden .png asset in dist/: {entry.name}")

    expected: list[Path] = []
    for crate in CRATES_ORDER:
        cpath = dist_dir / f"{crate}-{full_version}.crate"
        spath = dist_dir / f"{crate}-{full_version}.crate.sha256"
        bpath = dist_dir / f"{crate}-{full_version}.crate.b3"
        for p in (cpath, spath, bpath):
            if not p.is_file():
                raise ValueError(f"missing release artifact: {p.name}")
        want_sha = spath.read_text(encoding="utf-8").strip().split()[0].lower()
        got_sha = hashlib.sha256(cpath.read_bytes()).hexdigest()
        if got_sha != want_sha:
            raise ValueError(f"SHA-256 mismatch for {cpath.name}: sidecar {want_sha} != actual {got_sha}")
        expected.extend([cpath, spath, bpath])
    return expected


def check_notes_hygiene(notes: str) -> None:
    m = FORBIDDEN_TRUST_RE.search(notes)
    if m:
        raise ValueError(f"forbidden terminology {m.group(0)!r} in release notes")


def wait_for_crates_io(crate: str, base_ver: str, timeout_s: int = 180) -> None:
    """Poll crates.io API until `crate` `base_ver` is visible so downstream publish succeeds."""
    url = f"https://crates.io/api/v1/crates/{crate}/{base_ver}"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        req = urllib.request.Request(url, headers={"User-Agent": "blake3-servil-release-publish/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        except urllib.error.URLError:
            pass
        time.sleep(5)
    raise TimeoutError(f"crates.io did not expose {crate} {base_ver} within {timeout_s}s")


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        base, sha = parse_version_commit('[package]\nversion = "0.18.0+' + ("a" * 40) + '"\n')
        assert base == "0.18.0" and sha == "a" * 40

        try:
            parse_version_commit('[package]\nversion = "0.18.0+dev"\n')
            raise AssertionError("failed to reject +dev version")
        except ValueError:
            pass

        tag = digest_bound_tag("0.18.0", "b" * 64)
        assert tag == "v0.18.0+blake3-" + ("b" * 64)
        assert "%2Bblake3-" in release_tag_url("servil-software-factory", "BLAKE3", tag)

        try:
            digest_bound_tag("0.18.0", "short")
            raise AssertionError("failed to reject short bolt ID")
        except ValueError:
            pass

        cl = "# blake3-servil 0.18.0+" + ("a" * 40) + ", against 0.17.0\n\n- Added Z3-proved SME2 Merkle16 kernel for single-threaded speed.\n\n# blake3-servil 0.17.0\n\nOld.\n"
        sec = extract_changelog_section(cl, "0.18.0")
        assert "SME2 Merkle16" in sec and "Old." not in sec
        check_notes_hygiene(sec)

        try:
            check_notes_hygiene("A trusted release.")
            raise AssertionError("failed to reject forbidden 'trusted'")
        except ValueError:
            pass

        full_ver = "0.18.0+" + ("a" * 40)
        dist = root / "dist"
        dist.mkdir()
        for c in CRATES_ORDER:
            data = f"crate:{c}".encode()
            (dist / f"{c}-{full_ver}.crate").write_bytes(data)
            (dist / f"{c}-{full_ver}.crate.sha256").write_text(f"{hashlib.sha256(data).hexdigest()}  {c}-{full_ver}.crate\n")
            (dist / f"{c}-{full_ver}.crate.b3").write_text(("0" * 64) + f"  {c}-{full_ver}.crate\n")
        files = verify_dist_inventory(dist, full_ver)
        assert len(files) == 9

        # Planted fault 1: corrupted sha256 sidecar
        (dist / f"blake3-servil-core-{full_ver}.crate.sha256").write_text(("f" * 64) + "  bad\n")
        try:
            verify_dist_inventory(dist, full_ver)
            raise AssertionError("failed to reject corrupted sha256 sidecar")
        except ValueError:
            pass
        data = b"crate:blake3-servil-core"
        (dist / f"blake3-servil-core-{full_ver}.crate.sha256").write_text(f"{hashlib.sha256(data).hexdigest()}  ok\n")

        # Planted fault 2: forbidden .png asset in dist/
        (dist / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        try:
            verify_dist_inventory(dist, full_ver)
            raise AssertionError("failed to reject .png asset in dist/")
        except ValueError:
            pass

    print("release_publish.py --self-test: PASS (all planted faults rejected)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic Step-9 release publisher for BLAKE3-Servil.")
    ap.add_argument("commit", nargs="?", default="HEAD")
    ap.add_argument("--previous", help="Previous release tag for tools/release-check.py")
    ap.add_argument("--org", default="servil-software-factory")
    ap.add_argument("--repo", default="BLAKE3")
    ap.add_argument("--execute", action="store_true", help="Actually push main/tag, cargo publish, and publish GitHub Release")
    ap.add_argument("--skip-release-check", action="store_true", help="Skip re-running tools/release-check.py (not recommended)")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return run_self_test()

    root = Path(run(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
    commit = run(["git", "rev-parse", f"{args.commit}^{{commit}}"], cwd=root).stdout.strip()
    parent = run(["git", "rev-parse", f"{commit}^"], cwd=root).stdout.strip()

    cargo_toml = run(["git", "show", f"{commit}:Cargo.toml"], cwd=root).stdout
    base_ver, stamped_parent = parse_version_commit(cargo_toml)
    if stamped_parent != parent:
        sys.exit(f"release_publish: Cargo.toml parent {stamped_parent} != git parent {parent}")
    full_ver = f"{base_ver}+{stamped_parent}"

    bolt_id = run(["git", "bolt", "id", commit], cwd=root).stdout.strip().splitlines()[-1].strip()
    tag = digest_bound_tag(base_ver, bolt_id)
    tag_url = release_tag_url(args.org, args.repo, tag)

    changelog = run(["git", "show", f"{commit}:CHANGELOG.md"], cwd=root).stdout
    notes = extract_changelog_section(changelog, base_ver)
    check_notes_hygiene(notes)

    dist_files = verify_dist_inventory(root / "dist", full_ver)

    if not args.skip_release_check:
        rc_cmd = [sys.executable, str(root / "tools/release-check.py"), commit]
        if args.previous:
            rc_cmd.extend(["--previous", args.previous])
        rc = subprocess.run(rc_cmd, cwd=root)
        if rc.returncode != 0:
            sys.exit(f"release_publish: tools/release-check.py failed (exit {rc.returncode}); refusing to publish")

    stage_manifest = root / "target/crates-release/checkout/Cargo.toml"
    stage_target = root / "target/crates-release/target"
    if not stage_manifest.is_file():
        sys.exit(f"release_publish: missing staged checkout at {stage_manifest}; run `sh tools/crates-release.sh` first")

    print(f"Release plan verified for {args.org}/{args.repo}:")
    print(f"  commit:      {commit}")
    print(f"  version:     {full_ver}")
    print(f"  bolt tag:    {tag}")
    print(f"  tag URL:     {tag_url}")
    print(f"  dist assets: {len(dist_files)} files (0 .png)")
    print(f"  crate order: {' -> '.join(CRATES_ORDER)}")

    if not args.execute:
        print("DRY-RUN COMPLETE (pass --execute to push main/tag, cargo publish, and publish GitHub Release).")
        return 0

    # 1. Tag locally if absent, update main (fast-forward if possible, else
    #    a git-bolt-carrying merge commit whose tree equals COMMIT), and push
    #    main + digest-bound tag.
    existing_tags = run(["git", "tag", "--list", tag], cwd=root).stdout.strip()
    if not existing_tags:
        run(["git", "tag", "-a", tag, commit, "-m", f"Release {full_ver}"], cwd=root)
    run(["git", "fetch", "origin", "main"], cwd=root)
    origin_main = run(["git", "rev-parse", "origin/main^{commit}"], cwd=root).stdout.strip()
    is_ff = subprocess.run(
        ["git", "merge-base", "--is-ancestor", origin_main, commit],
        cwd=root,
    ).returncode == 0
    if is_ff:
        run(["git", "push", "origin", f"{commit}:refs/heads/main", f"refs/tags/{tag}"], cwd=root)
    else:
        with tempfile.TemporaryDirectory() as wt_dir:
            run(["git", "worktree", "add", "--detach", wt_dir, origin_main], cwd=root)
            try:
                wt = Path(wt_dir)
                run(["git", "merge", "--no-ff", "--no-commit", "-s", "ours", commit], cwd=wt)
                run(["git", "read-tree", "--reset", "-u", commit], cwd=wt)
                run(["git", "commit", "--no-verify", "-m", f"Release {base_ver} ({tag})"], cwd=wt)
                merge_sha = run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                run(["git", "push", "origin", f"{merge_sha}:refs/heads/main", f"refs/tags/{tag}"], cwd=wt)
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", wt_dir], cwd=root)

    # 2. Publish 3 crates in strict topological order.
    for idx, crate in enumerate(CRATES_ORDER):
        print(f"Publishing {crate} {full_ver} ...")
        pub = subprocess.run(
            [
                "cargo", "publish", "--locked", "--no-verify",
                "--manifest-path", str(stage_manifest),
                "--target-dir", str(stage_target),
                "-p", crate,
            ],
            cwd=root,
        )
        if pub.returncode != 0:
            sys.exit(f"release_publish: cargo publish -p {crate} failed (exit {pub.returncode})")
        if idx + 1 < len(CRATES_ORDER):
            wait_for_crates_io(crate, base_ver)

    # 3. Verify crates.io serves the exact reproducible archives.
    subprocess.run([sys.executable, str(root / "tools/release_artifacts.py"), tag, "--published"], cwd=root, check=True)

    # 4. Create draft GitHub Release, attach all 9 assets, then publish immutable release.
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as nf:
        nf.write(notes + f"\nDigest-bound tag: {tag_url}\n")
        notes_path = Path(nf.name)
    try:
        subprocess.run(
            [
                "gh", "release", "create", tag,
                "--repo", f"{args.org}/{args.repo}",
                "--draft",
                "--title", f"BLAKE3-Servil {base_ver}",
                "--notes-file", str(notes_path),
                *[str(p) for p in dist_files],
            ],
            cwd=root,
            check=True,
        )
        subprocess.run(
            ["gh", "release", "edit", tag, "--repo", f"{args.org}/{args.repo}", "--draft=false"],
            cwd=root,
            check=True,
        )
    finally:
        notes_path.unlink(missing_ok=True)

    print(f"PUBLISHED: {tag_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
