"""Check Windows browser selection, profile ownership, and startup dependencies."""

import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import browser, cdp, config, edge, opener


def check_profile_scope(root):
    profile = root / "组件 '独立 [目录]"
    custom = root / "custom'browser.exe"
    other = str(profile) + "-old"

    def process(pid, name, *args):
        return {"ProcessId": pid, "Name": name,
                "CommandLine": subprocess.list2cmdline([name, *args])}

    processes = [
        process(10, "chrome.exe", f"--user-data-dir={profile}"),
        process(11, "msedge.exe", f"--user-data-dir={other}"),
        process(12, "chrome.exe", f"--log-file={profile}"),
        process(13, "brave.exe", f"--user-data-dir={profile}", f"--user-data-dir={other}"),
        process(14, "msedge.exe", "--", f"--user-data-dir={profile}"),
        process(15, custom.name, "--headless", f"--user-data-dir={profile}"),
        process(16, "unrelated.exe", f"--user-data-dir={profile}"),
        process(17, "chromium.exe", f"--user-data-dir={str(profile).upper()}\\"),
    ]
    result = SimpleNamespace(stdout=json.dumps(processes, ensure_ascii=False))
    with patch.object(config, "BROWSER", str(custom)), patch.object(cdp.proc, "run", return_value=result) as cmd:
        assert cdp.list_profile_pids(profile) == [10, 15, 17]
        args, kwargs = cmd.call_args
        assert str(profile) not in args[0][-1]
        assert "chrome.exe" in kwargs["env"]["MBPK_BROWSER_PROCESS_FILTER"]
        assert r"custom\'browser.exe" in kwargs["env"]["MBPK_BROWSER_PROCESS_FILTER"]


def check_launch_and_open(root):
    profile = root / "profile"
    profile.mkdir()
    chrome = root / "chrome.exe"
    chrome.touch()
    port_file = profile / "DevToolsActivePort"
    port_file.write_text("54321\n/devtools/browser/fixture", encoding="utf-8")

    with patch.object(config, "BROWSER", "chrome"), patch.object(
        browser, "_candidates_for", return_value=[chrome]
    ), patch.object(
        edge.subprocess, "Popen", return_value=SimpleNamespace(pid=8)
    ) as spawn:
        with patch.object(edge, "is_edge_running", return_value=True):
            edge.launch_edge(profile, headless=False, url="about:blank")
            assert port_file.is_file()
            assert spawn.call_args.args[0][0] == str(chrome)
        with patch.object(config, "BROWSER_PROFILE_DIR", profile), patch.object(
            config, "ensure_dirs"
        ), patch.object(opener, "_instance_headless", return_value=True), patch.object(
            opener, "_focus_browser_window", return_value=True
        ), patch.object(cdp, "close_profile_browser") as close, patch.object(
            cdp, "list_profile_pids", return_value=[]
        ):
            with patch.object(edge, "is_edge_running", side_effect=[True, False, False]):
                response = opener.open_in_own_profile("about:blank")
            assert response["ok"] and response["how"] == "launched"
            close.assert_called_once_with(profile, timeout=12)
            assert not port_file.is_file()
            assert spawn.call_args.args[0][0] == str(chrome)

            port_file.write_text("54321", encoding="utf-8")
            spawn.reset_mock()
            with patch.object(edge, "is_edge_running", return_value=True):
                response = opener.open_in_own_profile("about:blank")
            assert not response["ok"] and not spawn.called
            assert port_file.is_file()

    with patch.object(browser, "use_embedded", return_value=False), patch.object(
        edge, "find_edge", return_value=chrome
    ), patch.object(
        config, "BROWSER_PROFILE_DIR", profile
    ), patch.object(config, "ensure_dirs"), patch.object(edge, "launch_edge", return_value=SimpleNamespace(pid=8)), \
         patch.object(opener, "_focus_browser_window", return_value=False):
        assert not opener.open_in_own_profile("about:blank", reuse=False)["ok"]


def check_webview2(root):
    import winreg

    from widget import _webview2_installed

    version = "156.0.1234.5"
    machine = root / "machine"
    local = root / "local"
    exe = local / "Microsoft" / "EdgeWebView" / "Application" / version / "msedgewebview2.exe"
    exe.parent.mkdir(parents=True)

    def registry_open(hive, key):
        if hive == winreg.HKEY_CURRENT_USER and key.startswith(r"SOFTWARE\Microsoft"):
            return nullcontext(object())
        raise FileNotFoundError

    with patch.dict(os.environ, LOCALAPPDATA=str(local), PROGRAMW6432=str(machine), PROGRAMFILES=str(machine)), \
         patch.object(winreg, "OpenKey", side_effect=registry_open), \
         patch.object(winreg, "QueryValueEx", return_value=(version, winreg.REG_SZ)), \
         patch.object(edge, "find_edge", return_value=None):
        assert not _webview2_installed()
        assert edge.browser_health()["missing"] == ["webview2"]
        exe.touch()
        assert _webview2_installed()
        assert edge.find_webview2() == exe
        report = edge.browser_health()
        assert report["ok"] and report["embedded"] and report["browser"] and not report["edge"]
        with patch.object(winreg, "QueryValueEx", return_value=("0.0.0.0", winreg.REG_SZ)):
            assert not _webview2_installed()


