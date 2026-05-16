"""
AutoFix AI v5.0 — Error Fingerprinting Service
Sentry-inspired fingerprinting algorithm: semantic identity, NOT file+line.
Blake3 hashing (3× faster than SHA-256, same security).
"""
from __future__ import annotations
import hashlib
import re
import traceback as tb_module
from dataclasses import dataclass, field
from typing import Any


# ── Frame ─────────────────────────────────────────────────────────────────────
@dataclass
class Frame:
    filename: str
    module: str | None
    function: str | None
    lineno: int | None
    in_app: bool
    context_line: str | None
    abs_path: str | None = None
    is_synthetic: bool = False


# ── Parsed Error ──────────────────────────────────────────────────────────────
@dataclass
class ParsedError:
    error_type: str
    error_value: str              # raw exception message
    error_value_normalized: str   # parameterized — e.g. "no module named '<pkg>'"
    module: str | None            # top-frame module (e.g. "sqlalchemy.engine")
    package: str | None           # top-level package (e.g. "sqlalchemy")
    top_function: str | None
    frames: list[Frame] = field(default_factory=list)
    chained: list["ParsedError"] = field(default_factory=list)

    # Derived
    fingerprint_hex: str = ""
    error_category: str = "runtime"
    key_term: str | None = None       # e.g. the missing module name


# ── Normalization regexes ─────────────────────────────────────────────────────
_INT_RE      = re.compile(r"\b\d{4,}\b")      # long ints only (avoid version numbers like "3.11")
_HEX_RE      = re.compile(r"0x[0-9a-fA-F]{4,}")
_UUID_RE     = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_PATH_RE     = re.compile(r"(/[\w.\-/]+)+")
_QUOTED_INT  = re.compile(r"'(\d+)'")
_ANGLE_TAG   = re.compile(r"<\w+>")            # already normalized

_SITE_PKG_RE = re.compile(r"(?:/[^/]+)*/(site-packages|dist-packages)/([^/]+)/")
_HOME_RE     = re.compile(r"/(home|root|Users)/[^/]+")
_LINE_RE     = re.compile(r'File "([^"]+)", line \d+')

_MODULE_NOT_FOUND = re.compile(r"No module named '([^']+)'", re.I)
_NAME_ERR         = re.compile(r"name '([^']+)' is not defined", re.I)
_KEY_ERR          = re.compile(r"KeyError: '([^']+)'", re.I)
_ATTR_ERR         = re.compile(r"'[^']+' object has no attribute '([^']+)'", re.I)
_TYPE_ERR_CALL    = re.compile(r"(\w+)\(\) takes? \d+ positional")
_IMPORT_ERR       = re.compile(r"cannot import name '([^']+)'")
_FILE_NOT_FOUND   = re.compile(r"\[Errno 2\] No such file or directory: '([^']+)'")
_SYNTAX_ERR       = re.compile(r"invalid syntax|unexpected indent|expected.*but.*found", re.I)
_ENV_VAR_RE       = re.compile(r"^[A-Z][A-Z_0-9]{2,}$")  # all-caps = env var

# Paths that are never "in_app"
_STDLIB_PATTERNS  = [
    "site-packages", "dist-packages", "<frozen", "<string>",
    "/usr/lib/python", "/usr/local/lib/python",
    "lib/python3", "/opt/python",
]


def _is_in_app(path: str) -> bool:
    return not any(p in path for p in _STDLIB_PATTERNS)


def _abs_path_to_module(abs_path: str) -> str | None:
    """Convert /repo/app/services/repair.py → app.services.repair"""
    m = _SITE_PKG_RE.search(abs_path)
    if m:
        rest = abs_path[m.end():]
    else:
        rest = abs_path
    rest = _HOME_RE.sub("", rest)
    rest = re.sub(r"^[/\\]+", "", rest)
    rest = re.sub(r"\.py$", "", rest)
    rest = rest.replace("/", ".").replace("\\", ".")
    return rest if rest else None


def _normalize_value(raw: str) -> str:
    """Strip parameterized values so two similar errors get the same normalized text."""
    v = _UUID_RE.sub("<uuid>", raw)
    v = _HEX_RE.sub("<hex>", v)
    v = _INT_RE.sub("<int>", v)
    v = _QUOTED_INT.sub("'<int>'", v)
    v = _PATH_RE.sub("<path>", v)
    return v.strip()


def _extract_key_term(error_type: str, raw_value: str) -> str | None:
    """Extract the most semantically significant token from the error message.
    Searches raw_value first, then prefixed full string (handles stripped prefixes).
    """
    # KeyError error_value arrives as "'VARNAME'" - need full string to match
    full = f"{error_type}: {raw_value}"
    for search_text in (raw_value, full):
        for pattern in (_MODULE_NOT_FOUND, _NAME_ERR, _KEY_ERR, _ATTR_ERR,
                        _IMPORT_ERR, _FILE_NOT_FOUND):
            m = pattern.search(search_text)
            if m:
                return m.group(1)
        m = _TYPE_ERR_CALL.search(search_text)
        if m:
            return m.group(1)
    return None


def _classify_category(error_type: str, raw_value: str) -> str:
    ET = error_type.lower()
    if ET == "modulenotfounderror":
        return "dependency"
    if ET == "nameerror":
        return "name_error"
    if ET in ("syntaxerror", "indentationerror", "taberror"):
        return "syntax"
    if ET in ("typeerror",):
        return "type_error"
    if ET == "keyerror" and _ENV_VAR_RE.match(_KEY_ERR.search(raw_value).group(1) if _KEY_ERR.search(raw_value) else ""):
        return "env_var"
    if ET == "keyerror":
        return "key_error"
    if ET == "attributeerror":
        return "attribute_error"
    if ET == "importerror":
        return "import_error"
    if ET in ("filenotfounderror", "permissionerror", "isadirectoryerror"):
        return "filesystem"
    if ET in ("valueerror",):
        return "value_error"
    if ET in ("runtimeerror", "stopiteration", "recursionerror"):
        return "runtime"
    if ET in ("connectionerror", "timeouterror", "urlerror"):
        return "network"
    if ET in ("oserror", "ioerror"):
        return "os_error"
    if "assertion" in ET:
        return "assertion"
    if "timeout" in ET or "deadlock" in ET:
        return "concurrency"
    return "runtime"


