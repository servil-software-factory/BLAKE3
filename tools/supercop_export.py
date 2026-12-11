#!/usr/bin/env python3
"""Deterministic zero-Rust, dispatcher-free SUPERCOP exporter for BLAKE3-Servil.

Generates standalone per-ISA C99 + GNU assembly (`crypto_hash/blake3/<impl>/`)
directories directly from this repository's Z3-proved `c/*.S` kernels with:
  - zero Rust / rustc / cargo
  - zero runtime CPU dispatchers, zero IFUNCs, zero constructors
  - zero syscalls, zero threads, zero heap allocation (early-seccomp safe)
  - zero libc runtime symbol dependencies

Usage:
    python3 tools/supercop_export.py --out tmp/supercop
    python3 tools/supercop_export.py --out tmp/supercop --verify
"""

import argparse
import gzip
import hashlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Common pure-C99 BLAKE3 Merkle tree core shared by every per-ISA hash.c.
# Each ISA supplies 4 static functions before including this core:
#   - static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32])
#   - static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32])
#   - static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out)
#   - static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out)
#   - static void isa_parent_root(const uint8_t block[64], uint8_t out[32])
#   - #define ISA_MAX_CHUNKS <power of two >= 2>
COMMON_HEADER = r"""/* Generated deterministically by tools/supercop_export.py from servil-software-factory/BLAKE3.
 * Zero Rust, zero dispatchers, zero IFUNCs, zero constructors, zero syscalls (early-seccomp safe).
 */
#include <stddef.h>
#include <stdint.h>
#include "crypto_hash.h"

#define B3_BLOCK_LEN 64u
#define B3_CHUNK_LEN 1024u
#define B3_OUT_LEN 32u

#define B3_CHUNK_START 1u
#define B3_CHUNK_END 2u
#define B3_PARENT 4u
#define B3_ROOT 8u

static const uint32_t B3_IV[8] = {
    0x6A09E667u, 0xBB67AE85u, 0x3C6EF372u, 0xA54FF53Au,
    0x510E527Fu, 0x9B05688Cu, 0x1F83D9ABu, 0x5BE0CD19u,
};

static inline void b3_copy(uint8_t *dst, const uint8_t *src, size_t n) {
    for (size_t i = 0; i < n; i++) dst[i] = src[i];
}

static inline void b3_zero(uint8_t *dst, size_t n) {
    for (size_t i = 0; i < n; i++) dst[i] = 0;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((unused))
#endif
static inline void b3_store_cv(uint8_t out[32], const uint32_t cv[8]) {
    for (size_t i = 0; i < 8; i++) {
        uint32_t w = cv[i];
        out[4 * i + 0] = (uint8_t)(w);
        out[4 * i + 1] = (uint8_t)(w >> 8);
        out[4 * i + 2] = (uint8_t)(w >> 16);
        out[4 * i + 3] = (uint8_t)(w >> 24);
    }
}
"""

COMMON_TREE = r"""
static size_t b3_left_len(size_t content_len) {
    size_t full_chunks = (content_len - 1u) / B3_CHUNK_LEN;
    size_t p = 1u;
    while (p <= (full_chunks >> 1)) p <<= 1;
    return p * B3_CHUNK_LEN;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
static void b3_hash_leaf_subtree(
    const uint8_t *input,
    size_t input_len,
    uint64_t chunk_counter,
    int is_root,
    uint8_t out[32]
) {
    uint8_t cvs[ISA_MAX_CHUNKS * B3_OUT_LEN];
    const uint8_t *ptrs[ISA_MAX_CHUNKS];
    size_t full_chunks = input_len / B3_CHUNK_LEN;
    size_t tail_len = input_len % B3_CHUNK_LEN;

    if (full_chunks > 0) {
        for (size_t i = 0; i < full_chunks; i++) {
            ptrs[i] = input + i * B3_CHUNK_LEN;
        }
        isa_hash_chunks(ptrs, full_chunks, chunk_counter, cvs);
    }
    size_t n_cvs = full_chunks;
    if (tail_len > 0) {
        isa_chunk_cv(input + full_chunks * B3_CHUNK_LEN, tail_len, chunk_counter + full_chunks, cvs + n_cvs * B3_OUT_LEN);
        n_cvs++;
    }

    while (n_cvs > 2) {
        size_t pairs = n_cvs / 2;
        uint8_t next_cvs[(ISA_MAX_CHUNKS / 2 + 1) * B3_OUT_LEN];
        for (size_t i = 0; i < pairs; i++) {
            ptrs[i] = cvs + i * 64u;
        }
        isa_hash_parents(ptrs, pairs, next_cvs);
        if (n_cvs & 1u) {
            b3_copy(next_cvs + pairs * B3_OUT_LEN, cvs + (n_cvs - 1u) * B3_OUT_LEN, B3_OUT_LEN);
            n_cvs = pairs + 1u;
        } else {
            n_cvs = pairs;
        }
        b3_copy(cvs, next_cvs, n_cvs * B3_OUT_LEN);
    }

    if (n_cvs == 1) {
        b3_copy(out, cvs, B3_OUT_LEN);
    } else if (is_root) {
        isa_parent_root(cvs, out);
    } else {
        ptrs[0] = cvs;
        isa_hash_parents(ptrs, 1, out);
    }
}

static void b3_hash_subtree(
    const uint8_t *input,
    size_t input_len,
    uint64_t chunk_counter,
    int is_root,
    uint8_t out[32]
) {
    if (input_len <= (size_t)ISA_MAX_CHUNKS * B3_CHUNK_LEN) {
        b3_hash_leaf_subtree(input, input_len, chunk_counter, is_root, out);
        return;
    }
    size_t left_len = b3_left_len(input_len);
    uint8_t pair[64];
    b3_hash_subtree(input, left_len, chunk_counter, 0, pair);
    b3_hash_subtree(input + left_len, input_len - left_len, chunk_counter + (uint64_t)(left_len / B3_CHUNK_LEN), 0, pair + 32);
    if (is_root) {
        isa_parent_root(pair, out);
    } else {
        const uint8_t *p = pair;
        isa_hash_parents(&p, 1, out);
    }
}

int crypto_hash(unsigned char *out, const unsigned char *in, unsigned long long inlen) {
    if (inlen <= B3_CHUNK_LEN) {
        isa_chunk_root(in, (size_t)inlen, out);
        return 0;
    }
    b3_hash_subtree(in, (size_t)inlen, 0u, 1, out);
    return 0;
}
"""

