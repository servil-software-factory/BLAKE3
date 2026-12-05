# `blake3-servil-core`'s API

*An overview. The full rustdoc of the latest release is at <https://servil-software-factory.github.io/BLAKE3/>; signatures below reflect the code at this commit.*

`blake3-servil-core` is a fast, single-threaded, strictly `#![no_std]` BLAKE3 library (zero `std`, zero `alloc`, zero Cargo features) for 64-bit little-endian Arm (Linux GNU/musl, macOS, and bare-metal `aarch64-unknown-none`) and x86-64 (Linux GNU/musl and bare-metal `x86_64-unknown-none`; requires SSSE3 + SSE4.1 at run time). Every call runs on the calling thread, spawns zero background threads, allocates zero bytes from a Rust allocator, and produces the same digests as official BLAKE3. Every assembly kernel is formally proved against the BLAKE3 specification for the contracts and parameter shapes listed by its Z3 proof harness (including bounded step/group matrices for the multi-step chain and counter-range kernels); the surrounding Rust is tested.

## Using the API

Call `initialize()` once at startup before hashing. Hashing functions live in two modules:

- `convenience` takes ordinary `&[u8]` slices and is tuned for occasional calls amid other work.
- `throughput` is tuned for sustained back-to-back calls, writing into caller-supplied buffers and taking 64-byte-aligned `Block`s / borrowed `Batch`es (`Batch::from_blocks`, `Batch::from_blocks_with`), plain `&[u8]` slices on `TreeHasher::hash`, `update_each`, `hash_counter_range`, and `&[[u8; N]]` slices.

This crate is strictly `#![no_std]` with zero `alloc` and zero Cargo features. The crate does not wipe what it held from memory.

