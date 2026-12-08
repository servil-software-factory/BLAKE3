# `crypto_hash/blake3/rust_servil`

BLAKE3, in the default hashing mode with a 256-bit output, implemented by the
single-threaded `blake3-servil-core` Rust crate at the release pinned in
`Cargo.lock` (0.16.0, commit 54849b46a5357dfb1f61c41038f8ac93fd2ee4a0). The crate has no
third-party runtime dependencies and selects its x86-64 or AArch64 kernels at
run time.

SUPERCOP has no setup hook for `crypto_hash`, so the wrapper runs
`blake3_servil_core::initialize()` once before `main()` through the platform's
standard constructor section (`.init_array` on ELF, `__DATA,__mod_init_func` on
Apple platforms, with a `std::sync::Once` fallback), then calls the crate's
ordinary single-message hashing API.

## License

Copyright (c) the BLAKE3-Servil contributors.

This implementation is licensed, at your choice, under:

- the MIT license (`LICENSE-MIT`);
- the Apache License, Version 2.0 (`LICENSE-APACHE`);
- the Transitive Grace Period Public Licence version 1.0 (`LICENSE-TGPPL`):
  *Licensed under the Transitive Grace Period Public Licence version 1.0*;
- the Bootstrap Open Source Licence version 1.0 (`LICENSE-BOSL.txt`):
  *Licensed under the Bootstrap Open Source Licence version 1.0*.

Upstream BLAKE3's code is used under its authors' CC0 dedication.

This implementation is not submitted with a claim of SUPERCOP copyright
protection level 0; the license choices above govern its distribution.