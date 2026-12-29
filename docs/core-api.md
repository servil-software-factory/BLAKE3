# `blake3-servil-core`'s API

*An overview. The full rustdoc of the latest release is at <https://servil-software-factory.github.io/BLAKE3/>; signatures below reflect the code at this commit.*

`blake3-servil-core` is a fast, single-threaded, strictly `#![no_std]` BLAKE3 library (zero `std`, zero `alloc`, zero Cargo features) supporting Tier 1 native-tuned targets (64-bit little-endian Arm on Linux GNU/musl, macOS, and bare-metal `aarch64-unknown-none`; x86-64 on Linux GNU/musl, Windows `msvc`/`gnu`, and bare-metal `x86_64-unknown-none`, requiring SSSE3 + SSE4.1 at run time) and Tier 2 formally proved targets (Windows Arm64, macOS Intel x86-64, FreeBSD/OpenBSD/NetBSD x86-64/AArch64, 64-bit RISC-V RVV/Zvkb, and Arm Cortex-M33/M52/M55/M85). Every call runs on the calling thread, spawns zero background threads, allocates zero bytes from a Rust allocator, and produces the same digests as official BLAKE3. Every assembly kernel is formally proved against the BLAKE3 specification for the contracts and parameter shapes listed by its Z3 proof harness (including bounded step/group matrices for the multi-step chain and counter-range kernels); the surrounding Rust is checked by Lean 4 API proofs and causal tests.

## Crash-only contract

`blake3-servil-core` is crash-only: it compiles out of the box under both `panic = "abort"` and Cargo's default `panic = "unwind"` (no downstream `Cargo.toml` changes required), carries zero unwind-cleanup logic, does not support `catch_unwind` recovery, and wraps post-preflight mutating paths with a fail-stop abort guard so any panic after mutation begins terminates the process immediately regardless of panic strategy. See the crate root documentation for rationale and alternative BLAKE3 implementations.

## Using the API

Call `initialize()` once at startup before hashing. Hashing functions live in two modules:

- `convenience` takes ordinary `&[u8]` slices and is tuned for occasional calls amid other work.
- `throughput` is tuned for sustained back-to-back calls, writing into caller-supplied buffers and taking 64-byte-aligned `Block`s / `Blocks` / borrowed `Batch`es (`Batch::from_blocks`, `Batch::from_blocks_with`), plain `&[u8]` slices on `TreeHasher::hash`, `TreeHasher::hash_slices`, `update_each`, and `&[[u8; N]]` slices.

This crate is strictly `#![no_std]` with zero `alloc` and zero Cargo features. The crate does not wipe what it held from memory.

