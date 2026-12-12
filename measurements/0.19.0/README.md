# BLAKE3-Servil 0.19.0: reading input and generating output

<img src="results/reader-xof.svg" alt="Median single-threaded throughput on two AMD CPUs. Both read 64 KiB faster. Extended output improved on EPYC 7443 but stayed level on Ryzen 7 9700X.">

These are in-memory operations, not file or disk benchmarks. Each reader call creates a plain hasher, feeds 65,536 bytes from a Rust `Cursor` through `update_reader` and finalizes. The two cases supply either `None` or the exact length. The output test fills the next 4,096 bytes from one continuing extended-output reader; it does not restart the hash on each call.

- [Driver](rc0190-feature/run.sh), [measurement code](rc0190-feature/measure.rs), [paired comparison](rc0190-feature/compare.rs), [chart generator](rc0190-feature/chart.py)
- [Ryzen 7 9700X raw measurements, load readings and provenance](results/x86-9700x/features/) · [EPYC 7443 raw measurements, load readings and provenance](results/x86-avx2/features/)
- [Published bench-hashes maps](https://servil-software-factory.github.io/bench-hashes/) cover other workloads. These supplemental probes use [bench-hashes clocks](https://github.com/servil-software-factory/bench-hashes/tree/123c21f2a647290e2a1f2bb446743317031aa625/clocks), not the maps' all-cells workload.

## Reproduce

Regenerate the chart with `python3 rc0190-feature/chart.py` from this directory. The generator checks the driver and source hashes against both machines' provenance files. It reads 16 alternating old/new pairs per CPU. Each run has a fresh link layout and 22 batches per operation. Within each run the rate is total bytes divided by total wall nanoseconds (decimal GB/s). Bars show medians of the 16 run rates; speedups divide the unrounded new median by the old. The companion `summary.tsv` instead reports means of per-run times and the paired geometric time ratio; it is not the chart statistic.

To collect new data use a quiet native x86-64 Linux host with performance counters enabled, Rust 1.99.1, cargo, clang, lld and taskset. Use a dedicated machine and run under `bench-turn` if using the factory fleet. Put full Git clones of [BLAKE3](https://github.com/servil-software-factory/BLAKE3) and [bench-hashes](https://github.com/servil-software-factory/bench-hashes) at `$HOME/work/BLAKE3` and `$HOME/work/bench-hashes`. Ensure the revisions in the driver are fetched. Copy `run.sh`, `measure.rs` and `compare.rs` together to an empty directory outside the clones and run `bash run.sh` there. The script writes `data/` next to itself; keep that separate from the original records. It compares [0.17.0](https://github.com/servil-software-factory/BLAKE3/commit/10bd9188cd6a20e6f04e93af4dab902df51db476) with [0.19.0](https://github.com/servil-software-factory/BLAKE3/commit/5cc7add08829196f0e1d7181c1e351d8204127aa). Each raw TSV row gives case, start ns, calls, wall ns, calling-thread cycles, instructions and an output witness. The driver rejects a pair if either run has a busy window, retries that pair once, then stops on another busy reading.

Measured by the BLAKE3-Servil maintainers on December 12, 2026. Different CPUs, compiler versions and workloads can give different results.
