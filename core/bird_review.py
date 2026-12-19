"""指定版本的逐框复核 / Versioned per-box review for delegated writes."""

import hashlib
import json
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from core import sidecar_export as sidecar
from tools.report_db import ReportDB


@contextmanager
def review_transaction(db: ReportDB) -> Iterator[dict]:
    """返回待恢复的原文映射。写入或提交失败时还原已替换的 JSON，再抛出异常。
    Yield a backup map and restore replaced sidecars on write or commit failure.
    """
    originals = {}
    try:
        with db.atomic():
            yield originals
    except Exception as error:
        failed = []
        for path, payload in originals.items():
            try:
                sidecar._atomic_write_json(path, payload)
            except OSError:
                failed.append(str(path))
        if failed:
            raise OSError(f"需手动恢复 / Restore required: {failed}") from error
        raise


def _names(species: Optional[dict]) -> dict:
    """提取三种名称，空值统一为 None。 / Normalize the three optional names."""
    if species is not None and not isinstance(species, dict):
        raise ValueError("无效鸟名 / Invalid species")
    result = {}
    for key in ("cn", "en", "scientific"):
        value = (species or {}).get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError("无效鸟名 / Invalid species")
        result[key] = (value or "").strip() or None
    return result


def _load(db: ReportDB, root: str, name: str, version: str, indexes: set) -> tuple:
    """核对文件版本、库内记录和框。任一冲突拒绝本次请求。
    Return the path and payload or fail on stale content, geometry or labels.
    """
    path = Path(sidecar._sidecar_path(root, name))
    if path.resolve() != Path(root).resolve() / ".superpicky" / "meta" / (
        name + ".json"
    ):
        raise ValueError("无效路径 / Invalid sidecar path")
    with open(path, "r", encoding="utf-8") as stream:
        raw = stream.read()
    error = f"{name}: 标注或数据库已变化，请重新同步 / Stale review"
    if hashlib.sha256(raw.encode("utf-8")).hexdigest() != version:
        raise ValueError(error)
    data = json.loads(raw)
    photo, rows = db.get_photo(name), db.get_detections(name)
    if (
        not isinstance(data, dict)
        or not photo
        or not photo.get("has_bird")
        or (data.get("_export_stamp") != sidecar._export_stamp(photo, rows))
    ):
        raise ValueError(error)
    exported = sidecar._build_photo_section(dict(photo, _directory=root))
    source = data.get("photo")
    if not isinstance(source, dict) or any(
        source.get(k) != exported.get(k)
        for k in ("filename", "library_path", "relative_path")
    ):
        raise ValueError(error)
    expected = sidecar._build_detection_sections(rows, None)
    actual = data.get("detections")
    if not isinstance(actual, list) or len(expected) != len(actual):
        raise ValueError(error)
    live = set()
    for before, det in zip(expected, actual):
        if (
            not isinstance(det, dict)
            or any(
                before.get(key) != det.get(key)
                for key in ("index", "bbox", "is_selected")
            )
            or bool(before.get("deleted")) != bool(det.get("deleted"))
        ):
            raise ValueError(error)
        if not det.get("deleted"):
            if _names(det.get("species")) != _names(before.get("species")):
                raise ValueError(error)
            live.add(det["index"])
    if not indexes <= live or not isinstance(data.get("edits", []), list):
        raise ValueError(error)
    return path, data


def _mains(data: dict) -> list:
    """保留人工顺序。旧记录无法绑定到有效框时禁止猜测。
    Preserve manual order. Reject unresolved legacy assignments.
    """
    selected = {
        d["index"]: _names(d.get("species"))
        for d in data["detections"]
        if not d.get("deleted") and d.get("is_selected")
    }
    if "main_species" in data:
        entries = data["main_species"]
        if not isinstance(entries, list) or any(
            not isinstance(m, dict) or selected.get(m.get("bird_index")) != _names(m)
            for m in entries
        ):
            raise ValueError("主鸟与框不一致，请在 SuperPicky 复核 / Unresolved main")
        return entries
    auto = _names(data.get("processing", {}).get("species_main"))
    if not (auto["cn"] or auto["en"]):
        return []
    entries = [dict(s, bird_index=i) for i, s in selected.items() if s["cn"] or s["en"]]
    matches = [
        e for e in entries if all(not auto[k] or auto[k] == e[k] for k in ("cn", "en"))
    ]
    if not matches:
        raise ValueError("无法定位主鸟 / Unresolved primary")
    first = matches[0]
    return [first] + [e for e in entries if e is not first]


