"""增量处理的入口与阶段边界。 / Incremental media entry points and stage boundaries."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.batch_processor import BatchProcessor
from core.photo_processor import ProcessingSettings
from core.recursive_scanner import media_keys, pending_media
from core.video_stage import VideoStageStats
from tools.report_db import ReportDB


def test_distinct_keys(tmp_path: Path) -> None:
    """配对只算一次，排除缓存与截图。 / Count pairs once and exclude caches and screenshots."""
    for name in (
        "old.jpg",
        "old.CR3",
        "temp_x.jpg",
        "Screenshot_123.jpg",
        "clip_vcover.jpg",
        "clip.MOV",
    ):
        (tmp_path / name).touch()
    root = str(tmp_path)
    assert media_keys(root) == ({"old"}, {"clip_vcover"})
    assert not (tmp_path / ".superpicky").exists()
    with ReportDB(root) as db:
        db.insert_photo(dict(filename="old", rating=2))
        assert pending_media(root, False) == (set(), {"clip_vcover"})
        assert pending_media(root, True) == (set(), set())
        db.insert_photo(dict(filename="clip_vcover", rating=2))
        assert pending_media(root, False) == (set(), set())


@pytest.mark.parametrize("only_new", [False, True])
@pytest.mark.parametrize("failures", [0, 1])
def test_video_only_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, only_new: bool, failures: int
) -> None:
    """纯视频或仅新增视频均须处理并传递失败。 / Both entry points must propagate video errors."""
    import superpicky_cli

    root = str(tmp_path)
    (tmp_path / "clip.MOV").touch()
    if only_new:
        (tmp_path / "old.jpg").touch()
        with ReportDB(root) as db:
            db.insert_photo(dict(filename="old", rating=2))

    config = SimpleNamespace(config={}, keep_temp_files=True)
    settings = ProcessingSettings()
    calls = []

    def video(**kwargs) -> VideoStageStats:
        """记录到达视频阶段的目录。 / Track directories reaching the video stage."""
        calls.append(kwargs["dir_path"])
        return VideoStageStats(failed=failures)

    monkeypatch.setattr("core.video_stage.process_directory_videos", video)
    monkeypatch.setattr("advanced_config.get_advanced_config", lambda: config)
    monkeypatch.setattr("tools.cli_settings.apply_config_overrides", lambda *_: None)
    monkeypatch.setattr(
        "tools.cli_settings.resolve_processing_settings", lambda *_: settings
    )
    monkeypatch.setattr(
        "core.photo_processor.PhotoProcessor.process",
        lambda *a, **kw: pytest.fail("photo stage"),
    )
    monkeypatch.setattr(
        "tools.cli_processor.CLIProcessor.process",
        lambda *a, **kw: pytest.fail("CLI photo stage"),
    )
    batch = BatchProcessor(root, settings)
    result = batch.process([root], organize_files=False, only_new=only_new)
    assert result.failed_dirs == failures and result.processed_dirs == 1 - failures
    args = SimpleNamespace(
        directory=root,
        cleanup=True,
        no_videos=False,
        only_new=only_new,
        organize=False,
        quiet=True,
    )
    assert superpicky_cli._cmd_process_impl(args, config) == failures
    args.no_videos = True
    assert superpicky_cli._cmd_process_impl(args, config) == 0
    assert (
        batch.process(
            [root], organize_files=False, only_new=only_new, no_videos=True
        ).skipped_dirs
        == 1
    )
    assert calls == [root, root]


@pytest.mark.parametrize("command", ["process", "batch"])
def test_lite_restores_flags(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """失败后恢复瓦片和视频配置。 / Restore tile and video settings after a failure."""
    import superpicky_cli
    from config import config as app_config

    config = SimpleNamespace(config={"video_max_frames": 60}, suppress_save=False)
    monkeypatch.setattr("advanced_config.get_advanced_config", lambda: config)
    monkeypatch.setattr(app_config.ai, "RESCUE_TILE_ENABLED", True)
    monkeypatch.setattr(app_config.ai, "FINE_TILE_ENABLED", True)

    def fail(args, settings, *_):
        """模拟中途异常。 / Simulate a failure during processing."""
        superpicky_cli._apply_lite_limits(args, settings)
        assert settings.suppress_save and settings.config["video_max_frames"] == 8
        assert (
            not app_config.ai.RESCUE_TILE_ENABLED
            and not app_config.ai.FINE_TILE_ENABLED
        )
        raise OSError("stop")

    monkeypatch.setattr(superpicky_cli, f"_cmd_{command}_impl", fail)
    with pytest.raises(OSError, match="stop"):
        getattr(superpicky_cli, f"cmd_{command}")(SimpleNamespace(lite=True))
    assert app_config.ai.RESCUE_TILE_ENABLED and app_config.ai.FINE_TILE_ENABLED
    assert not config.suppress_save and config.config == {"video_max_frames": 60}
