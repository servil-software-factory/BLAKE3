//! [`hash_each`]: a collection of messages of any lengths, each hashed,
//! with short messages' chunks side by side in the SIMD lanes.
//!
//! Chunk k of every message has chunk counter k, so the full chunks k of
//! different messages hash in one call of the many-inputs kernel, at counter
//! k for every lane. Messages of up to a chunk share lanes by their block
//! counts (`hash_by_blocks`); NEON with SHA-3 includes their last blocks in
//! the same pass. Messages of 16 chunks or more fill the lanes alone; a
//! longer message's last partial chunk hashes on its own. Each message's
//! chunk chaining values then merge into its root as BLAKE3's tree places them.

use crate::many::TABLE;
use crate::platform::Platform;
use crate::throughput::Blocks;
use crate::{CHUNK_END, CHUNK_LEN, CHUNK_START, CVBytes, CVWords, ChunkState, Hash, Hasher, IncrementCounter, Mode, OUT_LEN};

// Many messages arriving at once, such as a server's uploads, each with
// its own Hasher: one call takes the pieces that have arrived for all of
// them, which hash faster together than one Hasher::update each.

/// Feed each piece to its hasher: `(i, bytes)` does
/// `hashers[i].update(bytes)`, each hasher's pieces in their order in
/// `pieces`. Call it once with all the pieces your program has in hand
/// (one turn of its event loop): never slower than one
/// [`update`](Hasher::update) each: many messages arriving at once, such
/// as a server's uploads, each with its own [`Hasher`]. Requires each
/// `i < hashers.len()` and every message length `< 2^64`.
/// Finish the messages with [`finalize_each`]: plain messages of up to 1024
/// bytes wait whole in their stage (on both x86-64 and AArch64), so those
/// that finish together hash side by side there. Because a staged plain
/// first chunk has not yet compressed into `ChunkState`, calling a
/// non-consuming `Hasher::finalize()` mid-chunk rehashes that staged prefix
/// afresh; callers that finish each message once via `finalize_each` avoid
/// that cost.
///
/// # Panics
///
/// Panics on an out-of-range index (validated before mutating any hasher) or
/// on a message exceeding `2^64 - 1` bytes. Per the
/// [crash-only contract](crate#crash-only-contract-no-catch_unwind), recovery
/// via `catch_unwind` is unsupported, and any panic once mutation begins
/// terminates the process immediately via `fail_stop` regardless of panic
/// strategy.
///
/// # Or the Pipeline
///
/// A program with threads to give, whose messages keep arriving, has a
/// faster way in the crate `blake3-servil-multithreaded` (this library with its thread
/// pool): its `throughput::Pipeline` splits across worker cores (historically
/// beating pre-batching `update_each` on 1,024 open 1 KiB messages on Ryzen
/// 9700X / EPYC 9255, November 22, 2026, BLAKE3 #470, and taking a third of
/// the time for 64 open messages of 1 MiB). It holds a room of 64 KiB for
/// each open message. This call stays the right one:
///
/// - on one thread;
/// - for more open messages than the program has 64 KiB each for (a
///   `Hasher` is 26 KiB, and touches only what it uses);
/// - where a message's running state is wanted: a clone, a `finalize`
///   part-way;
/// - for a small burst after a gap, about 256 KiB a turn, where the
///   Pipeline's workers must first wake: there it read from 6% faster to
///   20% slower than this call on the same two machines.
///
/// # Key-dependent timing
///
/// Hashers may use different secret keys. Grouping, kernel selection, and
/// temporary storage sizes are independent of key values and key equality.
/// See the [key-independence contract](crate#key-dependent-timing).
///
/// ```
/// # blake3_servil_core::initialize();
/// use blake3_servil_core::{convenience::Hasher, throughput};
/// let mut hashers = vec![Hasher::new(blake3_servil_core::Mode::Plain), Hasher::new(blake3_servil_core::Mode::Plain)];
/// throughput::update_each(&mut hashers, &[(0, b"ab"), (1, b"xyz"), (0, b"c")]);
/// let mut out = [[0u8; 32]; 2];
/// throughput::finalize_each(&mut hashers, &mut out);
/// let hash = blake3_servil_core::convenience::hash;
/// assert_eq!((&out[0], &out[1]), (hash(b"abc").as_bytes(), hash(b"xyz").as_bytes()));
/// ```
pub fn update_each(hashers: &mut [Hasher], pieces: &[(usize, &[u8])]) {
    update_turn(hashers, pieces);
}

/// The hash of each hasher in `hashers`: `out[k]` is what `hashers[k].borrow_mut().finalize()`
/// would give, and each hasher is then reset for its next message. Requires
/// `out.len() == hashers.len()`.
///
/// Accepts `&mut [Hasher]` (zero allocation for contiguous slices),
/// `&mut [&mut Hasher]` (arbitrary subsets or reordered slices of disjoint
/// hashers, with distinctness enforced at compile time by Rust's borrow
/// checker), or `&mut [Box<Hasher>]`.
///
/// Messages that finish in one call hash side by side where the CPU has
/// the lanes (with at least two eligible hashers in a 128-hasher window):
/// on x86-64, staged plain 1 KiB chunks via `hash_many_rounded` (ceiling
/// 32 lanes on Zen 5 / 16 on AVX-512 / 8 on AVX2 / 4 on SSE4.1), staged
/// plain multi-block `65..=1023 B` messages on AVX2/AVX-512 via
/// `hash_by_blocks` (equal-prefix-length blocks batched in SIMD, and on Linux
/// x86-64 AVX-512/AVX2 their final blocks compressed in `output16`/`output8`
/// SIMD lanes for chunks of four or more; SSE4.1 finishes staged `< 1 KiB`
/// messages individually), and `output16`/`output8` for every 4+ eligible
/// counter-zero final blocks packed from remaining hashers on Linux
/// AVX-512/AVX2; on AArch64, staged plain messages of up to 1024 bytes via
/// `hash_by_blocks` and counter-zero final blocks via NEON `output8`.
///
/// # Panics
///
/// Panics if `out.len() != hashers.len()`. Under the crate's crash-only
/// contract, callers must not rely on catching panics via `catch_unwind`.
///
/// # Key-dependent timing
///
/// Selected hashers may use different secret keys. Key values and key equality
/// select neither the finalization path nor its amount of work.
/// See the [key-independence contract](crate#key-dependent-timing).
pub fn finalize_each<H: core::borrow::BorrowMut<Hasher>>(hashers: &mut [H], out: &mut [[u8; OUT_LEN]]) {
    assert_eq!(hashers.len(), out.len(), "one digest per message named");
    if hashers.is_empty() {
        return;
    }
    if hashers.len() == 1 {
        let h = hashers[0].borrow_mut();
        out[0] = *h.take_root_hash().as_bytes();
        h.reset();
        return;
    }
    // Delegate multi-hasher batching in 128-slot windows to one helper so
    // empty/singleton calls stay small and generic `H` stays concise.
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    finalize_each_windows(hashers, out);
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    for (item, digest) in hashers.iter_mut().zip(out) {
        let h = item.borrow_mut();
        *digest = *h.take_root_hash().as_bytes();
        h.reset();
    }
}

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
#[inline(always)]
fn finalize_each_one_window<H: core::borrow::BorrowMut<Hasher>>(
    h_chunk: &mut [H],
    o_chunk: &mut [[u8; OUT_LEN]],
    #[cfg(all(test, target_arch = "x86_64"))] counted_output_turn: &mut bool,
) {
    use crate::output_common::FINALIZE_BATCH;
    use core::mem::MaybeUninit;
    let n = h_chunk.len();
    let mut refs: [MaybeUninit<&mut Hasher>; FINALIZE_BATCH] = [const { MaybeUninit::uninit() }; FINALIZE_BATCH];
    for (slot, item) in refs[..n].iter_mut().zip(h_chunk.iter_mut()) {
        slot.write(item.borrow_mut());
    }
    // Sound: every slot in `refs[..n]` was initialized above with a unique `&mut Hasher`
    // borrowed from `h_chunk`, and `refs_slice` does not outlive `h_chunk`.
    let refs_slice = unsafe { core::slice::from_raw_parts_mut(refs.as_mut_ptr().cast::<&mut Hasher>(), n) };
    #[cfg(all(test, target_arch = "x86_64"))]
    crate::ffi_output::finalize_each_window(refs_slice, o_chunk, counted_output_turn);
    #[cfg(not(all(test, target_arch = "x86_64")))]
    crate::ffi_output::finalize_each_window(refs_slice, o_chunk);
}

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
fn finalize_each_windows<H: core::borrow::BorrowMut<Hasher>>(hashers: &mut [H], out: &mut [[u8; OUT_LEN]]) {
    use crate::output_common::FINALIZE_BATCH;
    #[cfg(all(test, target_arch = "x86_64"))]
    let mut counted_output_turn = false;
    let mut off = 0usize;
    while off < hashers.len() {
        let n = (hashers.len() - off).min(FINALIZE_BATCH);
        let end = off + n;
        #[cfg(all(test, target_arch = "x86_64"))]
        finalize_each_one_window(&mut hashers[off..end], &mut out[off..end], &mut counted_output_turn);
        #[cfg(not(all(test, target_arch = "x86_64")))]
        finalize_each_one_window(&mut hashers[off..end], &mut out[off..end]);
        off = end;
    }
}

#[inline]
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(crate) fn finalize_slots_serial(hashers: &mut [&mut Hasher], slots: &[u8], o_chunk: &mut [[u8; OUT_LEN]]) {
    for &k in slots {
        let k = usize::from(k);
        o_chunk[k] = *hashers[k].take_root_hash().as_bytes();
    }
}

/// Hash each held stage's 16 leaf chunks serially per stage on `platform` into
/// `level`, using each hasher's own domain key and flags.
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(crate) fn hash_held_leaves_serial(hashers: &[Hasher], held: &[usize], platform: Platform, level: &mut [[u8; OUT_LEN]]) {
    const PER: usize = crate::STAGE_LEN / CHUNK_LEN;
    for (k, &i) in held.iter().enumerate() {
        let h = &hashers[i];
        let (counter, bytes) = h.held_group().expect("a held group");
        let refs: [&[u8; CHUNK_LEN]; PER] = core::array::from_fn(|j| bytes[j * CHUNK_LEN..(j + 1) * CHUNK_LEN].try_into().unwrap());
        let domain = h.domain();
        platform.hash_many(
            &refs,
            domain.key(),
            counter,
            IncrementCounter::Yes,
            domain.flags(),
            CHUNK_START,
            CHUNK_END,
            level[k * PER..(k + 1) * PER].as_flattened_mut(),
        );
    }
}

/// Common platform for a grouped cohort: uses the shared SME2 accelerator only
/// when EVERY participating hasher permits it; if any hasher in `indices` was
/// pinned via `on_this_core()`, the entire cohort stays on `Platform::own_core`
/// regardless of index order.
#[inline]
#[cfg(not(target_arch = "arm"))]
pub(crate) fn cohort_platform(hashers: &[Hasher], indices: &[usize]) -> Platform {
    let Some(&first) = indices.first() else {
        return Platform::detect();
    };
    let base = hashers[first].platform();
    #[cfg(target_arch = "aarch64")]
    if matches!(base, Platform::SME2) && indices.iter().any(|&i| !matches!(hashers[i].platform(), Platform::SME2)) {
        return Platform::NEON;
    }
    base
}

/// Shared 3-or-4-level held-group parent reduction and commit driver for both
/// shared-key cohorts (`hash_cohort_on`) and independent-key lanes
/// (`output_common::reduce_held_parents`). Reduces `16 -> 8 -> 4 -> 2` CVs per
/// held stage, then skips the final `2 -> 1` parent layer whenever every held
/// stage starts at chunk 0 (public counter; avoids computing discarded roots).
#[cfg(not(target_arch = "arm"))]
#[inline(always)]
pub(crate) fn reduce_held_parents_with<'a>(
    hashers: &mut [Hasher],
    held: &[usize],
    mut level: &'a mut [[u8; OUT_LEN]],
    mut next: &'a mut [[u8; OUT_LEN]],
    mut run_level: impl FnMut(&[Hasher], usize, &[[u8; OUT_LEN]], &mut [[u8; OUT_LEN]]),
) {
    const PER: usize = crate::STAGE_LEN / CHUNK_LEN;
    const { assert!(PER == 16) };
    let n = held.len();
    for depth in 0..3 {
        let per_message = PER >> (depth + 1);
        let count = n * per_message;
        run_level(hashers, per_message, &level[..2 * count], &mut next[..count]);
        core::mem::swap(&mut level, &mut next);
    }
    let all_first = held.iter().all(|&i| hashers[i].held_group().expect("a held group").0 == 0);
    if all_first {
        commit_held_groups(hashers, held, &level[..2 * n], None);
    } else {
        run_level(hashers, 1, &level[..2 * n], &mut next[..n]);
        commit_held_groups(hashers, held, &level[..2 * n], Some(&next[..n]));
    }
}

/// Commit the held-group reduction back into each `Hasher`: when `counter == 0`,
/// commit the two half-subtree CVs from `pairs[2 * k..2 * k + 2]`; otherwise
/// commit the single subtree CV from `singles[k]`.
#[cfg(not(target_arch = "arm"))]
fn commit_held_groups(hashers: &mut [Hasher], held: &[usize], pairs: &[[u8; OUT_LEN]], singles: Option<&[[u8; OUT_LEN]]>) {
    for (k, &i) in held.iter().enumerate() {
        let (counter, _) = hashers[i].held_group().unwrap();
        let mut result = [0u8; crate::BLOCK_LEN];
        if counter == 0 {
            result.copy_from_slice(pairs[2 * k..2 * k + 2].as_flattened());
        } else {
            let roots = singles.expect("later-group tile reduced final parent level");
            result[..OUT_LEN].copy_from_slice(&roots[k]);
        }
        hashers[i].take_held(&result);
    }
}

/// Maximum piece count checked in one tail-recursive pass before balanced
/// splitting. In release builds LLVM lowers `check_piece_indices_tco` to a
/// flat loop; in unoptimized debug builds this keeps worst-case stack depth
/// bounded to `<= 64 + log2(n)` frames (~25 KiB even at maximum addressable
/// length, well within 128 KiB–512 KiB worker stacks).
const PIECES_LINEAR_LIMIT: usize = 64;

fn check_piece_indices_tco(pieces: &[(usize, &[u8])], hashers_len: usize) {
    let Some((&(i, _), rest)) = pieces.split_first() else {
        return;
    };
    assert!(i < hashers_len, "update_each piece index {i} out of bounds for {hashers_len} hashers");
    check_piece_indices_tco(rest, hashers_len);
}

fn check_piece_indices(pieces: &[(usize, &[u8])], hashers_len: usize) {
    if pieces.len() <= PIECES_LINEAR_LIMIT {
        check_piece_indices_tco(pieces, hashers_len);
        return;
    }
    let (lo, hi) = pieces.split_at(pieces.len() / 2);
    check_piece_indices(lo, hashers_len);
    check_piece_indices(hi, hashers_len);
}

/// A turn of pieces for many hashers, in caller order: each piece
/// gathered into its hasher's stage; a stage that fills a whole group is
/// held, and its hasher's later bytes (the rest of that piece, and its
/// later pieces) wait, in order, until the held groups hash together, up
/// to TABLE of them in one pass (one SME2 call for all; elsewhere a call
/// per group, then each parent level in one call). A full table, a full
/// waiting list, or the turn's end hashes what is held and gathers what
/// waited, pass after pass, until nothing waits. Outside a drain every
/// waiting piece's hasher is held (it entered waiting because the hasher
/// was held, or as the rest of the piece that filled the stage; only a
/// drain un-holds, and a drain leaves nothing waiting), so a hasher that
/// is not held has no earlier bytes waiting, and takes its piece now. Both
/// lists live on the stack: a turn allocates nothing.
fn update_turn(hashers: &mut [Hasher], pieces: &[(usize, &[u8])]) {
    check_piece_indices(pieces, hashers.len());
    update_turn_checked(hashers, pieces);
}

#[inline(always)]
fn update_turn_checked(hashers: &mut [Hasher], pieces: &[(usize, &[u8])]) {
    // All piece indices were validated above; any panic once mutation begins
    // (e.g., mid-batch 2^64 - 1 length overflow after earlier pieces updated)
    // terminates immediately via `fail_stop` even under `panic = "unwind"`.
    let guard = crate::self_test::Failed;
    let mut held = crate::stack_vec::StackVec::<usize, TABLE>::new();
    let mut waiting = crate::stack_vec::StackVec::<(usize, &[u8]), TABLE>::new();
    for &(i, bytes) in pieces {
        if waiting.is_full() || held.is_full() {
            drain(hashers, &mut held, &mut waiting);
        }
        if hashers[i].held_group().is_some() {
            waiting.push((i, bytes));
            continue;
        }
        gather(hashers, i, bytes, &mut held, &mut waiting);
    }
    drain(hashers, &mut held, &mut waiting);
    core::mem::forget(guard);
}

/// `bytes` into hasher `i`, which is not held: as much as fills its stage;
/// a filled stage is held and the rest of the piece waits.
fn gather<'a>(
    hashers: &mut [Hasher],
    i: usize,
    bytes: &'a [u8],
    held: &mut crate::stack_vec::StackVec<usize, TABLE>,
    waiting: &mut crate::stack_vec::StackVec<(usize, &'a [u8]), TABLE>,
) {
    // Debug-only: `gather` is called only for unheld hashers (checked by callers in `each`).
    debug_assert!(hashers[i].held_group().is_none(), "a held hasher's bytes wait");
    let rest = hashers[i].gather_part(bytes, None, true);
    assert!(rest.len() < bytes.len() || bytes.is_empty(), "a turn's pass gathered nothing");
    if hashers[i].held_group().is_some() {
        held.push(i);
        if !rest.is_empty() {
            waiting.push((i, rest));
        }
    }
}

