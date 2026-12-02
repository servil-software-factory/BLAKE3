#!/bin/sh
# Usage: sh supercop/make-tarball.sh RELEASE_COMMIT
# Pins crypto_hash/blake3/rust_servil to RELEASE_COMMIT, which must be on
# GitHub (cargo fetches it from there), locks its dependencies, and writes
# supercop/blake3-servil-core-<commit>.tar.gz in place of the last tarball.
set -e
cd "$(dirname "$0")"
rev=$(git rev-parse "$1")
d=crypto_hash/blake3/rust_servil
# Portable in-place edit (BSD sed's -i takes a backup suffix; GNU sed's does not).
sed 's|rev = "[0-9a-f]*"|rev = "'"$rev"'"|' $d/Cargo.toml > $d/Cargo.toml.tmp
mv $d/Cargo.toml.tmp $d/Cargo.toml
rm -f $d/Cargo.lock
(cd $d && cargo generate-lockfile)
grep -q "rev=$rev" $d/Cargo.lock
tarball=blake3-servil-core-$(echo $rev | cut -c1-7).tar.gz
rm -f blake3-servil-*.tar.gz
# A named payload keeps build output or other stray files out of the submission.
payload='api.h Cargo.lock Cargo.toml description implementors README.md
LICENSE-APACHE LICENSE-BOSL.txt LICENSE-MIT LICENSE-TGPPL src/lib.rs'
for f in $payload; do
  [ -f "$d/$f" ] || { echo "missing $d/$f" >&2; exit 1; }
done
files=$(for f in $payload; do echo "$d/$f"; done)
if tar --version 2>/dev/null | grep -q 'GNU tar'; then
  tar --sort=name --owner=0 --group=0 --numeric-owner --mtime='2026-01-01 00:00Z' -czf "$tarball" $files
else
  echo "non-GNU tar: writing a valid tarball without reproducible metadata" >&2
  tar -czf "$tarball" $files
fi
echo "$tarball:"; tar -tzf "$tarball"
