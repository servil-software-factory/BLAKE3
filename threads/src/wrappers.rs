//! `std`-enabled wrappers around `blake3-servil-core`'s `#![no_std]` types:
//! [`OutputReader`] (`std::io::Read` + `Seek`), [`Hasher`] (`update_reader` +
//! `std::io::Write`), and [`TreeHasher`] (accepting `blake3-servil`'s
//! [`Prepared`](crate::throughput::Prepared) batches and returning
//! [`OutputReader`]).

use core::cmp;
use core::fmt;

use crate::throughput::{Block, Cv, LastCv, Prepared};
use crate::{Hash, Mode, OUT_LEN};

/// An incremental reader for extended output, returned by
/// [`Hasher::finalize_xof`](crate::convenience::Hasher::finalize_xof).
///
/// Shorter BLAKE3 outputs are prefixes of longer ones, and explicitly
/// requesting a short output is equivalent to truncating the default-length
/// output.
///
/// # Trait implementations
///
/// - `Clone` reads the same output from the same position, with an
///   independent cursor.
/// - `Debug` reports the position without disclosing the output or key.
/// - `Read` advances by the bytes returned, stopping at position `u64::MAX`.
/// - `Seek` moves within the same output, clamping past its end and refusing
///   negative positions and seeks relative to the end.
#[derive(Clone)]
#[repr(transparent)]
pub struct OutputReader(blake3_servil_core::OutputReader);

impl OutputReader {
    #[inline]
    pub(crate) fn from_core(inner: blake3_servil_core::OutputReader) -> Self {
        Self(inner)
    }

    /// Fill a buffer with output bytes and advance the position of the
    /// `OutputReader`. It always fills the entire buffer.
    ///
    /// # Panics
    ///
    /// If `buf` asks for bytes past `2^64 - 1`, in every build.
    #[inline]
    pub fn fill(&mut self, buf: &mut [u8]) {
        self.0.fill(buf);
    }

    /// Return the current read position in the output stream.
    #[inline]
    pub fn position(&self) -> u64 {
        self.0.position()
    }

    #[inline]
    fn remaining(&self) -> u64 {
        u64::MAX - self.position()
    }

    /// Seek to a new read position in the output stream.
    #[inline]
    pub fn set_position(&mut self, position: u64) {
        self.0.set_position(position);
    }
}

impl fmt::Debug for OutputReader {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Debug::fmt(&self.0, f)
    }
}

impl std::io::Read for OutputReader {
    #[inline]
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let len = usize::try_from(cmp::min(buf.len() as u64, self.remaining())).expect("bounded by buf.len()");
        self.fill(&mut buf[..len]);
        Ok(len)
    }
}

impl std::io::Seek for OutputReader {
    fn seek(&mut self, pos: std::io::SeekFrom) -> std::io::Result<u64> {
        let max_position = u64::MAX as i128;
        let target_position: i128 = match pos {
            std::io::SeekFrom::Start(x) => x as i128,
            std::io::SeekFrom::Current(x) => self.position() as i128 + x as i128,
            std::io::SeekFrom::End(_) => {
                return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, "seek from end not supported"));
            }
        };
        if target_position < 0 {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, "seek before start"));
        }
        self.set_position(u64::try_from(cmp::min(target_position, max_position)).expect("non-negative and <= u64::MAX"));
        Ok(self.position())
    }
}

/// A message's hash, fed in pieces.
///
/// Wraps `blake3-servil-core`'s `#![no_std]` `Hasher` and adds
/// [`Hasher::update_reader`] and [`std::io::Write`].
///
/// # Trait implementations
///
/// - `Clone` copies the hashing state (26 KiB: the key, the tree so far and
///   up to the last 16 KiB of the message's bytes), so both hashers go on
///   with the same message, each alone; nothing wipes either copy when it
///   is dropped.
/// - `Debug` shows the mode flags and platform, keeping the key and message
///   private.
/// - `Write` feeds every written byte in order; flushing leaves the message
///   unchanged.
#[derive(Clone)]
#[repr(transparent)]
pub struct Hasher(blake3_servil_core::convenience::Hasher);

impl Hasher {
    /// Start hashing a message in `mode`, on the calling thread.
    #[inline(always)]
    pub fn new(mode: Mode<'_>, length_hint: Option<u64>) -> Self {
        Self(blake3_servil_core::convenience::Hasher::new(mode, length_hint))
    }

    /// Add the message's next piece, of any length, on the calling thread.
    #[inline]
    pub fn update(&mut self, input: &[u8]) -> &mut Self {
        self.0.update(input);
        self
    }

    /// Add the next piece, letting the caller hash large whole subtrees.
    pub fn update_with(&mut self, input: &[u8], min_len: usize, halves: &dyn Fn(&TreeHasher, u32, u64, &[u8]) -> [Cv; 2]) -> &mut Self {
        self.0.update_with(input, min_len, &|tree, level, index, slice| {
            // Sound: `TreeHasher` is `#[repr(transparent)]` over `blake3_servil_core::throughput::TreeHasher`.
            let wrapped = unsafe { &*(tree as *const blake3_servil_core::throughput::TreeHasher).cast::<TreeHasher>() };
            halves(wrapped, level, index, slice)
        });
        self
    }

