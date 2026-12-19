"""写入范围与恢复测试。 / Mutation scope and recovery tests."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from core.sidecar_export import export_directory_sidecars
from tools.report_db import ReportDB
from tools.sqlite_utils import backup_database, open_readonly


def run_cli(*args: str) -> dict:
    """执行真实 CLI 并严格解析输出。 / Run the CLI and parse its entire JSON output."""
    script = Path(__file__).resolve().parents[1] / "spb_rename_species.py"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), *args, "--json"],
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )
    data = json.loads(result.stdout)
    assert result.returncode == (0 if data["status"] == "ok" else 1)
    return data


def test_no_migration_on_preview(tmp_path: Path) -> None:
    """错误预演也不能迁移旧库。 / Even unsuccessful previews leave old schemas intact."""
    path = tmp_path / ".superpicky/report.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE photos(filename TEXT, has_bird INTEGER, rating INTEGER)"
        )
    before = path.read_bytes()
    assert run_cli("photo", str(tmp_path), "missing", "--wipe")["status"] == "error"
    assert (
        run_cli("species", str(tmp_path), "--old-cn", "甲", "--wipe")["status"]
        == "error"
    )
    assert before == path.read_bytes()


def test_snapshot_includes_wal(tmp_path: Path) -> None:
    """校验未合并的 WAL 和备份重名保护。 / Check WAL visibility and collision safety."""
    db_path = tmp_path / "中文 #%.db"
    target = tmp_path / "copy.db"
    with closing(sqlite3.connect(db_path)) as src:
        src.execute("PRAGMA journal_mode=WAL")
        src.execute("CREATE TABLE data(value TEXT)")
        src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        src.execute("INSERT INTO data VALUES ('新记录')")
        src.commit()
        backup_database(db_path, target)
        with pytest.raises(FileExistsError):
            backup_database(db_path, target)
        with open_readonly(target) as saved:
            assert saved.execute("SELECT value FROM data").fetchone()[0] == "新记录"
    with pytest.raises(sqlite3.Error):
        backup_database(tmp_path / "missing.db", tmp_path / "unused")
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("wipe", [True, False])
def test_bulk_scope(tmp_path: Path, wipe: bool) -> None:
    """覆盖主鸟、次鸟、历史无框及仅 JSON 命中。 / Check live, legacy and sidecar-only targets."""
    with ReportDB(str(tmp_path)) as db:
        for name in ("最后一框", "混群", "无框", "未命中"):
            db.insert_photo(
                {
                    "filename": name,
                    "has_bird": 1,
                    "rating": 2,
                    "bird_species_cn": "甲" if name in ("最后一框", "无框") else "乙",
                }
            )
        db.insert_detections_batch(
            [
                {
                    "filename": "最后一框",
                    "bird_index": 0,
                    "species_cn": "甲",
                    "is_selected": 1,
                }
            ]
        )
        db.insert_detections_batch(
            [
                {
                    "filename": "混群",
                    "bird_index": 0,
                    "species_cn": "乙",
                    "is_selected": 1,
                },
                {"filename": "混群", "bird_index": 1, "species_cn": "甲"},
                {"filename": "混群", "bird_index": 2, "species_cn": "甲", "deleted": 1},
            ]
        )
        export_directory_sidecars(db, str(tmp_path), log=lambda *_: None)
    meta = tmp_path / ".superpicky/meta"
    orphan = meta / "仅JSON.json"
    with open(orphan, "w", encoding="utf-8") as handle:
        json.dump({"main_species": ["甲"]}, handle, ensure_ascii=False)
    args = ["species", str(tmp_path), "--old-cn", "甲"]
    args.extend(["--wipe"] if wipe else ["--to-cn", "丙"])
    dry = run_cli(*args)
    assert dry["photos"] == 4 and dry["detections"] == 2
    with ReportDB(str(tmp_path), read_only=True) as db:
        assert db.get_photo("无框")["bird_species_cn"] == "甲"
    applied = run_cli(*args, "--apply")
    assert applied["photos"] == dry["photos"]
    if wipe:
        assert applied["to_no_bird"] == dry["to_no_bird"] == 1
    with ReportDB(str(tmp_path), read_only=True) as db:
        assert db.get_photo("无框")["rating"] == 2
        assert db.get_photo("无框")["bird_species_cn"] == (None if wipe else "丙")
        assert db.get_photo("混群")["bird_species_cn"] == "乙"
        assert db.get_photo("最后一框")["rating"] == (-1 if wipe else 2)
        assert db.get_photo("最后一框")["has_bird"] == int(not wipe)
        assert db.get_detections("混群")[2]["deleted"] == 1
        assert db.get_detections("混群")[0]["species_cn"] == "乙"
    assert (meta / "最后一框.json").exists() != wipe
    with open(orphan, "r", encoding="utf-8") as handle:
        assert json.load(handle)["main_species"] == ([] if wipe else ["丙"])
    assert run_cli(*args)["photos"] == 0


def test_atomic_detection_rollback(tmp_path: Path) -> None:
    """后续写框失败时回滚整组。 / Roll back both tables on a failed detection write."""
    with ReportDB(str(tmp_path)) as db:
        with pytest.raises(sqlite3.IntegrityError), db.atomic():
            db.insert_photo({"filename": "A", "has_bird": 1})
            db.insert_detections_batch([{"filename": "A", "bird_index": 0}])
            db.insert_detections_batch([{"filename": "A", "bird_index": None}])
        assert db.get_photo("A") is None and not db.get_detections("A")
        assert not db._conn.in_transaction


def test_concurrent_review(tmp_path: Path) -> None:
    """巡检和写入并发时不能读到半条记录。 / Concurrent audits must see committed rows."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from scripts_dev.spb_audit_video_species import query_covers
    from scripts_dev.spb_check_suspects import collect_rows

    root = str(tmp_path)
    path = tmp_path / ".superpicky/report.db"
    with ReportDB(root) as db:
        db.insert_photo(
            dict(filename="样本_vcover", bird_species_cn="麻雀", rating=2, has_bird=1)
        )
        sync = Barrier(5)

        def work(index: int) -> None:
            """同步启动后循环读写。 / Run repeated reads or writes after a shared start."""
            sync.wait(timeout=10)
            for k in range(40):
                if index == 0:
                    with db.atomic():
                        db.insert_photo(
                            dict(filename="样本_vcover", bird_species_cn="中间值")
                        )
                        db.insert_photo(
                            dict(
                                filename="样本_vcover",
                                rating=k % 4,
                                bird_species_cn="麻雀",
                            )
                        )
                else:
                    assert len(query_covers(path)) == 1
                    assert collect_rows(root)[0]["bird_species_cn"] == "麻雀"

        with ThreadPoolExecutor(5) as pool:
            list(pool.map(work, range(5)))
        assert query_covers(path)[0]["rating"] == 3
        assert not db._conn.in_transaction