X86_CHUNK_ROOT_HELPER = r"""
static void x86_chunk_root_call(
    void (*fn)(const uint8_t *, const uint32_t *, const uint8_t *, uint64_t, uint8_t *),
    const uint8_t *in,
    size_t len,
    uint8_t out[32]
) {
    if (len > 0 && (len % B3_BLOCK_LEN) == 0) {
        size_t prefix = (len / B3_BLOCK_LEN) - 1u;
        uint64_t packed = ((uint64_t)B3_BLOCK_LEN << 8) | ((uint64_t)prefix << 16);
        fn(in, B3_IV, in + prefix * B3_BLOCK_LEN, packed, out);
    } else {
        uint8_t last[64];
        size_t prefix = len / B3_BLOCK_LEN;
        size_t tail = len % B3_BLOCK_LEN;
        b3_zero(last, 64);
        b3_copy(last, in + prefix * B3_BLOCK_LEN, tail);
        uint64_t packed = ((uint64_t)tail << 8) | ((uint64_t)prefix << 16);
        fn(in, B3_IV, last, packed, out);
    }
}

static void x86_chunk_cv_call(
    void (*compress_fn)(uint32_t *, const uint8_t *, uint8_t, uint64_t, uint8_t),
    const uint8_t *in,
    size_t len,
    uint64_t counter,
    uint8_t out[32]
) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    size_t pos = 0;
    uint8_t start_flag = B3_CHUNK_START;
    while (len - pos > B3_BLOCK_LEN) {
        compress_fn(cv, in + pos, (uint8_t)B3_BLOCK_LEN, counter, start_flag);
        start_flag = 0;
        pos += B3_BLOCK_LEN;
    }
    uint8_t last[64];
    size_t rem = len - pos;
    b3_zero(last, 64);
    b3_copy(last, in + pos, rem);
    compress_fn(cv, last, (uint8_t)rem, counter, (uint8_t)(start_flag | B3_CHUNK_END));
    b3_store_cv(out, cv);
}
"""

ISA_AVX512 = X86_CHUNK_ROOT_HELPER + r"""
#define ISA_MAX_CHUNKS 32u

extern void blake3_servil_compress_in_place_avx512(uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags);
extern void blake3_servil_hash_many_avx512(const uint8_t *const *inputs, size_t num_inputs, size_t blocks, const uint32_t key[8], uint64_t counter, uint8_t increment_counter, uint8_t flags, uint8_t flags_start, uint8_t flags_end, uint8_t *out);
extern void blake3_servil_avx512_k32(const uint8_t *const *inputs, uint64_t blocks, const uint32_t key[8], uint64_t counter, uint64_t packed_flags, uint8_t *out);
extern void blake3_servil_avx512_p16(const uint8_t *const *inputs, uint64_t blocks, const uint32_t key[8], uint64_t counter, uint64_t packed_flags, uint8_t *out);
extern void blake3_servil_avx512_chunk_root(const uint8_t *input, const uint32_t key[8], const uint8_t last[64], uint64_t packed, uint8_t out[32]);

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    x86_chunk_root_call(blake3_servil_avx512_chunk_root, in, len, out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    x86_chunk_cv_call(blake3_servil_compress_in_place_avx512, in, len, counter, out);
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    if (n == 32u) {
        uint64_t packed = ((uint64_t)B3_CHUNK_START << 8) | ((uint64_t)B3_CHUNK_END << 16) | ((uint64_t)B3_BLOCK_LEN << 24);
        blake3_servil_avx512_k32(ptrs, 16u, B3_IV, counter, packed, out);
    } else {
        blake3_servil_hash_many_avx512(ptrs, n, 16u, B3_IV, counter, 1u, 0u, B3_CHUNK_START, B3_CHUNK_END, out);
    }
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    if (n == 16u) {
        uint64_t packed = (uint64_t)B3_PARENT | ((uint64_t)B3_BLOCK_LEN << 24);
        blake3_servil_avx512_p16(ptrs, 1u, B3_IV, 0u, packed, out);
    } else {
        blake3_servil_hash_many_avx512(ptrs, n, 1u, B3_IV, 0u, 0u, B3_PARENT, 0u, 0u, out);
    }
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    blake3_servil_compress_in_place_avx512(cv, block, (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)(B3_PARENT | B3_ROOT));
    b3_store_cv(out, cv);
}
"""

