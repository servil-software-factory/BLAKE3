//! Owning and borrowed batch types for `blake3-servil`: [`Batch`],
//! [`Packed`], and [`Prepared`] (wrapping `blake3-servil-core`'s zero-alloc
//! [`Block`] and [`Part`]).

use std::borrow::Cow;

use crate::BLOCK_LEN;
pub use blake3_servil_core::throughput::{Block, Part};

/// The blocks each message of `message_len` bytes takes: its bytes in
/// whole blocks, one for an empty message.
#[inline]
fn blocks_per(message_len: usize) -> usize {
    message_len.div_ceil(BLOCK_LEN).max(1)
}

/// Messages of one length in [`Block`]s, the batch calls' input: each
/// message starts a block, and every byte past each message's end is zero,
/// since a `Batch` lets the program write only the messages' own bytes (so
/// the bytes the batch kernels read in place, past a message, can never be
/// wrong). It owns its blocks ([`Batch::new`]), or borrows blocks already in
/// place whose messages fill them ([`Batch::from_blocks`]: a Merkle layer's
/// 64-byte nodes, a mapped file's records).
///
/// ```
/// # blake3_servil::initialize();
/// use blake3_servil::{Mode, convenience, throughput::{self, Batch}};
/// let mut batch = Batch::new(100, 3);
/// for i in 0..3 {
///     batch.set(i, &[i as u8; 100]);
/// }
/// let mut out = [[0u8; 32]; 3];
/// throughput::hash_many(Mode::Plain, &batch, &mut out);
/// assert_eq!(out[2], *convenience::hash(&[2u8; 100]).as_bytes());
///
/// // Read straight into a message's own bytes.
/// batch.message_mut(1).copy_from_slice(&[9u8; 100]);
/// throughput::hash_many(Mode::Plain, &batch, &mut out);
/// assert_eq!(out[1], *convenience::hash(&[9u8; 100]).as_bytes());
/// ```
///
/// # Trait implementations
///
/// - `Clone` copies owned blocks or shares a read-only borrow, keeping the
///   same messages and padding.
/// - `Prepared` presents the messages in order in whole-block slots, with
///   at least one block per slot.
#[derive(Clone)]
pub struct Batch<'a> {
    blocks: Cow<'a, [Block]>,
    message_len: usize,
}

impl Batch<'static> {
    /// `count` messages of `message_len` bytes, every byte zero. The zeros
    /// are written now, so all of a `Batch`'s memory is resident from its
    /// making, not as its pages are first touched: make one and refill it.
    #[inline]
    pub fn new(message_len: usize, count: usize) -> Self {
        // A message's blocks have a length in bytes, even where there are
        // none of them: every call that hashes a batch multiplies it out.
        let slot = message_len.checked_next_multiple_of(BLOCK_LEN);
        let blocks = slot.and_then(|_| blocks_per(message_len).checked_mul(count)).expect("batch capacity overflow");
        Batch { blocks: std::vec![Block::ZERO; blocks].into(), message_len }
    }
}

impl<'a> Batch<'a> {
    /// The messages of `message_len` bytes that `blocks` holds, borrowed
    /// with no copy, where they fill their blocks: `message_len` a
    /// multiple of 64 (no byte past a message's end to keep zero; an empty
    /// message's block, which hashing ignores, counts as one), and `blocks`
    /// a whole number of messages (checked here in every build).
    #[inline]
    pub fn from_blocks(blocks: &'a [Block], message_len: usize) -> Self {
        assert!(
            message_len % BLOCK_LEN == 0,
            "Batch::from_blocks takes messages that fill their blocks, not {message_len} B (Batch::new makes one for any length)"
        );
        let per = blocks_per(message_len);
        assert!(blocks.len() % per == 0, "{} blocks hold no whole number of {message_len}-byte messages", blocks.len());
        Batch { blocks: blocks.into(), message_len }
    }

