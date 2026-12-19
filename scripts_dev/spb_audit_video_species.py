#!/usr/bin/env python3
"""
按目录汇总视频封面鸟种，可按中文名筛选。只查询用户指定目录下的 report.db。
Summarize video-cover species by library, optionally filtering by Chinese name.
Only read report databases under the supplied root.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from constants import VIDEO_COVER_SUFFIX
from core.recursive_scanner import media_keys
from tools.sqlite_utils import open_readonly


def find_report_dbs(root: Path, errors: list[OSError]) -> list[Path]:
    """
    递归返回根目录及子库的数据库路径，遍历失败追加至 errors，跳过缓存与快照。

    Return databases at or below root, appending traversal errors to errors.
    Skip caches and snapshots without assuming a particular folder layout.
    """
    found = []
    for directory, dirs, files in os.walk(root, onerror=errors.append):
        path = Path(directory)
        if path.name == ".superpicky":
            dirs.clear()
            if "report.db" in files:
                found.append(path / "report.db")
            continue
        dirs[:] = [
            d
            for d in dirs
            if d
            not in {
                "@Recycle",
                "@Recently-Snapshot",
                "timeMachine",
                ".git",
                ".snapshot",
            }
        ]
    return sorted(found)


def query_covers(db_path: Path, species_filter: str | None = None) -> list[sqlite3.Row]:
    """
    返回库中后缀准确匹配且中文名包含给定文本的封面行。读取失败抛出 sqlite3.Error。

    Return cover rows matching the exact suffix and optional literal Chinese
    name substring in db_path. Propagate sqlite3.Error on read failure.
    """
    with open_readonly(db_path) as conn:
        # GLOB 只将星号作为此处的通配符，下划线按字面匹配。
        # GLOB treats the underscore in the reserved suffix literally.
        return conn.execute(
            "SELECT filename, has_bird, rating, bird_species_cn, "
            "bird_species_en, birdid_confidence, current_path "
            "FROM photos WHERE filename GLOB ? "
            "AND instr(coalesce(bird_species_cn, ''), ?) > 0 ORDER BY filename",
            ("*" + VIDEO_COVER_SUFFIX, species_filter or ""),
        ).fetchall()


def audit_inventory(db_path: Path) -> list[str]:
    """
    核对顶层视频和封面键，提示高星有鸟但完全缺框的封面。只报告，不覆盖人工编辑。
    Compare top-level video keys with stored covers. Flag rated bird covers
    lacking all detections without overwriting existing manual edits.
    """
    _, expected = media_keys(str(db_path.parent.parent))
    with open_readonly(db_path) as conn:
        stored = {
            row[0]
            for row in conn.execute(
                "SELECT filename FROM photos WHERE filename GLOB ?",
                ("*" + VIDEO_COVER_SUFFIX,),
            )
        }
        missing = [
            row[0]
            for row in conn.execute(
                "SELECT p.filename FROM photos p WHERE p.filename GLOB ? AND p.has_bird=1 "
                "AND p.rating>=2 AND NOT EXISTS (SELECT 1 FROM bird_detections d "
                "WHERE d.filename=p.filename) ORDER BY p.filename",
                ("*" + VIDEO_COVER_SUFFIX,),
            )
        ]
    return [f"缺封面记录 {name}" for name in sorted(expected - stored)] + [
        f"有鸟封面无检测记录，需人工核对 {name}" for name in missing
    ]


def cover_birds(db_path: Path, species: str | None) -> list[sqlite3.Row]:
    """按鸟序号列出封面有效框。 / List each live bird on a cover by its index."""
    with open_readonly(db_path) as conn:
        return conn.execute(
            "SELECT p.filename, d.bird_index, d.is_selected, d.species_cn, "
            "d.species_en, d.species_confidence FROM photos p JOIN bird_detections d USING(filename) "
            "WHERE p.filename GLOB ? AND p.has_bird=1 AND COALESCE(d.deleted,0)=0 "
            "AND instr(coalesce(d.species_cn,''),?)>0 ORDER BY p.filename,d.bird_index",
            ("*" + VIDEO_COVER_SUFFIX, species or ""),
        ).fetchall()


def main() -> int:
    """
    输出各库和总计。成功返回 0，无库或部分读取失败返回 1，参数有误退出 2。

    Print per-library and overall totals. Return 0 on success or 1 for
    missing or incomplete results. Invalid arguments exit with status 2.
    """
    parser = argparse.ArgumentParser(description="只读巡检视频封面的鸟种分布")
    parser.add_argument("root", type=Path, help="照片库或包含多个库的根目录")
    parser.add_argument("species", nargs="?", help="按中文种名包含匹配，同时显示明细")
    parser.add_argument("--details", action="store_true", help="列出有鸟封面明细")
    parser.add_argument(
        "--birds", action="store_true", help="逐框列出主鸟和次鸟，筛选作用于各框"
    )
    parser.add_argument(
        "--check-files", action="store_true", help="按视频键核对封面入库及缺框情况"
    )
    args = parser.parse_args()
    errors: list[OSError] = []
    dbs = find_report_dbs(args.root, errors)
    for error in errors:
        print(f"[SKIP] {error}", file=sys.stderr)
    if not dbs:
        print("未找到 .superpicky/report.db", file=sys.stderr)
        return 1

    total = total_bird = failed = flagged = 0
    for db in dbs:
        try:
            if args.check_files:
                for issue in audit_inventory(db):
                    print(f"[CHECK] {db.parent.parent} {issue}", file=sys.stderr)
                    flagged += 1
            if args.birds:
                per_bird = cover_birds(db, args.species)
                for bird in per_bird:
                    role = "主鸟" if bird["is_selected"] else "次鸟"
                    name = bird["species_cn"] or bird["species_en"] or "未定种"
                    print(
                        f"{db.parent.parent} {bird['filename']} #{bird['bird_index']} "
                        f"{role} {name} conf={bird['species_confidence']}"
                    )
                total += len({b["filename"] for b in per_bird})
                total_bird += len(per_bird)
                continue
            rows = query_covers(db, args.species)
        except (sqlite3.Error, OSError) as error:
            print(f"[SKIP] {db}: {error}", file=sys.stderr)
            failed += 1
            continue
        if not rows:
            continue
        birds = [r for r in rows if r["has_bird"]]
        total += len(rows)
        total_bird += len(birds)
        counts = Counter(
            r["bird_species_cn"] or r["bird_species_en"] or "未定种" for r in birds
        )
        print(f"== {db.parent.parent}（封面 {len(rows)}，有鸟 {len(birds)}）")
        if counts:
            print("   " + "、".join(f"{name}×{n}" for name, n in counts.most_common()))
        if args.details or args.species:
            for row in birds:
                print(
                    f"   - {row['filename']}  {row['bird_species_cn'] or ''}/"
                    f"{row['bird_species_en'] or ''}  conf={row['birdid_confidence']}  "
                    f"rating={row['rating']}  {row['current_path'] or ''}"
                )

    if args.birds:
        print(
            f"已读取 {len(dbs) - failed}/{len(dbs)} 个库，有匹配框的封面 {total}，匹配框 {total_bird}"
        )
        return int(bool(errors or failed or flagged))
    print(
        f"已读取 {len(dbs) - failed}/{len(dbs)} 个库，视频封面行合计 {total}，其中有鸟 {total_bird}"
    )
    return int(bool(errors or failed or flagged))


if __name__ == "__main__":
    sys.exit(main())