/// Hash the held groups, then gather what waited, in order, pass after
/// pass, until nothing waits. Each pass starts with every hasher free, so
/// the first waiting piece of each hasher gathers and shrinks the bytes
/// in play; a hasher filled again in the pass sends its later pieces back
/// to wait. A pass holds at most one group per hasher and keeps at most
/// as many pieces waiting as it took, so neither list overflows.
fn drain<'a>(hashers: &mut [Hasher], held: &mut crate::stack_vec::StackVec<usize, TABLE>, waiting: &mut crate::stack_vec::StackVec<(usize, &'a [u8]), TABLE>) {
    loop {
        flush_held(hashers, held);
        if waiting.is_empty() {
            return;
        }
        let batch = core::mem::take(waiting);
        for &(i, bytes) in &batch {
            if hashers[i].held_group().is_some() {
                waiting.push((i, bytes));
            } else {
                gather(hashers, i, bytes, held, waiting);
            }
        }
        assert!(waiting.len() < batch.len() || !held.is_empty(), "drain made no progress");
    }
}

/// The fewest held stages that take the independent parent lanes. Two
/// keyed hashers each hash alone at full width instead: on an Ice Lake
/// Xeon the lanes cost a pair 3.5% of a whole cycle (16 and 32 KiB
/// messages in 4 KiB pieces, November 10, 2026), and from eight up they
/// gain 2-3% there and 7-11% on an EPYC 9255. The count is public; no
/// key decides the route.
#[cfg(not(target_arch = "arm"))]
const INDEPENDENT_MIN: usize = 3;

/// Hash every queued stage and clear the held table.
fn flush_held(hashers: &mut [Hasher], held: &mut crate::stack_vec::StackVec<usize, TABLE>) {
    if held.is_empty() {
        return;
    }
    let list = core::mem::take(held);
    hash_held(hashers, &list);
}

#[cfg(test)]
std::thread_local! {
    // Actual cohorts passed to the shared-key or independent-parent body.
    static HELD_GROUPS: core::cell::RefCell<Vec<Vec<usize>>> = const { core::cell::RefCell::new(Vec::new()) };
}

/// On x86-64 Linux and AArch64, hash the held stages with an independent key
/// per parent lane (and on SME2, one multi-group keyed leaf entry), when any
/// of them is keyed and there are enough of them, and say so. The mode, the
/// count and the platform, all public, choose; key values never determine
/// grouping, allocation or dispatch. Every other target compiles `hash_held`
/// as it was.
#[cfg(not(target_arch = "arm"))]
fn independent_lanes(hashers: &mut [Hasher], held: &[usize]) -> bool {
    if held.is_empty() {
        return false;
    }
    let platform = cohort_platform(hashers, held);
    #[cfg(target_arch = "x86_64")]
    if !matches!(platform, Platform::AVX2 | Platform::AVX512) {
        return false;
    }
    // Public plain mode fixes every key to the IV: those share one pass.
    if held.len() < INDEPENDENT_MIN || held.iter().all(|&i| hashers[i].is_plain()) {
        return false;
    }
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    {
        crate::ffi_output::held_groups(hashers, held, platform);
        #[cfg(test)]
        let _ = HELD_GROUPS.try_with(|groups| groups.borrow_mut().push(held.to_vec()));
        crate::counted(crate::Counted::HeldPass);
        true
    }
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    {
        let _ = platform;
        false
    }
}

#[cfg(test)]
std::thread_local! {
    /// Most recent `hash_cohort::<N>` workspace tier used on this thread.
    static LAST_COHORT_TIER: core::cell::Cell<usize> = const { core::cell::Cell::new(0) };
}

/// Hash the whole groups `held` names, one in each of those hashers'
/// stages, and pass each group's subtree to its hasher's core. The plain
/// hashers' groups hash together; a keyed or key-derivation hasher's group
/// hashes alone, since its key is secret and must not decide the work
/// (BLAKE3 #312): the mode alone, public, groups them.
fn hash_held(hashers: &mut [Hasher], held: &[usize]) {
    #[cfg(target_arch = "arm")]
    {
        for &i in held {
            hashers[i].flush_stage_serial();
        }
        return;
    }
    #[cfg(not(target_arch = "arm"))]
    {
        if independent_lanes(hashers, held) {
            return;
        }
        // Plain's key is the IV, the same for every plain hasher. Tile larger
        // cohorts in 16-stage L1D-hot blocks (`HeldWorkspace<16>`, ~15 KiB stack)
        // under one shared `Sme2Turn` so even 17..=128 plain hashers fit inside a
        // 64 KiB worker stack without reserving a 116 KiB `TABLE`-sized frame.
        const PLAIN_TILE: usize = 16;
        let mut plain = crate::stack_vec::StackVec::<usize, TABLE>::new();
        plain.extend(held.iter().copied().filter(|&i| hashers[i].is_plain()));
        if !plain.is_empty() {
            #[cfg(test)]
            let _ = HELD_GROUPS.try_with(|groups| groups.borrow_mut().push(plain.as_slice().to_vec()));
            #[cfg(test)]
            crate::counted(crate::Counted::HeldPass);
            let turn = crate::platform::Sme2Turn::take(cohort_platform(hashers, &plain), true);
            let platform = turn.platform();
            if plain.len() == 1 {
                hash_cohort_on::<1>(hashers, &plain, platform);
            } else {
                for tile in plain.as_slice().chunks(PLAIN_TILE) {
                    hash_cohort_on::<PLAIN_TILE>(hashers, tile, platform);
                }
            }
        }
        for &i in held {
            if !hashers[i].is_plain() {
                hash_cohort::<1>(hashers, &[i]);
            }
        }
    }
}

/// Parent blocks supplied by a full staged message's pairs of CVs.
#[cfg(not(target_arch = "arm"))]
const STAGE_PARENTS: usize = ALONE_CHUNKS / 2;

/// Contiguous parent inputs retain the kernels' direct path. Both CV
/// levels live on the stack; ping-pong leaves the final two children in
/// the other buffer. Block supplies the existing 64-byte alignment.
#[cfg(not(target_arch = "arm"))]
pub(crate) struct HeldWorkspace<const N: usize> {
    level: crate::stack_vec::StackVec<[crate::throughput::Block; STAGE_PARENTS], N>,
    next: crate::stack_vec::StackVec<[crate::throughput::Block; STAGE_PARENTS / 2], N>,
}

#[cfg(not(target_arch = "arm"))]
impl<const N: usize> HeldWorkspace<N> {
    /// Empty buffers, ready to initialize in their final place.
    #[inline(always)]
    pub(crate) fn new() -> Self {
        const {
            assert!(ALONE_CHUNKS == 16 && crate::STAGE_LEN == ALONE_CHUNKS * CHUNK_LEN);
        }
        Self { level: crate::stack_vec::StackVec::new(), next: crate::stack_vec::StackVec::new() }
    }

    /// Call once, with 1 <= count <= N: initialize through a borrow of the
    /// workspace's final place, then borrow its two CV levels.
    pub(crate) fn buffers(&mut self, count: usize) -> (&mut [CVBytes], &mut [CVBytes]) {
        assert!(count > 0 && count <= N && self.level.is_empty() && self.next.is_empty(), "one fresh HeldWorkspace per cohort");
        self.level.extend(core::iter::repeat_n([crate::throughput::Block::ZERO; STAGE_PARENTS], count));
        self.next.extend(core::iter::repeat_n([crate::throughput::Block::ZERO; STAGE_PARENTS / 2], count));
        let (level, _) = crate::throughput::Block::bytes_mut(self.level.as_mut_slice().as_flattened_mut()).as_chunks_mut::<OUT_LEN>();
        let (next, _) = crate::throughput::Block::bytes_mut(self.next.as_mut_slice().as_flattened_mut()).as_chunks_mut::<OUT_LEN>();
        (level, next)
    }
}

/// Hash 1..=N distinct held stages: plain hashers together, or one keyed
/// or derive-key hasher. Acquires an SME2 turn for the cohort and records
/// test pass counters, then delegates to [`hash_cohort_on`].
#[cfg(not(target_arch = "arm"))]
#[inline(never)]
fn hash_cohort<const N: usize>(hashers: &mut [Hasher], alike: &[usize]) {
    #[cfg(test)]
    let _ = HELD_GROUPS.try_with(|groups| groups.borrow_mut().push(alike.to_vec()));
    #[cfg(test)]
    crate::counted(crate::Counted::HeldPass);
    let turn = crate::platform::Sme2Turn::take(cohort_platform(hashers, alike), true);
    hash_cohort_on::<N>(hashers, alike, turn.platform());
}

/// Hash one tile of 1..=N distinct held stages on `platform` (with any SME2
/// turn held by the caller across tiles). Keeps chunks and each parent level
/// in a bounded `HeldWorkspace<N>` on the stack.
// Keep the workspace frame out of empty turns and the other mode's caller.
#[cfg(not(target_arch = "arm"))]
#[inline(never)]
fn hash_cohort_on<const N: usize>(hashers: &mut [Hasher], alike: &[usize], platform: Platform) {
    use crate::{BLOCK_LEN, PARENT};
    let first = alike[0];
    #[cfg(test)]
    let _ = LAST_COHORT_TIER.try_with(|t| t.set(N));
    let domain = hashers[first].domain();
    let flags = domain.flags();
    // Plain cohorts hash under the constant IV directly (fault isolation),
    // while a keyed or derive-key hasher hashes alone here under its own key.
    let key = if domain.is_plain() { *crate::IV } else { *domain.key() };
    let mut work = HeldWorkspace::<N>::new();
    let (level, next) = work.buffers(alike.len());
    #[cfg(target_arch = "aarch64")]
    let on_sme2 = matches!(platform, Platform::SME2);
    #[cfg(not(target_arch = "aarch64"))]
    let on_sme2 = false;
    {
        let mut refs = crate::stack_vec::StackVec::<[&[u8; CHUNK_LEN]; ALONE_CHUNKS], N>::new();
        refs.extend(alike.iter().map(|&i| {
            let hasher = &hashers[i];
            // The shared key serves plain hashers only. Check the public
            // mode as we take each stage, without comparing key bytes.
            assert!(alike.len() == 1 || hasher.is_plain(), "only plain hashers share a cohort");
            let stage = hasher.held_group().expect("a held group").1;
            core::array::from_fn(|j| stage[j * CHUNK_LEN..(j + 1) * CHUNK_LEN].try_into().unwrap())
        }));
        let refs = refs.as_slice().as_flattened();
        let mut counters = crate::stack_vec::StackVec::<u64, N>::new();
        counters.extend(alike.iter().map(|&i| hashers[i].held_group().unwrap().0));
        if on_sme2 {
            #[cfg(target_arch = "aarch64")]
            // Sound: the turn detects SME2. Borrowed stages and stack output
            // are disjoint, with one counter per full 16-chunk stage.
            unsafe {
                crate::sme2::hash_groups_at(refs, &counters, &key, flags, CHUNK_START, CHUNK_END, level.as_flattened_mut())
            };
        } else {
            for (k, &counter) in counters.iter().enumerate() {
                platform.hash_many(
                    &refs[k * ALONE_CHUNKS..(k + 1) * ALONE_CHUNKS],
                    &key,
                    counter,
                    IncrementCounter::Yes,
                    flags,
                    CHUNK_START,
                    CHUNK_END,
                    level[k * ALONE_CHUNKS..(k + 1) * ALONE_CHUNKS].as_flattened_mut(),
                );
            }
        }
    }
    let parent_flags = flags | PARENT;
    reduce_held_parents_with(hashers, alike, level, next, |_hashers, _per_message, src, dst| {
        let count = dst.len();
        let bytes = src.as_flattened();
        if on_sme2 {
            // SME2's parent kernel reads a group of sixteen blocks through
            // one pointer: the level goes to it as the run of memory it
            // is, not as a table of sixteen borrows.
            #[cfg(target_arch = "aarch64")]
            // Sound: the turn's platform is SME2 only where detection
            // found it.
            unsafe {
                crate::sme2::hash_block_run(bytes, &key, parent_flags, dst.as_flattened_mut())
            };
        } else {
            // Eight parent blocks per full stage. Derive descriptor rows
            // from that layout, including its readable final padding.
            let (full, tail) = bytes.as_chunks::<BLOCK_LEN>().0.as_chunks::<STAGE_PARENTS>();
            let mut rows = crate::stack_vec::StackVec::<_, N>::new();
            rows.extend(full.iter().map(|row| row.each_ref()));
            if let Some(first) = tail.first() {
                rows.push(core::array::from_fn(|i| tail.get(i).unwrap_or(first)));
            }
            platform.hash_many(&rows.as_slice().as_flattened()[..count], &key, 0, IncrementCounter::No, parent_flags, 0, 0, dst.as_flattened_mut());
        }
    });
}

/// Messages of this many chunks or more fill the lanes alone.
const ALONE_CHUNKS: usize = 16;

