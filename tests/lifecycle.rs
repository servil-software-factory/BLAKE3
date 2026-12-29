//! Lifecycles: sequences of every public operation on `Hasher`s, several
//! at once, each step checked against official BLAKE3 for every hasher in
//! play, the ones the step did not name included. So a grouped call is
//! held to "a batch equals one at a time": what it does to one hasher is
//! what the same bytes fed alone would do, whatever its neighbours hold.
//!
//! Why: 0.9's wrong hash (GHSA-v237-j9h9-8pf7) was two operations in
//! sequence, a trait implementation that left a value no constructor
//! makes and a grouped call that relied on every value being one a
//! constructor makes. Each was tested alone, against official BLAKE3; no
//! test ran the one and then the other. The lists below name every
//! public operation of the types walked here, and `tools/api.py --check`
//! (tools/check-builds.sh) refuses an operation that is in neither: a
//! new method or trait implementation joins the walk, or says why not.
#[path = "common/golden.rs"]
mod golden;

use blake3_servil_core::{Mode, convenience::Hasher, initialize, throughput::*};

struct SplitMix64(u64);

impl SplitMix64 {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn next_u8(&mut self) -> u8 {
        self.next_u64() as u8
    }

    fn range(&mut self, lo: usize, hi: usize) -> usize {
        lo + (self.next_u64() as usize % (hi - lo))
    }
}

// WALKED
// Hasher::new Hasher::on_this_core Hasher::update Hasher::finalize Hasher::finalize_xof
// Hasher::Clone Hasher::Debug
// throughput::update_each throughput::finalize_each
// OutputReader::fill OutputReader::position OutputReader::set_position OutputReader::Clone OutputReader::Debug
// NOT_WALKED
// END

const EDGES: [usize; 8] = [0, 1, 64, 1024, 1025, 16383, 16384, 16385];
const CONTEXT: &str = "BLAKE3-Servil lifecycle test";
fn mode(i: usize) -> Mode<'static> {
    match i % 5 {
        0 | 1 => Mode::Plain,
        2 => Mode::Keyed(&[99; 32]),
        3 => Mode::Keyed(&[42; 32]),
        _ => Mode::DeriveKey(CONTEXT),
    }
}
#[derive(Clone)]
struct Model {
    mode: Mode<'static>,
    bytes: Vec<u8>,
    on_this_core: bool,
}
impl Model {
    fn fresh(&self, prepared: bool) -> Hasher {
        let h = if let (Mode::DeriveKey(context), true) = (self.mode, prepared) {
            Hasher::new(Mode::DeriveKeyWith(&context_key(context)))
        } else {
            Hasher::new(self.mode)
        };
        if self.on_this_core { h.on_this_core() } else { h }
    }
}
#[derive(Clone, Copy)]
enum Step {
    Update,
    With,
    Clone,
    CloneFrom,
    Turn,
    TurnSome,
    TurnOne,
    TurnNone,
    Finish,
    Debug,
    Xof,
    New,
}
use Step::*;
const STEPS: [Step; 12] = [Update, With, Clone, CloneFrom, Turn, TurnSome, TurnOne, TurnNone, Finish, Debug, Xof, New];