ISA_AVX2 = X86_CHUNK_ROOT_HELPER + r"""
#define ISA_MAX_CHUNKS 8u

extern void blake3_servil_compress_in_place_sse41(uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags);
extern void blake3_servil_hash_many_avx2(const uint8_t *const *inputs, size_t num_inputs, size_t blocks, const uint32_t key[8], uint64_t counter, uint8_t increment_counter, uint8_t flags, uint8_t flags_start, uint8_t flags_end, uint8_t *out);
extern void blake3_servil_sse41_chunk_root(const uint8_t *input, const uint32_t key[8], const uint8_t last[64], uint64_t packed, uint8_t out[32]);

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    x86_chunk_root_call(blake3_servil_sse41_chunk_root, in, len, out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    x86_chunk_cv_call(blake3_servil_compress_in_place_sse41, in, len, counter, out);
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    blake3_servil_hash_many_avx2(ptrs, n, 16u, B3_IV, counter, 1u, 0u, B3_CHUNK_START, B3_CHUNK_END, out);
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    blake3_servil_hash_many_avx2(ptrs, n, 1u, B3_IV, 0u, 0u, B3_PARENT, 0u, 0u, out);
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    blake3_servil_compress_in_place_sse41(cv, block, (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)(B3_PARENT | B3_ROOT));
    b3_store_cv(out, cv);
}
"""

ISA_SSE41 = X86_CHUNK_ROOT_HELPER + r"""
#define ISA_MAX_CHUNKS 4u

extern void blake3_servil_compress_in_place_sse41(uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags);
extern void blake3_servil_hash_many_sse41(const uint8_t *const *inputs, size_t num_inputs, size_t blocks, const uint32_t key[8], uint64_t counter, uint8_t increment_counter, uint8_t flags, uint8_t flags_start, uint8_t flags_end, uint8_t *out);
extern void blake3_servil_sse41_chunk_root(const uint8_t *input, const uint32_t key[8], const uint8_t last[64], uint64_t packed, uint8_t out[32]);

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    x86_chunk_root_call(blake3_servil_sse41_chunk_root, in, len, out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    x86_chunk_cv_call(blake3_servil_compress_in_place_sse41, in, len, counter, out);
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    blake3_servil_hash_many_sse41(ptrs, n, 16u, B3_IV, counter, 1u, 0u, B3_CHUNK_START, B3_CHUNK_END, out);
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    blake3_servil_hash_many_sse41(ptrs, n, 1u, B3_IV, 0u, 0u, B3_PARENT, 0u, 0u, out);
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    blake3_servil_compress_in_place_sse41(cv, block, (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)(B3_PARENT | B3_ROOT));
    b3_store_cv(out, cv);
}
"""

AARCH64_C1_HELPER = r"""
typedef void (*b3_hybrid_fn)(const uint8_t *const *inputs, uint64_t blocks, const uint32_t key[8], uint64_t counter, uint64_t packed_flags, uint8_t *out);
extern void blake3_servil_hybrid_c1(const uint8_t *input, uint64_t blocks, const uint32_t key[8], uint64_t counter, uint64_t packed_flags, uint8_t out[32], const uint8_t last[64]);
extern void blake3_servil_hybrid_k1(const uint8_t *const *inputs, uint64_t blocks, const uint32_t key[8], uint64_t counter, uint64_t packed_flags, uint8_t *out);

static void aarch64_single_chunk(const uint8_t *in, size_t len, uint64_t counter, uint8_t end_flags, uint8_t out[32]) {
    if (len > 0 && (len % B3_BLOCK_LEN) == 0) {
        uint64_t blocks = (uint64_t)(len / B3_BLOCK_LEN);
        uint64_t packed = ((uint64_t)B3_CHUNK_START << 8) | ((uint64_t)end_flags << 16) | ((uint64_t)B3_BLOCK_LEN << 24);
        blake3_servil_hybrid_c1(in, blocks, B3_IV, counter, packed, out, in + (blocks - 1u) * B3_BLOCK_LEN);
    } else {
        uint8_t last[64];
        size_t full = len / B3_BLOCK_LEN;
        size_t tail = len % B3_BLOCK_LEN;
        b3_zero(last, 64);
        b3_copy(last, in + full * B3_BLOCK_LEN, tail);
        uint64_t blocks = (uint64_t)(full + 1u);
        uint64_t packed = ((uint64_t)B3_CHUNK_START << 8) | ((uint64_t)end_flags << 16) | ((uint64_t)tail << 24);
        blake3_servil_hybrid_c1(full ? in : last, blocks, B3_IV, counter, packed, out, last);
    }
}

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    aarch64_single_chunk(in, len, 0u, (uint8_t)(B3_CHUNK_END | B3_ROOT), out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    aarch64_single_chunk(in, len, counter, (uint8_t)B3_CHUNK_END, out);
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint64_t packed = (uint64_t)(B3_PARENT | B3_ROOT) | ((uint64_t)B3_BLOCK_LEN << 24);
    blake3_servil_hybrid_c1(block, 1u, B3_IV, 0u, packed, out, block);
}
"""