    /// Initialize `blocks` in place as a borrowed batch of `message_len`-byte
    /// messages with zero heap allocation, zeroing every trailing padding byte.
    #[inline]
    pub fn from_blocks_with(blocks: &'a mut [Block], message_len: usize, write_message: impl FnMut(usize, &mut [u8])) -> Self {
        let core_batch = blake3_servil_core::throughput::Batch::from_blocks_with(blocks, message_len, write_message);
        Batch { blocks: Cow::Borrowed(core_batch.blocks()), message_len }
    }

    /// For the crate's own tests: `blocks` as a batch of `message_len`-byte
    /// messages in place, whatever their length, each at the start of its
    /// blocks and every byte past it zero (checked).
    #[doc(hidden)]
    pub fn in_place(blocks: &'a [Block], message_len: usize) -> Self {
        let core_batch = blake3_servil_core::throughput::Batch::in_place(blocks, message_len);
        Batch { blocks: Cow::Borrowed(core_batch.blocks()), message_len }
    }

    /// The messages' length.
    #[inline]
    pub fn message_len(&self) -> usize {
        self.message_len
    }

    /// How many whole messages it holds.
    #[inline]
    pub fn len(&self) -> usize {
        self.blocks.len() / blocks_per(self.message_len)
    }

    /// Whether it holds no messages.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.blocks.is_empty()
    }

    /// Its blocks, as the kernels read them: each message at the start of
    /// its blocks, with every byte past a nonempty message's end zero (a
    /// borrowed zero-length batch preserves its caller's original block
    /// bytes, which empty-message hashing ignores).
    #[inline]
    pub fn blocks(&self) -> &[Block] {
        &self.blocks
    }

    /// Message `i`'s bytes, for writing: `message_len` of them, no more (a
    /// borrowed batch copies its blocks first).
    #[inline]
    pub fn message_mut(&mut self, i: usize) -> &mut [u8] {
        let per = blocks_per(self.message_len);
        let end = i.checked_add(1).and_then(|next| next.checked_mul(per));
        assert!(end.is_some_and(|end| end <= self.blocks.len()), "message {i} of a batch of {}", self.len());
        let len = self.message_len;
        &mut Block::bytes_mut(&mut self.blocks.to_mut()[i * per..][..per])[..len]
    }

    /// Message `i` becomes `message`, `message_len` bytes.
    #[inline]
    pub fn set(&mut self, i: usize, message: &[u8]) {
        self.message_mut(i).copy_from_slice(message);
    }

    /// Mutable slices of every message's own bytes (`message_len` bytes each),
    /// with one copy-on-write check and one stride calculation for the whole
    /// batch (BLAKE3 #503).
    #[inline]
    pub fn messages_mut(&mut self) -> impl ExactSizeIterator<Item = &mut [u8]> {
        let len = self.message_len;
        let slot = blocks_per(len) * BLOCK_LEN;
        Block::bytes_mut(self.blocks.to_mut()).chunks_exact_mut(slot).map(move |s| &mut s[..len])
    }

    /// Every byte for writing, where no message has bytes past its end to
    /// keep zero: `message_len` a multiple of 64 and not 0.
    pub fn blocks_mut(&mut self) -> &mut [Block] {
        assert!(self.message_len % BLOCK_LEN == 0 && self.message_len > 0, "a batch whose messages leave no bytes past their ends ({} B)", self.message_len);
        self.blocks.to_mut()
    }

    /// Its 64-byte messages as 32-byte digests, two a message: a Merkle
    /// layer's digests written straight into the next layer, whose
    /// messages are pairs of children. A layer of an odd count leaves a
    /// digest to spare: slice it, `&mut batch.digests_mut()[..count]`.
    pub fn digests_mut(&mut self) -> &mut [[u8; 32]] {
        assert!(self.message_len == 2 * 32, "digests_mut takes a batch of 64-byte messages, two digests each, not {} B", self.message_len);
        let blocks = self.blocks.to_mut();
        // Sound: a [u8; 32] is 32 bytes with alignment 1; two fill a Block.
        unsafe { core::slice::from_raw_parts_mut(blocks.as_mut_ptr().cast(), blocks.len() * 2) }
    }
}

