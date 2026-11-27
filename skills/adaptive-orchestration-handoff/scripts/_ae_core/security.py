"""Unified secret exclusion/redaction, path normalization, containment, and prompt-injection framing."""
from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import List, Set, Tuple

_BIDI_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069\u200e\u200f]")

# Regular source code extensions where filenames like `credentials.py` or `secrets_manager.ts`
# represent code (not raw credential dumps). Hardcoded secrets inside them are still redacted.
SOURCE_CODE_EXTS: Set[str] = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".java", ".kt", ".kts", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".hh",
    ".cs", ".php", ".rb", ".swift", ".scala", ".sh", ".bash", ".zsh", ".ps1", ".sql",
    ".vue", ".svelte", ".astro", ".dart", ".zig", ".lua", ".ex", ".exs", ".sol",
    ".groovy", ".md", ".mdx", ".rst",
}

# Always secret regardless of extension (dotenv, private keys, terraform state/vars, auth dumps)
HARD_SECRET_PATH_RE = re.compile(
    r"(^|/)("
    r"\.env($|\.(?!example$|sample$|template$).*)"
    r"|.*\.env($|\.(?!example$|sample$|template$).*)"
    r"|\.envrc$"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?(\.|$)"
    r"|.*\.(pem|key|p8|p12|pfx|jks|keystore|kdbx|ppk|gpg|asc|tfvars|tfvars\.json)$"
    r"|.*\.tfstate(\.backup)?$"
    r"|\.(npmrc|pypirc|netrc|htpasswd|git-credentials)$"
    r"|.*service[-_]?account.*\.json$"
    r"|(?:auth|local\.settings)\.json$"
    r")",
    re.IGNORECASE,
)

# Secret/credential filename heuristic applied to config/data/extensionless files (not source code)
SOFT_SECRET_NAME_RE = re.compile(
    r"(^|/)(?:^|.*[./_-])(secrets?|credentials?|client_secret)(?:[./_-]|$)",
    re.IGNORECASE,
)

# Backwards-compatible compiled pattern matching all hard secret paths + config/data secret names
SECRET_PATH_RE = re.compile(
    r"(^|/)("
    r"\.env($|\.(?!example$|sample$|template$).*)"
    r"|.*\.env($|\.(?!example$|sample$|template$).*)"
    r"|\.envrc$"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?(\.|$)"
    r"|.*\.(pem|key|p8|p12|pfx|jks|keystore|kdbx|ppk|gpg|asc|tfvars|tfvars\.json)$"
    r"|.*\.tfstate(\.backup)?$"
    r"|\.(npmrc|pypirc|netrc|htpasswd|git-credentials)$"
    r"|(?:^|.*[./_-])(secrets?|credentials?|client_secret)(?:[./_-]|$)"
    r"|.*service[-_]?account.*\.json$"
    r"|(?:auth|local\.settings)\.json$"
    r")",
    re.IGNORECASE,
)

_ASSIGNMENT_KEYS = (
    r"api[_-]?key|secret[_-]?key|client[_-]?secret|signing[_-]?secret"
    r"|aws_secret_access_key|access[_-]?token|refresh[_-]?token"
    r"|password|passwd|private[_-]?key|db_pass"
)

# Quoted string literal assignment: e.g. password = "SuperSecret123", "api_key": "abcd1234ef"
_QUOTED_SECRET_ASSIGN_RE = re.compile(
    rf"""(?i)((?:{_ASSIGNMENT_KEYS})\s*['"]?\s*[:=]\s*)(['"])([^\s'"\n]{{8,}})\2"""
)

# Unquoted config/env assignment: e.g. password: supersecret123, AWS_SECRET_ACCESS_KEY=wJalrXU...
# Excludes expressions with (), [], {}, whitespace, or trailing punctuation so code is preserved.
_UNQUOTED_SECRET_ASSIGN_RE = re.compile(
    rf"""(?i)((?:{_ASSIGNMENT_KEYS})\s*[:=]\s*)([^\s'"\n#;,(){{}}\[\]<>]{{8,}})"""
)

# Code-expression / type-annotation / placeholder heuristics that must NOT be redacted
_CODE_EXPR_VALUE_RE = re.compile(
    r"^(?:"
    r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+"  # dotted property/variable chain: pair.accessToken, self.token
    r"|[A-Za-z_$][\w$]*::[A-Za-z_:]+"           # Rust/C++ scoped path
    r"|\$\{?[\w.-]+\}?"                         # shell/template var: $SECRET, ${API_KEY}
    r"|process\.env\.[\w]+"                     # process.env.X
    r"|(?:string|number|boolean|object|unknown|undefined|null|none|true|false|optional|str|int|bytes)"
    r"|(?:replace[-_]?me|change[-_]?me|your[-_].*|example[-_].*|placeholder.*|dummy[-_].*|<[^>]+>)"
    r")$",
    re.IGNORECASE,
)