ISA_NEON_PLAIN = AARCH64_C1_HELPER + r"""
/* Plain AArch64 NEON (no FEAT_SHA3 required): uses only scalar + quad hybrid kernels. */
#define ISA_MAX_CHUNKS 16u

extern void blake3_servil_hybrid_kn2(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn4(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn5(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn6(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn8(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_k9(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_k10(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn2(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn4(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn5(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn6(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p8(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p9(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn10(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);

static void neon_plain_run(const uint8_t *const *ptrs, size_t n, uint64_t blocks, uint64_t counter, int inc, uint64_t packed, uint8_t *out, b3_hybrid_fn const table[11]) {
    static const uint8_t plans[17][2] = {
        {0,0},{1,0},{2,0},{2,1},{4,0},{5,0},{6,0},{6,1},{8,0},
        {9,0},{10,0},{10,1},{10,2},{9,4},{10,4},{10,5},{10,6}
    };
    size_t done = 0;
    for (int s = 0; s < 2 && plans[n][s] != 0; s++) {
        size_t k = plans[n][s];
        table[k](ptrs + done, blocks, B3_IV, inc ? (counter + done) : counter, packed, out + done * B3_OUT_LEN);
        done += k;
    }
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    static const b3_hybrid_fn ck[11] = {
        0, blake3_servil_hybrid_k1, blake3_servil_hybrid_kn2, 0, blake3_servil_hybrid_kn4,
        blake3_servil_hybrid_kn5, blake3_servil_hybrid_kn6, 0, blake3_servil_hybrid_kn8,
        blake3_servil_hybrid_k9, blake3_servil_hybrid_k10
    };
    uint64_t packed = ((uint64_t)B3_CHUNK_START << 8) | ((uint64_t)B3_CHUNK_END << 16) | ((uint64_t)B3_BLOCK_LEN << 24);
    neon_plain_run(ptrs, n, 16u, counter, 1, packed, out, ck);
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    static const b3_hybrid_fn pk[11] = {
        0, blake3_servil_hybrid_k1, blake3_servil_hybrid_pn2, 0, blake3_servil_hybrid_pn4,
        blake3_servil_hybrid_pn5, blake3_servil_hybrid_pn6, 0, blake3_servil_hybrid_p8,
        blake3_servil_hybrid_p9, blake3_servil_hybrid_pn10
    };
    uint64_t packed = (uint64_t)B3_PARENT | ((uint64_t)B3_BLOCK_LEN << 24);
    neon_plain_run(ptrs, n, 1u, 0u, 0, packed, out, pk);
}
"""

ISA_NEON_SHA3 = AARCH64_C1_HELPER + r"""
/* AArch64 NEON + FEAT_SHA3 (xar): uses scalar+pair+quad hybrid plans (Neoverse/AmpereOne/Apple). */
#define ISA_MAX_CHUNKS 16u

extern void blake3_servil_hybrid_k2(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_k3(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn4(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_kn5(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p2(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p3(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p4(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p5(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p7(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p8(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_p9(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);
extern void blake3_servil_hybrid_pn10(const uint8_t *const *, uint64_t, const uint32_t *, uint64_t, uint64_t, uint8_t *);

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    static const b3_hybrid_fn ck[6] = {
        0, blake3_servil_hybrid_k1, blake3_servil_hybrid_k2, blake3_servil_hybrid_k3,
        blake3_servil_hybrid_kn4, blake3_servil_hybrid_kn5
    };
    static const uint8_t plans[17][4] = {
        {0,0,0,0},{1,0,0,0},{2,0,0,0},{3,0,0,0},{4,0,0,0},{5,0,0,0},{3,3,0,0},{5,2,0,0},
        {5,3,0,0},{5,4,0,0},{5,5,0,0},{5,3,3,0},{5,5,2,0},{5,5,3,0},{5,5,4,0},{5,5,5,0},{5,5,3,3}
    };
    uint64_t packed = ((uint64_t)B3_CHUNK_START << 8) | ((uint64_t)B3_CHUNK_END << 16) | ((uint64_t)B3_BLOCK_LEN << 24);
    size_t done = 0;
    for (int s = 0; s < 4 && plans[n][s] != 0; s++) {
        size_t k = plans[n][s];
        ck[k](ptrs + done, 16u, B3_IV, counter + done, packed, out + done * B3_OUT_LEN);
        done += k;
    }
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    static const b3_hybrid_fn pk[11] = {
        0, blake3_servil_hybrid_k1, blake3_servil_hybrid_p2, blake3_servil_hybrid_p3,
        blake3_servil_hybrid_p4, blake3_servil_hybrid_p5, 0, blake3_servil_hybrid_p7,
        blake3_servil_hybrid_p8, blake3_servil_hybrid_p9, blake3_servil_hybrid_pn10
    };
    static const uint8_t plans[17][3] = {
        {0,0,0},{1,0,0},{2,0,0},{3,0,0},{4,0,0},{5,0,0},{3,3,0},{7,0,0},{8,0,0},
        {9,0,0},{10,0,0},{9,2,0},{10,2,0},{10,3,0},{10,4,0},{10,5,0},{10,3,3}
    };
    uint64_t packed = (uint64_t)B3_PARENT | ((uint64_t)B3_BLOCK_LEN << 24);
    size_t done = 0;
    for (int s = 0; s < 3 && plans[n][s] != 0; s++) {
        size_t k = plans[n][s];
        pk[k](ptrs + done, 1u, B3_IV, 0u, packed, out + done * B3_OUT_LEN);
        done += k;
    }
}
"""

