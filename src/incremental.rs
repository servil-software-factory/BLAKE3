//! The Hasher: a message fed in pieces, on the calling thread (the
//! convenience API exports it; the throughput API's free functions take
//! it to other cores and in groups).

use super::*;
use crate::throughput::{Cv, TreeHasher};

/// A message's hash, fed in pieces: [`update`](Hasher::update) with each
/// piece, in order, then [`finalize`](Hasher::finalize). The pieces may be
/// of any lengths; the hash is the same as [`hash`](convenience::hash) of them all at once.
/// Every call runs on the calling thread and returns with its input
/// incorporated. For other cores, the crate `blake3-servil-multithreaded` has
/// `throughput::update_multithreaded`; for many messages at once,
/// `throughput::update_each`.
///
/// A `Hasher` is 26 KiB (it holds short pieces until it has 16 KiB to
/// hash at once, and rows of chaining values, so that parents are hashed
/// side by side); box it where that matters. It touches what it uses: a
/// short message touches its first block.
///
/// # Crash-only contract
///
/// `blake3-servil-core` is crash-only and does not support recovering a
/// `Hasher` after a panic via `catch_unwind`. See the crate's
/// [crash-only contract](crate#crash-only-contract-no-catch_unwind).
///
/// # Examples
///
/// ```
/// # blake3_servil_core::initialize();
/// // Hash an input incrementally.
/// let mut hasher = blake3_servil_core::convenience::Hasher::new(blake3_servil_core::Mode::Plain);
/// hasher.update(b"foo");
/// hasher.update(b"bar");
/// hasher.update(b"baz");
/// // finalize borrows the Hasher: more updates may follow it.
/// assert_eq!(hasher.finalize(), blake3_servil_core::convenience::hash(b"foobarbaz"));
///
/// // Extended output.
/// let mut output = [0; 1000];
/// let mut hasher = blake3_servil_core::convenience::Hasher::new(blake3_servil_core::Mode::Plain);
/// hasher.update(b"foobarbaz");
/// let mut output_reader = hasher.finalize_xof();
/// output_reader.fill(&mut output);
/// assert_eq!(&output[..32], blake3_servil_core::convenience::hash(b"foobarbaz").as_bytes());
/// ```
///
/// # Trait implementations
///
/// - `Clone` copies the hashing state (26 KiB: the key, the tree so far and
///   up to the last 16 KiB of the message's bytes), so both hashers go on
///   with the same message, each alone; nothing wipes either copy when it
///   is dropped.
/// - `Debug` shows the mode flags and platform, keeping the key and message
///   private.
pub struct Hasher {
    core: HasherCore,
    stage: stage::Stage,
}

impl Clone for Hasher {
    #[inline]
    fn clone(&self) -> Self {
        Self { core: self.core.clone(), stage: self.stage.clone() }
    }

    #[inline]
    fn clone_from(&mut self, source: &Self) {
        self.core.clone_from(&source.core);
        self.stage.clone_from(&source.stage);
    }
}

/// The bytes a Hasher gathers before they hash side by side: 16 chunks on
/// 64-bit targets (the widest kernels' lanes), 4 chunks on Arm Cortex-M55/M85
/// Helium MVE (matching its 4-lane kernel), or 1 chunk on scalar Arm Cortex-M.
#[cfg(not(target_arch = "arm"))]
pub(crate) const STAGE_LEN: usize = 16 * CHUNK_LEN;
#[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
pub(crate) const STAGE_LEN: usize = 4 * CHUNK_LEN;
#[cfg(all(target_arch = "arm", not(blake3_cortex_m_mve)))]
pub(crate) const STAGE_LEN: usize = CHUNK_LEN;

/// The stage buffer and its initialized-prefix length, kept private so
/// `len <= STAGE_LEN`, `buf[..len]` initialized, and (when `len > 0`)
/// `buf[..BLOCK_LEN]` zero-padded past `len` hold by construction.
mod stage {
    use crate::{BLOCK_LEN, STAGE_LEN};

    pub(crate) struct Stage {
        len: usize,
        buf: [core::mem::MaybeUninit<u8>; STAGE_LEN],
    }

    impl Clone for Stage {
        #[inline]
        fn clone(&self) -> Self {
            Self { len: self.len, buf: self.buf }
        }

        #[inline]
        fn clone_from(&mut self, source: &Self) {
            // Copy the live bytes, and with any staged the whole first block
            // (`first_block`; an empty stage's is unwritten, and never read);
            // the rest of the capacity is overwritten before it becomes input.
            let prefix = &source.buf[..if source.len == 0 { 0 } else { source.len.max(BLOCK_LEN) }];
            self.len = source.len;
            self.buf[..prefix.len()].copy_from_slice(prefix);
        }
    }

    impl Stage {
        #[inline(always)]
        pub(crate) fn new() -> Self {
            Self { len: 0, buf: [core::mem::MaybeUninit::uninit(); STAGE_LEN] }
        }

        #[inline(always)]
        pub(crate) fn len(&self) -> usize {
            self.len
        }

        #[inline(always)]
        pub(crate) fn is_empty(&self) -> bool {
            self.len == 0
        }

        #[inline(always)]
        pub(crate) fn clear(&mut self) {
            self.len = 0;
        }

        /// The message's first block, padded with zeros, while the message is
        /// a block or less and whole in the stage. An empty stage's is a block
        /// of zeros apart (a new Hasher's stage is unwritten, and a reset one's
        /// holds the last message).
        #[inline(always)]
        #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
        pub(crate) fn first_block(&self) -> &[u8; BLOCK_LEN] {
            static EMPTY: [u8; BLOCK_LEN] = [0; BLOCK_LEN];
            if self.len == 0 {
                return &EMPTY;
            }
            // Sound: when `self.len > 0`, `append`, `pad_first_block`, and
            // `clone_from` initialize `buf[..BLOCK_LEN]` with zeros past `len`.
            unsafe { &*(self.buf.as_ptr() as *const [u8; BLOCK_LEN]) }
        }

        /// The bytes gathered in the stage.
        #[inline(always)]
        pub(crate) fn as_bytes(&self) -> &[u8] {
            // Sound: `self.len <= STAGE_LEN` and `buf[..self.len]` were written.
            unsafe { core::slice::from_raw_parts(self.buf.as_ptr() as *const u8, self.len) }
        }

        /// Copy `bytes` into the stage after what it holds. Under a block
        /// into an empty stage, the rest of the first block is zeroed.
        pub(crate) fn append(&mut self, bytes: &[u8]) {
            assert!(bytes.len() <= STAGE_LEN - self.len, "staged bytes exceed STAGE_LEN");
            crate::counted(crate::Counted::Staged);
            if self.len == 0 {
                // (From a block up there is nothing left of the block to zero.)
                self.buf[bytes.len().min(BLOCK_LEN)..BLOCK_LEN].fill(core::mem::MaybeUninit::new(0));
            }
            self.buf[self.len..self.len + bytes.len()].write_copy_of_slice(bytes);
            self.len += bytes.len();
        }

        /// Store `input` (at most `BLOCK_LEN` bytes) into an empty stage as one
        /// zero-padded block in the 16-byte pieces `finalize`'s kernel loads.
        #[cfg(target_arch = "x86_64")]
        #[inline(always)]
        pub(crate) fn pad_first_block(&mut self, input: &[u8]) {
            assert!(self.len == 0 && input.len() <= BLOCK_LEN, "pad_first_block requires empty stage and at most one block");
            let first: &mut [core::mem::MaybeUninit<u8>; BLOCK_LEN] = (&mut self.buf[..BLOCK_LEN]).try_into().expect("STAGE_LEN >= BLOCK_LEN");
            crate::chunk_root::pad_block(first, input);
            self.len = input.len();
        }

        /// Clear the stage length first (so a panic in `f` never leaves stale
        /// staged bytes), then pass the previously staged bytes to `f`.
        #[inline(always)]
        pub(crate) fn take_with(&mut self, f: impl FnOnce(&[u8])) {
            let len = core::mem::replace(&mut self.len, 0);
            // Sound: `buf[..len]` were written before `self.len` was cleared,
            // and `self.buf` is not mutated while `bytes` is borrowed by `f`.
            let bytes = unsafe { core::slice::from_raw_parts(self.buf.as_ptr() as *const u8, len) };
            f(bytes);
        }

        #[cfg(test)]
        pub(crate) fn fill_from_for_test(&mut self, start: usize, byte: u8) {
            self.buf[start..].fill(core::mem::MaybeUninit::new(byte));
        }

        /// # Safety
        ///
        /// The test caller must have initialized `self.buf[i]` before reading it.
        #[cfg(test)]
        pub(crate) unsafe fn byte_for_test(&self, i: usize) -> u8 {
            // Sound: caller's precondition.
            unsafe { self.buf[i].assume_init() }
        }
    }
}

/// The tree's state behind a [`Hasher`]: its immutable prepared mode,
/// its chunk, and the chaining values of its finished subtrees.
pub(crate) struct HasherCore {
    domain: Domain,
    chunk_state: ChunkState,
    // The stack size is MAX_DEPTH + 1 because we do lazy merging. For example,
    // with 7 chunks, we have 3 entries in the stack. Adding an 8th chunk
    // requires a 4th entry, rather than merging everything down to 1, because
    // we don't know whether more input is coming (official BLAKE3's
    // reference implementation merges eagerly instead).
    cv_stack: CvStack,
}

impl Clone for HasherCore {
    fn clone(&self) -> Self {
        Self { domain: self.domain, chunk_state: self.chunk_state.clone(), cv_stack: self.cv_stack.clone() }
    }

    /// In place, field by field: the stack copies the entries it holds
    /// (a clone made and then moved here would copy 10 KiB twice).
    fn clone_from(&mut self, source: &Self) {
        self.domain = source.domain;
        self.chunk_state.clone_from(&source.chunk_state);
        self.cv_stack.clone_from(&source.cv_stack);
    }
}

/// Check that `incoming` more bytes after `count` stay within BLAKE3's
/// `2^64 - 1` byte message domain.
#[inline(always)]
fn check_input_room(count: u64, incoming: usize) {
    assert!(incoming as u64 <= u64::MAX - count, "BLAKE3 messages contain at most 2^64 - 1 bytes (have {count}, adding {incoming})");
}

/// What the Hasher's kernels take from the library (hasher::Hooks): with
/// `pooled`, subtrees of the given size and more on the pool; whole
/// subtrees on `platform` (an SME2 turn's); `chunk_platform`, the chunk
/// state's, otherwise.
struct HasherHooks<'a> {
    domain: &'a Domain,
    chunk_platform: Platform,
    platform: Platform,
    pooled: Option<&'a Pool<'a>>,
}

/// The callback and threshold that one call of Hasher::update_with lends.
pub(crate) struct Pool<'a> {
    pub min_len: usize,
    pub halves: &'a dyn Fn(&TreeHasher, u32, u64, &[u8]) -> [Cv; 2],
}