`blake3-servil` wraps this crate with `std::io` adapters (`Hasher::update_reader`, `Write`, `OutputReader`'s `Read`/`Seek`), heap-allocated `OwnedBatch::new` and `Packed<N>`, and multithreading via a shared thread pool.

## Crate root

```rust
const BUILD_VERSION  (from `blake3_servil_version`)
const OUT_LEN: usize
const KEY_LEN: usize
const BLOCK_LEN: usize
const CHUNK_LEN: usize
```


- `fn initialize()`  
  Run the startup self-test and detect the CPU.


### `struct Hash`

An output of the default size, 32 bytes, which provides constant-time equality checking.

```rust
const fn as_bytes(&self) -> &[u8; 32]
const fn from_bytes(bytes: [u8; 32]) -> Self
const fn as_slice(&self) -> &[u8]
fn from_slice(bytes: &[u8]) -> Result<Self, TryFromSliceError>
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `From`, `Hash`, `PartialEq`.


### `struct ContextKey`

A hashed key-derivation context returned by `throughput::context_key`, for passing to `Mode::DeriveKeyWith`.

```rust
const fn as_bytes(&self) -> &[u8; 32]
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `PartialEq`.


### `enum Mode<'a>`

Which of BLAKE3's three functions a call computes.

```rust
Plain
Keyed(&'a [u8; 32])
DeriveKey(&'a str)
DeriveKeyWith(&'a ContextKey)
```

Implements: `Clone`, `Copy`.


### `struct OutputReader`

An incremental reader for extended output, returned by `Hasher::finalize_xof`.

```rust
fn fill(&mut self, buf: &mut [u8])
fn position(&self) -> u64
fn set_position(&mut self, position: u64)
```

Implements: `Clone`, `Debug`.


## Module `convenience`

The convenience API.


- `fn hash(input: &[u8]) -> Hash`  
  The hash of `input`, on the calling thread.
- `fn hash_with(mode: Mode<'_>, input: &[u8]) -> Hash`  
  `hash` in any `Mode`.
- `fn hash_xof(mode: Mode<'_>, input: &[u8]) -> OutputReader`  
  The extended output of `input` in `mode`.


### `struct Hasher`

A message's hash, fed in pieces.

```rust
fn new(mode: Mode<'_>) -> Self
fn on_this_core(self) -> Self
fn update(&mut self, input: &[u8]) -> &mut Self
fn finalize(&self) -> Hash
fn finalize_xof(&self) -> OutputReader
```

Implements: `Clone`, `Debug`.


## Module `throughput`

The throughput API, for power users.


- `fn finalize_each<H: BorrowMut<Hasher>>(hashers: &mut [H], out: &mut [[u8; 32]])`  
  The hash of each hasher in `hashers`.
- `fn hash_each(mode: Mode<'_>, items: &[Blocks<'_>], out: &mut [[u8; 32]])`  
  The hash of each message, of any lengths, on the calling thread.
- `fn update_each(hashers: &mut [Hasher], pieces: &[(usize, &[u8])])`  
  Feed each piece to its hasher.
- `fn hash_blocks(mode: Mode<'_>, input: Blocks<'_>) -> Hash`  
  The hash in `mode` of a block-aligned, zero-padded `Blocks` message.
- `fn hash_many<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 32]])`  
  The hashes of a `Batch`'s messages, in `mode`, on the calling thread.
- `fn hash_many_keyed_one(keys: &[[u8; 32]], input: &[u8], out: &mut [[u8; 32]])`  
  Hash one `input` slice under `keys.len()` independent 32-byte keys (`Mode::Keyed(&keys[i])`), writing one 32-byte digest per key into `out`.
- `fn context_key(context: &str) -> ContextKey`  
  Hash a key-derivation context string and return a `ContextKey`.
- `const fn level_of(len: u64) -> u32`  
  The level of whole subtrees of `len` bytes.
- `const fn left_len(len: u64) -> u64`  
  The bytes of the left subtree of a message, or of a subtree, of `len` bytes.


### `struct Batch<'a>`

Messages of one length borrowed in `Block`s, the batch calls' block-aligned input.

```rust
fn from_blocks(blocks: &'a [Block], message_len: usize) -> Self
fn from_blocks_with(blocks: &'a mut [Block], message_len: usize, write_message: impl FnMut(usize, &mut [u8])) -> Self
fn message_len(&self) -> usize
fn len(&self) -> usize
fn is_empty(&self) -> bool
fn blocks(&self) -> &'a [Block]
fn message_blocks(&self, i: usize) -> Blocks<'a>
fn as_part(&self) -> Part<'a>
```

Implements: `Clone`, `Copy`, `Prepared`.


### `struct Block`

64 bytes on a 64-byte boundary.

```rust
const ZERO
fn bytes(blocks: &[Block]) -> &[u8]
fn bytes_mut(blocks: &mut [Block]) -> &mut [u8]
fn from_bytes(bytes: &[u8]) -> Option<&[Block]>
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `PartialEq`.


### `struct Blocks<'a>`

One message borrowed in 64-byte-aligned `Block`s, with every byte past `len` in its final block guaranteed zero (or empty when `len == 0`).

```rust
const EMPTY
fn from_mut(blocks: &'a mut [Block], len: usize) -> Self
fn from_zero_padded(blocks: &'a [Block], len: usize) -> Option<Self>
fn from_bytes_zero_padded(bytes: &'a [u8], len: usize) -> Option<Self>
fn blocks(&self) -> &'a [Block]
fn len(&self) -> usize
fn is_empty(&self) -> bool
fn as_bytes(&self) -> &'a [u8]
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `From`, `PartialEq`, `Send`, `Sync`.


### `struct Part<'a>`

Checked borrowed view of a batch's messages, in place.

```rust
fn bytes(&self) -> &'a [u8]
fn message_len(&self) -> usize
fn slot(&self) -> usize
fn len(&self) -> usize
fn is_empty(&self) -> bool
fn part(&self, messages: Range<usize>) -> Part<'a>
```

Implements: `Clone`, `Copy`, `Prepared`.


### `trait Prepared`

A batch of messages ready to borrow as a checked `Part` view for `hash_many` and `TreeHasher::hash_many`.

```rust
fn as_part(&self) -> Part<'_>
fn part(&self, messages: Range<usize>) -> Part<'_>
```


### `struct Cv`

The chaining value of a **whole** subtree, with its place.

```rust
const fn at(level: u32, index: u64, bytes: [u8; 32]) -> Self
const fn as_bytes(&self) -> &[u8; 32]
const fn level(&self) -> u32
const fn index(&self) -> u64
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `PartialEq`.


### `struct LastCv`

The chaining value of a message's **last** subtree, with its place and length.

```rust
const fn at(first_chunk: u64, len: u64, bytes: [u8; 32]) -> Self
const fn as_bytes(&self) -> &[u8; 32]
const fn first_chunk(&self) -> u64
const fn len(&self) -> u64
```

Implements: `Clone`, `Copy`, `Debug`, `Eq`, `From`, `PartialEq`.


### `struct TreeHasher`

A `Mode` prepared for a program that builds or verifies a BLAKE3 tree itself (verified streaming, an outboard, a tree hashed in parts on other machines).

```rust
fn new(mode: Mode<'_>) -> Self
fn on_this_core(self) -> Self
fn hash(&self, input: &[u8]) -> Hash
fn hash_slices(&self, slices: &[&[u8]]) -> Hash
fn hash_many<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 32]])
fn hasher(&self) -> Hasher
fn compressor(&self) -> Compressor
fn hash_each(&self, items: &[Blocks<'_>], out: &mut [[u8; 32]])
fn hash_blocks(&self, input: Blocks<'_>) -> Hash
fn subtree_cv(&self, level: u32, index: u64, input: &[u8]) -> Cv
fn last_cv(&self, first_chunk: u64, input: &[u8]) -> LastCv
fn parent_cv(&self, left: &Cv, right: &Cv) -> Cv
fn last_parent_cv(&self, left: &Cv, right: &LastCv) -> LastCv
fn parent_cvs<'a>(&self, children: &[Cv], out: &'a mut [MaybeUninit<Cv>]) -> &'a mut [Cv]
fn root_hash(&self, left: &Cv, right: &LastCv, len: u64) -> Hash
```

Implements: `Clone`.


### `struct MerklePaths<'a>`

Checked borrowed descriptor of parallel binary Merkle authentication paths of uniform height for `Compressor::compress_merkle_paths_16`.

```rust
fn from_nodes(records: &'a [[u8; 16]], record_stride: usize, height: usize, indices: &'a [u32], node_base_counters: &'a [u64], level_stride: u64) -> Self
fn from_leaves(records: &'a [[u8; 16]], record_stride: usize, height: usize, indices: &'a [u32], leaf_counters: &'a [u64], node_base_counters: &'a [u64], level_stride: u64) -> Self
const fn len(&self) -> usize
const fn is_empty(&self) -> bool
const fn height(&self) -> usize
```

Implements: `Clone`, `Copy`.


### `struct Compressor`

A prepared single-block (`<= 64 B`) 64-bit counter-tweak BLAKE3 compressor, separated cleanly from `TreeHasher`'s multi-chunk Merkle-tree API (useful for hash-based signatures, PRFs, hash chains, and Merkle-path constructions).

```rust
fn new(mode: Mode<'_>) -> Self
fn on_this_core(self) -> Self
fn compress_at(&self, input: &[u8], counter: u64) -> Hash
fn compress_at_16(&self, input: &[u8], counter: u64) -> [u8; 16]
fn compress_many_at<const N: usize, const OUT: usize>(&self, inputs: &[[u8; N]], counters: &[u64], out: &mut [[u8; OUT]])
fn compress_many_32_sequential<const OUT: usize>(&self, inputs: &[[u8; 32]], start_counter: u64, out: &mut [[u8; OUT]])
fn compress_counter_range<const OUT: usize>(&self, input: &[u8], start_counter: u64, out: &mut [[u8; OUT]])
fn compress_chains_16(&self, init: &[[u8; 16]], base_counters: &[u64], steps: u32, out: &mut [[u8; 16]])
fn compress_chains_16_strided(&self, init: &[[u8; 16]], start_counter: u64, lane_stride: u32, steps: u32, out: &mut [[u8; 16]])
fn compress_merkle_path_16(&self, leaf: &[u8; 16], auth_path: &[[u8; 16]], leaf_index: u32, base_counter: u64, level_stride: u64) -> [u8; 16]
fn compress_merkle_paths_16(&self, paths: MerklePaths<'_>, out: &mut [[u8; 16]])
```

Implements: `Clone`.
