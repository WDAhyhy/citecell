#!/usr/bin/env python3
"""Download and/or SHA-256 verify the multi-source real-world pointer dataset
(`data/manifest/pointer/multisource_real_v1/`).

Third-party documents are NEVER stored in or redistributed with this repository.
Users run this script to fetch the original public files into a directory *outside*
the repository (or verify an existing local cache directory with `--verify-only`)
and check that every file matches its recorded SHA-256 hash.

Politeness & compliance:
- Sends a plain HTTP GET with a polite interval (`--delay`, default 1.5s) when downloading.
- Checks binary magic bytes (`%PDF-` or `PK\\x03\\x04`) and does NOT attempt to bypass
  JavaScript challenges, logins, or anti-bot walls. If any URL is unreachable or altered
  upstream, logs the skip cleanly (`CiteCellEvaluator` counts missing pointer files under
  `n_missing`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = REPO_ROOT / "data" / "manifest" / "pointer" / "multisource_real_v1" / "pointer_manifest.jsonl"
MAX_BYTES = 15 * 1024 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; CiteCell-Pointer-Verifier/0.1)"


def _valid_magic(data: bytes, fmt: str) -> bool:
    if fmt == "pdf":
        return data.startswith(b"%PDF-")
    if fmt in ("docx", "xlsx"):
        return data.startswith(b"PK\x03\x04")
    return False


def load_pointer_manifest(manifest_path: Path = DEFAULT_MANIFEST) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for ln in manifest_path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    return rows


def sync_and_verify(
    *,
    raw_dir: Path,
    manifest_path: Path = DEFAULT_MANIFEST,
    verify_only: bool = False,
    delay_s: float = 1.5,
    strict: bool = False,
) -> dict[str, Any]:
    raw_dir = raw_dir.resolve()
    if REPO_ROOT.resolve() in (raw_dir, *raw_dir.parents):
        raise ValueError(f"raw_dir must be outside the git repository ({REPO_ROOT}), got {raw_dir}")
    raw_dir.mkdir(parents=True, exist_ok=True)

    rows = load_pointer_manifest(manifest_path)
    verified: list[str] = []
    downloaded: list[str] = []
    missing_or_failed: list[dict[str, str]] = []

    for row in rows:
        doc_id = row["doc_id"]
        expected_sha = row["sha256"]
        fmt = row["format"]
        url = row["url"]
        local_file = raw_dir / f"{doc_id}.{fmt}"

        if local_file.is_file():
            data = local_file.read_bytes()
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha == expected_sha and _valid_magic(data, fmt):
                verified.append(doc_id)
                continue
            if verify_only:
                missing_or_failed.append({"doc_id": doc_id, "reason": f"sha_or_magic_mismatch:{actual_sha[:16]}"})
                continue

        if verify_only:
            missing_or_failed.append({"doc_id": doc_id, "reason": "file_missing"})
            continue

        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(MAX_BYTES + 1)
        except Exception as exc:
            missing_or_failed.append({"doc_id": doc_id, "reason": f"download_error:{type(exc).__name__}"})
            time.sleep(delay_s)
            continue

        if len(data) > MAX_BYTES or not _valid_magic(data, fmt):
            missing_or_failed.append({"doc_id": doc_id, "reason": "invalid_magic_or_size"})
            time.sleep(delay_s)
            continue

        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected_sha:
            missing_or_failed.append({"doc_id": doc_id, "reason": f"sha_mismatch:{actual_sha[:16]}"})
            time.sleep(delay_s)
            continue

        local_file.write_bytes(data)
        downloaded.append(doc_id)
        verified.append(doc_id)
        time.sleep(delay_s)

    report = {
        "total_manifest": len(rows),
        "verified": len(verified),
        "downloaded": len(downloaded),
        "missing_or_failed": missing_or_failed,
    }
    if strict and missing_or_failed:
        raise RuntimeError(f"Pointer verification failed for {len(missing_or_failed)} file(s): {missing_or_failed}")
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download and SHA-256 verify CiteCell multi-source real benchmark files.")
    parser.add_argument("--raw-dir", required=True, help="Directory OUTSIDE this git repo to store/verify raw files")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="Path to pointer_manifest.jsonl")
    parser.add_argument("--verify-only", action="store_true", help="Verify existing files only without network requests")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any file is missing or mismatched")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between HTTP requests (default: 1.5)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = sync_and_verify(
        raw_dir=Path(args.raw_dir),
        manifest_path=Path(args.manifest),
        verify_only=args.verify_only,
        delay_s=args.delay,
        strict=args.strict,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if not report["missing_or_failed"] else (1 if args.strict else 0)


if __name__ == "__main__":
    raise SystemExit(main())