/// The hash of each message, of any lengths, on the calling thread:
/// `out[i]` is [`hash_blocks`](crate::throughput::hash_blocks)`(mode, items[i])`,
/// each item a zero-padded whole-block [`Blocks`] message. Short messages hash
/// together without copying or zero-padding partial tails, so a collection of
/// small items (a directory's files, a repository's objects) takes less time
/// than one call each. Requires `out.len() == items.len()`.
///
/// ```
/// # blake3_servil_core::initialize();
/// use blake3_servil_core::{Mode, convenience, throughput::{self, Block, Blocks}};
/// let mut storage: Vec<Vec<Block>> = (0..100).map(|i| vec![Block([i as u8; 64]); (100 * i as usize).div_ceil(64)]).collect();
/// let items: Vec<Blocks<'_>> = storage.iter_mut().enumerate().map(|(i, b)| Blocks::from_mut(b, 100 * i)).collect();
/// let mut out = vec![[0u8; 32]; items.len()];
/// throughput::hash_each(Mode::Plain, &items, &mut out);
/// assert_eq!(&out[42], convenience::hash(&[42u8; 4200]).as_bytes());
/// ```
pub fn hash_each(mode: Mode, items: &[Blocks<'_>], out: &mut [[u8; OUT_LEN]]) {
    assert_eq!(items.len(), out.len(), "one digest per item");
    let mut room = core::mem::MaybeUninit::uninit();
    let (key, flags) = mode.key(&mut room);
    let platform = Platform::detect();
    hash_each_on(key, flags, items, out, platform, |item| crate::hash_serial_blocks_on(platform, item, key, flags));
}

/// The hash of each message in `items`, of any lengths, stored in ordinary
/// byte slices `&[u8]`: `out[i]` becomes the hash of `items[i]`.
///
/// Shares the same cross-message SIMD batching as [`hash_each`] without
/// requiring 64-byte-aligned, zero-padded [`Blocks`]. When your messages are
/// already stored in [`Blocks`], prefer [`hash_each`] so partial final blocks
/// are read directly without a stack tail copy.
///
/// # Panics
///
/// If `out.len() != items.len()`.
pub fn hash_each_slices(mode: Mode, items: &[&[u8]], out: &mut [[u8; OUT_LEN]]) {
    assert_eq!(items.len(), out.len(), "one digest per item");
    let mut room = core::mem::MaybeUninit::uninit();
    let (key, flags) = mode.key(&mut room);
    let platform = Platform::detect();
    hash_each_on(key, flags, items, out, platform, |item| crate::hash_serial_on(item, key, flags, platform));
}

/// The most items [`hash_by_blocks`] sorts at once: a stream task's
/// members, or with SME2 its message kernel's table.
#[cfg(target_arch = "aarch64")]
pub(crate) const BY_BLOCKS_AT_ONCE: usize = TABLE;
#[cfg(not(target_arch = "aarch64"))]
pub(crate) const BY_BLOCKS_AT_ONCE: usize = 64;

/// The digest of each of `items`, every one of up to a chunk, of any
/// lengths, by their blocks: those with as many whole blocks before their
/// last (k) side by side on the platform's hash_many, up to sixteen at a
/// time. On NEON with SHA-3 their last blocks run in the same lanes,
/// each with its own length (the l kernels). Other platforms hash the
/// prefix with CHUNK_START on the first block and no end, leaving each its
/// chaining value; then each one's last block (1 to 64 bytes, zero-padded;
/// an empty message's is empty) compressed on its own with CHUNK_END and
/// ROOT, CHUNK_START too where k is 0. When `I::ZERO_PADDED` is true
/// (`Blocks`), final blocks are read directly in place without stack buffers
/// or `copy_from_slice`. Up to BY_BLOCKS_AT_ONCE items are sorted at once, on
/// the stack. Requires AVX2 or AVX-512 on x86-64; NEON on AArch64.
pub(crate) fn hash_by_blocks<I: Item>(items: &[I], key: &CVWords, flags: u8, out: &mut [[u8; OUT_LEN]], platform: Platform) {
    hash_chunks_by_blocks(items, key, 0, flags, CHUNK_END | crate::ROOT, out, platform);
}

fn hash_chunks_by_blocks<I: Item>(items: &[I], key: &CVWords, counter: u64, flags: u8, flags_end: u8, out: &mut [[u8; OUT_LEN]], platform: Platform) {
    assert_eq!(items.len(), out.len(), "one digest per item");
    assert!(items.iter().all(|i| i.bytes().len() <= CHUNK_LEN), "items of up to a chunk");
    for (items, out) in items.chunks(BY_BLOCKS_AT_ONCE).zip(out.chunks_mut(BY_BLOCKS_AT_ONCE)) {
        by_blocks_at_once(items, key, counter, flags, flags_end, out, platform);
    }
}

fn by_blocks_at_once<I: Item>(items: &[I], key: &CVWords, counter: u64, flags: u8, flags_end: u8, out: &mut [[u8; OUT_LEN]], platform: Platform) {
    const GROUP: usize = 16;
    const BINS: usize = 16;
    const { assert!(BINS * crate::BLOCK_LEN == crate::CHUNK_LEN) };
    const { assert!(BY_BLOCKS_AT_ONCE <= u8::MAX as usize) };
    let n = items.len();
    if n == 0 {
        return;
    }
    // On SME2, a table of messages of one length, whole blocks, at counter 0,
    // with at least the work that pays for the SME2 turn: one call of the message
    // kernel for all of them (a turn's 1 KiB messages finishing together:
    // the NEON lanes took 30-64% longer on an Apple M4 Max, jobs 2016 and
    // 2019). A table of one-block messages never reaches the threshold
    // (BY_BLOCKS_AT_ONCE of 64 bytes is under SME2_SIZED_LEN).
    #[cfg(target_arch = "aarch64")]
    {
        let len = items[0].bytes().len();
        if counter == 0
            && matches!(platform, Platform::SME2)
            && items.len() * len >= crate::SME2_SIZED_LEN
            && len % crate::BLOCK_LEN == 0
            && items.iter().all(|item| item.bytes().len() == len)
        {
            let turn = crate::platform::Sme2Turn::take(platform, true);
            if matches!(turn.platform(), Platform::SME2) {
                let mut lanes: crate::stack_vec::StackVec<*const u8, BY_BLOCKS_AT_ONCE> = items.iter().map(|item| item.bytes().as_ptr()).collect();
                let last = *lanes.last().unwrap();
                while lanes.len() % GROUP != 0 {
                    lanes.push(last);
                }
                crate::counted(crate::Counted::ByBlocksCall);
                // Sound: detection and the turn provide SME2. Every item has
                // equal whole-block length `len`; spare lanes repeat a valid
                // input pointer and write no output.
                unsafe {
                    crate::sme2::hash_messages_raw(&lanes, len / crate::BLOCK_LEN, key, flags, CHUNK_START, flags_end, crate::BLOCK_LEN, out.as_flattened_mut())
                };
                return;
            }
        }
    }
    let whole = |item: &I| item.bytes().len().saturating_sub(1) / crate::BLOCK_LEN;
    let mut order = [0u8; BY_BLOCKS_AT_ONCE];
    if items.is_sorted_by_key(whole) {
        for (slot, i) in order[..n].iter_mut().zip(0u8..) {
            *slot = i;
        }
    } else {
        let mut ends = [0u8; BINS];
        for item in items {
            ends[whole(item)] += 1;
        }
        let mut sum = 0u8;
        for end in &mut ends {
            sum += *end;
            *end = sum;
        }
        let n_u8 = u8::try_from(n).expect("chunk <= BY_BLOCKS_AT_ONCE");
        for i in (0..n_u8).rev() {
            let bin = whole(&items[usize::from(i)]);
            ends[bin] -= 1;
            order[usize::from(ends[bin])] = i;
        }
    }
    let order = &order[..n];
    // With SHA-3 the last block stays in the lanes too; other AArch64
    // CPUs keep the prefix kernels followed by scalar last blocks.
    #[cfg(target_arch = "aarch64")]
    let last_lanes = crate::neon_hybrid::sha3_detected();
    #[cfg(not(target_arch = "aarch64"))]
    let last_lanes = false;
    let mut cvs = [*key; BY_BLOCKS_AT_ONCE];
    // chunk_by always advances and returns nonempty groups, even if a
    // changed predicate groups the wrong items; no mutable loop bound.
    for same_blocks in order.chunk_by(|&a, &b| whole(&items[usize::from(a)]) == whole(&items[usize::from(b)])) {
        let k = whole(&items[usize::from(same_blocks[0])]);
        #[cfg(target_arch = "aarch64")]
        if last_lanes {
            for group in same_blocks.chunks(GROUP) {
                let inputs: crate::stack_vec::StackVec<*const u8, GROUP> = group.iter().map(|&i| items[usize::from(i)].bytes().as_ptr()).collect();
                let mut lengths = [0u32; GROUP];
                let mut digests = [0u8; GROUP * OUT_LEN];
                if I::ZERO_PADDED {
                    let mut lasts = crate::stack_vec::StackVec::<*const u8, GROUP>::new();
                    for (&i, len) in group.iter().zip(&mut lengths) {
                        let item = &items[usize::from(i)];
                        let tail_len = item.bytes().len() - k * crate::BLOCK_LEN;
                        lasts.push(item.last_block_padded().as_ptr());
                        *len = u32::from(u8::try_from(tail_len).expect("tail block <= 64"));
                    }
                    crate::counted(crate::Counted::ByBlocksCall);
                    // Sound: SHA-3 is present; every `Blocks` item holds k whole
                    // blocks followed by an initialized, zero-padded 64-byte final
                    // block (or `&Block::ZERO` for empty items).
                    unsafe {
                        crate::neon_hybrid::hash_last_lanes(
                            &inputs,
                            &lasts,
                            &lengths[..group.len()],
                            k + 1,
                            key,
                            counter,
                            flags,
                            CHUNK_START,
                            flags_end,
                            &mut digests[..group.len() * OUT_LEN],
                        );
                    }
                } else {
                    let mut last_blocks = [[0u8; crate::BLOCK_LEN]; GROUP];
                    for ((&i, block), len) in group.iter().zip(&mut last_blocks).zip(&mut lengths) {
                        let tail = &items[usize::from(i)].bytes()[k * crate::BLOCK_LEN..];
                        block[..tail.len()].copy_from_slice(tail);
                        *len = u32::from(u8::try_from(tail.len()).expect("tail block <= 64"));
                    }
                    let lasts: crate::stack_vec::StackVec<*const u8, GROUP> = last_blocks[..group.len()].iter().map(|b| b.as_ptr()).collect();
                    crate::counted(crate::Counted::ByBlocksCall);
                    // Sound: SHA-3 is present; these items share k whole blocks
                    // before their separately padded last block, 0 to 64 bytes.
                    unsafe {
                        crate::neon_hybrid::hash_last_lanes(
                            &inputs,
                            &lasts,
                            &lengths[..group.len()],
                            k + 1,
                            key,
                            counter,
                            flags,
                            CHUNK_START,
                            flags_end,
                            &mut digests[..group.len() * OUT_LEN],
                        );
                    }
                }
                for (&i, digest) in group.iter().zip(digests.chunks_exact(OUT_LEN)) {
                    out[usize::from(i)].copy_from_slice(digest);
                }
            }
            continue;
        }
        if k > 0 {
            for group in same_blocks.chunks(GROUP) {
                #[cfg_attr(not(target_arch = "x86_64"), allow(unused_mut, unused_variables))]
                let mut inputs: crate::stack_vec::StackVec<*const u8, GROUP> = group.iter().map(|&i| items[usize::from(i)].bytes().as_ptr()).collect();
                #[cfg(target_arch = "x86_64")]
                let padded = crate::ffi_output::pad_by_blocks_inputs(&mut inputs, platform);
                #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(unused_mut, unused_variables))]
                let mut lanes = [0u8; GROUP * OUT_LEN];
                crate::counted(crate::Counted::ByBlocksCall);
                // Sound: each item has at least `k * 64` readable prefix bytes
                // (`k = len.saturating_sub(1) / 64`), and the caller selected
                // this platform's block-group path.
                #[cfg(target_arch = "x86_64")]
                unsafe {
                    crate::pair::hash_many_blocks(platform, &inputs, k, key, counter, false, flags, CHUNK_START, 0, &mut lanes[..padded * OUT_LEN])
                };
                // Sound: each item has at least `k * 64` readable prefix bytes;
                // `inputs` holds `group.len()` readable pointers and `lanes`
                // provides `group.len()` distinct 32-byte output slots.
                #[cfg(target_arch = "aarch64")]
                unsafe {
                    crate::neon_hybrid::hash_messages_raw(
                        inputs.as_ptr(),
                        group.len(),
                        k,
                        key,
                        counter,
                        flags,
                        CHUNK_START,
                        0,
                        crate::BLOCK_LEN,
                        &mut lanes[..group.len() * OUT_LEN],
                    )
                };
                #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
                for &i in group {
                    let mut cv = *key;
                    platform.compress_blocks(&mut cv, &items[usize::from(i)].bytes()[..k * crate::BLOCK_LEN], k, counter, flags, CHUNK_START);
                    cvs[usize::from(i)] = cv;
                }
                // On Tier 2 scalar targets the loop above already stored each CV directly;
                // the lanes buffer is only written by the x86-64/AArch64 kernels.
                #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
                for (n, &i) in group.iter().enumerate() {
                    cvs[usize::from(i)] = crate::platform::words_from_le_bytes_32(lanes[n * OUT_LEN..][..OUT_LEN].try_into().unwrap());
                }
            }
        }
    }
    if last_lanes {
        return;
    }
    #[cfg(target_arch = "x86_64")]
    let serial_start = crate::ffi_output::finish_last_blocks_order(&order, items, &cvs, counter, flags, flags_end, out, platform);
    #[cfg(not(target_arch = "x86_64"))]
    let serial_start = 0usize;
    for &i in &order[serial_start..] {
        let i = usize::from(i);
        let item = &items[i];
        let k = whole(item);
        let mut cv = cvs[i];
        let last = item.bytes().len() - k * crate::BLOCK_LEN;
        let start = if k == 0 { CHUNK_START } else { 0 };
        let last_u8 = u8::try_from(last).expect("last block <= 64");
        if I::ZERO_PADDED {
            platform.compress_in_place(&mut cv, item.last_block_padded(), last_u8, counter, flags | start | flags_end);
        } else {
            let mut block = [0u8; crate::BLOCK_LEN];
            block[..last].copy_from_slice(&item.bytes()[k * crate::BLOCK_LEN..]);
            platform.compress_in_place(&mut cv, &block, last_u8, counter, flags | start | flags_end);
        }
        out[i] = crate::hasher::le_bytes(&cv);
    }
}

/// An item of a collection, as `hash_each_on` reads it: its bytes, plus
/// optional compile-time zero-padded final-block access (`Blocks`).
pub(crate) trait Item: Copy {
    const ZERO_PADDED: bool = false;
    fn bytes(&self) -> &[u8];
    fn last_block_padded(&self) -> &[u8; crate::BLOCK_LEN] {
        unreachable!("last_block_padded requires ZERO_PADDED")
    }
    fn chunk_tail(&self, chunk_index: usize) -> Self;
}

impl Item for &[u8] {
    #[inline(always)]
    fn bytes(&self) -> &[u8] {
        self
    }

    #[inline(always)]
    fn chunk_tail(&self, chunk_index: usize) -> Self {
        &self[chunk_index.saturating_mul(CHUNK_LEN)..]
    }
}

impl Item for Blocks<'_> {
    const ZERO_PADDED: bool = true;

    #[inline(always)]
    fn bytes(&self) -> &[u8] {
        self.as_bytes()
    }

    #[inline(always)]
    fn last_block_padded(&self) -> &[u8; crate::BLOCK_LEN] {
        Blocks::last_block_padded(self)
    }

    #[inline(always)]
    fn chunk_tail(&self, chunk_index: usize) -> Self {
        Blocks::chunk_tail(self, chunk_index)
    }
}

/// [`hash_each`] in the mode of `key` and `flags`, the lanes on
/// `platform`, each message that fills the lanes alone (or is a chunk or
/// less) through `alone`.
pub(crate) fn hash_each_on<I: Item>(key: &CVWords, flags: u8, items: &[I], out: &mut [[u8; OUT_LEN]], platform: Platform, alone: impl Fn(I) -> Hash) {
    if items.is_empty() {
        return;
    }
    if items.len() == 1 {
        out[0] = *alone(items[0]).as_bytes();
        return;
    }
    let key = *key;
    // Items of up to a chunk, two or more, by their blocks (hash_by_blocks).
    #[cfg(target_arch = "x86_64")]
    let platform_takes = crate::pair::takes_platform(platform);
    // Every supported AArch64 platform has NEON; the kernel family
    // selects SHA-3 or plain instructions itself.
    #[cfg(target_arch = "aarch64")]
    let platform_takes = true;
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    let platform_takes = false;
    let by_blocks = platform_takes && items.iter().filter(|i| i.bytes().len() <= CHUNK_LEN).take(2).count() == 2;
    if by_blocks {
        // BY_BLOCKS_AT_ONCE of them at a time, their indices on the stack:
        // a collection of small items allocates nothing and returns before
        // scanning items again.
        let mut small_done = 0usize;
        let mut small = (0..items.len()).filter(|&i| items[i].bytes().len() <= CHUNK_LEN).peekable();
        while small.peek().is_some() {
            let part: crate::stack_vec::StackVec<usize, BY_BLOCKS_AT_ONCE> = small.by_ref().take(BY_BLOCKS_AT_ONCE).collect();
            small_done += part.len();
            let batch: crate::stack_vec::StackVec<I, BY_BLOCKS_AT_ONCE> = part.iter().map(|&i| items[i]).collect();
            let mut digests = [[0u8; OUT_LEN]; BY_BLOCKS_AT_ONCE];
            hash_by_blocks(&batch, &key, flags, &mut digests[..part.len()], platform);
            for (&i, digest) in part.iter().zip(&digests) {
                out[i] = *digest;
            }
        }
        if small_done == items.len() {
            return;
        }
    }
    // The messages of 2 to ALONE_CHUNKS - 1 chunks share the lanes in bounded
    // stack-allocated waves (WAVE_MESSAGES / WAVE_CVS: ~14.3 KiB on stack,
    // zero heap allocation, covering an entire 128 KiB pooled cut range in one
    // wave).
    hash_each_middle(&key, flags, items, out, platform, by_blocks, platform_takes, &alone);
}

/// Stack wave capacity for [`hash_each_middle`]: one cut range of a pooled
/// collection is cut at `lanes::MAX_PIECE_LEN` (128 KiB) of items, so in the
/// worst ratio it takes up to 127 two-chunk items of 1,025 bytes (254 CVs)
/// plus one 15-chunk overshooting item (128 messages, 269 CVs). Sizing each
/// stack wave to 144 messages and 384 CVs (~14.3 KiB on the stack) keeps every
/// pooled cut range single-wave and every `hash_each` call 100% allocation-free.
const WAVE_MESSAGES: usize = 144;
const WAVE_CVS: usize = 384;

/// Shared-lane rounds for a nonempty collection (handles single/large items
/// through `alone` and `2..ALONE_CHUNKS`-chunk items in bounded zero-alloc
/// stack waves).
fn hash_each_middle<I: Item>(
    key: &CVWords,
    flags: u8,
    items: &[I],
    out: &mut [[u8; OUT_LEN]],
    platform: Platform,
    by_blocks: bool,
    platform_takes: bool,
    alone: &impl Fn(I) -> Hash,
) {
    #[cfg(target_arch = "aarch64")]
    let last_lanes = crate::neon_hybrid::sha3_detected();
    #[cfg(not(target_arch = "aarch64"))]
    let last_lanes = false;
    let min_k = usize::from(!last_lanes);

    let mut messages = crate::stack_vec::StackVec::<(usize, usize), WAVE_MESSAGES>::new();
    let mut cvs = [[0u8; OUT_LEN]; WAVE_CVS];
    let mut slots = 0usize;
    let mut most_full = 0usize;
    let mut max_chunks = 0usize;
    let mut partial_any = [false; ALONE_CHUNKS];
    let mut partial_seen = [0u16; ALONE_CHUNKS];
    let mut partial_shared = [false; ALONE_CHUNKS];

    for (i, &raw_item) in items.iter().enumerate() {
        let item = raw_item.bytes();
        let chunks = item.len().div_ceil(CHUNK_LEN);
        if chunks <= 1 && by_blocks {
            continue;
        }
        if chunks <= 1 || chunks >= ALONE_CHUNKS {
            out[i] = *alone(raw_item).as_bytes();
        } else {
            if messages.is_full() || slots + chunks > WAVE_CVS {
                // `chunks < ALONE_CHUNKS` (<= 15) while `WAVE_CVS = 384` and `WAVE_MESSAGES = 144`,
                // so a capacity-triggered flush always holds at least 2 messages.
                hash_each_middle_wave(
                    &messages,
                    &mut cvs[..slots],
                    most_full,
                    max_chunks,
                    &partial_any,
                    &partial_shared,
                    key,
                    flags,
                    items,
                    out,
                    platform,
                    platform_takes,
                );
                messages.clear();
                slots = 0;
                most_full = 0;
                max_chunks = 0;
                partial_any = [false; ALONE_CHUNKS];
                partial_seen = [0u16; ALONE_CHUNKS];
                partial_shared = [false; ALONE_CHUNKS];
            }
            let full = item.len() / CHUNK_LEN;
            most_full = most_full.max(full);
            max_chunks = max_chunks.max(chunks);
            if full != chunks {
                partial_any[full] = true;
                let tail = &item[full * CHUNK_LEN..];
                let k = (tail.len() - 1) / crate::BLOCK_LEN;
                if k >= min_k {
                    let bit = 1u16 << k;
                    if (partial_seen[full] & bit) != 0 {
                        partial_shared[full] = true;
                    }
                    partial_seen[full] |= bit;
                }
            }
            messages.push((i, slots));
            slots += chunks;
        }
    }
    if messages.len() == 1 {
        let (idx, _) = messages[0];
        out[idx] = *alone(items[idx]).as_bytes();
    } else if !messages.is_empty() {
        hash_each_middle_wave(
            &messages,
            &mut cvs[..slots],
            most_full,
            max_chunks,
            &partial_any,
            &partial_shared,
            key,
            flags,
            items,
            out,
            platform,
            platform_takes,
        );
    }
}