/// A line of the cache, the unit [`Packed`] storage is allocated in: 128
/// bytes on a 128-byte boundary (Apple silicon's line; two of x86-64's,
/// which its prefetchers fetch as a pair).
#[repr(C, align(128))]
#[derive(Clone, Copy)]
struct Line([u8; 128]);

/// `count` messages of `N` bytes each, packed end to end with nothing
/// between them, on a 128-byte boundary: a compact layout for many
/// short messages of one length (a Merkle layer's leaves or digests)
/// without per-message block padding in caller memory (`N` is 16, 32, or 48;
/// backing storage is `N` bytes per message rounded up once to a
/// 128-byte line). It reads and writes as a `[[u8; N]]`
/// (`leaves[i] = digest`), and the batch calls take it as they take a
/// [`Batch`]. For `Packed<32>` with an even count, the digests can also
/// be borrowed directly as 64-byte parent pairs via [`Packed::as_blocks`]
/// (carry or pad an odd last digest according to your tree).
///
/// # Trait implementations
///
/// - `Deref` borrows exactly the message arrays in order, excluding the
///   allocation's trailing padding.
/// - `DerefMut` lets the caller replace message bytes without changing the
///   count or accessing trailing padding.
/// - `Prepared` lends the contiguous 16-, 32-, or 48-byte messages directly to
///   batch calls.
pub struct Packed<const N: usize> {
    lines: Vec<Line>,
    count: usize,
}

impl<const N: usize> Packed<N> {
    const FITS: () = assert!(N == 16 || N == 32 || N == 48, "Packed holds messages of 16, 32, or 48 bytes");

    /// `count` messages of zeros, resident from the making.
    pub fn new(count: usize) -> Self {
        let () = Self::FITS;
        let bytes = count.checked_mul(N).expect("Packed byte length overflow");
        let lines = bytes.div_ceil(128);
        Packed { lines: vec![Line([0; 128]); lines], count }
    }

    /// Its bytes: the messages end to end.
    #[inline]
    pub(crate) fn bytes(&self) -> &[u8] {
        self[..].as_flattened()
    }
}

impl Packed<32> {
    /// Its digests two by two as 64-byte blocks: a Merkle layer's parents,
    /// each the pair of its children's digests, borrowed as a
    /// [`Batch`] with [`Batch::from_blocks`]`(.., 64)`. Requires an even
    /// count (a layer of an odd count pads or carries its last digest).
    pub fn as_blocks(&self) -> &[Block] {
        assert!(self.count % 2 == 0, "pairs of digests: an even count, not {}", self.count);
        Block::from_bytes(self.bytes()).expect("128-byte aligned even count of 32-byte digests")
    }
}

impl<const N: usize> core::ops::Deref for Packed<N> {
    type Target = [[u8; N]];
    #[inline]
    fn deref(&self) -> &[[u8; N]] {
        // Sound: `lines` holds at least `count * N` initialized bytes, and
        // `[u8; N]` has alignment 1; using `self.count` directly keeps
        // `Packed::len()` a single load without multiplying/dividing by N (#565).
        unsafe { core::slice::from_raw_parts(self.lines.as_ptr().cast(), self.count) }
    }
}

impl<const N: usize> core::ops::DerefMut for Packed<N> {
    #[inline]
    fn deref_mut(&mut self) -> &mut [[u8; N]] {
        // Sound: as in `deref`, with exclusive access to `self.lines`.
        unsafe { core::slice::from_raw_parts_mut(self.lines.as_mut_ptr().cast(), self.count) }
    }
}

