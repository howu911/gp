"""数据库自动备份:用 SQLite 在线备份接口生成一致的快照,放在数据库同目录的 backups/ 下。

- 服务每次启动备份一次(距上一份不足 10 分钟则跳过,避免频繁重启堆积),之后每天定时备份。
- 只保留最近 KEEP 份,更早的自动清理。
- 恢复:停掉服务,把某份备份复制回 data/app.db 即可。
"""
from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from . import db

log = logging.getLogger("gp.backup")

KEEP = 30
PREFIX = "app-"
SUFFIX = ".db"


def backup_dir() -> Path:
    return db.db_path().parent / "backups"


def _sorted(d: Path, newest_first: bool = False) -> list[Path]:
    """按修改时间排序(同一秒内的备份文件名顺序不可靠,所以不按文件名排)。"""
    files = sorted(d.glob(f"{PREFIX}*{SUFFIX}"), key=lambda p: (p.stat().st_mtime, p.name))
    return files[::-1] if newest_first else files


def list_backups() -> list[dict]:
    d = backup_dir()
    if not d.exists():
        return []
    items = []
    for p in _sorted(d, newest_first=True):
        st = p.stat()
        items.append({"name": p.name, "size": st.st_size,
                      "time": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return items


def make_backup(min_interval: float = 0, keep: int = KEEP) -> Path | None:
    """生成一份备份并清理旧备份。min_interval>0 时,最近一份还很新就跳过(返回 None)。"""
    src_path = db.db_path()
    if not src_path.exists():
        return None
    d = backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    existing = _sorted(d)
    if min_interval > 0 and existing and time.time() - existing[-1].stat().st_mtime < min_interval:
        return None
    dest = d / f"{PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S')}{SUFFIX}"
    n = 1
    while dest.exists():  # 同一秒内多次备份
        dest = d / f"{PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S')}-{n}{SUFFIX}"
        n += 1
    src = sqlite3.connect(src_path)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)  # 在线一致性快照,服务运行中也安全
        finally:
            out.close()
    finally:
        src.close()
    prune(keep)
    log.info("已备份数据库 -> %s", dest)
    return dest


def prune(keep: int = KEEP) -> None:
    files = _sorted(backup_dir())
    for p in files[:-keep] if keep > 0 else files:
        try:
            p.unlink()
        except OSError:
            log.warning("清理旧备份失败: %s", p)
