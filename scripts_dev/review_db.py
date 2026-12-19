"""复核脚本的只读 SQLite 连接。 / Read-only SQLite access for review tools."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote


@contextmanager
def open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """
    只读打开指定数据库，退出时关闭。打开失败抛出 sqlite3.Error，禁止回退建库。

    Yield a read-only connection for path and close it on exit. Propagate
    sqlite3.Error on failure without retrying in create or write mode.
    """
    # UNC 路径保留双斜杠，让 SQLite 的 URI 主机名为空。盘符前需补斜杠。
    # Keep both UNC slashes under an empty URI authority. Prefix drive letters.
    name = path.absolute().as_posix()
    if not name.startswith("/"):
        name = "/" + name
    uri = "file://" + quote(name, safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()