/// Process one bounded wave of two or more `2..ALONE_CHUNKS`-chunk messages in
/// place inside caller-provided stack `cvs`.
fn hash_each_middle_wave<I: Item>(
    messages: &[(usize, usize)],
    cvs: &mut [CVBytes],
    most_full: usize,
    max_chunks: usize,
    partial_any: &[bool; ALONE_CHUNKS],
    partial_shared: &[bool; ALONE_CHUNKS],
    key: &CVWords,
    flags: u8,
    items: &[I],
    out: &mut [[u8; OUT_LEN]],
    platform: Platform,
    platform_takes: bool,
) {
    assert!(messages.len() >= 2, "singleton middle waves route through `alone`");
    // Partial last chunks (1,025..=15,360 B middle messages) run before taking
    // an SME2 turn (NEON `hash_last_lanes` and x86 `hash_many_blocks` do not
    // use SME2, and each partial chunk writes only `cvs[at + c]`, disjoint from
    // full chunks `cvs[at..at + c]`). Batch through `hash_chunks_by_blocks`
    // only when at least two tails at counter `c` share a SIMD-eligible
    // prefix-block length, avoiding sort/scatter overhead on incompatible pairs.
    for c in 1..ALONE_CHUNKS {
        if !partial_any[c] {
            continue;
        }
        if platform_takes && partial_shared[c] {
            let mut slices = crate::stack_vec::StackVec::<I, BY_BLOCKS_AT_ONCE>::new();
            let mut owners = crate::stack_vec::StackVec::<usize, BY_BLOCKS_AT_ONCE>::new();
            let mut flush_partial = |slices: &mut crate::stack_vec::StackVec<I, BY_BLOCKS_AT_ONCE>,
                                     owners: &mut crate::stack_vec::StackVec<usize, BY_BLOCKS_AT_ONCE>| {
                let mut digests = [[0u8; OUT_LEN]; BY_BLOCKS_AT_ONCE];
                hash_chunks_by_blocks(slices, key, c as u64, flags, CHUNK_END, &mut digests[..slices.len()], platform);
                for (&slot, digest) in owners.iter().zip(&digests) {
                    cvs[slot] = *digest;
                }
                slices.clear();
                owners.clear();
            };
            for &(i, at) in messages.iter() {
                let item = items[i];
                let len = item.bytes().len();
                let full = len / CHUNK_LEN;
                if full == c && len > c * CHUNK_LEN {
                    slices.push(item.chunk_tail(c));
                    owners.push(at + c);
                    if slices.is_full() {
                        flush_partial(&mut slices, &mut owners);
                    }
                }
            }
            if !slices.is_empty() {
                flush_partial(&mut slices, &mut owners);
            }
        } else {
            for &(i, at) in messages.iter() {
                let item = items[i].bytes();
                let full = item.len() / CHUNK_LEN;
                if full == c && item.len() > c * CHUNK_LEN {
                    cvs[at + c] = ChunkState::new(key, c as u64, flags, platform).update(&item[c * CHUNK_LEN..]).output().chaining_value();
                }
            }
        }
    }
    // Acquire one best-effort SME2 turn across the shared full-chunk rounds and
    // batched Merkle parent/root rounds whenever either the chunk/root rounds
    // (`messages.len() >= 16`) or the first non-root parent round
    // (`first_parent_pairs >= 16`) can reach an SME2 group of 16 lanes.
    #[cfg(target_arch = "aarch64")]
    let turn = crate::sme2::turn_for_each_middle(platform, items, messages);
    #[cfg(target_arch = "aarch64")]
    let round_platform = turn.platform();
    #[cfg(not(target_arch = "aarch64"))]
    let round_platform = platform;
    for k in 0..most_full {
        crate::counted(crate::Counted::EachRound);
        // A round's lanes go to the kernels LANES_AT_ONCE at a time,
        // their chunks and places on the stack.
        let mut refs = crate::stack_vec::StackVec::<&[u8; CHUNK_LEN], LANES_AT_ONCE>::new();
        let mut owners = crate::stack_vec::StackVec::<usize, LANES_AT_ONCE>::new();
        let mut flush = |refs: &mut crate::stack_vec::StackVec<&[u8; CHUNK_LEN], LANES_AT_ONCE>,
                         owners: &mut crate::stack_vec::StackVec<usize, LANES_AT_ONCE>| {
            let mut lane_out = [0u8; LANES_AT_ONCE * OUT_LEN];
            let lanes = &mut lane_out[..refs.len() * OUT_LEN];
            round_platform.hash_many(refs, key, k as u64, IncrementCounter::No, flags, CHUNK_START, CHUNK_END, lanes);
            for (j, &slot) in owners.iter().enumerate() {
                cvs[slot].copy_from_slice(&lanes[j * OUT_LEN..(j + 1) * OUT_LEN]);
            }
            refs.clear();
            owners.clear();
        };
        for &(i, at) in messages.iter() {
            if let Some(chunk) = items[i].bytes().get(k * CHUNK_LEN..(k + 1) * CHUNK_LEN) {
                refs.push(chunk.try_into().unwrap());
                owners.push(at + k);
                if refs.is_full() {
                    flush(&mut refs, &mut owners);
                }
            }
        }
        if !refs.is_empty() {
            flush(&mut refs, &mut owners);
        }
    }
    // Reduce every message's chunk CVs bottom-up in place with no pair
    // assembly/copy in `each.rs`: left-to-right adjacent pairing never
    // crosses BLAKE3's power-of-two left-subtree boundary, and each pair
    // sits contiguously as a 64-byte parent block in `cvs`. For
    // `max_chunks` in 2..=15, `parent_rounds` (0..=3) leaves every message
    // with its 2 root-input CVs at `cvs[at..at + 2]`. After `round`
    // reductions of `chunks` CVs, the live count is `((chunks - 1) >> round) + 1`.
    let parent_flags = flags | crate::PARENT;
    let parent_rounds = usize::BITS - (max_chunks - 1).leading_zeros() - 1;
    for round in 0..parent_rounds {
        let mut jobs = crate::stack_vec::StackVec::<(usize, usize), LANES_AT_ONCE>::new();
        let mut flushed = false;
        let mut flush_parents = |jobs: &mut crate::stack_vec::StackVec<(usize, usize), LANES_AT_ONCE>, cvs: &mut [CVBytes]| {
            flushed = true;
            let mut lane_out = [0u8; LANES_AT_ONCE * OUT_LEN];
            {
                let mut refs = crate::stack_vec::StackVec::<&[u8; crate::BLOCK_LEN], LANES_AT_ONCE>::new();
                for &(src, _) in jobs.iter() {
                    refs.push(cvs[src..src + 2].as_flattened().try_into().unwrap());
                }
                round_platform.hash_many(&refs, key, 0, IncrementCounter::No, parent_flags, 0, 0, &mut lane_out[..refs.len() * OUT_LEN]);
            }
            for (j, &(_, dst)) in jobs.iter().enumerate() {
                cvs[dst].copy_from_slice(&lane_out[j * OUT_LEN..(j + 1) * OUT_LEN]);
            }
            jobs.clear();
        };
        for &(i, at) in messages.iter() {
            let chunks = items[i].bytes().len().div_ceil(CHUNK_LEN);
            let n = ((chunks - 1) >> round) + 1;
            if n <= 2 {
                continue;
            }
            for j in 0..(n / 2) {
                jobs.push((at + 2 * j, at + j));
                if jobs.is_full() {
                    flush_parents(&mut jobs, cvs);
                }
            }
        }
        if !jobs.is_empty() {
            flush_parents(&mut jobs, cvs);
        }
        assert!(flushed, "each scheduled parent round reduces at least one pair");
        for &(i, at) in messages.iter() {
            let chunks = items[i].bytes().len().div_ceil(CHUNK_LEN);
            let n = ((chunks - 1) >> round) + 1;
            if n <= 2 {
                continue;
            }
            if (n & 1) == 1 {
                let pairs = n / 2;
                cvs[at + pairs] = cvs[at + 2 * pairs];
            }
        }
    }
    let root_flags = flags | crate::PARENT | crate::ROOT;
    for chunk in messages.chunks(LANES_AT_ONCE) {
        let mut refs = crate::stack_vec::StackVec::<&[u8; crate::BLOCK_LEN], LANES_AT_ONCE>::new();
        for &(_, at) in chunk {
            refs.push(cvs[at..at + 2].as_flattened().try_into().unwrap());
        }
        let mut lane_out = [0u8; LANES_AT_ONCE * OUT_LEN];
        round_platform.hash_many(&refs, key, 0, IncrementCounter::No, root_flags, 0, 0, &mut lane_out[..refs.len() * OUT_LEN]);
        for (j, &(i, _)) in chunk.iter().enumerate() {
            out[i].copy_from_slice(&lane_out[j * OUT_LEN..(j + 1) * OUT_LEN]);
        }
    }
    #[cfg(target_arch = "aarch64")]
    drop(turn);
}

