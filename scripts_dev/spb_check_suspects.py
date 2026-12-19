#!/usr/bin/env python3
"""
可疑鸟种探针：分布存疑 + 单张稀有（batch-identify skill 第 6 节的自动清单生成器）。

把 skill 第 6 节「可疑鸟种目视复核」里原本靠人工判断的两个必检规则机械化：

- 规则 A「分布存疑」：照片有 GPS，但其鸟种的 class_id 在 GBIF 分布库
  （birdid/data/geo_distribution.db）的本格 / 3x3 邻域 / 国家三层**全部无
  记录**——即识别时跌穿全部分布层、靠无过滤兜底认出的情形（博物馆标本、
  图册/明信片翻拍、跨半球误判的重灾区）。无 GPS 时默认按国家判定。
- 规则 B「单张稀有」：该库内某鸟种照片数 ≤ --max-species-photos（默认 2，
  与 6.4「≤2 张有星种全量目检」同口径）且至少一张有星（rating ≥ 1）。

两类命中均生成主鸟特写供人工复核。增强模式在内存中解码 RAW，
普通模式沿用应用的 RAW 预览缓存。两者均以只读方式查询数据库。

用法:
    python scripts_dev/spb_check_suspects.py <库根目录>... [--max-species-photos 2]
        [--no-crops | --enhance] [--out <目录>]
    python scripts_dev/spb_check_suspects.py <单个库> --file <文件名前缀> [--enhance]

清单生成后按 skill 6.4 的定案手法处理：能确认的保留 / 改种
（spb_rename_species photo），明显无鸟或标本图册的
`photo --wipe --apply` 抹标，拿不准的保留原判进汇报。

Suspect-species probe for the batch-identify skill: mechanizes the two
mandatory review rules (species absent from ALL GBIF distribution tiers
despite GPS; species with <=2 photos in the library). Reads databases in read-only mode. Enhanced
RAW crops use in-memory development. Ordinary RAW crops use the app cache.
"""

from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from constants import RAW_EXTENSIONS
from scripts_dev.backfill_net_image_gate import find_library_dirs
from scripts_dev.review_db import open_readonly

if TYPE_CHECKING:
    import numpy as np

# 复核图默认输出根（沙盒内，gitignored）
# Default output root for review crops (inside the sandbox, gitignored).
_DEFAULT_OUT = os.path.join('scripts_dev', '_backfill_sandbox', 'suspect_check')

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
                (name,))
            ids = [r[0] for r in cur.fetchall()]
            if not ids:
                cur.execute(
                    "SELECT model_class_id FROM BirdCountInfo "
                    "WHERE chinese_simplified LIKE ? AND model_class_id IS NOT NULL "
                    "LIMIT 3",
                    (f'%{name}%',))
                ids = [r[0] for r in cur.fetchall()]
            if ids:
                mapping[name] = ids
    return mapping


def geo_presence(class_ids: list[int], lat: float, lon: float,
                 country: str | None) -> dict[str, bool]:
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
    cell = (max(-90, min(89, lat_bin)) + 90) * 360 + (max(-180, min(179, lon_bin)) + 180)
    neigh = [(la + 90) * 360 + ((lo + 180) % 360)
             for la in (lat_bin - 1, lat_bin, lat_bin + 1)
             for lo in (lon_bin - 1, lon_bin, lon_bin + 1)]
    with open_readonly(_GEO_DB) as conn:
        cur = conn.cursor()
        hit_cell = hit_nb = hit_cty = False
        ph = ','.join('?' * len(neigh))
        for cid in class_ids:
            if not hit_cell and cur.execute(
                    "SELECT 1 FROM cell_species WHERE cell_id=? AND class_id=?",
                    (cell, cid)).fetchone():
                hit_cell = True
            if not hit_nb and cur.execute(
                    f"SELECT 1 FROM cell_species WHERE class_id=? AND cell_id IN ({ph})",
                    [cid] + neigh).fetchone():
                hit_nb = True
            if country and not hit_cty and cur.execute(
                    "SELECT 1 FROM country_species WHERE country=? AND class_id=?",
                    (country, cid)).fetchone():
                hit_cty = True
            if hit_cell and hit_nb and (hit_cty or not country):
                break
    return {'cell': hit_cell, 'neighborhood': hit_nb, 'country': hit_cty}


