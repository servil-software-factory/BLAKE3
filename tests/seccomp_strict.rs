//! Post-`initialize()` strict-seccomp verification under Linux `SECCOMP_MODE_STRICT`.
//!
//! Enforces the eager-`initialize()` contract at the Linux kernel boundary:
//! after `blake3_servil_core::initialize()` completes, a forked child enters
//! `SECCOMP_MODE_STRICT` (permitting only `read`, `write`, `SYS_exit`, and
//! `sigreturn`; any forbidden syscall — `mmap`, `munmap`, `prctl`,
//! `riscv_hwprobe`, `brk`, `open`, `getpid`, etc. — kills the process
//! immediately with `SIGKILL`) and exercises every public hashing API in
//! `blake3-servil-core`. Together with `test_post_initialize_hashing_never_reprobes`
//! (zero post-init feature probing) and `threads/tests/allocations.rs` (zero
//! heap allocations), this guards against post-init OS/allocator regressions.
//!
//! `post_initialize_all_core_apis_deterministic_smoke` runs on every target
//! (including macOS, Windows, FreeBSD, Docker, and emulators); on native Linux
//! runners, `linux_seccomp::post_initialize_hashing_makes_zero_syscalls_under_seccomp_strict`
//! additionally enforces `SECCOMP_MODE_STRICT` with a causal `SIGKILL` control.

use blake3_servil_core::{
    Hash, Mode,
    convenience::{Hasher, hash, hash_with, hash_xof},
    throughput::{
        Batch, Block, Blocks, Compressor, MerklePaths, TreeHasher, context_key, finalize_each, hash_blocks, hash_each, hash_many, hash_many_keyed_one,
        update_each,
    },
};

struct Scratch {
    buf_256k: Vec<u8>,
    blocks_storage: Vec<Block>,
    batch_storage: Vec<Block>,
    each_blocks: [Vec<Block>; 3],
    in16: [[u8; 16]; 17],
    in32: [[u8; 32]; 17],
    in64: [[u8; 64]; 17],
    counters: [u64; 17],
    keys_seq: [[u8; 32]; 17],
    chain_leaves: [[u8; 16]; 16],
    merkle_records: [[u8; 16]; 8 * 4],
    merkle_indices: [u32; 8],
    merkle_bases: [u64; 8],
    hashers: Box<[Hasher; 4]>,
    inc_hasher: Box<Hasher>,
    tree_hasher_buf: Box<Hasher>,
}

impl Scratch {
    fn new() -> Self {
        let mut buf_256k = vec![0u8; 256 * 1024];
        for (i, b) in buf_256k.iter_mut().enumerate() {
            *b = ((i * 131 + 17) % 251) as u8;
        }
        let mut blocks_storage = vec![Block::ZERO; 64];
        Block::bytes_mut(&mut blocks_storage)[..3000].copy_from_slice(&buf_256k[..3000]);
        let batch_storage = vec![Block::ZERO; 3 * 32];
        let mut each_blocks = [vec![Block::ZERO; 1], vec![Block::ZERO; 32], vec![Block::ZERO; 64]];
        Block::bytes_mut(&mut each_blocks[0])[..37].copy_from_slice(&buf_256k[..37]);
        Block::bytes_mut(&mut each_blocks[1])[..2000].copy_from_slice(&buf_256k[100..2100]);
        Block::bytes_mut(&mut each_blocks[2])[..4000].copy_from_slice(&buf_256k[200..4200]);

        let in16 = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(7) + j) as u8));
        let in32 = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(11) + j) as u8));
        let in64 = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(13) + j) as u8));
        let counters = core::array::from_fn(|i| (i as u64).wrapping_mul(17) + 3);
        let keys_seq = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(19) + j) as u8));
        let chain_leaves = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(23) + j) as u8));
        let merkle_records = core::array::from_fn(|i| core::array::from_fn(|j| (i.wrapping_mul(29) + j) as u8));
        let merkle_indices = core::array::from_fn(|i| i as u32);
        let merkle_bases = core::array::from_fn(|i| (i as u64).wrapping_mul(100) + 7);
        // Construct only Plain/Keyed hashers before fork so ZERO hashing runs
        // before entering `SECCOMP_MODE_STRICT` (even `Mode::DeriveKey` runs cold).
        let hashers =
            Box::new([Hasher::new(Mode::Plain), Hasher::new(Mode::Keyed(&[0x42; 32])), Hasher::new(Mode::Plain), Hasher::new(Mode::Plain).on_this_core()]);
        let inc_hasher = Box::new(Hasher::new(Mode::Plain));
        let tree_hasher_buf = Box::new(Hasher::new(Mode::Plain));
        Self {
            buf_256k,
            blocks_storage,
            batch_storage,
            each_blocks,
            in16,
            in32,
            in64,
            counters,
            keys_seq,
            chain_leaves,
            merkle_records,
            merkle_indices,
            merkle_bases,
            hashers,
            inc_hasher,
            tree_hasher_buf,
        }
    }
}

