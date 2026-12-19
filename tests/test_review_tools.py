"""临时库复核回归测试。 / Review-tool regressions using temporary libraries."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest

from scripts_dev import spb_audit_video_species as audit
from scripts_dev import spb_check_suspects as probe
from tools.sqlite_utils import open_readonly
from tools.report_db import ReportDB


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """返回带合成图和封面的临时库。 / Return a library with synthetic images and covers."""
    root = tmp_path / "层级" / "样本 #100%" / "子库"
    root.mkdir(parents=True)
    image = np.arange(120 * 160 * 3, dtype=np.uint8).reshape(120, 160, 3)
    cv2.imencode(".png", image)[1].tofile(root / "小鸟.png")
    with closing(ReportDB(str(root))) as db:
        for name, bird, species in [
            ("小鸟", 1, None),
            ("片段_vcover", 1, "普通䴓"),
            ("无鸟_vcover", 0, None),
            ("未定_vcover", 1, None),
            ("相似Xvcover", 1, "普通䴓"),
            ("后缀_vcover2", 1, "普通䴓"),
        ]:
            db.insert_photo(
                {
                    "filename": name,
                    "has_bird": bird,
                    "bird_species_cn": species,
                    "rating": 2,
                    "current_path": name + ".png",
                    "birdid_confidence": 88,
                }
            )
        base = {
            "filename": "小鸟",
            "bbox_x": 50,
            "bbox_y": 50,
            "bbox_w": 20,
            "bbox_h": 10,
        }
        db.insert_detections_batch(
            [
                dict(
                    base,
                    bird_index=0,
                    species_cn="已删除",
                    species_confidence=99,
                    deleted=1,
                ),
                dict(
                    base,
                    bird_index=1,
                    species_cn="次鸟",
                    species_confidence=50,
                    yolo_conf=0.9,
                    bbox_w=8,
                    is_selected=0,
                ),
                dict(
                    base,
                    bird_index=2,
                    species_cn="主鸟",
                    species_confidence=80,
                    yolo_conf=0.3,
                    is_selected=1,
                ),
            ]
        )
    return root


def test_readonly(library: Path) -> None:
    """只读连接不可建库或写库。 / Read-only access cannot create or update a database."""
    missing = library / "missing.db"
    with pytest.raises(sqlite3.OperationalError), open_readonly(missing):
        pass
    assert not missing.exists()
    with (
        open_readonly(library / ".superpicky/report.db") as conn,
        pytest.raises(sqlite3.OperationalError, match="readonly"),
    ):
        conn.execute("DELETE FROM photos")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_video_audit(
    library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """核对递归、过滤和后缀匹配。 / Check recursion, filtering and literal suffixes."""
    db = library / ".superpicky/report.db"
    before = db.read_bytes()
    monkeypatch.setattr(sys, "argv", ["audit", str(tmp_path), "--details"])
    assert audit.main() == 0
    out = capsys.readouterr().out
    assert "合计 3，其中有鸟 2" in out and "未定种×1" in out
    assert "片段_vcover" in out and "相似Xvcover" not in out
    monkeypatch.setattr(sys, "argv", ["audit", str(library), "䴓"])
    assert audit.main() == 0
    out = capsys.readouterr().out
    assert "合计 1，其中有鸟 1" in out and "普通䴓" in out
    assert not audit.query_covers(db, "%")
    assert db.read_bytes() == before


def test_incomplete_audit(
    library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """跳过快照并报告坏库。 / Skip snapshots and report broken databases."""
    for name in ("@Recently-Snapshot", "坏库"):
        path = tmp_path / name / ".superpicky"
        path.mkdir(parents=True)
        (path / "report.db").write_bytes(b"invalid sqlite file")
    monkeypatch.setattr(sys, "argv", ["audit", str(tmp_path)])
    assert audit.main() == 1
    result = capsys.readouterr()
    assert "坏库" in result.err and "已读取 1/2" in result.out
    monkeypatch.setattr(sys, "argv", ["audit", str(library / "missing")])
    assert audit.main() == 1


def test_targeted_crops(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核对主框、普通图、增强图及缺图退出码。 / Test selection, both crops and missing files."""
    out = tmp_path / "复核"
    before = (library / "小鸟.png").read_bytes()
    rows = {r["filename"]: r for r in probe.collect_rows(str(library))}
    assert rows["小鸟"]["bird_species_cn"] == "主鸟"
    args = ["probe", str(library), "--out", str(out), "--file", "小鸟"]
    monkeypatch.setattr(sys, "argv", args)
    assert probe.main() == 0
    monkeypatch.setattr(sys, "argv", [*args, "--enhance"])
    assert probe.main() == 0
    for suffix, size in [("review", (34, 44)), ("enh", (104, 144))]:
        path = next(out.rglob(f"小鸟_{suffix}.jpg"))
        image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert image.shape[:2] == size
    assert (library / "小鸟.png").read_bytes() == before
    monkeypatch.setattr(sys, "argv", [*args, "--file", "不存在"])
    assert probe.main() == 1
    monkeypatch.setattr(sys, "argv", [*args, "--enhance", "--no-crops"])
    with pytest.raises(SystemExit, match="2"):
        probe.main()


