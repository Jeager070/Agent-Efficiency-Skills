"""Optional zero-dependency stdio LSP (Language Server Protocol) bridge for semantic reference lookup.

Talks JSON-RPC 2.0 (`Content-Length` framed) over stdin/stdout to locally installed language servers
(`typescript-language-server`, `pyright-langserver`, `pylsp`, `rust-analyzer`, `gopls`).
Strictly optional: gracefully reports `available=False` and lets callers fall back to the local SQLite index.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

from _ae_core import is_within, normalize_rel_path

# Ordered preference per language extension group
LSP_SERVER_SPECS: Dict[str, Tuple[str, List[Tuple[str, List[str]]]]] = {
    "ts": ("typescript", [("typescript-language-server", ["--stdio"]), ("vtsls", ["--stdio"])]),
    "tsx": ("typescriptreact", [("typescript-language-server", ["--stdio"]), ("vtsls", ["--stdio"])]),
    "js": ("javascript", [("typescript-language-server", ["--stdio"]), ("vtsls", ["--stdio"])]),
    "jsx": ("javascriptreact", [("typescript-language-server", ["--stdio"]), ("vtsls", ["--stdio"])]),
    "mjs": ("javascript", [("typescript-language-server", ["--stdio"])]),
    "cjs": ("javascript", [("typescript-language-server", ["--stdio"])]),
    "py": ("python", [("pyright-langserver", ["--stdio"]), ("basedpyright-langserver", ["--stdio"]), ("pylsp", [])]),
    "pyi": ("python", [("pyright-langserver", ["--stdio"]), ("basedpyright-langserver", ["--stdio"]), ("pylsp", [])]),
    "rs": ("rust", [("rust-analyzer", [])]),
    "go": ("go", [("gopls", ["serve"])]),
}


def resolve_lsp_command(lang_ext: str, override_cmd: Optional[Sequence[str]] = None) -> Tuple[Optional[str], List[str]]:
    """Resolve `(language_id, argv)` for an extension, or `(None, [])` if no local LSP server is installed."""
    lang_id = LSP_SERVER_SPECS.get(lang_ext.lower(), ("plaintext", []))[0]
    if override_cmd:
        return lang_id, list(override_cmd)
    spec = LSP_SERVER_SPECS.get(lang_ext.lower())
    if not spec:
        return None, []
    for exe, extra in spec[1]:
        found = shutil.which(exe)
        if found:
            return lang_id, [found, *extra]
    return None, []


def _uri_to_relpath(repo: Path, uri: str) -> Optional[str]:
    if not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    raw_path = unquote(parsed.path)
    # Handle Windows `/C:/...` URI path
    if os.name == "nt" and len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    try:
        resolved = Path(raw_path).resolve()
        if not is_within(resolved, repo):
            return None
        return normalize_rel_path(resolved.relative_to(repo).as_posix())
    except Exception:
        return None


def _write_lsp_msg(stream: Any, payload: Dict[str, Any]) -> None:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
    stream.write(header + raw)
    stream.flush()


def _read_lsp_msg(stream: Any) -> Optional[Dict[str, Any]]:
    headers: Dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        s = line.decode("ascii", errors="replace").strip()
        if not s:
            if headers:
                break
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8", errors="replace"))


def _wait_for_response(stdout: Any, req_id: int, max_messages: int = 80) -> Optional[Dict[str, Any]]:
    """Read LSP messages until response matching `req_id` arrives (skipping server notifications)."""
    for _ in range(max_messages):
        msg = _read_lsp_msg(stdout)
        if msg is None:
            return None
        if msg.get("id") == req_id and ("result" in msg or "error" in msg):
            return msg
    return None


def query_lsp_references(
    repo: Path,
    rel_path: str,
    line_1based: int,
    character_0based: int,
    *,
    timeout_s: float = 8.0,
    server_cmd: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Query `textDocument/references` from an installed LSP server and return normalized in-repo locations."""
    repo_r = repo.resolve()
    rel = normalize_rel_path(rel_path)
    target_file = (repo_r / rel).resolve()
    if not target_file.is_file() or not is_within(target_file, repo_r):
        return {"available": False, "reason": f"Target file not readable inside repo: {rel}", "locations": []}

    ext = target_file.suffix.lower().lstrip(".")
    lang_id, argv = resolve_lsp_command(ext, override_cmd=server_cmd)
    if not argv or not lang_id:
        return {
            "available": False,
            "reason": f"No local LSP server installed for '.{ext}' (install e.g. typescript-language-server, pyright-langserver, rust-analyzer, or gopls).",
            "locations": [],
        }

    text = target_file.read_text(encoding="utf-8", errors="replace")
    root_uri = repo_r.as_uri()
    doc_uri = target_file.as_uri()

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(repo_r),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return {"available": False, "reason": f"Failed to start LSP server ({argv[0]}): {exc}", "locations": []}

    assert proc.stdin and proc.stdout
    locations: List[Dict[str, Any]] = []
    try:
        _write_lsp_msg(proc.stdin, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "capabilities": {"textDocument": {"references": {"dynamicRegistration": False}}},
            },
        })
        init_resp = _wait_for_response(proc.stdout, 1)
        if not init_resp or "error" in init_resp:
            return {"available": False, "server": Path(argv[0]).name, "reason": "LSP initialize failed", "locations": []}

        _write_lsp_msg(proc.stdin, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
        _write_lsp_msg(proc.stdin, {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {"uri": doc_uri, "languageId": lang_id, "version": 1, "text": text},
            },
        })
        _write_lsp_msg(proc.stdin, {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/references",
            "params": {
                "textDocument": {"uri": doc_uri},
                "position": {"line": max(0, line_1based - 1), "character": max(0, character_0based)},
                "context": {"includeDeclaration": False},
            },
        })
        ref_resp = _wait_for_response(proc.stdout, 2)
        raw_locs = (ref_resp or {}).get("result") or []
        seen: set[Tuple[str, int]] = set()
        for loc in raw_locs if isinstance(raw_locs, list) else []:
            if not isinstance(loc, dict):
                continue
            uri = str(loc.get("uri") or loc.get("targetUri") or "")
            rng = loc.get("range") or loc.get("targetSelectionRange") or {}
            start = rng.get("start") if isinstance(rng, dict) else {}
            ln_1 = int(start.get("line", 0)) + 1 if isinstance(start, dict) else 1
            rel_hit = _uri_to_relpath(repo_r, uri)
            if rel_hit and (rel_hit, ln_1) not in seen:
                seen.add((rel_hit, ln_1))
                locations.append({"path": rel_hit, "line": ln_1})

        _write_lsp_msg(proc.stdin, {"jsonrpc": "2.0", "id": 3, "method": "shutdown", "params": None})
        _write_lsp_msg(proc.stdin, {"jsonrpc": "2.0", "method": "exit", "params": None})
        return {"available": True, "server": Path(argv[0]).name, "locations": locations}
    except Exception as exc:
        return {"available": False, "server": Path(argv[0]).name, "reason": f"LSP query error: {exc}", "locations": []}
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            proc.wait(timeout=min(2.0, timeout_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
