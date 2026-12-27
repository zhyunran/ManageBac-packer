"""Run an isolated EC PDF regression using native Windows OCR and synthetic names."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import download, ec_index, ec_pdf_text, teams_crawl, teams_files
from widget import Api


def _synthetic_image(path: Path) -> None:
    script = r"""
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Drawing
    $bitmap = [Drawing.Bitmap]::new(1200, 360)
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    $font = [Drawing.Font]::new('Arial', 76, [Drawing.FontStyle]::Regular, [Drawing.GraphicsUnit]::Pixel)
    try {
        $graphics.Clear([Drawing.Color]::White)
        $graphics.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
        $graphics.DrawString('Morgan Willow', $font, [Drawing.Brushes]::Black, 38, 73)
        $bitmap.Save($env:MBPK_EC_TEST_IMAGE, [Drawing.Imaging.ImageFormat]::Jpeg)
    } finally {
        $font.Dispose()
        $graphics.Dispose()
        $bitmap.Dispose()
    }
    """
    command = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                   env={**os.environ, "MBPK_EC_TEST_IMAGE": str(path)}, check=True,
                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)


def _fixture(path: Path, image: Path) -> None:
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    fonts = DictionaryObject({NameObject("/F1"): font})

    def add_page(contents: bytes, resources: DictionaryObject) -> None:
        page = writer.add_blank_page(612, 792)
        stream = DecodedStreamObject()
        stream.set_data(contents)
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = resources

    add_page(b"BT /F1 17 Tf 48 660 Td (Casey Pine) Tj ET", DictionaryObject({NameObject("/Font"): fonts}))
    writer.add_blank_page(612, 792)

    raster = DecodedStreamObject()
    raster.set_data(image.read_bytes())
    raster.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                   NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/Filter"): NameObject("/DCTDecode"),
                   NameObject("/Width"): NumberObject(1200), NameObject("/Height"): NumberObject(360),
                   NameObject("/BitsPerComponent"): NumberObject(8)})
    resources = DictionaryObject({NameObject("/Font"): fonts, NameObject("/XObject"): DictionaryObject({
        NameObject("/Im"): writer._add_object(raster)})})
    add_page(b"q 532 0 0 160 40 450 cm /Im Do Q", resources)
    add_page(b"BT /F1 11 Tf 48 680 Td (Club) Tj ET q 532 0 0 160 40 450 cm /Im Do Q", resources)
    writer.write(path)


def _check_index_through_api(pdf: Path, scratch: Path) -> None:
    url = "https://fixture.sharepoint.com/sites/ec/roster.pdf"
    name = "合成 名单.pdf"
    scope = ("id:team", "id:ec")
    archive = {"teams": [{"id": "team", "channels": [{
        "id": "ec", "name": "English Corner Roster",
        "posts": [{"time": "2026-11-24", "attachments": [{"url": url, "name": name}]}],
    }]}]}
    with (
        patch.object(download, "download_root", return_value=scratch),
        patch.object(teams_crawl, "load", return_value=archive),
        patch.object(ec_index, "DB_FILE", scratch / "ec-index.sqlite3"),
        patch.object(teams_files, "_connect_download_browser", side_effect=AssertionError("expected local PDF")),
    ):
        local = teams_files.attachment_path(url, name)
        local.parent.mkdir()
        local.write_bytes(pdf.read_bytes())
        api = Api()
        assert api.ec_pdf_status(*scope)["pending"] == 1
        indexed = api.ec_pdf_index(*scope)
        assert indexed["indexed"] == 1 and indexed["failed"] == 0, indexed
        for query, page in (("cAsEy PINe", 1), ("mOrgan willOW", 3)):
            result = api.ec_pdf_search(*scope, query)
            assert result["ok"] and len(result["results"]) == 1, result
            match = result["results"][0]
            assert (match["url"], match["page"]) == (url, page), match


def main() -> None:
    if os.name != "nt":
        raise SystemExit("Windows is required for the native OCR regression")
    with TemporaryDirectory(prefix="mbpk-ec-ocr-") as temp:
        scratch = Path(temp)
        image = scratch / "scan.jpg"
        _synthetic_image(image)
        pdf = scratch / "合成 名单.pdf"
        _fixture(pdf, image)

        with patch.object(ec_pdf_text, "_windows_ocr", return_value=({}, "fixture error")) as no_ocr:
            partial = ec_pdf_text.extract_pages(pdf)
        no_ocr.assert_called_once_with(pdf, [2, 3])
        assert partial == {"pages": ["Casey Pine", "", "", "Club"],
                           "ocr_pages": 0, "unreadable_pages": 2}, partial

        result = ec_pdf_text.extract_pages(pdf)
        assert result["pages"][0:2] == ["Casey Pine", ""], result
        assert len(result["pages"]) == 4, result
        assert all("morgan willow" in page.casefold() for page in result["pages"][2:]), result
        assert "Club" in result["pages"][3], result
        assert result["ocr_pages"] == 2 and result["unreadable_pages"] == 0, result
        _check_index_through_api(pdf, scratch)

        invalid = scratch / "invalid.pdf"
        invalid.write_bytes(b"not a PDF")
        assert ec_pdf_text.extract_pages(invalid).get("error")
    print("[OK] EC PDF text layer, native OCR, mixed and blank pages, partial results and case-insensitive API search")


if __name__ == "__main__":
    main()
