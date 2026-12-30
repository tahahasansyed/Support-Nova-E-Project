"""Convenience launcher so SupportNova starts directly with `python app.py`."""

from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.app import app  # noqa: E402, F401


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("src.app:app", host=host, port=port, reload=True, app_dir=str(BASE_DIR), reload_dirs=[str(BASE_DIR)])