_HIGH_CONFIDENCE_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(
            r"\b(?:"
            r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
            r"|sk_(?:live|test)_[A-Za-z0-9]{16,}"
            r"|rk_(?:live|test)_[A-Za-z0-9]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|glpat-[A-Za-z0-9_-]{16,}"
            r"|npm_[A-Za-z0-9]{20,}"
            r"|pypi-[A-Za-z0-9_-]{20,}"
            r"|hf_[A-Za-z0-9]{20,}"
            r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
            r"|AIza[0-9A-Za-z_-]{30,}"
            r"|xox[baprs]-[A-Za-z0-9-]{15,}"
            r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r")\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    (re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|https?)://[^:/@\s]{1,64}:)([^@\s]{4,})(@)"), r"\1[REDACTED_SECRET]\3"),
)

SECRET_CONTENT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    *_HIGH_CONFIDENCE_PATTERNS,
    (_QUOTED_SECRET_ASSIGN_RE, r"\1\2[REDACTED_SECRET]\2"),
)


def is_secret_path(rel_path: str) -> bool:
    """Return True if a repo-relative path is a secret/credential file.

    Always blocks `.env*` (except examples/templates), private keys, terraform vars/state,
    service-account JSONs, etc. For `*secret*` / `*credential*` names, blocks config/data files
    while allowing regular source code files (whose contents are still secret-redacted).
    """
    norm = normalize_rel_path(rel_path)
    if not norm:
        return False
    if HARD_SECRET_PATH_RE.search(norm):
        return True
    if SOFT_SECRET_NAME_RE.search(norm):
        ext = Path(norm).suffix.lower()
        if ext not in SOURCE_CODE_EXTS:
            return True
    return False


def _is_likely_code_value(val: str) -> bool:
    if not val:
        return True
    if val.startswith("[REDACTED"):
        return True
    if _CODE_EXPR_VALUE_RE.match(val):
        return True
    # Snake-case / camelCase single-word identifier with no digits and no symbols (e.g. `my_password`, `userToken`)
    if re.fullmatch(r"[a-z][a-z0-9_]*_[a-z0-9_]+", val) and not any(ch.isdigit() for ch in val):
        return True
    if re.fullmatch(r"[a-z]+(?:[A-Z][a-z]+)+", val):
        return True
    return False


def _redact_quoted_assign(m: re.Match[str]) -> str:
    prefix, quote, val = m.group(1), m.group(2), m.group(3)
    if _is_likely_code_value(val):
        return m.group(0)
    return f"{prefix}{quote}[REDACTED_SECRET]{quote}"


def _redact_unquoted_assign(m: re.Match[str]) -> str:
    prefix, val = m.group(1), m.group(2)
    # Check if followed by `(` or `[` in original string (function call or subscript like os.environ[...])
    end_pos = m.end()
    src = m.string
    if end_pos < len(src) and src[end_pos] in ("(", "[", "."):
        return m.group(0)
    if _is_likely_code_value(val):
        return m.group(0)
    return f"{prefix}[REDACTED_SECRET]"


def sanitize_inline(text: str) -> str:
    return " ".join(_BIDI_CTRL_RE.sub("", text).splitlines()).strip()


def redact_secrets(text: str) -> str:
    out = text
    for pat, repl in _HIGH_CONFIDENCE_PATTERNS:
        out = pat.sub(repl, out)
    out = _QUOTED_SECRET_ASSIGN_RE.sub(_redact_quoted_assign, out)
    out = _UNQUOTED_SECRET_ASSIGN_RE.sub(_redact_unquoted_assign, out)
    return out


def has_secret_leak(text: str) -> bool:
    """Return True if text contains any secret caught by `redact_secrets` (100% parity)."""
    return redact_secrets(text) != text


def find_secret_leak_lines(text: str) -> List[int]:
    """Return 1-indexed line numbers containing secrets (including multi-line private key headers)."""
    lines: List[int] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if has_secret_leak(line):
            lines.append(idx)
    if not lines and has_secret_leak(text):
        lines.append(1)
    return lines


def redact_secrets_with_flag(text: str) -> Tuple[str, bool]:
    cleaned = _BIDI_CTRL_RE.sub("", text)
    out = redact_secrets(cleaned)
    return out, (out != cleaned)


def normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative path without stripping leading dots on dotfiles (`.env`, `.github`)."""
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return ""
    norm = posixpath.normpath(norm)
    return "" if norm == "." else norm


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def frame_untrusted_data(label: str, text: str) -> str:
    if not text:
        return ""
    safe = text.replace("</untrusted_repo_data>", "<\\/untrusted_repo_data>")
    return f'<untrusted_repo_data layer="{label}">\n{safe.rstrip()}\n</untrusted_repo_data>\n'
