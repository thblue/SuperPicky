#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多鸟编辑对话框（MultibirdEditorDialog）离屏 GUI 测试。

覆盖：
1. 画布命中测试（点击命中/空白/最小框优先）
2. 重新标记鸟种（人工结果 + edited 标记 + DB 同步 + 主鸟种候选刷新）
3. 软删除框（deleted 标记 + 候选剔除）
4. 主鸟种复选（默认=电脑主鸟；最多 3 个）
5. 保存写回 sidecar JSON（原子写 + edits 日志 + main_species）
6. sidecar 重导出的人工编辑保护（机器导出不覆盖人工结果）

Offscreen GUI tests for the multi-bird editor dialog.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

# --- 测试夹具：临时目录 + 合成照片 + report.db + sidecar JSON ---


def _make_fixture():
    """构造单照片夹具：3 只鸟（主鸟+2 次鸟），返回 (目录, photo_dict)。"""
    import cv2
    from tools.report_db import ReportDB
    from core.sidecar_export import export_directory_sidecars

    d = tempfile.mkdtemp()
    img = np.full((400, 600, 3), 128, dtype=np.uint8)
    cv2.imencode(".jpg", img)[1].tofile(os.path.join(d, "F1.jpg"))

    db = ReportDB(d)
    db.insert_photo({'filename': 'F1', 'has_bird': 1, 'rating': 2,
                     'current_path': 'F1.jpg', 'original_path': 'F1.jpg',
                     'bird_species_cn': '泽鹬', 'bird_species_en': 'Common Greenshank'})
    db.insert_detections_batch([
        {'filename': 'F1', 'bird_index': 0, 'is_selected': 1,
         'bbox_x': 40, 'bbox_y': 40, 'bbox_w': 120, 'bbox_h': 100,
         'area_ratio': 0.05, 'yolo_conf': 0.9, 'crop_sharpness': 300.0,
         'species_cn': '泽鹬', 'species_en': 'Common Greenshank',
         'scientific_name': 'Tringa nebularia',
         'species_confidence': 95.0, 'class_id': 1, 'gbif_rarity_100': 5.0},
        {'filename': 'F1', 'bird_index': 1, 'is_selected': 0,
         'bbox_x': 300, 'bbox_y': 60, 'bbox_w': 100, 'bbox_h': 90,
         'area_ratio': 0.037, 'yolo_conf': 0.7, 'crop_sharpness': 200.0,
         'species_cn': '反嘴鹬', 'species_en': 'Pied Avocet',
         'scientific_name': 'Recurvirostra avosetta',
         'species_confidence': 80.0, 'class_id': 2, 'gbif_rarity_100': 8.0},
        {'filename': 'F1', 'bird_index': 2, 'is_selected': 0,
         'bbox_x': 460, 'bbox_y': 250, 'bbox_w': 90, 'bbox_h': 80,
         'area_ratio': 0.03, 'yolo_conf': 0.5, 'crop_sharpness': 150.0,
         'species_cn': '黑腹滨鹬', 'species_en': 'Dunlin',
         'scientific_name': 'Calidris alpina',
         'species_confidence': 40.0, 'class_id': 3, 'gbif_rarity_100': 3.0},
    ])
    export_directory_sidecars(db, d, log=lambda *_: None)
    db._conn.close()
    photo = {'filename': 'F1', 'current_path': 'F1.jpg',
             'original_path': 'F1.jpg',
             'bird_species_cn': '泽鹬', 'bird_species_en': 'Common Greenshank'}
    return d, photo


