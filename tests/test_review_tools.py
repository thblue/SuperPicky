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
from scripts_dev.review_db import open_readonly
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
