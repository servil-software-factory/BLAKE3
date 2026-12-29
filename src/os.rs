//! Platform C-library `abort()` declaration centralized under one
//! `link(name = "c")` policy (handling static musl `-bundle`, glibc, and Apple
//! `libSystem` in one place).
//!
//! Raw OS CPU-feature probes (`getauxval`, `sysctlbyname`) live inside the
//! module-private `platform::probe` module so no hashing code can invoke them
//! after `initialize()`.

#[cfg(any(target_os = "linux", target_os = "macos", target_os = "freebsd", target_os = "openbsd", target_os = "netbsd"))]
#[cfg_attr(all(target_os = "linux", target_env = "musl", target_feature = "crt-static"), link(name = "c", kind = "static", modifiers = "-bundle"))]
#[cfg_attr(not(all(target_os = "linux", target_env = "musl", target_feature = "crt-static")), link(name = "c"))]
unsafe extern "C" {
    pub(crate) fn abort() -> !;
}
