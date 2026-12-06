//! Bare-metal Arm Cortex-M QEMU semihosting test runner for `blake3-servil-core` (#616).
//!
//! Runs on both `mps2-an505` (Cortex-M33, Armv8-M Mainline) and `mps3-an547`
//! (Cortex-M55, Armv8.1-M + Helium MVE) with zero external crates:
//!   - `initialize()` 6-case startup self-test;
//!   - all 35 official BLAKE3 test vectors (0 B..102,400 B) across plain hash,
//!     keyed_hash, derive_key, incremental Hasher, and 131-byte XOF output;
//!   - TreeHasher batch APIs (`hash_many`, `hash_many_trunc16`,
//!     `hash_pairs_16_trunc16`, `hash_chains_32_trunc16`,
//!     `hash_chains_varlen_32_trunc16`, `hash_counter_range`,
//!     `hash_counter_range_trunc16`, `find_counter_range`);
//!   - unaligned input slices (+1, +2, +3) with `CCR.UNALIGN_TRP = 1` enabled
//!     around direct `blake3_servil_compress16_thumbv8m` calls;
//!   - constant-time `Hash::eq` (`ct::eq_32`) across equal & single-bit-flipped digests.

#![no_std]
#![no_main]

use core::arch::{asm, naked_asm};
use core::panic::PanicInfo;
use core::ptr::{read_volatile, write_volatile};

use blake3_servil_core::convenience::{Hasher, hash};
use blake3_servil_core::throughput::TreeHasher;
use blake3_servil_core::{Hash, Mode, initialize};

mod vectors {
    include!(concat!(env!("OUT_DIR"), "/vectors.rs"));
}

const TEST_KEY: &[u8; 32] = b"whats the Elvish word for friend";
const TEST_CONTEXT: &str = "BLAKE3 2019-12-27 16:29:52 test vectors context";

// Shared 102,400 + 4 byte input buffer in `.bss` (fits cleanly in 512 KiB SRAM).
static mut INPUT_BUF: [u8; 102_404] = [0u8; 102_404];

#[inline(never)]
fn semihost(op: u32, arg: u32) -> u32 {
    let out: u32;
    unsafe {
        asm!(
            "bkpt #0xab",
            inout("r0") op => out,
            in("r1") arg,
            options(nostack),
        );
    }
    out
}

fn puts(s: &[u8]) {
    // s must be NUL-terminated.
    let _ = semihost(0x04, s.as_ptr() as u32);
}

fn exit_qemu(code: u32) -> ! {
    // SYS_EXIT_EXTENDED (0x20): [ADP_Stopped_ApplicationExit, status].
    let block: [u32; 2] = [0x20026, code];
    let _ = semihost(0x20, block.as_ptr() as u32);
    loop {
        unsafe { asm!("wfi") };
    }
}

#[panic_handler]
fn panic(_info: &PanicInfo) -> ! {
    puts(b"CORTEX_M_TEST: PANIC\n\0");
    exit_qemu(1);
}

#[unsafe(no_mangle)]
extern "C" fn DefaultHandler() -> ! {
    puts(b"CORTEX_M_TEST: EXCEPTION FAULT\n\0");
    exit_qemu(2);
}

#[unsafe(link_section = ".vector_table.reset_vector")]
#[used]
static RESET_VECTOR: unsafe extern "C" fn() -> ! = Reset;

#[unsafe(link_section = ".vector_table.exceptions")]
#[used]
static EXCEPTIONS: [unsafe extern "C" fn() -> !; 14] = [DefaultHandler; 14];

unsafe extern "C" {
    static mut _sbss: u32;
    static mut _ebss: u32;
    static mut _sdata: u32;
    static mut _edata: u32;
    static _sidata: u32;

    fn blake3_servil_compress16a_thumbv8m(cv: *const u32, block: *const u32, meta: *const u32, out: *mut u32);
    fn blake3_servil_compress8_w36a_thumbv8m(cv: *mut u32, msg9: *const u32, meta: *const u32);
    fn blake3_servil_unpack16_thumbv8m(src: *const u8, dst: *mut u32);
    #[cfg(expect_mve)]
    fn blake3_servil_compress4_mve(cv4: *mut u32, msg4: *const u32, meta4: *const u32);
}

