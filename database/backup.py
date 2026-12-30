"""Safe SQLite Online Backup utility (handles WAL mode cleanly without corruption)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "database" / "supportnova.db"
BACKUP_DIR = BASE_DIR / "database" / "backups"


def create_sqlite_backup(label: str = "manual") -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_label = "".join(ch for ch in label if ch.isalnum() or ch in ("-", "_"))[:24] or "manual"
    dest = BACKUP_DIR / f"supportnova_{safe_label}_{ts}.db"

    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


if __name__ == "__main__":
    p = create_sqlite_backup("cli")
    print(f"Backup saved: {p} ({p.stat().st_size} bytes)")