    /// The message's hash so far. The `Hasher` stays as it is: more updates
    /// may follow it.
    #[inline]
    pub fn finalize(&self) -> Hash {
        self.0.finalize()
    }

    /// Extended output from the message so far, as an [`OutputReader`].
    #[inline]
    pub fn finalize_xof(&self) -> OutputReader {
        OutputReader::from_core(self.0.finalize_xof())
    }

    /// As [`Hasher::update`], reading from any [`std::io::Read`] stream.
    ///
    /// Uses an 8 KiB stack buffer for small streams and promotes to a 1 MiB
    /// heap buffer once 8 KiB are filled so large streams hash whole 1 MiB
    /// subtrees. Every byte read is hashed before returning an error.
    pub fn update_reader(&mut self, reader: impl std::io::Read) -> std::io::Result<&mut Self> {
        // Trigger poison check before touching the reader, matching `update`.
        self.0.update(&[]);
        crate::io::copy_wide(reader, self)?;
        Ok(self)
    }

    #[inline]
    pub(crate) fn as_core_slice_mut(hashers: &mut [Self]) -> &mut [blake3_servil_core::convenience::Hasher] {
        // Sound: `Hasher` is `#[repr(transparent)]` over `blake3_servil_core::convenience::Hasher`.
        unsafe { core::slice::from_raw_parts_mut(hashers.as_mut_ptr().cast(), hashers.len()) }
    }
}

impl fmt::Debug for Hasher {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Debug::fmt(&self.0, f)
    }
}

impl std::io::Write for Hasher {
    #[inline]
    fn write(&mut self, input: &[u8]) -> std::io::Result<usize> {
        self.update(input);
        Ok(input.len())
    }

    #[inline]
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// Prepared mode state for repeated BLAKE3 tree and batch operations.
///
/// Wraps `blake3-servil-core`'s `TreeHasher` so [`TreeHasher::hash_many`]
/// accepts `blake3-servil`'s [`Prepared`] batches (`Batch`, `Packed<N>`,
/// `Vec<[u8; N]>`, `Box<[[u8; N]]>`) and [`TreeHasher::root_output`] returns
/// [`OutputReader`] with `Read` and `Seek`.
///
/// # Trait implementations
///
/// - `Clone` prepares an independent tree hasher with the same key, mode
///   and core selection.
#[derive(Clone)]
#[repr(transparent)]
pub struct TreeHasher(blake3_servil_core::throughput::TreeHasher);

impl TreeHasher {
    /// The tree of messages hashed in `mode`.
    #[inline]
    pub fn new(mode: Mode<'_>) -> Self {
        Self(blake3_servil_core::throughput::TreeHasher::new(mode))
    }

    /// Use the calling core's own kernels, not a shared accelerator.
    #[inline]
    pub fn on_this_core(self) -> Self {
        Self(self.0.on_this_core())
    }

    /// Hash `level`'s `index`-th subtree under an already-held [`Sme2Turn`](crate::Sme2Turn).
    #[doc(hidden)]
    #[inline]
    pub fn subtree_cv_under(&self, turn: &crate::Sme2Turn, level: u32, index: u64, input: &[u8]) -> Cv {
        self.0.subtree_cv_under(turn, level, index, input)
    }

    /// The hash of `input`, on the calling thread.
    #[inline]
    pub fn hash(&self, input: &[u8]) -> Hash {
        self.0.hash(input)
    }