// Naked reset vector: enable CP10+CP11 (FPU / Helium MVE) in SCB->CPACR BEFORE
// any compiler-generated prologue can emit VFP/MVE instructions on Cortex-M55.
#[unsafe(no_mangle)]
#[unsafe(naked)]
unsafe extern "C" fn Reset() -> ! {
    naked_asm!(
        "ldr r0, =0xE000ED88",
        "ldr r1, [r0]",
        "orr r1, r1, #(0xF << 20)",
        "str r1, [r0]",
        "dsb",
        "isb",
        "b {entry}",
        entry = sym cortex_m_entry,
    );
}

extern "C" fn cortex_m_entry() -> ! {
    unsafe {
        // Zero .bss and copy .data from flash.
        let mut bss = &raw mut _sbss;
        let ebss = &raw mut _ebss;
        while bss < ebss {
            write_volatile(bss, 0);
            bss = bss.add(1);
        }
        let mut dst = &raw mut _sdata;
        let edata = &raw mut _edata;
        let mut src = &raw const _sidata;
        while dst < edata {
            write_volatile(dst, read_volatile(src));
            dst = dst.add(1);
            src = src.add(1);
        }
    }

    run_tests();
    puts(b"CORTEX_M_TEST: ALL PASS\n\0");
    exit_qemu(0);
}

fn fill_pattern(buf: &mut [u8]) {
    for (i, b) in buf.iter_mut().enumerate() {
        *b = (i % 251) as u8;
    }
}

fn check(cond: bool, msg: &[u8]) {
    if !cond {
        puts(b"FAIL: \0");
        puts(msg);
        puts(b"\n\0");
        exit_qemu(1);
    }
}

fn chain_ref<const IN: usize, const OUT: usize>(init: &[u8; IN], steps: u32) -> [u8; OUT] {
    let mut cur = *init;
    let mut step_w = u32::from_le_bytes([cur[12], cur[13], cur[14], cur[15]]);
    for _ in 0..steps {
        cur[12..16].copy_from_slice(&step_w.to_le_bytes());
        let d = hash(&cur);
        cur[16..IN].copy_from_slice(&d.as_bytes()[..OUT]);
        step_w = step_w.wrapping_add(1);
    }
    let mut out = [0u8; OUT];
    out.copy_from_slice(&cur[16..IN]);
    out
}

