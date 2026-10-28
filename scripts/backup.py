"""Zip data/ into backups/agent-backup-YYYYmmdd-HHMMSS.zip, skipping browser caches.
SQLite files are copied with SQLite's online backup API, so it's safe while the agent runs.

    python scripts/backup.py [--out D:\\Backups]

Your ENCRYPTION_KEY lives in .env, not in the backup: keep a copy of it somewhere safe,
otherwise stored logins in the backup can't be decrypted.
"""
import argparse
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

import _bootstrap  # noqa: F401

from app.config import ROOT, load_settings

SKIP_DIRS = {"Cache", "Code Cache", "GPUCache", "GrShaderCache", "ShaderCache", "Service Worker",
             "CacheStorage", "Crashpad", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache", "component_crx_cache"}
SKIP_SUFFIXES = {"-wal", "-shm", ".tmp"}


def backup(data_dir: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"agent-backup-{datetime.now():%Y%m%d-%H%M%S}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z, tempfile.TemporaryDirectory() as tmp:
        for path in data_dir.rglob("*"):
            rel = path.relative_to(data_dir)
            if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file():
                continue
            if any(path.name.endswith(s) for s in SKIP_SUFFIXES) or path.name in ("SingletonLock", "lockfile"):
                continue
            try:
                if path.suffix == ".db":
                    copy = Path(tmp) / f"{abs(hash(str(rel)))}.db"
                    src, dst = sqlite3.connect(path), sqlite3.connect(copy)
                    src.backup(dst)
                    src.close(), dst.close()
                    z.write(copy, f"data/{rel.as_posix()}")
                else:
                    z.write(path, f"data/{rel.as_posix()}")
            except (PermissionError, OSError) as e:
                print(f"skipped {rel}: {e}")
    return target


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "backups"))
    args = ap.parse_args()
    s = load_settings()
    path = backup(s.data_dir, Path(args.out))
    print(f"Backup written: {path} ({path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
