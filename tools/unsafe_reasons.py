#!/usr/bin/env python3
"""Every `unsafe` block, `unsafe impl`, and `debug_assert*!` in shipped Rust code says why.

    python3 tools/unsafe_reasons.py

Uses `rustc`'s own parser (`RUSTC_BOOTSTRAP=1 rustc --edition=2024
-Z parse-crate-root-only -Z unpretty=ast-tree -`) — zero hand-rolled Python
Rust lexing or `#[cfg(test)]` parsing — to locate:
  - every `#[cfg(...)]` test-only AST node (excluded cleanly by `rustc`'s AST),
  - every string/raw-string/byte-string/C-string/char literal (blanked before
    extracting real `//` and nested `/* ... */` comments so strings can never
    spoof a rationale),
  - every non-test `unsafe { ... }` block, `unsafe impl`, and `debug_assert*!`
    invocation (including inside `macro_rules!` / macro `TokenStream`s).

A reason for `unsafe` is a non-empty `Sound:` comment in the eight lines above
the block (blocks that stand together share one), or inline/trailing on that
site alone. A reason for `debug_assert*!` is a non-empty `Debug-only:` comment
directly attached above (or inline/trailing on that invocation alone).

Covers every shipped `.rs` file across all shipped crates (`src/`, `build/`,
`threads/src/`, `version/src/`, plus `build.rs`, `threads/build.rs` if present,
`version/build.rs`, and `version/build_version.rs`), excluding only the explicit
list of test-only source files (`TEST_ONLY_FILES`).

Why: the 0.10.0 audit's memory-safety findings were in files whose unsafe
blocks stated no reason (`threads/src/pipeline.rs` had 79 and none), while
the files that state theirs had none (BLAKE3 #411, #417, #418, #427).
"""

import bisect
from concurrent.futures import ThreadPoolExecutor
import glob
import hashlib
import os
import re
import subprocess
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHIPPED_DIRS = ("src/", "build/", "threads/src/", "version/src/")
SHIPPED_GLOBS = tuple(f"{d}**/*.rs" for d in SHIPPED_DIRS)
SHIPPED_SINGLE = ("build.rs", "threads/build.rs", "version/build.rs", "version/build_version.rs")
# Explicit allowlist of source files inside `*/src/` that are compiled ONLY
# under `#[cfg(test)]`. Never exclude by filename suffix (e.g. `src/self_test.rs`
# is shipped startup code!).
TEST_ONLY_FILES = frozenset({
    "src/test.rs",
    "src/test_support.rs",
    "src/lifecycle_counts.rs",
    "src/ffi_avx512_32_guard_tests.rs",
    "threads/src/forms_test.rs",
})
REACH = 8
SOUND_RE = re.compile(r"Sound:(?:(?!/\*|\*/)[\W_])*[^\W_]")
DEBUG_ONLY_RE = re.compile(r"Debug-only:(?:(?!/\*|\*/)[\W_])*[^\W_]")

_SPAN_RE = re.compile(r"^(?:span|close): <anon>:(\d+):(\d+): (\d+):(\d+) \(#\d+\),?$")
_DEBUG_ASSERT_NAMES = frozenset({"debug_assert", "debug_assert_eq", "debug_assert_ne"})
_LIT_KINDS = ("kind: Str", "kind: ByteStr", "kind: CStr", "kind: Char", "kind: Byte,")
_RAW_LIT_PREFIXES = ("kind: StrRaw(", "kind: ByteStrRaw(", "kind: CStrRaw(")
_TRACKED_HEADS = frozenset({
    "kind: Lit", "kind: Literal", "kind: Normal", "kind: Impl",
    "kind: Expr", "kind: Semi", "kind: Let", "kind: Local", "kind: MacCall",
    "kind: Item", "of_trait: Some", "kind: Ident",
})
_STMT_PAYLOAD_KINDS = frozenset({"kind: Expr", "kind: Semi", "kind: Let", "kind: Local", "kind: MacCall", "kind: Item"})
_AST_CACHE = {}
_AST_CACHE_LOCK = threading.Lock()


def is_test_file(rel):
    return rel.replace(os.sep, "/") in TEST_ONLY_FILES


def is_shipped_path(rel):
    rel = rel.replace(os.sep, "/")
    if rel in SHIPPED_SINGLE:
        return True
    if not rel.endswith(".rs") or not any(rel.startswith(p) for p in SHIPPED_DIRS):
        return False
    return not is_test_file(rel)


def shipped_files():
    found = set()
    for pat in SHIPPED_GLOBS:
        for full in glob.glob(os.path.join(ROOT, pat), recursive=True):
            rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
            if is_shipped_path(rel):
                found.add(rel)
    for rel in SHIPPED_SINGLE:
        if os.path.isfile(os.path.join(ROOT, rel)):
            found.add(rel)
    return sorted(found)


def _cfg_tokens_require_test(items):
    """True iff a `rustc`-tokenized `cfg(...)` argument token list can only hold
    when `test` is set. Operates strictly on `rustc`'s AST `TokenStream` (comments
    stripped, string literals tokenized as `("_other_",)`), so comments or strings
    inside `#[cfg(...)]` can never spoof `test` or `all(..., test, ...)`."""
    # Trim trailing comma if any (`#[cfg(all(test,))]`).
    toks = list(items)
    while toks and toks[-1] == ",":
        toks.pop()
    if toks == [("ident", "test")]:
        return True
    if len(toks) == 2 and toks[0] == ("ident", "all") and isinstance(toks[1], tuple) and toks[1][0] == "paren":
        parts, cur = [], []
        for elem in toks[1][1]:
            if elem == ",":
                parts.append(cur)
                cur = []
            else:
                cur.append(elem)
        if cur:
            parts.append(cur)
        return any(_cfg_tokens_require_test(part) for part in parts)
    return False