ISA_SME2 = (
    "\nextern uint64_t blake3_servil_sme2_svl_lanes(void);\n"
    + ISA_NEON_PLAIN.replace(
        "#define ISA_MAX_CHUNKS 16u",
        """#define ISA_MAX_CHUNKS 32u

extern uint64_t blake3_servil_sme2_hash16_chunks_512(const uint8_t *const *inputs, const uint32_t key[8], uint64_t counter, uint32_t flags, uint8_t *out, uint64_t groups);
extern uint64_t blake3_servil_sme2_hash16_parents_512(const uint8_t *pairs, const uint32_t key[8], uint64_t counter, uint32_t flags, uint8_t *out, uint64_t groups);
""",
    ).replace(
        "static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {\n    aarch64_single_chunk(",
        "static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {\n    /* Execute rdsvl immediately so non-SME2 CPUs SIGILL cleanly on the first SUPERCOP probe. */\n    (void)blake3_servil_sme2_svl_lanes();\n    aarch64_single_chunk(",
    ).replace(
        "static void isa_hash_chunks(",
        "static void neon_fallback_chunks(",
    ).replace(
        "static void isa_hash_parents(",
        "static void neon_fallback_parents(",
    )
) + r"""
static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    size_t groups = n / 16u;
    size_t done = 0;
    if (groups > 0) {
        uint32_t flags = ((uint32_t)B3_CHUNK_START << 8) | ((uint32_t)B3_CHUNK_END << 16);
        uint64_t svl = blake3_servil_sme2_hash16_chunks_512(ptrs, B3_IV, counter, flags, out, (uint64_t)groups);
        if (svl == 16u) {
            done = groups * 16u;
        }
    }
    while (done < n) {
        size_t step = (n - done) > 16u ? 16u : (n - done);
        neon_fallback_chunks(ptrs + done, step, counter + done, out + done * B3_OUT_LEN);
        done += step;
    }
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    if (n == 16u) {
        /* ptrs[0..16] point to contiguous 64-byte parent blocks in cvs[]. */
        uint64_t svl = blake3_servil_sme2_hash16_parents_512(ptrs[0], B3_IV, 0u, (uint32_t)B3_PARENT, out, 1u);
        if (svl == 16u) return;
    }
    size_t done = 0;
    while (done < n) {
        size_t step = (n - done) > 16u ? 16u : (n - done);
        neon_fallback_parents(ptrs + done, step, out + done * B3_OUT_LEN);
        done += step;
    }
}
"""

ISA_RISCV64 = r"""
#define ISA_MAX_CHUNKS 4u

extern void blake3_servil_compress16_riscv64(const uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags, uint32_t out[16]);

static void rv_compress_cv(uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags) {
    uint32_t state[16];
    blake3_servil_compress16_riscv64(cv, block, block_len, counter, flags, state);
    for (size_t i = 0; i < 8; i++) cv[i] = state[i];
}

static void rv_chunk(const uint8_t *in, size_t len, uint64_t counter, uint8_t end_flags, uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    size_t pos = 0;
    uint8_t start_flag = B3_CHUNK_START;
    while (len - pos > B3_BLOCK_LEN) {
        rv_compress_cv(cv, in + pos, (uint8_t)B3_BLOCK_LEN, counter, start_flag);
        start_flag = 0;
        pos += B3_BLOCK_LEN;
    }
    uint8_t last[64];
    size_t rem = len - pos;
    b3_zero(last, 64);
    b3_copy(last, in + pos, rem);
    rv_compress_cv(cv, last, (uint8_t)rem, counter, (uint8_t)(start_flag | end_flags));
    b3_store_cv(out, cv);
}

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    rv_chunk(in, len, 0u, (uint8_t)(B3_CHUNK_END | B3_ROOT), out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    rv_chunk(in, len, counter, (uint8_t)B3_CHUNK_END, out);
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    for (size_t i = 0; i < n; i++) rv_chunk(ptrs[i], B3_CHUNK_LEN, counter + i, (uint8_t)B3_CHUNK_END, out + i * B3_OUT_LEN);
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    for (size_t i = 0; i < n; i++) {
        uint32_t cv[8];
        for (size_t j = 0; j < 8; j++) cv[j] = B3_IV[j];
        rv_compress_cv(cv, ptrs[i], (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)B3_PARENT);
        b3_store_cv(out + i * B3_OUT_LEN, cv);
    }
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t j = 0; j < 8; j++) cv[j] = B3_IV[j];
    rv_compress_cv(cv, block, (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)(B3_PARENT | B3_ROOT));
    b3_store_cv(out, cv);
}
"""

