//! `std`-enabled wrappers around `blake3-servil-core`'s `#![no_std]` types:
//! [`OutputReader`] (`std::io::Read` + `Seek`) and [`Hasher`]
//! (`update_reader` + `std::io::Write`).

use core::cmp;
use core::fmt;

use crate::{Hash, Mode};

/// An incremental reader for extended output, returned by
/// [`Hasher::finalize_xof`](crate::convenience::Hasher::finalize_xof).
///
/// Shorter BLAKE3 outputs are prefixes of longer ones, and explicitly
/// requesting a short output is equivalent to truncating the default-length
/// output.
///
/// # Trait implementations
///
/// - `AsMut` borrows the inner `blake3_servil_core::OutputReader` mutably
///   without copying (`#[repr(transparent)]`).
/// - `AsRef` borrows the inner `blake3_servil_core::OutputReader` without
///   copying (`#[repr(transparent)]`).
/// - `Clone` reads the same output from the same position, with an
///   independent cursor.
/// - `Debug` reports the position without disclosing the output or key.
/// - `From` converts zero-cost between `OutputReader` and
///   `blake3_servil_core::OutputReader`.
/// - `Read` advances by the bytes returned, stopping at position `u64::MAX`.
/// - `Seek` moves within the same output, clamping past its end and refusing
///   negative positions and seeks relative to the end.
#[derive(Clone)]
#[repr(transparent)]
pub struct OutputReader(blake3_servil_core::OutputReader);

impl From<blake3_servil_core::OutputReader> for OutputReader {
    #[inline(always)]
    fn from(inner: blake3_servil_core::OutputReader) -> Self {
        Self(inner)
    }
}

impl From<OutputReader> for blake3_servil_core::OutputReader {
    #[inline(always)]
    fn from(reader: OutputReader) -> Self {
        reader.0
    }
}

impl AsRef<blake3_servil_core::OutputReader> for OutputReader {
    #[inline(always)]
    fn as_ref(&self) -> &blake3_servil_core::OutputReader {
        &self.0
    }
}

impl AsMut<blake3_servil_core::OutputReader> for OutputReader {
    #[inline(always)]
    fn as_mut(&mut self) -> &mut blake3_servil_core::OutputReader {
        &mut self.0
    }
}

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
/// - `AsMut` borrows the inner `blake3_servil_core::convenience::Hasher`
///   mutably without copying (`#[repr(transparent)]`).
/// - `AsRef` borrows the inner `blake3_servil_core::convenience::Hasher`
///   without copying (`#[repr(transparent)]`).
/// - `Clone` copies the hashing state (26 KiB: the key, the tree so far and
///   up to the last 16 KiB of the message's bytes), so both hashers go on
///   with the same message, each alone; nothing wipes either copy when it
///   is dropped.
/// - `Debug` shows the mode flags and platform, keeping the key and message
///   private.
/// - `From` converts zero-cost between `Hasher` and
///   `blake3_servil_core::convenience::Hasher` (for example, wrapping
///   `TreeHasher::hasher` or interoperating with `#![no_std]` libraries).
/// - `Write` feeds every written byte in order; flushing leaves the message
///   unchanged.
#[derive(Clone)]
#[repr(transparent)]
pub struct Hasher(blake3_servil_core::convenience::Hasher);

impl From<blake3_servil_core::convenience::Hasher> for Hasher {
    #[inline(always)]
    fn from(inner: blake3_servil_core::convenience::Hasher) -> Self {
        Self(inner)
    }
}

impl From<Hasher> for blake3_servil_core::convenience::Hasher {
    #[inline(always)]
    fn from(hasher: Hasher) -> Self {
        hasher.0
    }
}

impl AsRef<blake3_servil_core::convenience::Hasher> for Hasher {
    #[inline(always)]
    fn as_ref(&self) -> &blake3_servil_core::convenience::Hasher {
        &self.0
    }
}

impl AsMut<blake3_servil_core::convenience::Hasher> for Hasher {
    #[inline(always)]
    fn as_mut(&mut self) -> &mut blake3_servil_core::convenience::Hasher {
        &mut self.0
    }
}

impl Hasher {
    /// Start hashing a message in `mode`, on the calling thread.
    #[inline(always)]
    pub fn new(mode: Mode<'_>) -> Self {
        Self(blake3_servil_core::convenience::Hasher::new(mode))
    }

    /// Keep this `Hasher`'s updates and finalization on the calling core's own
    /// SIMD kernels (avoiding shared SME2 matrix contention on Apple M4/M6 or
    /// AArch64 SME2 hosts, matching `TreeHasher::on_this_core`).
    #[inline]
    pub fn on_this_core(self) -> Self {
        Self(self.0.on_this_core())
    }

    /// Add the message's next piece, of any length, on the calling thread.
    #[inline]
    pub fn update(&mut self, input: &[u8]) -> &mut Self {
        self.0.update(input);
        self
    }

    #[inline]
    pub(crate) fn update_with_internal(
        &mut self,
        input: &[u8],
        min_len: usize,
        halves: &dyn Fn(&blake3_servil_core::throughput::TreeHasher, u32, u64, &[u8]) -> [blake3_servil_core::throughput::Cv; 2],
    ) -> &mut Self {
        blake3_servil_core::__private::hasher_update_with(&mut self.0, input, min_len, halves);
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
    /// When `length_hint` is `Some(n)` with `n >= 8 KiB`, sizes the read
    /// buffer directly for the hinted length (rounded up to the next 4 KiB
    /// page — `(n / 4096 + 1) * 4096` — so a single read reaches EOF without a
    /// second syscall, aligned to 16 KiB multiples above 64 KiB and capped at
    /// 256 KiB on non-AArch64 and 1 MiB on AArch64 for SME2, growing up to the
    /// unhinted cap if the stream exceeds a low hint). With `None` or `< 8 KiB`,
    /// starts on an 8 KiB stack buffer and promotes progressively (`64 KiB`,
    /// up to `1 MiB` on AArch64). Every byte read is hashed before returning
    /// an error.
    pub fn update_reader(&mut self, reader: impl std::io::Read, length_hint: Option<u64>) -> std::io::Result<&mut Self> {
        // Trigger core entry precondition checks before touching the reader, matching `update`.
        self.0.update(&[]);
        crate::io::copy_wide(reader, self, length_hint)?;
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Cursor, Read, Seek, SeekFrom, Write};

    #[test]
    fn core_wrapper_interop_roundtrip_and_tree_hasher() {
        crate::initialize();
        let tree = crate::throughput::TreeHasher::new(Mode::DeriveKey("wrapper-interop"));
        let mut h: Hasher = tree.hasher().into();
        h.write_all(b"hello ").unwrap();
        h.update_reader(Cursor::new(b"world"), None).unwrap();
        let core_ref: &blake3_servil_core::convenience::Hasher = h.as_ref();
        assert_eq!(core_ref.finalize(), tree.hash(b"hello world"));
        h.as_mut().update(b"!");
        let core_owned: blake3_servil_core::convenience::Hasher = h.into();
        let want = tree.hash(b"hello world!");
        assert_eq!(core_owned.finalize(), want);

        let mut reader: OutputReader = core_owned.finalize_xof().into();
        let mut buf = [0u8; 32];
        reader.read_exact(&mut buf).unwrap();
        assert_eq!(buf, *want.as_bytes());
        reader.seek(SeekFrom::Start(0)).unwrap();
        assert_eq!(reader.as_ref().position(), 0);
        reader.as_mut().set_position(16);
        let core_reader: blake3_servil_core::OutputReader = reader.into();
        assert_eq!(core_reader.position(), 16);
    }
}