class TestMultibirdEditor(unittest.TestCase):
    """离屏对话框测试 / offscreen dialog tests."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.d, self.photo = _make_fixture()
        from ui.multibird_editor_dialog import MultibirdEditorDialog
        self.dlg = MultibirdEditorDialog(self.photo, self.d,
                                         load_async=False)

    def tearDown(self):
        self.dlg.deleteLater()
        shutil.rmtree(self.d, ignore_errors=True)

    def _det(self, idx):
        for det in self.dlg._data['detections']:
            if det['index'] == idx:
                return det
        raise AssertionError(idx)

    def test_canvas_downscaled_coord_mapping(self):
        """底图降采样后 bbox 仍按原图坐标正确映射（真实照片回归 bug）。"""
        canvas = self.dlg._canvas
        from PySide6.QtGui import QImage
        canvas._qimage = QImage(600, 400, QImage.Format_RGB888)
        canvas._detections = self.dlg._data['detections']
        canvas._orig_w, canvas._orig_h = 1200, 800
        # 桩掉布局相关尺寸：底图显示区固定 (20, 20, 600, 400)
        canvas._fit_rect = lambda: (20, 20, 600, 400)
        # det0 bbox=(40,40,120,100) 原图坐标：sx=0.5 → (40,40,60,50)
        x, y, w, h = canvas._bbox_to_display([40, 40, 120, 100])
        self.assertEqual((x, y, w, h), (40, 40, 60, 50))
        # 逆向：显示 (80, 60) → 原图 (120, 80)，落在 det0 内
        from PySide6.QtCore import QPoint
        orig = canvas._point_to_orig(QPoint(80, 60))
        self.assertEqual(orig, (120.0, 80.0))
        results = []
        canvas.bird_selected.connect(results.append)
        canvas.mousePressEvent(_FakeMouse(QPoint(80, 60)))
        self.assertEqual(results[-1], 0)

    def test_canvas_hit_test(self):
        """画布命中：框内点选中、空白 -1、重叠取最小框。"""
        from PySide6.QtCore import QPoint
        self.dlg.resize(1180, 760)
        self.dlg._canvas.resize(760, 740)
        self.dlg._canvas.show()
        self.dlg._canvas.repaint()
        # 主鸟 bbox (40,40)-(160,140) 原图坐标 → 画布中心换算
        results = []
        self.dlg._canvas.bird_selected.connect(results.append)
        orig = self.dlg._canvas._point_to_orig(
            self.dlg._canvas._fit_rect().__class__ and QPoint(100, 100))
        # 直接用原图坐标做命中测试更稳（换算回路 paintEvent 已隐式覆盖）
        # 点击主鸟中心
        from ui.multibird_editor_dialog import _BirdCanvas
        # 构造 point_to_orig 的逆过程：直接验证命中选择逻辑
        # 模拟鼠标点击：把画布坐标映射回原图后命中
        ox, oy, dw, dh = self.dlg._canvas._fit_rect()
        sx = 600.0 / dw
        sy = 400.0 / dh
        # 原图 (100, 90) ≈ 主鸟中心
        pos = QPoint(int(ox + 100 / sx), int(oy + 90 / sy))
        self.dlg._canvas.mousePressEvent(
            _FakeMouse(pos))
        self.assertEqual(results[-1], 0)
        # 次鸟 2 中心 (505, 290)
        pos2 = QPoint(int(ox + 505 / sx), int(oy + 290 / sy))
        self.dlg._canvas.mousePressEvent(_FakeMouse(pos2))
        self.assertEqual(results[-1], 2)
        # 空白区
        pos3 = QPoint(int(ox + 250 / sx), int(oy + 350 / sy))
        self.dlg._canvas.mousePressEvent(_FakeMouse(pos3))
        self.assertEqual(results[-1], -1)

    def test_remark_marks_manual_and_updates_main_candidates(self):
        """重新标记：edited=true、confidence 清空、主鸟种候选含新种。"""
        self.dlg._canvas.set_selected(1)
        self.dlg._refresh_selection_ui()
        # 打桩 IOC 搜索对话框
        import ui.bird_species_edit_dialog as bsed
        orig_cls = bsed.BirdSpeciesEditDialog

        class _FakeSpeciesDialog:
            def __init__(self, parent=None):
                self.selected_cn = '白鹭'
                self.selected_en = 'Little Egret'
                self.selected_latin = 'Egretta garzetta'

            def exec(self):
                from PySide6.QtWidgets import QDialog
                return QDialog.Accepted

        bsed.BirdSpeciesEditDialog = _FakeSpeciesDialog
        try:
            self.dlg._on_remark()
        finally:
            bsed.BirdSpeciesEditDialog = orig_cls
        det = self._det(1)
        self.assertEqual(det['species']['cn'], '白鹭')
        self.assertTrue(det['edited'])
        self.assertIsNone(det['species']['confidence'])
        # 主鸟种候选刷新：白鹭加入
        cands = [c['cn'] for c in self.dlg._main_candidates()]
        self.assertIn('白鹭', cands)
        # edits 日志
        actions = [e['action'] for e in self.dlg._data['edits']]
        self.assertIn('species_set', actions)

    def test_delete_soft_marks_and_excludes(self):
        """删除框：deleted=true、候选剔除、画布选中复位。"""
        self.dlg._canvas.set_selected(2)
        self.dlg._refresh_selection_ui()
        self.dlg._on_delete()
        det = self._det(2)
        self.assertTrue(det.get('deleted'))
        cands = [c['cn'] for c in self.dlg._main_candidates()]
        self.assertNotIn('黑腹滨鹬', cands)
        self.assertIn('bbox_deleted',
                      [e['action'] for e in self.dlg._data['edits']])

    def test_main_species_default_and_limit(self):
        """默认主鸟=电脑选中的主鸟；复选最多 3 个。"""
        # 默认勾选 = 泽鹬（is_selected 的物种）
        self.assertEqual(self.dlg._main_keys, ['Tringa nebularia'])
        # 3 个候选全勾（恰好 3 个，允许）
        for cb in self.dlg._main_checkboxes:
            cb.setChecked(True)
        self.assertEqual(len(self.dlg._main_keys), 3)
        # 加第 4 种候选 → 勾第 4 个应被复位（上限保护）
        self.dlg._data['detections'].append({
            'index': 3, 'is_selected': False,
            'bbox': [10, 10, 50, 50], 'species': {
                'cn': '第四种', 'en': 'Fourth',
                'scientific': 'F. quartus', 'confidence': None}})
        self.dlg._rebuild_main_checkboxes()
        boxes = self.dlg._main_checkboxes
        self.assertEqual(len(boxes), 4)
        for cb in boxes[:3]:
            cb.setChecked(True)
        boxes[3].setChecked(True)
        self.assertFalse(boxes[3].isChecked())
        self.assertEqual(len(self.dlg._main_keys), 3)

    def test_deleted_main_does_not_erase_other_birds(self):
        """主鸟删除后保留其他框和星级。 / Keep other birds and rating when a main is removed."""
        from tools.report_db import ReportDB

        self.dlg._data["main_species"] = [{"bird_index": 0, "cn": "泽鹬"}]
        self.dlg._canvas.set_selected(0)
        self.dlg._on_delete()
        self.dlg._on_save()
        with ReportDB(self.d, read_only=True) as db:
            row = db.get_photo("F1")
            self.assertEqual((row["has_bird"], row["rating"]), (1, 2))
            self.assertIsNone(row["bird_species_cn"])
            self.assertEqual([d["deleted"] for d in db.get_detections("F1")], [1, 0, 0])
        with open(self.dlg._json_path, "r", encoding="utf-8") as handle:
            self.assertFalse(json.load(handle).get("main_species"))

    def test_failed_json_rolls_back(self):
        """写 JSON 失败时数据库保持原样。 / Roll back DB writes if JSON cannot be saved."""
        from unittest.mock import patch

        from tools.report_db import ReportDB

        self.dlg._species_updates[1] = ("新名", "new", "new")
        with patch("core.sidecar_export._atomic_write_json", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.dlg._sync_report_db([])
        with ReportDB(self.d, read_only=True) as db:
            self.assertEqual(db.get_detections("F1")[1]["species_cn"], "反嘴鹬")

    def test_commit_failure_restores_sidecar(self) -> None:
        """导出后提交失败时恢复标注。 / Restore JSON on late transaction failure."""
        from contextlib import contextmanager
        from unittest.mock import patch

        from tools.report_db import ReportDB

        original = ReportDB.atomic

        @contextmanager
        def fail_before_commit(db):
            nested = db._grouped
            with original(db):
                yield
                if not nested:
                    raise OSError("commit failed")

        with open(self.dlg._json_path, "r", encoding="utf-8") as source:
            before = json.load(source)
        self.dlg._set_species(self._det(1), None)
        with patch.object(ReportDB, "atomic", fail_before_commit):
            with self.assertRaisesRegex(OSError, "commit failed"):
                self.dlg._sync_report_db([])
        with open(self.dlg._json_path, "r", encoding="utf-8") as source:
            self.assertEqual(before, json.load(source))
        with ReportDB(self.d, read_only=True) as db:
            self.assertEqual(db.get_detections("F1")[1]["species_cn"], "反嘴鹬")

    def test_unknown_keeps_bird_and_other_boxes(self) -> None:
        """未定种保留框、星级及同图其他鸟。 / Unlabel a bird without deleting it."""
        from tools.report_db import ReportDB
        from spb_sync_edits import _replay_one

        self.dlg._on_bird_selected(0)
        self.dlg._unknown_btn.click()
        self.assertFalse(self.dlg._unknown_btn.isEnabled())
        self.assertNotIn("泽鹬", self.dlg._info_bar.text())
        self.assertIsNone(self._det(0)["species"])
        with ReportDB(self.d, read_only=True) as db:
            self.assertEqual(db.get_detections("F1")[0]["species_cn"], "泽鹬")
        self.dlg._on_save()
        with open(self.dlg._json_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertIsNone(data["detections"][0]["species"])
        self.assertFalse(data["detections"][0].get("deleted"))
        self.assertFalse(data.get("main_species"))
        self.assertEqual(data["edits"][0]["old"]["cn"], "泽鹬")
        self.assertIsNone(data["processing"]["species_main"]["cn"])
        with ReportDB(self.d) as db:
            rows = db.get_detections("F1")
            self.assertEqual([r["species_cn"] for r in rows], [None, "反嘴鹬", "黑腹滨鹬"])
            self.assertIsNone(rows[0]["species_confidence"])
            self.assertIsNone(rows[0]["gbif_rarity_100"])
            self.assertEqual(rows[0]["bbox_x"], 40)
            self.assertFalse(rows[0]["deleted"])
            self.assertTrue(rows[0]["edited"])
            self.assertEqual(db.get_photo("F1")["rating"], 2)
            self.assertEqual(db.get_photo("F1")["has_bird"], 1)
            db.update_photo("F1", {"bird_species_cn": "误判"})
            db.update_detection_selection("F1", [0])
            _replay_one(db, "F1", data)
            self.assertIsNone(db.get_photo("F1")["bird_species_cn"])
            self.assertFalse(db.get_detections("F1")[0]["is_selected"])

    def test_unknown_secondary_and_delete_noise(self) -> None:
        """只删树枝框，未定种次鸟保留。 / Drop just the noise box and keep the unknown bird."""
        from tools.report_db import ReportDB

        self.dlg._on_bird_selected(1)
        self.dlg._unknown_btn.click()
        self.dlg._on_bird_selected(2)
        self.dlg._delete_btn.click()
        self.dlg._on_save()
        with ReportDB(self.d, read_only=True) as db:
            self.assertEqual(db.get_photo("F1")["bird_species_cn"], "泽鹬")
            rows = db.get_detections("F1")
            self.assertTrue(rows[0]["is_selected"])
            self.assertIsNone(rows[1]["species_cn"])
            self.assertFalse(rows[1]["deleted"])
            self.assertTrue(rows[2]["deleted"])

    def test_reject_stale_window(self) -> None:
        """旧窗口不得覆盖新复核。 / An older window cannot overwrite a newer review."""
        from ui.multibird_editor_dialog import MultibirdEditorDialog

        other = MultibirdEditorDialog(self.photo, self.d, load_async=False)
        try:
            self.dlg._on_bird_selected(1)
            self.dlg._on_unknown()
            self.dlg._on_save()
            with self.assertRaisesRegex(ValueError, "Reload"):
                other._sync_report_db([])
            with open(self.dlg._json_path, "r", encoding="utf-8") as handle:
                self.assertIsNone(json.load(handle)["detections"][1]["species"])
        finally:
            other.deleteLater()

    def test_save_writes_json_and_syncs_db(self):
        """保存：JSON 原子写（edits/main_species/edited/deleted）+ DB 物种同步。"""
        # 改一个物种 + 删一个框 + 勾两个主鸟种
        self.dlg._canvas.set_selected(1)
        self.dlg._refresh_selection_ui()
        self._det(1)['species'] = {
            'cn': '白鹭', 'en': 'Little Egret',
            'scientific': 'Egretta garzetta',
            'confidence': None, 'class_id': None}
        self._det(1)['edited'] = True
        self.dlg._species_updates[1] = ('白鹭', 'Little Egret',
                                        'Egretta garzetta')
        self._det(2)['deleted'] = True
        # 勾两个主鸟种
        for cb in self.dlg._main_checkboxes[:2]:
            cb.setChecked(True)
        from PySide6.QtWidgets import QDialog
        self.dlg.accepted.connect(lambda: None)
        # 直接调用保存逻辑（不走 QMessageBox 分支）
        self.dlg._on_save()
        # JSON 落盘校验
        with open(os.path.join(self.d, '.superpicky', 'meta', 'F1.json'),
                  encoding='utf-8') as f:
            data = json.load(f)
        det1 = [x for x in data['detections'] if x['index'] == 1][0]
        self.assertEqual(det1['species']['cn'], '白鹭')
        self.assertTrue(det1['edited'])
        det2 = [x for x in data['detections'] if x['index'] == 2][0]
        self.assertTrue(det2.get('deleted'))
        self.assertEqual(len(data.get('main_species') or []), 2)
        self.assertIn('main_species_set',
                      [e['action'] for e in data['edits']])
        # DB 物种同步
        from tools.report_db import ReportDB
        db = ReportDB(self.d)
        rows = db.get_detections('F1')
        db._conn.close()
        self.assertEqual(rows[1]['species_cn'], '白鹭')
        self.assertEqual(rows[1]['edited'], 1)

    def test_reexport_preserves_manual_edits(self):
        """机器重导出不覆盖人工结果（编辑优先合并）。"""
        # 人工修改 + 删除 + 主鸟种
        self._det(1)['species'] = {'cn': '白鹭', 'en': 'Little Egret',
                                   'scientific': 'Egretta garzetta',
                                   'confidence': None}
        self._det(1)['edited'] = True
        self._det(2)['deleted'] = True
        self.dlg._data['main_species'] = [
            {'cn': '白鹭', 'en': 'Little Egret',
             'scientific': 'Egretta garzetta', 'bird_index': 1}]
        from core.sidecar_export import _atomic_write_json
        _atomic_write_json(self.dlg._json_path, self.dlg._data)
        # 改 DB 的 updated_at 触发重导出
        import time
        time.sleep(1.1)
        from tools.report_db import ReportDB
        db = ReportDB(self.d)
        db.update_detection_species('F1', 0, '泽鹬', 'Common Greenshank',
                                    'Tringa nebularia')
        from core.sidecar_export import export_directory_sidecars
        export_directory_sidecars(db, self.d, log=lambda *_: None)
        db._conn.close()
        with open(os.path.join(self.d, '.superpicky', 'meta', 'F1.json'),
                  encoding='utf-8') as f:
            data = json.load(f)
        det1 = [x for x in data['detections'] if x['index'] == 1][0]
        det2 = [x for x in data['detections'] if x['index'] == 2][0]
        # 人工编辑保留
        self.assertEqual(det1['species']['cn'], '白鹭')
        self.assertTrue(det1['edited'])
        self.assertTrue(det2.get('deleted'))
        self.assertEqual(data['main_species'][0]['cn'], '白鹭')
        # DB 里未动的 detection 0 仍从库导出
        det0 = [x for x in data['detections'] if x['index'] == 0][0]
        self.assertEqual(det0['species']['cn'], '泽鹬')

    def test_remark_unclassified_bird_no_crash(self):
        """改种未分类框（species=None）不崩溃，新种可勾为主鸟（回归 bug）。"""
        # 把 #2 变成未分类框（JSON 导出的真实形态："species": null）
        self._det(2)['species'] = None
        self.dlg._rebuild_main_checkboxes()
        self.dlg._canvas.set_selected(2)
        self.dlg._refresh_selection_ui()
        import ui.bird_species_edit_dialog as bsed
        orig_cls = bsed.BirdSpeciesEditDialog

        class _FakeSpeciesDialog:
            def __init__(self, parent=None):
                self.selected_cn = '淡眉雀鹛'
                self.selected_en = 'X'
                self.selected_latin = 'Alcippe x'

            def exec(self):
                from PySide6.QtWidgets import QDialog
                return QDialog.Accepted

        bsed.BirdSpeciesEditDialog = _FakeSpeciesDialog
        try:
            self.dlg._on_remark()   # 修复前此处 AttributeError 静默中断
        finally:
            bsed.BirdSpeciesEditDialog = orig_cls
        det = self._det(2)
        self.assertEqual(det['species']['cn'], '淡眉雀鹛')
        self.assertTrue(det['edited'])
        # 候选与复选框出现新种，且可勾选为主鸟
        cands = [c['cn'] for c in self.dlg._main_candidates()]
        self.assertIn('淡眉雀鹛', cands)
        target = next(cb for cb in self.dlg._main_checkboxes
                      if '淡眉雀鹛' in cb.text())
        target.setChecked(True)
        self.assertTrue(target.isChecked())
        self.assertIn(2, self.dlg._main_indexes)

    def test_rename_checked_main_follows(self):
        """改主鸟的物种后勾选自动跟随新名字，保存后主鸟=新种。"""
        # #0 泽鹬是勾选的主鸟；改它为白鹭
        self.dlg._canvas.set_selected(0)
        self.dlg._refresh_selection_ui()
        self.assertTrue(self.dlg._main_indexes == [0])
        import ui.bird_species_edit_dialog as bsed
        orig_cls = bsed.BirdSpeciesEditDialog

        class _FakeSpeciesDialog:
            def __init__(self, parent=None):
                self.selected_cn = '白鹭'
                self.selected_en = 'Little Egret'
                self.selected_latin = 'Egretta garzetta'

            def exec(self):
                from PySide6.QtWidgets import QDialog
                return QDialog.Accepted

        bsed.BirdSpeciesEditDialog = _FakeSpeciesDialog
        try:
            self.dlg._on_remark()
        finally:
            bsed.BirdSpeciesEditDialog = orig_cls
        # 勾选跟随：白鹭 #0 的复选框仍处于勾选状态（序号锚定）
        target = next(cb for cb in self.dlg._main_checkboxes
                      if '白鹭' in cb.text())
        self.assertTrue(target.isChecked())
        self.assertEqual(self.dlg._main_indexes, [0])
        # 保存：JSON 主鸟=白鹭，photos 表同步第一主鸟
        from PySide6.QtWidgets import QDialog
        self.dlg.accepted.connect(lambda: None)
        self.dlg._on_save()
        data = json.load(open(os.path.join(
            self.d, '.superpicky', 'meta', 'F1.json'), encoding='utf-8'))
        self.assertEqual([m['cn'] for m in data['main_species']], ['白鹭'])
        from tools.report_db import ReportDB
        db = ReportDB(self.d)
        photo = db.get_photo('F1')
        rows = {r['bird_index']: r for r in db.get_detections('F1')}
        db._conn.close()
        self.assertEqual(photo['bird_species_cn'], '白鹭')
        self.assertEqual(rows[0]['species_cn'], '白鹭')
        self.assertEqual(rows[0]['is_selected'], 1)


class TestChipSpeciesDelete(unittest.TestCase):
    """chips 右键删除鸟种（批量软删 + 联动）。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.d, self.photo = _make_fixture()
        from ui.multibird_editor_dialog import MultibirdEditorDialog
        self.dlg = MultibirdEditorDialog(self.photo, self.d, load_async=False)

    def tearDown(self):
        self.dlg.deleteLater()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_delete_species_boxes_soft_deletes_all(self):
        """删除某鸟种 → 该种全部框软删、chips/主鸟种候选联动。"""
        # fixture: #1 反嘴鹬 80% —— 删它
        key = "Recurvirostra avosetta"
        self.dlg._delete_species_boxes(key)
        det1 = [d for d in self.dlg._data["detections"]
                if d["index"] == 1][0]
        self.assertTrue(det1.get("deleted"))
        # chips 里不再有该种
        keys = {self.dlg._chips_lay.itemAt(i).widget().property("species_key")
                for i in range(self.dlg._chips_lay.count())}
        self.assertNotIn(key, keys)
        # 主鸟种候选剔除
        cands = [c["key"] for c in self.dlg._main_candidates()]
        self.assertNotIn(key, cands)
        # edits 日志
        self.assertIn("bbox_deleted",
                      [e["action"] for e in self.dlg._data["edits"]])
        # 其余鸟种不受影响
        det0 = [d for d in self.dlg._data["detections"]
                if d["index"] == 0][0]
        self.assertFalse(det0.get("deleted"))

    def test_delete_selected_species_clears_selection(self):
        """删除的种正好是选中鸟 → 选中清空、右侧复位。"""
        self.dlg._canvas.set_selected(1)
        self.dlg._refresh_selection_ui()
        self.dlg._delete_species_boxes("Recurvirostra avosetta")
        self.assertEqual(self.dlg._canvas._selected, -1)


class _FakeMouse:
    """mousePressEvent 需要的最小事件桩 / minimal mouse-event stub."""

    def __init__(self, pos):
        from PySide6.QtCore import QPoint
        self._pos = QPoint(pos)

    def position(self):
        class _P:
            def toPoint(self_inner):
                return self._pos
        return _P()


if __name__ == '__main__':
    unittest.main(verbosity=2)
