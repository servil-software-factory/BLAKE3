//! Helper functions for efficient `std::io` reading into a [`Hasher`](crate::convenience::Hasher).

use std::io;

pub(crate) fn copy_wide(mut reader: impl io::Read, hasher: &mut crate::convenience::Hasher) -> io::Result<()> {
    // Use an 8 KiB stack buffer for the first read (zero heap allocation for
    // small readers while staying comfortably inside `blake3-servil`'s 16 KiB
    // per-frame stack budget). If the reader fills 8 KiB, promote to a 1 MiB
    // heap buffer so large streams hash whole 1 MiB subtrees (avoiding SME2's
    // slow state between 64 KiB reads on Apple M4/M6). Every byte read is
    // hashed before returning an error so a retrying caller loses nothing.
    let mut small = [0u8; 8192];
    let (n, read) = fill(&mut reader, &mut small);
    if n < small.len() || read.is_err() {
        hasher.update(&small[..n]);
        return read;
    }
    let mut buffer = std::vec![0u8; 1 << 20];
    buffer[..n].copy_from_slice(&small);
    let mut start = n;
    loop {
        let (filled, read) = fill(&mut reader, &mut buffer[start..]);
        let n = start + filled;
        hasher.update(&buffer[..n]);
        read?;
        if n < buffer.len() {
            return Ok(());
        }
        // The loop's variant: a pass that goes on filled the buffer, so it
        // read at least one byte; the reader has that many fewer.
        assert!(filled > 0, "a full buffer with nothing read");
        start = 0;
    }
}

/// Read into `buffer` until it is full, the reader ends, or it fails: the
/// bytes read, and the error if it failed.
fn fill(reader: &mut impl io::Read, buffer: &mut [u8]) -> (usize, io::Result<()>) {
    let mut filled = 0;
    while filled < buffer.len() {
        match reader.read(&mut buffer[filled..]) {
            Ok(0) => break,
            Ok(n) => {
                assert!(n <= buffer.len() - filled, "Read returned {n} bytes for a {}-byte slice", buffer.len() - filled);
                filled += n;
            }
            // see test_update_reader_interrupted
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return (filled, Err(e)),
        }
    }
    (filled, Ok(()))
}

#[cfg(test)]
mod test {
    use super::*;

    struct LyingReader {
        calls: usize,
    }
    impl io::Read for LyingReader {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            self.calls += 1;
            match self.calls {
                1 => {
                    buf[0] = b'a';
                    Ok(1)
                }
                2 => Ok(usize::MAX),
                _ => Ok(0),
            }
        }
    }

    #[test]
    #[should_panic(expected = "Read returned")]
    fn fill_refuses_a_read_past_the_buffer() {
        let mut buf = [0u8; 16];
        let _ = fill(&mut LyingReader { calls: 0 }, &mut buf);
    }

    #[test]
    fn test_update_reader_keeps_every_byte_across_errors() {
        crate::initialize();
        let data: Vec<u8> = (0..100_000usize).map(|i| (i * 31) as u8).collect();
        struct FlakyReader<'a> {
            rest: &'a [u8],
            step: usize,
        }
        impl io::Read for FlakyReader<'_> {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                self.step += 1;
                if self.step % 3 == 0 {
                    return Err(io::Error::new(io::ErrorKind::WouldBlock, "try again"));
                }
                let take = self.rest.len().min(buf.len()).min(1500);
                buf[..take].copy_from_slice(&self.rest[..take]);
                self.rest = &self.rest[take..];
                Ok(take)
            }
        }
        let mut reader = FlakyReader { rest: &data, step: 0 };
        let mut hasher = crate::convenience::Hasher::new(crate::Mode::Plain, None);
        while let Err(e) = hasher.update_reader(&mut reader) {
            assert_eq!(e.kind(), io::ErrorKind::WouldBlock);
        }
        assert_eq!(hasher.finalize(), crate::convenience::hash(&data));
    }

    #[test]
    fn test_update_reader_interrupted() -> io::Result<()> {
        crate::initialize();
        struct InterruptReader<'a> {
            rest: &'a [u8],
            interrupted: bool,
        }
        impl io::Read for InterruptReader<'_> {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                if !self.interrupted {
                    self.interrupted = true;
                    return Err(io::Error::new(io::ErrorKind::Interrupted, "interrupted"));
                }
                let take = self.rest.len().min(buf.len());
                buf[..take].copy_from_slice(&self.rest[..take]);
                self.rest = &self.rest[take..];
                Ok(take)
            }
        }
        let data = b"interrupted read keeps going";
        let mut reader = InterruptReader { rest: data, interrupted: false };
        let mut hasher = crate::convenience::Hasher::new(crate::Mode::Plain, None);
        hasher.update_reader(&mut reader)?;
        assert_eq!(hasher.finalize(), crate::convenience::hash(data));
        Ok(())
    }
}