def _line_starts(text):
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


def _blank_spans(text, spans):
    if not spans:
        return text
    chars = list(text)
    for s, e in spans:
        for i in range(s, min(e, len(chars))):
            if chars[i] != "\n":
                chars[i] = " "
    return "".join(chars)


def _scan_comments(text, lit_spans):
    """Blank `rustc`-identified string/char `lit_spans`, then extract all real
    `//` and nested `/* ... */` comments. Returns `(code_no_comm, comm_text,
    tokens)` where `tokens` is `[(start, end, body), ...]`."""
    clean = _blank_spans(text, lit_spans)
    n = len(clean)
    code_out = list(clean)
    comm_out = ["\n" if ch == "\n" else " " for ch in clean]
    tokens = []
    i = 0
    while i < n:
        ch = clean[i]
        if ch == "/" and i + 1 < n and clean[i + 1] == "/":
            start = i
            while i < n and clean[i] != "\n":
                code_out[i] = " "
                comm_out[i] = clean[i]
                i += 1
            tokens.append((start, i, clean[start + 2:i]))
            continue
        if ch == "/" and i + 1 < n and clean[i + 1] == "*":
            start = i
            depth = 1
            code_out[i] = code_out[i + 1] = " "
            comm_out[i], comm_out[i + 1] = "/", "*"
            i += 2
            while i < n and depth > 0:
                if clean[i] == "/" and i + 1 < n and clean[i + 1] == "*":
                    depth += 1
                    code_out[i] = code_out[i + 1] = " "
                    comm_out[i], comm_out[i + 1] = "/", "*"
                    i += 2
                elif clean[i] == "*" and i + 1 < n and clean[i + 1] == "/":
                    depth -= 1
                    code_out[i] = code_out[i + 1] = " "
                    comm_out[i], comm_out[i + 1] = "*", "/"
                    i += 2
                elif clean[i] == "\n":
                    i += 1
                else:
                    code_out[i] = " "
                    comm_out[i] = clean[i]
                    i += 1
            body_end = i - 2 if depth == 0 else i
            tokens.append((start, i, clean[start + 2:body_end]))
            continue
        i += 1
    return "".join(code_out), "".join(comm_out), tokens


def _extend_trailing_test_comments(code_no_comm, tokens, test_spans):
    """Extend each `#[cfg(test)]` span across any comment token that begins on
    the same line immediately after that span (with only whitespace between),
    so multi-line trailing block comments on a test statement cannot leak a
    rationale into the next shipped line."""
    if not test_spans or not tokens:
        return test_spans
    tok_starts = [t[0] for t in tokens]
    out = []
    for s, e in test_spans:
        end = e
        idx = bisect.bisect_left(tok_starts, end)
        while idx < len(tokens):
            t_s, t_e, _ = tokens[idx]
            gap = code_no_comm[e:t_s]
            if "\n" in gap or gap.strip():
                break
            end = max(end, t_e)
            idx += 1
        out.append((s, end))
    return out


