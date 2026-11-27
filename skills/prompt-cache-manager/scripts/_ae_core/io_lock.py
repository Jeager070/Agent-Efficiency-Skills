"""Cross-platform POSIX (fcntl) + Windows (msvcrt) file locking, atomic IO, hashing & git helpers."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Sequence, Tuple

from _ae_core.security import is_within

try:
    import fcntl
except ImportError:  # pragma: no cover (Windows)
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover (POSIX)
    msvcrt = None  # type: ignore[assignment]


def configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows/narrow locales so Unicode CLI output never crashes."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def canonicalize_text(text: str) -> str:
    if not text:
        return ""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in norm.split("\n")]
    out = "\n".join(lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return (out + "\n") if out else ""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_prefix_id(l0: str, l1: str) -> Tuple[str, str]:
    combined_sha = sha256_text(l0 + "\n---LAYER_BOUNDARY---\n" + l1)
    return f"pfx-{combined_sha[:12]}", combined_sha


def _acquire_win_lock(fd: int, timeout_s: float = 10.0) -> None:
    """Acquire an exclusive byte-range lock on Windows via msvcrt.locking with bounded backoff."""
    deadline = time.monotonic() + timeout_s
    delay = 0.01
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[union-attr]
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for Windows file lock after {timeout_s}s")
            time.sleep(delay)
            delay = min(0.1, delay * 1.5)


def _release_win_lock(fd: int) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[union-attr]
    except OSError:
        pass


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Cross-platform exclusive file lock: fcntl.flock on POSIX, msvcrt.locking on Windows."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise SystemExit(f"Refusing to follow symlinked lock file: {lock_path.name}")
    fh = lock_path.open("a+b")
    try:
        try:
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(b"\0")
                fh.flush()
        except OSError:
            pass
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            _acquire_win_lock(fh.fileno(), timeout_s=timeout_s)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        elif msvcrt is not None:
            _release_win_lock(fh.fileno())
        fh.close()


def atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise SystemExit(f"Refusing to overwrite symlinked file: {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix or ".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        for attempt in range(6):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj: Any, *, sort_keys: bool = False) -> None:
    atomic_write_text(path, json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=sort_keys) + "\n")


def git_cmd(repo: Path, args: Sequence[str], timeout: int = 4) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def ensure_git_info_exclude(repo: Path, patterns: Sequence[str] = (".agent-index/", ".agent-state/")) -> bool:
    """Ensure local AgentEfficiency dirs are excluded in `.git/info/exclude` (worktree-safe, never touches tracked `.gitignore`)."""
    repo_r = repo.resolve()
    try:
        r = git_cmd(repo_r, ["rev-parse", "--git-path", "info/exclude"], timeout=3)
        if r.returncode != 0 or not r.stdout.strip():
            return False
        raw_p = Path(r.stdout.strip())
        excl_path = raw_p if raw_p.is_absolute() else (repo_r / raw_p).resolve()
        if excl_path.is_symlink():
            return False
        existing = excl_path.read_text(encoding="utf-8", errors="replace") if excl_path.is_file() else ""
        existing_lines = {ln.strip() for ln in existing.splitlines() if ln.strip() and not ln.strip().startswith("#")}
        missing = [p for p in patterns if p not in existing_lines and p.rstrip("/") not in existing_lines]
        if not missing:
            return False
        excl_path.parent.mkdir(parents=True, exist_ok=True)
        header = "# AgentEfficiency local artifacts"
        block = ("\n" if existing and not existing.endswith("\n") else "") + (f"\n{header}\n" if header not in existing else "") + "\n".join(missing) + "\n"
        excl_path.write_text(existing + block, encoding="utf-8")
        return True
    except Exception:
        return False


def sources_fresh(repo: Path, source_files: Dict[str, str]) -> bool:
    repo_r = repo.resolve()
    for rel, old_sha in source_files.items():
        cand = Path(rel)
        if cand.is_absolute() or (repo_r / cand).is_symlink():
            return False
        fp = (repo_r / cand).resolve()
        if not is_within(fp, repo_r) or not fp.is_file():
            return False
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if rel.endswith("DECISIONS.md"):
            txt = txt.split("## Superseded / Archived Decisions", 1)[0].strip()
        if sha256_text(txt)[:16] != old_sha:
            return False
    return True