impl hasher::Hooks for HasherHooks<'_> {
    #[inline(always)]
    #[allow(unused_variables)]
    fn subtree_cv(&self, input: &[u8], ahead: usize, counter: u64) -> Option<CVBytes> {
        // After the first input, no subtree is the root: on SME2 the flat
        // walk runs it down to its own chaining value, so one value goes
        // on the stack and about one merge runs on the core between SME2
        // kernels (about 0.2 us of other work between them puts the SME
        // unit in its slow state: `sme2`'s documentation).
        #[cfg(target_arch = "aarch64")]
        if self.pooled.is_none() && matches!(self.platform, Platform::SME2) && sme2::flat_takes(input.len()) {
            // Sound: startup verified FEAT_SME2; falls back to bounded-stack NEON when workspace is busy or SVL != 512 bits.
            let cv = unsafe { sme2::compress_subtree_flat_to_cv(input, ahead, self.domain.key(), counter, self.domain.flags()) };
            crate::counted(crate::Counted::Flat);
            return Some(cv);
        }
        None
    }

    #[inline(always)]
    fn children(&self, input: &[u8], ahead: usize, counter: u64) -> [CVBytes; 2] {
        if let Some(pool) = self.pooled.filter(|pool| input.len() >= pool.min_len) {
            let level = crate::throughput::level_of(input.len() as u64);
            let index = counter >> level;
            assert!(index << level == counter, "a subtree of {} bytes starts at its own boundary, not chunk {counter}", input.len());
            let halves = (pool.halves)(&TreeHasher::of_domain(*self.domain, self.chunk_platform), level, index, input);
            return Cv::halves_bytes(halves, level, index);
        }
        if self.pooled.is_some() {
            // Pooled, the subtrees below take the lock one at a time, and
            // the pool's own never use SME2.
            let own = platform::Sme2Turn::take(self.chunk_platform, input.len() >= SME2_SIZED_LEN);
            compress_subtree_to_parent_node(input, ahead, self.domain.key(), counter, self.domain.flags(), own.platform())
        } else {
            compress_subtree_to_parent_node(input, ahead, self.domain.key(), counter, self.domain.flags(), self.platform)
        }
    }

    /// A whole group or more is cut, on the caller's own kernels: not
    /// pooled, and by kernels 4 to ROW lanes wide (the SME2 unit's are
    /// wider, and its subtrees are its own: `subtree_cv`). Arm Cortex-M
    /// skips row deferral to keep `Hasher` and stack frames minimal.
    #[inline(always)]
    fn cuts(&self, len: usize) -> bool {
        #[cfg(target_arch = "arm")]
        {
            let _ = len;
            false
        }
        #[cfg(not(target_arch = "arm"))]
        {
            self.pooled.is_none() && len >= STAGE_LEN && (4..=hasher::ROW).contains(&self.platform.simd_degree())
        }
    }

    #[inline(always)]
    fn cut(&self, input: &[u8], ahead: usize, counter: u64, out: &mut [CVBytes; hasher::ROW]) -> usize {
        #[cfg(target_arch = "arm")]
        {
            let _ = (input, ahead, counter, out);
            0
        }
        #[cfg(not(target_arch = "arm"))]
        {
            crate::counted(crate::Counted::Row);
            let kernels = crate::tree::PlatformKernels { key: self.domain.key(), flags: self.domain.flags(), platform: self.platform };
            crate::tree::wide(&kernels, input, ahead, counter, out)
        }
    }

    #[inline(always)]
    fn parents(&self, children: &[CVBytes], out: &mut [CVBytes]) -> usize {
        compress_parents_parallel(children.as_flattened(), self.domain.key(), self.domain.flags(), self.platform, out.as_flattened_mut())
    }
}

#[cfg(all(target_arch = "arm", not(blake3_cortex_m_mve)))]
const _: () = assert!(core::mem::size_of::<Hasher>() <= 4_096);
#[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
const _: () = assert!(core::mem::size_of::<Hasher>() <= 7_168);

/// The Hasher's kernels: chunks, nodes, and parents on the chunk state's
/// platform, the rest from `hooks`.
type HasherKernels<'a> = hasher::Kernels<'a, HasherHooks<'a>>;

/// A Hasher's kernels on its immutable domain and chunk state (see HasherHooks).
#[inline(always)]
fn kernels_on<'a>(domain: &'a Domain, chunk_state: &ChunkState, platform: Platform, pooled: Option<&'a Pool<'a>>) -> HasherKernels<'a> {
    hasher::Kernels {
        key: domain.key(),
        flags: domain.flags(),
        platform: chunk_state.platform(),
        hooks: HasherHooks { domain, chunk_platform: chunk_state.platform(), platform, pooled },
    }
}

impl Hasher {
    #[inline(always)]
    fn check_room(&self, incoming: usize) {
        let count = self.count();
        if incoming as u64 > u64::MAX - count {
            self.panic_room(count, incoming);
        }
    }

    #[cold]
    #[inline(never)]
    fn panic_room(&self, count: u64, incoming: usize) -> ! {
        panic!("BLAKE3 messages contain at most 2^64 - 1 bytes (have {count}, adding {incoming})");
    }

    /// The prepared mode (immutable key words and domain flags).
    #[cfg(not(target_arch = "arm"))]
    #[inline(always)]
    pub(crate) fn domain(&self) -> &Domain {
        &self.core.domain
    }

    #[cfg(not(target_arch = "arm"))]
    #[inline(always)]
    pub(crate) fn is_plain(&self) -> bool {
        self.core.domain.is_plain()
    }

    #[cfg(not(target_arch = "arm"))]
    #[inline(always)]
    pub(crate) fn platform(&self) -> Platform {
        self.core.chunk_state.platform()
    }

    #[cfg(test)]
    pub(crate) fn set_platform_for_test(&mut self, platform: Platform) {
        self.core.chunk_state.set_platform(platform);
    }

    #[cfg(test)]
    pub(crate) fn set_chunk_counter_for_test(&mut self, counter: u64) {
        self.core.chunk_state.set_chunk_counter(counter);
    }

    #[inline(always)]
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
    pub(crate) fn staged_len(&self) -> usize {
        self.stage.len()
    }

    #[inline(always)]
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
    pub(crate) fn chunk_state(&self) -> &ChunkState {
        &self.core.chunk_state
    }

    #[inline(always)]
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
    pub(crate) fn stage_first_block(&self) -> &[u8; BLOCK_LEN] {
        self.stage.first_block()
    }

    /// True when the whole message is plain mode, at most one chunk, and
    /// sits completely in the stage (`finalize_each` batching).
    #[inline(always)]
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
    pub(crate) fn is_plain_single_chunk_staged(&self) -> bool {
        self.stage.len() <= CHUNK_LEN && self.core.count() == 0 && self.core.domain.is_plain()
    }

    /// The bytes gathered in the stage.
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
    pub(crate) fn staged_bytes(&self) -> &[u8] {
        self.stage.as_bytes()
    }

    /// Copy `bytes` into the stage after what it holds.
    #[cfg(test)]
    pub(crate) fn stage(&mut self, bytes: &[u8]) {
        self.stage.append(bytes);
    }

    /// `update`'s gathering: an update of STAGE_LEN or more from a 16 KiB
    /// boundary of the message (or an empty stage) goes to the core whole;
    /// shorter ones gather in the stage until it reaches the next boundary,
    /// and the stage goes to the core as one update, its chunks side by
    /// side in the lanes. A message of under 16 KiB is therefore whole in
    /// the stage, where `finalize` hashes it as the one-shot call would.
    fn gather(&mut self, input: &[u8], pooled: Option<&Pool<'_>>) -> &mut Self {
        self.gather_part(input, pooled, false);
        self
    }

    /// [`gather`](Hasher::gather), but with `hold`, a stage that fills a
    /// whole group is kept for the caller to hash with others' (`held_group`),
    /// and the rest of `input` returned; else nothing is left.
    pub(crate) fn gather_part<'a>(&mut self, mut input: &'a [u8], pooled: Option<&Pool<'_>>, hold: bool) -> &'a [u8] {
        self.check_room(input.len());
        // Fast framed / prefix+body bridge (#782): when a short prefix
        // (`1..1024 B`, e.g. BLINCS `[ctx_len] || ctx` or git-bolt object
        // header) sits alone in the stage before a large body (`>= 16 KiB`
        // combined), assemble only chunk 0 (`<= 1 KiB`) instead of copying
        // 16 KiB into the stage, and hash the first chunk-0-aligned
        // power-of-two subtree directly (avoiding SME2 16+16+32+...
        // fragmentation and unlocking 32-lane k32 from chunk 0 on Zen 5).
        #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
        if !self.stage.is_empty()
            && self.stage.len() < CHUNK_LEN
            && pooled.is_none()
            && !hold
            && self.core.count() == 0
            && self.stage.len() + input.len() >= STAGE_LEN
        {
            input = self.consume_framed_prefix(input);
        }
        while !input.is_empty() {
            // Whole groups skip the stage. So does a fresh keyed/derived hasher's
            // first chunk in a turn of many hashers (`hold`) on x86-64, where
            // `finalize_each` finishes its final block side by side via
            // `ffi_output::input` whenever 16 eligible descriptors pack together.
            // Everywhere else (including plain mode in `update_each` on x86-64
            // and all modes on AArch64) the first chunk is staged so
            // `finalize_each` batches 1 KiB chunks via `hash_many_rounded` and
            // AVX2/AVX-512 multi-block prefixes via `hash_by_blocks` (with
            // scalar final blocks), while longer messages keep exact 16 KiB
            // group boundaries (#404). Non-consuming mid-chunk `finalize()` on a
            // staged plain first chunk rehashes that prefix fresh.
            #[cfg(target_arch = "x86_64")]
            if self.stage.is_empty() && hold && !self.core.domain.is_plain() && self.core.count() + input.len() as u64 <= CHUNK_LEN as u64 {
                self.core.update_pooled(input, pooled);
                return &[];
            }
            let at = self.count() % STAGE_LEN as u64;
            // On a 16 KiB boundary with nothing staged, the input's whole
            // groups go to the core as they lie; what follows them is
            // staged below, so the next groups start on a boundary too
            // (BLAKE3 #393: sent whole, an input's ragged end left the
            // core off the boundary, and every later piece hashed in the
            // narrow subtrees that fit there, at half the speed).
            if self.stage.is_empty() && at == 0 && input.len() >= STAGE_LEN {
                let groups = input.len() / STAGE_LEN * STAGE_LEN;
                // The loop's variant on this path: a group or more leaves the input.
                assert!(groups > 0, "no whole group went to the core");
                self.update_groups_guarded(&input[..groups], pooled);
                input = &input[groups..];
                continue;
            }
            let to_boundary = STAGE_LEN - usize::try_from(at).expect("at < STAGE_LEN");
            let take = cmp::min(to_boundary, input.len());
            // The loop's variant: every pass stages at least one byte of
            // the input, which is not empty (`at` is below STAGE_LEN).
            assert!(take > 0, "the stage took nothing");
            self.stage.append(&input[..take]);
            input = &input[take..];
            if take < to_boundary {
                return &[];
            }
            if hold && self.held_group().is_some() {
                return input;
            }
            self.flush_stage_guarded(pooled);
        }
        &[]
    }