def test_enhanced_report(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动探针报告应引用实际增强图。 / The automatic report must link to the enhanced crop."""
    reference = tmp_path / "reference.db"
    with closing(sqlite3.connect(reference)) as conn:
        conn.execute(
            "CREATE TABLE BirdCountInfo(chinese_simplified TEXT, model_class_id INTEGER)"
        )
    monkeypatch.setattr(probe, "_REF_DB", reference)
    out = tmp_path / "自动"
    monkeypatch.setattr(
        sys, "argv", ["probe", str(library), "--out", str(out), "--enhance"]
    )
    assert probe.main() == 0
    with open(next(out.rglob("report.md")), "r", encoding="utf-8") as report:
        assert str(next(out.rglob("小鸟_enh.jpg"))) in report.read()


def test_raw_development(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """增强模式须直接解码 RAW。 / Enhanced review must develop RAW at full size."""
    reader = MagicMock()
    raw = reader.return_value.__enter__.return_value
    raw.postprocess.return_value = np.array([[[1, 2, 3]]], dtype=np.uint8)
    monkeypatch.setattr("rawpy.imread", reader)
    image = probe._load_bgr(str(tmp_path / "样本.CR3"), enhance=True)
    raw.postprocess.assert_called_once_with(use_camera_wb=True, half_size=False)
    assert image.tolist() == [[[3, 2, 1]]]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("width", "expected"), [(299, 1196), (300, 600), (800, 1400)])
def test_enhancement_bounds(width: int, expected: int) -> None:
    """检查放大分界与尺寸上限。 / Check scaling thresholds and the size limit."""
    crop = np.zeros((12, width, 3), dtype=np.uint8)
    assert probe.enhance_crop(crop).shape[1] == expected


def test_scope_and_crops(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主鸟和次鸟独立可复核，稀有与分布规则允许交集。 / Review each box and both rules."""
    with ReportDB(str(library)) as db, db._conn:
        db._conn.execute("UPDATE bird_detections SET deleted=NULL WHERE bird_index=1")
    monkeypatch.setattr(probe, "load_class_ids", lambda names: {"次鸟": [3]})
    monkeypatch.setattr(probe, "geo_presence_country", lambda ids, country: False)
    both = probe.find_suspects(str(library), 2, None)
    target = next(r for r in both if r["bird_species_cn"] == "次鸟")
    assert target["bird_index"] == 1 and target["birdid_confidence"] == 50
    assert target["_rules"] == ["geo", "rare"]
    rare = probe.find_suspects(str(library), 2, None, rules={"rare"})
    assert any(r["bird_species_cn"] == "次鸟" for r in rare)
    assert not any(r["bird_species_cn"] == "已删除" for r in rare)
    crops = probe.generate_crops(
        [target], str(library), str(tmp_path / "out"), sys.executable
    )
    assert len(crops) == 1
    image = cv2.imdecode(np.fromfile(crops[0], np.uint8), cv2.IMREAD_COLOR)
    assert image.shape[:2] == (22, 20)
    assert not probe.generate_crops(
        [{"file": "小鸟", "bird_index": 0}],
        str(library),
        str(tmp_path / "missing"),
        sys.executable,
    )


def test_legacy_coordinates(tmp_path: Path) -> None:
    """验证 1024 候选确实覆盖主体。 / Assert the legacy crop contains the subject."""
    image = np.zeros((1366, 2048, 3), np.uint8)
    image[600:720, 1000:1120] = 255
    paths = probe._review_views(image, (500, 300, 60, 60), tmp_path / "图.jpg", True)
    assert len(paths) == 3
    assert cv2.imdecode(np.fromfile(paths[0], np.uint8), 1).max() < 50
    assert cv2.imdecode(np.fromfile(paths[1], np.uint8), 1).max() > 200
    assert Path(paths[2]).is_file()


def test_multi_primary_names(library: Path) -> None:
    """不同主鸟不互相冲突，缺学名仍查中英差异。 / Audit multiple mains and absent Latin names."""
    from scripts_dev.spb_scan_key_splits import audit as check

    maps = (
        {"主鸟": "a", "次鸟": "b"},
        {"A": "a", "B": "b"},
        {"a": "主鸟", "b": "次鸟"},
    )
    with ReportDB(str(library)) as db:
        db.update_photo("小鸟", {"bird_species_cn": "主鸟", "bird_species_en": "A"})
        db.update_detection_selection("小鸟", [1, 2])
        db.update_detection_species("小鸟", 1, "次鸟", "B", "b")
        db.update_detection_species("小鸟", 2, "主鸟", "A", "a")
        result = check(library, *maps)
        assert result.consistent == 1 and not result.conflicts and result.unknown
        db.update_detection_species("小鸟", 1, "次鸟", "A", None)
        assert len(check(library, *maps).conflicts) == 1
        db.soft_delete_detections("小鸟", [1])
        assert not check(library, *maps).conflicts


def test_video_birds(library: Path) -> None:
    """仅命中次鸟时也能列出。 / Include secondary species in cover searches."""
    with ReportDB(str(library)) as db:
        db.insert_detections_batch(
            [
                {
                    "filename": "片段_vcover",
                    "bird_index": 0,
                    "species_cn": "普通䴓",
                    "is_selected": 1,
                },
                {"filename": "片段_vcover", "bird_index": 1, "species_cn": "次鸟"},
                {
                    "filename": "片段_vcover",
                    "bird_index": 2,
                    "species_cn": "次鸟",
                    "deleted": 1,
                },
            ]
        )
    db_path = library / ".superpicky/report.db"
    assert [r["bird_index"] for r in audit.cover_birds(db_path, "次鸟")] == [1]
    (library / "新增.mov").touch()
    issues = audit.audit_inventory(db_path)
    assert any("新增_vcover" in issue for issue in issues)
    assert not any("片段_vcover" in issue for issue in issues)


def test_unnamed_main(tmp_path: Path) -> None:
    """多主框不能共用一个种名。 / Do not copy one photo label to several mains."""
    with ReportDB(str(tmp_path)) as db:
        db.insert_photo(
            dict(
                filename="混群", has_bird=1, bird_species_cn="甲", birdid_confidence=95
            )
        )
        db.insert_detections_batch(
            [dict(filename="混群", bird_index=i, is_selected=1) for i in (1, 2)]
        )
        rows = probe.find_suspects(str(tmp_path), 1, None, rules={"unknown"})
        assert {row["bird_index"] for row in rows} == {1, 2}
        assert all(row["birdid_confidence"] is None for row in rows)
        db.soft_delete_detections("混群", [2])
        assert probe.collect_rows(str(tmp_path))[0]["bird_species_cn"] == "甲"


def test_report_counts(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """统计规则交集和无法定位的照片。 / Count overlapping rules and unlocated photos."""
    out = tmp_path / "统计"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "probe",
            str(library),
            "--out",
            str(out),
            "--rules",
            "rare,low,unknown",
            "--no-crops",
        ],
    )
    assert probe.main() == 0
    with open(next(out.rglob("report.md")), "r", encoding="utf-8") as report:
        text = report.read()
    assert "命中 3 条，少见种 2，低置信 1，未定种 1" in text
    assert "未定_vcover 无框" in text and text.count("小鸟 #1") == 1