    /// The hashes of `batch`'s messages, on the calling thread.
    #[inline]
    pub fn hash_many<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; OUT_LEN]]) {
        self.0.hash_many(&crate::block::whole(batch), out);
    }

    /// The first 16 bytes of each digest in `batch`, on the calling thread.
    #[inline]
    pub fn hash_many_trunc16<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 16]]) {
        self.0.hash_many_trunc16(&crate::block::whole(batch), out);
    }

    /// The first 20 bytes of each digest in `batch`, on the calling thread.
    #[inline]
    pub fn hash_many_trunc20<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 20]]) {
        self.0.hash_many_trunc20(&crate::block::whole(batch), out);
    }

    /// The first 40 bytes of each extended output (`XOF`) in `batch`, on the calling thread.
    #[inline]
    pub fn hash_many_xof40<P: Prepared + ?Sized>(&self, batch: &P, out: &mut [[u8; 40]]) {
        self.0.hash_many_xof40(&crate::block::whole(batch), out);
    }

    /// Fold `out.len()` adjacent 16-byte child pairs into 16-byte parent digests in this mode.
    #[inline]
    pub fn hash_pairs_16_trunc16(&self, prefix: &[u8; 12], start_u: u32, children: &[[u8; 16]], out: &mut [[u8; 16]]) {
        self.0.hash_pairs_16_trunc16(prefix, start_u, children, out);
    }

    /// Fold `out.len()` adjacent 20-byte child pairs into 20-byte parent digests in this mode.
    #[inline]
    pub fn hash_pairs_20_trunc20(&self, prefix: &[u8; 12], start_u: u32, children: &[[u8; 20]], out: &mut [[u8; 20]]) {
        self.0.hash_pairs_20_trunc20(prefix, start_u, children, out);
    }

    /// Hash `out.len()` single-block counter-range messages in this mode.
    #[inline]
    pub fn hash_counter_range(&self, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; OUT_LEN]]) {
        self.0.hash_counter_range(template, counter_word, start, out);
    }

    /// Hash `out.len()` single-block counter-range messages, writing 16-byte truncated digests.
    #[inline]
    pub fn hash_counter_range_trunc16(&self, template: &[u8], counter_word: usize, start: u32, out: &mut [[u8; 16]]) {
        self.0.hash_counter_range_trunc16(template, counter_word, start, out);
    }

    /// Search `count` consecutive single-block counter messages matching `(word0 & mask) == target`.
    #[inline]
    pub fn find_counter_range(
        &self,
        template: &[u8],
        counter_word: usize,
        start: u32,
        count: u64,
        mask: u32,
        target: u32,
        matches: &mut [(u32, [u8; OUT_LEN])],
    ) -> usize {
        self.0.find_counter_range(template, counter_word, start, count, mask, target, matches)
    }

    /// Evaluate `init.len()` fixed-step 32-byte iterated hash chains.
    #[inline]
    pub fn hash_chains_32_trunc16(&self, init: &[[u8; 32]], steps: u32, out: &mut [[u8; 16]]) {
        self.0.hash_chains_32_trunc16(init, steps, out);
    }

    /// Evaluate `init.len()` variable-step 32-byte iterated hash chains.
    #[inline]
    pub fn hash_chains_varlen_32_trunc16(&self, init: &[[u8; 32]], steps: &[u32], out: &mut [[u8; 16]]) {
        self.0.hash_chains_varlen_32_trunc16(init, steps, out);
    }

    /// Evaluate `init.len()` fixed-step 36-byte iterated hash chains.
    #[inline]
    pub fn hash_chains_36_trunc20(&self, init: &[[u8; 36]], steps: u32, out: &mut [[u8; 20]]) {
        self.0.hash_chains_36_trunc20(init, steps, out);
    }

    /// Evaluate `init.len()` variable-step 36-byte iterated hash chains.
    #[inline]
    pub fn hash_chains_varlen_36_trunc20(&self, init: &[[u8; 36]], steps: &[u32], out: &mut [[u8; 20]]) {
        self.0.hash_chains_varlen_36_trunc20(init, steps, out);
    }

    /// Hash a group of independent messages if they fit the fast group path.
    #[doc(hidden)]
    #[inline]
    pub fn try_hash_group<'a>(&self, count: usize, input: impl Fn(usize) -> &'a [u8], output: impl FnMut(usize, [u8; OUT_LEN])) -> bool {
        self.0.try_hash_group(count, input, output)
    }

    /// The hash of each message in `items`, on the calling thread.
    #[inline]
    pub fn hash_each(&self, items: &[(&[Block], usize)], out: &mut [[u8; OUT_LEN]]) {
        self.0.hash_each(items, out);
    }

    /// The chaining value of `level`'s `index`-th subtree.
    #[inline]
    pub fn subtree_cv(&self, level: u32, index: u64, input: &[u8]) -> Cv {
        self.0.subtree_cv(level, index, input)
    }

    /// The chaining values of `level`'s `index`-th subtree's two halves.
    #[inline]
    pub fn subtree_halves(&self, level: u32, index: u64, input: &[u8]) -> [Cv; 2] {
        self.0.subtree_halves(level, index, input)
    }

    /// The chaining value of a message's trailing partial subtree starting at `first_chunk`.
    #[inline]
    pub fn last_cv(&self, first_chunk: u64, input: &[u8]) -> LastCv {
        self.0.last_cv(first_chunk, input)
    }

    /// The parent chaining value of two adjacent sibling subtrees.
    #[inline]
    pub fn parent_cv(&self, left: &Cv, right: &Cv) -> Cv {
        self.0.parent_cv(left, right)
    }

    /// The parent chaining value of a whole subtree and a trailing partial subtree.
    #[inline]
    pub fn last_parent_cv(&self, left: &Cv, right: &LastCv) -> LastCv {
        self.0.last_parent_cv(left, right)
    }

    /// Hash pairs of adjacent sibling chaining values in parallel on the calling thread.
    #[inline]
    pub fn parent_cvs(&self, children: &[Cv], out: &mut [Cv]) {
        self.0.parent_cvs(children, out);
    }

    /// The root hash from a message's left and right top-level chaining values.
    #[inline]
    pub fn root_hash(&self, left: &Cv, right: &LastCv, len: u64) -> Hash {
        self.0.root_hash(left, right, len)
    }

    /// Extended root output from a message's left and right top-level chaining values.
    #[inline]
    pub fn root_output(&self, left: &Cv, right: &LastCv, len: u64) -> OutputReader {
        OutputReader::from_core(self.0.root_output(left, right, len))
    }
}
