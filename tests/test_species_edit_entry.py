# -*- coding: utf-8 -*-
"""所有改种入口都使用逐框编辑。 / All photo edit actions use the per-bird editor."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QWidget
from tools.i18n import get_i18n

_app = QApplication.instance() or QApplication([])


def _invoke_context_menu(photo: dict):
    """模拟唯一逐框编辑入口。 / Trigger the only per-bird edit action."""
    import ui.results_browser_window as rbw

    received = []

    class _FakeBrowser(QWidget):
        def _on_multibird_edit_requested(self, p):
            received.append(p)

    parent = _FakeBrowser()
    label = get_i18n().t("browser.ctx_multibird_edit")
    menu = rbw._build_context_menu(parent, photo, "/nonexistent")
    matched = [act for act in menu.actions() if act.text() == label]
    assert len(matched) == 1
    assert not hasattr(rbw.ResultsBrowserWindow, "_on_species_edit_requested")
    assert not any(
        act.text() in {"修改鸟种…", "Edit Species…"} for act in menu.actions()
    )
    for act in matched:
        act.trigger()
    parent.close()
    return received, matched


def test_context_menu_species_edit_invokes_handler():
    """右键菜单「多鸟编辑…」→ 携带 photo 调用浏览器 handler。"""
    photo = {
        "filename": "DSC01234.ARW",
        "current_path": "/nonexistent/DSC01234.ARW",
        "bird_species_cn": "红脚鹬",
        "bird_species_en": "Common Redshank",
    }
    received, matched = _invoke_context_menu(photo)
    assert matched, "菜单应含「多鸟编辑…」项"
    assert received and received[0]["filename"] == "DSC01234.ARW"


def test_context_menu_species_edit_for_species_less_photo():
    """无鸟种照片:菜单同样提供「多鸟编辑…」(审核未定种框)。"""
    photo = {"filename": "DSC09999.NEF", "current_path": "/nonexistent/DSC09999.NEF"}
    received, matched = _invoke_context_menu(photo)
    assert matched, "无鸟种照片也应有「多鸟编辑…」项"
    assert received and received[0]["filename"] == "DSC09999.NEF"


def test_card_and_grid_have_no_stale_pencil():
    """卡片/网格不再暴露已废弃的铅笔按钮与转发信号(锁定 RC8 重构)。"""
    from ui.thumbnail_grid import ThumbnailCard, ThumbnailGrid

    card = ThumbnailCard({"filename": "DSC01234.ARW"}, 180)
    assert not hasattr(card, "_edit_btn")
    assert not hasattr(card, "species_edit_requested")
    card.close()

    grid = ThumbnailGrid(get_i18n())
    assert not hasattr(grid, "species_edit_requested")
    grid.close()


def test_detail_panel_opens_multibird_editor():
    """详情面板多鸟按钮:有照片时发射 dict 副本;无照片时静默不发射。"""
    from ui.detail_panel import DetailPanel

    panel = DetailPanel(get_i18n())
    received = []
    assert not hasattr(panel, "species_edit_requested")
    panel.multibird_edit_requested.connect(received.append)

    # 无照片:不发射 / no photo: no emit
    panel._multibird_edit_btn.click()
    assert received == []

    photo = {
        "filename": "DSC01234.ARW",
        "bird_species_cn": "红脚鹬",
        "current_path": "/nonexistent/DSC01234.ARW",
        "rating": 2,
    }
    panel._current_photo = photo
    panel._multibird_edit_btn.click()
    assert received and received[0]["filename"] == "DSC01234.ARW"
    # 发射的是副本,不是同一对象(防止下游误改面板状态)
    # A copy is emitted, not the same object.
    assert received[0] is not photo
    panel.close()


def test_fullscreen_only_offers_per_bird_review() -> None:
    """全屏模式移除旧改种入口。 / Fullscreen offers only per-bird editing."""
    from ui.fullscreen_viewer import FullscreenViewer

    viewer = FullscreenViewer(get_i18n())
    assert not hasattr(viewer, "_edit_species_btn")
    assert not hasattr(viewer, "species_edit_requested")
    received = []
    viewer.multibird_edit_requested.connect(received.append)
    viewer._current_photo = {"filename": "one"}
    viewer._multibird_edit_btn.click()
    assert received == [{"filename": "one"}]
    viewer.close()


def _card_line_texts(card):
    """取候选卡片两行文本(主行, 次行);缺行返回 None。"""
    primary = getattr(card, "primary_label", None)
    secondary = getattr(card, "secondary_label", None)
    return (
        primary.text() if primary else None,
        secondary.text() if secondary else None,
    )


def test_result_card_lines_follow_ui_language(monkeypatch):
    """
    候选卡片两行随界面语言(issue #106 追加反馈):
    英文界面=英文名+拉丁名(斜体),中文界面=中文名+英文名。
    测试自钉 locale,不依赖运行环境语言(项目既有教训)。

    Candidate card lines follow the UI language: EN UI shows
    English + Latin (italic); the Chinese UI keeps Chinese + English.
    The locale is pinned inside the test.
    """
    import ui.birdname_search_widget as bsw

    bird = {
        "chinese_name": "红脚鹬",
        "english_name": "Common Redshank",
        "latin_name": "Tringa totanus",
    }

    class _FakeI18n:
        def __init__(self, lang):
            self.current_lang = lang

        def t(self, key, **kw):
            return key

    # 英文界面 / English UI
    monkeypatch.setattr(bsw, "get_i18n", lambda: _FakeI18n("en_US"))
    card_en = bsw.BirdResultCard(dict(bird))
    p, s = _card_line_texts(card_en)
    assert p == "Common Redshank"
    assert s == "Tringa totanus"
    assert "italic" in card_en.secondary_label.styleSheet()
    card_en.close()

    # 中文界面保持原样 / Chinese UI unchanged
    monkeypatch.setattr(bsw, "get_i18n", lambda: _FakeI18n("zh_CN"))
    card_zh = bsw.BirdResultCard(dict(bird))
    p, s = _card_line_texts(card_zh)
    assert p == "红脚鹬"
    assert s == "Common Redshank"
    assert "italic" not in card_zh.secondary_label.styleSheet()
    card_zh.close()

    # 英文界面但库里缺英文名 → 回退中文名,拉丁名仍在次行
    # EN UI with missing English name falls back to Chinese.
    monkeypatch.setattr(bsw, "get_i18n", lambda: _FakeI18n("en_US"))
    card_fb = bsw.BirdResultCard(
        {"chinese_name": "红脚鹬", "latin_name": "Tringa totanus"}
    )
    p, s = _card_line_texts(card_fb)
    assert p == "红脚鹬" and s == "Tringa totanus"
    card_fb.close()


def test_detail_panel_species_row_order_still_holds():
    """包装鸟种行后,行序断言(Paul P0-2)仍成立。"""
    from ui.detail_panel import DetailPanel

    panel = DetailPanel(get_i18n())
    keys = [k for k, _ in panel._meta_rows]
    assert "browser.meta_species" in keys
    assert keys.index("browser.meta_species") < keys.index("browser.meta_gbif_rarity")
    panel.close()