/// Exercise every public hashing API in `blake3-servil-core` without heap
/// allocation and fold all outputs into a single deterministic digest.
fn run_all_core_apis_digest(s: &mut Scratch) -> Hash {
    let key = [0xA5u8; 32];
    let ctx = "blake3-servil seccomp strict context";
    let prepared_ctx = context_key(ctx);
    let mut acc = Hasher::new(Mode::Plain);

    // 1. convenience::{hash, hash_with, hash_xof} + OutputReader (incl. >= 2 KiB XOF & 256 KiB flat walk)
    for len in [0usize, 64, 1024, 32 * 1024, 128 * 1024, 256 * 1024] {
        acc.update(hash(&s.buf_256k[..len]).as_bytes());
    }
    acc.update(hash_with(Mode::Plain, &s.buf_256k[..4096]).as_bytes());
    acc.update(hash_with(Mode::Keyed(&key), &s.buf_256k[..4096]).as_bytes());
    acc.update(hash_with(Mode::DeriveKey(ctx), &s.buf_256k[..4096]).as_bytes());
    acc.update(hash_with(Mode::DeriveKeyWith(&prepared_ctx), &s.buf_256k[..4096]).as_bytes());

    let mut xof_reader = hash_xof(Mode::Plain, &s.buf_256k[..2050]);
    xof_reader.set_position(37);
    assert_eq!(xof_reader.position(), 37);
    let mut xof_seek = [0u8; 2048];
    xof_reader.fill(&mut xof_seek);
    acc.update(&xof_seek);

    // 2. convenience::Hasher
    *s.inc_hasher = Hasher::new(Mode::Plain);
    s.inc_hasher.update(&s.buf_256k[..333]);
    s.inc_hasher.update(&s.buf_256k[333..35_000]);
    acc.update(s.inc_hasher.finalize().as_bytes());
    let mut inc_xof = [0u8; 128];
    s.inc_hasher.finalize_xof().fill(&mut inc_xof);
    acc.update(&inc_xof);

    // 3. throughput::{hash_blocks, hash_many, hash_many_keyed_one} + Batch
    let blocks = Blocks::from_mut(&mut s.blocks_storage, 3000);
    acc.update(hash_blocks(Mode::Plain, blocks).as_bytes());

    let mut many_out = [[0u8; 32]; 17];
    hash_many(Mode::Plain, &s.in16[..], &mut many_out);
    acc.update(many_out.as_flattened());
    hash_many(Mode::Keyed(&key), &s.in32[..], &mut many_out);
    acc.update(many_out.as_flattened());
    hash_many(Mode::DeriveKeyWith(&prepared_ctx), &s.in64[..], &mut many_out);
    acc.update(many_out.as_flattened());

    let batch = Batch::from_blocks_with(&mut s.batch_storage, 2000, |i, dst| {
        dst.copy_from_slice(&s.buf_256k[i * 100..][..2000]);
    });
    let mut batch_out = [[0u8; 32]; 3];
    hash_many(Mode::Plain, &batch, &mut batch_out);
    acc.update(batch_out.as_flattened());

    let mut keyed_out = [[0u8; 32]; 9];
    hash_many_keyed_one(&s.keys_seq[..9], &s.in16[0], &mut keyed_out);
    acc.update(keyed_out.as_flattened());
    hash_many_keyed_one(&s.keys_seq[..9], &s.in32[0], &mut keyed_out);
    acc.update(keyed_out.as_flattened());
    hash_many_keyed_one(&s.keys_seq[..9], &s.in64[0], &mut keyed_out);
    acc.update(keyed_out.as_flattened());

    // 4. throughput::Compressor (full & trunc16, chains & Merkle paths)
    let comp = Compressor::new(Mode::Keyed(&key));
    acc.update(comp.compress_at(&s.in64[0], 9).as_bytes());
    acc.update(&comp.compress_at_16(&s.in64[0], 9));
    let mut comp_many = [[0u8; 32]; 17];
    let mut comp_many16 = [[0u8; 16]; 17];
    comp.compress_many_at(&s.in64, &s.counters, &mut comp_many);
    acc.update(comp_many.as_flattened());
    comp.compress_many_at(&s.in64, &s.counters, &mut comp_many16);
    acc.update(comp_many16.as_flattened());
    comp.compress_many_32_sequential(&s.keys_seq, 100, &mut comp_many);
    acc.update(comp_many.as_flattened());
    comp.compress_many_32_sequential(&s.keys_seq, 100, &mut comp_many16);
    acc.update(comp_many16.as_flattened());
    comp.compress_counter_range(&s.in32[0], 40, &mut comp_many);
    acc.update(comp_many.as_flattened());
    comp.compress_counter_range(&s.in32[0], 40, &mut comp_many16);
    acc.update(comp_many16.as_flattened());
    let mut chain_out = [[0u8; 16]; 16];
    comp.compress_chains_16(&s.chain_leaves, &s.counters[..16], 4, &mut chain_out);
    acc.update(chain_out.as_flattened());
    comp.compress_chains_16_strided(&s.chain_leaves, 5, 2, 4, &mut chain_out);
    acc.update(chain_out.as_flattened());
    acc.update(&comp.compress_merkle_path_16(&s.merkle_records[0], &s.merkle_records[1..4], 3, 7, 1));
    let mut merkle_out = [[0u8; 16]; 8];
    comp.on_this_core().compress_merkle_paths_16(MerklePaths::from_nodes(&s.merkle_records, 4, 3, &s.merkle_indices, &s.merkle_bases, 1), &mut merkle_out);
    acc.update(merkle_out.as_flattened());

    // 5. throughput::TreeHasher
    let tree = TreeHasher::new(Mode::Plain);
    acc.update(tree.hash(&s.buf_256k[..40_000]).as_bytes());
    let parts = [&s.buf_256k[..500], &s.buf_256k[500..2500], &s.buf_256k[2500..40_000]];
    acc.update(tree.clone().on_this_core().hash_slices(&parts).as_bytes());
    tree.hash_many(&s.in32[..], &mut many_out);
    acc.update(many_out.as_flattened());
    *s.tree_hasher_buf = tree.hasher();
    s.tree_hasher_buf.update(&s.buf_256k[..2048]);
    acc.update(s.tree_hasher_buf.finalize().as_bytes());
    acc.update(tree.compressor().compress_at(&s.in64[0], 0).as_bytes());

    let c0 = tree.subtree_cv(0, 0, &s.buf_256k[..1024]);
    let c1 = tree.subtree_cv(0, 1, &s.buf_256k[1024..2048]);
    let _p0 = tree.parent_cv(&c0, &c1);
    let mut parents_buf = [core::mem::MaybeUninit::uninit(); 1];
    let parents = tree.parent_cvs(&[c0, c1], &mut parents_buf);
    let c2 = tree.subtree_cv(0, 2, &s.buf_256k[2048..3072]);
    let last3 = tree.last_cv(3, &s.buf_256k[3072..3500]);
    let right_last = tree.last_parent_cv(&c2, &last3);
    acc.update(tree.root_hash(&parents[0], &right_last, 3500).as_bytes());

    // 6. throughput::{update_each, finalize_each, hash_each}
    s.hashers[0] = Hasher::new(Mode::Plain);
    s.hashers[1] = Hasher::new(Mode::Keyed(&[0x42; 32]));
    s.hashers[2] = Hasher::new(Mode::DeriveKey("seccomp-test-ctx"));
    s.hashers[3] = Hasher::new(Mode::Plain).on_this_core();
    update_each(
        &mut *s.hashers,
        &[(0, &s.buf_256k[..500]), (1, &s.buf_256k[..33_000]), (2, &s.buf_256k[..2_500]), (3, &s.buf_256k[..40_000]), (0, &s.buf_256k[500..1_200])],
    );
    let mut each_out = [[0u8; 32]; 4];
    let [h0, h1, h2, h3] = &mut *s.hashers;
    finalize_each(&mut [h0, h1, h2, h3], &mut each_out);
    acc.update(each_out.as_flattened());

    let [b0, b1, b2] = &mut s.each_blocks;
    let items = [Blocks::from_mut(b0, 37), Blocks::from_mut(b1, 2000), Blocks::from_mut(b2, 4000)];
    let mut hash_each_out = [[0u8; 32]; 3];
    hash_each(Mode::Plain, &items, &mut hash_each_out);
    acc.update(hash_each_out.as_flattened());
    tree.hash_each(&items, &mut hash_each_out);
    acc.update(hash_each_out.as_flattened());

    acc.finalize()
}