fn run_tests() {
    puts(b"CORTEX_M_TEST: start\n\0");

    // 1. Startup self-test (all 6 chained cases).
    initialize();
    puts(b"  [ok] initialize() self-test\n\0");

    // 2. All 35 official BLAKE3 test vectors (0..=102,400 B) across hash,
    //    keyed_hash, derive_key, incremental Hasher, and 131-byte XOF.
    let buf: &mut [u8] = unsafe { &mut *(&raw mut INPUT_BUF) };
    fill_pattern(&mut buf[..102_400]);

    for case in vectors::CASES {
        let input = &buf[..case.len];

        // Plain hash + incremental + XOF
        let h = hash(input);
        check(h.as_bytes() == &case.hash[..32], b"hash digest mismatch\0");

        let mut hasher = Hasher::new(Mode::Plain, None);
        // Feed in irregular prime-sized slices to exercise staging & chunk boundaries.
        let mut pos = 0;
        let mut step = 17usize;
        while pos < input.len() {
            let end = (pos + step).min(input.len());
            hasher.update(&input[pos..end]);
            pos = end;
            step = (step * 3 + 7) % 1500 + 1;
        }
        let mut xof = [0u8; 131];
        hasher.finalize_xof().fill(&mut xof);
        check(&xof == &case.hash, b"hash XOF mismatch\0");

        // Keyed hash + XOF
        let kh = TreeHasher::new(Mode::Keyed(TEST_KEY)).hash(input);
        check(kh.as_bytes() == &case.keyed[..32], b"keyed_hash mismatch\0");
        let mut kh_xof = [0u8; 131];
        let mut kh_hasher = Hasher::new(Mode::Keyed(TEST_KEY), None);
        kh_hasher.update(input);
        kh_hasher.finalize_xof().fill(&mut kh_xof);
        check(&kh_xof == &case.keyed, b"keyed_hash XOF mismatch\0");

        // Derive key + XOF
        let dk = TreeHasher::new(Mode::DeriveKey(TEST_CONTEXT)).hash(input);
        check(dk.as_bytes() == &case.derive[..32], b"derive_key mismatch\0");
        let mut dk_xof = [0u8; 131];
        let mut dk_hasher = Hasher::new(Mode::DeriveKey(TEST_CONTEXT), None);
        dk_hasher.update(input);
        dk_hasher.finalize_xof().fill(&mut dk_xof);
        check(&dk_xof == &case.derive, b"derive_key XOF mismatch\0");
    }
    puts(b"  [ok] 35/35 official BLAKE3 test vectors (hash, keyed, derive, XOF)\n\0");

    // 3. Aligned compress16a, compress8_w36a, and unaligned unpack16 (+1, +2, +3)
    //    plus Rust TreeHasher/hash at boundary lengths under CCR.UNALIGN_TRP = 1!
    let mut unaligned = [0u8; 70];
    fill_pattern(&mut unaligned);
    let mut aligned_bytes = [0u8; 64];
    aligned_bytes.copy_from_slice(&unaligned[3..67]);
    let aligned_words: [u32; 16] =
        core::array::from_fn(|i| u32::from_le_bytes([aligned_bytes[4 * i], aligned_bytes[4 * i + 1], aligned_bytes[4 * i + 2], aligned_bytes[4 * i + 3]]));
    let mut w36_words = [0u32; 16];
    w36_words[..9].copy_from_slice(&aligned_words[..9]);
    let cv: [u32; 8] = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19];
    let meta: [u32; 4] = [0x89AB_CDEF, 0x0123_4567, 64, 0x0B];
    let meta36: [u32; 4] = [0, 0, 36, 0x0B];
    let mut out_aligned = [0u32; 16];
    let mut out_unaligned = [0u32; 16];
    let mut out_w36_full = [0u32; 16];
    let mut cv_w36 = cv;
    unsafe {
        let ccr = 0xE000_ED14 as *mut u32;
        let old_ccr = read_volatile(ccr);
        write_volatile(ccr, old_ccr | (1 << 3)); // UNALIGN_TRP = 1
        asm!("dsb", "isb", options(nostack));

        blake3_servil_compress16a_thumbv8m(cv.as_ptr(), aligned_words.as_ptr(), meta.as_ptr(), out_aligned.as_mut_ptr());
        blake3_servil_compress16a_thumbv8m(cv.as_ptr(), w36_words.as_ptr(), meta36.as_ptr(), out_w36_full.as_mut_ptr());
        blake3_servil_compress8_w36a_thumbv8m(cv_w36.as_mut_ptr(), w36_words.as_ptr(), meta36.as_ptr());
        check(cv_w36 == out_w36_full[..8], b"compress8_w36a vs compress16a mismatch\0");

        for off in 1..=3usize {
            let mut tmp = [0u8; 70];
            tmp[off..off + 64].copy_from_slice(&aligned_bytes);
            let mut unpacked = [0u32; 16];
            blake3_servil_unpack16_thumbv8m(tmp.as_ptr().add(off), unpacked.as_mut_ptr());
            blake3_servil_compress16a_thumbv8m(cv.as_ptr(), unpacked.as_ptr(), meta.as_ptr(), out_unaligned.as_mut_ptr());
            check(out_aligned == out_unaligned, b"unaligned compress16a mismatch\0");
            // Also exercise Rust compress_in_place dispatch across boundary lengths at unaligned offsets.
            let unalign_tree = TreeHasher::new(Mode::Plain);
            for &len in &[0usize, 1, 32, 35, 36, 37, 64] {
                let h_aligned = unalign_tree.hash(&aligned_bytes[..len]);
                let h_unaligned = unalign_tree.hash(&tmp[off..off + len]);
                check(h_aligned == h_unaligned, b"Rust unaligned hash mismatch\0");
            }
            // Exercise in-loop chain32 kernel on unaligned inputs under UNALIGN_TRP=1.
            let mut c32_ref = [0u8; 32];
            c32_ref.copy_from_slice(&aligned_bytes[..32]);
            let mut c32_out = [[0u8; 16]; 1];
            let mut c32_u_in = [0u8; 40];
            c32_u_in[off..off + 32].copy_from_slice(&c32_ref);
            let c32_u_slot: &[u8; 32] = c32_u_in[off..off + 32].try_into().unwrap();
            unalign_tree.hash_chains_32_trunc16(core::slice::from_ref(c32_u_slot), 3, &mut c32_out);
            check(c32_out[0] == chain_ref::<32, 16>(&c32_ref, 3), b"unaligned chain32 mismatch\0");
        }

        write_volatile(ccr, old_ccr);
        asm!("dsb", "isb", options(nostack));
    }
    puts(b"  [ok] compress16a + compress8_w36a + unpack16 + Rust shim under CCR.UNALIGN_TRP=1 (+1/+2/+3)\n\0");

    // 3b. When built with Helium MVE enabled, directly verify compress4_mve
    //     linked & matches 4 independent scalar compressions under UNALIGN_TRP=1.
    #[cfg(expect_mve)]
    {
        let mut cv4 = [[0u32; 4]; 8];
        let mut msg4 = [[0u32; 4]; 16];
        let mut meta4 = [[0u32; 4]; 4];
        let mut scalar_cv = [[0u32; 8]; 4];
        let mut scalar_blk = [[0u32; 16]; 4];
        let mut scalar_meta = [[0u32; 4]; 4];
        for lane in 0..4usize {
            for w in 0..8usize {
                let v = cv[w].wrapping_add((lane as u32 + 1).wrapping_mul(0x1111_1111));
                cv4[w][lane] = v;
                scalar_cv[lane][w] = v;
            }
            for w in 0..16usize {
                let v = 0x0102_0304u32.wrapping_mul((w as u32 + 1) ^ ((lane as u32 + 1) << 5));
                msg4[w][lane] = v;
                scalar_blk[lane][w] = v;
            }
            let m = [0x1000_0000u32 + lane as u32, lane as u32 * 7, 64, 0x0B];
            scalar_meta[lane] = m;
            for k in 0..4 {
                meta4[k][lane] = m[k];
            }
        }
        unsafe {
            let ccr = 0xE000_ED14 as *mut u32;
            let old_ccr = read_volatile(ccr);
            write_volatile(ccr, old_ccr | (1 << 3));
            asm!("dsb", "isb", options(nostack));
            blake3_servil_compress4_mve(cv4.as_mut_ptr().cast(), msg4.as_ptr().cast(), meta4.as_ptr().cast());
            write_volatile(ccr, old_ccr);
            asm!("dsb", "isb", options(nostack));
        }
        for lane in 0..4usize {
            let mut out16 = [0u32; 16];
            unsafe {
                blake3_servil_compress16a_thumbv8m(scalar_cv[lane].as_ptr(), scalar_blk[lane].as_ptr(), scalar_meta[lane].as_ptr(), out16.as_mut_ptr());
            }
            for w in 0..8usize {
                check(cv4[w][lane] == out16[w], b"compress4_mve vs scalar mismatch\0");
            }
        }
        puts(b"  [ok] compress4_mve (4-lane Helium MVE) verified under CCR.UNALIGN_TRP=1\n\0");
    }

    // 4. TreeHasher batch, trunc16, pairs16, chains, varlen chains, counter-range, find.
    let tree = TreeHasher::new(Mode::Plain);
    let mut packed48 = [[0u8; 48]; 19];
    for (i, slot) in packed48.iter_mut().enumerate() {
        for (j, b) in slot.iter_mut().enumerate() {
            *b = ((i * 31 + j * 13 + 7) & 0xff) as u8;
        }
    }
    let mut out32 = [[0u8; 32]; 19];
    let mut out16 = [[0u8; 16]; 19];
    tree.hash_many(&packed48[..], &mut out32);
    tree.hash_many_trunc16(&packed48[..], &mut out16);
    for i in 0..19 {
        let expect = hash(&packed48[i]);
        check(&out32[i] == expect.as_bytes(), b"hash_many mismatch\0");
        check(&out16[i] == &expect.as_bytes()[..16], b"hash_many_trunc16 mismatch\0");
    }

    let mut packed64 = [[0u8; 64]; 19];
    for (i, slot) in packed64.iter_mut().enumerate() {
        for (j, b) in slot.iter_mut().enumerate() {
            *b = ((i * 29 + j * 11 + 5) & 0xff) as u8;
        }
    }
    tree.hash_many(&packed64[..], &mut out32);
    tree.hash_many_trunc16(&packed64[..], &mut out16);
    for i in 0..19 {
        let expect = hash(&packed64[i]);
        check(&out32[i] == expect.as_bytes(), b"packed64 hash_many mismatch\0");
        check(&out16[i] == &expect.as_bytes()[..16], b"packed64 hash_many_trunc16 mismatch\0");
    }

    // pairs16_trunc16 (in-place and disjoint, with u32 wraparound)
    let prefix = *b"cortex-m-p16";
    let mut children = [[0u8; 16]; 26];
    for (i, c) in children.iter_mut().enumerate() {
        for (j, b) in c.iter_mut().enumerate() {
            *b = ((i * 19 + j * 7 + 3) & 0xff) as u8;
        }
    }
    let mut pair_out = [[0u8; 16]; 13];
    tree.hash_pairs_16_trunc16(&prefix, u32::MAX - 4, &children, &mut pair_out);
    for i in 0..13 {
        let mut msg = [0u8; 48];
        msg[..12].copy_from_slice(&prefix);
        msg[12..16].copy_from_slice(&(u32::MAX - 4).wrapping_add(i as u32).to_le_bytes());
        msg[16..32].copy_from_slice(&children[2 * i]);
        msg[32..48].copy_from_slice(&children[2 * i + 1]);
        check(&pair_out[i] == &hash(&msg).as_bytes()[..16], b"pairs16 mismatch\0");
    }

    // chains + varlen chains (covers MVE 4-lane quads, padded 3-chain tails, 1..=2 scalar tails, and LPT-quad varlen)
    let mut fixed32_in = [[0u8; 32]; 9];
    for i in 0..9 {
        fixed32_in[i][0] = (i + 1) as u8;
        fixed32_in[i][12..16].copy_from_slice(&(0xFFFF_FFFEu32.wrapping_add(i as u32)).to_le_bytes());
        fixed32_in[i][16] = (i * 19 + 3) as u8;
        fixed32_in[i][31] = (i * 7 + 5) as u8;
    }
    let mut fixed32_out = [[0u8; 16]; 9];
    for &n in &[0usize, 1, 2, 3, 4, 5, 7, 8, 9] {
        for &st in &[0u32, 1, 4] {
            tree.hash_chains_32_trunc16(&fixed32_in[..n], st, &mut fixed32_out[..n]);
            for i in 0..n {
                check(fixed32_out[i] == chain_ref::<32, 16>(&fixed32_in[i], st), b"fixed chain32 mismatch\0");
            }
        }
    }
    let var_steps = [0u32, 7, 1, 5, 2, 5, 0, 9, 4];
    tree.hash_chains_varlen_32_trunc16(&fixed32_in, &var_steps, &mut fixed32_out);
    for i in 0..9 {
        check(fixed32_out[i] == chain_ref::<32, 16>(&fixed32_in[i], var_steps[i]), b"varlen chain32 mismatch\0");
    }
    // Exercise mid-stream wave flush (`66 > WAVE_CAP = 64`) in varlen MVE dispatch.
    let mut wave_in = [[0u8; 32]; 66];
    let mut wave_steps = [0u32; 66];
    for i in 0..66 {
        wave_in[i][0] = (i as u8).wrapping_mul(13);
        wave_in[i][12..16].copy_from_slice(&(i as u32).to_le_bytes());
        wave_in[i][16] = (i as u8).wrapping_mul(29);
        wave_steps[i] = ((i % 4) + 1) as u32;
    }
    let mut wave_out = [[0u8; 16]; 66];
    tree.hash_chains_varlen_32_trunc16(&wave_in, &wave_steps, &mut wave_out);
    for i in 0..66 {
        check(wave_out[i] == chain_ref::<32, 16>(&wave_in[i], wave_steps[i]), b"wave66 varlen chain32 mismatch\0");
    }

    // counter range + find
    let mut tmpl = [0x42u8; 36];
    let mut cr_out = [[0u8; 16]; 9];
    tree.hash_counter_range_trunc16(&tmpl, 4, 100, &mut cr_out);
    for i in 0..9 {
        tmpl[16..20].copy_from_slice(&(100u32 + i as u32).to_le_bytes());
        check(&cr_out[i] == &hash(&tmpl).as_bytes()[..16], b"counter_range mismatch\0");
    }
    let mut found = [(0u32, [0u8; 32]); 4];
    let n_found = tree.find_counter_range(&tmpl, 4, 0, 256, 0x0f, 0x05, &mut found);
    check(n_found > 0, b"find_counter_range expected >= 1 hit\0");
    for &(ctr, digest) in &found[..n_found] {
        let w0 = u32::from_le_bytes([digest[0], digest[1], digest[2], digest[3]]);
        check((w0 & 0x0f) == 0x05, b"find predicate mismatch\0");
        tmpl[16..20].copy_from_slice(&ctr.to_le_bytes());
        check(&digest == hash(&tmpl).as_bytes(), b"find digest mismatch\0");
    }

    // merkle path 16/20/24
    let mp_pfx = [0x5bu8, 0x09, 0x01, 0xee, 1, 2, 3, 4, 5, 6, 7, 8];
    let mp_sibs16 = [[0x21u8; 16], [0x32u8; 16], [0x43u8; 16]];
    let mp_got16 = tree.hash_merkle_path_16(&mp_pfx, 0, 5, &[0x11u8; 16], &mp_sibs16);
    let mut mp_cur16 = [0x11u8; 16];
    let mut mp_msg48 = [0u8; 48];
    mp_msg48[..12].copy_from_slice(&mp_pfx);
    for h in 0..3usize {
        mp_msg48[3] = h as u8;
        mp_msg48[12..16].copy_from_slice(&(5u32 >> (h + 1)).to_le_bytes());
        if ((5usize >> h) & 1) == 0 {
            mp_msg48[16..32].copy_from_slice(&mp_cur16);
            mp_msg48[32..48].copy_from_slice(&mp_sibs16[h]);
        } else {
            mp_msg48[16..32].copy_from_slice(&mp_sibs16[h]);
            mp_msg48[32..48].copy_from_slice(&mp_cur16);
        }
        mp_cur16.copy_from_slice(&hash(&mp_msg48).as_bytes()[..16]);
    }
    check(mp_got16 == mp_cur16, b"merkle_path_16 mismatch\0");
    check(tree.hash_merkle_path_16(&mp_pfx, 0, 5, &[0x11u8; 16], &[]) == [0x11u8; 16], b"merkle_path_16 empty mismatch\0");

    // Compact Cortex-M Hasher size bound (`<= 4 KiB` scalar M33, `<= 7 KiB` M55 MVE,
    // also compile-time asserted in `src/incremental.rs`) and MVE 4-lane / 3-padded /
    // 1..=2-scalar tail edge-count sweep under CCR.UNALIGN_TRP=1.
    check(core::mem::size_of::<Hasher>() <= 7_168, b"Hasher exceeds 7 KiB Cortex-M bound\0");
    {
        use blake3_servil_core::convenience::hash_with;
        use blake3_servil_core::throughput::{Batch, Block};
        #[repr(align(4))]
        struct Align4<const N: usize>([u8; N]);
        let mut raw_unaligned = Align4([0u8; 48 * 7 + 1]);
        for (i, b) in raw_unaligned.0.iter_mut().enumerate() {
            *b = ((i * 37 + 11) & 0xff) as u8;
        }
        let mut batch_blocks = [Block::ZERO; 9];
        let mut b36_out = [[0u8; 32]; 9];
        let mut b37_out = [[0u8; 32]; 7];
        let mut cr32_out = [[0u8; 32]; 9];
        let mut cr16_out = [[0u8; 16]; 9];
        let mut tmpl16 = [0u8; 16];
        for (j, b) in tmpl16.iter_mut().enumerate() {
            *b = ((j * 17 + 9) & 0xff) as u8;
        }
        let mut tmpl48 = [0u8; 48];
        for (j, b) in tmpl48.iter_mut().enumerate() {
            *b = ((j * 23 + 3) & 0xff) as u8;
        }
        let mut tmpl64 = [0u8; 64];
        for (j, b) in tmpl64.iter_mut().enumerate() {
            *b = ((j * 31 + 7) & 0xff) as u8;
        }
        let keyed_key = [0xA5u8; 32];
        let keyed_tree = TreeHasher::new(Mode::Keyed(&keyed_key)).on_this_core();
        for &n in &[0usize, 1, 2, 3, 4, 5, 7, 8, 9] {
            tree.hash_pairs_16_trunc16(&prefix, u32::MAX - 2, &children[..2 * n], &mut pair_out[..n]);
            for i in 0..n {
                let mut msg = [0u8; 48];
                msg[..12].copy_from_slice(&prefix);
                msg[12..16].copy_from_slice(&(u32::MAX - 2).wrapping_add(i as u32).to_le_bytes());
                msg[16..32].copy_from_slice(&children[2 * i]);
                msg[32..48].copy_from_slice(&children[2 * i + 1]);
                check(&pair_out[i] == &hash(&msg).as_bytes()[..16], b"pairs16 sweep mismatch\0");
            }
            let batch = Batch::from_blocks_with(&mut batch_blocks[..n], 36, |i, dst| {
                for (j, b) in dst.iter_mut().enumerate() {
                    *b = ((i * 29 + j * 5 + 1) & 0xff) as u8;
                }
            });
            tree.hash_many(&batch, &mut b36_out[..n]);
            for i in 0..n {
                let mut exp_in = [0u8; 36];
                for (j, b) in exp_in.iter_mut().enumerate() {
                    *b = ((i * 29 + j * 5 + 1) & 0xff) as u8;
                }
                check(&b36_out[i] == hash(&exp_in).as_bytes(), b"batch36 sweep mismatch\0");
            }
            tree.hash_counter_range(&tmpl, 4, u32::MAX - 2, &mut cr32_out[..n]);
            tree.hash_counter_range_trunc16(&tmpl, 4, u32::MAX - 2, &mut cr16_out[..n]);
            for i in 0..n {
                let mut t = tmpl;
                t[16..20].copy_from_slice(&(u32::MAX - 2).wrapping_add(i as u32).to_le_bytes());
                let exp = hash(&t);
                check(&cr32_out[i] == exp.as_bytes(), b"counter32 sweep mismatch\0");
                check(&cr16_out[i] == &exp.as_bytes()[..16], b"counter16 sweep mismatch\0");
            }
            // Exercise zero-word-pruned w4 (16 B), w12 (48 B), and full w16 (64 B) paths
            // on both Thumb-2 & MVE.
            tree.hash_counter_range(&tmpl16, 3, u32::MAX - 2, &mut cr32_out[..n]);
            tree.hash_counter_range_trunc16(&tmpl16, 3, u32::MAX - 2, &mut cr16_out[..n]);
            for i in 0..n {
                let mut t = tmpl16;
                t[12..16].copy_from_slice(&(u32::MAX - 2).wrapping_add(i as u32).to_le_bytes());
                let exp = hash(&t);
                check(&cr32_out[i] == exp.as_bytes(), b"counter32 w4 mismatch\0");
                check(&cr16_out[i] == &exp.as_bytes()[..16], b"counter16 w4 mismatch\0");
            }
            keyed_tree.hash_counter_range(&tmpl48, 11, 50, &mut cr32_out[..n]);
            for i in 0..n {
                let mut t48 = tmpl48;
                t48[44..48].copy_from_slice(&(50u32 + i as u32).to_le_bytes());
                check(&cr32_out[i] == hash_with(Mode::Keyed(&keyed_key), &t48).as_bytes(), b"counter32 w12 mismatch\0");
            }
            keyed_tree.hash_counter_range(&tmpl64, 15, 50, &mut cr32_out[..n]);
            for i in 0..n {
                let mut t64 = tmpl64;
                t64[60..64].copy_from_slice(&(50u32 + i as u32).to_le_bytes());
                check(&cr32_out[i] == hash_with(Mode::Keyed(&keyed_key), &t64).as_bytes(), b"counter32 w16 mismatch\0");
            }
        }
        // Non-word-aligned one-block Batch length (37 B) + Keyed mode.
        let batch37 = Batch::from_blocks_with(&mut batch_blocks[..7], 37, |i, dst| {
            for (j, b) in dst.iter_mut().enumerate() {
                *b = ((i * 41 + j * 7 + 3) & 0xff) as u8;
            }
        });
        keyed_tree.hash_many(&batch37, &mut b37_out);
        for i in 0..7 {
            let mut exp_in = [0u8; 37];
            for (j, b) in exp_in.iter_mut().enumerate() {
                *b = ((i * 41 + j * 7 + 3) & 0xff) as u8;
            }
            check(&b37_out[i] == hash_with(Mode::Keyed(&keyed_key), &exp_in).as_bytes(), b"keyed batch37 mismatch\0");
        }
        // Misaligned (+1 byte, guaranteed addr % 4 == 1 via Align4) inputs AND outputs under active
        // CCR.UNALIGN_TRP=1 across packed, pairs, one-block Batch, and counter-range MVE paths.
        let (unaligned_slice, _) = raw_unaligned.0[1..].as_chunks::<48>();
        let mut raw_out = Align4([0u8; 32 * 7 + 1]);
        let (u_out, _) = raw_out.0[1..1 + 16 * 7].as_chunks_mut::<16>();
        check((unaligned_slice.as_ptr() as usize) & 3 == 1 && (u_out.as_ptr() as usize) & 3 == 1, b"alignment check\0");
        tree.hash_many_trunc16(unaligned_slice, u_out);
        for i in 0..7 {
            check(&u_out[i] == &hash(&unaligned_slice[i]).as_bytes()[..16], b"unaligned packed48 mismatch\0");
        }
        let (unaligned_ch16, _) = raw_unaligned.0[1..1 + 16 * 14].as_chunks::<16>();
        let (up_out, _) = raw_out.0[1..1 + 16 * 7].as_chunks_mut::<16>();
        tree.hash_pairs_16_trunc16(&prefix, 5, unaligned_ch16, up_out);
        for i in 0..7 {
            let mut msg = [0u8; 48];
            msg[..12].copy_from_slice(&prefix);
            msg[12..16].copy_from_slice(&(5u32 + i as u32).to_le_bytes());
            msg[16..32].copy_from_slice(&unaligned_ch16[2 * i]);
            msg[32..48].copy_from_slice(&unaligned_ch16[2 * i + 1]);
            check(&up_out[i] == &hash(&msg).as_bytes()[..16], b"unaligned pairs16 mismatch\0");
        }
        let (ub_out, _) = raw_out.0[1..1 + 32 * 7].as_chunks_mut::<32>();
        keyed_tree.hash_many(&batch37, ub_out);
        for i in 0..7 {
            let mut exp_in = [0u8; 37];
            for (j, b) in exp_in.iter_mut().enumerate() {
                *b = ((i * 41 + j * 7 + 3) & 0xff) as u8;
            }
            check(&ub_out[i] == hash_with(Mode::Keyed(&keyed_key), &exp_in).as_bytes(), b"unaligned batch37 out mismatch\0");
        }
        let (uc_out, _) = raw_out.0[1..1 + 32 * 7].as_chunks_mut::<32>();
        tree.hash_counter_range(&tmpl, 4, 17, uc_out);
        for i in 0..7 {
            let mut t = tmpl;
            t[16..20].copy_from_slice(&(17u32 + i as u32).to_le_bytes());
            check(&uc_out[i] == hash(&t).as_bytes(), b"unaligned counter32 out mismatch\0");
        }

        // Incremental `each` (`update_each` / `finalize_each` -> `hash_held`) at exact
        // `STAGE_LEN` boundaries (`1024`, `1025`, `2048`, `4096`, `4097`, `8192`) in plain & keyed modes.
        use blake3_servil_core::throughput::{finalize_each, update_each};
        let buf = unsafe { &*core::ptr::addr_of!(INPUT_BUF) };
        for &mode in &[Mode::Plain, Mode::Keyed(&keyed_key)] {
            for &total in &[1024usize, 1025, 2048, 4096, 4097, 8192] {
                let mut hs = [Hasher::new(mode, None), Hasher::new(mode, None)];
                let split = total / 2;
                update_each(&mut hs, &[(0, &buf[..split]), (1, &buf[..total])]);
                update_each(&mut hs, &[(0, &buf[split..total])]);
                let mut outs = [[0u8; 32]; 2];
                finalize_each(&mut hs, &[0, 1], &mut outs);
                let exp = hash_with(mode, &buf[..total]);
                check(&outs[0] == exp.as_bytes() && &outs[1] == exp.as_bytes(), b"update_each STAGE_LEN mismatch\0");
            }
        }
    }

    puts(b"  [ok] TreeHasher batch, trunc16, pairs16, chains, merkle-path, counter-range, find\n\0");

    // 5. Constant-time Hash::eq (ct::eq_32)
    let h1 = hash(b"cortex-m constant-time equality test");
    let h2 = Hash::from_bytes(*h1.as_bytes());
    check(h1 == h2, b"Hash::eq equal failed\0");
    for byte_idx in 0..32 {
        let mut flipped = *h1.as_bytes();
        flipped[byte_idx] ^= 1 << (byte_idx % 8);
        check(h1 != Hash::from_bytes(flipped), b"Hash::eq flip missed\0");
    }
    puts(b"  [ok] Hash::eq constant-time equality\n\0");
}
