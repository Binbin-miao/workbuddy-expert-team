#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AOCI Deterministic Pre-Scanner & Drift Detector.
Computes SHA-256 digests against baseline.json and verifies aoci.code.txt coverage
before committing a baseline (prevents permanent stale-cache blindness).
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

NL = chr(10)

IGNORED_DIRS = {
    ".git", ".svn", ".hg", "node_modules", "target", "dist", "build", "out",
    ".next", ".nuxt", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".scratch", ".learnings", ".aoci",
    ".idea", ".vscode", "coverage", "vendor", "Pods", ".gradle",
}
IGNORED_EXTS = {
    ".lock", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".bmp",
    ".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".pdf", ".docx", ".xlsx",
    ".pptx", ".zip", ".tar", ".gz", ".7z", ".exe", ".dll", ".so", ".dylib",
    ".wasm", ".ttf", ".otf", ".woff", ".woff2", ".pyc", ".class", ".o", ".a",
    ".min.js", ".min.css", ".map", ".db", ".sqlite", ".sqlite3",
}
IGNORED_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
    "poetry.lock", "uv.lock", "composer.lock", "Gemfile.lock",
    "aoci.txt", "aoci.meta.txt", "aoci.code.txt", "aoci.database.txt",
}

SYMBOL_RE = re.compile(
    r"^(?:export\s+)?(?:async\s+)?(?:pub(?:\([^)]*\))?\s+)?"
    r"(?:fn|def|class|struct|enum|trait|interface|type|const|function)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
INDEX_LINE_RE = re.compile(r"^(.+?)\[[A-Za-z0-9_-]{2,8}\]\s*:")


def size_tier(lines: int) -> str:
    if lines >= 400:
        return "L"
    if lines >= 150:
        return "M"
    if lines >= 40:
        return "S"
    return "T"


def is_binary_bytes(chunk: bytes) -> bool:
    return b"\x00" in chunk


def resolve_code_index(repo_root: Path, explicit: str = None) -> Path:
    if explicit:
        p = Path(explicit)
        return p if p.is_absolute() else (repo_root / p)
    root_idx = repo_root / "aoci.code.txt"
    if root_idx.is_file() or (repo_root / ".aoci" / "config.json").is_file():
        return root_idx
    return repo_root / ".scratch" / "aoci" / "aoci.code.txt"


def parse_indexed_paths(code_index_path: Path) -> set:
    if not code_index_path.is_file():
        return set()
    indexed = set()
    for raw in code_index_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = INDEX_LINE_RE.match(line)
        if m:
            indexed.add(m.group(1).strip())
    return indexed


def scan_repo(repo_root: Path):
    files = {}
    for root, dirs, filenames in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".tmp"))
        for fname in sorted(filenames):
            if fname in IGNORED_NAMES or fname.startswith(".env") or fname.endswith((".bak", ".tmp")):
                continue
            fpath = Path(root) / fname
            suffix = fpath.suffix.lower()
            if suffix in IGNORED_EXTS or fname.endswith((".min.js", ".min.css")):
                continue
            try:
                if fpath.is_symlink() or not fpath.is_file() or fpath.stat().st_size > 512 * 1024:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if is_binary_bytes(raw[:4096]):
                continue
            rel = fpath.relative_to(repo_root).as_posix()
            sha = hashlib.sha256(raw).hexdigest()
            text = raw.decode("utf-8", errors="ignore")
            lines = len(text.splitlines())
            syms = SYMBOL_RE.findall(text)[:10]
            files[rel] = {
                "sha256": sha,
                "lines": lines,
                "size": size_tier(lines),
                "symbols": syms,
            }
    return files


def main():
    parser = argparse.ArgumentParser(description="AOCI Deterministic Pre-Scanner & Drift Detector")
    parser.add_argument("--repo", default=".", help="Repository root path")
    parser.add_argument("--baseline", default=".scratch/aoci/baseline.json", help="Baseline JSON path")
    parser.add_argument("--code-index", default=None, help="Path to aoci.code.txt")
    parser.add_argument("--commit-baseline", action="store_true", help="Write current scan as new baseline")
    parser.add_argument("--allow-partial", action="store_true", help="Commit baseline even if index misses files")
    args = parser.parse_args()

    repo_root = Path(args.repo).resolve()
    baseline_path = Path(args.baseline)
    if not baseline_path.is_absolute():
        baseline_path = repo_root / baseline_path
    code_index_path = resolve_code_index(repo_root, args.code_index)

    current = scan_repo(repo_root)
    previous = {}
    if baseline_path.exists():
        try:
            previous = json.loads(baseline_path.read_text(encoding="utf-8")).get("files", {})
        except Exception:
            previous = {}

    def digest_differs(path_key: str) -> bool:
        prev_sha = str(previous[path_key].get("sha256", ""))
        curr_sha = current[path_key]["sha256"]
        if len(prev_sha) == 16:
            return curr_sha[:16] != prev_sha
        return curr_sha != prev_sha

    added = [p for p in current if p not in previous]
    modified = [p for p in current if p in previous and digest_differs(p)]
    deleted = [p for p in previous if p not in current]
    unchanged_count = len(current) - len(added) - len(modified)

    indexed_paths = parse_indexed_paths(code_index_path)
    missing_from_index = sorted(p for p in current if p not in indexed_paths)
    stale_in_index = sorted(p for p in indexed_paths if p not in current)

    committed = False
    commit_error = None
    if args.commit_baseline:
        if (not code_index_path.is_file() or missing_from_index) and not args.allow_partial:
            commit_error = "aoci.code.txt missing or incomplete; update index entries before --commit-baseline"
        else:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": "aoci-baseline/v2",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "file_count": len(current),
                "code_index": code_index_path.relative_to(repo_root).as_posix()
                if code_index_path.is_relative_to(repo_root)
                else code_index_path.name,
                "files": current,
            }
            baseline_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + NL, encoding="utf-8")
            committed = True

    summary = {
        "repo": repo_root.name,
        "code_index_exists": code_index_path.is_file(),
        "total_managed_files": len(current),
        "unchanged": unchanged_count,
        "added": [{**current[p], "path": p} for p in added],
        "modified": [{**current[p], "path": p} for p in modified],
        "deleted": deleted,
        "missing_from_index": missing_from_index,
        "stale_in_index": stale_in_index,
        "baseline_committed": committed,
    }
    if commit_error:
        summary["error"] = commit_error
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if commit_error:
        sys.exit(2)


if __name__ == "__main__":
    main()
