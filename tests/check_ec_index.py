"""Hermetic tests for indexing every PDF in one English Corner archive channel."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import ec_index, ec_pdf_text, teams_files


MAIN = ("id:team", "id:ec")
OTHER = ("id:other", "id:ec")
ORIGIN = "https://fixture.sharepoint.com"
SITE = ORIGIN + "/sites/roster/"
PDFS = ORIGIN + "/sites/available/"


def attachment(path, name="roster.pdf"):
    return {"url": path, "name": name}


def archive(attachments):
    return {"teams": [
        {"id": "team", "name": "Synthetic Team", "channels": [
            {"id": "ec", "name": "ENGLISH   CORNER ROSTER", "posts": [
                {"time": "2026-11-24", "attachments": attachments[:-1],
                 "replies": [{"attachments": attachments[-1:]}]},
                {"time": "2026-11-23", "attachments": attachments[:1]},
            ]},
            {"id": "general", "name": "General", "posts": [
                {"attachments": [attachment(PDFS + "irrelevant.pdf")]},
            ]},
        ]},
        {"id": "other", "name": "Different Team", "channels": [
            {"id": "ec", "name": "English Corner Roster", "posts": [
                {"attachments": [attachment(PDFS + "other.pdf")]},
            ]},
        ]},
    ]}


class FakeReader:
    def __init__(self, documents):
        self.documents = documents
        self.attempts = []

    def download(self, url, dest):
        self.attempts.append(url)
        result = self.documents[url]
        if isinstance(result, dict):
            return dict(result)
        dest.write_text(result, encoding="utf8")
        return {"ok": True}


def extract_marker(path):
    marker = path.read_text(encoding="utf8")
    pages = marker.removesuffix("[partial]").split("\f")
    return {"pages": pages, "unreadable_pages": int(marker.endswith("[partial]")), "ocr_pages": 0}


class IndexTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(temp)
        self.enterContext(patch.object(ec_index, "DB_FILE", self.directory / "index.sqlite3"))
        self.enterContext(patch.object(ec_pdf_text, "extract_pages", side_effect=extract_marker))

    def install_documents(self, files, reader, local=None):
        self.enterContext(patch.object(ec_index.teams_crawl, "load", return_value=archive(files)))
        self.enterContext(patch.object(teams_files, "attachment_path",
                                     side_effect=lambda url, name: (local or {}).get((url, name)), create=True))

        @contextmanager
        def open_reader():
            yield reader

        self.enterContext(patch.object(teams_files, "AttachmentReader", side_effect=open_reader, create=True))

    def test_complete_scope_queries_and_resume(self):
        first, second = PDFS + "first.pdf", PDFS + "second.pdf"
        partial, unrelated = PDFS + "partial.pdf", PDFS + "separate.pdf"
        fail, reply = PDFS + "broken.pdf", PDFS + "reply.pdf"
        first_login, next_login = SITE + "one.pdf", SITE + "two.pdf"
        fillers = {PDFS + f"{i}.pdf": f"Example entry {i}" for i in range(9)}
        files = [attachment(first), attachment(second), attachment(partial), attachment(unrelated),
                 attachment(fail), attachment(first_login), attachment(next_login),
                 *[attachment(url) for url in fillers], attachment(reply, "ROSTER.PDF")]
        reader = FakeReader({
            second: "Bob Wong\fALICE\fWONG", partial: "\fLuisa Müller [partial]",
            unrelated: "Alice discussed a different student named Wong", fail: {"ok": False},
            first_login: {"ok": False, "login_url": SITE}, reply: "Straße",
            **fillers,
        })
        original = self.directory / "local-first.pdf"
        original.write_text("First page\fＡｌｉｃｅ\n  WONG, section one", encoding="utf8")
        self.install_documents(files, reader, {(first, "roster.pdf"): original})
        self.assertEqual(ec_index.status(*MAIN)["pending"], len(files))
        self.assertFalse(ec_index.status(MAIN[0], "id:general")["ok"])
        self.assertEqual(ec_index.status(*OTHER)["total"], 1)

        indexed = ec_index.run(*MAIN)
        self.assertEqual((indexed["total"], indexed["indexed"], indexed["partial"], indexed["failed"],
                          indexed["blocked"], indexed["pending"], indexed["processed"], indexed["running"]),
                         (17, 13, 1, 1, 2, 0, 17, False))
        self.assertEqual(indexed["login_url"], SITE)
        self.assertNotIn(first, reader.attempts)
        self.assertNotIn(next_login, reader.attempts)

        matches = ec_index.search(*MAIN, "alice\N{NO-BREAK SPACE} WONG")["results"]
        self.assertEqual(matches, [{"url": first, "name": "roster.pdf", "date": "2026-11-24",
                                    "page": 2, "snippet": "Alice WONG, section one"}])
        self.assertEqual(ec_index.search(*MAIN, "  ALICE wong ")["results"], matches)
        self.assertEqual(ec_index.search(*MAIN, "BOB WONG")["results"][0]["url"], second)
        self.assertEqual(ec_index.search(*MAIN, "STRASSE")["results"][0]["url"], reply)
        self.assertEqual(ec_index.search(*MAIN, "LUISA MÜLLER")["results"][0]["page"], 2)
        self.assertEqual(ec_index.search(*OTHER, "Alice Wong")["results"], [])

        reader.attempts.clear()
        reader.documents.update({first_login: "Signed in", next_login: "Second signed in document",
                                 fail: "Repaired", partial: "Complete Luisa Müller"})
        complete = ec_index.run(*MAIN)
        self.assertEqual((complete["indexed"], complete["partial"], complete["failed"], complete["blocked"]),
                         (17, 0, 0, 0))
        self.assertNotIn("login_url", complete)
        self.assertEqual(set(reader.attempts), {first_login, next_login, fail, partial})
        self.assertEqual(ec_index.search(*MAIN, "Alice Wong")["results"], matches)

    def test_cancellation_saves_completed_file(self):
        first, second = PDFS + "first.pdf", PDFS + "second.pdf"
        began, release = threading.Event(), threading.Event()

        class BlockingReader(FakeReader):
            def download(self, url, dest):
                if url == first:
                    began.set()
                    release.wait(3)
                return super().download(url, dest)

        reader = BlockingReader({first: "Alice Wong", second: "Second file"})
        self.install_documents([attachment(first), attachment(second)], reader)
        result = {}
        worker = threading.Thread(target=lambda: result.update(ec_index.run(*MAIN)))
        worker.start()
        try:
            self.assertTrue(began.wait(2))
            self.assertTrue(ec_index.status(*MAIN)["running"])
            self.assertFalse(ec_index.run(*MAIN)["ok"])
            ec_index.cancel(*MAIN)
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual((result["indexed"], result["pending"], result["running"]), (1, 1, False))
        self.assertEqual(reader.attempts, [first])
        self.assertEqual(ec_index.run(*MAIN)["indexed"], 2)
        self.assertEqual(reader.attempts, [first, second])

    def test_replaced_local_pdf_and_older_index(self):
        local_url, remote_url = PDFS + "local.pdf", PDFS + "remote.pdf"
        path = self.directory / "local.pdf"
        path.write_text("Alice First", encoding="utf-8")
        reader = FakeReader({})
        self.install_documents([attachment(local_url), attachment(remote_url)], reader,
                               {(local_url, "roster.pdf"): path})
        with closing(sqlite3.connect(ec_index.DB_FILE)) as db, db:
            db.execute("""CREATE TABLE documents (
                team_key TEXT, channel_key TEXT, url TEXT, state TEXT, pages TEXT, login_url TEXT,
                PRIMARY KEY (team_key, channel_key, url))""")
            db.executemany("INSERT INTO documents VALUES (?, ?, ?, ?, ?, '')", (
                (*MAIN, local_url, "indexed", '["Old Local Cache"]'),
                (*MAIN, remote_url, "indexed", '["Remote Archive"]'),
            ))

        self.assertEqual(ec_index.status(*MAIN)["indexed"], 2)
        self.assertEqual(ec_index.run(*MAIN)["indexed"], 2)
        self.assertEqual(len(ec_index.search(*MAIN, "Alice First")["results"]), 1)
        self.assertEqual(len(ec_index.search(*MAIN, "Remote Archive")["results"]), 1)
        self.assertEqual(ec_index.search(*MAIN, "Old Local Cache")["results"], [])
        self.assertEqual(ec_pdf_text.extract_pages.call_count, 1)
        self.assertEqual(ec_index.run(*MAIN)["indexed"], 2)
        self.assertEqual(ec_pdf_text.extract_pages.call_count, 1)

        # The file is atomically replaced with the same length and timestamp.
        old = path.stat()
        new = self.directory / "replacement.pdf"
        new.write_text("Bobby Other", encoding="utf-8")
        os.utime(new, ns=(old.st_atime_ns, old.st_mtime_ns))
        new.replace(path)
        self.assertEqual(ec_index.run(*MAIN)["indexed"], 2)
        self.assertEqual(ec_index.search(*MAIN, "Alice First")["results"], [])
        self.assertEqual(len(ec_index.search(*MAIN, "Bobby Other")["results"]), 1)
        self.assertEqual(ec_pdf_text.extract_pages.call_count, 2)
        self.assertEqual(reader.attempts, [])


if __name__ == "__main__":
    unittest.main()