/// The batch calls' input: messages of one length, prepared so that a
/// call reads them as they are. [`Batch`] holds them in blocks, any
/// length; [`Packed`], owned `Vec<[u8; N]>` / `Box<[[u8; N]]>`
/// and borrowed `&[[u8; N]]` slices (`N` = 16, 32, or 48)
/// hold fixed-width messages end to end. Sealed: the crate's types and
/// fixed-width byte-array collections/slices alone.
pub trait Prepared: sealed::Sealed {
    /// The messages' bytes, one every `slot` bytes.
    #[doc(hidden)]
    fn bytes(&self) -> &[u8];
    /// Each message's length.
    #[doc(hidden)]
    fn message_len(&self) -> usize;
    /// The stride from one message to the next.
    #[doc(hidden)]
    fn slot(&self) -> usize;
    /// The messages `messages` of this batch, as a batch: for a program
    /// that hashes a batch in parts (each part on a thread of its own).
    ///
    /// Requires a range within the batch.
    ///
    /// ```
    /// # blake3_servil::initialize();
    /// use blake3_servil::{Mode, throughput::{self, Batch, Prepared}};
    /// let mut batch = Batch::new(100, 8);
    /// for i in 0..8 {
    ///     batch.set(i, &[i as u8; 100]);
    /// }
    /// let (mut whole, mut parts) = ([[0u8; 32]; 8], [[0u8; 32]; 8]);
    /// throughput::hash_many(Mode::Plain, &batch, &mut whole);
    /// throughput::hash_many(Mode::Plain, &batch.part(0..3), &mut parts[..3]);
    /// throughput::hash_many(Mode::Plain, &batch.part(3..8), &mut parts[3..]);
    /// assert_eq!(whole, parts);
    /// ```
    fn part(&self, messages: core::ops::Range<usize>) -> Part<'_> {
        let slot = self.slot();
        assert!(messages.start <= messages.end && messages.end <= self.bytes().len() / slot, "the part {messages:?} lies within the batch");
        // Sound: `self` is a sealed `Prepared` batch whose padding invariant is enforced by construction,
        // and the range check above guarantees a slot-aligned subslice.
        unsafe { Part::from_checked_slots(&self.bytes()[messages.start * slot..messages.end * slot], self.message_len(), slot) }
    }
}

mod sealed {
    pub trait Sealed {}
    impl Sealed for super::Batch<'_> {}
    impl Sealed for blake3_servil_core::throughput::Batch<'_> {}
    impl Sealed for super::Part<'_> {}
    impl<const N: usize> Sealed for super::Packed<N> {}
}

impl Prepared for Batch<'_> {
    #[inline]
    fn bytes(&self) -> &[u8] {
        Block::bytes(self.blocks())
    }
    #[inline]
    fn message_len(&self) -> usize {
        self.message_len
    }
    #[inline]
    fn slot(&self) -> usize {
        blocks_per(self.message_len) * BLOCK_LEN
    }
}

impl Prepared for blake3_servil_core::throughput::Batch<'_> {
    #[inline]
    fn bytes(&self) -> &[u8] {
        blake3_servil_core::throughput::Prepared::bytes(self)
    }
    #[inline]
    fn message_len(&self) -> usize {
        blake3_servil_core::throughput::Prepared::message_len(self)
    }
    #[inline]
    fn slot(&self) -> usize {
        blake3_servil_core::throughput::Prepared::slot(self)
    }
}

impl Prepared for Part<'_> {
    #[inline]
    fn bytes(&self) -> &[u8] {
        blake3_servil_core::throughput::Prepared::bytes(self)
    }
    #[inline]
    fn message_len(&self) -> usize {
        blake3_servil_core::throughput::Prepared::message_len(self)
    }
    #[inline]
    fn slot(&self) -> usize {
        blake3_servil_core::throughput::Prepared::slot(self)
    }
}

impl<const N: usize> Prepared for Packed<N> {
    #[inline]
    fn bytes(&self) -> &[u8] {
        Packed::bytes(self)
    }
    #[inline]
    fn message_len(&self) -> usize {
        N
    }
    #[inline]
    fn slot(&self) -> usize {
        N
    }
}

