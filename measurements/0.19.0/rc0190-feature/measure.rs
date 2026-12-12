// Compile separately against each checkout. The checksum is taken outside the clock.
use blake3_servil::{Mode, convenience::Hasher};
use std::{hint::black_box, io::Cursor};

fn emit(label: &str, samples: Vec<clocks::Batch>, witness: &[u8]) {
    let hash = blake3_servil::convenience::hash(witness);
    for b in samples {
        let counts = b.counts.expect("per-thread counters required");
        println!(
            "{label}\t{}\t{}\t{}\t{}\t{}\t{}",
            b.started_ns,
            b.calls,
            b.wall_ns,
            counts.p.cycles + counts.e.cycles,
            counts.p.instructions + counts.e.instructions,
            hash.to_hex()
        );
    }
}
fn main() {
    blake3_servil::initialize();
    let input: Vec<u8> = (0..65536usize)
        .map(|i| (i.wrapping_mul(37) ^ (i >> 8)) as u8)
        .collect();
    let expected = blake3_servil::convenience::hash(&input);
    clocks::load::tick();
    for (label, hint) in [("reader64k_hint", Some(65536u64)), ("reader64k_none", None)] {
        let mut result = [0u8; 32];
        let samples = clocks::measure(22, 20_000_000, || {
            let mut h = Hasher::new(Mode::Plain, black_box(hint));
            h.update_reader(Cursor::new(black_box(input.as_slice())))
                .unwrap();
            result = black_box(*h.finalize().as_bytes());
        });
        assert_eq!(result, *expected.as_bytes());
        emit(label, samples, &result);
    }
    let mut h = Hasher::new(Mode::Plain, None);
    h.update(b"nonempty XOF input");
    let mut r = h.finalize_xof();
    let mut out = [0u8; 4096];
    // Measure a continuing stream, not a new hasher per fill.
    let samples = clocks::measure(22, 20_000_000, || {
        r.fill(black_box(&mut out));
        black_box(&out);
    });
    let mut witness = [0u8; 4096];
    h.finalize_xof().fill(&mut witness);
    let mut check = h.finalize_xof();
    check.set_position(r.position() - 4096);
    let mut final_block = [0u8; 4096];
    check.fill(&mut final_block);
    assert_eq!(out, final_block);
    emit("xof4k", samples, &witness);
    let windows = clocks::load::windows();
    eprintln!("{}", clocks::load::describe(&windows));
    assert!(!windows.is_empty(), "run too short for load monitoring");
    if windows.iter().any(|w| w.busy()) {
        std::process::exit(75);
    }
}