def _apply(
    db: ReportDB,
    name: str,
    data: dict,
    indexes: set,
    mains: list,
    action: str,
    new: Optional[dict],
) -> dict:
    """更新一张照片的指定框和主鸟，返回与数据库同版本的 JSON。
    Update the requested boxes and affected main labels, then build the matching export.
    """
    edits = list(data.get("edits", []))
    stamp = datetime.now(timezone.utc).isoformat()
    for det in data["detections"]:
        idx = det["index"]
        if idx not in indexes:
            continue
        if action == "delete":
            db.soft_delete_detections(name, [idx])
        else:
            names = new or {}
            db.update_detection_species(
                name,
                idx,
                names.get("cn"),
                names.get("en"),
                names.get("scientific"),
                clear_prediction=True,
            )
        edits.append(
            dict(
                timestamp=stamp,
                actor="human",
                bird_index=idx,
                action="bbox_deleted" if action == "delete" else "species_set",
                old=det.get("species"),
                new=new,
            )
        )
    payload = dict(data, edits=edits)
    # 只有人工改名的已选框才能直接补充未采纳的主种，其他候选保持未采纳。
    # Only an explicitly renamed selected box can fill an unclassified primary.
    if not mains and "main_species" not in data and new:
        mains = [
            {"bird_index": d["index"]}
            for d in data["detections"]
            if d["index"] in indexes and d.get("is_selected")
        ]
    if any(m["bird_index"] in indexes for m in mains):
        updated = [
            dict(new, bird_index=m["bird_index"]) if m["bird_index"] in indexes else m
            for m in mains
            if new or m["bird_index"] not in indexes
        ]
        db.update_detection_selection(name, [m["bird_index"] for m in updated])
        db.set_reviewed_main(name, updated[0] if updated else None)
        payload["main_species"] = updated
        edits.append(
            dict(
                timestamp=stamp,
                actor="human",
                action="main_species_set",
                bird_index=None,
                old=data.get("main_species"),
                new=updated,
            )
        )
    photo, rows = db.get_photo(name), db.get_detections(name)
    sections = sidecar._build_detection_sections(rows, None)
    for det, before in zip(sections, data["detections"]):
        if det["index"] not in indexes:
            det.update(before, is_selected=det["is_selected"])
    payload.update(
        processing=sidecar._build_processing_section(photo),
        detections=sections,
        _export_stamp=sidecar._export_stamp(photo, rows),
    )
    return payload


def review(db: ReportDB, root: str, request: dict, *, apply: bool) -> dict:
    """逐库校验 UTF-8 请求，默认调用方只预演。版本冲突抛 ValueError。
    Validate a library before applying the request. Return counts or raise on conflict.
    """
    if not isinstance(request, dict) or request.get("action") not in (
        "rename",
        "unknown",
        "delete",
    ):
        raise ValueError("无效操作 / Invalid action")
    action = request["action"]
    new = _names(request.get("to")) if action == "rename" else None
    if new and not (new["cn"] or new["en"]):
        raise ValueError("缺少新名称 / Missing name")
    targets = request.get("targets")
    if not targets or not isinstance(targets, list):
        raise ValueError("缺少目标 / Missing targets")
    grouped = {}
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError("无效目标 / Invalid target")
        name, idx, version = (
            target.get(k) for k in ("filename", "bird_index", "version")
        )
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(c in name for c in "/\\:\x00")
            or type(idx) is not int
            or idx < 0
            or not isinstance(version, str)
        ):
            raise ValueError("无效目标 / Invalid target")
        prior, indexes = grouped.setdefault(name, (version, set()))
        if version != prior or idx in indexes:
            raise ValueError(
                "目标重复或版本不一致 / Duplicate target or version conflict"
            )
        indexes.add(idx)

    stamps = {}
    with review_transaction(db) if apply else nullcontext() as backups:
        plans = []
        for name, (version, indexes) in grouped.items():
            path, data = _load(db, root, name, version, indexes)
            plans.append((path, name, data, indexes, _mains(data)))
        if apply:
            for path, name, data, indexes, mains in plans:
                payload = _apply(db, name, data, indexes, mains, action, new)
                sidecar._atomic_write_json(str(path), payload)
                backups[str(path)] = data
                stamps[name] = payload["_export_stamp"]
            db.upsert_export_stamps(stamps)
    return dict(
        status="ok",
        dry_run=not apply,
        photos=len(grouped),
        boxes=len(targets),
        stamps=stamps,
    )
