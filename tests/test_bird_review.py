"""委托写入与增量保护回归 / Regression tests for delegated review and ingestion."""

import hashlib
import json
from pathlib import Path

import pytest

from core import sidecar_export
from core.bird_review import review
from core.recursive_scanner import check_incremental_sidecars
from tools.report_db import ReportDB


@pytest.fixture
def library(tmp_path):
    """两张临时混群照。 / Two synthetic mixed-species photos."""
    with ReportDB(str(tmp_path)) as db:
        for name in ("甲.1", "乙"):
            db.insert_photo(
                dict(
                    filename=name,
                    current_path=name + ".jpg",
                    has_bird=1,
                    rating=3,
                    bird_species_cn="白鹭",
                )
            )
            db.insert_detections_batch(
                [
                    dict(
                        filename=name,
                        bird_index=i,
                        is_selected=int(i < 2),
                        species_cn=cn,
                        species_confidence=80,
                        bbox_x=i * 100,
                        bbox_y=0,
                        bbox_w=20,
                        bbox_h=30,
                    )
                    for i, cn in enumerate(("白鹭", "苍鹭", "白鹭"))
                ]
            )
        sidecar_export.export_directory_sidecars(db, str(tmp_path), strict=True)
        yield db


def target(root: Path, name: str, idx: int) -> dict:
    """按原文生成版本。 / Compute a target from the current sidecar."""
    raw = Path(sidecar_export._sidecar_path(str(root), name)).read_text(
        encoding="utf-8"
    )
    return dict(
        filename=name, bird_index=idx, version=hashlib.sha256(raw.encode()).hexdigest()
    )


def test_review_scoped(tmp_path, library):
    """改种、未定种与误检保留其他框。 / Scope edits to the requested box."""
    request = dict(
        action="rename", to=dict(cn="普通䴓"), targets=[target(tmp_path, "甲.1", 0)]
    )
    db = library
    root = str(tmp_path)
    assert review(db, root, request, apply=False)["dry_run"]
    assert db.get_photo("甲.1")["bird_species_cn"] == "白鹭"
    review(db, root, request, apply=True)
    rows = db.get_detections("甲.1")
    assert rows[0]["species_cn"] == "普通䴓" and rows[0]["species_confidence"] is None
    assert rows[2]["species_cn"] == "白鹭"
    with pytest.raises(ValueError):
        review(db, root, request, apply=True)
    for idx, action in enumerate(("unknown", "delete")):
        review(
            db,
            root,
            dict(action=action, targets=[target(tmp_path, "甲.1", idx)]),
            apply=True,
        )
    photo = db.get_photo("甲.1")
    assert photo["rating"] == 3 and photo["has_bird"] and not photo["bird_species_cn"]
    assert not db.get_detections("甲.1")[0]["deleted"]
    assert db.get_detections("甲.1")[1]["deleted"]
    assert sidecar_export.export_directory_sidecars(db, root, strict=True) == 0
    data = json.loads(
        (tmp_path / ".superpicky/meta/甲.1.json").read_text(encoding="utf-8")
    )
    assert data["detections"][0]["species"] is None
    assert data["detections"][1]["deleted"]
    assert not data["main_species"]


def test_conflict_or_write_failure(tmp_path, library, monkeypatch):
    """第二张失败时整库回滚，包括已替换的第一张 JSON。
    Restore the earlier file and roll back DB state if the second write fails.
    """
    db = library
    before = [target(tmp_path, name, 0) for name in ("甲.1", "乙")]
    request = dict(action="delete", targets=before)
    with pytest.raises(ValueError):
        review(db, str(tmp_path), dict(request, targets=before + before), apply=True)
    with pytest.raises(ValueError):
        review(
            db,
            str(tmp_path),
            dict(request, targets=[dict(before[0], filename="../x")]),
            apply=True,
        )
    db.update_photo("乙", {"rating": 4})
    with pytest.raises(ValueError, match="Stale"):
        review(db, str(tmp_path), request, apply=True)
    db.update_photo("乙", {"rating": 3})
    original = sidecar_export._atomic_write_json

    def fail_second(path, payload):
        if path.endswith("乙.json"):
            raise OSError("full")
        original(path, payload)

    monkeypatch.setattr(sidecar_export, "_atomic_write_json", fail_second)
    with pytest.raises(OSError, match="full"):
        review(db, str(tmp_path), request, apply=True)
    assert before == [target(tmp_path, name, 0) for name in ("甲.1", "乙")]
    assert all(not db.get_detections(t["filename"])[0]["deleted"] for t in before)


def test_missing_export_blocks_ingest(tmp_path, library):
    """已知照片缺 JSON 时不重建人工数据。 / Never recreate missing edits blindly."""
    check_incremental_sidecars(str(tmp_path), {"甲.1", "乙"})
    (tmp_path / ".superpicky/meta/乙.json").unlink()
    with pytest.raises(ValueError, match="Missing sidecars"):
        check_incremental_sidecars(str(tmp_path), {"乙"})
    check_incremental_sidecars(str(tmp_path), {"甲.1", "新照片"})


def test_windows_busy_reader(tmp_path, monkeypatch):
    """模拟短时占用和持续占用。 / Simulate transient and persistent sharing conflicts."""
    path = tmp_path / "a.json"
    replace = sidecar_export.os.replace
    attempts = []
    busy = PermissionError("busy")
    busy.winerror = 5

    def replace_once(src, dst):
        attempts.append(src)
        if len(attempts) == 1:
            raise busy
        replace(src, dst)

    monkeypatch.setattr(sidecar_export.os, "replace", replace_once)
    sidecar_export._atomic_write_json(str(path), {"cn": "普通䴓"})
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert json.loads(path.read_text(encoding="utf-8")) == {"cn": "普通䴓"}

    def blocked(src, dst):
        raise busy

    monkeypatch.setattr(sidecar_export.os, "replace", blocked)
    with pytest.raises(PermissionError):
        sidecar_export._atomic_write_json(str(path), {})
    assert list(tmp_path.iterdir()) == [path]
    assert json.loads(path.read_text(encoding="utf-8")) == {"cn": "普通䴓"}