    /// Forward whole-group flushes to [`HasherCore::update_groups`], aborting
    /// via `fail_stop` on unwind so a panicking delegated callback cannot leave
    /// a half-mutated `Hasher` behind.
    #[inline(never)]
    fn update_groups_guarded(&mut self, bytes: &[u8], pooled: Option<&Pool<'_>>) {
        let guard = crate::self_test::Failed;
        self.core.update_groups(bytes, pooled);
        core::mem::forget(guard);
    }

    #[inline(never)]
    fn flush_stage_guarded(&mut self, pooled: Option<&Pool<'_>>) {
        let core = &mut self.core;
        self.stage.take_with(|bytes| {
            let guard = crate::self_test::Failed;
            core.update_groups(bytes, pooled);
            core::mem::forget(guard);
        });
    }

    /// Out-of-line framed prefix+body fast path (#782): completes chunk 0 from
    /// the staged prefix (`1..1024 B`) plus the head of `input` (`<= 1 KiB`
    /// copy), then hashes a chunk-0-aligned power-of-two subtree directly from
    /// `&first_chunk` + `&input[take..]` so subsequent chunks stay aligned to
    /// `STAGE_LEN` (and up to `1 MiB` on SME2 / `32 KiB` on wide AVX-512).
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[inline(never)]
    fn consume_framed_prefix<'a>(&mut self, input: &'a [u8]) -> &'a [u8] {
        let guard = crate::self_test::Failed;
        let prefix_len = self.stage.len();
        let take = CHUNK_LEN - prefix_len;
        let mut first_chunk = [0u8; CHUNK_LEN];
        self.stage.take_with(|staged| {
            first_chunk[..prefix_len].copy_from_slice(staged);
        });
        first_chunk[prefix_len..].copy_from_slice(&input[..take]);
        let rest = &input[take..];
        let total_chunks = 1 + rest.len() / CHUNK_LEN;
        let key = *self.core.domain.key();
        let flags = self.core.domain.flags();
        let plat = self.core.chunk_state.platform();
        let turn = platform::Sme2Turn::take(plat, true);
        let run_plat = turn.platform();

        #[cfg(target_arch = "aarch64")]
        if run_plat.is_sme2() && total_chunks >= sme2::FLAT_MIN_CHUNKS {
            let n = (1usize << (usize::BITS - 1 - total_chunks.leading_zeros())).min(sme2::FLAT_MAX_CHUNKS);
            let rest_bytes = (n - 1) * CHUNK_LEN;
            let tail = &rest[rest_bytes..];
            if !tail.is_empty() {
                // Sound: `run_plat.is_sme2()` verified FEAT_SME2 under `Sme2Turn`, and
                // `rest_bytes + CHUNK_LEN == n * CHUNK_LEN` satisfies `flat_takes`.
                let cv = unsafe { sme2::compress_subtree_flat_with_first_to_cv(&first_chunk, &rest[..rest_bytes], tail.len(), &key, 0, flags) };
                self.core.cv_stack.push(cv);
            } else {
                // Sound: `run_plat.is_sme2()` verified FEAT_SME2 under `Sme2Turn`, and
                // `rest_bytes + CHUNK_LEN == n * CHUNK_LEN` satisfies `flat_takes`.
                let halves = unsafe { sme2::compress_subtree_flat_with_first_to_parent(&first_chunk, &rest[..rest_bytes], 0, &key, 0, flags) };
                let left: CVBytes = halves[..OUT_LEN].try_into().expect("left half CV");
                let right: CVBytes = halves[OUT_LEN..].try_into().expect("right half CV");
                self.core.cv_stack.push(left);
                self.core.cv_stack.push(right);
            }
            crate::counted(crate::Counted::Flat);
            self.core.chunk_state.advance_chunks(n as u64);
            core::mem::forget(guard);
            return tail;
        }

        let deg = if run_plat.simd_degree() >= 32 && total_chunks >= 32 { 32 } else { 16 };
        let rest_bytes = (deg - 1) * CHUNK_LEN;
        let tail = &rest[rest_bytes..];
        let rest_chunks = rest[..rest_bytes].as_chunks::<CHUNK_LEN>().0;
        let mut ptrs: crate::stack_vec::StackVec<&[u8; CHUNK_LEN], 32> = crate::stack_vec::StackVec::new();
        ptrs.push(&first_chunk);
        for chunk in rest_chunks {
            ptrs.push(chunk);
        }
        let mut cvs = [[0u8; OUT_LEN]; 32];
        let mut next = [[0u8; OUT_LEN]; 16];
        run_plat.hash_many(&ptrs, &key, 0, IncrementCounter::Yes, flags, CHUNK_START, CHUNK_END, cvs[..deg].as_flattened_mut());
        let mut n = deg;
        while n > 2 {
            let made = compress_parents_parallel(cvs[..n].as_flattened(), &key, flags, run_plat, next[..n / 2].as_flattened_mut());
            assert_eq!(made, n / 2, "a parent for every two children");
            cvs[..made].copy_from_slice(&next[..made]);
            n = made;
        }
        self.core.cv_stack.push(cvs[0]);
        self.core.cv_stack.push(cvs[1]);
        self.core.chunk_state.advance_chunks(deg as u64);
        core::mem::forget(guard);
        tail
    }

    /// Flush a full held stage into the core serially (used on Arm Cortex-M
    /// where `STAGE_LEN` is 1 or 4 chunks and `HeldWorkspace` is omitted).
    #[cfg(target_arch = "arm")]
    pub(crate) fn flush_stage_serial(&mut self) {
        self.flush_stage_guarded(None);
    }

    /// A whole group in the stage: its first chunk's counter and its bytes.
    pub(crate) fn held_group(&self) -> Option<(u64, &[u8; STAGE_LEN])> {
        (self.stage.len() == STAGE_LEN).then(|| (self.core.count() / CHUNK_LEN as u64, self.stage.as_bytes().try_into().unwrap()))
    }

    /// The held group's subtree, as [`HasherCore::push_group`] takes it
    /// (its two halves' values at chunk zero, else its own), into the
    /// core; the stage empty again.
    #[cfg(not(target_arch = "arm"))]
    pub(crate) fn take_held(&mut self, result: &[u8; BLOCK_LEN]) {
        assert_eq!(self.stage.len(), STAGE_LEN, "a held group fills the stage");
        self.stage.clear();
        self.core.push_group(result);
    }

    /// The key of a fresh core, as a kernel reads it: the chunk state's
    /// chaining value, which is the key until a block is compressed. Not
    /// `core.domain.key()`: `new` has just stored both, and it stores
    /// `domain.key` in 16-byte pieces that straddle the kernel's two
    /// 16-byte loads of it, which a CPU cannot forward to those loads, so
    /// the kernel's first round would wait for the stores to reach the
    /// cache (14 ns of a 64-byte message's 55 ns on a Zen 4 core,
    /// November 14, 2026). The chaining value is 64-byte aligned
    /// (ChunkState), stored as it is loaded.
    #[inline(always)]
    fn fresh_key(&self) -> &CVWords {
        assert_eq!(self.core.count(), 0, "a fresh core's chaining value is its key");
        self.core.chunk_state.cv()
    }

    /// Out-of-line fallback for [`Self::root_output`] when a staged suffix
    /// follows a partial chunk or an unaligned core counter (for example after
    /// x86-64 `update_each`), keeping the 10 KiB `HasherCore` clone off the
    /// common `root_output` stack frame.
    #[cold]
    #[inline(never)]
    fn root_output_cloned(&self) -> Output {
        let mut core = self.core.clone();
        core.update(self.stage.as_bytes());
        core.final_output()
    }

    /// The root's output with the Hasher left as it is. With nothing
    /// staged it is the core's. Else, where the core holds whole groups
    /// (as `update` leaves it), the staged bytes form a whole contiguous
    /// subtree starting at `counter`: `crate::subtree_output` computes its
    /// `Output` directly through `ChunkState` / `tree::root_children` without
    /// constructing a 10 KiB temporary `CvStack`, and `hasher::above` folds it
    /// into the existing stack. After a turn that left a partial chunk or
    /// unaligned counter in the core, `root_output_cloned` hashes the staged
    /// suffix on a cloned core.
    fn root_output(&self) -> Output {
        if self.stage.is_empty() {
            return self.core.final_output();
        }
        let core = &self.core;
        let counter = core.chunk_state.chunk_counter();
        if core.chunk_state.count() > 0 || counter % (STAGE_LEN / CHUNK_LEN) as u64 != 0 {
            return self.root_output_cloned();
        }
        crate::counted(crate::Counted::TailApart);
        let node = crate::subtree_output(self.stage.as_bytes(), core.domain.key(), counter, core.domain.flags(), core.chunk_state.platform());
        if counter == 0 {
            return node;
        }
        let kernels = core.kernels();
        hasher::above(&kernels, &core.cv_stack, hasher::ones(counter), node)
    }

    /// The root hash, for a caller that then resets the Hasher
    /// (`finalize_each`): a message whole in the stage as `finalize` hashes
    /// it, any other finished in place, with no copy of the core.
    pub(crate) fn take_root_hash(&mut self) -> Hash {
        if self.core.count() == 0 {
            return self.finalize();
        }
        self.take_output().root_hash()
    }

    /// The root's output, the state finished in place: the Hasher is then
    /// finished, to be reset or dropped (`finalize_each`, which resets it).
    pub(crate) fn take_output(&mut self) -> Output {
        self.stage.take_with(|staged| {
            self.core.update(staged);
        });
        self.core.final_output()
    }

    /// Construct a new `Hasher` in a [`Mode`]: the plain hash, the keyed
    /// hash, or key derivation with a context string or a context key.
    // Construct `Self` directly in one literal (`#[inline(always)]`) without
    // passing a 10 KiB `HasherCore` temporary by value through an intermediate
    // helper: an intermediate `HasherCore` argument allowed unrelated CGU shifts
    // to break LLVM copy elision and emit a 10,080-byte `memcpy` on every
    // `Hasher::new` call (+39%..+119% on cold `IncrementalMessage | 64 B`).
    #[inline(always)]
    pub fn new(mode: Mode) -> Self {
        let domain = Domain::from_mode(mode);
        let platform = Platform::detect();
        let chunk_state = ChunkState::new(domain.key(), 0, domain.flags(), platform);
        Self { core: HasherCore { domain, chunk_state, cv_stack: CvStack::new() }, stage: stage::Stage::new() }
    }

    /// Construct a `Hasher` directly from a prepared [`Domain`] and explicit
    /// `platform` (used by [`crate::throughput::TreeHasher::hasher`]).
    #[inline(always)]
    pub(crate) fn new_with_domain(d: Domain, platform: Platform) -> Self {
        let chunk_state = ChunkState::new(d.key(), 0, d.flags(), platform);
        Self { core: HasherCore { domain: d, chunk_state, cv_stack: CvStack::new() }, stage: stage::Stage::new() }
    }

    /// Keep this `Hasher`'s updates and finalization on the calling core's own
    /// SIMD kernels, avoiding shared SME2 matrix contention on Apple M4/M6 or
    /// AArch64 SME2 hosts (matching [`crate::throughput::TreeHasher::on_this_core`]).
    #[inline]
    pub fn on_this_core(mut self) -> Self {
        let own = self.core.chunk_state.platform().to_own_core();
        self.core.chunk_state.set_platform(own);
        self
    }

    /// The `Hasher` back in its initial state, its mode kept: what
    /// `finalize_each` leaves the hashers it finishes in.
    pub(crate) fn reset(&mut self) {
        self.core.reset();
        self.stage.clear();
    }

    /// Add the message's next piece, of any length, on the calling thread.
    ///
    /// # Panics
    ///
    /// Panics if the cumulative input length would exceed BLAKE3's maximum
    /// message length of `2^64 - 1` bytes (this limit applies equally across
    /// grouped and multithreaded updates).
    ///
    /// **Speed**: pieces of any size hash at nearly the speed of whole
    /// buffers: short pieces are copied into the `Hasher` until it holds
    /// 16 KiB, which then hash at once. Pieces of 16 KiB and more, starting
    /// at a multiple of 16 KiB of the message, skip the copy (about 5% of the
    /// time on an Apple M4). For a whole message in memory, [`hash`](convenience::hash) is a
    /// little faster.
    #[inline]
    pub fn update(&mut self, input: &[u8]) -> &mut Self {
        // A block or less into an empty stage (a Hasher per short message,
        // above all) is staged here, in line, as one zero-padded block in
        // the 16-byte pieces `finalize`'s kernel loads (pad_block). When
        // `chunk_counter < 2^54 - 1`, at least 1,023 bytes remain in the
        // 2^64 - 1 byte domain even if the buffered chunk is full, so <= 64
        // bytes always fit; near the limit we fall through to `update_longer`
        // for the exact `check_input_room` check.
        #[cfg(target_arch = "x86_64")]
        if input.len() <= BLOCK_LEN && self.stage.is_empty() && self.core.chunk_state.chunk_counter() < (1u64 << 54) - 1 {
            crate::counted(crate::Counted::PaddedFirstBlock);
            self.stage.pad_first_block(input);
            return self;
        }
        self.update_longer(input)
    }

    /// [`update`](Hasher::update) past its path for a block or less into an
    /// empty stage, out of line on non-AArch64 targets. On AArch64, `update`
    /// has no inline `pad_first_block` arm, so inlining avoids an extra cold
    /// call frame and lets callers with a fresh `Hasher` fold `self.count() == 0`.
    #[cfg_attr(not(target_arch = "aarch64"), inline(never))]
    #[cfg_attr(target_arch = "aarch64", inline)]
    fn update_longer(&mut self, input: &[u8]) -> &mut Self {
        // A fresh hasher's first update is a one-shot call's work (a
        // Hasher per message, the digest traits): it prefetches its code,
        // as convenience::hash does. A Hasher fed in pieces pays it once.
        // Under 16 KiB it waits whole in the stage for `finalize`, which
        // hashes it with the one-shot call's kernels; from 16 KiB it goes
        // to the core now.
        // Test `input.len()` before `self.count() == 0`: short (`<= 1 KiB`)
        // calls bypass loading `HasherCore`/`Stage` counters right after
        // `Hasher::new`'s unaligned stores (avoiding an Apple M6 store-to-load
        // forwarding stall and 8 hot-path instructions per short update).
        #[cfg(target_arch = "aarch64")]
        if (CHUNK_LEN + 1..PREFETCH_BELOW).contains(&input.len()) && self.count() == 0 {
            prefetch_cold(input.len(), self.core.chunk_state.platform(), input.len() >= STAGE_LEN);
        }
        self.gather(input, None)
    }

    /// Add the next piece, letting the caller hash large whole subtrees.
    ///
    /// The Hasher can pass subtrees of at least `min_len` bytes to
    /// `halves`. For each call, return the same ordered values as
    /// `tree.subtree_halves(level, index, input)` in the given mode. The
    /// Hasher checks both places in every build; the callback is
    /// responsible for their bytes.
    ///
    /// The callback finishes its work before returning. It is borrowed
    /// only for this update, so it can use the caller's workers or scratch.
    /// Input that is not passed to it hashes on the calling thread.
    ///
    /// If the callback panics after passing length preflight (or returns a
    /// wrong-position `Cv`), the crash-only guard aborts the process via
    /// `fail_stop` rather than unwinding into a partially updated `Hasher`.
    pub(crate) fn update_with(&mut self, input: &[u8], min_len: usize, halves: &dyn Fn(&TreeHasher, u32, u64, &[u8]) -> [Cv; 2]) -> &mut Self {
        // Below `min_len`, `gather` can never hand a slice to `halves`; delegate
        // directly to `update` so serial fast paths (x86-64 `pad_first_block`,
        // AArch64 fresh-hasher `prefetch_cold`, framed prefix+body bridge) apply
        // identically to `update` and `update_multithreaded`.
        if self.stage.len().saturating_add(input.len()) < min_len {
            return self.update(input);
        }
        self.gather(input, Some(&Pool { min_len, halves }))
    }

    /// The [`struct@Hash`] of everything updated so far. The Hasher is left
    /// as it was: more updates may follow, and a later `finalize` then
    /// covers them too, as with official BLAKE3's `Hasher`.
    ///
    /// **Speed**: when the entire message is still in the stage (under 16 KiB
    /// fed via `update`), it is hashed here as [`hash`](convenience::hash)
    /// would hash it. Otherwise, an empty stage reads the core in place, a
    /// staged tail after an aligned empty chunk hashes the tail apart without
    /// copying the core, and a fallback (such as staged bytes behind a partial
    /// chunk left in the core by `update_each` on x86-64) copies the core
    /// (~10 KiB).
    #[inline]
    pub fn finalize(&self) -> Hash {
        // A message whole in the stage, the empty one too: the core holds
        // none of it.
        if self.core.count() == 0 {
            // A block or less: one kernel call on the stage's first block.
            // Read the mode byte from `chunk_state` (same 64-byte-aligned
            // cache line as `fresh_key`, initialized from `domain`).
            #[cfg(target_arch = "x86_64")]
            if self.stage.len() <= BLOCK_LEN {
                let n = u8::try_from(self.stage.len()).expect("stage length <= BLOCK_LEN");
                return Hash(crate::chunk_root::block_root(
                    self.core.chunk_state.platform(),
                    self.stage.first_block(),
                    n,
                    self.fresh_key(),
                    self.core.chunk_state.flags(),
                ));
            }
            return crate::hash_serial_from(self.core.chunk_state.platform(), self.stage.as_bytes(), self.fresh_key(), self.core.domain.flags(), false);
        }
        self.root_output().root_hash()
    }

    /// An [`OutputReader`] over everything updated so far, which supplies
    /// any number of output bytes; the Hasher is left as it was, as with
    /// [`finalize`](Hasher::finalize).
    pub fn finalize_xof(&self) -> OutputReader {
        OutputReader::new(self.root_output())
    }

    /// The number of bytes passed to [`update`](Hasher::update) so far.
    pub(crate) fn count(&self) -> u64 {
        self.core.count() + self.stage.len() as u64
    }
}

