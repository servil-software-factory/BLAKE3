import importlib.util
import os
import unittest

spec = importlib.util.spec_from_file_location("unsafe_reasons", os.path.join(os.path.dirname(os.path.abspath(__file__)), "unsafe_reasons.py"))
ur = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ur)


class Reasons(unittest.TestCase):
    def test_a_block_with_its_reason_above_passes_and_blocks_together_share_it(self):
        text = "fn f() {\n    // Sound: the pointer is ours.\n    let a = unsafe { *p };\n    let b = unsafe { *q };\n}\n"
        self.assertEqual(ur.without_reason(text), [])

    def test_a_block_with_no_reason_is_named(self):
        text = "fn f() {\n    // The pointer is ours.\n    let a = unsafe { *p };\n}\nunsafe impl Send for X {}\n"
        self.assertEqual(ur.without_reason(text), [(3, "let a = unsafe { *p };"), (5, "unsafe impl Send for X {}")])

    def test_a_reason_too_far_above_does_not_count(self):
        text = "fn f() {\n// Sound: once.\n" + "let x = 1;\n" * ur.REACH + "let a = unsafe { *p };\n}\n"
        self.assertEqual([n for n, _ in ur.without_reason(text)], [ur.REACH + 3])
        text = "fn f() {\n// Sound: once.\n" + "let x = 1;\n" * (ur.REACH - 1) + "let a = unsafe { *p };\n}\n"
        self.assertEqual(ur.without_reason(text), [])

    def test_the_word_in_code_or_a_string_is_no_reason(self):
        text = 'fn f() {\nlet s = "Sound: no";\nlet a = unsafe { *p };\n}\n'
        self.assertEqual([n for n, _ in ur.without_reason(text)], [3])

    def test_unsafe_fn_and_comments_are_not_blocks_and_tests_are_not_held(self):
        text = "// unsafe { in a comment }\npub unsafe fn f() {}\n#[cfg(test)]\nmod test {\n    fn t() { unsafe { g() } }\n}\n"
        self.assertEqual(ur.without_reason(text), [])
        text = "#[cfg(all(test, not(shuttle)))]\nmod test {\n    fn t() { unsafe { g() } }\n}\n"
        self.assertEqual(ur.without_reason(text), [])
        text = "#[cfg(feature = \"std\")]\nmod tests {\n    fn t() { unsafe { g() } }\n}\n"
        self.assertEqual([n for n, _ in ur.without_reason(text)], [3], "a module that is not the tests' is held to it")

    def test_non_test_cfgs_mentioning_test_are_still_checked(self):
        for cfg in ('#[cfg(not(test))]', '#[cfg(any(test, feature = "std"))]'):
            text = f"{cfg}\nmod shipped {{\n    fn f() {{ unsafe {{ g() }} }}\n}}\n"
            self.assertEqual([n for n, _ in ur.without_reason(text)], [3], cfg)

    def test_string_braces_in_test_module_do_not_hide_following_shipped_code(self):
        text = '#[cfg(test)]\nmod t {\n    const S: &str = "}}}";\n    fn ok() { unsafe { g() } }\n}\nfn shipped() { unsafe { h() } }\n'
        self.assertEqual([n for n, _ in ur.without_reason(text)], [6])

    def test_shipped_file_discovery_includes_self_test_and_version_build_helpers(self):
        discovered = set(ur.shipped_files())
        for must_include in (
            "src/self_test.rs",
            "src/lib.rs",
            "threads/src/pipeline.rs",
            "threads/src/pipeline_wire.rs",
            "version/src/lib.rs",
            "build.rs",
            "build/asm.rs",
            "build/stage.rs",
            "build/target.rs",
            "version/build.rs",
            "version/build_version.rs",
        ):
            self.assertIn(must_include, discovered, f"shipped file missing from discovery: {must_include}")
        for must_exclude in (
            "src/test.rs",
            "src/test_support.rs",
            "src/lifecycle_counts.rs",
            "src/ffi_avx512_32_guard_tests.rs",
            "threads/src/forms_test.rs",
        ):
            self.assertNotIn(must_exclude, discovered, f"test-only file unexpectedly scanned: {must_exclude}")

    def test_debug_assert_requires_debug_only_comment(self):
        ok = "fn f() {\n    // Debug-only: hot loop invariant.\n    debug_assert!(true);\n    debug_assert_eq!(1, 1);\n}\n"
        self.assertEqual(ur.debug_assert_without_reason(ok), [])
        bad = "fn f() {\n    // Just a comment.\n    debug_assert!(true);\n    debug_assert_eq !(1, 1);\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(bad)], [3, 4])

    def test_debug_assert_rejects_string_spoof_empty_reason_and_sibling_borrowing(self):
        spoof = 'fn f() {\n    debug_assert!(true, "// Debug-only: not a comment");\n}\n'
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(spoof)], [2])
        empty = "fn f() {\n    // Debug-only:   \n    debug_assert!(true);\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(empty)], [3])
        empty_block = "fn f() {\n    /* Debug-only: */\n    debug_assert!(true);\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(empty_block)], [3])
        empty_sound_block = "fn f() {\n    /* Sound: */\n    let _ = unsafe { 1 };\n}\n"
        self.assertEqual([n for n, _ in ur.without_reason(empty_sound_block)], [3])
        sibling = (
            "fn f(a: bool) {\n"
            "    if a {\n"
            "        // Debug-only: first branch.\n"
            "        debug_assert!(true);\n"
            "    } else {\n"
            "        debug_assert!(true);\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(sibling)], [6])
        oneline_branches = (
            "fn f(a: bool) {\n"
            "    // Debug-only: first branch.\n"
            "    if a { debug_assert!(a); }\n"
            "    else { debug_assert!(!a); }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(oneline_branches)], [3, 4])
        two_on_one_line = "fn f() {\n    debug_assert!(true); debug_assert!(true); // Debug-only: only trailing\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(two_on_one_line)], [2])
        split_bang = "fn f() {\n    debug_assert_eq\n        !(1, 1);\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(split_bang)], [2])

    def test_cfg_test_skipping_preserves_adjacent_shipped_code_and_cfg_attr(self):
        # Closure braces inside parens (`#[cfg(test)] NOTED.with(|n| { ... });`)
        # must stop at `;` and never hide following shipped code (lanes.rs).
        closure_stmt = (
            "fn noted() {\n"
            "    #[cfg(test)]\n"
            "    NOTED.with(|n| {\n"
            "        n.set(1);\n"
            "    });\n"
            "    debug_assert!(true);\n"
            "    let _ = unsafe { 1 };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(closure_stmt)], [6])
        self.assertEqual([n for n, _ in ur.without_reason(closure_stmt)], [7])
        # Single-line `#[cfg(test)] const` must not swallow the next shipped item.
        oneline_const = (
            "#[cfg(test)] const TEST: u8 = 1;\n"
            "fn shipped() { debug_assert!(true); }\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(oneline_const)], [2])
        # Test-only struct field (with or without comma) must not hide following items.
        struct_field = (
            "struct S {\n"
            "    #[cfg(test)]\n"
            "    counter: usize,\n"
            "    #[cfg(test)]\n"
            "    last: usize\n"
            "}\n"
            "fn shipped() { debug_assert!(true); }\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(struct_field)], [7])
        # `#[cfg_attr(..., cfg(test))]` is shipped when the outer predicate is false.
        cfg_attr = (
            '#[cfg_attr(feature = "nightly", cfg(test))]\n'
            "fn shipped() { debug_assert!(true); }\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(cfg_attr)], [2])
        # Test-only last function parameter must stop at `)` and never mask the body.
        last_param = (
            "fn prod(x: usize, #[cfg(test)] _trace: bool) -> u8 {\n"
            "    debug_assert!(x < 256);\n"
            "    let _ = unsafe { 1 };\n"
            "    x.to_le_bytes()[0]\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(last_param)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(last_param)], [3])
        # Test-only `pub` struct field must terminate at `,`, not swallow the next field/fn.
        pub_field = (
            "struct S {\n"
            "    #[cfg(test)]\n"
            "    pub counter: usize,\n"
            "    pub real: usize,\n"
            "}\n"
            "fn prod() { debug_assert!(true); }\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(pub_field)], [6])
        # Whitespace inside `#[cfg (test)]` and `#[allow(...)]` stacked BEFORE `#[cfg(test)]`.
        stacked = (
            "#[allow(clippy::cast_possible_truncation)]\n"
            "#[cfg (test)]\n"
            "fn helper() { debug_assert!(true); }\n"
        )
        self.assertEqual(ur.debug_assert_without_reason(stacked), [])
        self.assertNotIn("cast_possible_truncation", ur.masked_code(stacked)[0])
        # Test-only generic parameter must stop at `>` and never mask the shipped function.
        generic_param = (
            "pub fn only<#[cfg(test)] T: Clone>(p: &u32) -> u32 {\n"
            "    debug_assert!(*p < 10);\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(generic_param)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(generic_param)], [3])
        # Defaulted last generic parameter (`T = u8>`) must still stop at `>` and
        # not swallow the following shipped struct/function body.
        defaulted_generic = (
            "pub struct S<#[cfg(test)] T = u8> {\n"
            "    pub arr: [u8; { debug_assert!(true); unsafe { 1 } }],\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(defaulted_generic)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(defaulted_generic)], [2])
        # Nested empty block-comment rationale `/* old /* Debug-only: */ */` must fail.
        nested_empty = (
            "fn f(x: u32) {\n"
            "    /* old note /* Debug-only: */ */\n"
            "    debug_assert!(x < 10);\n"
            "    /* old note /* Sound: */ */\n"
            "    let _ = unsafe { x };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(nested_empty)], [3])
        self.assertEqual([n for n, _ in ur.without_reason(nested_empty)], [5])
        # A comment attached to a masked `#[cfg(test)]` assertion cannot bleed
        # across the masked statement onto a shipped assertion below it.
        donated = (
            "fn f(x: u32) {\n"
            "    // Debug-only: mock-only check.\n"
            "    #[cfg(test)]\n"
            "    debug_assert!(x != 8);\n"
            "    debug_assert!(x > 5);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(donated)], [5])
        # A shift expression in a test-only enum variant must not open a generic
        # parameter list and swallow the following shipped variant.
        enum_shift = (
            "pub enum E {\n"
            "    #[cfg(test)] A = 1 << 2,\n"
            "    B = {\n"
            "        debug_assert!(3 > 2);\n"
            "        unsafe { core::ptr::read(&7) }\n"
            "    },\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(enum_shift)], [4])
        self.assertEqual([n for n, _ in ur.without_reason(enum_shift)], [5])
        # A comment attached to a masked `#[cfg(test)]` assertion on the same
        # line (or line above) cannot bleed onto a following shipped assertion.
        same_line_donated = (
            "fn f(x: u32) {\n"
            "    // Debug-only: test fixture.\n"
            "    #[cfg(test)] debug_assert!(x < 99); debug_assert!(x != 0);\n"
            "    /* Debug-only: inline test. */ #[cfg(test)] debug_assert!(x < 88); debug_assert!(x != 1);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(same_line_donated)], [3, 4])
        # Nested generics (`Vec<Vec<u8>>`) in a test-only struct field must
        # close both `<` levels on `>>` and stop at `,`, never masking the next field.
        nested_generic_field = (
            "pub struct S {\n"
            "    #[cfg(test)] scratch: Vec<Vec<u8>>,\n"
            "    pub shipped: [u8; { debug_assert!(true); unsafe { 1 } }],\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(nested_generic_field)], [3])
        self.assertEqual([n for n, _ in ur.without_reason(nested_generic_field)], [3])
        # Trailing comment after a same-line masked `#[cfg(test)]` assertion
        # cannot satisfy an earlier shipped assertion on the same line.
        trailing_donated = (
            "fn f(x: u32) {\n"
            "    debug_assert!(x > 0); #[cfg(test)] debug_assert!(x < 10); // Debug-only: test upper bound.\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(trailing_donated)], [2])
        # Underscores alone are punctuation, not a stated rationale.
        underscores = (
            "fn f(p: &u8) -> u8 {\n"
            "    // Debug-only: ___\n"
            "    debug_assert!(*p < 10);\n"
            "    // Sound: ___\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(underscores)], [3])
        self.assertEqual([n for n, _ in ur.without_reason(underscores)], [5])
        # Const-generic `#[cfg(test)] const N: usize` inside `<...>` must stop
        # at the enclosing `>` instead of consuming the shipped function body.
        const_generic_param = (
            "fn read<#[cfg(test)] const N: usize>(p: *const u8) -> u8 {\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(const_generic_param)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(const_generic_param)], [3])
        # Qualified paths (`<<T as Trait>::Assoc>`) before OR inside an
        # attributed generic param must track both `<` tokens cleanly.
        qualified_preceding = (
            "fn read<T: Into<<u8 as Attr>::Value>, #[cfg(test)] const N: usize>(p: &u8) -> u8 {\n"
            "    debug_assert!(*p < 10);\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(qualified_preceding)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(qualified_preceding)], [3])
        qualified_current = (
            "fn read<#[cfg(test)] T: Into<<u8 as Attr>::Value>>(p: &u8) -> u8 {\n"
            "    debug_assert!(*p < 10);\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(qualified_current)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(qualified_current)], [3])
        # Trailing comment on a masked test line must NOT swallow the next
        # shipped line's justification comment.
        next_comment = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] let _ = 1; // for tests\n"
            "    // Debug-only: verified non-null.\n"
            "    debug_assert!(!p.is_null());\n"
            "    // Sound: caller guarantees valid pointer.\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual(ur.debug_assert_without_reason(next_comment), [])
        self.assertEqual(ur.without_reason(next_comment), [])
        # Space before newline inside a multi-line nested trailing block comment
        # must still blank the entire outer comment token atomically.
        nested_trailing = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] let _ = 1; /* outer \n"
            "        /* Debug-only: inner Sound: inner */\n"
            "    */\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(nested_trailing)], [5])
        self.assertEqual([n for n, _ in ur.without_reason(nested_trailing)], [6])
        # Braced test statement `#[cfg(test)] let _ = { 1 }; /* ... */` must
        # include its `;` so the trailing comment is blanked too.
        braced_init = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] let _ = { 1 }; /* Debug-only: test Sound: test */\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(braced_init)], [3])
        self.assertEqual([n for n, _ in ur.without_reason(braced_init)], [4])
        # Struct-literal field comparison `a: x < 8` before `#[cfg(test)] b: x << 1`
        # must NOT be mistaken for a generic parameter list.
        struct_lit_cmp = (
            "fn f(x: i32, p: *const i32) -> S {\n"
            "    S {\n"
            "        a: x < 8,\n"
            "        #[cfg(test)] b: x << 1,\n"
            "        c: unsafe { *p },\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(struct_lit_cmp)], [5])
        # Preceding `if x < 0 { return 0; }` must NOT make a following `#[cfg(test)] let`
        # look like a generic parameter.
        preceding_if = (
            "fn f(x: i32, y: i32, p: *const i32) -> i32 {\n"
            "    if x < 0 { return 0; }\n"
            "    #[cfg(test)] let _ = x > unsafe { /* Sound: y is initialized. */ core::ptr::read(&y) };\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(preceding_if)], [4])
        # Type alias `pub type Table<#[cfg(test)] const N: usize>=[...]` must stop
        # at `>` even when immediately followed by `=`.
        const_alias = (
            "pub type Table<#[cfg(test)] const N: usize>=[u8; {\n"
            "    debug_assert!(1 < 2);\n"
            "    unsafe { core::ptr::read(&4) }\n"
            "}];\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(const_alias)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(const_alias)], [3])
        # Braced `let` initializer with postfix `.unwrap_or(2); /* ... */` must
        # scan through `;` before blanking the trailing comment.
        method_after_brace = (
            "fn f(x: usize, p: *const u8) -> u8 {\n"
            "    #[cfg(test)] let _size = if x == 0 { None } else { Some(x) }.unwrap_or(2); /* fixture\n"
            "    Debug-only: test. Sound: test. */\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(method_after_brace)], [4])
        self.assertEqual([n for n, _ in ur.without_reason(method_after_brace)], [5])
        # Multiline trailing block comment ending on the same line as a following
        # item's `/// Sound: ...` doc comment must NOT erase the doc comment.
        doc_after_block = (
            "#[cfg(test)] const X: i32 = 1; /* old fixture\n"
            "*/ /// Sound: reading from a valid shared reference.\n"
            "pub fn read(p: &u8) -> u8 { unsafe { *p } }\n"
        )
        self.assertEqual(ur.without_reason(doc_after_block), [])
        # Inline `#[cfg(test)] const { ... }` block statement ends at `}` (no
        # semicolon required) and must NEVER swallow the next shipped statement.
        inline_const_block = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)]\n"
            "    const { assert!(true) }\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(inline_const_block)], [4])
        self.assertEqual([n for n, _ in ur.without_reason(inline_const_block)], [5])
        # Raw-identifier and Unicode const item names (`const r#match:`, `const Δ:`)
        # must still scan through `;` before blanking trailing comments.
        raw_unicode_const = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] const r#match: u8 = { 1 } + 2; // Sound: test fixture.\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(raw_unicode_const)], [3])
        unicode_const = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] const \u0394: u8 = { 1 } + 2; // Sound: test fixture.\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(unicode_const)], [3])
        # Inline `const { Some(1) }.unwrap();` and next-line `;` continuations
        # must mask through `;` and their trailing comments.
        const_block_postfix = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] const { Some(1) }.unwrap(); // Sound: test fixture.\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_block_postfix)], [3])
        const_block_nl_semi = (
            "fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] const { 1 }\n"
            "    ; // Sound: test fixture.\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_block_nl_semi)], [4])
        # Postfix `?` after `#[cfg(test)] const { ... }?;` masks through `;` and
        # its trailing comment; conversely a separate `..unsafe { *q };` range
        # statement on the next line must NOT be mistaken for `.` method syntax.
        const_block_try = (
            "fn f(p: *const u8) -> Result<u8, ()> {\n"
            "    #[cfg(test)] const { Ok::<(), ()>(()) }?; // Sound: test fixture.\n"
            "    Ok(unsafe { *p })\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_block_try)], [3])
        const_block_range_next = (
            "fn f(p: *const u8) {\n"
            "    #[cfg(test)] const { 1 }\n"
            "    let _ = ..unsafe { *p };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_block_range_next)], [3])
        const_block_bare_range = (
            "fn f(p: *const u8) {\n"
            "    #[cfg(test)] const { () }\n"
            "    ..unsafe { *p };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_block_bare_range)], [3])
        # Nested generics ending with `>>>` on a test-only generic parameter
        # (`fn bounded<#[cfg(test)] T: Into<Vec<u8>>>() { ... }`) must stop
        # before the enclosing `>` and still check the shipped function body.
        nested_generic_param = (
            "pub fn bounded<#[cfg(test)] T: Into<Vec<u8>>>(p: &u8) -> u8 {\n"
            "    debug_assert!(*p < 10);\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(nested_generic_param)], [2])
        self.assertEqual([n for n, _ in ur.without_reason(nested_generic_param)], [3])
        # A multi-line trailing block comment attached to a masked `#[cfg(test)]`
        # statement must not donate a rationale to the next shipped line.
        trailing_block_comment = (
            "pub fn trail(x: u32, p: &u8) -> u8 {\n"
            "    #[cfg(test)] debug_assert!(x > 0); /* trailing test note\n"
            "       Debug-only: test-only comment; Sound: test-only comment */\n"
            "    debug_assert!(x < 10);\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(trailing_block_comment)], [4])
        self.assertEqual([n for n, _ in ur.without_reason(trailing_block_comment)], [5])
        # Non-ASCII Unicode rationales must still be accepted.
        unicode_ok = (
            "fn f(p: &u8) -> u8 {\n"
            "    // Debug-only: ホットパス。\n"
            "    debug_assert!(*p < 10);\n"
            "    // Sound: 有効な参照。\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual(ur.debug_assert_without_reason(unicode_ok), [])
        self.assertEqual(ur.without_reason(unicode_ok), [])
        # Comments inside a preceding statement or `#[cfg(test)]` block cannot
        # satisfy a following shipped `debug_assert!`.
        prev_stmt = (
            "fn f(x: u32) {\n"
            "    if x == 0 { /* Debug-only: zero case. */ debug_assert_eq!(x, 0); }\n"
            "    debug_assert_ne!(x, 1);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(prev_stmt)], [3])
        masked_comm = (
            "fn f() {\n"
            "    #[cfg(test)]\n"
            "    {\n"
            "        // Debug-only: test block comment.\n"
            "    }\n"
            "    debug_assert!(true);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(masked_comm)], [6])
        # Valid multiline block rationales pass for both Sound: and Debug-only:.
        multiline = (
            "fn f() {\n"
            "    /* Sound: No raw pointers here.\n"
            "       Detailed explanation. */\n"
            "    unsafe { () };\n"
            "    /* Debug-only: expensive invariant.\n"
            "       Second line. */\n"
            "    debug_assert!(true);\n"
            "}\n"
        )
        self.assertEqual(ur.without_reason(multiline), [])
        self.assertEqual(ur.debug_assert_without_reason(multiline), [])

        # Inline `#[cfg(test)] const { ... }` inside an array/tuple with postfix
        # `.wrapping_add(2),` must stop at `,` (never masking the next shipped
        # element), a plain `const { 1u8 }, // Sound:` must mask its trailing
        # comment, and Pattern_White_Space (`\u200E`) between `const` and `{`
        # must still be recognized as an inline const block.
        const_array_postfix = (
            "fn f(p: &u8) -> [u8; 1] {\n"
            "    [\n"
            "        #[cfg(test)] const { 1u8 }.wrapping_add(2),\n"
            "        unsafe { *(p as *const u8) },\n"
            "    ]\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_array_postfix)], [4])
        const_array_trailing_comment = (
            "fn f(p: &u8) -> [u8; 1] {\n"
            "    [\n"
            "        #[cfg(test)] const { 1u8 }, // Sound: test fixture. Debug-only: test fixture.\n"
            "        { debug_assert!(*p < 255); unsafe { *(p as *const u8) } },\n"
            "    ]\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_array_trailing_comment)], [4])
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(const_array_trailing_comment)], [4])
        const_lrm_ws = (
            "fn f(p: &u8) -> u8 {\n"
            "    #[cfg(test)] const\u200e{ () }\n"
            "    debug_assert!(*p < 255);\n"
            "    unsafe { *(p as *const u8) }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(const_lrm_ws)], [3])
        self.assertEqual([n for n, _ in ur.without_reason(const_lrm_ws)], [4])
        # A `Sound:` comment inside one function (top-level or method inside
        # `impl`) must NEVER cross a function boundary to clear an unrelated
        # `unsafe` in the next function, and every `unsafe impl` requires its
        # own directly attached `// Sound:` comment.
        cross_fn = (
            "fn f(p: *const u8) -> u8 {\n"
            "    // Sound: p is valid in f.\n"
            "    unsafe { *p }\n"
            "}\n"
            "fn g(q: *const u8) -> u8 {\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(cross_fn)], [6])
        cross_method = (
            "impl S {\n"
            "    fn f(p: *const u8) -> u8 {\n"
            "        // Sound: p is valid in f.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    fn g(q: *const u8) -> u8 {\n"
            "        unsafe { *q }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(cross_method)], [7])
        # Every `unsafe impl` requires its own directly attached `// Sound:` comment;
        # no sharing across adjacent impls (even for the same target type).
        adjacent_impls = (
            "// Sound: interior mutability is synchronized.\n"
            "unsafe impl Send for S {}\n"
            "unsafe impl Sync for S {}\n"
            "unsafe impl Trusted for S {}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(adjacent_impls)], [3, 4])
        explicit_paired = (
            "// Sound: S owns its allocation.\n"
            "unsafe impl Send for S {}\n"
            "// Sound: S synchronizes shared reads.\n"
            "unsafe impl Sync for S {}\n"
        )
        self.assertEqual(ur.without_reason(explicit_paired), [])
        # Trailing `// Sound:` on a previous one-line item must not clear the next item,
        # indented nested helper closing `}` stops lookback, and `const r#type:` is a boundary.
        trailing_prev = (
            "impl S {\n"
            "    fn f(p: *const u8) -> u8 { unsafe { *p } } // Sound: p valid in f.\n"
            "    fn g(q: *const u8) -> u8 { unsafe { *q } }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(trailing_prev)], [3])
        nested_helper = (
            "fn outer(p: *const u8, q: *const u8) -> u8 {\n"
            "    fn helper(p: *const u8) -> u8 {\n"
            "        // Sound: helper invariant.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(nested_helper)], [6])
        # Attribute+item on one line must NOT be stepped over as a bare attribute
        # for a following `unsafe impl`, while a legitimate multiline attribute
        # stack directly above an `unsafe impl` IS stepped over; two impls on
        # one line are checked independently; and `}; const B` stops lookback.
        attr_plus_item = (
            "struct A; struct B;\n"
            "// Sound: A owns no non-Send state.\n"
            "#[cfg(unix)] unsafe impl Send for A {}\n"
            "unsafe impl Sync for B {}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(attr_plus_item)], [4])
        multiline_attr_impl = (
            "// Sound: A owns no non-Send state.\n"
            "#[cfg(any(\n"
            "    unix,\n"
            "    windows,\n"
            "))]\n"
            "unsafe impl Send for A {}\n"
        )
        self.assertEqual(ur.without_reason(multiline_attr_impl), [])
        two_impls_one_line = (
            "// Sound: A owns its allocation.\n"
            "unsafe impl Send for A {} unsafe impl Sync for B {}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(two_impls_one_line)], [2])
        closing_brace_with_code = (
            "const A: u32 = {\n"
            "    // Sound: A invariant.\n"
            "    unsafe { 1 }\n"
            "}; const B: u32 = {\n"
            "    unsafe { 2 }\n"
            "};\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(closing_brace_with_code)], [5])
        trailing_close_comment = (
            "fn f(p: *const u8, q: *const u8) -> u8 {\n"
            "    { let _ = p; } // Sound: wrong line.\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(trailing_close_comment)], [3])
        raw_const = (
            "fn outer(q: *const u8) -> u8 {\n"
            "    // Sound: zero is a valid u8.\n"
            "    const r#type: u8 = unsafe { 0 };\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(raw_const)], [4])
        trailing_in_body = (
            "fn outer(q: *const u8) -> u8 {\n"
            "    fn f(p: *const u8) -> u8 { unsafe { *p } } // Sound: p valid in f.\n"
            "    let _x = 1;\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(trailing_in_body)], [4])
        closed_stmt = (
            "fn outer(p: *const u8, q: *const u8) -> u8 {\n"
            "    // Sound: p is valid.\n"
            "    let _a = unsafe {\n"
            "        *p\n"
            "    };\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(closed_stmt)], [6])
        closed_closure = (
            "fn outer(p: *const u8, q: *const u8) -> u8 {\n"
            "    run(|| {\n"
            "        // Sound: p is valid.\n"
            "        unsafe { *p }\n"
            "    });\n"
            "    unsafe { *q }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(closed_closure)], [6])
        closed_arm = (
            "fn outer(p: *const u8, q: *const u8, b: bool) -> u8 {\n"
            "    match b {\n"
            "        true => {\n"
            "            // Sound: p is valid.\n"
            "            unsafe { *p }\n"
            "        },\n"
            "        false => unsafe { *q },\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(closed_arm)], [7])
        one_line_method = (
            "impl S {\n"
            "    fn f(p: *const u8) -> u8 {\n"
            "        // Sound: p is valid in f.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    fn g(q: *const u8) -> u8 { unsafe { *q } }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(one_line_method)], [6])
        attr_fn = (
            "impl S {\n"
            "    fn f(p: *const u8) -> u8 {\n"
            "        // Sound: p is valid in f.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    #[inline] fn g(q: *const u8) -> u8 {\n"
            "        unsafe { *q }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(attr_fn)], [7])
        default_fn = (
            "impl T for S {\n"
            "    fn f(p: *const u8) -> u8 {\n"
            "        // Sound: p is valid in f.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    default fn g(q: *const u8) -> u8 {\n"
            "        unsafe { *q }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(default_fn)], [7])
        const_item = (
            "impl S {\n"
            "    fn f(p: *const u8) -> u8 {\n"
            "        // Sound: p is valid in f.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "    const X: u8 = unsafe { 0 };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(const_item)], [6])
        sound_directly_above_one_line = (
            "// Sound: p is always valid.\n"
            "#[inline]\n"
            "fn g(p: *const u8) -> u8 { unsafe { *p } }\n"
        )
        self.assertEqual(ur.without_reason(sound_directly_above_one_line), [])

    def test_cfg_test_fn_items_are_excluded(self):
        src = (
            "#[cfg(test)]\n"
            "fn helper() {\n"
            "    debug_assert!(true);\n"
            "    let _ = unsafe { 1 };\n"
            "}\n"
            "fn shipped() {\n"
            "    debug_assert!(true);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(src)], [7])
        self.assertEqual(ur.without_reason(src), [])

    def test_nonoverlapping_windows_branches_masked_siblings_and_punctuation(self):
        # Comment between two `unsafe impl`s on one line belongs ONLY to the second.
        self.assertEqual(
            [n for n, _ in ur.without_reason("unsafe impl Send for A {} /* Sound: B is immutable. */ unsafe impl Sync for B {}\n")],
            [1],
        )
        # Two functions on one line: comment above `fn a` must not certify `fn b`.
        self.assertEqual(
            [n for n, _ in ur.without_reason("// Sound: a\nfn a() {} fn b() { unsafe { 1 } }\n")],
            [2],
        )
        # Comment inside the `if` branch must not certify the `else` branch.
        branch_src = (
            "fn f(c: bool) -> u8 {\n"
            "    if c {\n"
            "        // Sound: arm 1 only.\n"
            "        0\n"
            "    } else {\n"
            "        unsafe { 1 }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(branch_src)], [6])
        # Comment above a masked `#[cfg(test)]` item or statement must not leak
        # downward into a shipped sibling `unsafe impl` or `unsafe {}` block.
        masked_sibling = (
            "// Sound: TestToken is a ZST.\n"
            "#[cfg(test)]\n"
            "unsafe impl Send for TestToken {}\n"
            "unsafe impl Sync for ProdToken {}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(masked_sibling)], [4])
        masked_stmt = (
            "fn f() {\n"
            "    // Sound: test helper only.\n"
            "    #[cfg(test)]\n"
            "    let _ = 1;\n"
            "    unsafe { 1 };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(masked_stmt)], [5])
        # Adversarial single-line cases: tuple/call/array/closure/inline-if
        # boundaries and same-line unsafe blocks must NOT leak rationales.
        for bad_line in (
            "fn f() { let _ = (/* Sound: a valid. */ unsafe { a() }, unsafe { b() }); }\n",
            "fn f() { g(/* Sound: a valid. */ unsafe { a() }, unsafe { b() }); }\n",
            "fn f() { let _ = [/* Sound: a only. */ unsafe { a() }, unsafe { b() }]; }\n",
            "fn f() { run(|| { /* Sound: a only. */ unsafe { a() }; unsafe { b() } }); }\n",
            "fn f(c: bool) -> u8 { if c { /* Sound: arm 1 only. */ 0 } else { unsafe { b() } } }\n",
            "fn f(c: bool) -> u8 { let v = if c { /* Sound: arm 1 only. */ g() } else { unsafe { b() } }; v }\n",
            "fn f() { unsafe { a() }; /* Sound: b only. */ unsafe { b() }; }\n",
            "fn f() { unsafe { a() } /* Sound: b only. */ unsafe { b() } }\n",
        ):
            self.assertEqual([n for n, _ in ur.without_reason(bad_line)], [1], bad_line)
        # Valid rationales must not be falsely rejected by `[T; N]`, inline `} else`,
        # nested braces with trailing comments, const-generic `unsafe impl`,
        # trailing comments on opener/statement lines above, one-line item with
        # statement before `unsafe`, adjacent semicolon-free `unsafe`, or spaced `# [cfg]`.
        for good_src in (
            "fn f(x: *const u8) -> [u8; 1] { /* Sound: points to x. */ let r: [u8; 1] = unsafe { [*x] }; r }\n",
            "fn f(flag: bool, x: *const u8) -> u8 { /* Sound: valid. */ if flag { 0 } else { unsafe { *x } } }\n",
            "fn f(c: bool) -> u8 { let v = unsafe { if c { a() } else { b() } }; // Sound: both valid.\n v }\n",
            "fn f() { let _ = unsafe { S { a: g() } }; // Sound: valid.\n}\n",
            "unsafe impl Send for A<{ N }> {} // Sound: plain data.\n",
            "fn f(c: bool, p: *const u8) -> u8 {\n    if c { // Sound: p valid when c.\n        unsafe { *p }\n    } else { 0 }\n}\n",
            "// Sound: b's reason.\nfn b(x: u8) -> u8 { let y = x; unsafe { g(y) } }\n",
            "fn f(p: *mut u8) {\n    // Sound: p is valid.\n    unsafe { *p = 1 }\n    unsafe { *p = 2 }\n}\n",
            "// Sound: safe.\n# [cfg(unix)]\nunsafe impl Send for X {}\n",
        ):
            self.assertEqual(ur.without_reason(good_src), [], good_src)

        # Findings #1, #2, #3, #4, #11 (#591 v3):
        # 1. Test-only struct field with `<` comparison or tuple-struct `fn()`
        #    pointer type must NOT erase the next shipped field.
        cfg_lt_field = (
            "fn f(n: u8, p: *const u8) -> Flags {\n"
            "    Flags {\n"
            "        # [cfg(test)] trace: n < 8,\n"
            "        keep: unsafe { *p },\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(cfg_lt_field)], [4])
        cfg_lt_gt_fields = (
            "fn f(x: u8, y: u8, p: *const u8) -> Flags {\n"
            "    Flags {\n"
            "        #[cfg(test)] a: x < y,\n"
            "        b: x > y,\n"
            "        keep: unsafe { *p },\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(cfg_lt_gt_fields)], [5])
        cfg_fn_tuple = (
            "struct S(# [cfg(test)] fn(), u8);\n"
            "fn f(p: *const u8) -> u8 { unsafe { *p } }\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(cfg_fn_tuple)], [2])
        # Direct mask checks (#592): verify fn-pointer type & `<` rewind leave
        # the shipped sibling token unmasked (not merely a later line).
        self.assertIn("u8", ur.mask_test_items("struct S(# [cfg(test)] fn(), u8);"))
        self.assertIn("b: 1", ur.mask_test_items("fn f() { let _ = Flags { #[cfg(test)] a: n < 8, b: 1 }; }"))
        # Match arm `<` guard followed by `>` guard, call args with `<` / `>`,
        # and sibling methods inside a one-line `impl` / `mod` (#592).
        match_guard = (
            "fn f(x: u8, p: *const u8) -> u8 {\n"
            "    match x {\n"
            "        #[cfg(test)]\n"
            "        n if n < 8 => 0,\n"
            "        m if m > 3 => unsafe { *p },\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(match_guard)], [5])
        self.assertEqual(
            [n for n, _ in ur.without_reason("fn f(a: u8, b: u8, p: *const u8) { g(#[cfg(test)] a < b, a > unsafe { *p }); }\n")],
            [1],
        )
        self.assertEqual(
            [n for n, _ in ur.without_reason("fn f(a: u8, b: u8, p: *const u8) { g(#[cfg(test)] a < b, h(unsafe { *p })); }\n")],
            [1],
        )
        self.assertEqual(
            [n for n, _ in ur.without_reason("// Sound: a only.\nimpl A { fn a(&self) { g() } fn b(&self) -> u8 { unsafe { 1 } } }\n")],
            [2],
        )
        # 2. Rationale inside a closed `if` arm or before `} else {` must NOT
        #    certify an unrelated unsafe block on the next line.
        closed_arm = (
            "fn f(flag: bool, x: *const u8, y: *const u8) -> u8 {\n"
            "    if flag { /* Sound: x is live. */ unsafe { *x }; }\n"
            "    unsafe { *y }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(closed_arm)], [3])
        else_close_line = (
            "fn f(flag: bool, y: *const u8) -> u8 {\n"
            "    if flag {\n"
            "        /* Sound: arm 1 only. */ 0 } else {\n"
            "        unsafe { *y }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(else_close_line)], [4])
        # 3. Same-line masked `#[cfg(test)]` sibling must block comments above.
        same_line_masked_impl = (
            "// Sound: Test is empty.\n"
            "#[cfg(test)] unsafe impl Send for Test {} unsafe impl Sync for Prod {}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(same_line_masked_impl)], [2])
        same_line_masked_stmt = (
            "fn f(p: *const u8) -> u8 {\n"
            "    // Sound: test stmt only.\n"
            "    #[cfg(test)] let _ = 1; unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(same_line_masked_stmt)], [3])
        # 4. Const-generic shift `A<{1 << 2}>` must not extend A's window into B's
        #    comment; check directionality too (comment belongs to B, NOT A).
        self.assertEqual(
            [n for n, _ in ur.without_reason("unsafe impl Send for A<{1 << 2}> {} /* Sound: B empty. */ unsafe impl Sync for B {}\n")],
            [1],
        )
        self.assertEqual(
            [n for n, _ in ur.without_reason("/* Sound: A empty. */ unsafe impl Send for A {} unsafe impl Sync for B {}\n")],
            [1],
        )
        self.assertEqual(
            ur.without_reason("/* Sound: A empty. */ unsafe impl Send for A {} /* Sound: B empty. */ unsafe impl Sync for B {}\n"),
            [],
        )
        # 11. Rust U+200E Pattern_White_Space before `{` in `unsafe` must still be matched.
        self.assertEqual([n for n, _ in ur.without_reason("fn f(p: *const u8) -> u8 { unsafe\u200e{ *p } }\n")], [1])
        # Valid postfix chains and one-line fn with early braced return must pass.
        for good_extra in (
            "fn f(p: *const u8) -> u8 {\n    let x = unsafe { *p }.wrapping_add(1); // Sound: p is live.\n    x\n}\n",
            "// Sound: p is live.\nfn f(c: bool, p: *const u8) -> u8 { if c { return 0; } unsafe { *p } }\n",
        ):
            self.assertEqual(ur.without_reason(good_extra), [], good_extra)

    def test_syntax_error_fails_closed_and_macro_rules_checked(self):
        # Syntax error must fail closed (raise RuntimeError), never silently pass.
        with self.assertRaises(RuntimeError):
            ur.without_reason("fn broken( { unsafe { *p } }")
        # `unsafe { ... }`, `unsafe impl`, and `debug_assert!` inside `macro_rules!`
        # and custom macro call `TokenStream`s are caught by `rustc`'s AST.
        macro_bad = (
            "macro_rules! m {\n"
            "    ($p:expr) => {{\n"
            "        unsafe { *$p };\n"
            "        debug_assert!(!$p.is_null());\n"
            "        unsafe impl Send for Foo {}\n"
            "    }};\n"
            "}\n"
            "fn caller(p: *const u8) { assert_eq!(unsafe { *p }, 0); }\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(macro_bad)], [3, 5, 8])
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(macro_bad)], [4])
        # String/raw-string/byte-string/C-string literals inside macro args never spoof comments.
        macro_spoof = (
            "fn caller(p: *const u8) {\n"
            '    let _ = m!(r#"// Sound: spoof"#, b"/* Sound: spoof */", c"// Debug-only: spoof");\n'
            "    unsafe { *p };\n"
            "    debug_assert!(true);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(macro_spoof)], [3])
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(macro_spoof)], [4])

        # Rule 2 adversarial reproducers (Wave 6B):
        # 1. Comments or string literals inside `#[cfg(...)]` must NEVER spoof `cfg(test)`.
        for cfg_spoof in (
            "#[cfg(all(not(test /* ), test, ( */)))]\npub fn shipped(p: *const u8) -> u8 {\n    debug_assert!(!p.is_null());\n    unsafe { *p }\n}\n",
            "#[cfg(/* (all(test, */ all(not(test)))]\npub fn shipped(p: *const u8) -> u8 {\n    debug_assert!(!p.is_null());\n    unsafe { *p }\n}\n",
            '#[cfg(all(not(feature = "), test, foo(")))]\npub fn shipped(p: *const u8) -> u8 {\n    debug_assert!(!p.is_null());\n    unsafe { *p }\n}\n',
            "#![cfg(all(not(test /* ), test, ( */)))]\npub fn shipped(p: *const u8) -> u8 {\n    debug_assert!(!p.is_null());\n    unsafe { *p }\n}\n",
        ):
            self.assertEqual([n for n, _ in ur.debug_assert_without_reason(cfg_spoof)], [3], cfg_spoof)
            self.assertEqual([n for n, _ in ur.without_reason(cfg_spoof)], [4], cfg_spoof)

        # 2. Inner method's `// Sound:` must NOT excuse an undocumented enclosing `unsafe impl`,
        #    and an inner `unsafe` block's `// Sound:` must NOT excuse an outer `unsafe` block.
        impl_inner_sound = (
            "pub struct S;\n"
            "pub unsafe trait T { fn read(&self, p: *const u8) -> u8; }\n"
            "unsafe impl T for S {\n"
            "    fn read(&self, p: *const u8) -> u8 {\n"
            "        // Sound: p is valid.\n"
            "        unsafe { *p }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(impl_inner_sound)], [3])
        nested_unsafe = (
            "pub fn f(p: *const u8, q: *const u8) -> u8 {\n"
            "    unsafe {\n"
            "        let a = *p;\n"
            "        // Sound: q is valid.\n"
            "        let b = unsafe { *q };\n"
            "        a + b\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(nested_unsafe)], [2])

        # 3. `#[cfg(test)] let _x = 1; /* ... */` (`StmtKind::Let` in Rust 2024) must
        #    blank its trailing multi-line block comment too.
        cfg_let_trailing = (
            "pub fn f(p: *const u8) -> u8 {\n"
            "    #[cfg(test)] let _x = 1; /*\n"
            "    Sound: test-only comment!\n"
            "    Debug-only: test-only comment!\n"
            "    */\n"
            "    debug_assert!(!p.is_null());\n"
            "    unsafe { *p }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(cfg_let_trailing)], [6])
        self.assertEqual([n for n, _ in ur.without_reason(cfg_let_trailing)], [7])

        # 4. Trailing `Debug-only:` on one `debug_assert!` must NOT excuse the next line
        #    or a comma-separated sibling on the same line.
        da_trailing_next = (
            "pub fn f(x: usize, y: usize) {\n"
            "    debug_assert!(x > 0); // Debug-only: x invariant only.\n"
            "    debug_assert!(y > 0);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_trailing_next)], [3])
        da_comma_sibling = (
            "pub fn f(x: bool, y: bool) {\n"
            "    let _ = (debug_assert!(x /* Debug-only: x only */), debug_assert!(y));\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_comma_sibling)], [2])

        # 5. Array-literal `[/* Sound: elem 0 */ x, unsafe { *q }]` must NOT leak across `,`,
        #    and trailing `// Sound:` on a one-line `unsafe impl` in `macro_rules!` must pass.
        arr_comma = "pub fn f(x: u8, q: *const u8) { let _ = [/* Sound: elem 0 */ x, unsafe { *q }]; }\n"
        self.assertEqual([n for n, _ in ur.without_reason(arr_comma)], [1])
        macro_impl_trailing = "macro_rules! m { () => { unsafe impl Send for Foo {} // Sound: ZST.\n }; }\n"
        self.assertEqual(ur.without_reason(macro_impl_trailing), [])

        # Round 2 adversarial reproducers:
        # 6. Single-line & opening-line `unsafe impl` and nested `unsafe` blocks cannot steal inner `Sound:`.
        impl_oneline = (
            "pub struct S;\n"
            "pub unsafe trait T { fn read(&self, p: *const u8) -> u8; }\n"
            "unsafe impl T for S { fn read(&self, p: *const u8) -> u8 { /* Sound: p is valid */ unsafe { *p } } }\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(impl_oneline)], [3])
        impl_openline = (
            "pub struct S;\n"
            "pub unsafe trait T { fn read(&self, p: *const u8) -> u8; }\n"
            "unsafe impl T for S { fn read(&self, p: *const u8) -> u8 { /* Sound: p is valid */ unsafe { *p } }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(impl_openline)], [3])
        nested_open_multi = (
            "pub fn f(p: *const u8, q: *const u8) -> u8 {\n"
            "    unsafe { let a = *p; /* Sound: q is valid */ let b = unsafe { *q };\n"
            "        a + b\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(nested_open_multi)], [2])
        nested_open_single = "pub fn g(p: *const u8, q: *const u8) -> u8 { unsafe { let a = *p; /* Sound: q is valid */ let b = unsafe { *q }; a + b } }\n"
        self.assertEqual([n for n, _ in ur.without_reason(nested_open_single)], [1])

        # 7. Trailing `;` scan must not leak across `,` / `+` / sibling `unsafe` blocks.
        for sibling_leak in (
            "pub fn f(p: *const u8, q: *const u8) { let _ = [unsafe { *p }, /* Sound: q only */ unsafe { *q }]; }\n",
            "pub fn g(p: *const u8, q: *const u8) { let _ = unsafe { *p } + /* Sound: q only */ unsafe { *q }; }\n",
        ):
            self.assertEqual([n for n, _ in ur.without_reason(sibling_leak)], [1], sibling_leak)
        multi_sibling_close = (
            "pub fn h(p: *const u8, q: *const u8) {\n"
            "    let _ = (unsafe {\n"
            "        *p\n"
            "    }, unsafe { *q }); // Sound: q only.\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(multi_sibling_close)], [2])

        # 8. `debug_assert!` inner/closing/nested `Debug-only:` comments must not leak.
        da_multi_inner = (
            "pub fn f(x: usize, y: usize) {\n"
            "    debug_assert!(\n"
            "        // Debug-only: x invariant only.\n"
            "        x > 0\n"
            "    );\n"
            "    debug_assert!(y > 0);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_multi_inner)], [6])
        da_multi_eq = (
            "pub fn g(x: bool, y: bool) {\n"
            "    let _ = debug_assert!(\n"
            "        x\n"
            "    /* Debug-only: x only */) == debug_assert!(y);\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_multi_eq)], [4])
        da_nested = (
            "pub fn h(x: usize, y: usize) {\n"
            "    debug_assert!({\n"
            "        // Debug-only: y only.\n"
            "        debug_assert!(y > 0);\n"
            "        x > 0\n"
            "    });\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_nested)], [2])

        # 9. `macro_rules!` single-line `unsafe impl` must not pass its `Sound:` to a following `unsafe { ... }`.
        macro_impl_next = (
            "macro_rules! m {\n"
            "    () => {\n"
            "        // Sound: ZST.\n"
            "        unsafe impl Send for Foo {}\n"
            "        unsafe { *p }\n"
            "    };\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(macro_impl_next)], [5])

        # Round 3 adversarial reproducers:
        # 10. Inner `unsafe` cannot steal enclosing `unsafe` / `unsafe impl`'s trailing, prefix, or header `Sound:`.
        for nested_steal, expected in (
            (
                "pub struct S;\npub unsafe trait T { fn f(&self, p: *const u8) -> u8; }\n"
                "unsafe impl T for S { fn f(&self, p: *const u8) -> u8 { unsafe { *p } } } // Sound: T invariant\n",
                [3],
            ),
            ("pub fn f(p: *const u8) -> u8 {\n    unsafe { unsafe { *p } } // Sound: outer only\n}\n", [2]),
            (
                "pub struct S;\npub unsafe trait T { fn f(p: *const u8) -> u8; }\n"
                "/* Sound: impl invariant */ unsafe impl T for S { fn f(p: *const u8) -> u8 { unsafe { *p } } }\n",
                [3],
            ),
            (
                "pub struct S;\npub unsafe trait T { fn f(p: *const u8) -> u8; }\n"
                "unsafe impl /* Sound: impl invariant */ T for S { fn f(p: *const u8) -> u8 { unsafe { *p } } }\n",
                [3],
            ),
            ("pub fn f(p: *const u8) -> u8 {\n    /* Sound: outer only */ unsafe { unsafe { *p } }\n}\n", [2]),
        ):
            self.assertEqual([n for n, _ in ur.without_reason(nested_steal)], expected, nested_steal)

        # 11. `_trailing_right_bound` must not cross `} else {` into another branch's comment.
        else_trailing = (
            "pub fn f(c: bool, p: *const u8, q: *const u8) -> u8 {\n"
            "    if c { unsafe { *p } } else { // Sound: q only\n"
            "        unsafe { *q }\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual([n for n, _ in ur.without_reason(else_trailing)], [2, 3])

        # 12. Nested `debug_assert!(debug_assert!(y) == ())` cannot steal outer `Debug-only:` prefix or suffix.
        da_nested_prefix = "pub fn f(y: bool) {\n    /* Debug-only: outer only */ debug_assert!(debug_assert!(y) == ());\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_nested_prefix)], [2])
        da_nested_suffix = "pub fn f(y: bool) {\n    debug_assert!(debug_assert!(y) == ()); // Debug-only: outer only\n}\n"
        self.assertEqual([n for n, _ in ur.debug_assert_without_reason(da_nested_suffix)], [2])

        # Round 4 adversarial reproducers:
        # 13. Multi-line nested `unsafe` (including closures) cannot steal outer `unsafe`'s `Sound:`,
        #     and a single comment directly before an immediately nested `unsafe` cannot double-credit both.
        for r4_src, expected in (
            ("pub fn f(p: *const u8) -> impl Fn() -> u8 {\n    // Sound: outer only\n    unsafe {\n        let q = p;\n        move || unsafe { *q }\n    }\n}\n", [5]),
            ("pub fn g(p: *const u8) -> u8 {\n    // Sound: outer only\n    unsafe {\n        unsafe { *p }\n    }\n}\n", [4]),
            ("pub fn h(p: *const u8) -> u8 {\n    unsafe { // Sound: outer only\n        unsafe { *p }\n    }\n}\n", [3]),
            ("pub fn f(p: *const u8) -> u8 {\n    unsafe { /* Sound: one comment */ unsafe { *p } }\n}\n", [2]),
            ("pub fn g(p: *const u8) -> u8 {\n    unsafe {\n        // Sound: one comment\n        unsafe { *p }\n    }\n}\n", [2]),
        ):
            self.assertEqual([n for n, _ in ur.without_reason(r4_src)], expected, r4_src)

        # Round 5 adversarial reproducers:
        # 14. Outer `unsafe` with a nested `unsafe` after tokens/statements cannot double-credit
        #     an interior `Sound:` comment, and `unsafe impl` cannot steal a `Sound:` from a
        #     const-generic `{ unsafe { ... } }` in its own header.
        for r5_src, expected in (
            ("fn f(p: *const u8) -> u8 {\n    unsafe {\n        // Sound: only one comment\n        let x = unsafe { *p };\n        x\n    }\n}\n", [2]),
            ("fn f(p: *const u8) -> u8 {\n    unsafe { /* Sound: only one */ let x = unsafe { *p }; x }\n}\n", [2]),
            ("fn f(p: *const u8) -> u8 {\n    unsafe {\n        // Sound: only one comment\n        let _a = 1;\n        unsafe { *p }\n    }\n}\n", [2]),
            ("struct Bar<const N: usize>;\nunsafe trait Foo {}\nunsafe impl Foo for Bar<{ unsafe { /* Sound: inner only */ 1 } }> {}\n", [3]),
            ("struct Bar<const N: usize>;\nunsafe trait Foo {}\nunsafe impl Foo for Bar<{\n    // Sound: inner only\n    unsafe { 1 }\n}> {}\n", [3]),
            ("unsafe trait Foo<T> {}\nstruct Bar;\nunsafe impl Foo< /* Sound: outer */ [u8;\n    unsafe { 1 }\n]> for Bar {}\n", [4]),
        ):
            self.assertEqual([n for n, _ in ur.without_reason(r5_src)], expected, r5_src)

        # Round 6 adversarial reproducers:
        # 15. One-line item-header fallback & `is_impl` above-item check must not double-credit
        #     nested or sibling `unsafe` sites on the same line.
        for r6_src, expected in (
            ("unsafe trait Foo<T> {}\nstruct Bar;\n// Sound: outer\nunsafe impl Foo<[u8; unsafe { 1 }]> for Bar {}\n", [4]),
            ("// Sound: outer\nconst X: i32 = unsafe { unsafe { 1 } };\n", [2]),
            ("// Sound: outer\nfn f() { unsafe { unsafe { 1 } } }\n", [2]),
            ("// Sound: only first\nfn f() { unsafe { 1 }; unsafe { 2 } }\n", [2]),
            ("unsafe trait Foo {}\nstruct Bar;\nfn f() {\n    // Sound: outer\n    unsafe { unsafe impl Foo for Bar {} }\n}\n", [5]),
            ("unsafe trait A {}\nunsafe trait B {}\nstruct X;\n// Sound: only A\nunsafe impl A for X {} unsafe impl B for X {}\n", [5]),
        ):
            self.assertEqual([n for n, _ in ur.without_reason(r6_src)], expected, r6_src)

    def test_all_shipped_files_pass(self):
        files = ur.shipped_files()
        self.assertGreaterEqual(len(files), 40)
        for path in files:
            with open(os.path.join(ur.ROOT, path)) as f:
                text = f.read()
                self.assertEqual(ur.without_reason(text), [], path)
                self.assertEqual(ur.debug_assert_without_reason(text), [], path)


if __name__ == "__main__":
    unittest.main()
