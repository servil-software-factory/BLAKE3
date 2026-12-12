#!/bin/bash
# Run under bench-turn, one instance per native machine. Does 0.19.0 improve a 64 KiB in-memory reader (with and without length hint) and a continuing 4 KiB XOF fill vs 0.17.0? No file I/O. Compare 16 pairs with fresh layouts, alternating order, 22 batches of ~20 ms, all three cases judged together (FDR 5%, margin 5%). Discard both runs if either was busy, retry once then stop.
set -euo pipefail
. ~/.cargo/env
cd "$(dirname "$0")"
root=$PWD
old=10bd9188cd6a20e6f04e93af4dab902df51db476
new=5cc7add08829196f0e1d7181c1e351d8204127aa
bench=123c21f2a647290e2a1f2bb446743317031aa625
mkdir -p data
for name in old new bench; do
  repo=BLAKE3; if [[ $name == bench ]]; then repo=bench-hashes; fi
  if [[ ! -d $name ]]; then git -C "$HOME/work/$repo" worktree add -q --detach "$root/$name" "${!name}"; fi
  test "$(git -C "$name" rev-parse HEAD)" = "${!name}"
  test -z "$(git -C "$name" status --porcelain --untracked-files=no)"
done
{ uname -srm; lscpu | grep 'Model name'; rustc -Vv; echo "old $old new $new clocks $bench"; sha256sum run.sh measure.rs compare.rs; } | tee data/provenance.txt
# Use native objects: the bench's fat-LTO profile emits LLVM bitcode newer
# than the system lld that randomizes the .text sections.
(cd bench && cargo build -q --profile release-nolto --locked -p clocks)
for side in old new; do (cd "$side" && sh tools/ci-locked.sh build -q --release -p blake3-servil); done
common=(--edition=2024 -O -L dependency=bench/target/release-nolto/deps --extern clocks=bench/target/release-nolto/libclocks.rlib)
rustc "${common[@]}" compare.rs -o summarize
cpu=$(python3 -c 'import os;print(min(os.sched_getaffinity(0)))')
echo "cpu $cpu" >> data/provenance.txt
for seed in {1..16}; do
 for side in old new; do
   rustc "${common[@]}" -C linker=clang -C link-arg=-fuse-ld=lld -C "link-arg=-Wl,--shuffle-sections=.text.*=$seed" -L "dependency=$side/target/release/deps" --extern "blake3_servil=$side/target/release/libblake3_servil.rlib" measure.rs -o "$side.bin"
 done
 if [[ ${1:-} == --build-only ]]; then echo BUILDS_OK; exit 0; fi
 order='old new'; if ((seed%2==0)); then order='new old'; fi
 for attempt in 1 2; do
  busy=0
  for side in $order; do
    rc=0; taskset -c "$cpu" "./$side.bin" > "data/$seed-$side.tsv" 2> "data/$seed-$side.load" || rc=$?
    case $rc in 0) ;; 75) busy=1;; *) tail -n 8 "data/$seed-$side.load"; exit "$rc";; esac
  done
  if [[ $busy == 0 ]]; then break; fi
  for side in $order; do for ext in tsv load; do mv "data/$seed-$side.$ext" "data/$seed-$side.busy-$attempt.$ext"; done; done
 done
 test "$busy" = 0 || { echo "pair $seed busy twice"; exit 1; }
 echo "quiet pair $seed/16"
done
cd data
../summarize | tee summary.tsv
echo FEATURE_OK