impl HasherCore {
    /// Back to the empty message, with the same domain and platform.
    pub(crate) fn reset(&mut self) -> &mut Self {
        self.chunk_state = ChunkState::new(self.domain.key(), 0, self.domain.flags(), self.chunk_state.platform());
        self.cv_stack.clear();
        self
    }

    // As described in push_cv() below, we do "lazy merging", delaying merges
    // until right before the next CV is about to be added (official BLAKE3's
    // reference implementation merges eagerly). Also, we aren't
    // always merging 1 chunk at a time. Instead, each CV might represent any
    // power-of-two number of chunks, as long as the smaller-above-larger stack
    // order is maintained. Instead of the "count the trailing 0-bits"
    // algorithm described in the spec (which assumes you're adding one chunk
    // at a time), we use a "count the total number of 1-bits" variant (which
    // doesn't assume that). The principle is the same: each CV that should
    // remain in the stack is represented by a 1-bit in the total number of
    // chunks (or bytes) so far.
    #[cfg(not(target_arch = "arm"))]
    fn merge_cv_stack(&mut self, chunk_counter: u64) {
        let post_merge_stack_len = hasher::ones(chunk_counter);
        let kernels = kernels_on(&self.domain, &self.chunk_state, self.chunk_state.platform(), None);
        self.cv_stack.merge(&kernels, post_merge_stack_len);
    }

    #[cfg(not(target_arch = "arm"))]
    fn push_cv(&mut self, new_cv: &CVBytes, chunk_counter: u64) {
        self.merge_cv_stack(chunk_counter);
        self.cv_stack.push(*new_cv);
    }

    /// [`update`](Hasher::update) with a held group (STAGE_LEN bytes from a
    /// multiple of STAGE_LEN, the core's chunk empty: Hasher::take_held,
    /// its one caller), whose subtree value `result` holds as
    /// the pool's task computes it: at chunk zero its two halves' values
    /// (the group may be the root's), elsewhere its own. The group is one
    /// whole subtree, so nothing of it reaches the chunk state.
    #[cfg(not(target_arch = "arm"))]
    pub fn push_group(&mut self, result: &[u8; BLOCK_LEN]) {
        const CHUNKS: u64 = (STAGE_LEN / CHUNK_LEN) as u64;
        check_input_room(self.count(), STAGE_LEN);
        let counter = self.chunk_state.chunk_counter();
        assert!(self.chunk_state.count() == 0 && counter % CHUNKS == 0, "a held group starts at a group boundary, the core's chunk empty");
        if counter == 0 {
            self.push_cv(result[..OUT_LEN].try_into().unwrap(), 0);
            self.push_cv(result[OUT_LEN..].try_into().unwrap(), CHUNKS / 2);
        } else {
            self.push_cv(result[..OUT_LEN].try_into().unwrap(), counter);
        }
        self.chunk_state.advance_chunks(CHUNKS);
    }

    /// What `gather_part` sends to the core (an input's whole groups, or
    /// the stage's bytes up to a group boundary), pooled only where the
    /// slice reaches the pool's threshold: shorter, it holds no subtree
    /// for the pool, and hashes exactly as the serial update hashes it.
    /// Kept pooled, it would lose what the hooks do only without a pool:
    /// the rows a whole group is cut into, and the SME2 turn over the
    /// whole slice. (64 open messages fed 16 KiB at a time took 9% to 15%
    /// longer through a pooled turn (update_each_multithreaded, a call
    /// since removed) than through update_each,
    /// on a Ryzen 9700X and an EPYC 9255: BLAKE3 #470.) The threshold is
    /// held against the slice, not against the update that completed it:
    /// a group gathered from shorter updates is the pool's where it
    /// reaches the threshold.
    ///
    /// The core's and not the Hasher's: the Hasher calls it with a view of
    /// its own stage, and a method on the Hasher would borrow the stage
    /// exclusively while the view reads it.
    #[inline(always)]
    pub(crate) fn update_groups(&mut self, groups: &[u8], pooled: Option<&Pool<'_>>) {
        self.update_pooled(groups, pooled.filter(|pool| groups.len() >= pool.min_len));
    }

