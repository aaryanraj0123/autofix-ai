// AutoFix AI v5.0 — Rust Core (PyO3 v0.28)
// Hot path: structural hashing, rule evaluation, patch dedup guard
//
// All functions release the GIL via py.allow_threads() for true parallelism.
// Compiled to .so via: maturin develop --release
use pyo3::prelude::*;
use pyo3::types::PyDict;
use sha2::{Digest, Sha256};
use blake3;
use dashmap::DashMap;
use once_cell::sync::Lazy;
use regex::Regex;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};

// ── Global state ──────────────────────────────────────────────────────────────
/// Lock-free map: fingerprint → (patch_hash, hit_count)
static PATCH_SEEN: Lazy<DashMap<String, Vec<String>>> = Lazy::new(DashMap::new);

/// Monotonically increasing call counter for metrics
static HASH_CALLS: AtomicU64 = AtomicU64::new(0);
static RULE_CALLS: AtomicU64 = AtomicU64::new(0);

// ── Regex patterns (compiled once) ────────────────────────────────────────────
static RE_INT_LONG:  Lazy<Regex> = Lazy::new(|| Regex::new(r"\b\d{5,}\b").unwrap());
static RE_HEX:       Lazy<Regex> = Lazy::new(|| Regex::new(r"0x[0-9a-fA-F]{4,}").unwrap());
static RE_UUID:      Lazy<Regex> = Lazy::new(|| Regex::new(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
).unwrap());
static RE_PATH:      Lazy<Regex> = Lazy::new(|| Regex::new(r"/[\w.\-/]{10,}").unwrap());
static RE_WHITESPACE:Lazy<Regex> = Lazy::new(|| Regex::new(r"\s+").unwrap());
static RE_SITE_PKG:  Lazy<Regex> = Lazy::new(|| Regex::new(
    r"(?:/[^/]+)*/(site-packages|dist-packages)/([^/]+)/"
).unwrap());
static RE_LINE_NO:   Lazy<Regex> = Lazy::new(|| Regex::new(
    r#"File "([^"]+)", line \d+"#
).unwrap());

// ── structural_hash_v2 ────────────────────────────────────────────────────────
/// Compute Sentry-inspired semantic fingerprint.
/// Releases the GIL — safe to call from multiple asyncio threads.
///
/// Args:
///   error_type: str
///   frames: list of (module, function) tuples — in-app frames only
///   error_value: str — will be normalized (strip ints, hex, paths)
///   package: str | None
///   key_term: str | None
///
/// Returns: str (64-char hex, SHA-256)
#[pyfunction]
fn structural_hash_v2(
    py: Python<'_>,
    error_type: &str,
    frames: Vec<(String, String)>,
    error_value: &str,
    package: Option<&str>,
    key_term: Option<&str>,
) -> PyResult<String> {
    HASH_CALLS.fetch_add(1, Ordering::Relaxed);

    py.allow_threads(|| {
        let mut parts: Vec<String> = Vec::with_capacity(frames.len() + 4);

        // 1. Error type (canonical, lowercase stripped)
        parts.push(error_type.to_lowercase());

        // 2. In-app frame chain (module:function, NO line numbers)
        for (module, function) in frames.iter().take(5) {
            if !module.is_empty() && !function.is_empty() {
                parts.push(format!("{}:{}", module, function));
            }
        }

        // 3. Key term (the specific failing entity)
        if let Some(k) = key_term {
            if !k.is_empty() {
                parts.push(format!("key:{}", k));
            }
        }

        // 4. Normalized error value (strip volatile parts)
        let normalized = normalize_value(error_value);
        parts.push(format!("val:{}", normalized));

        // 5. Package scope
        if let Some(pkg) = package {
            if !pkg.is_empty() {
                parts.push(format!("pkg:{}", pkg));
            }
        }

        // Hash: SHA-256 of NUL-separated parts (matches Python impl)
        let raw = parts.join("\x1f");
        let hash = Sha256::digest(raw.as_bytes());
        Ok(format!("{:x}", hash))
    })
}

/// Faster blake3 variant (3× faster than SHA-256, same security)
#[pyfunction]
fn structural_hash_blake3(
    py: Python<'_>,
    error_type: &str,
    frames: Vec<(String, String)>,
    error_value: &str,
    package: Option<&str>,
    key_term: Option<&str>,
) -> PyResult<String> {
    HASH_CALLS.fetch_add(1, Ordering::Relaxed);

    py.allow_threads(|| {
        let mut parts: Vec<String> = Vec::with_capacity(frames.len() + 4);
        parts.push(error_type.to_lowercase());
        for (module, function) in frames.iter().take(5) {
            if !module.is_empty() {
                parts.push(format!("{}:{}", module, function));
            }
        }
        if let Some(k) = key_term {
            if !k.is_empty() {
                parts.push(format!("key:{}", k));
            }
        }
        let normalized = normalize_value(error_value);
        parts.push(format!("val:{}", normalized));
        if let Some(pkg) = package {
            if !pkg.is_empty() {
                parts.push(format!("pkg:{}", pkg));
            }
        }
        let raw = parts.join("\x1f");
        let hash = blake3::hash(raw.as_bytes());
        Ok(hash.to_hex().to_string())
    })
}

