"""Build code.zip for the submission from a clean staging folder.

    python package.py            # stage, zip, list, scan for keys
    python package.py --full     # also print every file in the zip

What goes in (the contents of code/, so README.md and evaluation/ sit at the zip root):
  - source, prompts, model_config.json, requirements.txt, .env.example, README.md
  - evaluation/ (checks, judge, reports: evaluation.md and usage_report.md)
  - traces/ for the scored cases only (case IDs in dataset/marketing_requests.csv)
What stays out (per SUBMISSION.md): all of code/cache/ (model-answer cache, results, logs, quota and
usage files, helper scripts), .env, .venv, __pycache__, the dataset, generated submissions and
anything else.

Afterwards it lists the zip, prints its size, and scans every staged file for API keys: Google-style
keys ("AIza..."), "API_KEY=<value>" lines other than the placeholders, and the actual key from the
local .env (compared, never printed). Any hit stops the build and deletes the zip.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODE = ROOT / "code"
STAGE = ROOT / "submission-stage"
ZIP = ROOT / "code.zip"

INCLUDE_CACHE: tuple[str, ...] = ()   # nothing under code/cache/ ships (SUBMISSION.md: no caches)
SKIP_DIRS = {"__pycache__", ".venv", "venv", ".git", ".pytest_cache", ".mypy_cache", ".idea", ".vscode"}
SKIP_FILES = {".env", ".DS_Store", "Thumbs.db"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp")
PLACEHOLDERS = {"", "...", "your-key-here", "optional", "your_key_here", "<your-key>"}
KEY_PATTERNS = [re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
                re.compile(r"\b(?:sk|gsk)_[0-9A-Za-z]{20,}"),
                re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")]
API_KEY_LINE = re.compile(r"\b([A-Z0-9_]*API_KEY)\s*=\s*['\"`]?([^\s'\"`#]*?)[.,;:]*(?=[\s'\"`#]|$)")


def scored_case_ids() -> set[str]:
    with (ROOT / "dataset" / "marketing_requests.csv").open(encoding="utf-8", newline="") as f:
        return {r["case_id"] for r in csv.DictReader(f)}


def wanted(rel: Path, scored: set[str]) -> bool:
    parts = rel.parts
    if any(p in SKIP_DIRS for p in parts) or rel.name in SKIP_FILES or rel.name.endswith(SKIP_SUFFIXES):
        return False
    if rel.name.startswith(".env") and rel.name != ".env.example":
        return False
    if parts[0] == "cache":
        return len(parts) > 2 and parts[1] in INCLUDE_CACHE and rel.suffix == ".json"
    if parts[0] == "traces":
        return rel.suffix == ".json" and rel.stem in scored
    return True


def stage() -> list[Path]:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir()
    scored = scored_case_ids()
    copied = []
    for src in sorted(CODE.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(CODE)
        if wanted(rel, scored):
            dst = STAGE / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(rel)
    return copied


def local_key_values() -> list[str]:
    """Real key values from the local .env, so the scan can prove they are absent (never printed)."""
    env = ROOT / ".env"
    vals = []
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = API_KEY_LINE.search(line)
            if m and m.group(2) not in PLACEHOLDERS and len(m.group(2)) >= 16:
                vals.append(m.group(2))
    vals += [v for k, v in os.environ.items() if k.endswith("API_KEY") and v and len(v) >= 16]
    return list(dict.fromkeys(vals))


def scan(files: list[Path]) -> list[str]:
    secrets = local_key_values()
    hits = []
    for rel in files:
        text = (STAGE / rel).read_text(encoding="utf-8", errors="ignore")
        for pat in KEY_PATTERNS:
            if pat.search(text):
                hits.append(f"{rel.as_posix()}: matches {pat.pattern[:20]}...")
        for m in API_KEY_LINE.finditer(text):
            if m.group(2) not in PLACEHOLDERS and not m.group(2).startswith(("os.", "{", "$", "<")):
                hits.append(f"{rel.as_posix()}: {m.group(1)}= has a value that is not a placeholder")
        for s in secrets:
            if s in text:
                hits.append(f"{rel.as_posix()}: contains the API key from the local .env")
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="print every file in the zip")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for need in ("README.md", "main.py", "requirements.txt", ".env.example",
                 "evaluation/evaluation.md", "evaluation/usage_report.md"):
        p = CODE / need
        if not p.exists() or p.stat().st_size == 0:
            print(f"WARNING: code/{need} is missing or empty")

    files = stage()
    hits = scan(files)
    if hits:
        print("Secret scan FAILED; no zip written:")
        for h in hits:
            print("  " + h)
        return 1

    if ZIP.exists():
        aside = ZIP.with_name(f"code.zip.{time.strftime('%Y%m%dT%H%M%S')}.old")
        ZIP.rename(aside)
        print(f"Moved the earlier code.zip aside to {aside.name}")
    with zipfile.ZipFile(ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in files:
            z.write(STAGE / rel, rel.as_posix())

    with zipfile.ZipFile(ZIP) as z:
        infos = z.infolist()
    groups: dict[str, list] = {}
    for i in infos:
        parts = i.filename.split("/")
        key = "/".join(parts[:2]) + "/" if parts[0] in ("traces", "cache") and len(parts) > 1 else i.filename
        if parts[0] == "traces":
            key = "traces/"
        groups.setdefault(key, []).append(i)
    print(f"\ncode.zip contents ({len(infos)} files):")
    for key in sorted(groups):
        items = groups[key]
        size = sum(i.file_size for i in items)
        if key.endswith("/"):
            print(f"  {key:<40} {len(items):>5} files  {size / 1024:>9.1f} KB")
        else:
            print(f"  {key:<40} {'':>11}  {size / 1024:>9.1f} KB")
    if args.full:
        for i in infos:
            print(f"    {i.filename}")
    total = sum(i.file_size for i in infos)
    print(f"\nTotal: {len(infos)} files, {total / 1024 / 1024:.2f} MB uncompressed, "
          f"{ZIP.stat().st_size / 1024 / 1024:.2f} MB zipped -> {ZIP}")
    n_traces = sum(1 for i in infos if i.filename.startswith("traces/"))
    print(f"Scored traces: {n_traces} of {len(scored_case_ids())} scored cases")

    secrets = local_key_values()
    print(f"\nSecret scan: {len(files)} staged files checked for 'AIza...' keys, other key formats, "
          f"'API_KEY=<value>' lines and the {len(secrets)} key value(s) from the local .env: no matches.")
    for rel in files:
        if rel.name == ".env.example":
            for line in (STAGE / rel).read_text(encoding="utf-8").splitlines():
                if "API_KEY" in line:
                    print(f"  .env.example: {line}")
    print(f"Staging folder kept for inspection: {STAGE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