    /// `update`'s loop; with `pooled`, whole subtrees at or above the
    /// callback's threshold may go to the pool.
    pub(crate) fn update_pooled(&mut self, input: &[u8], pooled: Option<&Pool<'_>>) -> &mut Self {
        check_input_room(self.count(), input.len());
        // The partial chunk first (hasher::fill), then whole subtrees and the
        // last chunk (hasher::feed), as src/hasher.rs describes.
        let fill_kernels = kernels_on(&self.domain, &self.chunk_state, self.chunk_state.platform(), pooled);
        let rest = hasher::fill(&fill_kernels, &mut self.chunk_state, &mut self.cv_stack, input);
        // Pooled, the subtrees take the lock one at a time (children).
        let turn = platform::Sme2Turn::take(self.chunk_state.platform(), pooled.is_none() && rest.len() >= SME2_SIZED_LEN);
        let kernels = kernels_on(&self.domain, &self.chunk_state, turn.platform(), pooled);
        hasher::feed(&kernels, &mut self.chunk_state, &mut self.cv_stack, rest);
        self
    }

    /// A Hasher's own kernels for its final output, with no pool.
    #[inline(always)]
    fn kernels(&self) -> HasherKernels<'_> {
        kernels_on(&self.domain, &self.chunk_state, self.chunk_state.platform(), None)
    }

    pub fn final_output(&self) -> Output {
        hasher::final_node(&self.kernels(), &self.chunk_state, &self.cv_stack)
    }

    /// The serial update: whole subtrees now, the last chunk kept.
    pub fn update(&mut self, input: &[u8]) -> &mut Self {
        self.update_pooled(input, None)
    }

    /// Bytes hashed into the core so far.
    pub fn count(&self) -> u64 {
        self.chunk_state.chunk_counter() * CHUNK_LEN as u64 + self.chunk_state.count() as u64
    }
}

// Don't derive(Debug), because the state may be secret.
impl fmt::Debug for Hasher {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.debug_struct("Hasher").field("flags", &self.core.domain.flags()).field("platform", &self.core.chunk_state.platform()).finish()
    }
}

#[cfg(test)]
mod test {
    use super::*;

    fn update_with_one_wrong_half(wrong: usize) {
        crate::initialize();
        Hasher::new(Mode::Plain).update_with(&[0; STAGE_LEN], STAGE_LEN, &|tree, level, index, input| {
            let mut halves = tree.subtree_halves(level, index, input);
            halves[wrong] = halves[1 - wrong];
            halves
        });
    }