#[cfg(target_os = "linux")]
mod linux_seccomp {
    use super::*;

    const CHILD_PRCTL_FAILED: libc::c_long = 99;

    fn raw_exit(code: libc::c_long) -> ! {
        // Under `SECCOMP_MODE_STRICT`, glibc's `_exit()` invokes `SYS_exit_group`
        // which is forbidden; `SYS_exit` is the allowed thread-termination syscall.
        // Sound: `SYS_exit` terminates the calling thread unconditionally and never returns.
        unsafe {
            libc::syscall(libc::SYS_exit, code);
            core::hint::unreachable_unchecked()
        }
    }

    fn write_all_raw(fd: libc::c_int, bytes: &[u8]) -> bool {
        let mut off = 0;
        while off < bytes.len() {
            // Sound: `bytes[off..]` is valid readable memory; `write` is permitted by `SECCOMP_MODE_STRICT`.
            let n = unsafe { libc::write(fd, bytes[off..].as_ptr().cast(), bytes.len() - off) };
            if n <= 0 {
                return false;
            }
            off += n as usize;
        }
        true
    }

    fn run_in_forked_seccomp(child_fn: impl FnOnce() -> libc::c_long) -> libc::c_int {
        // Sound: integration test runs single-threaded under nextest; child uses only
        // pure computation + raw syscalls (`prctl`, `write`, `SYS_exit`) and never returns to harness.
        let pid = unsafe { libc::fork() };
        assert!(pid >= 0, "fork failed");
        if pid == 0 {
            // Sound: `prctl(PR_SET_SECCOMP, SECCOMP_MODE_STRICT, 0, 0, 0)` takes no pointers.
            let rc = unsafe {
                libc::prctl(libc::PR_SET_SECCOMP, libc::SECCOMP_MODE_STRICT as libc::c_ulong, 0 as libc::c_ulong, 0 as libc::c_ulong, 0 as libc::c_ulong)
            };
            if rc != 0 {
                raw_exit(CHILD_PRCTL_FAILED);
            }
            let code = child_fn();
            raw_exit(code);
        }
        let mut status: libc::c_int = 0;
        // Sound: `pid > 0` is our child and `status` is valid writable storage.
        let got = unsafe { libc::waitpid(pid, &mut status, 0) };
        assert_eq!(got, pid, "waitpid failed");
        status
    }

