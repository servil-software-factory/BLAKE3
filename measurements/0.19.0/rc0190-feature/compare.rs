use clocks::summary::{discoveries, mean};
use std::{collections::BTreeMap, fs::read_to_string};
fn main() {
    let mut comparisons = Vec::new();
    let mut results = Vec::new();
    for case in ["reader64k_hint", "reader64k_none", "xof4k"] {
        let mut pairs = Vec::new();
        let mut sums = [[0u128; 3]; 2];
        let mut witness = BTreeMap::new();
        for pair in 1..=16 {
            let mut times = [0u128; 2];
            for (idx, side) in ["old", "new"].iter().enumerate() {
                let raw = read_to_string(format!("{pair}-{side}.tsv")).unwrap();
                let mut batches = Vec::new();
                for row in raw.lines() {
                    let f: Vec<_> = row.split('\t').collect();
                    assert_eq!(f.len(), 7);
                    if f[0] != case {
                        continue;
                    }
                    witness.insert(f[6].to_owned(), ());
                    let n = |i: usize| f[i].parse::<u64>().unwrap();
                    batches.push((n(3), n(2), n(4), n(5)));
                }
                assert_eq!(batches.len(), 22);
                let wall = mean(batches.iter().map(|b| (b.0, b.1)));
                times[idx] = wall;
                sums[idx][0] += wall;
                sums[idx][1] += mean(batches.iter().map(|b| (b.2, b.1)));
                sums[idx][2] += mean(batches.iter().map(|b| (b.3, b.1)));
            }
            pairs.push((times[0], times[1]));
        }
        assert_eq!(witness.len(), 1);
        comparisons.push(pairs);
        results.push((case, sums));
    }
    println!(
        "case\told_ns\told_cycles\told_insns\tnew_ns\tnew_cycles\tnew_insns\tnew_over_old_permille\tverdict"
    );
    for ((case, sums), result) in results.iter().zip(discoveries(&comparisons, 50, 50)) {
        print!("{case}");
        for &v in sums.iter().flatten() {
            print!("\t{}", (v + (8u128 << 64)) / (16u128 << 64));
        }
        println!("\t{}\t{:?}", result.ratio_permille, result.verdict);
    }
}