def collect_rows(photo_dir: str) -> list[dict]:
    """
    拉一个库里全部有鸟且有种的 photos 行（含 video 封面行）。

    参数:
    photo_dir (str): 照片库目录

    返回:
    List[Dict]: photos 行列表

    Fetch all identified-bird photo rows of one library.
    """
    # 避免 ReportDB 初始化建表或迁移旧库。只读复核所需的检测字段。
    # Avoid ReportDB schema initialization and migration. Read only review fields.
    with open_readonly(Path(photo_dir) / ".superpicky" / "report.db") as conn:
        photos = {
            row["filename"]: dict(row)
            for row in conn.execute("SELECT * FROM photos ORDER BY filename")
        }
        rows = [
            row for row in photos.values()
            if row["has_bird"] and (row["bird_species_cn"] or row["bird_species_en"])
        ]
        # 低置信鸟种可能仅在检测表，按置信度取最高的未删除记录。
        # Unadopted species may only exist on detections. Prefer the best live one.
        have = {row["filename"] for row in rows}
        for det in conn.execute(
            "SELECT filename, species_cn FROM bird_detections "
            "WHERE deleted=0 AND species_cn != '' "
            "ORDER BY filename, coalesce(species_confidence, 0) DESC, bird_index"
        ):
            name = det["filename"]
            if name in photos and name not in have:
                rows.append(dict(photos[name], bird_species_cn=det["species_cn"]))
                have.add(name)
        return rows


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
        ph = ','.join('?' * len(class_ids))
        row = cur.execute(
            f"SELECT 1 FROM country_species WHERE country=? "
            f"AND class_id IN ({ph}) LIMIT 1",
            [country] + list(class_ids)).fetchone()
        return row is not None


def find_suspects(photo_dir: str, max_species_photos: int,
                  country_resolver,
                  no_gps_country: str | None = 'CN') -> tuple[list[dict], list[dict]]:
    """
    对一个库执行两条探针规则，返回 (分布存疑, 单张稀有) 两组命中行。

    参数:
    photo_dir (str): 照片库目录
    max_species_photos (int): 规则 B 的种照片数上限
    country_resolver: GPS → ISO 国家代码函数（可返回 None）
    no_gps_country (Optional[str]): 无 GPS 照片规则 A2 的国家码
        （默认 'CN'，与识别管线 DEFAULT_COUNTRY_NO_GPS 同源；None=跳过 A2）

    返回:
    Tuple[List[Dict], List[Dict]]: 各行附加 _rules/_geo/_reasons 字段

    Run both probe rules on one library.
    """
    rows = collect_rows(photo_dir)
    species_names = {r['bird_species_cn'] for r in rows if r.get('bird_species_cn')}
    class_map = load_class_ids(species_names) if species_names else {}

    # 规则 A1：有 GPS 且三层全无记录；规则 A2：无 GPS 按国家码只查国家层
    #（与识别管线 DEFAULT_COUNTRY_NO_GPS 同源默认 CN，旅外库用
    # --no-gps-country 覆盖；只查国家层是因为无格心坐标算不了本格/邻域）
    geo_suspects: list[dict] = []
    for r in rows:
        lat, lon = r.get('gps_latitude'), r.get('gps_longitude')
        ids = class_map.get(r.get('bird_species_cn') or '', [])
        if not ids:
            continue
        if lat is not None and lon is not None:
            country = country_resolver(lat, lon)
            presence = geo_presence(ids, lat, lon, country)
            if not (presence['cell'] or presence['neighborhood']
                    or presence['country']):
                r['_rules'] = ['geo']
                r['_geo'] = presence
                r['_country'] = country
                r['_geo_basis'] = 'gps'
                geo_suspects.append(r)
        elif no_gps_country and not geo_presence_country(ids, no_gps_country):
            r['_rules'] = ['geo']
            r['_geo'] = {'cell': None, 'neighborhood': None,
                         'country': False}
            r['_country'] = no_gps_country
            r['_geo_basis'] = 'no-gps'
            geo_suspects.append(r)

    # 规则 B：种照片数 ≤ 上限且至少一张有星（rating ≥ 1）
    by_species: dict[str, list[dict]] = {}
    for r in rows:
        by_species.setdefault(r['bird_species_cn'], []).append(r)
    rare_suspects: list[dict] = []
    for group in by_species.values():
        if len(group) > max_species_photos:
            continue
        if not any((r.get('rating') or 0) >= 1 for r in group):
            continue
        for r in group:
            rules = r.get('_rules') or []
            r['_rules'] = rules + (['rare'] if 'geo' not in rules else [])
            if 'geo' not in rules:
                rare_suspects.append(r)
            else:
                r['_rules'] = rules + ['rare']
    return geo_suspects, rare_suspects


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
        if enhance:
            import rawpy

            try:
                with rawpy.imread(path) as raw:
                    rgb = raw.postprocess(use_camera_wb=True, half_size=False)
                return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            except (rawpy.LibRawError, OSError, ValueError) as error:
                print(f"RAW 解码失败 {path}: {error}", file=sys.stderr)
                return None
        from tools.find_bird_util import raw_to_jpeg

        path = raw_to_jpeg(path, auto_brighten=False)
        if not path:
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


