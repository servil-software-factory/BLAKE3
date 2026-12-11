//! `std`-enabled wrappers around `blake3-servil-core`'s `#![no_std]` types:
//! [`OutputReader`] (`std::io::Read` + `Seek`), [`Hasher`] (`update_reader` +
//! `std::io::Write`), and [`TreeHasher`] (accepting `blake3-servil`'s
//! [`Prepared`](crate::throughput::Prepared) batches and returning
//! [`OutputReader`]).

use core::cmp;
use core::fmt;

use crate::throughput::{Cv, LastCv};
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
    /// When `length_hint` was supplied to [`Hasher::new`], sizes the read
    /// buffer directly for the hinted length (zero-allocation 8 KiB stack
    /// buffer under 8 KiB, exact page-rounded heap buffer from 8 KiB upward,
    /// capped at 64 KiB on non-AArch64 and 1 MiB on AArch64 for SME2, growing
    /// up to that cap if the stream exceeds a low hint). Without a hint,
    /// starts on the 8 KiB stack buffer and promotes progressively (`64 KiB`,
    /// up to `1 MiB` on AArch64). Every byte read is hashed before returning
    /// an error.
    pub fn update_reader(&mut self, reader: impl std::io::Read) -> std::io::Result<&mut Self> {
        // Trigger poison check before touching the reader, matching `update`.
        self.0.update(&[]);
        crate::io::copy_wide(reader, self)?;
        Ok(self)
    }

    #[inline(always)]
    pub(crate) fn length_hint(&self) -> Option<u64> {
        blake3_servil_core::__private::hasher_length_hint(&self.0)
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
/// Wraps `blake3-servil-core`'s `TreeHasher` and dereferences to it for all
/// single-threaded tree, batch, pairs, Merkle-path, counter-range, and chain
/// operations, overriding [`TreeHasher::root_output`] so extended output
/// returns `blake3-servil`'s [`OutputReader`] (`std::io::Read` + `Seek`).
///
/// # Trait implementations
///
/// - `Clone` prepares an independent tree hasher with the same key, mode
///   and core selection.
/// - `Deref` borrows the underlying `blake3-servil-core` `TreeHasher` for
///   every single-threaded hashing and tree operation (`root_output` is
///   overridden on `TreeHasher` to return `blake3-servil`'s `OutputReader`).
#[derive(Clone)]
#[repr(transparent)]
pub struct TreeHasher(blake3_servil_core::throughput::TreeHasher);

impl core::ops::Deref for TreeHasher {
    type Target = blake3_servil_core::throughput::TreeHasher;

    #[inline]
    fn deref(&self) -> &Self::Target {
        &self.0
    }
}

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
    #[inline]
    pub(crate) fn subtree_cv_under(&self, turn: &crate::Sme2Turn, level: u32, index: u64, input: &[u8]) -> Cv {
        blake3_servil_core::__private::tree_subtree_cv_under(&self.0, turn, level, index, input)
    }

    /// Hash a group of independent messages if they fit the fast group path.
    #[inline]
    pub(crate) fn try_hash_group<'a>(&self, count: usize, input: impl Fn(usize) -> &'a [u8], output: impl FnMut(usize, [u8; OUT_LEN])) -> bool {
        blake3_servil_core::__private::tree_try_hash_group(&self.0, count, input, output)
    }

    /// Extended root output from a message's left and right top-level chaining values.
    #[inline]
    pub fn root_output(&self, left: &Cv, right: &LastCv, len: u64) -> OutputReader {
        OutputReader::from_core(self.0.root_output(left, right, len))
    }
}
