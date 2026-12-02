//! Probe: AArch64 1025..=2047 B (pair(k2) vs q1 vs q1_zc vs serial c1) +
//! 2.5..3.8 KiB (q2/q3 zero-copy partial) on Apple M6 (P-core + E-core, hot + cold).
use std::hint::black_box;
use std::time::Instant;

use blake3_servil_core::{CHUNK_LEN, Mode, convenience, throughput::TreeHasher};

const BLOCK_LEN: usize = 64;
const CHUNK_START: u8 = 1 << 0;
const CHUNK_END: u8 = 1 << 1;
const PARENT: u8 = 1 << 2;
const ROOT: u8 = 1 << 3;
const IV: [u32; 8] = [
    0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
    0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19,
];

#[cfg(target_arch = "aarch64")]
unsafe extern "C" {
    fn blake3_servil_hybrid_c1(input: *const u8, blocks: u64, key: *const u32, counter: u64, packed_flags: u64, out: *mut u8, last: *const u8);
    fn blake3_servil_hybrid_k2(inputs: *const *const u8, blocks: u64, key: *const u32, counter: u64, packed_flags: u64, out: *mut u8);
    fn blake3_servil_hybrid_q1(inputs: *const *const u8, blocks: u64, key: *const u32, counter: u64, packed_flags: u64, out: *mut u8, partial: u64);
    fn blake3_servil_hybrid_q2(inputs: *const *const u8, blocks: u64, key: *const u32, counter: u64, packed_flags: u64, out: *mut u8, partial: u64);
    fn blake3_servil_hybrid_q3(inputs: *const *const u8, blocks: u64, key: *const u32, counter: u64, packed_flags: u64, out: *mut u8, partial: u64);
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
fn parent_root(cvs: &[u8; 64]) -> [u8; 32] {
    let mut out = [0u8; 32];
    let packed = (PARENT | ROOT) as u64 | (64u64 << 24);
    unsafe { blake3_servil_hybrid_c1(cvs.as_ptr(), 1, IV.as_ptr(), 0, packed, out.as_mut_ptr(), cvs.as_ptr()); }
    out
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_q1_zc(input: &[u8]) -> [u8; 32] {
    let (whole, partial) = input.split_at(CHUNK_LEN);
    let blocks = partial.len().div_ceil(BLOCK_LEN);
    let last_len = partial.len() - (blocks - 1) * BLOCK_LEN;
    let mut buf = core::mem::MaybeUninit::<[u8; CHUNK_LEN]>::uninit();
    let part_ptr = if last_len == BLOCK_LEN {
        partial.as_ptr()
    } else {
        unsafe {
            let p = buf.as_mut_ptr().cast::<u8>();
            core::ptr::copy_nonoverlapping(partial.as_ptr(), p, partial.len());
            core::ptr::write_bytes(p.add(partial.len()), 0, blocks * BLOCK_LEN - partial.len());
            p as *const u8
        }
    };
    let table = [whole.as_ptr(), part_ptr, whole.as_ptr()];
    let mut cvs = [0u8; 96];
    let packed = (CHUNK_START as u64) << 8 | (CHUNK_END as u64) << 16 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_q1(table.as_ptr(), 16, IV.as_ptr(), 0, packed, cvs.as_mut_ptr(), blocks as u64 | (last_len as u64) << 8); }
    parent_root(cvs[..64].try_into().unwrap())
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_pair_k2(input: &[u8]) -> [u8; 32] {
    let (whole, partial) = input.split_at(CHUNK_LEN);
    let paired = partial.len().div_ceil(BLOCK_LEN) - 1;
    let mut halfway = [0u8; 64];
    let table = [whole.as_ptr(), partial.as_ptr()];
    let packed_pair = (CHUNK_START as u64) << 8 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_k2(table.as_ptr(), paired as u64, IV.as_ptr(), 0, packed_pair, halfway.as_mut_ptr()); }
    let mut cvs = [0u8; 64];
    let rest_blocks = 16 - paired;
    let rest_ptr = unsafe { whole.as_ptr().add(paired * BLOCK_LEN) };
    let last_whole = unsafe { whole.as_ptr().add(15 * BLOCK_LEN) };
    let packed_rest = (CHUNK_END as u64) << 16 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_c1(rest_ptr, rest_blocks as u64, halfway.as_ptr().cast::<u32>(), 0, packed_rest, cvs.as_mut_ptr(), last_whole); }
    let last_slice = &partial[paired * BLOCK_LEN..];
    let mut pad = [0u8; BLOCK_LEN];
    let last_ptr = if last_slice.len() == BLOCK_LEN {
        last_slice.as_ptr()
    } else {
        pad[..last_slice.len()].copy_from_slice(last_slice);
        pad.as_ptr()
    };
    let packed_last = (CHUNK_END as u64) | ((last_slice.len() as u64) << 24);
    unsafe { blake3_servil_hybrid_c1(last_ptr, 1, halfway[32..].as_ptr().cast::<u32>(), 1, packed_last, cvs[32..].as_mut_ptr(), last_ptr); }
    parent_root(&cvs)
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_serial_c1(input: &[u8]) -> [u8; 32] {
    let (whole, partial) = input.split_at(CHUNK_LEN);
    let mut cvs = [0u8; 64];
    let packed_w = (CHUNK_START as u64) << 8 | (CHUNK_END as u64) << 16 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_c1(whole.as_ptr(), 16, IV.as_ptr(), 0, packed_w, cvs.as_mut_ptr(), whole[15 * 64..].as_ptr()); }
    let blocks = partial.len().div_ceil(BLOCK_LEN);
    let rem_off = (blocks - 1) * BLOCK_LEN;
    let last_slice = &partial[rem_off..];
    let mut pad = [0u8; BLOCK_LEN];
    let last_ptr = if last_slice.len() == BLOCK_LEN {
        last_slice.as_ptr()
    } else {
        pad[..last_slice.len()].copy_from_slice(last_slice);
        pad.as_ptr()
    };
    let packed_p = (CHUNK_START as u64) << 8 | (CHUNK_END as u64) << 16 | ((last_slice.len() as u64) << 24);
    unsafe { blake3_servil_hybrid_c1(partial.as_ptr(), blocks as u64, IV.as_ptr(), 1, packed_p, cvs[32..].as_mut_ptr(), last_ptr); }
    parent_root(&cvs)
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_q3_zc(input: &[u8]) -> [u8; 32] {
    // 3 whole chunks + partial (e.g. 3839 B)
    let partial = &input[3 * CHUNK_LEN..];
    let blocks = partial.len().div_ceil(BLOCK_LEN);
    let last_len = partial.len() - (blocks - 1) * BLOCK_LEN;
    let mut buf = core::mem::MaybeUninit::<[u8; CHUNK_LEN]>::uninit();
    let part_ptr = if last_len == BLOCK_LEN {
        partial.as_ptr()
    } else {
        unsafe {
            let p = buf.as_mut_ptr().cast::<u8>();
            core::ptr::copy_nonoverlapping(partial.as_ptr(), p, partial.len());
            core::ptr::write_bytes(p.add(partial.len()), 0, blocks * BLOCK_LEN - partial.len());
            p as *const u8
        }
    };
    let table = [input.as_ptr(), unsafe { input.as_ptr().add(CHUNK_LEN) }, unsafe { input.as_ptr().add(2 * CHUNK_LEN) }, part_ptr];
    let mut cvs = [0u8; 128];
    let packed = (CHUNK_START as u64) << 8 | (CHUNK_END as u64) << 16 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_q3(table.as_ptr(), 16, IV.as_ptr(), 0, packed, cvs.as_mut_ptr(), blocks as u64 | (last_len as u64) << 8); }
    // Parent of (cv0,cv1) and (cv2,cv3) -> root
    let mut p_cvs = [0u8; 64];
    let p_packed = (PARENT as u64) | (64u64 << 24);
    unsafe {
        blake3_servil_hybrid_c1(cvs.as_ptr(), 1, IV.as_ptr(), 0, p_packed, p_cvs.as_mut_ptr(), cvs.as_ptr());
        blake3_servil_hybrid_c1(cvs[64..].as_ptr(), 1, IV.as_ptr(), 0, p_packed, p_cvs[32..].as_mut_ptr(), cvs[64..].as_ptr());
    }
    parent_root(&p_cvs)
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_q2_zc(input: &[u8]) -> [u8; 32] {
    let partial = &input[2 * CHUNK_LEN..];
    let blocks = partial.len().div_ceil(BLOCK_LEN);
    let last_len = partial.len() - (blocks - 1) * BLOCK_LEN;
    let mut buf = core::mem::MaybeUninit::<[u8; CHUNK_LEN]>::uninit();
    let part_ptr = if last_len == BLOCK_LEN {
        partial.as_ptr()
    } else {
        unsafe {
            let p = buf.as_mut_ptr().cast::<u8>();
            core::ptr::copy_nonoverlapping(partial.as_ptr(), p, partial.len());
            core::ptr::write_bytes(p.add(partial.len()), 0, blocks * BLOCK_LEN - partial.len());
            p as *const u8
        }
    };
    let table = [input.as_ptr(), unsafe { input.as_ptr().add(CHUNK_LEN) }, part_ptr];
    let mut cvs = [0u8; 96];
    let packed = (CHUNK_START as u64) << 8 | (CHUNK_END as u64) << 16 | (BLOCK_LEN as u64) << 24;
    unsafe { blake3_servil_hybrid_q2(table.as_ptr(), 16, IV.as_ptr(), 0, packed, cvs.as_mut_ptr(), blocks as u64 | (last_len as u64) << 8); }
    let mut p_cvs = [0u8; 64];
    let p_packed = (PARENT as u64) | (64u64 << 24);
    unsafe { blake3_servil_hybrid_c1(cvs.as_ptr(), 1, IV.as_ptr(), 0, p_packed, p_cvs.as_mut_ptr(), cvs.as_ptr()); }
    p_cvs[32..].copy_from_slice(&cvs[64..96]);
    parent_root(&p_cvs)
}

fn bench_hot(mut f: impl FnMut() -> [u8; 32]) -> f64 {
    // 250ms DVFS warmup
    let w = Instant::now();
    while w.elapsed().as_millis() < 20 { black_box(f()); }
    let mut samples = [0.0f64; 9];
    for s in &mut samples {
        let iters = 4000;
        let t0 = Instant::now();
        for _ in 0..iters { black_box(f()); }
        *s = t0.elapsed().as_nanos() as f64 / iters as f64;
    }
    samples.sort_by(|a, b| a.total_cmp(b));
    samples[4]
}

fn bench_cold(trash: &mut [u8], mut f: impl FnMut() -> [u8; 32]) -> f64 {
    let mut samples = [0.0f64; 25];
    for (idx, s) in samples.iter_mut().enumerate() {
        // Thrash L1/L2 data cache
        let mut acc = idx as u8;
        for b in trash.iter_mut().step_by(64) {
            acc = acc.wrapping_add(*b);
            *b = acc;
        }
        black_box(acc);
        let t0 = Instant::now();
        black_box(f());
        *s = t0.elapsed().as_nanos() as f64;
    }
    samples.sort_by(|a, b| a.total_cmp(b));
    samples[12]
}

#[cfg(target_vendor = "apple")]
fn set_bg_qos() {
    unsafe extern "C" { fn pthread_set_qos_class_self_np(qos_class: u32, rel: i32) -> i32; }
    // QOS_CLASS_BACKGROUND = 0x09
    unsafe { pthread_set_qos_class_self_np(0x09, 0); }
}

#[cfg(target_arch = "aarch64")]
fn run_suite(label: &str) {
    let tree = TreeHasher::new(Mode::Plain);
    let buf: Vec<u8> = (0..4096u32).map(|i| (i.wrapping_mul(31) ^ 0x5a) as u8).collect();
    println!("\n=== {label} (HOT median ns) ===");
    println!("{:>6} {:>9} {:>9} {:>9} {:>9} {:>9} {:>9}", "len", "next_th", "q1_zc", "pair_k2", "c1_ser", "k2_vs_th", "q1zc_vs_th");
    for &len in &[1089usize, 1152, 1280, 1344, 1408, 1500, 1536, 1664, 1792, 1920, 2000, 2047] {
        let inp = &buf[..len];
        let exp = *convenience::hash(inp).as_bytes();
        assert_eq!(*tree.hash(inp).as_bytes(), exp);
        assert_eq!(hash_q1_zc(inp), exp);
        assert_eq!(hash_pair_k2(inp), exp);
        assert_eq!(hash_serial_c1(inp), exp);
        let t_th = bench_hot(|| *tree.hash(black_box(inp)).as_bytes());
        let t_q1 = bench_hot(|| hash_q1_zc(black_box(inp)));
        let t_k2 = bench_hot(|| hash_pair_k2(black_box(inp)));
        let t_c1 = bench_hot(|| hash_serial_c1(black_box(inp)));
        println!("{:>6} {:>8.1}ns {:>8.1}ns {:>8.1}ns {:>8.1}ns {:>+8.1}% {:>+9.1}%",
            len, t_th, t_q1, t_k2, t_c1, (t_k2/t_th - 1.0)*100.0, (t_q1/t_th - 1.0)*100.0);
    }
    println!("\n=== {label} q2/q3 zero-copy (HOT median ns) ===");
    for &(len, is_q3) in &[(2560usize, false), (2600, false), (3584, true), (3839, true)] {
        let inp = &buf[..len];
        let exp = *convenience::hash(inp).as_bytes();
        let got = if is_q3 { hash_q3_zc(inp) } else { hash_q2_zc(inp) };
        assert_eq!(got, exp, "q2/q3 mismatch at {len}");
        let t_th = bench_hot(|| *tree.hash(black_box(inp)).as_bytes());
        let t_zc = if is_q3 { bench_hot(|| hash_q3_zc(black_box(inp))) } else { bench_hot(|| hash_q2_zc(black_box(inp))) };
        println!("len={:>4}: next_th={:>7.1}ns  q_zc={:>7.1}ns  delta={:>+6.1}%", len, t_th, t_zc, (t_zc/t_th - 1.0)*100.0);
    }
    println!("\n=== {label} COLD (median ns after 8 MiB D-cache thrash) ===");
    let mut trash = vec![1u8; 8 * 1024 * 1024];
    for &len in &[1280usize, 1500, 1536, 1792, 2000] {
        let inp = &buf[..len];
        let c_th = bench_cold(&mut trash, || *tree.hash(black_box(inp)).as_bytes());
        let c_q1 = bench_cold(&mut trash, || hash_q1_zc(black_box(inp)));
        let c_k2 = bench_cold(&mut trash, || hash_pair_k2(black_box(inp)));
        println!("cold len={:>4}: next_th={:>7.0}ns  q1_zc={:>7.0}ns  pair_k2={:>7.0}ns  k2_vs_th={:>+6.1}%",
            len, c_th, c_q1, c_k2, (c_k2/c_th - 1.0)*100.0);
    }
}

fn main() {
    blake3_servil_core::initialize();
    #[cfg(target_arch = "aarch64")]
    {
        run_suite("P-core (default QoS)");
        #[cfg(target_vendor = "apple")]
        {
            let handle = std::thread::spawn(|| {
                set_bg_qos();
                run_suite("E-core (QOS_CLASS_BACKGROUND)");
            });
            handle.join().unwrap();
        }
    }
}
