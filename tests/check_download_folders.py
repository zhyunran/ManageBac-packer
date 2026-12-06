"""Check the download destinations used by the desktop actions."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import download, files, teams_files
from widget import Api


class DownloadFoldersTest(unittest.TestCase):
    def test_download_actions_create_and_reuse_folders(self):
        with TemporaryDirectory() as folder:
            desktop = Path(folder)
            school = desktop / "学校资料"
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
                self.assertTrue((school / "资料" / "Physics" / "Week 1" / "Reading" / "exercise.pdf").is_file())
                self.assertTrue((school / "资料" / "Physics" / "Week 2" / "exercise.pdf").is_file())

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


if __name__ == "__main__":
    unittest.main()