ISA_REF = r"""
#define ISA_MAX_CHUNKS 4u

static inline uint32_t b3_rotr32(uint32_t x, unsigned n) {
    return (x >> n) | (x << (32u - n));
}

static inline uint32_t b3_load32(const uint8_t *p) {
    return ((uint32_t)p[0]) | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static inline void b3_g(uint32_t s[16], size_t a, size_t b, size_t c, size_t d, uint32_t mx, uint32_t my) {
    s[a] = s[a] + s[b] + mx; s[d] = b3_rotr32(s[d] ^ s[a], 16u);
    s[c] = s[c] + s[d];      s[b] = b3_rotr32(s[b] ^ s[c], 12u);
    s[a] = s[a] + s[b] + my; s[d] = b3_rotr32(s[d] ^ s[a], 8u);
    s[c] = s[c] + s[d];      s[b] = b3_rotr32(s[b] ^ s[c], 7u);
}

static void b3_round(uint32_t s[16], const uint32_t m[16]) {
    b3_g(s,0,4, 8,12,m[0],m[1]);   b3_g(s,1,5, 9,13,m[2],m[3]);
    b3_g(s,2,6,10,14,m[4],m[5]);   b3_g(s,3,7,11,15,m[6],m[7]);
    b3_g(s,0,5,10,15,m[8],m[9]);   b3_g(s,1,6,11,12,m[10],m[11]);
    b3_g(s,2,7, 8,13,m[12],m[13]); b3_g(s,3,4, 9,14,m[14],m[15]);
}

static void ref_compress_cv(uint32_t cv[8], const uint8_t block[64], uint8_t block_len, uint64_t counter, uint8_t flags) {
    static const uint8_t perm[16] = {2,6,3,10,7,0,4,13,1,11,12,5,9,14,15,8};
    uint32_t m[16], s[16], tmp[16];
    for (size_t i = 0; i < 16; i++) m[i] = b3_load32(block + 4 * i);
    for (size_t i = 0; i < 8; i++) s[i] = cv[i];
    s[8]  = B3_IV[0]; s[9]  = B3_IV[1]; s[10] = B3_IV[2]; s[11] = B3_IV[3];
    s[12] = (uint32_t)counter;
    s[13] = (uint32_t)(counter >> 32);
    s[14] = (uint32_t)block_len;
    s[15] = (uint32_t)flags;
    for (int r = 0; r < 7; r++) {
        b3_round(s, m);
        if (r < 6) {
            for (size_t i = 0; i < 16; i++) tmp[i] = m[perm[i]];
            for (size_t i = 0; i < 16; i++) m[i] = tmp[i];
        }
    }
    for (size_t i = 0; i < 8; i++) cv[i] = s[i] ^ s[i + 8];
}

static void ref_chunk(const uint8_t *in, size_t len, uint64_t counter, uint8_t end_flags, uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t i = 0; i < 8; i++) cv[i] = B3_IV[i];
    size_t pos = 0;
    uint8_t start_flag = B3_CHUNK_START;
    while (len - pos > B3_BLOCK_LEN) {
        ref_compress_cv(cv, in + pos, (uint8_t)B3_BLOCK_LEN, counter, start_flag);
        start_flag = 0;
        pos += B3_BLOCK_LEN;
    }
    uint8_t last[64];
    size_t rem = len - pos;
    b3_zero(last, 64);
    b3_copy(last, in + pos, rem);
    ref_compress_cv(cv, last, (uint8_t)rem, counter, (uint8_t)(start_flag | end_flags));
    b3_store_cv(out, cv);
}

static void isa_chunk_root(const uint8_t *in, size_t len, uint8_t out[32]) {
    ref_chunk(in, len, 0u, (uint8_t)(B3_CHUNK_END | B3_ROOT), out);
}

static void isa_chunk_cv(const uint8_t *in, size_t len, uint64_t counter, uint8_t out[32]) {
    ref_chunk(in, len, counter, (uint8_t)B3_CHUNK_END, out);
}

static void isa_hash_chunks(const uint8_t *const *ptrs, size_t n, uint64_t counter, uint8_t *out) {
    for (size_t i = 0; i < n; i++) ref_chunk(ptrs[i], B3_CHUNK_LEN, counter + i, (uint8_t)B3_CHUNK_END, out + i * B3_OUT_LEN);
}

static void isa_hash_parents(const uint8_t *const *ptrs, size_t n, uint8_t *out) {
    for (size_t i = 0; i < n; i++) {
        uint32_t cv[8];
        for (size_t j = 0; j < 8; j++) cv[j] = B3_IV[j];
        ref_compress_cv(cv, ptrs[i], (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)B3_PARENT);
        b3_store_cv(out + i * B3_OUT_LEN, cv);
    }
}

static void isa_parent_root(const uint8_t block[64], uint8_t out[32]) {
    uint32_t cv[8];
    for (size_t j = 0; j < 8; j++) cv[j] = B3_IV[j];
    ref_compress_cv(cv, block, (uint8_t)B3_BLOCK_LEN, 0u, (uint8_t)(B3_PARENT | B3_ROOT));
    b3_store_cv(out, cv);
}
"""

TARGETS = {
    "servil_avx512": {
        "arch": "amd64",
        "isa_desc": "x86-64 AVX-512F + AVX-512VL (32-way k32 + 16-way p16 + zero-stack chunk_root)",
        "asm": [
            "c/blake3_avx512_x86-64_unix.S",
            "c/blake3_avx512_32.S",
            "c/blake3_chunk_root_x86-64_unix.S",
        ],
        "body": ISA_AVX512,
    },
    "servil_avx2": {
        "arch": "amd64",
        "isa_desc": "x86-64 AVX2 + SSE4.1 (8-way AVX2 + zero-stack SSE4.1 chunk_root)",
        "asm": [
            "c/blake3_avx2_x86-64_unix.S",
            "c/blake3_sse41_x86-64_unix.S",
            "c/blake3_chunk_root_x86-64_unix.S",
        ],
        "body": ISA_AVX2,
    },
    "servil_sse41": {
        "arch": "amd64",
        "isa_desc": "x86-64 SSE4.1 (4-way SSE4.1 + zero-stack chunk_root)",
        "asm": [
            "c/blake3_sse41_x86-64_unix.S",
            "c/blake3_chunk_root_x86-64_unix.S",
        ],
        "body": ISA_SSE41,
    },
    "servil_neon": {
        "arch": "aarch64",
        "isa_desc": "AArch64 plain NEON (no FEAT_SHA3 required; scalar + quad hybrid kernels)",
        "asm": ["c/blake3_neon_hybrid_aarch64.S"],
        "body": ISA_NEON_PLAIN,
    },
    "servil_neon_sha3": {
        "arch": "aarch64",
        "isa_desc": "AArch64 NEON + FEAT_SHA3 (scalar + pair + quad hybrid kernels)",
        "asm": ["c/blake3_neon_hybrid_aarch64.S"],
        "body": ISA_NEON_SHA3,
    },
    "servil_sme2": {
        "arch": "aarch64",
        "isa_desc": "AArch64 FEAT_SME2 (512-bit SVL 16-way chunks/parents + NEON hybrid remainder)",
        "asm": [
            "c/blake3_sme2_aarch64.S",
            "c/blake3_neon_hybrid_aarch64.S",
        ],
        "body": ISA_SME2,
    },
    "servil_riscv64": {
        "arch": "riscv64",
        "isa_desc": "RISC-V 64-bit scalar (Z3-proved RV64I compression kernel)",
        "asm": ["c/blake3_scalar_riscv64.S"],
        "body": ISA_RISCV64,
    },
    "servil_ref": {
        "arch": None,
        "isa_desc": "Portable C99 reference (all architectures)",
        "asm": [],
        "body": ISA_REF,
    },
}


