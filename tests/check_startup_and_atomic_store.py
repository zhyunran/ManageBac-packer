"""Isolated regressions for UI startup markers and cache publication."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, store


def _check_startup_role(root: Path, role: str) -> None:
    from app import cleanup, crashlog

    marker = root / "running.marker"
    old = json.loads(marker.read_text(encoding="utf-8"))
    config.LOG_DIR = root
    with (
        patch.object(config, "ensure_dirs"),
        patch.object(cleanup, "prune_temp_extract"),
    ):
        import widget

        assert crashlog.previous_crash() == old
        assert widget._PREV_CRASH is None

        args = {"warmup": ["--warmup"], "uninstall": ["--uninstall-cleanup"]}
        with (
            patch.object(sys, "argv", ["widget", *args.get(role, [])]),
            patch.object(widget, "_run_warmup_only", return_value=0),
            patch.object(widget, "autostart_uninstall", return_value={"ok": True}),
            patch.object(widget, "_claim_single_instance", return_value=role == "primary"),
            patch.object(widget, "_focus_running_instance", return_value=True),
            patch.object(widget, "_webview2_installed", return_value=False),
            patch.object(widget, "_show_missing_webview2"),
        ):
            assert widget.main() == (3 if role == "primary" else 0)

        if role == "primary":
            assert widget._PREV_CRASH == old
            assert crashlog.previous_crash()["pid"] != old["pid"]
        else:
            assert widget._PREV_CRASH is None
            assert crashlog.previous_crash() == old

        if role == "follower":
            with (
                patch.object(widget, "_read_lock_pid", return_value=99999999),
                patch.object(widget, "_holder_age", return_value=35),
                patch.object(widget, "_image_path_of", return_value=None),
                patch.object(widget, "_claim_single_instance", return_value=True) as claim,
                patch.object(widget.time, "sleep"),
                patch.object(subprocess, "run") as kill,
            ):
                assert widget._reclaim_from_windowless_holder(grace=0)
                claim.assert_called_once()
                kill.assert_not_called()


def _check_crash_marker(root: Path) -> None:
    marker = root / "running.marker"
    previous = {"pid": 99999999, "at": "2026-01-01 12:00:00"}
    marker.write_text(json.dumps(previous), encoding="utf-8")

    for role in ("warmup", "uninstall", "follower", "primary"):
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", __file__, str(root), role],
                                capture_output=True, text=True, timeout=25)
        assert result.returncode == 0, result.stderr or result.stdout
        if role == "primary":
            assert not marker.exists()
        else:
            assert json.loads(marker.read_text(encoding="utf-8")) == previous


def _check_cache_publish(root: Path) -> None:
    path = root / "cache.json"
    backup = path.with_name("cache.json.bak")
    previous = {"tasks": [{"id": "previous"}]}
    current = {"tasks": [{"id": "current"}]}
    latest = {"tasks": [{"id": "latest"}]}
    path.write_text(json.dumps(current), encoding="utf-8")
    backup.write_text(json.dumps(previous), encoding="utf-8")
    replace = store.os.replace

    def block_publish(source, target):
        if Path(target) == path:
            assert json.loads(path.read_text(encoding="utf-8")) == current
            raise PermissionError("simulated sharing violation during publish")
        return replace(source, target)

    with patch.object(config, "CACHE_FILE", path), patch.object(config, "ensure_dirs"):
        with patch.object(store.os, "replace", side_effect=block_publish):
            assert not store.write_json_atomic(path, latest)
            store.save_cache(latest)

        assert store.load_cache() == current
        assert json.loads(backup.read_text(encoding="utf-8")) == previous
        assert not list(root.glob("*.tmp.*"))

        store.save_cache(latest)
        assert store.load_cache() == latest
        assert json.loads(backup.read_text(encoding="utf-8")) == current

        path.write_text("broken", encoding="utf-8")
        assert store.load_cache() == current


if __name__ == "__main__":
    if len(sys.argv) == 3:
        _check_startup_role(Path(sys.argv[1]), sys.argv[2])
    else:
        with TemporaryDirectory(prefix="mbpk-startup-store-") as temporary:
            root = Path(temporary)
            _check_crash_marker(root)
            _check_cache_publish(root)
        print("[OK] Primary-only startup marker and atomic cache/backup publication")