/// The lanes of one call to the kernels within a round of [`hash_each_on`].
pub(crate) const LANES_AT_ONCE: usize = TABLE;

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    #[should_panic(expected = "only plain hashers share a cohort")]
    fn a_shared_cohort_refuses_a_keyed_stage() {
        crate::initialize();
        let key = [7; crate::KEY_LEN];
        let mut hashers = [Hasher::new(Mode::Plain), Hasher::new(Mode::Keyed(&key))];
        for h in &mut hashers {
            h.stage(&[0; crate::STAGE_LEN]);
        }
        hash_cohort::<2>(&mut hashers, &[0, 1]);
    }

    /// Plain hashers always carry IV by `Domain` construction, and keyed or
    /// derive-key hashers beside them in the same turn never leak their keys
    /// into the plain cohort.
    #[test]
    fn a_plain_cohort_keeps_iv_beside_keyed_hashers() {
        crate::initialize();
        let mut input = vec![0u8; 4 * crate::STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let key = [0x5a; 32];
        let mut hashers = [
            Hasher::new(Mode::Plain),
            Hasher::new(Mode::Keyed(&key)),
            Hasher::new(Mode::Plain),
            Hasher::new(Mode::DeriveKey(&crate::ContextKey::new("cohort separation"))),
        ];
        assert_eq!(hashers[0].domain().key(), crate::IV);
        assert_eq!(hashers[2].domain().key(), crate::IV);
        for piece in input.chunks(4096) {
            update_each(&mut hashers, &[(0, piece), (1, piece), (2, piece), (3, piece)]);
        }
        let mut golden = crate::test::Golden::new("each_plain_cohort_separation");
        golden.add(hashers[0].clone().finalize().as_bytes());
        golden.add(hashers[1].clone().finalize().as_bytes());
        golden.add(hashers[2].clone().finalize().as_bytes());
        golden.add(hashers[3].clone().finalize().as_bytes());
        // Exercise `hash_cohort` directly on a shared plain cohort as well
        // (independent lanes handle mixed x86 AVX2/AVX-512 turns above).
        let mut plain_cohort = [Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        for h in &mut plain_cohort {
            h.stage(&input[..crate::STAGE_LEN]);
        }
        hash_cohort::<2>(&mut plain_cohort, &[0, 1]);
        for h in &plain_cohort {
            golden.add(h.clone().finalize().as_bytes());
        }
        golden.check(0xd4aa429e75234968);
    }

    /// Multi-wave collections exceeding `WAVE_MESSAGES` and `WAVE_CVS` hash
    /// every item cleanly on bounded stack storage with zero heap allocation.
    #[test]
    fn hash_each_multi_wave_matches_single_message_hashes() {
        crate::initialize();
        let mut input = vec![0u8; 4 * CHUNK_LEN];
        crate::test::paint_test_input(&mut input);
        let lens: Vec<usize> = (0..WAVE_MESSAGES + 37).map(|i| [2 * CHUNK_LEN, 2 * CHUNK_LEN + 17, 3 * CHUNK_LEN + 5][i % 3]).collect();
        let items: Vec<&[u8]> = lens.iter().map(|&n| &input[..n]).collect();
        let mut out = vec![[0u8; OUT_LEN]; items.len()];
        hash_each_on(crate::IV, 0, &items, &mut out, Platform::detect(), |item| crate::hash_serial(item, crate::IV, 0));
        for (item, got) in items.iter().zip(&out) {
            assert_eq!(got, crate::convenience::hash(item).as_bytes(), "len {}", item.len());
        }
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn finalize_each_groups_only_full_output_lanes() {
        crate::initialize();
        let mut g_sel = crate::test::Golden::new("each_output_selector");
        let width = crate::ffi_output::lanes(Platform::detect());
        for n in [0, 1, 2, 3, 4, 7, 8, 9, 15, 16, 17, 31, 32, 33] {
            let mut hashers: Vec<_> = (0..n)
                .map(|_| {
                    let mut h = Hasher::new(Mode::Plain);
                    h.update(b"output selector");
                    h
                })
                .collect();
            let mut out = vec![[0u8; OUT_LEN]; n];
            crate::COUNTED.with(|c| c[crate::Counted::OutputGroupTurn as usize].set(0));
            let mut refs: Vec<&mut Hasher> = hashers.iter_mut().collect();
            finalize_each(&mut refs, &mut out);
            let turns = crate::COUNTED.with(|c| c[crate::Counted::OutputGroupTurn as usize].get());
            let expected_turns = u64::from(width != 0 && n >= 4);
            assert_eq!(turns, expected_turns, "output group dispatch n={n}");
            for digest in &out {
                g_sel.add(digest);
            }
            assert!(hashers.iter().all(|h| h.count() == 0));
        }
        g_sel.check(0x1ca1e127d4483065);
        // Pin prefix_padded_count boundaries and observe real (blocks, padded)
        // calls at pair::hash_many_blocks plus exact output16/output8 call counts
        // across every platform (including count=2, 2+ groups, and AVX2 13..=15 -> 16).
        for (n, w, want) in [
            (2, 0, 2),
            (5, 0, 5),
            (4, 8, 4),
            (5, 8, 8),
            (7, 8, 8),
            (8, 8, 8),
            (12, 8, 12),
            (13, 8, 16),
            (15, 8, 16),
            (16, 8, 16),
            (4, 16, 4),
            (5, 16, 8),
            (8, 16, 8),
            (9, 16, 16),
            (15, 16, 16),
            (16, 16, 16),
        ] {
            assert_eq!(crate::ffi_output::prefix_padded_count(n, w), want, "prefix_padded_count({n}, {w})");
        }
        let lens = [0usize, 1, 24, 48, 63, 64, 65, 96, 128, 192, 255, 384, 512, 768, 1000, 1024];
        for plat in crate::test::every_platform() {
            let pw = crate::ffi_output::lanes(plat);
            let mut g_plat = crate::test::Golden::new("each_hash_by_blocks_x86");
            // Verify actual prefix padding passed to pair::hash_many_blocks.
            for n in [2usize, 4, 5, 7, 8, 9, 12, 13, 15, 16] {
                let bufs: Vec<Vec<u8>> = (0..n).map(|i| vec![(i as u8).wrapping_mul(17); 256]).collect();
                let slices: Vec<&[u8]> = bufs.iter().map(Vec::as_slice).collect();
                let mut out = vec![[0u8; OUT_LEN]; n];
                crate::pair::BLOCKS_CALLS.with(|c| c.borrow_mut().clear());
                hash_by_blocks(&slices, crate::IV, 0, &mut out, plat);
                let calls = crate::pair::BLOCKS_CALLS.with(|c| c.borrow().clone());
                assert_eq!(calls, vec![(3, crate::ffi_output::prefix_padded_count(n, pw))], "prefix padding {plat:?} n={n}");
                for got in &out {
                    g_plat.add(got);
                }
            }
            for count in [2usize, 3, 4, 7, 8, 9, 12, 13, 15, 16, 19, 24, 33] {
                let bufs: Vec<Vec<u8>> = (0..count)
                    .map(|i| {
                        let len = lens[i % lens.len()];
                        (0..len).map(|j| ((i * 37 + j * 13 + len) & 0xff) as u8).collect()
                    })
                    .collect();
                let slices: Vec<&[u8]> = bufs.iter().map(Vec::as_slice).collect();
                let mut out = vec![[0u8; OUT_LEN]; count];
                crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow_mut().clear());
                hash_by_blocks(&slices, crate::IV, 0, &mut out, plat);
                let calls = crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow().clone());
                let mut want_calls = Vec::new();
                if pw > 0 {
                    let mut rem = count;
                    while rem >= 4 {
                        let c = rem.min(pw);
                        want_calls.push(if c <= 8 { 8 } else { 16 });
                        rem -= c;
                    }
                }
                assert_eq!(calls, want_calls, "hash_by_blocks output calls {plat:?} count={count}");
                for got in &out {
                    g_plat.add(got);
                }
            }
            g_plat.check(0x82904133d7ad8a18);
            // Non-zero counter (partial last chunks from hash_each_middle) must
            // NOT enter counter-zero output16/output8 kernels.
            let bufs: Vec<Vec<u8>> = (0..8).map(|i| vec![i as u8; 200]).collect();
            let slices: Vec<&[u8]> = bufs.iter().map(Vec::as_slice).collect();
            let mut out = [[0u8; OUT_LEN]; 8];
            crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow_mut().clear());
            by_blocks_at_once(&slices, crate::IV, 3, 0, CHUNK_END, &mut out, plat);
            assert!(crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow().is_empty()), "counter != 0 skips output16/output8");
        }

        // Exercise finalize_output_slots directly across every supported platform
        // (including SSE4.1 -> width 0 and AVX2 -> width 8 on AVX-512 hosts).
        for p in crate::test::every_platform() {
            let w = crate::ffi_output::lanes(p);
            let mut g_slots = crate::test::Golden::new("each_finalize_output_slots");
            for n in [2usize, 3, 4, 7, 8, 9, 15, 16, 19, 20, 24, 25, 32] {
                let mut hashers: Vec<_> = (0..n)
                    .map(|i| {
                        let mut h = Hasher::new(if i % 3 == 1 { Mode::Keyed(&[0x55; 32]) } else { Mode::Plain });
                        h.update(&vec![i as u8; 32 + (i % 32)]);
                        h
                    })
                    .collect();
                let slots: Vec<u8> = (0..n).map(|i| i as u8).collect();
                let mut out = vec![[0u8; OUT_LEN]; n];
                crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow_mut().clear());
                let mut refs: Vec<&mut Hasher> = hashers.iter_mut().collect();
                let done = crate::ffi_output::finalize_output_slots(&refs, &slots, &mut out, p);
                for &k in &slots[done..] {
                    let ku = usize::from(k);
                    out[ku] = *refs[ku].take_root_hash().as_bytes();
                }
                let calls = crate::ffi_output::OUTPUT_CALLS.with(|c| c.borrow().clone());
                let mut want = Vec::new();
                let mut want_done = 0usize;
                if w > 0 {
                    let mut rem = n;
                    if w == 16 {
                        while rem >= 16 {
                            want.push(16);
                            rem -= 16;
                            want_done += 16;
                        }
                        if rem >= 9 {
                            want.push(16);
                            want_done += rem;
                            rem = 0;
                        }
                    }
                    while rem >= 8 {
                        want.push(8);
                        rem -= 8;
                        want_done += 8;
                    }
                    if rem >= 4 {
                        want.push(8);
                        want_done += rem;
                    }
                }
                assert_eq!((done, calls), (want_done, want), "finalize_output_slots w={w} n={n}");
                for got in &out {
                    g_slots.add(got);
                }
            }
            g_slots.check(0xeba032fc0ad5e86c);
        }
    }

    /// A mid-batch panic inside `update_each` after earlier pieces have mutated
    /// a hasher (such as a second piece overflowing `2^64 - 1` bytes) aborts
    /// immediately via `fail_stop` even under `catch_unwind`.
    #[test]
    fn update_each_mid_batch_overflow_aborts_fail_stop() {
        const CHILD_ENV: &str = "BLAKE3_UPDATE_EACH_OVERFLOW_ABORT";
        if std::env::var_os(CHILD_ENV).is_some() {
            crate::initialize();
            let mut hashers = [Hasher::new(Mode::Plain)];
            hashers[0].set_chunk_counter_for_test((1u64 << 54) - 1);
            let _ = std::panic::catch_unwind(core::panic::AssertUnwindSafe(|| {
                update_each(&mut hashers, &[(0, &[0u8; CHUNK_LEN - 2]), (0, &[0u8; 2])]);
            }));
            std::process::exit(0);
        }

        let exe = std::env::current_exe().expect("test executable path");
        let output = std::process::Command::new(&exe)
            .arg("--exact")
            .arg("each::test::update_each_mid_batch_overflow_aborts_fail_stop")
            .arg("--nocapture")
            .env(CHILD_ENV, "1")
            .output()
            .expect("spawn crash-only child");
        assert!(!output.status.success(), "child exited cleanly instead of aborting via fail_stop");
        #[cfg(unix)]
        {
            use std::os::unix::process::ExitStatusExt;
            assert_eq!(output.status.signal(), Some(libc::SIGABRT), "expected SIGABRT from fail_stop, got {:?}", output.status);
        }
        #[cfg(not(unix))]
        assert_ne!(output.status.code(), Some(0), "catch_unwind must not survive fail_stop");
    }

    /// Every finalized hasher is reset cleanly and can be reused across rounds.
    #[test]
    fn finalize_each_resets_every_hasher_for_reuse() {
        crate::initialize();
        for n in [1, 2, 3, 15, 16, 17, 33] {
            for len in [0, 1, 64, 1024, 1025, 5000, 40_000] {
                let mut hashers: Vec<_> = (0..n).map(|k| Hasher::new(if k % 3 == 2 { Mode::Keyed(&[7; 32]) } else { Mode::Plain })).collect();
                let mut out = vec![[0u8; OUT_LEN]; n];
                for round in 0..2 {
                    let message = vec![round as u8; len];
                    let pieces: Vec<(usize, &[u8])> = (0..n).map(|i| (i, &message[..])).collect();
                    update_each(&mut hashers, &pieces);
                    let mut refs: Vec<&mut Hasher> = hashers.iter_mut().rev().collect();
                    finalize_each(&mut refs, &mut out);
                    assert!(hashers.iter().all(|h| h.count() == 0), "n={n} len={len}");
                    assert_eq!(out[n - 1], *crate::convenience::hash(&message).as_bytes(), "n={n} len={len}");
                }
            }
        }
    }

    #[test]
    #[should_panic(expected = "one digest per message named")]
    fn finalize_each_refuses_mismatched_output_len() {
        crate::initialize();
        let mut hashers = [Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        let [h0, h1] = &mut hashers;
        finalize_each(&mut [h0, h1], &mut [[0; OUT_LEN]; 1]);
    }

    /// A turn with an out-of-range index panics before mutating any hasher or
    /// splitting any piece into held/waiting suffixes (matching `finalize_each`'s
    /// preflight contract): every hasher stays unmutated and holds no full stage.
    #[test]
    fn a_turn_that_unwinds_leaves_no_stage_held() {
        crate::initialize();
        let bytes: Vec<u8> = (0..2 * crate::STAGE_LEN).map(|i| (i % 251) as u8).collect();
        let half = crate::STAGE_LEN / 2;
        let then = |hashers: &mut [Hasher; 2], after: &str| {
            assert!(hashers[0].held_group().is_none(), "{after}: hasher 0 is left holding a full stage");
            assert_eq!(hashers[0].count(), 0, "{after}: preflight must reject out-of-range index before mutating hashers");
            hashers[0].update(b"y");
            hashers[1].reset();
            update_each(hashers, &[(0, b"z"), (1, b"abc")]);
            assert_eq!(hashers[0].finalize(), crate::convenience::hash(b"yz"), "{after}");
            assert_eq!(hashers[1].finalize(), crate::convenience::hash(b"abc"), "{after}");
        };

        // An index that names no hasher, after a piece that would otherwise fill
        // hasher 0's stage and leave a trailing byte waiting behind it.
        let mut hashers = [Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        let turn = [(0, &bytes[..half]), (0, &bytes[half..2 * half + 1]), (7, &bytes[..1])];
        let call = std::panic::catch_unwind(core::panic::AssertUnwindSafe(|| update_each(&mut hashers, &turn)));
        assert!(call.is_err(), "an index that names no hasher was accepted");
        then(&mut hashers, "an index out of range");
    }

    // Expected routes are independent of the implementation's predicate:
    // all supported ARM platforms, AVX2 and AVX-512, but not SSE4.1.
    fn block_groups_expected(platform: Platform) -> bool {
        #[cfg(target_arch = "x86_64")]
        return !matches!(platform, Platform::SSE41);
        #[cfg(not(target_arch = "x86_64"))]
        {
            let _ = platform;
            // RISC-V Tier 2: small items hash serially (platform_takes is false).
            #[cfg(not(target_arch = "riscv64"))]
            {
                true
            }
            #[cfg(target_arch = "riscv64")]
            {
                false
            }
        }
    }

    /// A collection of small items of mixed lengths (empty to a chunk, more
    /// than BY_BLOCKS_AT_ONCE of them, a long one among them): those of up
    /// to a chunk by their blocks where the platform takes them (a
    /// hash_many call counted), every digest hash()'s, held to a golden
    /// fold.
    #[test]
    fn test_hash_each_small_items_by_blocks() {
        crate::initialize();
        let mut golden = crate::test::Golden::new("hash_each_small_items");
        let mut x = 0x9e37_79b9u64;
        for count in [2usize, 7, 63, 64, 65, 200] {
            let mut lens: Vec<usize> = (0..count)
                .map(|_| {
                    x ^= x << 13;
                    x ^= x >> 7;
                    x ^= x << 17;
                    (x % (CHUNK_LEN as u64 + 1)) as usize
                })
                .collect();
            lens[count / 2] = 5 * CHUNK_LEN + 77;
            let data: Vec<Vec<u8>> = lens.iter().enumerate().map(|(m, &n)| (0..n).map(|i| ((m * 37 + i) % 249) as u8).collect()).collect();
            let items: Vec<&[u8]> = data.iter().map(|d| &d[..]).collect();
            let mut out = vec![[0u8; OUT_LEN]; count];
            for platform in crate::test::every_platform() {
                crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].set(0));
                hash_each_on(crate::IV, 0, &items, &mut out, platform, |item| crate::hash_serial(item, crate::IV, 0));
                let calls = crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get());
                // A call where two or more items are of up to a chunk and one of
                // them has a whole block before its last.
                let small: Vec<usize> = lens.iter().copied().filter(|&n| n <= CHUNK_LEN).collect();
                #[cfg(target_arch = "aarch64")]
                let last_lanes = crate::neon_hybrid::sha3_detected();
                #[cfg(not(target_arch = "aarch64"))]
                let last_lanes = false;
                let calls_expected: u64 = if block_groups_expected(platform) && small.len() >= 2 {
                    small
                        .chunks(BY_BLOCKS_AT_ONCE)
                        .map(|part| {
                            let mut buckets = [0u64; 16];
                            for &len in part {
                                buckets[len.saturating_sub(1) / crate::BLOCK_LEN] += 1;
                            }
                            buckets.into_iter().enumerate().filter(|&(k, _)| last_lanes || k > 0).map(|(_, n)| n.div_ceil(16)).sum::<u64>()
                        })
                        .sum()
                } else {
                    0
                };
                assert_eq!(calls, calls_expected, "{count} items on {platform:?}: exact block-group calls");
                let expected: Vec<[u8; OUT_LEN]> = items.iter().map(|i| *crate::convenience::hash(i).as_bytes()).collect();
                assert_eq!(out, expected, "{count} items");
            }
            golden.add(out.as_flattened());
        }
        golden.check(0x8fa73f9dac40c559);
    }

    /// hash_each_on sends a message to `alone` exactly when it has
    /// ALONE_CHUNKS or more, or one chunk or fewer where the platform takes
    /// no items by their blocks (elsewhere two or more such go
    /// by their blocks), and gives the others' lanes as many rounds as the
    /// longest of them has whole chunks. Every other choice gives the same
    /// digests, so only the counts tell (BLAKE3 #219).
    #[test]
    fn test_hash_each_on_counts_its_alone_messages_and_rounds() {
        crate::initialize();
        let input = vec![5u8; (ALONE_CHUNKS + 1) * CHUNK_LEN];
        let lens = [
            0,
            1,
            CHUNK_LEN,
            CHUNK_LEN + 1,
            2 * CHUNK_LEN,
            (ALONE_CHUNKS - 1) * CHUNK_LEN,
            (ALONE_CHUNKS - 1) * CHUNK_LEN + 1,
            ALONE_CHUNKS * CHUNK_LEN,
            ALONE_CHUNKS * CHUNK_LEN + 1,
        ];
        let items: Vec<&[u8]> = lens.iter().map(|&n| &input[..n]).collect();
        let alone = core::cell::RefCell::new(Vec::new());
        let mut out = vec![[0u8; OUT_LEN]; items.len()];
        crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].set(0));
        hash_each_on(crate::IV, 0, &items, &mut out, Platform::detect(), |item| {
            alone.borrow_mut().push(item.len());
            crate::hash_serial(item, crate::IV, 0)
        });
        let rounds = crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].get());
        let long = [(ALONE_CHUNKS - 1) * CHUNK_LEN + 1, ALONE_CHUNKS * CHUNK_LEN, ALONE_CHUNKS * CHUNK_LEN + 1];
        let expected: Vec<usize> = if block_groups_expected(Platform::detect()) { long.to_vec() } else { [0, 1, CHUNK_LEN].into_iter().chain(long).collect() };
        assert_eq!(alone.into_inner(), expected);
        // The shared: 1, 2 and ALONE_CHUNKS - 1 whole chunks.
        assert_eq!(rounds, (ALONE_CHUNKS - 1) as u64);
        for (item, out) in items.iter().zip(&out) {
            assert_eq!(out, crate::convenience::hash(item).as_bytes(), "{} bytes", item.len());
        }
    }

    /// A round with more lanes than one call to the kernels takes
    /// (LANES_AT_ONCE) goes in several calls, and every chunk value lands
    /// in its message's place: 2 * LANES_AT_ONCE + 10 messages of 2 to
    /// ALONE_CHUNKS - 1 chunks, short and long ones between them, hashed
    /// twice over (the thread's storage, used again), match the one-message
    /// hash, in as many rounds as the longest has whole chunks.
    #[test]
    fn test_hash_each_on_takes_a_round_of_many_lanes_in_several_calls() {
        crate::initialize();
        let mut input = vec![0u8; (ALONE_CHUNKS + 1) * CHUNK_LEN];
        crate::test::paint_test_input(&mut input);
        let shared_lens = [2 * CHUNK_LEN, 3 * CHUNK_LEN + 5, CHUNK_LEN + 1, 7 * CHUNK_LEN, (ALONE_CHUNKS - 1) * CHUNK_LEN - 3];
        let mut lens = Vec::new();
        for j in 0..2 * LANES_AT_ONCE + 10 {
            lens.push(shared_lens[j % shared_lens.len()]);
            if j % 7 == 0 {
                lens.extend([33, ALONE_CHUNKS * CHUNK_LEN + 9]);
            }
        }
        let items: Vec<&[u8]> = lens.iter().map(|&n| &input[..n]).collect();
        for pass in 0..2 {
            let mut out = vec![[0xAAu8; OUT_LEN]; items.len()];
            crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].set(0));
            hash_each_on(crate::IV, 0, &items, &mut out, Platform::detect(), |item| crate::hash_serial(item, crate::IV, 0));
            let rounds = crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].get());
            assert!(rounds >= (ALONE_CHUNKS - 2) as u64, "at least one wave of fourteen whole chunks (pass {pass}), got {rounds}");
            for (item, out) in items.iter().zip(&out) {
                assert_eq!(out, crate::convenience::hash(item).as_bytes(), "{} bytes (pass {pass})", item.len());
            }
        }
    }

    /// Turns in which several hashers hold a group each, under two keys
    /// whose flags agree, beyond their first group and at it (nonzero
    /// counters, and zero), on each platform: each held group's bytes
    /// land in its own hasher.
    #[test]
    fn test_update_each_holds_groups_together() {
        crate::initialize();
        for platform in crate::test::every_platform() {
            holds_groups_together(platform);
        }
    }

    fn holds_groups_together(platform: crate::platform::Platform) {
        let mut input = vec![0u8; 3 * crate::STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let keys = [[1u8; 32], [2u8; 32]];
        let on = |mut h: Hasher| {
            h.set_platform_for_test(platform);
            h
        };
        let mut hashers: Vec<Hasher> = (0..6).map(|i| on(Hasher::new(crate::Mode::Keyed(&keys[i % 2])))).collect();
        // Each hasher a group in, its message at a different offset into the
        // input; then one turn of two pieces each, which stage its second
        // group from its start and fill it (held), and 7 bytes more.
        let start = |i: usize| i * 1000;
        let group = crate::STAGE_LEN;
        for (i, h) in hashers.iter_mut().enumerate() {
            h.update(&input[start(i)..start(i) + group]);
        }
        let turn: Vec<(usize, &[u8])> = (0..6)
            .flat_map(|i| [(i, &input[start(i) + group..start(i) + group + 100]), (i, &input[start(i) + group + 100..start(i) + 2 * group + 7])])
            .collect();
        crate::throughput::update_each(&mut hashers, &turn);
        for (i, h) in hashers.iter().enumerate() {
            let message = &input[start(i)..start(i) + 2 * crate::STAGE_LEN + 7];
            assert_eq!(h.clone().finalize(), crate::convenience::hash_with(crate::Mode::Keyed(&keys[i % 2]), message), "hasher {i}, {platform:?}");
        }
        // And each hasher's first group (chunk counter zero, which hands
        // its core the group's two halves), six at once: a first piece
        // longer than a chunk, so it is staged from offset zero.
        let mut fresh: Vec<Hasher> = (0..6).map(|i| on(Hasher::new(crate::Mode::Keyed(&keys[i % 2])))).collect();
        let turn: Vec<(usize, &[u8])> =
            (0..6).flat_map(|i| [(i, &input[start(i)..start(i) + 1100]), (i, &input[start(i) + 1100..start(i) + group + 7])]).collect();
        crate::throughput::update_each(&mut fresh, &turn);
        for (i, h) in fresh.iter().enumerate() {
            assert_eq!(
                h.clone().finalize(),
                crate::convenience::hash_with(crate::Mode::Keyed(&keys[i % 2]), &input[start(i)..start(i) + group + 7]),
                "fresh hasher {i}, {platform:?}"
            );
        }
    }

    /// A turn of many hashers keeps a fresh plain hasher's first chunk in its
    /// stage everywhere (for `finalize_each` SIMD batching), while a keyed
    /// hasher's first chunk goes to the core on x86-64 (for `output16`) and
    /// stays staged on AArch64; a single `update` stages everywhere.
    #[test]
    fn a_turn_stages_a_first_chunk_on_aarch64_and_an_update_everywhere() {
        crate::initialize();
        let bytes = [7u8; 300];
        let key = [0x42u8; 32];
        let mut hashers = vec![Hasher::new(Mode::Plain), Hasher::new(Mode::Plain), Hasher::new(Mode::Keyed(&key))];
        update_each(&mut hashers, &[(0, &bytes[..100]), (0, &bytes[100..]), (2, &bytes[..100]), (2, &bytes[100..])]);
        hashers[1].update(&bytes);
        assert_eq!((hashers[0].staged_len(), hashers[0].count() - hashers[0].staged_len() as u64), (300, 0), "a plain turn's first chunk stays staged");
        assert_eq!((hashers[1].staged_len(), hashers[1].count() - hashers[1].staged_len() as u64), (300, 0), "an update's first chunk waits in the stage");
        let keyed_in_turn = if cfg!(any(target_arch = "aarch64", target_arch = "riscv64")) { (300, 0) } else { (0, 300) };
        assert_eq!((hashers[2].staged_len(), hashers[2].count() - hashers[2].staged_len() as u64), keyed_in_turn, "a keyed turn's first chunk");
        let mut golden = crate::test::Golden::new("each_turn_stages_first_chunk");
        golden.add(hashers[0].finalize().as_bytes());
        golden.add(hashers[1].finalize().as_bytes());
        golden.add(hashers[2].finalize().as_bytes());
        golden.check(0x5b7cc99e362e0e55);
    }

    /// x86-64 `finalize_each` exact dispatch boundaries for staged plain full
    /// chunks (`== 1024 B` -> `hash_many_rounded` when `>= 2`), staged plain
    /// multi-block short messages (`65..=1023 B` -> `hash_by_blocks` on AVX2/AVX-512
    /// when `>= 4` or `>= 2` with length `> 128 B`), `<= 64 B` remaining in `rest`,
    /// and 128-index window boundaries.
    #[cfg(target_arch = "x86_64")]
    #[test]
    fn x86_finalize_each_batches_staged_plain_chunks_and_short_blocks() {
        crate::initialize();
        let golden = core::cell::RefCell::new(crate::test::Golden::new("each_x86_finalize_batches"));
        let run_case = |lens: &[usize]| -> (u64, u64, bool) {
            let data: Vec<Vec<u8>> = lens.iter().enumerate().map(|(i, &n)| (0..n).map(|j| ((i * 41 + j * 13) & 0xff) as u8).collect()).collect();
            let mut hashers: Vec<_> = (0..lens.len()).map(|_| Hasher::new(Mode::Plain)).collect();
            for offset in (0..1024).step_by(256) {
                let pieces: Vec<_> =
                    data.iter().enumerate().filter(|(_, d)| offset < d.len()).map(|(i, d)| (i, &d[offset..(offset + 256).min(d.len())])).collect();
                if !pieces.is_empty() {
                    update_each(&mut hashers, &pieces);
                }
            }
            let mut out = vec![[0u8; OUT_LEN]; lens.len()];
            crate::COUNTED.with(|c| {
                c[crate::Counted::HashManyCall as usize].set(0);
                c[crate::Counted::ByBlocksCall as usize].set(0);
            });
            crate::ROUNDED_WIDTH.with(|w| w.set(0));
            finalize_each(&mut hashers, &mut out);
            for got in &out {
                golden.borrow_mut().add(got);
            }
            assert!(hashers.iter().all(|h| h.count() == 0));
            let rounded = crate::ROUNDED_WIDTH.with(|w| w.get()) != 0;
            (
                crate::COUNTED.with(|c| c[crate::Counted::HashManyCall as usize].get()),
                crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get()),
                rounded,
            )
        };
        let block_lanes = matches!(Platform::detect(), Platform::AVX2 | Platform::AVX512);
        assert_eq!(run_case(&[1024]), (0, 0, false), "1 full chunk takes scalar root");
        assert_eq!(run_case(&[1024, 1024]), (1, 0, false), "2 full chunks call hash_many_rounded without padding");
        assert_eq!(run_case(&[1024; 3]), (1, 0, true), "3 full chunks round up via hash_many_rounded");
        assert_eq!(run_case(&[1024; 35]), (2, 0, true), "35 full chunks split into 32 + 3");
        assert_eq!(run_case(&[512]), (0, 0, false), "1 short plain message skips hash_by_blocks");
        assert_eq!(run_case(&[64, 128]), (0, 0, false), "64 B stays in rest so single 128 B skips hash_by_blocks");
        assert_eq!(run_case(&[64, 64, 64, 65]), (0, 0, false), "64 B stays in rest so lone 65 B skips hash_by_blocks");
        assert_eq!(run_case(&[65, 65]), (0, 0, false), "pair of 1-prefix-block 65 B messages stays scalar");
        assert_eq!(run_case(&[128, 128]), (0, 0, false), "pair of 128 B messages stays scalar");
        assert_eq!(run_case(&[65; 4]), (0, u64::from(block_lanes), false), "4 x 65 B batches via hash_by_blocks");
        assert_eq!(run_case(&[129, 129]), (0, u64::from(block_lanes), false), "pair of 129 B (2 prefix blocks) batches");
        assert_eq!(run_case(&[512, 512]), (0, u64::from(block_lanes), false), "pair of 512 B batches via hash_by_blocks");
        assert_eq!(run_case(&[1023, 1023]), (0, u64::from(block_lanes), false), "high endpoint 1023 B batches via hash_by_blocks");
        assert_eq!(run_case(&[65, 129, 512, 1023]), (0, if block_lanes { 4 } else { 0 }, false), "4 distinct prefix buckets batch each bucket");
        assert_eq!(run_case(&[512; 65]), (0, if block_lanes { 5 } else { 0 }, false), "65 short plain messages split across BY_BLOCKS_AT_ONCE");
        // Straddling the 128-index window: 128 full chunks (4 x 32) + 3 rounded full chunks in window 2.
        assert_eq!(run_case(&[1024; 131]), (5, 0, true), "131 full chunks cross the 128-index window and round window 2");
        // Straddling with a singleton in window 2 (128 full + 1 full): window 2 finishes scalar.
        assert_eq!(run_case(&[1024; 129]), (4, 0, false), "129 full chunks finish the 129th scalar in window 2");
        golden.into_inner().check(0x80f5b6fabc795ad7);
    }

    /// Messages fed by turns and finished together match the official
    /// implementation at every length around a block, a chunk and a
    /// group, in every mode, in pieces short and long, and their hashers
    /// are reset: a second finish gives the empty message's hash.
    #[test]
    fn messages_fed_by_turns_finish_together_and_reset() {
        crate::initialize();
        let key = [37; 32];
        let mut golden = crate::test::Golden::new("each_messages_fed_by_turns");
        for n in [2, 16, 17, 64, 128, 130] {
            for len in [0, 1, 63, 64, 65, 255, 1023, 1024, 1025, 2048, 16385] {
                for width in [17, 256] {
                    for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("grouped first chunk"))] {
                        let data: Vec<Vec<u8>> = (0..n).map(|i| (0..len).map(|j| (i * 37 + j * 13) as u8).collect()).collect();
                        let mut hashers: Vec<_> = (0..n).map(|_| Hasher::new(mode)).collect();
                        for start in (0..len).step_by(width) {
                            let pieces: Vec<_> = data.iter().enumerate().map(|(i, d)| (i, &d[start..(start + width).min(len)])).collect();
                            update_each(&mut hashers, &pieces);
                        }
                        assert!(hashers.iter().all(|h| h.count() == len as u64));
                        let mut out = vec![[0; 32]; n];
                        let mut refs: Vec<&mut Hasher> = hashers.iter_mut().rev().collect();
                        finalize_each(&mut refs, &mut out);
                        for got in &out {
                            golden.add(got);
                        }
                        assert!(hashers.iter().all(|h| h.count() == 0));
                        let mut refs: Vec<&mut Hasher> = hashers.iter_mut().rev().collect();
                        finalize_each(&mut refs, &mut out);
                        for got in &out {
                            golden.add(got);
                        }
                    }
                }
            }
        }
        golden.check(0x77c689eed78ecd09);
    }

    /// AArch64: of the hashers one finish names, the plain messages of up
    /// to a chunk still whole in their stages go by their blocks together,
    /// whatever stands between them: a keyed message, a longer one, one
    /// that a single `update` sent to the core. Each of those finishes
    /// alone, every digest lands in its own place, and every hasher is
    /// reset. One such message alone takes no block-group call.
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn a_finish_takes_the_staged_first_chunks_from_among_the_others() {
        crate::initialize();
        let key = [91u8; 32];
        // The first and third messages (plain, in every count below) hold
        // whole blocks before their last, so they take a group call on a
        // CPU without SHA-3 too, whose shortest messages take none.
        let lens = [511usize, 1, 1024, 64, 65, 0, 63];
        let mut golden = crate::test::Golden::new("each_aarch64_staged_first_chunks");
        for n in [3usize, 17, 128, 200] {
            let data: Vec<Vec<u8>> =
                (0..n).map(|i| (0..if i % 5 == 3 { 3000 } else { lens[i % lens.len()] }).map(|j| (i * 37 + j * 13) as u8).collect()).collect();
            let mode = |i: usize| if i % 5 == 1 { Mode::Keyed(&key) } else { Mode::Plain };
            let mut hashers: Vec<_> = (0..n).map(|i| Hasher::new(mode(i))).collect();
            for (i, d) in data.iter().enumerate() {
                if i % 5 == 4 {
                    hashers[i].update(d);
                }
            }
            for from in (0..3000).step_by(17) {
                let pieces: Vec<_> =
                    data.iter().enumerate().filter(|(i, _)| i % 5 != 4).map(|(i, d)| (i, &d[from.min(d.len())..(from + 17).min(d.len())])).collect();
                update_each(&mut hashers, &pieces);
            }
            let mut out = vec![[0; 32]; n];
            crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].set(0));
            let mut refs: Vec<&mut Hasher> = hashers.iter_mut().rev().collect();
            finalize_each(&mut refs, &mut out);
            for got in &out {
                golden.add(got);
            }
            assert!(crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get()) > 0, "the staged first chunks went by their blocks");
            assert!(hashers.iter().all(|h| h.count() == 0));
        }
        // One staged first chunk beside a long message: nothing to group.
        let mut hashers = vec![Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        let long = [5u8; 3000];
        update_each(&mut hashers, &[(0, &long[..700]), (1, &long)]);
        let mut out = [[0; 32]; 2];
        crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].set(0));
        let mut refs: Vec<&mut Hasher> = hashers.iter_mut().collect();
        finalize_each(&mut refs, &mut out);
        golden.add(&out[0]);
        golden.add(&out[1]);
        golden.check(0xbd8bbe1dc633eb61);
        assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get()), 0, "one message of up to a chunk finishes alone");
    }

    /// On SME2, a table of messages of one length, whole blocks, with
    /// SME2_SIZED_LEN of work or more, takes the message kernel in one
    /// call; a shorter table, or one with a message of another length,
    /// keeps the NEON lanes. The digests match the official implementation
    /// in every mode.
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn a_sized_table_of_whole_block_messages_takes_the_sme2_message_kernel() {
        crate::initialize();
        if !crate::platform::sme2_detected() {
            return;
        }
        crate::initialize();
        let secret = [0x9du8; crate::KEY_LEN];
        let entry = crate::sme2::ffi::blake3_servil_sme2_hash16_messages_512 as *const () as usize;
        let ran = || crate::RAN_ENTRIES.with(|r| r.borrow().contains(&entry));
        let mut golden = crate::test::Golden::new("each_sme2_whole_block_table");
        for mode in [Mode::Plain, Mode::Keyed(&secret), Mode::DeriveKey(&crate::ContextKey::new("a table of whole blocks"))] {
            let mut room = core::mem::MaybeUninit::uninit();
            let (key, flags) = mode.key(&mut room);
            for len in (64usize..=1024).step_by(64) {
                for count in [1usize, 15, 16, 17, 31, 32, 63, 64, 127, 128] {
                    let data: Vec<Vec<u8>> = (0..count).map(|i| (0..len).map(|j| (i * 37 + j * 11) as u8).collect()).collect();
                    let items: Vec<&[u8]> = data.iter().map(|d| &d[..]).collect();
                    let mut out = vec![[0u8; OUT_LEN]; count];
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    hash_by_blocks(&items, key, flags, &mut out, Platform::SME2);
                    golden.add(out.as_flattened());
                    assert_eq!(ran(), count * len >= crate::SME2_SIZED_LEN, "the message kernel at {count} x {len}");
                }
            }
            let mut data: Vec<Vec<u8>> = (0..128).map(|i| (0..1024).map(|j| (i * 37 + j * 11) as u8).collect()).collect();
            data[1].pop();
            let items: Vec<&[u8]> = data.iter().map(|d| &d[..]).collect();
            let mut out = vec![[0u8; OUT_LEN]; 128];
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_by_blocks(&items, key, flags, &mut out, Platform::SME2);
            golden.add(out.as_flattened());
            assert!(!ran(), "the message kernel takes messages of one length");
        }
        golden.check(0xfbd8f00f8af4a8cc);
    }

    /// A piece that outlasts its hasher's stage waits for the turn's flush
    /// instead of forcing one: 256 plain hashers, each holding part of a
    /// chunk, each given a 16 KiB piece in caller order (the benchmark's
    /// interleaved cell), fill 256 stages that hash in two full passes of
    /// the table, with the rest of each piece gathered after. A flush at
    /// each outlasting piece would take a pass per hasher. The digests
    /// agree with the official implementation.
    #[test]
    fn outlasting_pieces_wait_for_a_full_table() {
        crate::initialize();
        const N: usize = 256;
        let mut input = vec![0u8; 1448 + crate::STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let mut hashers: Vec<Hasher> = (0..N).map(|_| Hasher::new(Mode::Plain)).collect();
        let first: Vec<(usize, &[u8])> = (0..N).map(|i| (i, &input[..1448])).collect();
        update_each(&mut hashers, &first);
        let second: Vec<(usize, &[u8])> = (0..N).map(|i| (i, &input[1448..])).collect();
        crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].set(0));
        update_each(&mut hashers, &second);
        let passes = crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].get());
        assert_eq!(passes, (N / TABLE) as u64, "every stage hashed in full passes of the table");
        let mut golden = crate::test::Golden::new("each_outlasting_pieces");
        for h in &hashers {
            golden.add(h.clone().finalize().as_bytes());
        }
        let mut pair = vec![Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        let (a, b) = input.split_at(crate::STAGE_LEN + 100);
        update_each(&mut pair, &[(0, a), (1, &input[..7]), (0, b), (1, &input[7..])]);
        golden.add(pair[0].clone().finalize().as_bytes());
        golden.add(pair[1].clone().finalize().as_bytes());
        golden.check(0xf8d007bd739b51bd);
    }

    /// Public mode and independent-parent availability choose the held
    /// passes; equal and distinct secret keys always take the same work.
    fn independent_lanes(platform: Platform) -> usize {
        #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
        {
            crate::ffi_output::lanes(platform)
        }
        #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
        {
            let _ = platform;
            0
        }
    }

    #[test]
    fn held_groups_pass_by_mode_not_key() {
        crate::initialize();
        let mut input = vec![0u8; crate::STAGE_LEN];
        crate::test::paint_test_input(&mut input);
        let (a, b, c) = ([1u8; 32], [2u8; 32], [3u8; 32]);
        let golden = core::cell::RefCell::new(crate::test::Golden::new("each_held_groups_pass_by_mode"));
        let passes = |modes: &[Mode]| {
            let mut hashers: Vec<Hasher> = modes.iter().map(|&m| Hasher::new(m)).collect();
            let pieces: Vec<(usize, &[u8])> = input.chunks(4096).flat_map(|piece| (0..modes.len()).map(move |i| (i, piece))).collect();
            crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].set(0));
            update_each(&mut hashers, &pieces);
            let passes = crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].get());
            for h in &hashers {
                golden.borrow_mut().add(h.clone().finalize().as_bytes());
            }
            passes
        };
        let independent = independent_lanes(Platform::detect()) != 0;
        assert_eq!(passes(&[Mode::Plain; 3]), 1, "plain hashers hash together");
        assert_eq!(passes(&[Mode::Plain, Mode::Keyed(&a), Mode::Plain]), if independent { 1 } else { 2 }, "public mixed-mode route");
        let same = passes(&[Mode::Keyed(&a); 3]);
        assert_eq!(same, passes(&[Mode::Keyed(&a), Mode::Keyed(&b), Mode::Keyed(&c)]), "equal keys take the passes distinct keys take");
        assert_eq!(same, if independent { 1 } else { 3 });
        // Two held hashers stay below the lanes' count: each keyed one alone.
        assert_eq!(passes(&[Mode::Keyed(&a), Mode::Keyed(&b)]), 2, "a pair of keyed hashers, on either route");
        assert_eq!(passes(&[Mode::Keyed(&a); 2]), 2, "equal keys take the same two passes");
        let derived = passes(&[Mode::DeriveKey(&crate::ContextKey::new("shared context")); 3]);
        assert_eq!(
            derived,
            passes(&[
                Mode::DeriveKey(&crate::ContextKey::new("context a")),
                Mode::DeriveKey(&crate::ContextKey::new("context b")),
                Mode::DeriveKey(&crate::ContextKey::new("context c"))
            ])
        );
        assert_eq!(derived, if independent { 1 } else { 3 }, "derived-key equality stays private");
        // Public routing and the ready-table bound fix the pass count.
        let bounded = 600usize.div_ceil(TABLE) as u64;
        assert_eq!(passes(&[Mode::Keyed(&a); 600]), if independent { bounded } else { 600 }, "600 keyed hashers, bounded public route");
        assert_eq!(passes(&[Mode::Plain; 600]), bounded, "600 plain hashers, bounded passes");
        golden.into_inner().check(0xc827447095c45353);
    }

    /// Parent rows cross messages and the ready-table boundary. Distinct
    /// input bytes make a pointer borrowed from the wrong message visible.
    #[test]
    fn held_workspace_preserves_distinct_message_rows() {
        crate::initialize();
        let mut golden = crate::test::Golden::new("each_held_workspace_rows");
        for n in [2usize, 15, 16, 17, 31, 32, 33, 127, 128, 129, 257] {
            let count = n.min(TABLE);
            let mut workspace = HeldWorkspace::<TABLE>::new();
            let (level, next) = workspace.buffers(count);
            assert_eq!((level.len(), next.len()), (16 * count, 8 * count), "workspace CV capacities");
            let inputs: Vec<Vec<u8>> =
                (0..n).map(|i| (0..2 * crate::STAGE_LEN + i % 71).map(|j| ((i * 37 + j * 17 + (j >> 8)) % 251) as u8).collect()).collect();
            let keys: Vec<[u8; 32]> = (0..n).map(|i| core::array::from_fn(|j| (i * 37 + j * 11) as u8)).collect();
            let dk = crate::ContextKey::new("distinct held rows");
            for flavor in 0..4 {
                let mode = |i: usize| match flavor {
                    0 => Mode::Plain,
                    1 => Mode::Keyed(&keys[0]),
                    2 => Mode::Keyed(&keys[i]),
                    _ => match i % 3 {
                        0 => Mode::Plain,
                        1 => Mode::Keyed(&keys[i]),
                        _ => Mode::DeriveKey(&dk),
                    },
                };
                let mut hashers: Vec<_> = (0..n).map(|i| Hasher::new(mode(i))).collect();
                let mut pieces = Vec::with_capacity(n);
                for start in (0..2 * crate::STAGE_LEN).step_by(4096) {
                    pieces.clear();
                    pieces.extend(inputs.iter().enumerate().map(|(i, b)| (i, &b[start..start + 4096])));
                    update_each(&mut hashers, &pieces);
                    assert!(hashers.iter().all(|h| h.held_group().is_none()), "each turn completes its held stages");
                }
                for (h, input) in hashers.iter_mut().zip(&inputs) {
                    h.update(&input[2 * crate::STAGE_LEN..]);
                    golden.add(h.clone().finalize().as_bytes());
                }
            }
        }
        golden.check(0x44d4f36b106d65bb);
    }

    /// With public shape fixed, changing key equality or the number of
    /// matching leading words changes neither cohorts nor kernel entries.
    /// This checks dispatch, not instruction-level constant-time execution.
    #[test]
    fn held_dispatch_ignores_key_equality_and_prefixes() {
        crate::initialize();
        let input = vec![42u8; 2 * crate::STAGE_LEN];
        for platform in crate::test::every_platform() {
            let mut g_disp = crate::test::Golden::new("each_held_dispatch_prefixes");
            for n in [3usize, 8, 16, 17, 33] {
                for mixed in [false, true] {
                    let mut reference = None;
                    // Eight words means identical keys. Otherwise exactly
                    // `prefix` leading words match between every pair.
                    for prefix in (0..=8).rev() {
                        let keys: Vec<[u8; 32]> = (0..n)
                            .map(|i| {
                                let mut key = [0x6du8; 32];
                                if prefix < 8 {
                                    key[4 * prefix..4 * prefix + 4].copy_from_slice(&(i as u32 + 1).to_le_bytes());
                                }
                                key
                            })
                            .collect();
                        let dk = crate::ContextKey::new("held key-prefix regression");
                        let mode = |i: usize| {
                            if !mixed || i % 3 == 1 {
                                Mode::Keyed(&keys[i])
                            } else if i % 3 == 0 {
                                Mode::Plain
                            } else {
                                Mode::DeriveKey(&dk)
                            }
                        };
                        let mut hashers: Vec<_> = (0..n)
                            .map(|i| {
                                let mut h = Hasher::new(mode(i));
                                h.set_platform_for_test(platform);
                                h
                            })
                            .collect();
                        HELD_GROUPS.with(|g| g.borrow_mut().clear());
                        crate::RAN_ENTRIES.with(|e| e.borrow_mut().clear());
                        crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].set(0));
                        for piece in input.chunks(4096) {
                            let pieces: Vec<_> = (0..n).map(|i| (i, piece)).collect();
                            update_each(&mut hashers, &pieces);
                        }
                        // Capture before finalization and the official oracle.
                        let groups = HELD_GROUPS.with(|g| g.borrow().clone());
                        let entries = crate::RAN_ENTRIES.with(|e| e.borrow().clone());
                        let passes = crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].get());
                        assert_eq!(groups.iter().map(Vec::len).sum::<usize>(), 2 * n, "both held stages observed");
                        let work = (groups, entries, passes);
                        if let Some(expected) = &reference {
                            assert_eq!(
                                &work, expected,
                                "dispatch work independent of key equality and prefix: {platform:?} n={n} mixed={mixed} prefix={prefix}"
                            );
                        } else {
                            reference = Some(work);
                        }
                        for h in &hashers {
                            g_disp.add(h.clone().finalize().as_bytes());
                        }
                    }
                }
            }
            g_disp.check(0x58a9a250ca46665b);
        }
    }

    /// Keyed and mixed-mode turns use independent parent lanes; plain
    /// turns share the fixed IV. Key values never select a different route.
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[test]
    fn test_held_key_groups_take_one_partition_pass() {
        crate::initialize();
        let entry = |width: usize| if width == 8 { crate::ffi_output::entry8() } else { crate::ffi_output::entry() };
        for platform in crate::test::every_platform() {
            let width = crate::ffi_output::lanes(platform);
            if width == 0 {
                continue;
            }
            let mut g_part = crate::test::Golden::new("each_held_key_groups_partition");
            for n in [2usize, 7, 8, 9, 15, 16, 17, 31, 32, 33] {
                for flavor in 0..4 {
                    let keys: Vec<[u8; 32]> = (0..n).map(|i| core::array::from_fn(|j| (i * 37 + j * 11) as u8)).collect();
                    let dk = crate::ContextKey::new("held parent lanes");
                    let modes: Vec<Mode<'_>> = (0..n)
                        .map(|i| match flavor {
                            0 => Mode::Plain,
                            1 => Mode::Keyed(&keys[0]),
                            2 => Mode::Keyed(&keys[i]),
                            _ => match i % 3 {
                                0 => Mode::Plain,
                                1 => Mode::Keyed(&keys[i]),
                                _ => Mode::DeriveKey(&dk),
                            },
                        })
                        .collect();
                    let offsets: Vec<_> = (0..n).map(|i| (i % 3) * crate::STAGE_LEN).collect();
                    let data: Vec<Vec<u8>> =
                        (0..n).map(|i| (0..offsets[i] + crate::STAGE_LEN + 97).map(|j| ((i * 37 + j * 17) % 251) as u8).collect()).collect();
                    let mut hashers: Vec<_> = (0..n)
                        .map(|i| {
                            let mut h = Hasher::new(modes[i]);
                            h.set_platform_for_test(platform);
                            h.update(&data[i][..offsets[i]]);
                            h
                        })
                        .collect();
                    crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].set(0));
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    for start in (0..crate::STAGE_LEN).step_by(4096) {
                        let pieces: Vec<_> = (0..n).map(|i| (i, &data[i][offsets[i] + start..offsets[i] + start + 4096])).collect();
                        update_each(&mut hashers, &pieces);
                    }
                    let parent_entries = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                    for i in 0..n {
                        let end = offsets[i] + crate::STAGE_LEN;
                        assert_eq!(hashers[i].staged_len(), 0);
                        assert_eq!(hashers[i].count(), end as u64);
                        g_part.add(hashers[i].clone().finalize().as_bytes());
                        hashers[i].update(&data[i][end..]);
                        g_part.add(hashers[i].clone().finalize().as_bytes());
                        let mut reader = hashers[i].clone().finalize_xof();
                        reader.set_position(13);
                        let mut out = [0u8; 129];
                        reader.fill(&mut out);
                        g_part.add(out.as_slice());
                    }
                    let partitions = crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].get());
                    // Below INDEPENDENT_MIN a keyed hasher hashes alone, and the plain ones together.
                    let lanes = flavor != 0 && n >= INDEPENDENT_MIN;
                    assert_eq!(partitions, if flavor != 0 && !lanes { n as u64 } else { 1 }, "held partitions: {platform:?} n={n} flavor={flavor}");
                    #[cfg(target_arch = "x86_64")]
                    {
                        assert_eq!(parent_entries.contains(&(entry(width) as usize)), lanes, "independent parent entry: {platform:?} n={n}");
                        if lanes && platform == crate::platform::Platform::AVX512 && crate::platform::avx2_detected() {
                            let eight_needed = (1..=4).any(|shift| ((n * (crate::STAGE_LEN / crate::CHUNK_LEN)) >> shift) % 16 >= 8);
                            assert_eq!(
                                parent_entries.contains(&(entry(8) as usize)),
                                eight_needed,
                                "eight-wide parent remainder: {platform:?} n={n} flavor={flavor}"
                            );
                        }
                    }
                    #[cfg(target_arch = "aarch64")]
                    {
                        if matches!(platform, crate::platform::Platform::SME2) {
                            assert_eq!(
                                parent_entries.contains(&(crate::ffi_output::entry_chunks_keyed() as usize)),
                                lanes,
                                "SME2 chunks_keyed entry: n={n} flavor={flavor}"
                            );
                        }
                        assert_eq!(parent_entries.contains(&(entry(8) as usize)), lanes, "NEON output8 parent entry: {platform:?} n={n} flavor={flavor}");
                    }
                }
            }
            g_part.check(0xa611fdba035797e5);
        }
    }

    /// Large same-key and distinct-key turns take the same passes. A
    /// platform without independent parent lanes uses public-mode cohorts.
    #[test]
    fn held_passes_do_not_depend_on_keys() {
        crate::initialize();
        let input = vec![42u8; crate::STAGE_LEN];
        let keys: Vec<[u8; 32]> = (0..600u64)
            .map(|i| {
                let mut key = [7u8; 32];
                key[..8].copy_from_slice(&i.to_le_bytes());
                key
            })
            .collect();
        for platform in crate::test::every_platform() {
            let independent = independent_lanes(platform) != 0;
            let mut g_pass = crate::test::Golden::new("each_held_passes_key_indep");
            for n in [3, 600] {
                for flavor in 0..3 {
                    let mode = |i| match flavor {
                        0 => Mode::Plain,
                        1 => Mode::Keyed(&keys[0]),
                        _ => Mode::Keyed(&keys[i]),
                    };
                    let mut hashers: Vec<_> = (0..n)
                        .map(|i| {
                            let mut h = Hasher::new(mode(i));
                            h.set_platform_for_test(platform);
                            h
                        })
                        .collect();
                    crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].set(0));
                    for piece in input.chunks(4096) {
                        let pieces: Vec<_> = (0..n).map(|i| (i, piece)).collect();
                        update_each(&mut hashers, &pieces);
                    }
                    let passes = crate::COUNTED.with(|c| c[crate::Counted::HeldPass as usize].get());
                    assert_eq!(
                        passes,
                        if independent || flavor == 0 { n.div_ceil(TABLE) as u64 } else { n as u64 },
                        "key-independent passes: {platform:?} n={n} flavor={flavor}"
                    );
                    for h in &hashers {
                        g_pass.add(h.clone().finalize().as_bytes());
                    }
                }
            }
            g_pass.check(0xe315d9bfa4d24a98);
        }
    }

    #[test]
    fn test_update_each() {
        crate::initialize();
        let mut input = vec![0u8; 1 << 20];
        crate::test::paint_test_input(&mut input);
        let lens = [0, 1, 63, 64, 1023, 1024, 1025, 2048, 4470, 8191, 16384, 16385, 65536, 100_000, 300_000];
        let piece_lens = [1, 1448, 4096, 1448, 16384, 31, 65536];
        let key = [5u8; 32];
        // Every third hasher keyed: a turn's held groups in two kinds.
        let mut hashers: Vec<Hasher> =
            (0..lens.len()).map(|i| if i % 3 == 1 { Hasher::new(crate::Mode::Keyed(&key)) } else { Hasher::new(crate::Mode::Plain) }).collect();
        let mut done = vec![0usize; lens.len()];
        let mut k = 0;
        while done.iter().zip(&lens).any(|(d, l)| d < l) {
            let mut pieces: Vec<(usize, &[u8])> = Vec::new();
            for _ in 0..23 {
                let i = k % lens.len();
                let n = piece_lens[k % piece_lens.len()].min(lens[i] - done[i]);
                pieces.push((i, &input[done[i]..done[i] + n]));
                done[i] += n;
                k += 1;
            }
            crate::throughput::update_each(&mut hashers, &pieces);
        }
        let which: Vec<usize> = (0..lens.len()).rev().collect();
        let mut out = vec![[0u8; OUT_LEN]; lens.len()];
        let mut refs: Vec<&mut Hasher> = hashers.iter_mut().rev().collect();
        crate::throughput::finalize_each(&mut refs, &mut out);
        for (k, &i) in which.iter().enumerate() {
            let want = if i % 3 == 1 {
                crate::convenience::hash_with(crate::Mode::Keyed(&key), &input[..lens[i]])
            } else {
                crate::convenience::hash(&input[..lens[i]])
            };
            assert_eq!(&out[k], want.as_bytes(), "len {}", lens[i]);
        }
    }

    /// Every length around chunk and lane boundaries, in every mode, mixed in
    /// one call, against `hash_with` on each.
    /// Keep: it detects, by hanging, mutants the clock then stops
    /// (tools/mutants/timeouts-x86_64.txt).
    #[test]
    fn test_hash_each_matches_hash_with() {
        crate::initialize();
        let mut input = vec![0u8; 40 * CHUNK_LEN];
        crate::test::paint_test_input(&mut input);
        let mut lens = vec![
            0,
            1,
            63,
            64,
            65,
            1023,
            1024,
            1025,
            2047,
            2048,
            2049,
            3000,
            4096,
            5000,
            15 * CHUNK_LEN,
            15 * CHUNK_LEN + 1,
            16 * CHUNK_LEN - 1,
            16 * CHUNK_LEN,
            16 * CHUNK_LEN + 1,
            40 * CHUNK_LEN,
        ];
        for n in 2..16 {
            lens.push(n * CHUNK_LEN);
            lens.push(n * CHUNK_LEN - 7);
        }
        let items: Vec<&[u8]> = lens.iter().enumerate().map(|(j, &l)| &input[j % 3..j % 3 + l.min(input.len() - 2)]).collect();
        let key = [9u8; 32];
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("hash_each test"))] {
            let mut out = vec![[0u8; OUT_LEN]; items.len()];
            crate::throughput::hash_each(mode, &crate::test::items(&crate::test::messages(&items), &items), &mut out);
            for (item, digest) in items.iter().zip(&out) {
                assert_eq!(digest, crate::convenience::hash_with(mode, item).as_bytes(), "length {}", item.len());
            }
            let mut out_slices = vec![[0u8; OUT_LEN]; items.len()];
            crate::throughput::hash_each_slices(mode, &items, &mut out_slices);
            assert_eq!(out_slices, out);
        }
    }

    #[test]
    #[should_panic(expected = "one digest per item")]
    fn hash_each_slices_refuses_mismatched_output_len() {
        crate::initialize();
        crate::throughput::hash_each_slices(Mode::Plain, &[b"a".as_slice(), b"bc".as_slice()], &mut [[0u8; OUT_LEN]]);
    }

    /// `hash_held` picks the smallest `hash_cohort_on::<N>` workspace tier (1
    /// for a singleton, 16-stage L1D-hot tiles for 2..=128) for plain cohorts
    /// across every `std` platform.
    #[test]
    fn hash_held_selects_smallest_cohort_tier() {
        crate::initialize();
        let data = std::vec![0x42u8; crate::STAGE_LEN + 17];
        let expected = crate::test_support::from_hex("df4f6c7abc5f1af223f6506e2868476d9c1f79a7f9b5d93ecac5d806b4cab594");
        for (count, expected_tier) in [(1usize, 1usize), (2, 16), (16, 16), (17, 16), (33, 16)] {
            let mut hashers: std::vec::Vec<Hasher> = (0..count).map(|_| Hasher::new(Mode::Plain)).collect();
            LAST_COHORT_TIER.with(|t| t.set(0));
            for piece in data.chunks(4096) {
                let pieces: std::vec::Vec<(usize, &[u8])> = (0..count).map(|i| (i, piece)).collect();
                update_each(&mut hashers[..], &pieces);
            }
            assert_eq!(LAST_COHORT_TIER.with(|t| t.get()), expected_tier, "count={count}");
            assert_eq!(*hashers[0].finalize().as_bytes(), expected);
        }
    }

    /// Feeding plain (including 17 and 33 hashers fed sixteen 1 KiB pieces plus
    /// a 97 B tail) or mixed keyed+plain (3, 16, 17, and 33 hashers fed four
    /// 4 KiB pieces plus a 97 B tail so index 0 holds a full stage and enters
    /// `held_groups` on AVX2/AVX-512; macOS uses a 4-stage tier for 3 mixed
    /// hashers and tiles larger turns by 16) cohorts of `Vec<Hasher>` through
    /// a 16 KiB stage in `update_each` uses bounded workspaces (~1.5–15 KiB)
    /// rather than a ~99 KiB 128-stage frame, so all succeed on a 64 KiB
    /// worker thread stack.
    #[cfg(any(target_arch = "x86_64", target_os = "macos"))]
    #[test]
    fn small_held_cohorts_fit_in_64kib_stack() {
        crate::initialize();
        let data = std::vec![0x42u8; crate::STAGE_LEN + 97];
        let expected_plain = crate::test_support::from_hex("92e09f61d2bba15b1e16130902e227ecd293a8cf733421888932b81aeaa112b9");
        let key = [0x5Au8; 32];
        let mut g_keyed = crate::test::Golden::new("each_small_held_cohorts_keyed");
        for (count, keyed_first, piece_len) in [
            (1usize, false, 4096usize),
            (2, false, 4096),
            (3, true, 4096),
            (16, true, 4096),
            (17, false, 1024),
            (17, true, 4096),
            (33, false, 1024),
            (33, true, 4096),
        ] {
            let data_c = data.clone();
            let mut hashers: std::vec::Vec<Hasher> =
                (0..count).map(|i| if keyed_first && i == 0 { Hasher::new(Mode::Keyed(&key)) } else { Hasher::new(Mode::Plain) }).collect();
            let (first, last, saw_independent) = std::thread::Builder::new()
                .stack_size(64 * 1024)
                .spawn(move || {
                    HELD_GROUPS.with(|g| g.borrow_mut().clear());
                    for piece in data_c.chunks(piece_len) {
                        let pieces: std::vec::Vec<(usize, &[u8])> = (0..count).map(|i| (i, piece)).collect();
                        update_each(&mut hashers[..], &pieces);
                    }
                    let saw = HELD_GROUPS.with(|g| g.borrow().iter().any(|h| h.len() == count));
                    (*hashers[0].finalize().as_bytes(), *hashers[count - 1].finalize().as_bytes(), saw)
                })
                .expect("spawn 64 KiB thread")
                .join()
                .expect("held cohort must fit in 64 KiB stack");
            if keyed_first {
                g_keyed.add(&first);
            } else {
                assert_eq!(first, expected_plain, "cohort of {count} (keyed={keyed_first}) first");
            }
            assert_eq!(last, expected_plain, "cohort of {count} (keyed={keyed_first}) last");
            #[cfg(target_arch = "x86_64")]
            if keyed_first && count >= INDEPENDENT_MIN && matches!(Platform::detect(), Platform::AVX2 | Platform::AVX512) {
                assert!(saw_independent, "mixed cohort of {count} must actually run held_groups (>16 tiled on 64 KiB stack)");
            }
            let _ = saw_independent;
        }
        g_keyed.check(0xeedab1eb1ba2060d);
    }

    /// Every middle chunk count (`2..=15`, exact and partial tails `1, 63, 64,
    /// 65, 512, 1023 B`), collection counts spanning singleton (`1`), small
    /// (`2`, `3`), and over-full (`LANES_AT_ONCE + 5`, exercising mid-round
    /// parent flushes and odd-leaf compaction), and all three `Mode`s match the
    /// reference implementation and exercise batched partial-chunk and
    /// parent/root rounds.
    #[test]
    fn hash_each_middle_all_chunk_counts_partial_tails_and_modes() {
        crate::initialize();
        let key = [0x3cu8; crate::KEY_LEN];
        let mut x = 0x9e37_79b9_7f4a_7c15u64;
        let mut fill = |n: usize| -> std::vec::Vec<u8> {
            (0..n)
                .map(|_| {
                    x ^= x << 13;
                    x ^= x >> 7;
                    x ^= x << 17;
                    x as u8
                })
                .collect()
        };

        // Mixed collection with every chunk count 2..=15 (both exact and ragged
        // partial tails) plus empty, small (<= 1 KiB), and large (>= 16 KiB)
        // items, repeated past LANES_AT_ONCE so both partial-chunk flushes and
        // mid-round parent flushes with odd trailing leaves trigger.
        let tails = [0usize, 1, 63, 64, 65, 512, 1023];
        let mut raw: std::vec::Vec<std::vec::Vec<u8>> = std::vec![fill(0), fill(1), fill(64), fill(1024), fill(16 * CHUNK_LEN), fill(16 * CHUNK_LEN + 37)];
        for chunks in 2..ALONE_CHUNKS {
            for &tail in &tails {
                let len = if tail == 0 { chunks * CHUNK_LEN } else { (chunks - 1) * CHUNK_LEN + tail };
                raw.push(fill(len));
            }
        }
        // Extra 5-chunk ragged items past LANES_AT_ONCE to stress flush + odd compaction.
        while raw.len() < LANES_AT_ONCE + 20 {
            raw.push(fill(4 * CHUNK_LEN + 333));
        }
        let slices: std::vec::Vec<&[u8]> = raw.iter().map(|v| v.as_slice()).collect();
        let blocks = crate::test::messages(&slices);
        let items = crate::test::items(&blocks, &slices);
        let mut golden = crate::test::Golden::new("each_middle_all_chunk_counts");
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(&crate::ContextKey::new("each middle simd"))] {
            let mut out = std::vec![[0u8; OUT_LEN]; items.len()];
            crate::throughput::hash_each(mode, &items, &mut out);
            for got in &out {
                golden.add(got);
            }
        }

        // Singleton middle message (`messages.len() == 1`) and 15-chunk multi-round
        // reduction (`15 -> 8 -> 4 -> 2 -> 1`, 3 non-root parent rounds + 1 root round).
        #[cfg(target_arch = "x86_64")]
        let block_lanes = crate::pair::takes_platform(Platform::detect());
        #[cfg(target_arch = "aarch64")]
        let block_lanes = true; // (riscv64 sibling let follows; kept adjacent so the diff hunk stays anchored)
        #[cfg(target_arch = "riscv64")]
        let block_lanes = false; // (kept adjacent to the aarch64 let so the diff hunk stays anchored)
        #[cfg(target_arch = "aarch64")]
        let last_lanes = crate::neon_hybrid::sha3_detected();
        #[cfg(not(target_arch = "aarch64"))]
        let last_lanes = false;

        for count in [1usize, 2, 3, 17] {
            let bufs: std::vec::Vec<std::vec::Vec<u8>> = (0..count).map(|k| fill(14 * CHUNK_LEN + 100 + k * 7)).collect();
            let s: std::vec::Vec<&[u8]> = bufs.iter().map(|v| v.as_slice()).collect();
            let b = crate::test::messages(&s);
            let it = crate::test::items(&b, &s);
            let mut out = std::vec![[0u8; OUT_LEN]; count];
            crate::COUNTED.with(|c| {
                c[crate::Counted::ByBlocksCall as usize].set(0);
                c[crate::Counted::HashManyCall as usize].set(0);
                c[crate::Counted::EachRound as usize].set(0);
            });
            crate::throughput::hash_each(Mode::Plain, &it, &mut out);
            for got in &out {
                golden.add(got);
            }
            let by_blocks = crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get());
            let hash_many = crate::COUNTED.with(|c| c[crate::Counted::HashManyCall as usize].get());
            let each_rounds = crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].get());
            if count == 1 {
                assert_eq!(by_blocks, 0, "single partial tail skips hash_chunks_by_blocks");
                assert_eq!(each_rounds, 0, "single 15-chunk message routes through alone with zero shared rounds");
            } else {
                // 14 full-chunk rounds + 3 parent rounds (15->8, 8->4, 4->2) + 1 root round.
                assert_eq!(hash_many, 18, "count={count} 15-chunk messages batch all 3 parent + 1 root rounds");
                if block_lanes {
                    assert!(by_blocks > 0, "count={count} >= 2 shared-prefix partial tails batch via hash_chunks_by_blocks");
                }
            }
        }

        // Partial-tail boundary & exact group-width checks at counter 1 & 2:
        // - incompatible prefix lengths (1,127 B = k=1, 1,191 B = k=2) skip SIMD
        // - block-boundary pair (1024+511, 1024+512 -> both k=7) runs 1 SIMD call
        // - adjacent-boundary pair (1024+512 -> k=7, 1024+513 -> k=8) skips SIMD
        // - k=0 pair plus singleton k=1 (1024+32, 1024+32, 1024+103) skips SIMD on !last_lanes
        //   (kills `k > 0 -> k >= 0`) and runs 2 calls (k=0 + k=1) on SHA-3 NEON
        // - exact c-chunk message placed LAST alongside shared & single counter-c tails
        //   (exercises `item.len() > c * CHUNK_LEN` in both branches; `>=` panics OOB)
        // - BY_BLOCKS_AT_ONCE + 1 identical-k items at counter 1 exercises `slices.is_full()`
        //   (64/16 = 4 calls in first flush + 1 call in trailing flush = 5 calls).
        let partial_cases: &[(&str, &[usize], u64)] = &[
            ("incompatible k=1,2", &[CHUNK_LEN + 103, CHUNK_LEN + 167], 0),
            ("shared k=1 pair", &[CHUNK_LEN + 103, CHUNK_LEN + 103], if block_lanes { 1 } else { 0 }),
            ("shared k=7 at 511/512 boundary", &[CHUNK_LEN + 511, CHUNK_LEN + 512], if block_lanes { 1 } else { 0 }),
            ("split k=7/8 at 512/513 boundary", &[CHUNK_LEN + 512, CHUNK_LEN + 513], 0),
            ("k=0 pair + singleton k=1", &[CHUNK_LEN + 32, CHUNK_LEN + 32, CHUNK_LEN + 103], if block_lanes && last_lanes { 2 } else { 0 }),
            ("shared c=2 tails + trailing exact 2-chunk", &[2 * CHUNK_LEN + 512, 2 * CHUNK_LEN + 512, 2 * CHUNK_LEN], if block_lanes { 1 } else { 0 }),
            ("single c=2 tail + trailing exact 2-chunk", &[2 * CHUNK_LEN + 512, 2 * CHUNK_LEN], 0),
        ];
        for &(label, lens, want_calls) in partial_cases {
            let bufs: std::vec::Vec<std::vec::Vec<u8>> = lens.iter().map(|&n| fill(n)).collect();
            let s: std::vec::Vec<&[u8]> = bufs.iter().map(|v| v.as_slice()).collect();
            let b = crate::test::messages(&s);
            let it = crate::test::items(&b, &s);
            let mut out = std::vec![[0u8; OUT_LEN]; lens.len()];
            crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].set(0));
            crate::throughput::hash_each(Mode::Plain, &it, &mut out);
            for got in &out {
                golden.add(got);
            }
            let got_calls = crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get());
            assert_eq!(got_calls, want_calls, "{label}: exact ByBlocksCall count");
        }

        // All-small collection returns via the fast block path.
        let small_bufs = [fill(64), fill(128)];
        if block_lanes {
            let s: std::vec::Vec<&[u8]> = small_bufs.iter().map(|v| v.as_slice()).collect();
            let b = crate::test::messages(&s);
            let it = crate::test::items(&b, &s);
            let mut out = [[0u8; OUT_LEN]; 2];
            crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].set(0));
            crate::throughput::hash_each(Mode::Plain, &it, &mut out);
            assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].get()), 0);
            let mut g_small = crate::test::Golden::new("each_middle_all_small");
            for got in &out {
                g_small.add(got);
            }
            g_small.check(0x3c7713c05f34ab2a);
        }

        // BY_BLOCKS_AT_ONCE + 1 items at the same counter (c = 1, k = 7 -> 64/16 + 1 = 5 calls).
        golden.check(0xcfaf28a52998842b);
        let over_full = BY_BLOCKS_AT_ONCE + 1;
        let bufs: std::vec::Vec<std::vec::Vec<u8>> = (0..over_full).map(|_| fill(CHUNK_LEN + 512)).collect();
        let s: std::vec::Vec<&[u8]> = bufs.iter().map(|v| v.as_slice()).collect();
        let b = crate::test::messages(&s);
        let it = crate::test::items(&b, &s);
        let mut out = std::vec![[0u8; OUT_LEN]; over_full];
        crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].set(0));
        crate::throughput::hash_each(Mode::Plain, &it, &mut out);
        let mut g_over = crate::test::Golden::new("each_middle_over_full");
        for got in &out {
            g_over.add(got);
        }
        g_over.check(match BY_BLOCKS_AT_ONCE {
            64 => 0xdd0c389b24082e81,
            128 => 0x9b9b7f89acda583f,
            n => panic!("no fixed golden for BY_BLOCKS_AT_ONCE {n}"),
        });
        let got_calls = crate::COUNTED.with(|c| c[crate::Counted::ByBlocksCall as usize].get());
        let want_over_full = if block_lanes { (BY_BLOCKS_AT_ONCE as u64 / 16) + 1 } else { 0 };
        assert_eq!(got_calls, want_over_full, "BY_BLOCKS_AT_ONCE + 1 same-counter partial tails flush exactly");
    }

    #[test]
    fn update_each_out_of_range_panic_does_not_lose_suffix_or_mutate_prior_hashers() {
        crate::initialize();
        let mut hs = [Hasher::new(Mode::Plain)];
        let msg = std::vec![7u8; crate::STAGE_LEN + 1];
        let res = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            crate::throughput::update_each(&mut hs, &[(0, msg.as_slice()), (1, b"x")]);
        }));
        assert!(res.is_err(), "out-of-range piece index must panic");
        let mut out = [[0u8; OUT_LEN]; 1];
        crate::throughput::finalize_each(&mut [&mut hs[0]], &mut out);
        assert_eq!(
            out[0],
            crate::test_support::from_hex("af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"),
            "prior hasher must not suffer partial suffix loss on out-of-range panic"
        );
    }

    /// A lone middle-sized item (`2..ALONE_CHUNKS` chunks) surrounded by small
    /// and large items routes directly through `alone` with zero shared rounds.
    #[test]
    fn lone_middle_item_uses_alone_with_zero_shared_rounds() {
        crate::initialize();
        let mut input = std::vec![0u8; 20 * CHUNK_LEN];
        crate::test::paint_test_input(&mut input);
        let items: [&[u8]; 5] = [&input[..37], &input[..1000], &input[..15 * CHUNK_LEN - 13], &input[..18 * CHUNK_LEN], &input[..64]];
        let alone_lens = core::cell::RefCell::new(std::vec::Vec::new());
        let mut out = [[0u8; OUT_LEN]; 5];
        crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].set(0));
        hash_each_on(crate::IV, 0, &items, &mut out, Platform::detect(), |item| {
            alone_lens.borrow_mut().push(item.len());
            crate::hash_serial(item, crate::IV, 0)
        });
        assert_eq!(crate::COUNTED.with(|c| c[crate::Counted::EachRound as usize].get()), 0, "lone middle item must not run shared EachRound");
        assert!(alone_lens.borrow().contains(&(15 * CHUNK_LEN - 13)), "lone middle item must route through `alone`");
        for (item, got) in items.iter().zip(&out) {
            assert_eq!(got, crate::convenience::hash(item).as_bytes());
        }
    }

    /// All-first-group held tiles skip the final `2 -> 1` parent layer (3 levels
    /// instead of 4), while later-group and mixed tiles run all 4 levels and
    /// preserve exact digests across subsequent updates.
    #[cfg(not(target_arch = "arm"))]
    #[test]
    fn held_parent_reduction_skips_final_layer_on_all_first_tiles() {
        crate::initialize();
        let mut data = std::vec![0u8; 2 * crate::STAGE_LEN + 123];
        crate::test::paint_test_input(&mut data);

        let count_levels = |hashers: &mut [Hasher], held: &[usize]| -> usize {
            let mut work = HeldWorkspace::<4>::new();
            let (level, next) = work.buffers(held.len());
            for (k, &i) in held.iter().enumerate() {
                let (ctr, bytes) = hashers[i].held_group().unwrap();
                let refs: [&[u8; CHUNK_LEN]; ALONE_CHUNKS] = core::array::from_fn(|j| bytes[j * CHUNK_LEN..(j + 1) * CHUNK_LEN].try_into().unwrap());
                Platform::detect().hash_many(
                    &refs,
                    hashers[i].domain().key(),
                    ctr,
                    IncrementCounter::Yes,
                    hashers[i].domain().flags(),
                    CHUNK_START,
                    CHUNK_END,
                    level[k * ALONE_CHUNKS..(k + 1) * ALONE_CHUNKS].as_flattened_mut(),
                );
            }
            let mut levels = 0usize;
            reduce_held_parents_with(hashers, held, level, next, |hs, per_message, src, dst| {
                levels += 1;
                for (j, slot) in dst.iter_mut().enumerate() {
                    let h = &hs[held[j / per_message]];
                    let mut cv = *h.domain().key();
                    let blk: &[u8; crate::BLOCK_LEN] = src.as_flattened()[j * crate::BLOCK_LEN..(j + 1) * crate::BLOCK_LEN].try_into().unwrap();
                    Platform::detect().compress_in_place(&mut cv, blk, 64, 0, h.domain().flags() | crate::PARENT);
                    *slot = crate::hasher::le_bytes(&cv);
                }
            });
            levels
        };

        // 1. All-first tile (both at counter 0): strictly 3 levels.
        let mut h_first = [Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        h_first[0].stage(&data[..crate::STAGE_LEN]);
        h_first[1].stage(&data[..crate::STAGE_LEN]);
        assert_eq!(count_levels(&mut h_first, &[0, 1]), 3, "all-first-group tile must skip 4th parent layer");
        // Extending after commit still produces exact digests.
        h_first[0].update(&data[crate::STAGE_LEN..]);
        assert_eq!(h_first[0].finalize(), crate::convenience::hash(&data));
        assert_eq!(h_first[1].finalize(), crate::convenience::hash(&data[..crate::STAGE_LEN]));

        // 2. Mixed tile (h0 at counter 16, h1 at counter 0): 4 levels, both exact.
        let mut h_mixed = [Hasher::new(Mode::Plain), Hasher::new(Mode::Plain)];
        h_mixed[0].update(&data[..crate::STAGE_LEN]);
        h_mixed[0].stage(&data[crate::STAGE_LEN..2 * crate::STAGE_LEN]);
        h_mixed[1].stage(&data[..crate::STAGE_LEN]);
        assert_eq!(count_levels(&mut h_mixed, &[0, 1]), 4, "mixed tile must run 4th parent layer");
        h_mixed[0].update(&data[2 * crate::STAGE_LEN..]);
        assert_eq!(h_mixed[0].finalize(), crate::convenience::hash(&data));
        assert_eq!(h_mixed[1].finalize(), crate::convenience::hash(&data[..crate::STAGE_LEN]));
    }

    /// Grouped `update_each` and `finalize_each` honor `Hasher::on_this_core()`
    /// across all-pinned, all-unpinned, and both permutations of mixed cohorts
    /// (zero SME2 kernel entries whenever any participating hasher is pinned).
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn grouped_ops_honor_on_this_core_regardless_of_order() {
        crate::initialize();
        if !crate::platform::sme2_detected() {
            return;
        }
        let mut sme2: std::collections::BTreeSet<usize> = crate::sme2::entries().into_iter().map(|(_, e)| e as usize).collect();
        sme2.insert(crate::ffi_output::entry_chunks_keyed() as usize);
        let data = std::vec![0x5Au8; crate::STAGE_LEN];
        let key = [0x3Cu8; 32];

        // 1. Held plain & mixed-key cohorts in `update_each` (both mixed orders).
        // Feed in two 8 KiB halves so all 3 stages fill and enter one held cohort together.
        let half = crate::STAGE_LEN / 2;
        for &(case_name, pin_mask, keyed_second, expect_sme2) in &[
            ("all_unpinned_plain", 0u8, false, true),
            ("all_pinned_plain", 0b111, false, false),
            ("mixed_pinned_first_plain", 0b001, false, false),
            ("mixed_unpinned_first_plain", 0b100, false, false),
            ("all_unpinned_mixed_mode", 0u8, true, true),
            ("mixed_pinned_first_keyed", 0b001, true, false),
            ("mixed_unpinned_first_keyed", 0b010, true, false),
        ] {
            let mk = |idx: usize, keyed: bool| {
                let h = if keyed { Hasher::new(Mode::Keyed(&key)) } else { Hasher::new(Mode::Plain) };
                if (pin_mask & (1 << idx)) != 0 { h.on_this_core() } else { h }
            };
            let mut hs = [mk(0, false), mk(1, keyed_second), mk(2, false)];
            update_each(&mut hs, &[(0, &data[..half]), (1, &data[..half]), (2, &data[..half])]);
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            update_each(&mut hs, &[(0, &data[half..]), (1, &data[half..]), (2, &data[half..])]);
            let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
            assert_eq!(!ran.is_disjoint(&sme2), expect_sme2, "update_each {case_name}: ran={ran:?}");
        }

        // 2. Staged plain `finalize_each` across the SME2 batch threshold (20 items of 1024 B).
        let msg = std::vec![0x77u8; CHUNK_LEN];
        for &(case_name, pin_idx, expect_sme2) in &[
            ("finalize_all_unpinned", None, true),
            ("finalize_all_pinned", Some(usize::MAX), false),
            ("finalize_pinned_first", Some(0), false),
            ("finalize_pinned_last", Some(19), false),
        ] {
            let mut hs: std::vec::Vec<Hasher> = (0..20)
                .map(|i| {
                    let h = Hasher::new(Mode::Plain);
                    let mut h = if pin_idx == Some(usize::MAX) || pin_idx == Some(i) { h.on_this_core() } else { h };
                    h.update(&msg);
                    h
                })
                .collect();
            let mut out = [[0u8; OUT_LEN]; 20];
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            let mut refs: Vec<&mut Hasher> = hs.iter_mut().collect();
            finalize_each(&mut refs, &mut out);
            let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
            assert_eq!(!ran.is_disjoint(&sme2), expect_sme2, "finalize_each {case_name}: ran={ran:?}");
            let want = crate::convenience::hash(&msg);
            for d in &out {
                assert_eq!(d, want.as_bytes());
            }
        }
    }
}