def test_multi_does_not_guess_unidentified_box(tmp_path: Path) -> None:
    """同照的另一只鸟不能替未定种框定名。 / Keep the unnamed bird separate."""
    with ReportDB(str(tmp_path)) as db:
        db.insert_photo(
            dict(
                filename="混群", has_bird=1, bird_species_cn="甲", birdid_confidence=99
            )
        )
        db.insert_detections_batch(
            [
                dict(filename="混群", bird_index=0, is_selected=1),
                dict(
                    filename="混群",
                    bird_index=1,
                    species_cn="甲",
                    species_confidence=99,
                ),
                dict(filename="混群", bird_index=2, deleted=1),
            ]
        )
        rows = probe.find_suspects(str(tmp_path), 2, None, rules={"multi", "unknown"})
        hits = {r["bird_index"]: r for r in rows}
        assert set(hits) == {0, 1}
        assert hits[0]["_rules"] == ["multi", "unknown"]
        assert (
            hits[0]["birdid_confidence"] is None and hits[0]["bird_species_cn"] is None
        )
        assert hits[1]["_rules"] == ["multi"]
        db.soft_delete_detections("混群", [1])
        db.update_detection_species("混群", 0, None, None, clear_prediction=True)
        assert not probe.find_suspects(str(tmp_path), 2, None, rules={"multi"})
        assert len(probe.find_suspects(str(tmp_path), 2, None, rules={"unknown"})) == 1