    /// Groups shorter than the pool's threshold go to the core as the
    /// serial update sends them: the callback is not asked, and their
    /// whole subtrees take the serial update's paths. Counted, since the
    /// digests are the same either way: the rows a whole group is cut
    /// into, and on SME2 the flat walks to one value. (Kept pooled, such
    /// an update cut no row, and no subtree of it walked flat to its one
    /// value: 64 open messages fed 16 KiB at a time took 9% to 15% longer
    /// through a pooled turn (`update_each_multithreaded`, a call since
    /// removed) than through `update_each`,
    /// BLAKE3 #470.) The threshold here
    /// is above every piece and every group the pieces fill in the stage;
    /// what is held to it is the group, not the piece that completes it
    /// (`a_staged_group_is_held_to_the_threshold_by_its_own_length`). At
    /// the threshold the callback is asked
    /// (`pool_halves_use_the_subtrees_nonzero_place`), and above it too.
    #[test]
    fn update_with_below_min_len_takes_serial_fast_paths() {
        crate::initialize();
        let input = painted();
        let panic_halves = |_: &TreeHasher, _: u32, _: u64, _: &[u8]| -> [Cv; 2] { panic!("halves must not run below min_len") };
        #[cfg(target_arch = "x86_64")]
        {
            crate::COUNTED.with(|c| c[crate::Counted::PaddedFirstBlock as usize].set(0));
            let mut h = Hasher::new(Mode::Plain);
            h.update_with(&input[..BLOCK_LEN], 512 * 1024, &panic_halves);
            assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::PaddedFirstBlock as usize].get()), 1);
            assert_eq!(h.finalize(), crate::convenience::hash(&input[..BLOCK_LEN]));
        }
        #[cfg(target_arch = "aarch64")]
        {
            crate::platform::PREFETCHED.with(|p| p.borrow_mut().replace(std::vec::Vec::new()));
            let mut h = Hasher::new(Mode::Plain);
            h.update_with(&input[..4 * CHUNK_LEN], 512 * 1024, &panic_halves);
            let prefetched = crate::platform::PREFETCHED.with(|p| p.borrow_mut().take()).unwrap_or_default();
            assert_eq!(
                !prefetched.is_empty(),
                crate::neon_hybrid::sha3_detected(),
                "update_with below min_len must match Hasher::update prefetch behavior on AArch64"
            );
            assert_eq!(h.finalize(), crate::convenience::hash(&input[..4 * CHUNK_LEN]));
        }
        // Verify digest equivalence across short, multi-chunk, and framed prefix+body sizes below min_len.
        for len in [0usize, 1, 64, 65, CHUNK_LEN, 4 * CHUNK_LEN, STAGE_LEN, 2 * STAGE_LEN] {
            let mut h = Hasher::new(Mode::Plain);
            h.update_with(&input[..len], 512 * 1024, &panic_halves);
            assert_eq!(h.finalize(), crate::convenience::hash(&input[..len]), "len={len}");
        }
    }

    #[test]
    fn an_update_below_the_pools_threshold_is_the_serial_update() {
        crate::initialize();
        let mut input = std::vec![0u8; 16 * STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let counts = || [crate::Counted::Row, crate::Counted::Flat].map(|what| crate::COUNTED.with(|c| c[what as usize].replace(0)));
        // The threshold of the library with threads: 512 KiB, above every
        // piece here and every group they fill in the stage.
        const THRESHOLD: usize = 32 * STAGE_LEN;
        let key = [0x52u8; 32];
        let platform = Platform::detect();
        let rows_here = (4..=hasher::ROW).contains(&platform.simd_degree());
        #[cfg(target_arch = "aarch64")]
        let flat_here = matches!(platform, Platform::SME2);
        #[cfg(not(target_arch = "aarch64"))]
        let flat_here = false;
        let mut golden = crate::test::Golden::new("incremental_below_pool_threshold");
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("below the pool's threshold"))] {
            let (mut serial, mut pooled) = (Hasher::new(mode), Hasher::new(mode));
            let (mut fed, mut seen) = (0, [0u64; 2]);
            // A group; a group and a part; the rest of that group; a
            // group; then, from the 64 KiB boundary, four groups that are
            // one subtree; two groups and a part.
            for n in [STAGE_LEN, STAGE_LEN + 100, STAGE_LEN - 100, STAGE_LEN, 4 * STAGE_LEN, 2 * STAGE_LEN + 7] {
                let piece = &input[fed..fed + n];
                fed += n;
                counts();
                serial.update(piece);
                let want = counts();
                pooled.update_with(piece, THRESHOLD, &|_, _, _, _| panic!("an input below the threshold holds no subtree for the callback"));
                assert_eq!(counts(), want, "{fed} bytes in, a piece of {n}: the serial update's rows and flat walks");
                assert_eq!(pooled.finalize(), serial.finalize(), "{fed} bytes");
                seen = [seen[0] + want[0], seen[1] + want[1]];
            }
            // The comparison is of something wherever the kernels have
            // these paths: the pieces after the first group cut rows, and
            // the 64 KiB subtree walks flat.
            assert_eq!((seen[0] > 0, seen[1] > 0), (rows_here, flat_here), "rows and flat walks counted: {seen:?}");
            // Above the threshold the callback takes its subtrees: here
            // 64 KiB from the next 64 KiB boundary, one subtree, with a
            // threshold of a group.
            let calls = core::cell::Cell::new(0);
            assert_eq!(fed, 10 * STAGE_LEN + 7);
            pooled.update(&input[fed..12 * STAGE_LEN]);
            pooled.update_with(&input[12 * STAGE_LEN..], STAGE_LEN, &|tree, level, index, bytes| {
                calls.set(calls.get() + 1);
                tree.subtree_halves(level, index, bytes)
            });
            assert_eq!(calls.get(), 1, "one subtree of 64 KiB, above a threshold of 16 KiB");
            golden.add(pooled.finalize().as_bytes());
        }
        golden.check(0xeaaef0d63811925e);
    }

    /// The threshold is held against the slice that goes to the core, not
    /// against the update that completes it. A group gathered in the stage
    /// from shorter updates keeps the pool where it reaches the threshold,
    /// though its last piece is one byte: the callback is asked for it.
    /// One byte under the threshold it is the serial update's, cut into
    /// the rows the serial update cuts. (A filter on the update's own
    /// length would pass every other test here and take the staged groups
    /// from a caller of `update_with` whose threshold is a group; a gate
    /// one byte early would keep the pool for the second case, where the
    /// callback is silent either way, the hooks holding each subtree to
    /// the threshold again, and only the rows tell.)
    #[test]
    fn a_staged_group_is_held_to_the_threshold_by_its_own_length() {
        crate::initialize();
        let input = painted();
        let input = &input[..2 * STAGE_LEN + 5];
        let asked = core::cell::RefCell::new(std::vec::Vec::new());
        let mut hasher = Hasher::new(Mode::Plain);
        hasher.update(&input[..STAGE_LEN - 1]);
        hasher.update_with(&input[STAGE_LEN - 1..STAGE_LEN], STAGE_LEN, &|tree, level, index, bytes| {
            asked.borrow_mut().push((level, index, bytes.len()));
            tree.subtree_halves(level, index, bytes)
        });
        assert_eq!(asked.borrow().as_slice(), &[(4, 0, STAGE_LEN)], "a group of the threshold's length, completed by one byte");
        let mut golden = crate::test::Golden::new("incremental_staged_group_threshold");
        hasher.update(&input[STAGE_LEN..]);
        golden.add(hasher.finalize().as_bytes());
        // One byte under the threshold, and the message's second group:
        // its first cuts no row on either path.
        let rows = || crate::COUNTED.with(|c| c[crate::Counted::Row as usize].replace(0));
        let (mut serial, mut pooled) = (Hasher::new(Mode::Plain), Hasher::new(Mode::Plain));
        serial.update(&input[..2 * STAGE_LEN - 1]);
        pooled.update(&input[..2 * STAGE_LEN - 1]);
        let last = &input[2 * STAGE_LEN - 1..2 * STAGE_LEN];
        rows();
        serial.update(last);
        let want = rows();
        pooled.update_with(last, STAGE_LEN + 1, &|_, _, _, _| panic!("a group one byte under the threshold holds no subtree for the callback"));
        assert_eq!(rows(), want, "a group one byte under the threshold: the serial update's rows");
        let rows_here = (4..=hasher::ROW).contains(&Platform::detect().simd_degree());
        assert_eq!(want > 0, rows_here, "the comparison is of something wherever the kernels cut rows");
        assert_eq!(pooled.finalize(), serial.finalize());
        golden.add(pooled.finalize().as_bytes());
        golden.check(0x671794479be4446c);
    }

    #[test]
    fn pool_halves_use_the_subtrees_nonzero_place() {
        let calls = core::cell::Cell::new(0);
        crate::initialize();
        let input = painted();
        let input = &input[..2 * STAGE_LEN];
        let key = [3; KEY_LEN];
        let mut hasher = Hasher::new(Mode::Keyed(&key));
        hasher.update(&input[..STAGE_LEN]);
        hasher.update_with(&input[STAGE_LEN..], STAGE_LEN, &|tree, level, index, input| {
            assert_eq!((level, index, input.len()), (4, 1, STAGE_LEN));
            calls.set(calls.get() + 1);
            tree.subtree_halves(level, index, input)
        });
        assert_eq!(calls.get(), 1);
        let mut golden = crate::test::Golden::new("incremental_pool_halves_nonzero");
        golden.add(hasher.finalize().as_bytes());
        golden.check(0x765911554012776e);
    }

    fn painted() -> std::vec::Vec<u8> {
        let mut input = std::vec![0u8; 3 * STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        input
    }

    /// In-place checkpointing overwrites the live stage prefix only. A
    /// full-capacity copy gives identical digests but changes the canary
    /// in unused destination storage, making the performance invariant
    /// deterministic rather than a timing assertion.
    #[test]
    fn clone_from_copies_only_the_live_stage_prefix() {
        crate::initialize();
        let input = painted();
        let key = [0x42u8; 32];
        let other_key = [0x73u8; 32];
        let mut golden = crate::test::Golden::new("incremental_clone_from_prefix");
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("in-place prefix checkpoint"))] {
            for len in [0usize, 64, 1024, 1025, 2048, STAGE_LEN - 1, STAGE_LEN, 2 * STAGE_LEN + 17] {
                let mut source = Hasher::new(mode);
                for part in input[..len].chunks(17) {
                    source.update(part);
                }
                // The live part of the stage: the staged bytes, and with any
                // staged the whole first block (zero past a message that
                // ends inside it); nothing of an empty stage.
                let live = if source.stage.len() == 0 { 0 } else { source.stage.len().max(BLOCK_LEN) };
                source.stage.fill_from_for_test(live, 0xbb);
                let mut copy = Hasher::new(Mode::Keyed(&other_key));
                copy.update(&input[..2 * STAGE_LEN]);
                copy.stage.fill_from_for_test(0, 0xaa);
                copy.clone_from(&source);
                let copy_first = *copy.clone().finalize().as_bytes();
                golden.add(&copy_first);
                assert_eq!(copy.count(), source.count());
                assert_eq!(copy.stage.as_bytes(), source.stage.as_bytes());
                // Sound: every byte in `live..STAGE_LEN` was painted `0xaa` on `copy`,
                // and `source.stage.len()..live` was zero-padded for nonempty stages.
                assert!((live..STAGE_LEN).all(|i| unsafe { copy.stage.byte_for_test(i) } == 0xaa), "unused stage copied at len={len}");
                if source.core.count() == 0 {
                    assert!(
                        (source.stage.len()..live).all(|i| unsafe { copy.stage.byte_for_test(i) } == 0),
                        "the first block is zero past a message whole in the stage, len={len}"
                    );
                }
                copy.update(&input[len..len + 129]);
                golden.add(copy.clone().finalize().as_bytes());
                assert_eq!(*source.finalize().as_bytes(), copy_first, "checkpoint source is untouched");
                let mut out = [0u8; 129];
                copy.finalize_xof().fill(&mut out);
                golden.add(out.as_slice());
            }
        }
        golden.check(0x525fcb12ef166959);
    }

    /// A whole group from a 16 KiB boundary goes to the core unstaged;
    /// shorter updates, a fresh hasher's first chunk among them, stage up
    /// to the next boundary, where the stage goes to the core. Staging
    /// gives the same digest either way, so only `staged` tells (BLAKE3
    /// #219).
    #[test]
    fn test_update_stages_exactly_what_it_must() {
        crate::initialize();
        let input = painted();
        let mut h = Hasher::new(Mode::Plain);
        for (end, staged) in [(CHUNK_LEN, CHUNK_LEN), (CHUNK_LEN + 100, CHUNK_LEN + 100), (STAGE_LEN, 0), (2 * STAGE_LEN, 0)] {
            let from = h.count() as usize;
            h.update(&input[from..end]);
            assert_eq!(h.stage.len(), staged, "after {end} bytes");
        }
        assert_eq!(h.finalize(), crate::convenience::hash(&input[..2 * STAGE_LEN]));
    }

    /// `finalize` and `finalize_xof` leave the Hasher as it was: asked
    /// twice they answer alike, and updates after them extend the message,
    /// as with official BLAKE3's Hasher. At every length class of the
    /// first part (a block, a chunk, the stage, beyond it), fed whole and
    /// in pieces of 7 bytes, in every mode.
    #[test]
    fn finalize_leaves_the_hasher_as_it_was_and_later_updates_extend_the_message() {
        crate::initialize();
        let input = painted();
        let key = [0x5a; 32];
        let mut golden = crate::test::Golden::new("incremental_finalize_and_extend");
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("finalize, then more"))] {
            for first in [0usize, 1, 17, 63, 64, 65, 1000, 1024, 1025, STAGE_LEN - 1, STAGE_LEN, STAGE_LEN + 1, 2 * STAGE_LEN - 300] {
                for more in [0usize, 1, 64, 1500, STAGE_LEN] {
                    for piece in [usize::MAX, 7] {
                        let what = std::format!("first={first} more={more} piece={piece}");
                        let mut h = Hasher::new(mode);
                        for part in input[..first].chunks(piece.min(first.max(1))) {
                            h.update(part);
                        }
                        let state = (h.stage.len(), h.core.count());
                        let got_first = *h.finalize().as_bytes();
                        golden.add(&got_first);
                        let mut out = [0u8; 100];
                        h.finalize_xof().fill(&mut out);
                        golden.add(out.as_slice());
                        assert_eq!(*h.finalize().as_bytes(), got_first, "asked again, {what}");
                        assert_eq!((h.stage.len(), h.core.count()), state, "untouched, {what}");
                        h.update(&input[first..first + more]);
                        golden.add(h.finalize().as_bytes());
                        h.finalize_xof().fill(&mut out);
                        golden.add(out.as_slice());
                    }
                }
            }
        }
        golden.check(0x5b37f5f6dc1bc08d);
    }

    /// A message of a block or less is hashed from the stage's first block
    /// where it lies, so the block must be zero past the message whatever
    /// the Hasher held before (`first_block`): after a longer message and a
    /// reset (`finalize_each`), after `clone_from` over a longer message,
    /// and when its bytes arrive by the path that skips `update`'s own
    /// first block (`gather`, as `update_with` calls it).
    #[test]
    fn a_block_or_less_is_padded_whatever_the_hasher_held_before() {
        crate::initialize();
        let input = painted();
        let key = [0x77; 32];
        let mut golden = crate::test::Golden::new("incremental_block_or_less_padded");
        for mode in [Mode::Plain, Mode::Keyed(&key)] {
            for long in [0usize, 30, 64, 100, 5000, STAGE_LEN, STAGE_LEN + 300] {
                for short in [0usize, 1, 10, 31, 63, 64] {
                    let what = std::format!("long={long} short={short}");
                    let message = &input[1000..1000 + short];
                    let mut first_short = None;
                    // Reset by finalize_each, then the short message, whole and in two parts.
                    for split in [0, short / 2] {
                        let mut hashers = std::vec![Hasher::new(mode)];
                        hashers[0].update(&input[..long]);
                        let mut out = [[0u8; OUT_LEN]];
                        crate::each::finalize_each(&mut [&mut hashers[0]], &mut out);
                        golden.add(&out[0]);
                        hashers[0].update(&message[..split]);
                        hashers[0].update(&message[split..]);
                        let got = *hashers[0].finalize().as_bytes();
                        let want = *first_short.get_or_insert_with(|| {
                            golden.add(&got);
                            got
                        });
                        assert_eq!(got, want, "after a reset, {what} split={split}");
                        crate::each::finalize_each(&mut [&mut hashers[0]], &mut out);
                        assert_eq!(out[0], want, "finished with others after a reset, {what} split={split}");
                    }
                    let want = first_short.unwrap();
                    // clone_from over a Hasher that held the longer message.
                    let mut source = Hasher::new(mode);
                    source.update(message);
                    let mut copy = Hasher::new(mode);
                    copy.update(&input[..long]);
                    copy.clone_from(&source);
                    assert_eq!(*copy.finalize().as_bytes(), want, "after clone_from, {what}");
                    assert_eq!(*source.clone().finalize().as_bytes(), want, "a clone, {what}");
                    // The bytes by `gather`, in two parts.
                    let mut gathered = Hasher::new(mode);
                    gathered.gather(&message[..short / 2], None);
                    gathered.gather(&message[short / 2..], None);
                    assert_eq!(*gathered.finalize().as_bytes(), want, "gathered, {what}");
                }
            }
        }
        golden.check(0x0e423f07c4ee4a79);
    }

    /// The assembly entry points `f` runs on this thread.
    fn entries_run(f: &mut dyn FnMut()) -> std::collections::BTreeSet<usize> {
        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
        f();
        crate::RAN_ENTRIES.with(|r| r.borrow().clone())
    }

    /// A message whole in the stage is hashed by the kernels the one-shot
    /// call runs, and no others: by `finalize`, and by `finalize_each` when
    /// it finishes a hasher alone. Another path gives the same digest with
    /// more work (a copy of the core, a chunk state's block-by-block
    /// compression), so the kernels that ran are what tells (BLAKE3 #219).
    /// The control: a message a turn left in its chunk state on x86-64
    /// finishes by other kernels, so the record does tell.
    #[test]
    fn a_message_whole_in_the_stage_runs_the_one_shot_calls_kernels() {
        crate::initialize();
        let input = painted();
        let key = [0x21; 32];
        for mode in [Mode::Plain, Mode::Keyed(&key)] {
            for len in [0usize, 1, 64, 65, 1000, 1024, 1025, 5000, STAGE_LEN - 1] {
                let message = &input[..len];
                let one_shot = entries_run(&mut || {
                    crate::convenience::hash_with(mode, message);
                });
                // The record names the kernels of a chunk or less on every
                // machine; of longer inputs, only some machines' kernels.
                assert!(len > CHUNK_LEN || !one_shot.is_empty(), "a kernel ran, len={len}");
                let mut hashers = std::vec![Hasher::new(mode)];
                assert!(
                    entries_run(&mut || {
                        hashers[0].update(message);
                    })
                    .is_empty(),
                    "staging runs no kernel, len={len}"
                );
                assert_eq!(
                    entries_run(&mut || {
                        hashers[0].finalize();
                    }),
                    one_shot,
                    "finalize, len={len}"
                );
                let mut out = [[0u8; OUT_LEN]];
                assert_eq!(entries_run(&mut || crate::each::finalize_each(&mut [&mut hashers[0]], &mut out)), one_shot, "finalize_each alone, len={len}");
                #[cfg(not(target_arch = "aarch64"))]
                if (65..=CHUNK_LEN).contains(&len) {
                    let mut turn = Hasher::new(mode);
                    turn.gather_part(message, None, true);
                    if matches!(mode, Mode::Plain) {
                        assert_eq!(
                            entries_run(&mut || {
                                turn.finalize();
                            }),
                            one_shot,
                            "plain turn stages first chunk, len={len}"
                        );
                    } else {
                        // RISC-V Tier 2 has a single scalar kernel for both
                        // paths, so the entry record cannot tell them apart.
                        if cfg!(not(target_arch = "riscv64")) {
                            assert_ne!(
                                entries_run(&mut || {
                                    turn.finalize();
                                }),
                                one_shot,
                                "the control: from a chunk state, len={len} (must differ from the one-shot entries)"
                            );
                        }
                    }
                }
            }
        }
    }

    /// A block or less into an empty stage is stored as one padded block
    /// (`update`'s own path, which the kernel's loads are served from);
    /// more, or into a stage that holds bytes, takes the longer path. The
    /// digest is the same either way, so the count tells (BLAKE3 #219).
    #[test]
    #[cfg(target_arch = "x86_64")]
    fn an_update_of_a_block_or_less_into_an_empty_stage_is_stored_padded() {
        crate::initialize();
        let input = painted();
        let padded = |hasher: &mut Hasher, bytes: &[u8]| {
            crate::COUNTED.with(|c| c[crate::Counted::PaddedFirstBlock as usize].set(0));
            hasher.update(bytes);
            crate::COUNTED.with(|c| c[crate::Counted::PaddedFirstBlock as usize].get())
        };
        for (len, expected) in [(0usize, 1), (1, 1), (63, 1), (64, 1), (65, 0), (1024, 0), (STAGE_LEN, 0)] {
            let mut h = Hasher::new(Mode::Plain);
            assert_eq!(padded(&mut h, &input[..len]), expected, "a fresh hasher, {len} bytes");
        }
        // Into a stage that holds bytes: the longer path. At the message's
        // next 16 KiB boundary the stage is empty again.
        let mut h = Hasher::new(Mode::Plain);
        assert_eq!(padded(&mut h, &input[..10]), 1);
        assert_eq!(padded(&mut h, &input[10..20]), 0, "the stage holds bytes");
        assert_eq!(padded(&mut h, &input[20..STAGE_LEN]), 0);
        assert_eq!(h.stage.len(), 0, "the stage went to the core");
        assert_eq!(padded(&mut h, &input[STAGE_LEN..STAGE_LEN + 64]), 1, "an empty stage again");
        assert_eq!(h.finalize(), crate::convenience::hash(&input[..STAGE_LEN + 64]));
    }

    /// What the stack's rows and the tail's own core are for, counted
    /// (the digests are the same without them): a message's first group
    /// goes to the core as its two halves, every later whole group or
    /// more as a row; `finalize` with bytes staged after whole groups
    /// hashes them apart and reads the stack, the Hasher's core not
    /// copied, and the Hasher goes on to the same digests after. In every
    /// mode, at lengths around the groups.
    #[test]
    fn later_groups_are_rows_and_finalize_hashes_the_tail_apart() {
        crate::initialize();
        let mut input = std::vec![0u8; 8 * STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let count = |what: crate::Counted| crate::COUNTED.with(|c| c[what as usize].replace(0));
        let key = [0x51u8; 32];
        let rows_here = (4..=hasher::ROW).contains(&Platform::detect().simd_degree());
        let mut golden = crate::test::Golden::new("incremental_later_groups_rows_and_tail");
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("rows and tails"))] {
            let mut h = Hasher::new(mode);
            let (mut fed, mut rows) = (0, 0);
            for (n, new_rows) in [(STAGE_LEN, 0), (STAGE_LEN + 100, 1), (STAGE_LEN - 100, 1), (2 * STAGE_LEN + 7, 2), (STAGE_LEN - 7, 1)] {
                count(crate::Counted::Row);
                h.update(&input[fed..fed + n]);
                fed += n;
                rows += new_rows;
                assert_eq!(count(crate::Counted::Row), if rows_here { new_rows } else { 0 }, "{fed} bytes in: the update's subtrees after the first");
                count(crate::Counted::TailApart);
                let d = *h.finalize().as_bytes();
                golden.add(&d);
                let apart = u64::from(h.stage.len() > 0);
                assert_eq!(count(crate::Counted::TailApart), apart, "{fed} bytes: {} staged", h.stage.len());
                let mut xof = [0u8; 100];
                h.finalize_xof().fill(&mut xof);
                assert_eq!(xof[..32], d);
            }
            let _ = rows;
        }
        let mut h = Hasher::new(Mode::Plain);
        h.update(&input[..3000]);
        h.reset();
        h.gather_part(&input[..5], None, false);
        assert_eq!((h.stage.len(), h.core.count()), (5, 0));
        golden.add(h.finalize().as_bytes());
        h.gather_part(&input[5..70], None, false);
        golden.add(h.finalize().as_bytes());
        golden.check(0x452699652d336ecc);
    }

    /// After a turn of many hashers left a message's first chunk in the
    /// core (x86-64) and later bytes in the stage, `finalize` takes the
    /// copy of the core: the digest is right, and no tail is hashed apart.
    #[test]
    fn finalize_after_a_turn_that_left_a_chunk_in_the_core() {
        crate::initialize();
        let input = painted();
        let key = [0x53u8; 32];
        let mode = Mode::Keyed(&key);
        let mut hashers = [Hasher::new(mode), Hasher::new(mode)];
        crate::throughput::update_each(&mut hashers, &[(0, &input[..700]), (1, &input[..64])]);
        crate::throughput::update_each(&mut hashers, &[(0, &input[700..2500]), (1, &input[64..65])]);
        let mut golden = crate::test::Golden::new("incremental_finalize_after_core_chunk");
        crate::COUNTED.with(|c| c[crate::Counted::TailApart as usize].set(0));
        for h in &hashers {
            golden.add(h.finalize().as_bytes());
        }
        if !cfg!(any(target_arch = "aarch64", target_arch = "riscv64")) {
            assert!(hashers[0].core.chunk_state.count() > 0 && hashers[0].stage.len() > 0, "a chunk in the core, bytes in the stage");
            assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::TailApart as usize].get()), 0);
        }
        for in_core in [700, 3 * CHUNK_LEN, STAGE_LEN + CHUNK_LEN] {
            let mut h = Hasher::new(Mode::Plain);
            h.core.update(&input[..in_core]);
            h.stage(&input[in_core..in_core + 900]);
            assert_eq!(h.count(), (in_core + 900) as u64, "{in_core} bytes in the core: the count");
            crate::COUNTED.with(|c| c[crate::Counted::TailApart as usize].set(0));
            golden.add(h.finalize().as_bytes());
            assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::TailApart as usize].get()), 0, "{in_core} bytes in the core: the copy");
        }
        golden.check(0xa40667644c843be1);
    }

    /// An update of 16 KiB or more from a boundary gives the core its
    /// whole groups and stages what follows them, so that later pieces
    /// start on a boundary again: three pieces of a third of 64 KiB, then
    /// pieces that end off and on the boundaries. Sent whole, such pieces
    /// hash to the same digest in narrower subtrees, at half the speed
    /// (BLAKE3 #393), so only `staged` tells (BLAKE3 #219).
    #[test]
    fn test_an_updates_whole_groups_skip_the_stage_and_its_end_is_staged() {
        crate::initialize();
        let mut input = std::vec![0u8; 65536 + 6 * STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let mut h = Hasher::new(Mode::Plain);
        let third = 65536 / 3;
        // After each update: the bytes staged, and the copies into the
        // stage the update made (one for a ragged end; two where it first
        // fills the stage to the boundary; none for whole groups alone).
        for (end, staged, copies) in [
            (third, third - STAGE_LEN, 1),
            (2 * third, 2 * third - 2 * STAGE_LEN, 2),
            (65536, 0, 1),
            (65536 + STAGE_LEN + 5, 5, 1),
            (65536 + 2 * STAGE_LEN, 0, 1),
            (65536 + 2 * STAGE_LEN + 100, 100, 1),
            (65536 + 4 * STAGE_LEN + 100, 100, 2),
            (65536 + 5 * STAGE_LEN, 0, 1),
            (65536 + 6 * STAGE_LEN, 0, 0),
        ] {
            let from = h.count() as usize;
            crate::COUNTED.with(|c| c[crate::Counted::Staged as usize].set(0));
            h.update(&input[from..end]);
            assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::Staged as usize].get()), copies, "copies into the stage, after {end} bytes");
            let _ = copies;
            assert_eq!(h.stage.len(), staged, "after {end} bytes");
            assert_eq!(h.finalize(), crate::convenience::hash(&input[..end]), "after {end} bytes");
        }
    }

    /// Construct a hasher whose chunk counter sits near the 2^64 - 1 byte
    /// BLAKE3 domain limit (without streaming 16 EiB) so unit tests can
    /// verify both acceptance of the final legal byte and refusal of the
    /// first byte past 2^64 - 1 on every ingress path.
    fn near_limit(remaining_bytes: u64) -> Hasher {
        assert!(remaining_bytes >= 1 && remaining_bytes <= CHUNK_LEN as u64 - 1);
        let mut h = Hasher::new(Mode::Plain);
        // Chunk counter (2^54 - 1) leaves 1023 bytes in the final legal chunk.
        h.core.chunk_state.set_chunk_counter((1u64 << 54) - 1);
        let fill = (CHUNK_LEN as u64 - 1 - remaining_bytes) as usize;
        if fill > 0 {
            h.core.chunk_state.update(&std::vec![0u8; fill]);
        }
        assert_eq!(u64::MAX - h.count(), remaining_bytes);
        h
    }

    #[test]
    fn accepts_last_legal_byte_at_u64_max() {
        crate::initialize();
        let mut h = near_limit(10);
        h.update(&[1u8; 9]);
        h.update(&[2u8; 1]);
        assert_eq!(h.count(), u64::MAX);
        // Zero-length update at u64::MAX is still valid.
        h.update(&[]);
        assert_eq!(h.count(), u64::MAX);
    }

    #[test]
    #[should_panic(expected = "BLAKE3 messages contain at most 2^64 - 1 bytes")]
    fn refuses_byte_past_u64_max_on_short_fast_path() {
        crate::initialize();
        let mut h = near_limit(1);
        h.update(&[0u8; 2]);
    }

    #[test]
    #[should_panic(expected = "BLAKE3 messages contain at most 2^64 - 1 bytes")]
    fn refuses_byte_past_u64_max_after_filling_to_limit() {
        crate::initialize();
        let mut h = near_limit(1);
        h.update(&[0u8; 1]);
        assert_eq!(h.count(), u64::MAX);
        h.update(&[0u8; 1]);
    }

    #[test]
    #[should_panic(expected = "BLAKE3 messages contain at most 2^64 - 1 bytes")]
    fn push_group_refuses_group_past_u64_max() {
        crate::initialize();
        let mut h = Hasher::new(Mode::Plain);
        // Counter at the last 16-chunk boundary before 2^54: adding STAGE_LEN
        // (16 KiB) would reach 2^64 bytes exactly.
        h.core.chunk_state.set_chunk_counter((1u64 << 54) - (STAGE_LEN / CHUNK_LEN) as u64);
        h.core.push_group(&[0u8; BLOCK_LEN]);
    }

    #[test]
    #[should_panic(expected = "staged bytes exceed STAGE_LEN")]
    fn stage_append_checks_capacity() {
        crate::initialize();
        let mut h = Hasher::new(Mode::Plain);
        h.stage(&[0u8; STAGE_LEN]);
        h.stage(&[0u8; 1]);
    }

    /// With `hold`, a stage that fills a whole group from the message's
    /// start is kept (`held_group`) and the rest of the input handed back,
    /// for `update_each` to hash the group beside other hashers' groups.
    #[test]
    fn test_gather_part_holds_a_whole_group() {
        crate::initialize();
        let input = painted();
        let mut h = Hasher::new(Mode::Plain);
        h.update(&input[..STAGE_LEN]);
        h.update(&input[STAGE_LEN..STAGE_LEN + 100]);
        let rest = h.gather_part(&input[STAGE_LEN + 100..2 * STAGE_LEN + 50], None, true);
        assert_eq!(rest.len(), 50, "the rest handed back");
        let (counter, bytes) = h.held_group().expect("a whole group held");
        assert_eq!((counter, &bytes[..]), ((STAGE_LEN / CHUNK_LEN) as u64, &input[STAGE_LEN..2 * STAGE_LEN]));
    }

    #[cfg(target_arch = "aarch64")]
    #[test]
    fn set_platform_for_test_updates_chunk_state_platform() {
        crate::initialize();
        let mut h = Hasher::new(Mode::Plain);
        h.set_platform_for_test(Platform::SME2);
        assert_eq!(h.platform(), Platform::SME2);
        h.set_platform_for_test(Platform::NEON);
        assert_eq!(h.platform(), Platform::NEON);
    }

    /// Panicking inside `Hasher::update_with`'s callback (whether flushing
    /// staged bytes or hashing direct whole groups) or returning wrong-place
    /// `Cv`s aborts the process via crash-only `fail_stop` — even if wrapped in
    /// `catch_unwind` — rather than leaving a partially updated `Hasher` behind.
    /// Over-length preflight refusal still panics before mutating state.
    #[test]
    fn update_with_callback_panic_aborts_fail_stop() {
        const CHILD_ENV: &str = "BLAKE3_UPDATE_WITH_ABORT_CASE";
        if let Ok(case) = std::env::var(CHILD_ENV) {
            crate::initialize();
            let data = painted();
            let _ = std::panic::catch_unwind(core::panic::AssertUnwindSafe(|| match case.as_str() {
                "staged" => {
                    let mut h = Hasher::new(Mode::Plain);
                    h.update(&data[..8_192]);
                    h.update_with(&data[8_192..3 * STAGE_LEN], STAGE_LEN, &|_, _, _, _| panic!("callback boom"));
                }
                "direct" => {
                    let mut h = Hasher::new(Mode::Plain);
                    h.update_with(&data[..2 * STAGE_LEN], STAGE_LEN, &|_, _, _, _| panic!("direct boom"));
                }
                "wrong_cv" => {
                    let mut h = Hasher::new(Mode::Plain);
                    h.update_with(&data[..2 * STAGE_LEN], STAGE_LEN, &|_, _, _, _| [Cv::at(0, 0, [0; 32]), Cv::at(0, 1, [0; 32])]);
                }
                "wrong_left_half" => update_with_one_wrong_half(0),
                "wrong_right_half" => update_with_one_wrong_half(1),
                other => panic!("unexpected child case: {other}"),
            }));
            // Must never be reached: `Failed::drop` calls `fail_stop()`.
            std::process::exit(0);
        }

        crate::initialize();
        let data = painted();

        // Non-panicking `update_with` succeeds and leaves `Hasher` usable.
        let mut ok = Hasher::new(Mode::Plain);
        ok.update(&data[..8_192]);
        ok.update_with(&data[8_192..3 * STAGE_LEN], STAGE_LEN, &|tree, level, index, bytes| tree.subtree_halves(level, index, bytes));
        assert_eq!(ok.finalize(), crate::convenience::hash(&data[..3 * STAGE_LEN]));

        // Over-length preflight refuses before entering guarded mutation.
        let mut near_limit = Hasher::new(Mode::Plain);
        near_limit.core.chunk_state.set_chunk_counter((1u64 << 54) - 1);
        near_limit.update(&[0u8; CHUNK_LEN - 2]);
        let over = std::panic::catch_unwind(core::panic::AssertUnwindSafe(|| {
            near_limit.update_with(&[0u8; 2], STAGE_LEN, &|t, l, i, b| t.subtree_halves(l, i, b));
        }));
        assert!(over.is_err(), "expected 2^64 - 1 length refusal");

        // Mid-mutation callback panics and wrong-position CVs must abort even
        // when the caller wraps `update_with` in `catch_unwind`.
        let exe = std::env::current_exe().expect("test executable path");
        for case in ["staged", "direct", "wrong_cv", "wrong_left_half", "wrong_right_half"] {
            let output = std::process::Command::new(&exe)
                .arg("--exact")
                .arg("incremental::test::update_with_callback_panic_aborts_fail_stop")
                .arg("--nocapture")
                .env(CHILD_ENV, case)
                .output()
                .expect("spawn crash-only child");
            assert!(!output.status.success(), "{case}: child exited cleanly instead of aborting via fail_stop");
            #[cfg(unix)]
            {
                use std::os::unix::process::ExitStatusExt;
                assert_eq!(output.status.signal(), Some(libc::SIGABRT), "{case}: expected SIGABRT from fail_stop, got {:?}", output.status);
            }
            #[cfg(not(unix))]
            assert_ne!(output.status.code(), Some(0), "{case}: catch_unwind must not survive fail_stop");
        }
    }

    #[test]
    fn hasher_size_and_digests_across_clone_and_reset() {
        crate::initialize();
        #[cfg(target_pointer_width = "64")]
        assert!(core::mem::size_of::<Hasher>() <= 26_624, "Hasher grew to {} bytes", core::mem::size_of::<Hasher>());

        let data: Vec<u8> = (0usize..70_000).map(|i| (i.wrapping_mul(29) ^ (i >> 6)) as u8).collect();
        let expected = crate::convenience::hash(&data);
        let mut h = Hasher::new(Mode::Plain);
        h.update(&data[..1234]);
        let mut c = h.clone();
        c.update(&data[1234..]);
        assert_eq!(c.finalize(), expected, "clone");

        let mut dst = Hasher::new(Mode::Plain);
        dst.clone_from(&h);
        dst.update(&data[1234..]);
        assert_eq!(dst.finalize(), expected, "clone_from");

        h.reset();
        h.update(&data);
        assert_eq!(h.finalize(), expected, "reset");
    }

    /// Framed prefix + large body updates (`1..1024 B` prefix followed by
    /// `>= 16 KiB` total) bypass copying 16 KiB into the stage, stay aligned
    /// on chunk-0 power-of-two subtrees, match `blake3` across modes/XOF/clone/
    /// continued updates, and never read past guarded slice boundaries (#782).
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[test]
    fn framed_prefix_body_skips_stage_fill_and_matches_reference() {
        use crate::test::guard::Guarded;

        crate::initialize();
        let max_len = 2 * 1024 * 1024 + 3 * STAGE_LEN + 137;
        let mut data = std::vec![0u8; max_len];
        crate::test::paint_test_input(&mut data);
        let key = [0x6du8; KEY_LEN];
        let modes = [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("blake3-servil #782 framed test"))];

        // 1. Causal invariant: exact multiple-of-16 KiB total after a short
        //    prefix must incur 0 stage copies during the body update (and a
        //    trailing tail incurs at most 1 copy for the tail alone).
        let mut golden = crate::test::Golden::new("incremental_framed_prefix");
        for &(prefix_len, total_len, expected_copies) in &[
            (2usize, 16 * 1024, 0u64),
            (14, 32 * 1024, 0),
            (2, 64 * 1024, 0),
            (1023, 64 * 1024, 0),
            (2, 64 * 1024 + 2, 1),
            (14, 1024 * 1024, 0),
            (2, 1024 * 1024 + 2, 1),
        ] {
            let mut h = Hasher::new(Mode::Keyed(&key));
            h.update(&data[..prefix_len]);
            crate::COUNTED.with(|c| c[crate::Counted::Staged as usize].set(0));
            h.update(&data[prefix_len..total_len]);
            let copies = crate::COUNTED.with(|c| c[crate::Counted::Staged as usize].get());
            assert_eq!(copies, expected_copies, "prefix={prefix_len} total={total_len}: unexpected stage copies");
            golden.add(h.finalize().as_bytes());
        }

        for &mode in &modes {
            for &prefix_len in &[1usize, 2, 14, 63, 64, 65, 255, 512, 1023] {
                for &total_len in &[
                    16 * 1024,
                    16 * 1024 + 1,
                    32 * 1024 - 1,
                    32 * 1024,
                    32 * 1024 + 2,
                    64 * 1024,
                    64 * 1024 + 2,
                    64 * 1024 + 17 * 1024 + 5,
                    128 * 1024,
                    128 * 1024 + 3,
                ] {
                    let mut h = Hasher::new(mode);
                    h.update(&data[..prefix_len]);
                    h.update(&data[prefix_len..total_len]);
                    golden.add(h.finalize().as_bytes());
                    let mut c = h.clone();
                    let extra_end = total_len + 19_003;
                    c.update(&data[total_len..extra_end]);
                    golden.add(c.finalize().as_bytes());
                }
            }
        }

        for &(prefix_len, total_len) in &[(2usize, 1024 * 1024), (2, 1024 * 1024 + 2), (14, 1024 * 1024 + 64 * 1024 + 7), (2, 2 * 1024 * 1024 + 2)] {
            let mut h = Hasher::new(Mode::Keyed(&key));
            h.update(&data[..prefix_len]);
            h.update(&data[prefix_len..total_len]);
            golden.add(h.finalize().as_bytes());
            let mut xof = [0u8; 192];
            let mut reader = h.finalize_xof();
            reader.set_position(73);
            reader.fill(&mut xof);
            golden.add(xof.as_slice());
        }

        for &(prefix_len, total_len) in &[(2usize, 16 * 1024), (2, 32 * 1024), (2, 64 * 1024), (2, 64 * 1024 + 2), (14, 128 * 1024)] {
            let body_len = total_len - prefix_len;
            let mut guarded_body = Guarded::new(body_len, true);
            guarded_body.bytes().copy_from_slice(&data[prefix_len..total_len]);
            let mut h = Hasher::new(Mode::Keyed(&key));
            h.update(&data[..prefix_len]);
            h.update(guarded_body.as_bytes());
            golden.add(h.finalize().as_bytes());
        }
        golden.check(0xbee118601c373583);

        // 5. Explicit NEON fallback on AArch64 (including when SME2 is present).
        #[cfg(target_arch = "aarch64")]
        {
            let mut golden_neon = crate::test::Golden::new("incremental_framed_prefix_neon");
            for &(prefix_len, total_len) in &[(2usize, 16 * 1024), (2, 64 * 1024), (2, 64 * 1024 + 2), (14, 128 * 1024 + 5)] {
                let mut h = Hasher::new(Mode::Keyed(&key));
                h.set_platform_for_test(Platform::NEON);
                h.update(&data[..prefix_len]);
                h.update(&data[prefix_len..total_len]);
                golden_neon.add(h.finalize().as_bytes());
            }
            golden_neon.check(0xb6aa846704f8e893);
        }
    }
}
