#!/usr/bin/env python3
"""
可疑鸟种探针：分布存疑 + 少见种（batch-identify skill 第 3 节的自动清单生成器）。

默认检查分布和出现频次，可加 low（低于 60%）和 unknown（未定种）。
Check range and frequency by default. Add low or unknown to include uncertain birds.

- 规则 A「分布存疑」：照片有 GPS，但其鸟种的 class_id 在 GBIF 分布库
  （birdid/data/geo_distribution.db）的本格 / 3x3 邻域 / 国家三层**全部无
  记录**——即识别时跌穿全部分布层、靠无过滤兜底认出的情形（博物馆标本、
  图册/明信片翻拍、跨半球误判的重灾区）。无 GPS 时默认按国家判定。
- 规则 B「少见种」：该库内某鸟种照片数 ≤ --max-species-photos（默认 2，
  与第 3 节「≤2 张有星种全量目检」同口径）且至少一张有星（rating ≥ 1）。

按检测框生成复核图，支持多主鸟和次鸟。RAW 在内存中解码，数据库以只读模式打开。
Generate read-only per-detection review crops, including secondary birds.

用法:
    python scripts_dev/spb_check_suspects.py <库根目录>... [--max-species-photos 2]
        [--no-crops | --enhance] [--out <目录>]
    python scripts_dev/spb_check_suspects.py <单个库> --file <文件名前缀> [--enhance]

仅供目检。使用多鸟编辑器按框修正，无法确认时保留原记录。
Inspect each box in the multi-bird editor and preserve uncertain identifications.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from constants import RAW_EXTENSIONS
from scripts_dev.backfill_net_image_gate import find_library_dirs
from tools.sqlite_utils import open_readonly

if TYPE_CHECKING:
    import numpy as np

# 复核图默认输出根（沙盒内，gitignored）
# Default output root for review crops (inside the sandbox, gitignored).
_DEFAULT_OUT = os.path.join("scripts_dev", "_backfill_sandbox", "suspect_check")

_DATA_DIR = Path(__file__).resolve().parents[1] / "birdid" / "data"
_GEO_DB = _DATA_DIR / "geo_distribution.db"
_REF_DB = _DATA_DIR / "bird_reference.sqlite"


def load_class_ids(species_names: set[str]) -> dict[str, list[int]]:
    """
    鸟种中文名 → 模型 class_id 列表（识别管线的同源映射，BirdCountInfo 表）。

    参数:
    species_names (Set[str]): 去重的鸟种中文名集合

    返回:
    Dict[str, List[int]]: 种名 → class_id 列表（含近缘同名字段的全匹配优先）

    Map species CN names to model class ids via the same reference table
    the identification pipeline uses.
    """
    mapping: dict[str, list[int]] = {}
    with open_readonly(_REF_DB) as conn:
        cur = conn.cursor()
        for name in species_names:
            cur.execute(
                "SELECT model_class_id FROM BirdCountInfo "
                "WHERE chinese_simplified = ? AND model_class_id IS NOT NULL",
                (name,),
            )
            ids = [r[0] for r in cur.fetchall()]
            if not ids:
                cur.execute(
                    "SELECT model_class_id FROM BirdCountInfo "
                    "WHERE chinese_simplified LIKE ? AND model_class_id IS NOT NULL "
                    "LIMIT 3",
                    (f"%{name}%",),
                )
                ids = [r[0] for r in cur.fetchall()]
            if ids:
                mapping[name] = ids
    return mapping


def geo_presence(
    class_ids: list[int], lat: float, lon: float, country: str | None
) -> dict[str, bool]:
    """
    查一个鸟种在照片坐标处的三层分布命中情况（本格 / 3x3 邻域 / 国家）。

    参数:
    class_ids (List[int]): 该种名下全部候选 class_id（近缘同名取并集）
    lat (float): 纬度
    lon (float): 经度
    country (Optional[str]): ISO 国家代码（reverse_geocoder 反解）

    返回:
    Dict[str, bool]: {'cell':..., 'neighborhood':..., 'country':...}，True=有记录

    Check a species' presence in the cell / 3x3 neighborhood / country
    tiers of the GBIF distribution DB at the photo's coordinates.
    """
    lat_bin, lon_bin = int(lat // 1), int(lon // 1)
    cell = (max(-90, min(89, lat_bin)) + 90) * 360 + (
        max(-180, min(179, lon_bin)) + 180
    )
    neigh = [
        (la + 90) * 360 + ((lo + 180) % 360)
        for la in (lat_bin - 1, lat_bin, lat_bin + 1)
        for lo in (lon_bin - 1, lon_bin, lon_bin + 1)
    ]
    with open_readonly(_GEO_DB) as conn:
        cur = conn.cursor()
        hit_cell = hit_nb = hit_cty = False
        ph = ",".join("?" * len(neigh))
        for cid in class_ids:
            if (
                not hit_cell
                and cur.execute(
                    "SELECT 1 FROM cell_species WHERE cell_id=? AND class_id=?",
                    (cell, cid),
                ).fetchone()
            ):
                hit_cell = True
            if (
                not hit_nb
                and cur.execute(
                    f"SELECT 1 FROM cell_species WHERE class_id=? AND cell_id IN ({ph})",
                    [cid] + neigh,
                ).fetchone()
            ):
                hit_nb = True
            if (
                country
                and not hit_cty
                and cur.execute(
                    "SELECT 1 FROM country_species WHERE country=? AND class_id=?",
                    (country, cid),
                ).fetchone()
            ):
                hit_cty = True
            if hit_cell and hit_nb and (hit_cty or not country):
                break
    return {"cell": hit_cell, "neighborhood": hit_nb, "country": hit_cty}


def collect_rows(photo_dir: str) -> list[dict]:
    """
    为每个有效框保留独立的种名、序号和置信度，无框的照片保留为待核对记录。
    Return one record per live box with its own species, index and confidence.
    Keep photo-only rows for manual inspection without inventing a box.
    """
    with open_readonly(Path(photo_dir) / ".superpicky" / "report.db") as conn:
        rows = conn.execute(
            "SELECT p.filename, p.rating, p.gps_latitude, p.gps_longitude, "
            "p.bird_species_cn, p.bird_species_en, p.birdid_confidence, "
            "d.bird_index, d.is_selected, d.species_cn, d.species_en, d.species_confidence, "
            "d.edited, COUNT(d.bird_index) OVER (PARTITION BY p.filename) AS live_count "
            "FROM photos p LEFT JOIN bird_detections d ON d.filename=p.filename "
            "AND COALESCE(d.deleted,0)=0 WHERE p.has_bird=1 "
            "ORDER BY p.filename,d.is_selected,d.bird_index"
        )
        result = []
        for record in rows:
            row = dict(record)
            if row["bird_index"] is not None:
                # 仅单框旧数据可借照片标签。 / Never infer a label for one bird from another.
                if (
                    row["species_cn"]
                    or row["species_en"]
                    or not row["is_selected"]
                    or row["live_count"] != 1
                    or row["edited"]
                ):
                    row["bird_species_cn"] = row["species_cn"]
                    row["bird_species_en"] = row["species_en"]
                    row["birdid_confidence"] = row["species_confidence"]
            result.append(row)
        return result


def geo_presence_country(class_ids: list[int], country: str) -> bool:
    """
    查一个鸟种是否在某国家层有 GBIF 记录（无 GPS 照片的规则 A2 用）。

    参数:
    class_ids (List[int]): 该种名下全部候选 class_id
    country (str): ISO 国家代码

    返回:
    bool: True=国家层有记录（不放行探针）；False=国家层全无记录

    Check whether a species has any GBIF record in a country tier
    (rule A2 for GPS-less photos).
    """
    with open_readonly(_GEO_DB) as conn:
        cur = conn.cursor()
        ph = ",".join("?" * len(class_ids))
        row = cur.execute(
            f"SELECT 1 FROM country_species WHERE country=? "
            f"AND class_id IN ({ph}) LIMIT 1",
            [country] + list(class_ids),
        ).fetchone()
        return row is not None


def find_suspects(
    photo_dir: str,
    max_species_photos: int,
    country_resolver,
    no_gps_country: str | None = "CN",
    *,
    rules: set[str] | None = None,
) -> list[dict]:
    """
    按框计算命中规则，按不同文件计稀有度。返回指定规则并集，同一框仅出现一次。
    Calculate rule membership per detection and rarity by distinct files.
    Return the union of requested rules, with each detection listed once.
    """
    wanted = rules if rules is not None else {"geo", "rare"}
    rows = collect_rows(photo_dir)
    species_names = {r["bird_species_cn"] for r in rows if r.get("bird_species_cn")}
    class_map = (
        load_class_ids(species_names) if "geo" in wanted and species_names else {}
    )

    # 规则 A1：有 GPS 且三层全无记录；规则 A2：无 GPS 按国家码只查国家层
    # （与识别管线 DEFAULT_COUNTRY_NO_GPS 同源默认 CN，旅外库用
    # --no-gps-country 覆盖；只查国家层是因为无格心坐标算不了本格/邻域）
    for r in rows:
        lat, lon = r.get("gps_latitude"), r.get("gps_longitude")
        ids = class_map.get(r.get("bird_species_cn") or "", [])
        if not ids:
            continue
        if lat is not None and lon is not None:
            country = country_resolver(lat, lon)
            presence = geo_presence(ids, lat, lon, country)
            if not (
                presence["cell"] or presence["neighborhood"] or presence["country"]
            ):
                r["_rules"] = ["geo"]
                r["_geo"] = presence
                r["_country"] = country
                r["_geo_basis"] = "gps"
        elif no_gps_country and not geo_presence_country(ids, no_gps_country):
            r["_rules"] = ["geo"]
            r["_geo"] = {"cell": None, "neighborhood": None, "country": False}
            r["_country"] = no_gps_country
            r["_geo_basis"] = "no-gps"

    # 同一照片的多个同种框只计一张；命中后仍逐框展示。
    # Count distinct photos per species but keep all matching boxes.
    by_species: dict[str, list[dict]] = {}
    for row in rows:
        hits = row.setdefault("_rules", [])
        if "multi" in wanted and row["live_count"] > 1:
            hits.append("multi")
        name = row["bird_species_cn"] or row["bird_species_en"]
        if not name:
            hits.append("unknown")
            continue
        if row["birdid_confidence"] is not None and row["birdid_confidence"] < 60:
            hits.append("low")
        by_species.setdefault(name, []).append(row)
    for group in by_species.values():
        if len({r["filename"] for r in group}) <= max_species_photos and any(
            (r["rating"] or 0) >= 1 for r in group
        ):
            for row in group:
                row["_rules"].append("rare")
    for row in rows:
        row["_rules"] = [rule for rule in row["_rules"] if rule in wanted]
    return [row for row in rows if row["_rules"]]


def _load_bgr(path: str, enhance: bool = False) -> np.ndarray | None:
    """
    返回 BGR 图像。增强时在内存中全尺寸解码 RAW，失败返回 None。
    Return a BGR image for path. Develop RAW in memory at full size for
    enhanced review, returning None if development fails.
    """
    import cv2
    import numpy as np

    ext = Path(path).suffix.lower()
    if ext in RAW_EXTENSIONS:
        import rawpy

        try:
            with rawpy.imread(path) as raw:
                if not enhance:
                    try:
                        thumb = raw.extract_thumb()
                        if thumb.format == rawpy.ThumbFormat.JPEG:
                            image = cv2.imdecode(
                                np.frombuffer(thumb.data, np.uint8), cv2.IMREAD_COLOR
                            )
                            if image is not None:
                                return image
                        elif thumb.format == rawpy.ThumbFormat.BITMAP:
                            return cv2.cvtColor(thumb.data, cv2.COLOR_RGB2BGR)
                    except rawpy.LibRawError:
                        pass
                rgb = raw.postprocess(use_camera_wb=True, half_size=False)
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        except (rawpy.LibRawError, OSError, ValueError) as error:
            print(f"RAW 解码失败 {path}: {error}", file=sys.stderr)
            return None
    elif ext in (".heic", ".heif", ".hif"):
        import pillow_heif
        from PIL import Image

        heif = pillow_heif.read_heif(path)
        pil = Image.frombytes(heif.mode, heif.size, heif.data, "raw").convert("RGB")
        return cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)
    data = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None


def enhance_crop(crop: np.ndarray) -> np.ndarray:
    """
    对非空 BGR 特写放大、降噪、增强明度对比度并锐化，返回长边不超过 1400 的图像。
    Upscale, denoise, enhance luminance contrast and sharpen a nonempty BGR
    crop. Return a review image with a long edge of at most 1400 pixels.
    """
    import cv2

    h, w = crop.shape[:2]
    # 限制大框降噪的内存与耗时。小框放大 4 倍，其余 2 倍。
    # Bound denoising cost for large boxes. Use 4x for small crops and 2x otherwise.
    factor = 4 if max(h, w) < 300 else 2
    scale = min(factor, 1400 / max(h, w))
    size = (max(1, int(w * scale)), max(1, int(h * scale)))
    crop = cv2.resize(crop, size, interpolation=cv2.INTER_LANCZOS4)
    crop = cv2.fastNlMeansDenoisingColored(crop, None, 5, 5, 7, 15)
    light, a, b = cv2.split(cv2.cvtColor(crop, cv2.COLOR_BGR2LAB))
    light = cv2.createCLAHE(2.5, (8, 8)).apply(light)
    crop = cv2.cvtColor(cv2.merge([light, a, b]), cv2.COLOR_LAB2BGR)
    blur = cv2.GaussianBlur(crop, (0, 0), 2.5)
    return cv2.addWeighted(crop, 1.5, blur, -0.5, 0)


def _write_review(path: Path, image: np.ndarray, enhance: bool = False) -> None:
    """输出长边不超过 1400 的图，编码失败抛出 OSError。 / Write a bounded JPEG or raise OSError."""
    import cv2

    if enhance:
        image = enhance_crop(image)
    elif max(image.shape[:2]) > 1400:
        h, w = image.shape[:2]
        scale = 1400 / max(h, w)
        image = cv2.resize(image, (max(1, round(w * scale)), max(1, round(h * scale))))
    ok, data = cv2.imencode(
        ".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 92 if enhance else 90]
    )
    if not ok:
        raise OSError(f"JPEG encode failed: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data.tofile(path)


def _review_views(
    image: np.ndarray, box: tuple[float, ...], output: Path, enhance: bool
) -> list[str]:
    """
    当前框用原图坐标。历史框坐标来源不明时，同时输出可行的 1024 候选和全帧定位图。
    Return review paths for a box. If both native and legacy coordinates fit,
    include both crops and an annotated overview instead of guessing the origin.
    """
    import cv2

    h, w = image.shape[:2]
    if not all(map(math.isfinite, box)):
        return []
    views = []
    for scale in dict.fromkeys((1.0, max(h, w) / 1024.0)):
        x, y, bw, bh = (value * scale for value in box)
        if x < 0 or y < 0 or x >= w or y >= h or x + bw > w * 1.05 or y + bh > h * 1.05:
            continue
        pad = (0.4 if enhance else 0.6) * max(bw, bh)
        left, top = max(0, int(x - pad)), max(0, int(y - pad))
        right, bottom = min(w, int(x + bw + pad)), min(h, int(y + bh + pad))
        if left < right and top < bottom:
            views.append(
                (
                    scale,
                    (int(x), int(y)),
                    (int(x + bw), int(y + bh)),
                    image[top:bottom, left:right],
                )
            )
    paths = []
    overview = image.copy() if len(views) > 1 else None
    for scale, start, end, crop in views:
        label = "native" if scale == 1 else "1024"
        path = output if scale == 1 else output.with_name(output.stem + "_1024.jpg")
        _write_review(path, crop, enhance)
        paths.append(str(path))
        if overview is not None:
            color = (0, 255, 0) if scale == 1 else (0, 165, 255)
            size = max(1, max(h, w) // 700)
            cv2.rectangle(overview, start, end, color, size)
            cv2.putText(
                overview,
                label,
                (start[0], max(start[1], size * 5)),
                cv2.FONT_HERSHEY_SIMPLEX,
                size / 4,
                color,
                max(1, size // 2),
            )
    if overview is not None:
        context = output.with_name(output.stem + "_context.jpg")
        _write_review(context, overview)
        paths.append(str(context))
    return paths


def _neighbor_sheet(
    conn: sqlite3.Connection, root: Path, stem: str, current: np.ndarray, out: Path
) -> str:
    """
    拼接同库同前缀编号前后各两张，缺号留空，不推断是否同一只鸟。
    返回拼图路径和缺失提示。无数字尾号时只提示，写入失败抛出 OSError。

    Build a five-frame sheet by exact camera sequence numbers in one library.
    Leave gaps visible and report missing frames. Return a note for unnumbered
    files and propagate write errors. Nearby numbers do not imply identity.
    """
    import cv2
    import numpy as np

    match = re.fullmatch(r"(.*?)([0-9]+)", stem)
    if not match or len(match[2]) > 18:
        return "无连续编号，需手动核对相邻帧"
    prefix, digits = match.groups()
    number = int(digits)
    width, height = 480, 360
    sheet = np.full((height + 36, width * 5, 3), 25, dtype=np.uint8)
    missing = []
    for col, offset in enumerate(range(-2, 3)):
        x = col * width
        frame = current if offset == 0 else None
        if offset and number + offset >= 0:
            name = prefix + str(number + offset).zfill(len(digits))
            record = conn.execute(
                "SELECT current_path, original_path FROM photos WHERE filename=?",
                (name,),
            ).fetchone()
            for rel in record or ():
                if not rel:
                    continue
                path = (root / rel).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    continue
                frame = _load_bgr(str(path))
                if frame is not None:
                    break
        label = f"{offset:+d}" if offset else "0"
        if frame is None:
            missing.append(label)
            label += "  missing"
        else:
            h, w = frame.shape[:2]
            scale = min((width - 4) / w, height / h)
            nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
            left, top = x + (width - nw) // 2, (height - nh) // 2
            sheet[top : top + nh, left : left + nw] = cv2.resize(
                frame, (nw, nh), interpolation=cv2.INTER_AREA
            )
        color = (50, 220, 255) if not offset else (206, 206, 206)
        cv2.putText(
            sheet,
            label,
            (x + 14, height + 25),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.72,
            color,
            2,
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 94])
    if not ok:
        raise OSError(f"相邻帧编码失败 {out}")
    encoded.tofile(out)
    return str(out) + (" （缺 " + ", ".join(missing) + "）" if missing else "")


def generate_crops(
    suspects: list[dict],
    photo_dir: str,
    out_dir: str,
    python_exe: str,
    *,
    enhance: bool = False,
    neighbors: bool = False,
) -> list[str]:
    """
    按文件和鸟序号出图，指定框失效时禁止回退到别的鸟。旧调用未指定序号时优先主框。
    将全部候选路径写入每条记录的 _views，返回每条成功记录的首张路径。

    Render exact detections without substituting other birds. Legacy calls
    without an index prefer the selected bird. Attach all paths to _views
    and return one path per successful record. Keep python_exe for callers.
    """
    import cv2

    crops = []
    sheets: dict[str, str] = {}
    root = Path(photo_dir).resolve()
    previous = img = None
    with open_readonly(Path(photo_dir) / ".superpicky" / "report.db") as conn:
        for row in suspects:
            row["_views"] = []
            prefix = row.get("file") or row.get("filename") or ""
            index = row.get("bird_index")
            if (
                not prefix
                or Path(prefix).name != prefix
                or ("bird_index" in row and index is None)
            ):
                continue
            record = conn.execute(
                "SELECT p.current_path, p.original_path, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h "
                "FROM photos p JOIN bird_detections d USING(filename) "
                "WHERE p.filename=? AND COALESCE(d.deleted,0)=0 AND (? IS NULL OR d.bird_index=?) "
                "AND d.bbox_x IS NOT NULL AND d.bbox_y IS NOT NULL AND d.bbox_w>0 AND d.bbox_h>0 "
                "ORDER BY d.is_selected DESC, d.yolo_conf DESC, d.bird_index LIMIT 1",
                (prefix, index, index),
            ).fetchone()
            if not record:
                continue
            paths = (Path(photo_dir) / p for p in record[:2] if p)
            src = next((p for p in paths if p.is_file()), None)
            if src is None:
                continue
            try:
                if src != previous:
                    img = _load_bgr(str(src), enhance)
                    previous = src
                if img is None:
                    print(f"解码失败 {src}", file=sys.stderr)
                    continue
                if neighbors:
                    if prefix not in sheets:
                        try:
                            sheets[prefix] = _neighbor_sheet(
                                conn,
                                root,
                                prefix,
                                img,
                                Path(out_dir) / "neighbors" / f"{prefix}.jpg",
                            )
                        except (OSError, ValueError, cv2.error) as error:
                            sheets[prefix] = f"相邻帧读取失败，待核对 {error}"
                    row["_neighbors"] = sheets[prefix]
                folder = Path(out_dir)
                if index is not None:
                    folder /= f"bird_{int(index)}"
                output = folder / (prefix + ("_enh.jpg" if enhance else "_review.jpg"))
                views = _review_views(
                    img, tuple(map(float, record[2:])), output, enhance
                )
                if views:
                    crops.append(views[0])
                    row["_views"] = views
            except (OSError, ValueError, OverflowError, cv2.error) as error:
                print(f"复核图生成失败 {src}: {error}", file=sys.stderr)
    return sorted(crops)


def main() -> int:
    """生成探针报告或指定特写，返回退出码。 / Run a probe or targeted crops and return its exit code."""
    parser = argparse.ArgumentParser(
        description="可疑鸟种探针：分布存疑（GBIF 三层全无）+ 少见种（种照片≤N）"
    )
    parser.add_argument(
        "roots", nargs="+", help="照片库根目录（递归查找 .superpicky/report.db）"
    )
    parser.add_argument(
        "--max-species-photos",
        type=int,
        default=2,
        help="规则 B：种照片数上限（默认 2，与 skill 第 3 节 同口径）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-crops", action="store_true", help="只出清单，不生成复核图")
    mode.add_argument(
        "--enhance", action="store_true", help="增强复核特写，输出 *_enh.jpg"
    )
    parser.add_argument(
        "--file",
        action="append",
        dest="files",
        help="指定单库文件名（不含扩展名，可重复），跳过探针只出图",
    )
    parser.add_argument(
        "--no-gps-country",
        default="CN",
        help="无 GPS 照片规则 A2 的国家码（默认 CN，"
        "与识别管线 DEFAULT_COUNTRY_NO_GPS 同源；"
        "旅外无 GPS 库按实际国家传，如 --no-gps-country JP；"
        "传 none 跳过 A2）",
    )
    parser.add_argument(
        "--rules",
        default="geo,rare",
        help="只输出/裁剪指定规则命中（geo,rare 为默认，可加 unknown 未定种、low 低于60%%、multi 全部多框照片）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="复核图输出根目录（默认 scripts_dev/_backfill_sandbox/suspect_check）",
    )
    parser.add_argument(
        "--neighbors", action="store_true", help="拼接同库同前缀编号前后各两帧供目检"
    )
    parser.add_argument("--bird-index", type=int, help="与 --file 一起指定鸟序号")
    args = parser.parse_args()
    want = {x.strip() for x in args.rules.split(",") if x.strip()}
    if args.neighbors and args.no_crops:
        parser.error("--neighbors 需要出图，不能配合 --no-crops")
    if not want or want - {"geo", "rare", "unknown", "low", "multi"}:
        parser.error("--rules 支持 geo,rare,unknown,low,multi")
    if args.bird_index is not None and (not args.files or args.bird_index < 0):
        parser.error("--bird-index 需要 --file 且序号不能为负数")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_root = args.out or _DEFAULT_OUT
    if args.files:
        if args.no_crops or len(args.roots) != 1:
            parser.error("--file 需要指定单个照片库且不能与 --no-crops 同用")
        library = Path(args.roots[0]).resolve()
        if not (library / ".superpicky" / "report.db").is_file():
            parser.error("--file 需要直接指定含 .superpicky/report.db 的照片库")
        names = list(dict.fromkeys(args.files))
        targets = [{"file": name} for name in names]
        if args.bird_index is not None:
            for target in targets:
                target["bird_index"] = args.bird_index
        paths = generate_crops(
            targets,
            str(library),
            os.path.join(out_root, stamp, library.name),
            sys.executable,
            enhance=args.enhance,
            neighbors=args.neighbors,
        )
        for target in targets:
            for path in target["_views"]:
                print(path)
            if target.get("_neighbors"):
                print(target["_neighbors"])
            if len(target["_views"]) > 1:
                print("坐标系待核对，请对照全帧与两张候选图")
        print(f"生成 {len(paths)}/{len(names)} 张复核图")
        return int(len(paths) != len(names))

    libs = find_library_dirs(args.roots)
    if not libs:
        print("❌ 未找到任何含 .superpicky/report.db 的照片库")
        return 1

    # 仅有 GPS 时才加载识别模块。 / Load the identifier only for photos with GPS.
    def resolve_country(lat: float, lon: float) -> str | None:
        """由经纬度返回国家码。 / Return a country code for the coordinates."""
        from birdid.bird_identifier import _resolve_country_code_from_gps

        return _resolve_country_code_from_gps(lat, lon)

    country = args.no_gps_country.strip().upper()
    no_gps_country = None if country in ("", "NONE") else country
    labels = {
        "geo": "分布存疑",
        "rare": "少见种",
        "low": "低置信",
        "unknown": "未定种",
        "multi": "多框目检",
    }
    totals = {key: 0 for key in labels if key in want}

    def summary(counts: dict[str, int]) -> str:
        """按启用的规则列出命中数。 / List counts for enabled rules only."""
        return "，".join(f"{labels[key]} {count}" for key, count in counts.items())

    report_lines: list[str] = [
        f"# 可疑鸟种清单 {stamp}",
        (
            "规则 A=分布存疑（有 GPS：GBIF 本格/邻域/国家三层全无；"
            f"无 GPS：国家层全无，国家码={no_gps_country or '跳过'}）"
        ),
        f"规则 B=少见种（种照片数≤{args.max_species_photos} 且有星）",
        "low 为种名置信度低于 60%，unknown 为未定种。同一框可命中多项，合计只计一次。",
        "",
    ]
    total_hits = 0
    output_names: set[str] = set()
    python_exe = sys.executable

    for lib in libs:
        hits = find_suspects(
            lib, args.max_species_photos, resolve_country, no_gps_country, rules=want
        )
        counts = {key: sum(key in r["_rules"] for r in hits) for key in totals}
        for key, count in counts.items():
            totals[key] += count
        print(f"📋 {lib}: {summary(counts)}")
        report_lines.extend([f"## {lib}", summary(counts), ""])
        if not hits:
            continue
        lib_name = Path(lib).resolve().name or "library"
        # 同名照片库分开出图。 / Keep output from same-named libraries separate.
        folder = lib_name
        index = 1
        while folder.casefold() in output_names:
            index += 1
            folder = f"{lib_name}_{index}"
        output_names.add(folder.casefold())
        crops_dir = os.path.join(out_root, stamp, folder)
        if not args.no_crops:
            generate_crops(
                hits,
                lib,
                crops_dir,
                python_exe,
                enhance=args.enhance,
                neighbors=args.neighbors,
            )
        for r in hits:
            rules = "+".join(r.get("_rules") or [])
            pres = r.get("_geo") or {}
            if "geo" in (r.get("_rules") or []):
                if r.get("_geo_basis") == "no-gps":
                    geo_txt = f"国家层全无({r.get('_country') or '?'},无GPS)"
                else:
                    geo_txt = f"三层全无({r.get('_country') or '?'})"
            else:
                geo_txt = ""
            if args.no_crops:
                crop = "（未生成）"
            else:
                views = r["_views"]
                crop = " | ".join(views) or "（无有效定位图，待核对）"
                if len(views) > 1:
                    crop = "坐标系待核对 | " + crop
                if r.get("_neighbors"):
                    crop += " | 相邻帧 " + r["_neighbors"]
            index = f"#{r['bird_index']}" if r["bird_index"] is not None else "无框"
            confidence = r.get("birdid_confidence")
            score = f"{confidence:.0f}%" if confidence is not None else "未知"
            line = (
                f"- [{rules}] {r['filename']} {index} | "
                f"{r.get('bird_species_cn') or r.get('bird_species_en') or '未定种'} "
                f"(conf {score}, "
                f"{r.get('rating')}★) | {geo_txt} | {crop}"
            )
            print("   " + line)
            report_lines.append(line)
            if pres and "geo" in (r.get("_rules") or []):
                if r.get("_geo_basis") == "no-gps":
                    report_lines.append(
                        f"  - 分布详情: 无GPS按国家码 {r.get('_country')} 查，"
                        f"国家层无记录"
                    )
                else:
                    report_lines.append(
                        f"  - 分布详情: 本格={pres['cell']} 邻域={pres['neighborhood']} "
                        f"国家={pres['country']}"
                    )
        report_lines.append("")
        total_hits += len(hits)

    conclusion = f"命中 {total_hits} 条，{summary(totals)}"
    report_lines.append(conclusion)
    report_path = os.path.join(out_root, stamp, "report.md")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines) + "\n")
    print(f"\n🏁 {conclusion}")
    print(f"📝 清单: {report_path}")
    if not args.no_crops:
        print("按鸟序号核对复核图，无法确认时保留原记录。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (sqlite3.Error, OSError) as error:
        print(f"复核失败 {error}", file=sys.stderr)
        sys.exit(1)