def test_neighbor_sheet_keeps_numbered_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一照片多框共享拼图，前后各两张保留缺号。 / Share a five-frame sheet with gaps."""
    lib = tmp_path / "样本"
    lib.mkdir()
    out = tmp_path / "输出"
    with ReportDB(str(lib)) as db:
        for n, level in [(1, 35), (2, 75), (3, 125), (5, 215), (6, 245)]:
            stem = f"连拍_{n:04d}"
            path = lib / (stem + ".png")
            cv2.imencode(".png", np.full((120, 160, 3), level, np.uint8))[1].tofile(
                path
            )
            db.insert_photo(
                dict(
                    filename=stem,
                    current_path=path.name,
                    has_bird=int(n == 3),
                    rating=2,
                )
            )
        db.insert_detections_batch(
            [
                dict(
                    filename="连拍_0003",
                    bird_index=i,
                    bbox_x=15 + i * 60,
                    bbox_y=30,
                    bbox_w=25,
                    bbox_h=20,
                )
                for i in (0, 1)
            ]
        )
    before = {p: p.read_bytes() for p in lib.rglob("*") if p.is_file()}
    args = ["probe", str(lib), "--rules", "multi", "--neighbors", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", args)
    assert probe.main() == 0
    sheets = list(out.rglob("neighbors/*.jpg"))
    assert len(sheets) == 1
    frame = cv2.imdecode(np.fromfile(sheets[0], np.uint8), 1)
    assert frame.shape[1] == 2400
    assert [int(frame[175, i * 480 + 240, 0]) for i in range(5)] == [
        35,
        75,
        125,
        25,
        215,
    ]
    with open(next(out.rglob("report.md")), "r", encoding="utf-8") as f:
        report = f.read()
    assert report.count(str(sheets[0])) == 2 and "缺 +1" in report
    assert all(p.read_bytes() == v for p, v in before.items())
    monkeypatch.setattr(sys, "argv", [*args, "--no-crops"])
    with pytest.raises(SystemExit, match="2"):
        probe.main()