def generate_crops(
    suspects: list[dict],
    photo_dir: str,
    out_dir: str,
    python_exe: str,
    *,
    enhance: bool = False,
) -> list[str]:
    """
    从 photo_dir 读取 suspects 中的主鸟框，在 out_dir 输出特写并返回成功路径。
    enhance 启用增强，python_exe 保留旧调用签名。数据库错误向上传递。

    Read main detections for suspects in photo_dir. Write crops to out_dir and
    return successful paths. Set enhance for enhanced crops. Keep python_exe for
    existing callers. Database errors propagate.
    """
    import cv2

    os.makedirs(out_dir, exist_ok=True)
    crops: list[str] = []
    with open_readonly(Path(photo_dir) / ".superpicky" / "report.db") as conn:
        for row in suspects:
            prefix = row.get("file") or row.get("filename") or ""
            if not prefix or Path(prefix).name != prefix:
                continue
            record = conn.execute(
                "SELECT p.current_path, p.original_path, d.bbox_x, d.bbox_y, "
                "d.bbox_w, d.bbox_h FROM photos p JOIN bird_detections d USING(filename) "
                "WHERE p.filename=? AND d.deleted=0 AND d.bbox_x IS NOT NULL "
                "AND d.bbox_y IS NOT NULL AND d.bbox_w>0 AND d.bbox_h>0 "
                "ORDER BY d.is_selected DESC, d.yolo_conf DESC LIMIT 1",
                (prefix,),
            ).fetchone()
            if not record:
                continue
            paths = (Path(photo_dir) / p for p in record[:2] if p)
            src = next((p for p in paths if p.is_file()), None)
            if src is None:
                continue
            try:
                img = _load_bgr(str(src), enhance)
                if img is None:
                    print(f"解码失败 {src}", file=sys.stderr)
                    continue
                h, w = img.shape[:2]
                x, y, bw, bh = map(float, record[2:])
                if not all(map(math.isfinite, (x, y, bw, bh))):
                    continue
                if x + bw > w * 1.05 or y + bh > h * 1.05:
                    scale = max(w, h) / 1024.0
                    x, y, bw, bh = x * scale, y * scale, bw * scale, bh * scale
                pad = (0.4 if enhance else 0.6) * max(bw, bh)
                x0, y0 = max(0, int(x - pad)), max(0, int(y - pad))
                x1, y1 = min(w, int(x + bw + pad)), min(h, int(y + bh + pad))
                if x1 <= x0 or y1 <= y0:
                    continue
                crop = img[y0:y1, x0:x1]
                ch, cw = crop.shape[:2]
                if enhance:
                    crop = enhance_crop(crop)
                elif max(ch, cw) > 1400:
                    s = 1400 / max(ch, cw)
                    crop = cv2.resize(crop, (max(1, int(cw * s)), max(1, int(ch * s))))
                suffix = "_enh.jpg" if enhance else "_review.jpg"
                out_path = os.path.join(out_dir, prefix + suffix)
                ok, buf = cv2.imencode(
                    ".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92 if enhance else 90]
                )
                if ok:
                    buf.tofile(out_path)
                    crops.append(out_path)
            except (OSError, ValueError, OverflowError, cv2.error) as error:
                print(f"复核图生成失败 {src}: {error}", file=sys.stderr)
    return sorted(crops)


