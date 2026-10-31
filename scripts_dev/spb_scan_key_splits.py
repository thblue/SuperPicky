# -*- coding: utf-8 -*-
"""
spb_scan_key_splits — 键分裂巡检：三段命名（中文名/英文名/学名）一致性全库扫描。

站点（BirdIndex）按 (中文名, 学名) 分组展示鸟种。当 photos 行中英名与
主检测行（is_selected=1）的种名/学名属于不同鸟种时——历史管线写偏、或
旧版 spb_rename_species photo 改种只同步「种名命中旧名」的检测行所致——
同一鸟种会被劈成两个条目。本脚本以 bird_reference.sqlite 为权威映射，把
photos 行中文名/英文名与主检测行中文名/英文名/学名各自归一到物种学名，
互相不一致的组合即为键分裂（只读，不改任何数据）。

修复方式：
- photos 行错、检测行对 → spb_rename_species photo 按检测行物种改写
  （2026-10-17 起工具会连主框一并同步，主框旧名与 photos 行不一致的
  残留也覆盖）；
- photos 行对、检测行错 → 旧版工具同步不到该行，直接 SQL 更新选中检
  测行 species_cn/en/scientific_name 后 wal_checkpoint(TRUNCATE)，再
  reexport_sidecars。

用法:
    python scripts_dev/spb_scan_key_splits.py "<照片库目录>"

参数:
    directory: 照片库目录（其下应有 .superpicky/report.db）

输出:
    每组不一致组合一行（中文名/英文名/学名 → 参考库中文名、张数、示例
    文件名）；退出码 0=无分裂，1=发现分裂（可作 CI/巡检判据）。
"""
import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parent.parent
REF_DB = REPO / 'birdid' / 'data' / 'bird_reference.sqlite'


def load_reference_maps(ref_db: Path):
    """
    从鸟种参考库构建名称归一映射。

    参数:
    ref_db (Path): bird_reference.sqlite 路径

    返回:
    tuple: (cn2sci 中文名→学名映射, en2sci 英文名→学名映射,
    sci2cn 学名→参考库中文名映射)
    """
    conn = sqlite3.connect(str(ref_db))
    cur = conn.cursor()
    cn2sci: Dict[str, str] = {}
    en2sci: Dict[str, str] = {}
    sci2cn: Dict[str, str] = {}
    for cn, en, sci in cur.execute(
            'SELECT chinese_simplified, english_name, scientific_name '
            'FROM BirdCountInfo'):
        if not sci:
            continue
        sci = sci.strip()
        sci2cn[sci] = cn
        if cn:
            cn2sci[cn.strip()] = sci
        if en:
            en2sci[en.strip()] = sci
    conn.close()
    return cn2sci, en2sci, sci2cn


def scan(directory: Path, cn2sci: Dict[str, str], en2sci: Dict[str, str],
         sci2cn: Dict[str, str]) -> List[dict]:
    """
    扫描一个照片库的三段命名一致性。

    参数:
    directory (Path): 照片库目录
    cn2sci / en2sci / sci2cn: 参考库归一映射

    返回:
    List[dict]: 每个不一致组合一条 {names, sci2cn_name, count, example}；
    空列表 = 无分裂。
    """
    db = directory / '.superpicky' / 'report.db'
    conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    cur = conn.cursor()
    rows = cur.execute("""
        SELECT p.filename, p.bird_species_cn, p.bird_species_en,
               d.species_cn, d.species_en, d.scientific_name
        FROM photos p
        JOIN bird_detections d ON d.filename = p.filename AND d.is_selected = 1
        WHERE p.has_bird = 1
          AND p.bird_species_cn IS NOT NULL AND p.bird_species_cn != ''
          AND d.scientific_name IS NOT NULL AND d.scientific_name != ''
        ORDER BY p.filename""").fetchall()
    conn.close()

    groups: Dict[tuple, dict] = {}
    for fn, pcn, pen, dcn, den, sci in rows:
        ref = sci2cn.get(sci.strip())
        if ref is None:
            continue
        parts = set()
        for nm in (pcn, pen, dcn, den, sci):
            s = (nm or '').strip()
            if not s:
                continue
            r = cn2sci.get(s) or en2sci.get(s) or (s if s == sci else None)
            if r:
                parts.add(r)
        if len(parts) > 1:
            key = (pcn, pen, dcn, den, sci)
            g = groups.setdefault(key, {'names': key, 'ref': ref,
                                        'count': 0, 'example': fn})
            g['count'] += 1
    out = []
    for g in sorted(groups.values(), key=lambda x: -x['count']):
        out.append(g)
    return out


def main() -> int:
    """
    命令行入口：扫描指定照片库的三段命名键分裂。

    返回:
    int: 0=无分裂；1=发现分裂；2=目录/参考库缺失
    """
    ap = argparse.ArgumentParser(
        description='键分裂巡检：中文名/英文名/学名三段命名一致性全库扫描（只读）')
    ap.add_argument('directory', help='照片库目录（含 .superpicky/report.db）')
    args = ap.parse_args()

    directory = Path(args.directory)
    if not (directory / '.superpicky' / 'report.db').is_file():
        print(f'❌ 未找到 report.db: {directory / ".superpicky" / "report.db"}')
        return 2
    if not REF_DB.is_file():
        print(f'❌ 未找到鸟种参考库: {REF_DB}')
        return 2

    cn2sci, en2sci, sci2cn = load_reference_maps(REF_DB)
    conflicts = scan(directory, cn2sci, en2sci, sci2cn)
    if not conflicts:
        print('✅ 无键分裂残留（中文名/英文名/学名三段全部一致）')
        return 0
    print(f'⚠️ 发现 {len(conflicts)} 组键分裂（三段命名互相打架）:')
    for g in conflicts:
        cn, en, dcn, den, sci = g['names']
        print(f'  photos「{cn}」({en}) + 主框「{dcn}」({den}) + 学名「{sci}」'
              f' → 参考库覆盖 {sorted({sci2cn.get(p, p) for p in {cn, dcn, sci}})}'
              f' × {g["count"]}张, 例:{g["example"]}')
    print('修复: photos 行错→按主框/参考库 photo 改种；主框错→photo 改种；'
          '工具同步不到的行→直接 SQL 更新选中行三段命名 + checkpoint + reexport。')
    return 1


if __name__ == '__main__':
    sys.exit(main())