struct Walk<'g> {
    h: Vec<Hasher>,
    m: Vec<Model>,
    g: &'g mut golden::Golden,
}
impl<'g> Walk<'g> {
    fn new(n: usize, _hint: bool, g: &'g mut golden::Golden) -> Self {
        let m: Vec<_> = (0..n).map(|i| Model { mode: mode(i), bytes: vec![], on_this_core: i % 3 == 0 }).collect();
        let h = m.iter().enumerate().map(|(i, model)| model.fresh(i % 2 == 0)).collect();
        Self { h, m, g }
    }
    fn check(&mut self) {
        for h in self.h.iter().rev() {
            self.g.add(h.finalize().as_bytes());
        }
    }
    fn step(&mut self, op: Step, i: usize, bytes: &[u8]) {
        let n = self.h.len();
        let j = (i + 1) % n;
        match op {
            Update => {
                self.h[i].update(bytes);
            }
            With => {
                blake3_servil_core::__private::hasher_update_with(&mut self.h[i], bytes, 16384, &blake3_servil_core::__private::tree_subtree_halves);
            }
            Clone | CloneFrom => {
                if matches!(op, Clone) {
                    self.h[j] = self.h[i].clone();
                } else if j > i {
                    let (a, b) = self.h.split_at_mut(j);
                    b[0].clone_from(&a[i]);
                } else {
                    let (a, b) = self.h.split_at_mut(i);
                    a[j].clone_from(&b[0]);
                }
                self.m[j] = self.m[i].clone();
            }
            Turn => {
                let pieces: Vec<_> = (0..n).map(|k| ((i + k) % n, &bytes[k.min(bytes.len())..])).chain([(i, &bytes[..bytes.len().min(3)])]).collect();
                update_each(&mut self.h, &pieces);
                for (k, b) in pieces {
                    self.m[k].bytes.extend_from_slice(b);
                }
            }
            // A turn that names some of the hashers, one that names one,
            // and one that names none: the others hold what they held.
            // (Every turn named every hasher until an auditor's fault, an
            // `update_each` that fed a hasher its pieces did not name,
            // passed; and no turn was one piece alone, the plainest call
            // there is, until a second fault, an `update_each` that
            // dropped a lone piece, passed.)
            TurnSome | TurnOne | TurnNone => {
                let pieces: Vec<_> = match op {
                    TurnSome => (0..n).step_by(2).map(|k| ((i + k) % n, &bytes[k.min(bytes.len())..])).collect(),
                    TurnOne => vec![(i, bytes)],
                    _ => vec![],
                };
                update_each(&mut self.h, &pieces);
                for (k, b) in pieces {
                    self.m[k].bytes.extend_from_slice(b);
                }
            }
            Finish => {
                let count = if i % 2 == 0 { n } else { n.div_ceil(2) };
                let which: Vec<_> = (0..count).rev().map(|k| (i + k) % n).collect();
                let mut out = vec![[0; 32]; which.len()];
                let mut slots: Vec<Option<&mut Hasher>> = self.h.iter_mut().map(Some).collect();
                let mut refs: Vec<&mut Hasher> = which.iter().map(|&k| slots[k].take().unwrap()).collect();
                finalize_each(&mut refs, &mut out);
                for (digest, k) in out.iter().zip(which) {
                    self.g.add(digest);
                    self.m[k].bytes.clear();
                }
            }
            Debug => {
                // The key and message are not debugging output: a fresh hasher with the same flags and core policy prints identically.
                let public_mode = match self.m[i].mode {
                    Mode::Keyed(_) => Mode::Keyed(&[0; 32]),
                    m => m,
                };
                let fresh = Hasher::new(public_mode);
                let expected = if self.m[i].on_this_core { fresh.on_this_core() } else { fresh };
                assert_eq!(format!("{:?}", self.h[i]), format!("{:?}", expected));
            }
            Xof => {
                let mut a = [0; 137];
                self.h[i].finalize_xof().fill(&mut a);
                self.g.add(&a);
            }
            New => {
                self.m[i] = Model { mode: mode(bytes.len()), bytes: vec![], on_this_core: i % 3 == 0 };
                self.h[i] = self.m[i].fresh(i % 3 == 0);
            }
        }
        if matches!(op, Update | With) {
            self.m[i].bytes.extend_from_slice(bytes);
        }
        self.check();
    }
}
#[test]
fn short_histories_preserve_every_message() {
    initialize();
    let mut g = golden::Golden::new("lifecycle_short_histories");
    // Four operations to depth five: 1,365 prefixes (1,024 leaves) for each of eight starting lengths.
    for offset in 0..8 {
        for path in 0..1024 {
            let mut w = Walk::new(5, offset % 2 == 0, &mut g);
            w.check();
            for d in 0..5 {
                let digit = path >> (2 * d) & 3;
                let len = EDGES[(offset + d) % 8];
                w.step([Update, Clone, Turn, Finish][digit], d, &vec![(offset + d) as u8; len]);
            }
        }
    }
    g.check(0x3c649c3ab8530f0c);
}