def main() -> int:
    """生成探针报告或指定特写，返回退出码。 / Run a probe or targeted crops and return its exit code."""
    parser = argparse.ArgumentParser(
        description="可疑鸟种探针：分布存疑（GBIF 三层全无）+ 单张稀有（种照片≤N）"
    )
    parser.add_argument(
        "roots", nargs="+", help="照片库根目录（递归查找 .superpicky/report.db）"
    )
    parser.add_argument(
        "--max-species-photos",
        type=int,
        default=2,
        help="规则 B：种照片数上限（默认 2，与 skill 6.4 同口径）",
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
        help="只输出/裁剪指定规则命中（逗号分隔：geo,rare；默认全部）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="复核图输出根目录（默认 scripts_dev/_backfill_sandbox/suspect_check）",
    )
    args = parser.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_root = args.out or _DEFAULT_OUT
    if args.files:
        if args.no_crops or len(args.roots) != 1:
            parser.error("--file 需要指定单个照片库且不能与 --no-crops 同用")
        library = Path(args.roots[0]).resolve()
        if not (library / ".superpicky" / "report.db").is_file():
            parser.error("--file 需要直接指定含 .superpicky/report.db 的照片库")
        names = list(dict.fromkeys(args.files))
        paths = generate_crops(
            [{"file": name} for name in names],
            str(library),
            os.path.join(out_root, stamp, library.name),
            sys.executable,
            enhance=args.enhance,
        )
        for path in paths:
            print(path)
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
    report_lines: list[str] = [
        f"# 可疑鸟种清单 {stamp}",
        (
            "规则 A=分布存疑（有 GPS：GBIF 本格/邻域/国家三层全无；"
            f"无 GPS：国家层全无，国家码={no_gps_country or '跳过'}）"
        ),
        f"规则 B=单张稀有（种照片数≤{args.max_species_photos} 且有星）",
        "",
    ]
    total_geo = total_rare = 0
    output_names: set[str] = set()
    python_exe = sys.executable

    for lib in libs:
        geo, rare = find_suspects(
            lib, args.max_species_photos, resolve_country, no_gps_country
        )
        want = {x.strip() for x in args.rules.split(",") if x.strip()}
        if "geo" not in want:
            geo = []
        if "rare" not in want:
            rare = []
        if not geo and not rare:
            continue
        lib_name = Path(lib).resolve().name or "library"
        print(f"📋 {lib}: 分布存疑 {len(geo)}，单张稀有 {len(rare)}")
        report_lines.append(f"## {lib}")
        # 同名照片库分开出图。 / Keep output from same-named libraries separate.
        folder = lib_name
        index = 1
        while folder.casefold() in output_names:
            index += 1
            folder = f"{lib_name}_{index}"
        output_names.add(folder.casefold())
        crops_dir = os.path.join(out_root, stamp, folder)
        crops = (
            []
            if args.no_crops
            else generate_crops(
                geo + rare, lib, crops_dir, python_exe, enhance=args.enhance
            )
        )
        suffix = "_enh.jpg" if args.enhance else "_review.jpg"
        crop_by_prefix = {os.path.basename(c)[: -len(suffix)]: c for c in crops}
        for r in geo + rare:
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
                crop = crop_by_prefix.get(r["filename"], "（裁剪生成失败）")
            line = (
                f"- [{rules}] {r['filename']} | "
                f"{r.get('bird_species_cn')} "
                f"(conf {r.get('birdid_confidence') or 0:.0f}%, "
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
        total_geo += len(geo)
        total_rare += len(rare)

    report_path = os.path.join(out_root, stamp, "report.md")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines) + "\n")
    print(f"\n🏁 命中：分布存疑 {total_geo}，单张稀有 {total_rare}")
    print(f"📝 清单: {report_path}")
    if not args.no_crops:
        print(
            "下一步：逐张目视复核裁剪图 → 按 skill 6.4 定案（保留/改种/photo --wipe）"
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (sqlite3.Error, OSError) as error:
        print(f"复核失败 {error}", file=sys.stderr)
        sys.exit(1)