def test_wipe_preserves_other_evidence(tmp_path: Path) -> None:
    """最后一框被删仍须保护其他主鸟。 / Preserve other labels even after the final box is deleted."""
    root = str(tmp_path)
    with ReportDB(root) as db:
        for name, label in (("人工主鸟", "甲"), ("其他标签", "乙")):
            db.insert_photo(
                dict(filename=name, bird_species_cn=label, has_bird=1, rating=3)
            )
            db.insert_detections_batch(
                [dict(filename=name, bird_index=1, species_cn="甲")]
            )
        export_directory_sidecars(db, root, log=lambda *_: None)
    path = tmp_path / ".superpicky/meta/人工主鸟.json"
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    data["main_species"] = ["甲", "乙"]
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    args = ("species", root, "--old-cn", "甲", "--wipe")
    assert run_cli(*args)["to_no_bird"] == run_cli(*args, "--apply")["to_no_bird"] == 0
    with ReportDB(root, read_only=True) as db:
        for name in ("人工主鸟", "其他标签"):
            assert db.get_photo(name)["rating"] == 3 and db.get_photo(name)["has_bird"]
            assert db.get_detections(name)[0]["deleted"]
    with open(path, "r", encoding="utf-8") as handle:
        assert json.load(handle)["main_species"] == ["乙"]


def test_preserve_unreadable_edits(tmp_path: Path) -> None:
    """严格导出和批改不能覆盖损坏的人工记录。 / Preserve invalid edit history for recovery."""
    root = str(tmp_path)
    path = tmp_path / ".superpicky/meta/A.json"
    path.parent.mkdir(parents=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{")
    with ReportDB(root) as db:
        db.insert_photo(dict(filename="A", has_bird=1, bird_species_cn="甲"))
        with pytest.raises(ValueError):
            export_directory_sidecars(db, root, strict=True)
        assert (
            run_cli("species", root, "--old-cn", "甲", "--wipe", "--apply")["status"]
            == "error"
        )
        assert db.get_photo("A")["bird_species_cn"] == "甲"
        assert path.read_bytes() == b"{"