fn four_operations_in_a_row(part: usize, name: &'static str, want: u64) {
    initialize();
    const DEPTH: usize = 4;
    let mut g = golden::Golden::new(name);
    for path in (0..STEPS.len().pow(DEPTH as u32)).filter(|path| path % STEPS.len() % 4 == part) {
        let sum: usize = (0..DEPTH).map(|d| path / STEPS.len().pow(d as u32) % STEPS.len()).sum();
        let mut w = Walk::new(3, sum / 4 % 2 == 0, &mut g);
        for d in 0..DEPTH {
            let op = STEPS[path / STEPS.len().pow(d as u32) % STEPS.len()];
            let len = [16385, 1025, 16384, 1][(sum + d) % 4];
            w.step(op, d % 3, &vec![(path + d) as u8; len]);
        }
    }
    g.check(want);
}
#[test]
fn every_four_operations_in_a_row_preserve_every_message_1_of_4() {
    four_operations_in_a_row(0, "lifecycle_four_ops_1", 0x5b2a950fc1b3b456);
}
#[test]
fn every_four_operations_in_a_row_preserve_every_message_2_of_4() {
    four_operations_in_a_row(1, "lifecycle_four_ops_2", 0x11f2efc9e68d88a5);
}
#[test]
fn every_four_operations_in_a_row_preserve_every_message_3_of_4() {
    four_operations_in_a_row(2, "lifecycle_four_ops_3", 0xb378f83e900096a4);
}
#[test]
fn every_four_operations_in_a_row_preserve_every_message_4_of_4() {
    four_operations_in_a_row(3, "lifecycle_four_ops_4", 0x47727f49f1f78024);
}
#[test]
fn long_histories_preserve_every_message() {
    initialize();
    const SEED: u64 = 0x104f_4d32;
    eprintln!("seed {SEED:#x}");
    let mut rng = SplitMix64(SEED);
    let mut g = golden::Golden::new("lifecycle_long_histories");
    let mut w = Walk::new(17, false, &mut g);
    w.check();
    let data: Vec<_> = (0..300_000).map(|_| rng.next_u8()).collect();
    for step in 0..2500 {
        let len = if step % 61 == 0 { rng.range(200_000, data.len()) } else { EDGES[rng.range(0, 8)] };
        let off = rng.range(0, data.len() - len + 1);
        w.step(STEPS[rng.range(0, STEPS.len())], rng.range(0, 17), &data[off..off + len]);
    }
    g.check(0x330cfab8e193cdf6);
}
#[test]
#[should_panic(expected = "one digest per message named")]
fn a_mismatched_finish_output_len_is_refused() {
    initialize();
    let mut g = golden::Golden::new("lifecycle_mismatched_finish");
    let mut w = Walk::new(3, false, &mut g);
    w.step(Turn, 0, b"message");
    let mut refs: Vec<&mut Hasher> = w.h.iter_mut().collect();
    finalize_each(&mut refs, &mut [[0; 32]; 2]);
}
#[test]
fn a_plain_neighbor_hashes_its_own_bytes() {
    initialize();
    let mut g = golden::Golden::new("lifecycle_plain_neighbor");
    let mut w = Walk::new(2, false, &mut g);
    for _ in 0..5 {
        let pieces = [(0, &[3u8; 4096][..]), (1, &[5u8; 4096][..])];
        update_each(&mut w.h, &pieces);
        for (i, b) in pieces {
            w.m[i].bytes.extend_from_slice(b);
        }
        w.check();
    }
    g.check(0x8a7d09d228b8007f);
}
#[test]
fn a_hasher_alone_in_its_slice_keeps_its_message() {
    initialize();
    let data: Vec<u8> = (0..40_000u32).map(|i| (i % 251) as u8).collect();
    let steps: Vec<Step> = STEPS.into_iter().filter(|step| !matches!(step, CloneFrom)).collect();
    let mut g = golden::Golden::new("lifecycle_hasher_alone");
    for (a, &first) in steps.iter().enumerate() {
        for (b, &second) in steps.iter().enumerate() {
            for hint in [false, true] {
                let mut w = Walk::new(1, hint, &mut g);
                w.step(first, 0, &data[..EDGES[(a + b) % 8]]);
                w.step(second, 0, &data[7..7 + EDGES[(a + 3 * b + 5) % 8]]);
                w.step(Finish, 0, &[]);
            }
        }
    }
    g.check(0xa8d629200073f8cb);
}
#[test]
fn reader_copies_fill_and_position_independently_to_the_end() {
    initialize();
    let mut h = Hasher::new(mode(2));
    h.update(b"reader");
    let mut a = h.finalize_xof();
    let mut g = golden::Golden::new("lifecycle_reader_copies");
    for pos in [0, 1, 63, 64, 65, 1 << 42, u64::MAX - 94, u64::MAX] {
        a.set_position(pos);
        assert_eq!(a.position(), pos);
        let n = 95.min(u64::MAX - pos) as usize;
        let mut x = [0; 95];
        a.fill(&mut x[..n]);
        g.add(&x);
        assert_eq!(a.position(), pos + n as u64);
        let mut c = a.clone();
        let to = pos / 2 + 7;
        c.set_position(to);
        assert_eq!(c.position(), to);
        c.fill(&mut x[..9]);
        g.add(&x[..9]);
        assert_eq!(a.position(), pos + n as u64);
        assert_eq!(format!("{a:?}"), format!("OutputReader {{ position: {} }}", a.position()));
    }
    g.check(0x99738a74bb1ef6ba);
}