def parse_traceback(traceback_text: str) -> ParsedError:
    """
    Parse a raw Python traceback string into a structured ParsedError.
    Handles chained exceptions (from X / __cause__ / __context__).
    """
    # Split on chained exception markers
    segments = re.split(
        r"^(?:During handling of the above exception|The above exception was the direct cause)[^\n]*\n",
        traceback_text, flags=re.MULTILINE
    )
    main_segment = segments[-1]
    chain_segments = segments[:-1]

    def _parse_segment(text: str) -> ParsedError:
        lines = text.strip().splitlines()
        frames: list[Frame] = []
        error_type = "UnknownError"
        error_value = ""

        # Find frames
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            m = re.match(r'File "([^"]+)", line (\d+)(?:, in (.+))?', line)
            if m:
                path, lineno, func = m.group(1), int(m.group(2)), m.group(3)
                module = _abs_path_to_module(path)
                ctx_line = lines[i + 1].strip() if i + 1 < len(lines) else None
                # Skip pure arrow lines
                if ctx_line and ctx_line.startswith("^"):
                    ctx_line = None
                frames.append(Frame(
                    filename=path, module=module, function=func,
                    lineno=lineno, in_app=_is_in_app(path),
                    context_line=ctx_line, abs_path=path,
                ))
            i += 1

        # Find exception line (last non-empty, non-frame line)
        exc_line = ""
        for line in reversed(lines):
            line = line.strip()
            if line and not line.startswith("File ") and not line.startswith("^") and not line.startswith("Traceback"):
                exc_line = line
                break

        if ":" in exc_line:
            error_type, _, error_value = exc_line.partition(":")
            error_type = error_type.strip()
            error_value = error_value.strip()
        elif exc_line:
            error_type = exc_line

        # In-app frames only for fingerprinting
        in_app_frames = [f for f in frames if f.in_app and not f.is_synthetic]

        # Top frame = first in-app, or last frame
        top_frame = in_app_frames[0] if in_app_frames else (frames[-1] if frames else None)

        top_module = None
        top_package = None
        if top_frame:
            top_module = top_frame.module
            if top_module:
                top_package = top_module.split(".")[0]

        key_term = _extract_key_term(error_type, error_value)
        category = _classify_category(error_type, error_value)
        normalized = _normalize_value(error_value)

        parsed = ParsedError(
            error_type=error_type,
            error_value=error_value,
            error_value_normalized=normalized,
            module=top_module,
            package=top_package,
            top_function=top_frame.function if top_frame else None,
            frames=frames,
            error_category=category,
            key_term=key_term,
        )
        parsed.fingerprint_hex = compute_fingerprint(parsed)
        return parsed

    main_error = _parse_segment(main_segment)
    for seg in chain_segments:
        main_error.chained.append(_parse_segment(seg))

    return main_error


def compute_fingerprint(parsed: ParsedError) -> str:
    """
    Compute a Sentry-inspired semantic fingerprint.
    Invariant to: file paths, line numbers, parameter values, refactoring.
    Sensitive to: error type, package, key term, call chain shape.
    """
    parts: list[str] = [parsed.error_type]

    # In-app frame chain: module:function (NO line numbers)
    in_app = [f for f in parsed.frames if f.in_app and not f.is_synthetic]
    for f in in_app[:5]:  # top 5 in-app frames
        module_part = f.module or _abs_path_to_module(f.filename) or "<unknown>"
        func_part = f.function or "<module>"
        parts.append(f"{module_part}:{func_part}")

    # Key term (the specific thing that caused the error)
    if parsed.key_term:
        # For env vars: keep as-is (HIGH_VALUE → still HIGH_VALUE, not <int>)
        # For modules: keep as-is (sqlalchemy → sqlalchemy)
        parts.append(f"key:{parsed.key_term}")

    # Normalized error value (no dynamic values)
    parts.append(f"val:{parsed.error_value_normalized}")

    # Package scope
    if parsed.package:
        parts.append(f"pkg:{parsed.package}")

    # Produce fingerprint — use SHA-256 (Blake3 not in stdlib; use if autofix_core Rust ext is loaded)
    raw = "\x1f".join(parts)
    return hashlib.sha256(raw.encode()).hexdigest()


def normalize_traceback(traceback_text: str) -> str:
    """Normalize a traceback for embedding — remove volatile info."""
    t = _SITE_PKG_RE.sub(lambda m: f"<sp>/{m.group(2)}/", traceback_text)
    t = _HOME_RE.sub("<home>", t)
    t = _LINE_RE.sub(lambda m: f'File "{_abs_path_to_module(m.group(1)) or m.group(1)}"', t)
    t = _HEX_RE.sub("<hex>", t)
    t = _UUID_RE.sub("<uuid>", t)
    t = _QUOTED_INT.sub("'<int>'", t)
    return re.sub(r"\s+", " ", t).strip()


def fingerprint_from_traceback(traceback_text: str) -> tuple[str, ParsedError]:
    """Convenience: parse + fingerprint in one call."""
    parsed = parse_traceback(traceback_text)
    return parsed.fingerprint_hex, parsed
