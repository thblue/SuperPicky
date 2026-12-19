"""SQLite 只读连接和一致性备份。 / Read-only SQLite access and consistent snapshots."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote


def connect_readonly(path: Path) -> sqlite3.Connection:
    """
    返回指定路径的只读连接，由调用者关闭。打开失败抛出 sqlite3.Error。
    Return a read-only connection for path. The caller must close it.
    Opening errors propagate as sqlite3.Error without a writable fallback.
    """
    # UNC 路径保留双斜杠，让 SQLite 的 URI 主机名为空。盘符前需补斜杠。
    # Keep both UNC slashes under an empty URI authority. Prefix drive letters.
    name = path.absolute().as_posix()
    if not name.startswith("/"):
        name = "/" + name
    uri = "file://" + quote(name, safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """只读访问并自动关闭。 / Yield a read-only connection for path and close on exit."""
    with closing(connect_readonly(path)) as conn:
        yield conn


def backup_database(source: str | Path, destination: str | Path) -> None:
    """
    备份包含已提交 WAL 的数据库，校验后返回。目标已存在、源库不可读或校验失败时中止。
    Back up source including committed WAL data, then check integrity.
    Raise OSError or sqlite3.Error on failure without overwriting a prior backup.
    """
    target = Path(destination)
    with open_readonly(Path(source)) as src:
        # 独占创建，防止同秒重跑覆盖上次备份。
        # Reserve the name exclusively so same-second retries cannot clobber a backup.
        target.touch(exist_ok=False)
        try:
            with closing(sqlite3.connect(target)) as dst:
                deadline = time.monotonic() + 30

                def check_busy(status: int, remaining: int, total: int) -> None:
                    """限制锁等待时间。 / Bound lock retries during backup."""
                    if (
                        status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        and time.monotonic() > deadline
                    ):
                        raise sqlite3.OperationalError(
                            "数据库忙，备份中止 / Backup database busy"
                        )

                src.backup(dst, pages=256, progress=check_busy, sleep=0.1)
                if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("备份校验失败 / Backup check failed")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