def git_rev():
    try:
        return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def export_all(out_dir: Path, selected: list[str] | None = None):
    rev = git_rev()
    base = out_dir / "crypto_hash" / "blake3"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True, exist_ok=True)

    names = selected or list(TARGETS.keys())
    manifest_lines = []
    for name in names:
        cfg = TARGETS[name]
        dst = base / name
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "api.h").write_text("#define CRYPTO_BYTES 32\n", encoding="utf-8")
        if cfg["arch"]:
            (dst / "architectures").write_text(cfg["arch"] + "\n", encoding="utf-8")
        (dst / "hash.c").write_text(COMMON_HEADER + cfg["body"] + COMMON_TREE, encoding="utf-8")
        for asm_rel in cfg["asm"]:
            src = ROOT / asm_rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing assembly kernel: {src}")
            shutil.copyfile(src, dst / src.name)
        readme = (
            f"BLAKE3-Servil SUPERCOP implementation: {name}\n"
            f"Target ISA: {cfg['isa_desc']}\n"
            f"Source: https://github.com/servil-software-factory/BLAKE3 @ {rev}\n"
            f"Properties: pure C99 + Z3-proved GNU assembly; zero Rust, zero dispatchers, zero IFUNC, zero constructors, zero syscalls (early-seccomp safe).\n"
            f"License: MIT OR Apache-2.0 OR TGPPL-1.0\n"
        )
        (dst / "README").write_text(readme, encoding="utf-8")

        for p in sorted(dst.iterdir()):
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            manifest_lines.append(f"{h}  crypto_hash/blake3/{name}/{p.name}")

    (out_dir / "SHA256SUMS").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    print(f"Exported {len(names)} SUPERCOP implementations from BLAKE3@{rev[:12]} -> {base}")


def write_reproducible_tarball(out_dir: Path, tar_path: Path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        files = sorted(p for p in out_dir.rglob("*") if p.is_file())
        for f in files:
            rel = f.relative_to(out_dir).as_posix()
            data = f.read_bytes()
            ti = tarfile.TarInfo(name=rel)
            ti.size = len(data)
            ti.mtime = 0
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    with tar_path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            gz.write(buf.getvalue())
    sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    print(f"Wrote deterministic SUPERCOP tarball -> {tar_path} (SHA-256 {sha})")


HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include "crypto_hash.h"
#if defined(__linux__)
#include <sys/prctl.h>
#include <linux/seccomp.h>
#include <unistd.h>
#include <sys/syscall.h>
#endif

static void fill_pattern(uint8_t *buf, size_t len) {
    for (size_t i = 0; i < len; i++) buf[i] = (uint8_t)(i % 251u);
}

static void write_hex_line(size_t len, const uint8_t digest[32]) {
    static const char hex[] = "0123456789abcdef";
    char line[96];
    int p = 0;
    size_t v = len;
    char rev[24];
    int r = 0;
    if (v == 0) rev[r++] = '0';
    while (v > 0) { rev[r++] = (char)('0' + (v % 10)); v /= 10; }
    while (r > 0) line[p++] = rev[--r];
    line[p++] = ' ';
    for (int i = 0; i < 32; i++) {
        line[p++] = hex[digest[i] >> 4];
        line[p++] = hex[digest[i] & 0xF];
    }
    line[p++] = '\n';
#if defined(__linux__)
    if (write(1, line, (size_t)p) != p) syscall(SYS_exit, 5);
#else
    fwrite(line, 1, (size_t)p, stdout);
#endif
}

int main(void) {
    static const size_t lens[] = {
        0, 1, 2, 3, 4, 5, 6, 7, 8, 63, 64, 65, 127, 128, 129,
        1023, 1024, 1025, 2048, 2049, 3072, 4096, 5120, 6144, 7168,
        8192, 8193, 15360, 16384, 16385, 31744, 32768, 32769, 65536, 102400, 131072
    };
    const size_t max_len = 131072;
    uint8_t *buf = (uint8_t *)malloc(max_len);
    if (!buf) return 2;
    fill_pattern(buf, max_len);

#if defined(__linux__)
    /* Enter SECCOMP_MODE_STRICT BEFORE invoking crypto_hash:
     * only read(2), write(2), _exit(2), sigreturn(2) are permitted! */
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_STRICT) != 0) {
        perror("prctl(SECCOMP_MODE_STRICT)");
        return 3;
    }
#endif

    for (size_t i = 0; i < sizeof(lens) / sizeof(lens[0]); i++) {
        uint8_t out[32];
        if (crypto_hash(out, buf, (unsigned long long)lens[i]) != 0) {
#if defined(__linux__)
            syscall(SYS_exit, 4);
#endif
            return 4;
        }
        write_hex_line(lens[i], out);
    }

#if defined(__linux__)
    /* Under SECCOMP_MODE_STRICT, normal exit() calls exit_group() which SIGKILLs; use _exit(SYS_exit). */
    syscall(SYS_exit, 0);