`blake3-servil` wraps this crate with `std::io` adapters (`Hasher::update_reader`, `Write`, `OutputReader`'s `Read`/`Seek`), heap-allocated `Batch::new` and `Packed<N>`, and multithreading via a shared thread pool.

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
fn to_hex(&self) -> HexHash
fn from_hex(hex: impl AsRef<[u8]>) -> Result<Self, HexError>
```

Implements: `Clone`, `Copy`, `Debug`, `Display`, `Eq`, `From`, `FromStr`, `Hash`, `PartialEq`.


### `struct HexHash`

The 64 lowercase hexadecimal characters of a `Hash`, held inline with no heap allocation.

```rust
fn as_str(&self) -> &str
fn as_bytes(&self) -> &[u8; 64]
```

Implements: `AsRef`, `Borrow`, `Clone`, `Copy`, `Debug`, `Deref`, `Display`, `Eq`, `Hash`, `Ord`, `PartialEq`, `PartialOrd`.


### `struct HexError`

The error type for `Hash::from_hex`.

Implements: `Clone`, `Debug`, `Display`, `Error`.


### `type_alias ContextKey`

An alias to distinguish `context_key` outputs from other keys.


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
fn new(mode: Mode<'_>, length_hint: Option<u64>) -> Self
fn update(&mut self, input: &[u8]) -> &mut Self
fn update_with(&mut self, input: &[u8], min_len: usize, halves: &dyn Fn(&TreeHasher, u32, u64, &[u8]) -> [Cv; 2]) -> &mut Self
fn finalize(&self) -> Hash
fn finalize_xof(&self) -> OutputReader
```

Implements: `Clone`, `Debug`.


## Module `throughput`

The throughput API, for power users.


- `fn finalize_each(hashers: &mut [Hasher], which: &[usize], out: &mut [[u8; 32]])`  
  The hash of each message `which` names.
- `fn hash_each(mode: Mode<'_>, items: &[(&[Block], usize)], out: &mut [[u8; 32]])`  
  The hash of each message, of any lengths, on the calling thread.
- `fn update_each(hashers: &mut [Hasher], pieces: &[(usize, &[u8])])`  
  Feed each piece to its hasher.
- `fn hash(mode: Mode<'_>, input: &[Block], len: usize) -> Hash`  
  The hash in `mode` of the message of `len` bytes that starts `input`.
- `fn hash_many<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 32]])`  
  The hashes of a `Batch`'s messages, in `mode`, on the calling thread.
- `fn hash_many_trunc16<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 16]])`  
  The first 16 bytes of each digest in a batch, in `mode`.
- `fn hash_many_trunc20<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 20]])`  
  The first 20 bytes of each digest in a batch, in `mode`.
- `fn hash_many_xof40<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 40]])`  
  The first 40 bytes of each extended output (`XOF`) in a batch, in `mode`.
- `fn hash_many_trunc24<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 24]])`  
  The first 24 bytes of each digest in a batch, in `mode`.
- `fn hash_many_xof48<P: Prepared + ?Sized>(mode: Mode<'_>, batch: &P, out: &mut [[u8; 48]])`  
  The first 48 bytes of each extended output (`XOF`) in a batch, in `mode`.
- `fn hash_pairs_16_trunc16(mode: Mode<'_>, prefix: &[u8; 12], start_u: u32, children: &[[u8; 16]], out: &mut [[u8; 16]])`  
  Fold `out.len()` adjacent 16-byte child pairs into 16-byte parent digests in `mode`, with a shared 12-byte domain prefix and an auto-incrementing 32-bit little-endian counter `start_u.wrapping_add(i)` for `i in 0..out.len()`.
- `fn hash_pairs_20_trunc20(mode: Mode<'_>, prefix: &[u8; 12], start_u: u32, children: &[[u8; 20]], out: &mut [[u8; 20]])`  
  Fold `out.len()` adjacent 20-byte child pairs into 20-byte parent digests in `mode`, with a shared 12-byte domain prefix and an auto-incrementing 32-bit little-endian counter `start_u.wrapping_add(i)` for `i in 0..out.len()`.
- `fn hash_pairs_24_trunc24(mode: Mode<'_>, prefix: &[u8; 12], start_u: u32, children: &[[u8; 24]], out: &mut [[u8; 24]])`  
  Fold `out.len()` adjacent 24-byte child pairs into 24-byte parent digests in `mode`, with a shared 12-byte domain prefix and an auto-incrementing 32-bit little-endian counter `start_u.wrapping_add(i)` for `i in 0..out.len()`.
- `fn hash_merkle_path_16(mode: Mode<'_>, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 16], siblings: &[[u8; 16]]) -> [u8; 16]`  
  Climb `siblings.len()` Merkle authentication-path levels from a 16-byte `leaf` in `mode`, hashing at each level `h in 0..siblings.len()` the 48-byte single-block message (`48 B -> 16 B` per level).
- `fn hash_merkle_path_20(mode: Mode<'_>, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 20], siblings: &[[u8; 20]]) -> [u8; 20]`  
  Climb `siblings.len()` Merkle authentication-path levels from a 20-byte `leaf` in `mode`, hashing at each level `h in 0..siblings.len()` the 56-byte single-block message (`56 B -> 20 B` per level).
- `fn hash_merkle_path_24(mode: Mode<'_>, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 24], siblings: &[[u8; 24]]) -> [u8; 24]`  
  Climb `siblings.len()` Merkle authentication-path levels from a 24-byte `leaf` in `mode`, hashing at each level `h in 0..siblings.len()` the 64-byte single-block message (`64 B -> 24 B` per level).
- `fn hash_counter_range(mode: Mode<'_>, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; 32]])`  
  Hash `out.len()` single-block messages derived from `template` (`4..=64` bytes) in `mode`, replacing the 4-byte little-endian word at byte offset `counter_word * 4` with `start.wrapping_add(i)` (modulo 2^32) for `i in 0..out.len()`.
- `fn hash_counter_range_trunc16(mode: Mode<'_>, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; 16]])`  
  Hash `out.len()` single-block messages derived from `template` (`4..=64` bytes) in `mode`, replacing the 4-byte little-endian word at byte offset `counter_word * 4` with `start.wrapping_add(i)` (modulo 2^32) for `i in 0..out.len()`, writing the first 16 bytes of each BLAKE3 digest.
- `fn find_counter_range(mode: Mode<'_>, template: &[u8], counter_word: usize, start: u32, count: u64, mask: u32, target: u32, matches: &mut [(u32, [u8; 32])]) -> usize`  
  Search `count` consecutive single-block messages derived from `template` (`4..=64` bytes) in `mode`, replacing the 4-byte little-endian word at byte offset `counter_word * 4` with `start.wrapping_add(off as u32)` for `off in 0..count`, for digests whose first little-endian 32-bit word `word0 = u32::from_le_bytes(digest[..4])` satisfies `(word0 & mask) == target`.
- `fn hash_chains_32_trunc16(mode: Mode<'_>, init: &[[u8; 32]], steps: u32, out: &mut [[u8; 16]])`  
  Evaluate `init.len()` independent 32-byte iterated hash chains in `mode`, advancing each chain by `steps` iterations and writing its final 16-byte state to `out[i]` (#584).
- `fn hash_chains_varlen_32_trunc16(mode: Mode<'_>, init: &[[u8; 32]], steps: &[u32], out: &mut [[u8; 16]])`  
  Variable-step counterpart to `hash_chains_32_trunc16` that advances chain `i` by `steps[i]` iterations in `mode` and writes its final 16-byte state to `out[i]` (uses bounded stack waves of at most 128 nonzero chains — 64 on Cortex-M MVE — with zero heap allocation; #584).
- `fn hash_chains_36_trunc20(mode: Mode<'_>, init: &[[u8; 36]], steps: u32, out: &mut [[u8; 20]])`  
  Evaluate `init.len()` independent 36-byte iterated hash chains in `mode`, advancing each chain by `steps` iterations and writing its final 20-byte state to `out[i]`.
- `fn hash_chains_varlen_36_trunc20(mode: Mode<'_>, init: &[[u8; 36]], steps: &[u32], out: &mut [[u8; 20]])`  
  Variable-step counterpart to `hash_chains_36_trunc20` that advances chain `i` by `steps[i]` iterations in `mode` and writes its final 20-byte state to `out[i]` (uses bounded stack waves of at most 128 nonzero chains — 64 on Cortex-M MVE — with zero heap allocation).
- `fn hash_chains_40_trunc24(mode: Mode<'_>, init: &[[u8; 40]], steps: u32, out: &mut [[u8; 24]])`  
  Evaluate `init.len()` independent 40-byte iterated hash chains in `mode`, advancing each chain by `steps` iterations and writing its final 24-byte state to `out[i]`.
- `fn hash_chains_varlen_40_trunc24(mode: Mode<'_>, init: &[[u8; 40]], steps: &[u32], out: &mut [[u8; 24]])`  
  Variable-step counterpart to `hash_chains_40_trunc24` that advances chain `i` by `steps[i]` iterations in `mode` and writes its final 24-byte state to `out[i]` (uses bounded stack waves of at most 128 nonzero chains — 64 on Cortex-M MVE — with zero heap allocation).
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


### `struct Part<'a>`

Some of a batch's messages, in place.

Implements: `Clone`, `Copy`, `Prepared`.


### `trait Prepared`

The batch calls' input.

```rust
fn part(&self, messages: Range<usize>) -> Part<'_>
```


### `struct Cv`

The chaining value of a **whole** subtree, with its place.

```rust
const fn unset() -> Self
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
fn hash_many<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 32]])
fn hash_many_trunc16<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 16]])
fn hash_many_trunc20<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 20]])
fn hash_many_xof40<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 40]])
fn hash_many_trunc24<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 24]])
fn hash_many_xof48<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 48]])
fn hash_pairs_16_trunc16(&self, prefix: &[u8; 12], start_u: u32, children: &[[u8; 16]], out: &mut [[u8; 16]])
fn hash_pairs_20_trunc20(&self, prefix: &[u8; 12], start_u: u32, children: &[[u8; 20]], out: &mut [[u8; 20]])
fn hash_pairs_24_trunc24(&self, prefix: &[u8; 12], start_u: u32, children: &[[u8; 24]], out: &mut [[u8; 24]])
fn hash_merkle_path_16(&self, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 16], siblings: &[[u8; 16]]) -> [u8; 16]
fn hash_merkle_path_20(&self, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 20], siblings: &[[u8; 20]]) -> [u8; 20]
fn hash_merkle_path_24(&self, prefix: &[u8; 12], start_h: u8, leaf_index: u64, leaf: &[u8; 24], siblings: &[[u8; 24]]) -> [u8; 24]
fn hash_counter_range(&self, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; 32]])
fn hash_counter_range_trunc16(&self, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; 16]])
fn find_counter_range(&self, template: &[u8], counter_word: usize, start: u32, count: u64, mask: u32, target: u32, matches: &mut [(u32, [u8; 32])]) -> usize
fn hash_chains_32_trunc16(&self, init: &[[u8; 32]], steps: u32, out: &mut [[u8; 16]])
fn hash_chains_varlen_32_trunc16(&self, init: &[[u8; 32]], steps: &[u32], out: &mut [[u8; 16]])
fn hash_chains_36_trunc20(&self, init: &[[u8; 36]], steps: u32, out: &mut [[u8; 20]])
fn hash_chains_varlen_36_trunc20(&self, init: &[[u8; 36]], steps: &[u32], out: &mut [[u8; 20]])
fn hash_chains_40_trunc24(&self, init: &[[u8; 40]], steps: u32, out: &mut [[u8; 24]])
fn hash_chains_varlen_40_trunc24(&self, init: &[[u8; 40]], steps: &[u32], out: &mut [[u8; 24]])
fn hash_each(&self, items: &[(&[Block], usize)], out: &mut [[u8; 32]])
fn subtree_cv(&self, level: u32, index: u64, input: &[u8]) -> Cv
fn subtree_halves(&self, level: u32, index: u64, input: &[u8]) -> [Cv; 2]
fn last_cv(&self, first_chunk: u64, input: &[u8]) -> LastCv
fn parent_cv(&self, left: &Cv, right: &Cv) -> Cv
fn last_parent_cv(&self, left: &Cv, right: &LastCv) -> LastCv
fn parent_cvs(&self, children: &[Cv], out: &mut [Cv])
fn root_hash(&self, left: &Cv, right: &LastCv, len: u64) -> Hash
fn root_output(&self, left: &Cv, right: &LastCv, len: u64) -> OutputReader
```

Implements: `Clone`.