def _parse_rust_ast(text):
    """Stream `rustc --edition=2024 -Z parse-crate-root-only -Z unpretty=ast-tree -`
    line-by-line into compiler-authoritative source-offset facts. Fails closed
    on any `rustc` syntax/invocation error or unexpected AST structure."""
    norm = text.replace("\r\n", "\n")
    key = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    with _AST_CACHE_LOCK:
        cached = _AST_CACHE.get(key)
    if cached is not None:
        return cached

    starts = _line_starts(norm)
    tlen = len(norm)
    env = {**os.environ, "RUSTC_BOOTSTRAP": "1"}
    proc = subprocess.Popen(
        ["rustc", "--edition=2024", "-Z", "parse-crate-root-only", "-Z", "unpretty=ast-tree", "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    stdin_err, stderr_chunks = [], []

    def _feed():
        try:
            proc.stdin.write(norm.encode("utf-8"))
        except OSError as exc:
            stdin_err.append(exc)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _drain_err():
        try:
            stderr_chunks.append(proc.stderr.read())
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    t_in = threading.Thread(target=_feed, daemon=True)
    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_in.start()
    t_err.start()

    test_spans, lit_spans, stack = [], [], []
    saw_crate = saw_root_close = False
    root_frame = None

    def to_off(m):
        l1, c1, l2, c2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        s = max(0, min(starts[l1 - 1] + (c1 - 1) if 1 <= l1 <= len(starts) else 0, tlen))
        e = max(s, min(starts[l2 - 1] + (c2 - 1) if 1 <= l2 <= len(starts) else tlen, tlen))
        return s, e

    def _close_frame(f):
        nonlocal saw_root_close, root_frame
        kind = f["kind"]
        parent = stack[-1] if stack else None

        # 1. String/char literals -> `lit_spans`.
        if kind == "StrLit" and f["span"] is not None:
            lit_spans.append(f["span"])
        elif kind in ("Lit", "kind: Lit", "kind: Literal") and f["str_lit"] and parent is not None:
            parent["str_lit"] = True
        elif kind in ("Expr", "Token", "MetaItemLit") and f["str_lit"] and f["span"] is not None:
            lit_spans.append(f["span"])

        # 2. `#[cfg(...)]` attributes -> structured `TokenStream` evaluation (immune
        #    to comments/string literals inside `#[cfg(...)]`).
        if kind == "Token(" and parent is not None and parent["in_attrs"] and parent["in_ts"]:
            ident, _is_bang, _is_pound, _sp = f["tok"]
            if ident is not None:
                parent["cfg_toks"].append(("ident", ident))
            elif f["tok_comma"]:
                parent["cfg_toks"].append(",")
            else:
                parent["cfg_toks"].append(("other",))
        elif kind == "Delimited" and parent is not None and parent["in_attrs"] and parent["in_ts"]:
            tag = "paren" if f["delim"] == "Parenthesis" else "other"
            parent["cfg_toks"].append((tag, tuple(f["cfg_toks"])))
        elif kind in ("[", "TokenStream", "DelimArgs", "args: Delimited") and f["cfg_toks"] and parent is not None and parent["in_attrs"]:
            parent["cfg_toks"].extend(f["cfg_toks"])
        elif kind == "AttrItem" and parent is not None:
            if f["attr_path"] == ["cfg"] and _cfg_tokens_require_test(f["cfg_toks"]):
                parent["attr_cfg_test"] = True
        elif kind in ("NormalAttr", "kind: Normal") and f["attr_cfg_test"] and parent is not None:
            parent["attr_cfg_test"] = True
        elif kind == "Attribute" and len(stack) >= 2 and f["span"] is not None:
            owner = stack[-2]
            a_s, _a_e = f["span"]
            if owner["attr_start"] is None or a_s < owner["attr_start"]:
                owner["attr_start"] = a_s
            if f["attr_cfg_test"]:
                owner["cfg_test"] = True

        # 3. `unsafe impl` propagation (`TraitImplHeader` -> `Item`).
        if kind in ("TraitImplHeader", "of_trait: Some", "Impl", "kind: Impl") and f["u_impl"] and parent is not None:
            parent["u_impl"] = True

        # 4. `MacCall` (`debug_assert*!`).
        if kind == "Path" and parent is not None:
            if parent["kind"] == "AttrItem":
                parent["attr_path"] = f["path_segs"]
            elif parent["kind"] == "MacCall":
                parent["path_segs"] = f["path_segs"]
                parent["mac_span"] = f["span"]
        elif kind in ("DelimSpan", "DelimArgs") and f["close"] is not None and parent is not None:
            parent["close"] = f["close"]
        elif kind == "MacCall" and f["path_segs"] and f["path_segs"][-1] in _DEBUG_ASSERT_NAMES and f["mac_span"] is not None:
            s = f["mac_span"][0]
            e = f["close"][1] if f["close"] is not None else f["mac_span"][1]
            f["debug_sites"].append((s, e))

        # 5. `Block { rules: Unsafe(UserProvided) }` and `Item`.
        if kind == "Block" and f["u_block"] and f["span"] is not None:
            s, e = f["span"]
            f["unsafe_sites"].append((s, e, False, s))
        elif kind == "Item" and f["span"] is not None and not f["cfg_test"]:
            s, e = f["span"]
            a_s = min(f["attr_start"], s) if f["attr_start"] is not None else s
            f["item_spans"].append((s, e, a_s))
            if f["u_impl"]:
                f["unsafe_sites"].append((s, e, True, a_s))

        # 6. Macro `TokenStream` matching (strictly outside `attrs:`).
        if kind == "Token" and parent is not None and parent["kind"] == "Token(":
            parent["tok"] = (f["tok_ident"], f["tok_bang"], f["tok_pound"], f["span"])
            parent["tok_comma"] = f["tok_comma"]
        elif kind == "Token(" and parent is not None and parent["in_ts"] and not parent["in_attrs"]:
            ident, is_bang, is_pound, sp = f["tok"]
            prev = parent["ts_prev"]
            if prev is not None and prev[0] == "unsafe" and ident == "impl" and sp is not None:
                a_s = min(parent["ts_attr"], prev[1]) if parent["ts_attr"] is not None else prev[1]
                parent["ts_pending_impl"] = (prev[1], sp[1], a_s)
                parent["ts_prev"] = parent["ts_attr"] = None
            elif prev is not None and prev[0] == "da" and is_bang:
                parent["ts_prev"], parent["ts_attr"] = ("da_bang", prev[1]), None
            elif is_pound and sp is not None:
                parent["ts_prev"] = ("pound", sp[0])
            elif ident == "unsafe" and sp is not None:
                parent["ts_prev"] = ("unsafe", sp[0])
            elif ident in _DEBUG_ASSERT_NAMES and sp is not None:
                parent["ts_prev"], parent["ts_attr"] = ("da", sp[0]), None
            else:
                parent["ts_prev"] = parent["ts_attr"] = None
        elif kind == "Delimited" and parent is not None and parent["in_ts"] and not parent["in_attrs"]:
            prev = parent["ts_prev"]
            end_off = f["close"][1] if f["close"] is not None else None
            if parent["ts_pending_impl"] is not None and f["delim"] == "Brace" and end_off is not None:
                u_s, _impl_e, a_s = parent["ts_pending_impl"]
                parent["unsafe_sites"].append((u_s, end_off, True, a_s))
                parent["ts_pending_impl"] = None
                parent["ts_prev"] = parent["ts_attr"] = None
            elif prev is not None and prev[0] == "pound" and f["delim"] == "Bracket":
                if parent["ts_attr"] is None:
                    parent["ts_attr"] = prev[1]
                parent["ts_prev"] = None
            elif prev is not None and prev[0] == "unsafe" and f["delim"] == "Brace" and end_off is not None:
                parent["unsafe_sites"].append((prev[1], end_off, False, prev[1]))
                parent["ts_prev"] = parent["ts_attr"] = None
            elif prev is not None and prev[0] == "da_bang" and end_off is not None:
                parent["debug_sites"].append((prev[1], end_off))
                parent["ts_prev"] = parent["ts_attr"] = None
            else:
                parent["ts_prev"] = parent["ts_attr"] = None

        # Flush any macro `unsafe impl` whose body brace wasn't seen (e.g. malformed/metavar body).
        if f["ts_pending_impl"] is not None:
            u_s, impl_e, a_s = f["ts_pending_impl"]
            f["unsafe_sites"].append((u_s, impl_e, True, a_s))
            f["ts_pending_impl"] = None

        # 7. `#[cfg(test)]` subtree drop + `test_spans` recording.
        if f["cfg_test"]:
            if kind == "Crate":
                test_spans.append((0, tlen))
            elif parent is not None and parent["kind"] in _STMT_PAYLOAD_KINDS and len(stack) >= 2 and stack[-2]["kind"] == "Stmt":
                gp = stack[-2]
                gp["cfg_test"] = True
                s = f["attr_start"] if f["attr_start"] is not None else (f["span"][0] if f["span"] is not None else None)
                if s is not None:
                    gp["attr_start"] = s if gp["attr_start"] is None else min(gp["attr_start"], s)
            elif f["span"] is not None:
                s, e = f["span"]
                if f["attr_start"] is not None:
                    s = min(s, f["attr_start"])
                test_spans.append((s, e))
            return

        # 8. Propagate non-test sites upward.
        if parent is not None:
            if f["unsafe_sites"]:
                parent["unsafe_sites"].extend(f["unsafe_sites"])
            if f["debug_sites"]:
                parent["debug_sites"].extend(f["debug_sites"])
            if f["item_spans"]:
                parent["item_spans"].extend(f["item_spans"])
        else:
            saw_root_close = True
            root_frame = f

    try:
        for raw_line in proc.stdout:
            line = raw_line.decode("utf-8", "replace")
            stripped = line.strip()
            if not stripped or stripped.startswith("LazyAttrTokenStream("):
                continue
            if stripped in ("}", "},", ")", "),", "]", "],"):
                if stack:
                    _close_frame(stack.pop())
                continue

            cur = stack[-1] if stack else None
            last = stripped[-1]
            if last in ("{", "(", "[") and not stripped.endswith(("{}", "()", "[]")):
                head = stripped[:-1].strip()
                if stripped == "Crate {" and line[0] == "C":
                    saw_crate, kind = True, "Crate"
                elif stripped == "Token(":
                    kind = "Token("
                elif stripped.startswith("args: Delimited("):
                    kind = "args: Delimited"
                elif head in _TRACKED_HEADS:
                    kind = head
                elif stripped.startswith("attrs:"):
                    kind = "attrs"
                elif stripped.startswith("rules: Unsafe("):
                    kind = "rules: Unsafe"
                    if cur is not None:
                        cur["u_block"] = True
                elif stripped.startswith("safety: Unsafe("):
                    kind = "safety: Unsafe"
                    if cur is not None and cur["kind"] == "TraitImplHeader":
                        cur["u_impl"] = True
                elif stripped.startswith(_RAW_LIT_PREFIXES):
                    kind = "raw_lit"
                    if cur is not None:
                        cur["str_lit"] = True
                else:
                    kind = (head.rsplit(": ", 1)[1] if ": " in head else head) or last
                stack.append({
                    "kind": kind, "span": None, "close": None, "attr_start": None,
                    "cfg_test": False,
                    "in_attrs": (cur["in_attrs"] if cur is not None else False) or stripped.startswith("attrs:"),
                    "in_ts": (cur["in_ts"] if cur is not None else False) or "TokenStream(" in stripped,
                    "unsafe_sites": [], "debug_sites": [], "item_spans": [],
                    "str_lit": False, "u_block": False, "u_impl": False,
                    "attr_cfg_test": False, "attr_path": [], "cfg_toks": [],
                    "path_segs": [], "mac_span": None,
                    "tok_ident": None, "tok_bang": False, "tok_pound": False, "tok_comma": False,
                    "tok": (None, False, False, None), "delim": None,
                    "ts_prev": None, "ts_attr": None, "ts_pending_impl": None,
                })
                continue

            if cur is None:
                continue

            if stripped.startswith(("span: <anon>:", "close: <anon>:")):
                m = _SPAN_RE.match(stripped)
                if m:
                    cur["span" if stripped[0] == "s" else "close"] = to_off(m)
            elif cur["kind"] == "Lit" and stripped.startswith(_LIT_KINDS):
                cur["str_lit"] = True
            elif cur["kind"] == "PathSegment" and stripped.startswith("ident: "):
                if len(stack) >= 3 and stack[-3]["kind"] == "Path":
                    stack[-3]["path_segs"].append(stripped[7:].rstrip(",").split("#", 1)[0])
            elif cur["kind"] == "kind: Ident" and stripped.startswith('"') and stripped.endswith('",'):
                if len(stack) >= 2 and stack[-2]["kind"] == "Token":
                    stack[-2]["tok_ident"] = stripped[1:-2]
            elif cur["kind"] == "Token" and stripped == "kind: Bang,":
                cur["tok_bang"] = True
            elif cur["kind"] == "Token" and stripped == "kind: Pound,":
                cur["tok_pound"] = True
            elif cur["kind"] == "Token" and stripped == "kind: Comma,":
                cur["tok_comma"] = True
            elif cur["kind"] == "Delimited" and stripped in ("Brace,", "Parenthesis,", "Bracket,"):
                cur["delim"] = stripped[:-1]
            elif cur["kind"] == "rules: Unsafe" and stripped == "CompilerGenerated,":
                if len(stack) >= 2:
                    stack[-2]["u_block"] = False
    except BaseException:
        try:
            proc.kill()
        except OSError:
            pass
        raise
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        t_in.join()
        t_err.join()
        rc = proc.wait()

    stderr_text = b"".join(stderr_chunks).decode("utf-8", "replace")
    if stdin_err or rc != 0:
        raise RuntimeError(f"unsafe_reasons: rustc AST parse failed (rc={rc}): {stderr_text.strip()[:400]}")
    if not saw_crate or not saw_root_close or root_frame is None:
        raise RuntimeError("unsafe_reasons: unexpected rustc ast-tree output (missing Crate root)")

    code_no_comm, comm_text, comm_tokens = _scan_comments(norm, sorted(lit_spans))
    test_spans = _extend_trailing_test_comments(code_no_comm, comm_tokens, sorted(test_spans))
    masked = _blank_spans(code_no_comm, test_spans)
    masked_comm = _blank_spans(comm_text, test_spans)

    result = (
        norm, starts, masked, masked_comm, test_spans,
        sorted(set(root_frame["unsafe_sites"])),
        sorted(set(root_frame["debug_sites"])),
        sorted(set(root_frame["item_spans"])),
    )
    with _AST_CACHE_LOCK:
        _AST_CACHE[key] = result
    return result


def mask_test_items(text):
    """Return `text` with every `#[cfg(test)]` AST node blanked out to spaces."""
    norm, _s, _m, _mc, test_spans, _u, _d, _i = _parse_rust_ast(text)
    return _blank_spans(norm, test_spans)


def masked_code(text):
    """Return `(masked_code, comment_text)` with literals, comments, and
    `#[cfg(test)]` nodes blanked."""
    _n, _s, masked, masked_comm, _ts, _u, _d, _i = _parse_rust_ast(text)
    return masked, masked_comm


def _comment_has_reason(comm_slice, pattern):
    _, _, tokens = _scan_comments(comm_slice, ())
    return any(pattern.search(body) for _, _, body in tokens)


def _lines_with_reason(comm_text, starts, pattern):
    lines = set()
    _, _, tokens = _scan_comments(comm_text, ())
    for start, _end, body in tokens:
        for m in pattern.finditer(body):
            lines.add(bisect.bisect_right(starts, start + 2 + m.start()) - 1)
    return lines


def _span_lines(spans, starts):
    lines = set()
    for s, e in spans:
        if e > s:
            lo = bisect.bisect_right(starts, s) - 1
            hi = bisect.bisect_right(starts, e - 1) - 1
            lines.update(range(lo, hi + 1))
    return lines


def _last_test_span_end_in(spans, lo, hi):
    best = -1
    for s, e in spans:
        if s < hi and e > lo and e <= hi:
            best = max(best, e)
    return best


def _has_unmatched_close_brace(line):
    depth = 0
    for ch in line:
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth == 0:
                return True
            depth -= 1
    return False


def _inline_prefix_window_and_boundary(prefix, line_start, comm_text):
    bracket_depth = 0
    win_start = 0
    hit_boundary = False
    open_braces = []
    closed_ranges = []
    for i, ch in enumerate(prefix):
        if ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif ch == ";" and bracket_depth == 0:
            win_start, hit_boundary = i + 1, True
        elif ch == ",":
            win_start = i + 1
        elif ch == "{":
            open_braces.append(i)
        elif ch == "}":
            if open_braces:
                b_start = open_braces.pop()
                if re.match(r"\s*else\b", prefix[i + 1:]):
                    closed_ranges.append((b_start, i + 1))
                else:
                    win_start, hit_boundary = i + 1, True
            else:
                win_start, hit_boundary = i + 1, True
    if open_braces and open_braces[-1] >= win_start and hit_boundary:
        win_start = max(win_start, open_braces[-1] + 1)

    pos = win_start
    for c_lo, c_hi in sorted(closed_ranges):
        if c_hi <= pos:
            continue
        if c_lo > pos and _comment_has_reason(comm_text[line_start + pos:line_start + c_lo], SOUND_RE):
            return True, hit_boundary
        pos = max(pos, c_hi)
    if pos < len(prefix) and _comment_has_reason(comm_text[line_start + pos:line_start + len(prefix)], SOUND_RE):
        return True, hit_boundary
    return False, hit_boundary


def _has_reason_above_pos(
    masked, masked_lines, starts, comm_text, sound_lines, test_spans, test_lines, attr_start, site_start, outer_open_line=-1
):
    top_ln = bisect.bisect_right(starts, attr_start) - 1
    span_end = _last_test_span_end_in(test_spans, starts[top_ln], site_start)
    eff_start = max(attr_start, span_end) if span_end != -1 else attr_start
    if _comment_has_reason(comm_text[eff_start:site_start], SOUND_RE):
        return True
    if span_end != -1 or masked[starts[top_ln]:attr_start].strip():
        return False
    for above in range(top_ln - 1, max(0, top_ln - REACH) - 1, -1):
        if above in test_lines or masked_lines[above].strip() or (outer_open_line != -1 and above <= outer_open_line):
            return False
        if above in sound_lines:
            return True
    return False


def _narrowest_item(item_spans, site_start):
    best = None
    for s, e, a in item_spans:
        if s <= site_start < e and (best is None or (e - s) < (best[1] - best[0])):
            best = (s, e, a)
    return best


def _matching_open_brace(masked, site_start, site_end):
    """Find the opening `{` matching the closing `}` at the end of an `unsafe impl`
    body (walking backward from `site_end` so const generics like `A<{ 1 << 2 }>`
    never confuse the body's `{`). Returns -1 if no `{` is found."""
    close = masked.rfind("}", site_start, site_end)
    if close == -1:
        return -1
    depth = 0
    for i in range(close, site_start - 1, -1):
        ch = masked[i]
        if ch == "}":
            depth += 1
        elif ch == "{":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _trailing_right_bound(masked, site_end, end_line_end, next_site_start, test_spans):
    """Compute the trailing comment bound strictly after `site_end` on `end_idx`.
    Never crosses another `unsafe` site or `#[cfg(test)]` span on the same line,
    nor across `,` / sibling expressions / operators into another site's rationale."""
    if next_site_start is not None and site_end <= next_site_start < end_line_end:
        return site_end
    limit = end_line_end
    for ts_s, ts_e in test_spans:
        if site_end <= ts_s < limit and ts_e > ts_s:
            limit = min(limit, ts_s)
    tail = masked[site_end:limit]
    semi = tail.find(";")
    if semi != -1:
        if tail[semi + 1:].strip():
            return site_end
        before = tail[:semi].strip()
    else:
        before = tail.strip()
        if before.endswith(","):
            before = before[:-1].strip()
    # Allow closing delimiters (`}`, `)`, `]`) and balanced postfix `.method(...)`
    # chains (e.g. `unsafe { *p }.wrapping_add(1); // Sound:`), but reject `,`,
    # binary operators, unclosed openers (`else {`), or any non-delimiter token
    # appearing after an unmatched closing delimiter (`} else {`).
    depth = 0
    saw_unmatched_close = False
    for ch in before:
        if ch in "([{":
            if saw_unmatched_close:
                return site_end
            depth += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            else:
                saw_unmatched_close = True
        elif saw_unmatched_close and not ch.isspace():
            return site_end
        elif depth == 0 and ch in ",+-*/%&|^=<>!?":
            return site_end
    if depth != 0:
        return site_end
    return limit


def _leading_block_comment_end(masked, body_open, site_end):
    """Return the offset of the first non-whitespace code character inside
    `masked[body_open + 1:site_end]` (so comments immediately after `unsafe {`
    before any statement belong to the outer block, while comments after any
    statement or before a nested `unsafe` block do not)."""
    i = body_open + 1
    while i < site_end and masked[i].isspace():
        i += 1
    return i


def without_reason(text):
    """The lines (numbers from 1, and the line) of `text`'s non-test `unsafe`
    blocks and `unsafe impl` items that have no non-empty `Sound:` comment
    within `REACH` lines above or inline/trailing on that site alone."""
    norm, starts, masked, comm_text, test_spans, unsafe_sites, _d, item_spans = _parse_rust_ast(text)
    if not unsafe_sites:
        return []
    raw_lines = norm.split("\n")
    masked_lines = masked.split("\n")
    test_lines = _span_lines(test_spans, starts)
    sound_lines = _lines_with_reason(comm_text, starts, SOUND_RE)

    found = []
    for si, (site_start, site_end, is_impl, attr_start) in enumerate(unsafe_sites):
        idx = bisect.bisect_right(starts, site_start) - 1
        end_idx = bisect.bisect_right(starts, max(site_start, site_end - 1)) - 1
        line_start = starts[idx]
        end_line_end = starts[end_idx + 1] - 1 if end_idx + 1 < len(starts) else len(masked)

        span_end = _last_test_span_end_in(test_spans, line_start, site_start)
        eff_start = max(line_start, span_end) if span_end != -1 else line_start
        clamped_by_outer = False
        outer_limit = end_line_end
        outer_open_line = -1
        for os_s, os_e, os_impl, _os_a in unsafe_sites[:si]:
            if os_s < site_start < os_e:
                o_open = _matching_open_brace(masked, os_s, os_e) if os_impl else masked.find("{", os_s, os_e)
                if o_open == -1 or o_open >= site_start:
                    # Nested `unsafe` inside an `unsafe impl` const-generic `{ ... }` / array `[ ... ]` header.
                    open_stack = []
                    for p in range(os_s, site_start):
                        ch = masked[p]
                        if ch in "{[":
                            open_stack.append(p)
                        elif ch in "}]" and open_stack:
                            open_stack.pop()
                    o_open = open_stack[0] if open_stack else os_s
                if o_open != -1 and o_open < site_start:
                    outer_open_line = max(outer_open_line, bisect.bisect_right(starts, o_open) - 1)
                    if o_open + 1 > eff_start:
                        eff_start = o_open + 1
                        clamped_by_outer = True
                outer_limit = min(outer_limit, max(site_end, os_e - 1))
        ok, hit_boundary = _inline_prefix_window_and_boundary(masked[eff_start:site_start], eff_start, comm_text)
        if span_end != -1 or clamped_by_outer:
            hit_boundary = True

        if not ok:
            # Find the earliest nested `unsafe` site and earliest subsequent `unsafe` site.
            next_after = None
            first_nested = None
            for ns, _ne, _ni, _na in unsafe_sites[si + 1:]:
                if site_start < ns < site_end:
                    if first_nested is None:
                        first_nested = ns
                elif ns >= site_end:
                    next_after = ns
                    break
            trailing_end = _trailing_right_bound(masked, site_end, outer_limit, next_after, test_spans)
            if is_impl:
                # Never scan inside the `impl` `{ ... }` body (single-line or multi-line),
                # nor into a const-generic `{ ... }` / array-length `[ ... ]` holding a nested `unsafe`.
                body_open = _matching_open_brace(masked, site_start, site_end)
                header_end = body_open if body_open != -1 else site_end
                if first_nested is not None and first_nested < header_end:
                    open_stack = []
                    for p in range(site_start, first_nested):
                        ch = masked[p]
                        if ch in "{[":
                            open_stack.append(p)
                        elif ch in "}]" and open_stack:
                            open_stack.pop()
                    header_end = open_stack[0] if open_stack else first_nested
                ok = (
                    _comment_has_reason(comm_text[site_start:header_end], SOUND_RE)
                    or _comment_has_reason(comm_text[site_end:trailing_end], SOUND_RE)
                )
            else:
                body_open = masked.find("{", site_start, site_end)
                if body_open != -1 and (first_nested is not None or end_idx > idx):
                    # Multi-line or nested `unsafe { ... }`: allow header before `{`,
                    # leading comments inside `{` before the first code token (capped
                    # whenever `first_nested` exists so inner comments are never
                    # double-credited to both outer and inner `unsafe`), or trailing
                    # comment strictly after `site_end`.
                    lead_end = _leading_block_comment_end(masked, body_open, site_end)
                    if first_nested is not None:
                        open_ln = bisect.bisect_right(starts, body_open) - 1
                        nested_ln = bisect.bisect_right(starts, first_nested) - 1
                        if nested_ln > open_ln:
                            open_line_end = starts[open_ln + 1] - 1 if open_ln + 1 < len(starts) else len(masked)
                            lead_end = min(lead_end, open_line_end)
                        else:
                            lead_end = body_open
                    ok = (
                        _comment_has_reason(comm_text[site_start:lead_end], SOUND_RE)
                        or _comment_has_reason(comm_text[site_end:trailing_end], SOUND_RE)
                    )
                else:
                    ok = _comment_has_reason(comm_text[site_start:trailing_end], SOUND_RE)

        if not ok:
            if is_impl:
                if not clamped_by_outer:
                    ok = _has_reason_above_pos(
                        masked, masked_lines, starts, comm_text, sound_lines,
                        test_spans, test_lines, attr_start, site_start, outer_open_line,
                    )
            else:
                enclosing = _narrowest_item(item_spans, site_start)
                item_top = bisect.bisect_right(starts, enclosing[0]) - 1 if enclosing is not None else -1
                prior_in_item = enclosing is not None and any(
                    enclosing[0] <= ps < site_start for ps, _pe, _pi, _pa in unsafe_sites[:si]
                )
                if (
                    enclosing is not None
                    and item_top == idx
                    and not clamped_by_outer
                    and not prior_in_item
                    and span_end == -1
                    and not masked[line_start:enclosing[0]].strip()
                ):
                    ok = _has_reason_above_pos(
                        masked, masked_lines, starts, comm_text, sound_lines,
                        test_spans, test_lines, enclosing[2], enclosing[0], outer_open_line,
                    )
                elif not hit_boundary:
                    sibling_item_lines = _span_lines(
                        [(s, e) for s, e, _ in item_spans if not (s <= site_start < e)], starts
                    )
                    skip_depth = 0
                    for ln in range(idx - 1, max(0, idx - REACH) - 1, -1):
                        if (
                            ln in test_lines
                            or ln in sibling_item_lines
                            or (item_top != -1 and ln < item_top)
                            or (outer_open_line != -1 and ln <= outer_open_line)
                        ):
                            break
                        ml = masked_lines[ln]
                        if skip_depth == 0:
                            if not ml.strip():
                                if ln in sound_lines:
                                    ok = True
                                    break
                                continue
                            if ml.lstrip().startswith("}") and not re.match(r"^\s*\}\s*else\b", ml):
                                break
                            if ml.rstrip().endswith("}") and not re.match(r"^\s*\}\s*else\b", ml):
                                if _has_unmatched_close_brace(ml) or not re.match(r"^\s*unsafe\s*\{", ml):
                                    break
                            if "}" not in ml and ln in sound_lines:
                                ok = True
                                break
                        for ch in reversed(ml):
                            if ch == "}":
                                skip_depth += 1
                            elif ch == "{" and skip_depth > 0:
                                skip_depth -= 1
                        if skip_depth == 0 and item_top != -1 and ln == item_top:
                            break
        if not ok:
            found.append((idx + 1, raw_lines[idx].strip()))
    return found


def debug_assert_without_reason(text):
    """The lines (numbers from 1, and the line) of `text`'s non-test
    `debug_assert*!` invocations that have no non-empty `// Debug-only:`
    comment directly attached above (or inline/trailing on that invocation
    alone)."""
    norm, starts, masked, comm_text, test_spans, _u, debug_sites, _i = _parse_rust_ast(text)
    if not debug_sites:
        return []
    raw_lines = norm.split("\n")
    masked_lines = masked.split("\n")
    masked_test_lines = _span_lines(test_spans, starts)
    debug_lines = _lines_with_reason(comm_text, starts, DEBUG_ONLY_RE)

    spans = []
    for d_start, d_end in debug_sites:
        s_idx = bisect.bisect_right(starts, d_start) - 1
        call_end = d_end + (1 if d_end < len(masked) and masked[d_end] == ";" else 0)
        e_idx = bisect.bisect_right(starts, max(d_start, call_end - 1)) - 1
        line_start = starts[s_idx]
        line_end = starts[e_idx + 1] - 1 if e_idx + 1 < len(starts) else len(masked)
        standalone = not masked[line_start:d_start].strip() and not masked[call_end:line_end].strip()
        spans.append((d_start, s_idx, call_end, line_start, line_end, e_idx, standalone))

    found = []
    for di, (d_start, s_idx, call_end, line_start, line_end, _e_idx, _standalone) in enumerate(spans):
        left_bound = line_start
        for sep in (";", "{", "}", ","):
            p = masked.rfind(sep, line_start, d_start)
            if p != -1:
                left_bound = max(left_bound, p + 1)
        outer_da_limit = line_end
        for j in range(di):
            prev_s, _ps_idx, prev_end = spans[j][0], spans[j][1], spans[j][2]
            if line_start < prev_end <= d_start:
                left_bound = max(left_bound, prev_end)
            elif prev_s < d_start < prev_end:
                # Enclosing `debug_assert!(...)`: clamp inner call inside its delimiters.
                bang = masked.find("!", prev_s, d_start)
                if bang != -1:
                    for pos in range(bang + 1, d_start):
                        if masked[pos] in "([{":
                            left_bound = max(left_bound, pos + 1)
                            break
                outer_da_limit = min(outer_da_limit, max(call_end, prev_end - 1))
        same_line_masked = False
        for ts_s, ts_e in test_spans:
            if ts_s < d_start and ts_e > line_start:
                same_line_masked = True
                if ts_e <= d_start:
                    left_bound = max(left_bound, ts_e)
        right_bound = call_end
        if not masked[call_end:outer_da_limit].strip():
            right_bound = outer_da_limit
            for ts_s, ts_e in test_spans:
                if call_end <= ts_s < outer_da_limit and ts_e > ts_s:
                    right_bound = min(right_bound, ts_s)

        has_nested_da = any(d_start < spans[j][0] < call_end for j in range(di + 1, len(spans)))
        if has_nested_da:
            # Nested `debug_assert!({ // Debug-only: inner\n debug_assert!(...); })`:
            # never let comments inside the outer invocation's body excuse the outer call.
            has_reason = (
                _comment_has_reason(comm_text[left_bound:d_start], DEBUG_ONLY_RE)
                or _comment_has_reason(comm_text[call_end:right_bound], DEBUG_ONLY_RE)
            )
        else:
            has_reason = _comment_has_reason(comm_text[left_bound:right_bound], DEBUG_ONLY_RE)

        if not has_reason and not same_line_masked and not masked[line_start:d_start].strip():
            prior_da_lines = set()
            for j in range(di):
                if spans[j][6] and spans[j][2] <= d_start:
                    prior_da_lines.update(range(spans[j][1], spans[j][5] + 1))
            k = s_idx - 1
            while k >= 0:
                if k in masked_test_lines:
                    break
                c_strip = masked_lines[k].strip()
                if c_strip and k not in prior_da_lines:
                    break
                if not c_strip and k not in prior_da_lines and k in debug_lines:
                    has_reason = True
                    break
                k -= 1
        if not has_reason:
            found.append((s_idx + 1, raw_lines[s_idx].strip()))
    return found


def _audit_file(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        text = f.read()
    return rel, without_reason(text), debug_assert_without_reason(text)


def main():
    files = shipped_files()
    workers = min(8, os.cpu_count() or 1)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(_audit_file, files))
    bad = bad_da = 0
    for path, u_bad, d_bad in results:
        for number, line in u_bad:
            bad += 1
            print(f"{path}:{number}: no reason (a `// Sound: ...` comment above): {line[:100]}")
        for number, line in d_bad:
            bad_da += 1
            print(f"{path}:{number}: no reason (a `// Debug-only: ...` comment above): {line[:100]}")
    if bad or bad_da:
        sys.exit(f"unsafe_reasons: {bad} unsafe blocks and {bad_da} debug_asserts state no reason")
    print(f"unsafe_reasons: all {len(files)} shipped Rust files pass Sound:/Debug-only: rationale checks")


if __name__ == "__main__":
    main()