#endif
    free(buf);
    return 0;
}
"""


def detect_host_targets() -> list[str]:
    m = platform.machine().lower()
    out = ["servil_ref"]
    if m in ("x86_64", "amd64"):
        flags = ""
        if Path("/proc/cpuinfo").exists():
            flags = Path("/proc/cpuinfo").read_text(errors="ignore").lower()
        out.append("servil_sse41")
        if "avx2" in flags:
            out.append("servil_avx2")
        if "avx512f" in flags and "avx512vl" in flags:
            out.append("servil_avx512")
    elif m in ("aarch64", "arm64"):
        out.append("servil_neon")
        flags = ""
        if Path("/proc/cpuinfo").exists():
            flags = Path("/proc/cpuinfo").read_text(errors="ignore").lower()
        if "sha3" in flags or platform.system() == "Darwin":
            out.append("servil_neon_sha3")
        if "sme2" in flags or platform.system() == "Darwin":
            if platform.system() == "Darwin":
                try:
                    has_sme2 = subprocess.check_output(["sysctl", "-n", "hw.optional.arm.FEAT_SME2"], text=True).strip() == "1"
                except Exception:
                    has_sme2 = False
                if has_sme2:
                    out.append("servil_sme2")
            else:
                out.append("servil_sme2")
    elif m == "riscv64":
        out.append("servil_riscv64")
    return out


def verify_impl(out_dir: Path, name: str, cc: str):
    sys.path.insert(0, str(ROOT / "tools"))
    import blake3_ref

    impl_dir = out_dir / "crypto_hash" / "blake3" / name
    with tempfile.TemporaryDirectory(prefix=f"supercop-{name}-") as td:
        td_p = Path(td)
        (td_p / "crypto_hash.h").write_text(
            '#include "api.h"\nint crypto_hash(unsigned char *out, const unsigned char *in, unsigned long long inlen);\n',
            encoding="utf-8",
        )
        (td_p / "harness.c").write_text(HARNESS_C, encoding="utf-8")

        # 1. Compile hash.c + all .S files into standalone object files and check binary hygiene
        objs = []
        for src in [impl_dir / "hash.c", *sorted(impl_dir.glob("*.S"))]:
            obj = td_p / (src.name + ".o")
            subprocess.run(
                [cc, "-O3", "-fPIC", "-Wall", "-Wextra", "-Werror", "-I", str(td_p), "-I", str(impl_dir), "-c", str(src), "-o", str(obj)],
                check=True,
            )
            objs.append(obj)

        # Hygiene check on hash.c.o + *.S.o (before linking harness):
        # ZERO IFUNC, ZERO .init_array/.ctors constructors, ZERO undefined external symbols!
        if shutil.which("readelf"):
            re_sym = subprocess.check_output(["readelf", "-sW", *[str(o) for o in objs]], text=True)
            if "IFUNC" in re_sym:
                raise RuntimeError(f"{name}: forbidden IFUNC symbol found!")
            re_sec = subprocess.check_output(["readelf", "-SW", *[str(o) for o in objs]], text=True)
            for bad_sec in (".init_array", ".ctors", ".preinit_array"):
                if bad_sec in re_sec:
                    raise RuntimeError(f"{name}: forbidden constructor section {bad_sec} found!")
        if shutil.which("nm") and platform.system() == "Linux":
            # Link all impl objects with -r (relocatable) and assert ZERO unresolved external symbols!
            merged = td_p / "impl_merged.o"
            subprocess.run(["ld", "-r", *[str(o) for o in objs], "-o", str(merged)], check=True)
            undef = [ln.strip() for ln in subprocess.check_output(["nm", "-u", str(merged)], text=True).splitlines() if ln.strip()]
            # Allow only compiler-emitted libc/stack-protector intrinsics
            allowed = ("memcpy", "memset", "memmove", "__stack_chk_fail", "__stack_chk_guard", "_GLOBAL_OFFSET_TABLE_")
            disallowed = [u for u in undef if not any(ok in u for ok in allowed)]
            if disallowed:
                raise RuntimeError(f"{name}: unexpected external symbols: {disallowed}")

        # 2. Link harness + run under Linux SECCOMP_MODE_STRICT and verify every vector against blake3_ref.py
        exe = td_p / "test_bin"
        subprocess.run(
            [cc, "-O3", "-I", str(td_p), "-I", str(impl_dir), str(td_p / "harness.c"), *[str(o) for o in objs], "-o", str(exe)],
            check=True,
        )
        res = subprocess.check_output([str(exe)], text=True)
        lines = [ln.strip() for ln in res.splitlines() if ln.strip()]
        if len(lines) != 36:
            raise RuntimeError(f"{name}: expected 36 vector outputs, got {len(lines)}")
        for ln in lines:
            len_s, got_hex = ln.split()
            n = int(len_s)
            data = bytes(i % 251 for i in range(n))
            h = blake3_ref.Hasher()
            h.update(data)
            exp_hex = h.hexdigest()
            if got_hex != exp_hex:
                raise RuntimeError(f"{name}: MISMATCH at len={n}: got {got_hex}, expected {exp_hex}")
        seccomp_note = " + SECCOMP_MODE_STRICT" if platform.system() == "Linux" else ""
        print(f"  [PASS] {name:<18} ({len(lines)} vectors 0..131072 B, 0 IFUNC, 0 init_array, 0 syscalls{seccomp_note})")


def main():
    ap = argparse.ArgumentParser(description="Deterministic zero-Rust SUPERCOP exporter for BLAKE3-Servil")
    ap.add_argument("--out", type=Path, default=ROOT / "tmp" / "supercop", help="Output directory")
    ap.add_argument("--only", nargs="+", choices=list(TARGETS.keys()), help="Export subset of targets")
    ap.add_argument("--tarball", type=Path, default=None, help="Optional deterministic .tar.gz output path")
    ap.add_argument("--verify", action="store_true", help="Compile and verify all host-compatible targets")
    ap.add_argument("--cc", default=os.environ.get("CC", "cc"), help="C compiler for --verify")
    args = ap.parse_args()

    export_all(args.out, args.only)
    if args.tarball:
        write_reproducible_tarball(args.out, args.tarball)
    if args.verify:
        targets = args.only or detect_host_targets()
        print(f"Verifying {len(targets)} host-compatible targets with {args.cc}:")
        for t in targets:
            verify_impl(args.out, t, args.cc)


if __name__ == "__main__":
    main()