macro_rules! impl_prepared_slice {
    ($($n:literal),+) => {
        $(
            impl sealed::Sealed for [[u8; $n]] {}
            impl Prepared for [[u8; $n]] {
                #[inline]
                fn bytes(&self) -> &[u8] {
                    self.as_flattened()
                }
                #[inline]
                fn message_len(&self) -> usize {
                    $n
                }
                #[inline]
                fn slot(&self) -> usize {
                    $n
                }
            }
            impl sealed::Sealed for Vec<[u8; $n]> {}
            impl Prepared for Vec<[u8; $n]> {
                #[inline]
                fn bytes(&self) -> &[u8] {
                    self.as_flattened()
                }
                #[inline]
                fn message_len(&self) -> usize {
                    $n
                }
                #[inline]
                fn slot(&self) -> usize {
                    $n
                }
            }
            impl sealed::Sealed for Box<[[u8; $n]]> {}
            impl Prepared for Box<[[u8; $n]]> {
                #[inline]
                fn bytes(&self) -> &[u8] {
                    self.as_flattened()
                }
                #[inline]
                fn message_len(&self) -> usize {
                    $n
                }
                #[inline]
                fn slot(&self) -> usize {
                    $n
                }
            }
        )+
    };
}

impl_prepared_slice!(16, 32, 48);

#[cfg(test)]
mod test {
    use super::*;
    use crate::Mode;
    use crate::throughput::hash_many;

    #[test]
    fn message_mut_refuses_an_index_whose_blocks_wrap() {
        for (message_len, i) in [(100, 1usize << 63), (100, (1 << 63) + 1), (1000, 1 << 60), (64, usize::MAX)] {
            let mut batch = Batch::new(message_len, 4);
            let call = std::panic::catch_unwind(core::panic::AssertUnwindSafe(|| batch.message_mut(i).len()));
            let said = *call.expect_err("an index out of range was accepted").downcast::<String>().unwrap();
            assert_eq!(said, format!("message {i} of a batch of 4"));
        }
    }

    #[test]
    #[should_panic(expected = "batch capacity overflow")]
    fn a_batch_of_no_messages_needs_a_message_length_that_fits() {
        let _ = Batch::new(usize::MAX, 0);
    }

    #[test]
    fn batch_capacity_rejects_wrapping_block_counts() {
        for message_len in [128, 256] {
            let count = usize::MAX / blocks_per(message_len) + 1;
            assert!(
                std::panic::catch_unwind(|| Batch::new(message_len, count)).is_err(),
                "Batch rejects {count} messages of {message_len} bytes before constructing a value"
            );
        }
    }

    #[test]
    fn test_a_batch_keeps_the_bytes_past_its_messages_zero() {
        crate::initialize();
        for len in [0, 1, 63, 64, 65, 100, 1000, 1024, 1025] {
            let mut batch = Batch::new(len, 5);
            for round in 1..=2u8 {
                for i in 0..batch.len() {
                    batch.message_mut(i).fill(round * 16 + i as u8);
                }
                let per = len.div_ceil(BLOCK_LEN).max(1) * BLOCK_LEN;
                for (i, slot) in Block::bytes(batch.blocks()).chunks(per).enumerate() {
                    assert!(slot[len..].iter().all(|&b| b == 0), "{len} B, message {i}: its padding");
                }
                let mut out = [[0u8; 32]; 5];
                hash_many(Mode::Plain, &batch, &mut out);
                for (i, d) in out.iter().enumerate() {
                    assert_eq!(*d, *crate::convenience::hash(&vec![round * 16 + i as u8; len]).as_bytes(), "{len} B, message {i}, round {round}");
                }
            }
        }
    }

