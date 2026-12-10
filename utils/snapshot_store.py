"""
快照存储：每账号一份 latest + 带时间戳的历史 + 全局事件流水
==========================================================
目录结构（全部在 data/inventory/ 下）：

    snapshots/<account>/latest.json          最近一次盘点结果
    snapshots/<account>/<YYYYmmdd_HHMMSS>.json  历史快照（保留全部，便于回溯政策调整时间线）
    events.jsonl                             所有变动事件（一行一条，只追加）
    state/<account>.json                     该账号登录态（复用免重登）
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import monitor_config as mcfg


_SAFE_RE = re.compile(r"[^A-Za-z0-9@._\-]+")


def account_key(email: str) -> str:
    """邮箱 → 目录/文件名安全键。"""
    raw = (email or "unknown").strip().lower()
    safe = _SAFE_RE.sub("_", raw)
    return safe.strip("._") or "unknown"


def account_dir(email: str) -> Path:
    d = mcfg.SNAPSHOT_DIR / account_key(email)
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path(email: str) -> Path:
    mcfg.STATE_DIR.mkdir(parents=True, exist_ok=True)
    return mcfg.STATE_DIR / f"{account_key(email)}.json"


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_state(email: str, state: dict) -> None:
    """Replace browser storage state without exposing partial writes."""
    path = state_path(email)
    tmp = path.with_suffix(".pending")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_snapshot(email: str, snapshot: dict) -> Path:
    """写入历史快照 + 覆盖 latest。"""
    d = account_dir(email)
    ts = snapshot.get("captured_at_compact") or time.strftime("%Y%m%d_%H%M%S")
    hist = d / f"{ts}.json"
    _write_json_atomic(hist, snapshot)
    _write_json_atomic(d / "latest.json", snapshot)
    return hist


def load_latest(email: str) -> dict | None:
    return _read_json(account_dir(email) / "latest.json")


def load_latest_by_dir(directory: Path) -> dict | None:
    """已知账号目录时直接读 latest（--report 用，避免邮箱反解）。"""
    return _read_json(Path(directory) / "latest.json")


def list_snapshots(email: str, limit: int = 20) -> list[Path]:
    d = account_dir(email)
    files = sorted((p for p in d.glob("*.json") if p.name != "latest.json"), reverse=True)
    return files[:limit]


def append_event(event: dict) -> None:
    """把变动事件追加到全局流水。"""
    mcfg.EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False)
    with open(mcfg.EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def read_recent_events(limit: int = 50) -> list[dict]:
    path = mcfg.EVENTS_FILE
    if not path.is_file():
        return []
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        return []
    return out[-limit:]