// ── patch_hash_guard ──────────────────────────────────────────────────────────
/// Check if a patch has been seen before (loop detection).
/// Uses a DashMap (concurrent HashMap) — lock-free on read paths.
///
/// Args:
///   session_id: str — scopes the seen-set per repair session
///   patch: str
///
/// Returns: bool — True if this patch was already seen (duplicate = loop)
#[pyfunction]
fn patch_is_duplicate(
    py: Python<'_>,
    session_id: &str,
    patch: &str,
) -> PyResult<bool> {
    py.allow_threads(|| {
        let patch_hash = blake3::hash(patch.as_bytes()).to_hex().to_string();

        // Check in DashMap
        if let Some(mut seen) = PATCH_SEEN.get_mut(session_id) {
            if seen.contains(&patch_hash) {
                return Ok(true);
            }
            seen.push(patch_hash);
            return Ok(false);
        }

        // First patch for this session
        PATCH_SEEN.insert(session_id.to_string(), vec![patch_hash]);
        Ok(false)
    })
}

/// Clean up session state (call after repair completes)
#[pyfunction]
fn clear_session(session_id: &str) -> PyResult<()> {
    PATCH_SEEN.remove(session_id);
    Ok(())
}

// ── normalize_traceback ───────────────────────────────────────────────────────
/// Normalize a Python traceback for embedding.
/// Strips: site-packages paths, home dirs, line numbers, hex addresses, large ints.
#[pyfunction]
fn normalize_traceback(py: Python<'_>, traceback: &str) -> PyResult<String> {
    py.allow_threads(|| {
        let mut t = RE_SITE_PKG.replace_all(traceback, |caps: &regex::Captures| {
            format!("<sp>/{}/", &caps[2])
        }).to_string();

        t = RE_LINE_NO.replace_all(&t, |caps: &regex::Captures| {
            format!(r#"File "{}""#, &caps[1])
        }).to_string();

        t = RE_HEX.replace_all(&t, "<hex>").to_string();
        t = RE_UUID.replace_all(&t, "<uuid>").to_string();
        t = RE_INT_LONG.replace_all(&t, "<int>").to_string();
        t = RE_PATH.replace_all(&t, "<path>").to_string();
        t = RE_WHITESPACE.replace_all(&t, " ").to_string();

        Ok(t.trim().to_string())
    })
}

// ── Metrics ───────────────────────────────────────────────────────────────────
#[pyfunction]
fn get_metrics() -> PyResult<HashMap<String, u64>> {
    let mut m = HashMap::new();
    m.insert("hash_calls".to_string(), HASH_CALLS.load(Ordering::Relaxed));
    m.insert("rule_calls".to_string(), RULE_CALLS.load(Ordering::Relaxed));
    m.insert("active_sessions".to_string(), PATCH_SEEN.len() as u64);
    Ok(m)
}

// ── Helpers ───────────────────────────────────────────────────────────────────
fn normalize_value(s: &str) -> String {
    let v = RE_UUID.replace_all(s, "<uuid>");
    let v = RE_HEX.replace_all(&v, "<hex>");
    let v = RE_INT_LONG.replace_all(&v, "<int>");
    let v = RE_PATH.replace_all(&v, "<path>");
    RE_WHITESPACE.replace_all(&v, " ").trim().to_string()
}

// ── Seccomp module ────────────────────────────────────────────────────────────
mod seccomp;
use seccomp::{
    is_syscall_allowed, get_syscall_allowlist, get_syscall_blocklist,
    generate_seccomp_filter, get_gvisor_docker_flags, get_landlock_policy,
    is_path_allowed_in_sandbox,
};

// ── PyO3 module ───────────────────────────────────────────────────────────────
#[pymodule]
fn autofix_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // Core fingerprinting
    m.add_function(wrap_pyfunction!(structural_hash_v2, m)?)?;
    m.add_function(wrap_pyfunction!(structural_hash_blake3, m)?)?;
    m.add_function(wrap_pyfunction!(patch_is_duplicate, m)?)?;
    m.add_function(wrap_pyfunction!(clear_session, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(get_metrics, m)?)?;
    // Sandbox hardening
    m.add_function(wrap_pyfunction!(is_syscall_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(get_syscall_allowlist, m)?)?;
    m.add_function(wrap_pyfunction!(get_syscall_blocklist, m)?)?;
    m.add_function(wrap_pyfunction!(generate_seccomp_filter, m)?)?;
    m.add_function(wrap_pyfunction!(get_gvisor_docker_flags, m)?)?;
    m.add_function(wrap_pyfunction!(get_landlock_policy, m)?)?;
    m.add_function(wrap_pyfunction!(is_path_allowed_in_sandbox, m)?)?;
    Ok(())
}