    #[test]
    fn post_initialize_hashing_makes_zero_syscalls_under_seccomp_strict() {
        if std::env::var_os("BLAKE3_EMULATED").is_some_and(|v| !v.is_empty() && v != "0") {
            // Under user-mode emulators (QEMU TCG / Intel SDE Pin), enabling host
            // SECCOMP_MODE_STRICT kills the emulator's own JIT/instrumentation
            // syscalls (mmap/mprotect/futex). Native Linux CI jobs run without
            // BLAKE3_EMULATED and enforce SECCOMP_MODE_STRICT unconditionally;
            // emulated runs still execute `post_initialize_all_core_apis_deterministic_smoke`.
            return;
        }
        blake3_servil_core::initialize();
        let mut scratch = Scratch::new();

        // 1. Causal negative control: verify `SECCOMP_MODE_STRICT` genuinely kills
        //    a forbidden syscall (`SYS_getpid`) with `SIGKILL` on this kernel.
        let neg_status = run_in_forked_seccomp(|| {
            // Sound: raw syscall intended to be killed by SECCOMP_MODE_STRICT.
            unsafe {
                let _ = libc::syscall(libc::SYS_getpid);
            }
            42
        });
        assert!(
            libc::WIFSIGNALED(neg_status) && libc::WTERMSIG(neg_status) == libc::SIGKILL,
            "SECCOMP_MODE_STRICT negative control must be killed by SIGKILL, got status {neg_status:#x}"
        );

        // 2. Cold positive test: fork BEFORE hashing any message in the parent
        //    so any lazy post-init syscall (probe, mmap, pthread_key) during
        //    hashing would fire inside `SECCOMP_MODE_STRICT` and kill the child
        //    with `SIGKILL`.
        let mut pipe_fds = [0 as libc::c_int; 2];
        // Sound: `pipe_fds` is writable `[c_int; 2]`.
        assert_eq!(unsafe { libc::pipe(pipe_fds.as_mut_ptr()) }, 0, "pipe failed");
        let (rd_fd, wr_fd) = (pipe_fds[0], pipe_fds[1]);
        let pos_status = run_in_forked_seccomp(|| {
            let summary = run_all_core_apis_digest(&mut scratch);
            if write_all_raw(wr_fd, summary.as_bytes()) { 0 } else { 2 }
        });
        // Sound: `wr_fd` is our open pipe write end.
        unsafe { libc::close(wr_fd) };
        let mut child_digest = [0u8; 32];
        let mut off = 0;
        while off < 32 {
            // Sound: `rd_fd` is our open pipe read end and `child_digest[off..]` is valid writable memory.
            let n = unsafe { libc::read(rd_fd, child_digest[off..].as_mut_ptr().cast(), 32 - off) };
            if n <= 0 {
                break;
            }
            off += n as usize;
        }
        // Sound: `rd_fd` is our open pipe read end.
        unsafe { libc::close(rd_fd) };
        assert!(
            libc::WIFEXITED(pos_status) && libc::WEXITSTATUS(pos_status) == 0,
            "cold post-initialize hashing failed under SECCOMP_MODE_STRICT (status={pos_status:#x}, signaled={}, sig={})",
            libc::WIFSIGNALED(pos_status),
            if libc::WIFSIGNALED(pos_status) { libc::WTERMSIG(pos_status) } else { 0 },
        );
        assert_eq!(off, 32, "expected 32-byte digest from seccomp child, got {off}");

        // Verify the cold seccomp child's results match normal post-init execution byte-for-byte.
        let expected = run_all_core_apis_digest(&mut scratch);
        assert_eq!(&child_digest, expected.as_bytes(), "seccomp child outputs diverged from reference");
    }
}

#[test]
fn post_initialize_all_core_apis_deterministic_smoke() {
    blake3_servil_core::initialize();
    let mut scratch = Scratch::new();
    let a = run_all_core_apis_digest(&mut scratch);
    let b = run_all_core_apis_digest(&mut scratch);
    assert_eq!(a, b);
}