def check_legacy_browser_setting(root):
    from widget import Api

    component = root / "component"
    daily = root / "Microsoft" / "Edge" / "User Data"
    daily.mkdir(parents=True)
    daily_file = daily / "Preferences"
    daily_file.write_text("test-only profile", encoding="utf-8")
    settings = root / "browser.json"
    original = {"browser": "chrome", "reuse_profile": True}
    settings.write_text(json.dumps(original), encoding="utf-8")

    with (
        patch.object(config, "BROWSER", "auto"),
        patch.object(config, "LEGACY_BROWSER", "chrome"),
        patch.object(config, "BROWSER_PROFILE_DIR", component),
        patch.object(config, "BROWSER_REUSE_PROFILE", True, create=True),
        patch.object(config, "DATA_DIR", root),
        patch.dict(os.environ, LOCALAPPDATA=str(root), MBPK_BROWSER_REUSE_PROFILE="1"),
        patch.object(browser, "installed", return_value=[("chrome", "Chrome", root / "chrome.exe"),
                                                          ("brave", "Brave", root / "brave.exe")]),
        patch.object(browser, "find", return_value=root / "msedge.exe"),
        patch.object(cdp, "is_running", return_value=True),
        patch.object(cdp.subprocess, "Popen", return_value=SimpleNamespace(pid=9)) as spawn,
    ):
        from app import schedule
        assert config._browser_choice(root) == ("chrome", "auto")
        saved = Api().browser_get()
        assert saved["browser"] == "auto" and saved["reuse"] is False and saved["legacy"] == "chrome"
        assert saved["external"] == "system" and saved["active"] == "内置窗口"
        assert json.loads(settings.read_text(encoding="utf-8")) == original
        with patch.object(schedule, "PROFILE", root / "schedule-profile"):
            assert not Api().browser_set(str(root / "untrusted.exe"))["ok"]
            response = Api().browser_set("brave", True)
        assert response == {"ok": True, "browser": "brave", "reuse": False}
        assert config._browser_choice(root) == ("chrome", "brave")
        assert config.reader_profile("chrome") == root / "browser-profile"
        assert config.BROWSER_PROFILE_DIR != config.reader_profile("chrome")
        assert json.loads(settings.read_text(encoding="utf-8")) == original
        assert json.loads((root / "reader.json").read_text(encoding="utf-8")) == {
            "browser": "brave", "reuse_profile": False}
        cdp.launch(component, headless=True, url="about:blank")
        assert f"--user-data-dir={component}" in spawn.call_args.args[0]
        assert f"--user-data-dir={daily}" not in spawn.call_args.args[0]
        assert daily_file.read_text(encoding="utf-8") == "test-only profile"


def check_installed_chrome(chrome, root):
    """Mask browser discovery to Chrome and use a disposable headless profile."""
    profile = root / "Chromium 测试配置"
    with patch.object(config, "BROWSER", "chrome"), patch.object(
        browser, "_candidates_for", return_value=[chrome]
    ):
        running = edge.launch_edge(profile, headless=True, url="about:blank", close_stale=False)
        try:
            port = edge.wait_for_devtools(profile, timeout=12)
            assert opener._instance_headless(port)
            assert running.pid in cdp.list_profile_pids(profile)
            assert not cdp.list_profile_pids(root / "other profile")
            assert cdp.close_profile_browser(profile, timeout=4)
            running.wait(timeout=6)
            assert not edge.is_edge_running(profile)
        finally:
            if running.poll() is None:
                running.terminate()
                running.wait(timeout=6)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", type=Path)
    options = parser.parse_args()
    os.environ.pop("MBPK_BROWSER", None)
    with TemporaryDirectory(prefix="mbpk-browser-tests-") as temp:
        root = Path(temp)
        check_profile_scope(root)
        check_launch_and_open(root)
        check_webview2(root)
        check_legacy_browser_setting(root)
        if options.chrome:
            check_installed_chrome(options.chrome, root)
    print("[OK] Windows browser profiles, visible-open verification and WebView2 startup checks")


if __name__ == "__main__":
    main()
