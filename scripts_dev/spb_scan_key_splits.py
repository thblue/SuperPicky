"""多鸟命名一致性只读巡检。 / Read-only multi-bird name audit."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tools.sqlite_utils import open_readonly

REF_DB = REPO / "birdid/data/bird_reference.sqlite"


@dataclass
class Audit:
    """按照片统计互斥结果。 / Count disjoint outcomes by photo."""

    consistent: int = 0
    unknown: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def load_reference_maps(
    ref_db: Path,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """返回无歧义的中英名映射和学名表。 / Return unambiguous name maps and all scientific names."""
    chinese = defaultdict(set)
    english = defaultdict(set)
    latin = {}
    with open_readonly(ref_db) as conn:
        for cn, en, sci in conn.execute(
            "SELECT chinese_simplified, english_name, scientific_name FROM BirdCountInfo"
        ):
            if not sci or not sci.strip():
                continue
            sci = sci.strip()
            latin[sci] = cn or ""
            if cn:
                chinese[cn.strip()].add(sci)
            if en:
                english[en.strip()].add(sci)
    return (
        {k: next(iter(v)) for k, v in chinese.items() if len(v) == 1},
        {k: next(iter(v)) for k, v in english.items() if len(v) == 1},
        latin,
    )


def audit(
    directory: Path,
    cn2sci: dict[str, str],
    en2sci: dict[str, str],
    sci2cn: dict[str, str],
) -> Audit:
    """
    逐框检查三名。照片种名只需与至少一个选中框相符；未知或缺字段单列。
    Validate each live bird independently. The photo must match one selected
    bird, not every selected species. Report incomplete evidence separately.
    """
    result = Audit()
    with open_readonly(directory / ".superpicky/report.db") as conn:
        rows = conn.execute(
            "SELECT p.filename,p.bird_species_cn,p.bird_species_en,d.bird_index,"
            "d.is_selected,d.species_cn,d.species_en,d.scientific_name FROM photos p "
            "LEFT JOIN bird_detections d ON d.filename=p.filename AND COALESCE(d.deleted,0)=0 "
            "WHERE p.has_bird=1 ORDER BY p.filename,d.bird_index"
        )
        for filename, group in groupby(rows, key=lambda r: r[0]):
            records = list(group)
            cn, en = records[0][1:3]
            photo = {cn2sci.get((cn or "").strip()), en2sci.get((en or "").strip())}
            missing = None in photo
            photo.discard(None)
            selected = set()
            uncertain_main = False
            issues = ["照片中英文不一致"] if len(photo) > 1 else []
            for row in records:
                idx, main, dcn, den, sci = row[3:]
                sci = (sci or "").strip()
                names = {
                    cn2sci.get((dcn or "").strip()),
                    en2sci.get((den or "").strip()),
                    sci if sci in sci2cn else None,
                }
                missing |= None in names
                names.discard(None)
                if len(names) > 1:
                    issues.append(f"#{idx} {dcn}/{den}/{sci}")
                if main:
                    selected.update(names)
                    uncertain_main |= not names
            if photo and selected and not uncertain_main and photo.isdisjoint(selected):
                issues.append(f"照片与主框不符 {sorted(selected)}")
            if issues:
                result.conflicts.append(f"{filename} {cn}/{en} " + "，".join(issues))
            elif missing or not selected:
                result.unknown.append(filename)
            else:
                result.consistent += 1
    return result


def main() -> int:
    """返回 0 全通过、1 有冲突、2 输入错误、3 有未核验项。 / Exit 0 clean, 1 conflicts, 2 error, 3 incomplete."""
    parser = argparse.ArgumentParser(description="逐框检查中英文名和学名，按照片汇总")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        result = audit(args.directory, *load_reference_maps(REF_DB))
    except (OSError, sqlite3.Error) as error:
        print(f"巡检失败 {error}", file=sys.stderr)
        return 2
    print(
        f"一致 {result.consistent}，冲突 {len(result.conflicts)}，无法核验 {len(result.unknown)}"
    )
    for conflict in result.conflicts:
        print(f"冲突 {conflict}")
    for name in result.unknown:
        print(f"无法核验 {name}")
    return 1 if result.conflicts else 3 if result.unknown else 0


if __name__ == "__main__":
    sys.exit(main())
