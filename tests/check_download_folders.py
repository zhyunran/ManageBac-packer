"""Check the download destinations used by the desktop actions."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app import cleanup, crashlog, download, files, teams_files

with patch.object(cleanup, "prune_temp_extract"), patch.object(crashlog, "install"):
    from widget import Api


class DownloadFoldersTest(unittest.TestCase):
    def test_download_actions_create_and_reuse_folders(self):
        with TemporaryDirectory() as folder:
            desktop = Path(folder)
            school = desktop / "ManageBac 资料"
            attachment = {"url": "https://example.test/file", "name": "exercise.pdf"}
            api = Api.__new__(Api)
            def save_one(url, dest, cookies):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"fixture")
                return {"ok": True, "path": str(dest), "size": 7}

            def save_material(item, *, dest_dir, **kwargs):
                return save_one(item["url"], dest_dir / item["name"], None)

            with (patch.object(download, "desktop_dir", return_value=desktop),
                  patch.object(download, "browser_cookies", return_value={}),
                  patch.object(download, "task_attachments", return_value=[attachment]),
                  patch.object(download, "download_one", side_effect=save_one),
                  patch.object(files, "download_item", side_effect=save_material),
                  patch.object(api, "_notify")):
                self.assertFalse(school.exists())
                api._dl_file_item({**attachment, "className": "Physics", "subDir": "Week 1/Reading"})
                api._dl_items_all([attachment], "Physics", "Week 2")
                self.assertTrue((school / "Physics" / "Week 1" / "Reading" / "exercise.pdf").is_file())
                self.assertTrue((school / "Physics" / "Week 2" / "exercise.pdf").is_file())
                self.assertFalse((school / "资料").exists())
                self.assertFalse((desktop / "学校资料").exists())

                api._dl_task("1", "123", "Read / write")
                expected = school / "作业" / "Read _ write (123)"
                self.assertTrue((expected / "exercise.pdf").is_file())
                api._dl_one("https://example.test/second", "sample.pdf", "Read / write", "123")
                self.assertTrue((expected / "sample.pdf").is_file())
                self.assertNotEqual(expected, download.assignment_root("124", "Read / write"))
                self.assertEqual(school / "Teams 附件",
                                 teams_files.attachment_path("https://example.sharepoint.com/doc.pdf",
                                                             "doc.pdf").parent)
                self.assertEqual(school / "Teams 附件" / "English Corner", download.ec_download_root())

    def test_open_root_and_completed_download(self):
        with (TemporaryDirectory() as folder,
              patch.object(download, "desktop_dir", return_value=Path(folder)),
              patch("os.startfile", create=True) as launch):
            api = Api.__new__(Api)
            root = Path(folder) / "ManageBac 资料"
            self.assertTrue(api.open_folder()["ok"])
            self.assertTrue(root.is_dir())
            launch.assert_called_once_with(str(root))

            nested = root / "Course A" / "Classes" / "Unit 4 (甲)"
            nested.mkdir(parents=True)
            window = Mock()
            with patch("webview.windows", [window]):
                api._notify({"ok": True, "count": 1, "total": 1, "folder": str(nested)}, "test.pdf")
            script = window.evaluate_js.call_args.args[0]
            args = json.loads("[" + script.split("window.downloadDone(")[-1][:-1] + "]")
            self.assertEqual(args[3], str(nested))
            self.assertTrue(api.open_folder(args[3])["ok"])
            launch.assert_called_with(str(nested.resolve()))
            for path in [root / "missing", root.parent]:
                self.assertFalse(api.open_folder(str(path))["ok"])
            self.assertEqual(launch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