    #[test]
    fn test_messages_mut_refills_all_sizes_and_preserves_padding() {
        crate::initialize();
        for len in [0usize, 1, 32, 63, 64, 100] {
            let mut batch = Batch::new(len, 5);
            let iter = batch.messages_mut();
            assert_eq!(iter.len(), 5);
            for (i, msg) in iter.enumerate() {
                assert_eq!(msg.len(), len);
                msg.fill(0x30 + i as u8);
            }
            let per = blocks_per(len) * BLOCK_LEN;
            for slot in Block::bytes(batch.blocks()).chunks_exact(per) {
                assert!(slot[len..].iter().all(|&b| b == 0), "{len} B padding must remain zero");
            }
            let mut out = [[0u8; 32]; 5];
            hash_many(Mode::Plain, &batch, &mut out);
            for (i, d) in out.iter().enumerate() {
                assert_eq!(*d, *blake3::hash(&vec![0x30 + i as u8; len]).as_bytes());
            }
        }
        let blocks = [Block([0x77; 64]); 2];
        let mut borrowed = Batch::from_blocks(&blocks, 64);
        for (i, msg) in borrowed.messages_mut().enumerate() {
            msg.fill(i as u8 + 1);
        }
        assert_eq!(blocks, [Block([0x77; 64]); 2]);
        assert_eq!(borrowed.blocks()[0], Block([1; 64]));
        assert_eq!(borrowed.blocks()[1], Block([2; 64]));
    }

    #[test]
    #[should_panic(expected = "digests_mut takes a batch of 64-byte messages")]
    fn test_digests_mut_takes_64_byte_messages() {
        Batch::new(128, 2).digests_mut();
    }

    #[test]
    #[should_panic(expected = "leave no bytes past their ends")]
    fn test_blocks_mut_refuses_messages_with_padding() {
        Batch::new(100, 2).blocks_mut();
    }

    #[test]
    fn test_a_merkle_layer_lands_in_the_next_layers_blocks() {
        crate::initialize();
        let key = [5u8; 32];
        let mut leaves = Batch::new(256, 4);
        (0..4).for_each(|i| leaves.set(i, &[i as u8; 256]));
        let mut parents = Batch::new(64, 2);
        hash_many(Mode::Keyed(&key), &leaves, parents.digests_mut());
        let mut root = [[0u8; 32]; 2];
        hash_many(Mode::Keyed(&key), &parents, &mut root);
        let leaf = |i: u8| *crate::convenience::hash_with(Mode::Keyed(&key), &[i; 256]).as_bytes();
        let parent = |a: [u8; 32], b: [u8; 32]| *crate::convenience::hash_with(Mode::Keyed(&key), &[a, b].concat()).as_bytes();
        assert_eq!(root[0], parent(leaf(0), leaf(1)));
        assert_eq!(root[1], parent(leaf(2), leaf(3)));
    }

    #[test]
    fn packed_capacity_rejects_wrapping_message_counts() {
        fn check<const N: usize>() {
            for count in [usize::MAX / N + 1, usize::MAX / N + 2] {
                assert!(std::panic::catch_unwind(|| Packed::<N>::new(count)).is_err(), "Packed<{N}> rejects {count} messages");
            }
        }
        check::<16>();
        check::<32>();
        check::<48>();
    }

    #[test]
    fn packed_storage_is_aligned_and_chains_into_a_tree() {
        crate::initialize();
        let mut leaves = Packed::<32>::new(1000);
        for (i, leaf) in leaves.iter_mut().enumerate() {
            for (j, b) in leaf.iter_mut().enumerate() {
                *b = (i as u8).wrapping_mul(31).wrapping_add(j as u8).wrapping_add(7);
            }
        }
        assert_eq!(leaves.as_ptr() as usize % 128, 0);
        assert_eq!(leaves.len(), 1000);
        let mut digests = Packed::<32>::new(1000);
        hash_many(Mode::Plain, &leaves, &mut digests);
        let parents = Batch::from_blocks(digests.as_blocks(), 64);
        let mut next = Packed::<32>::new(500);
        hash_many(Mode::Plain, &parents, &mut next);
        for i in 0..500 {
            let mut pair = [0u8; 64];
            pair[..32].copy_from_slice(crate::convenience::hash(&leaves[2 * i]).as_bytes());
            pair[32..].copy_from_slice(crate::convenience::hash(&leaves[2 * i + 1]).as_bytes());
            assert_eq!(next[i], *crate::convenience::hash(&pair).as_bytes(), "parent {i}");
        }
    }
}
