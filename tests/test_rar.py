import hashlib
import io
import os
import struct
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import archive_tools
import core


def write_rar(path, entries, version=3, main_flags=0, file_flags=0):
    def vint(value):
        result = bytearray()
        while value >= 128:
            result.append((value & 127) | 128)
            value >>= 7
        result.append(value)
        return bytes(result)

    def block3(kind, flags, body):
        header = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
        return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

    def block5(body):
        header = vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(header)) + header

    if version == 3:
        content = b"Rar!\x1a\x07\x00" + block3(0x73, main_flags, b"\x00" * 6)
        for name, data in entries:
            name = name.encode("utf-8")
            body = core.rarfile.S_FILE_HDR.pack(
                len(data), len(data), 2, zlib.crc32(data), (40 << 25) | (1 << 21) | (1 << 16),
                20, 0x30, len(name), 0x20,
            ) + name
            content += block3(0x74, 0x8000 | 0x200 | file_flags, body) + data
        content += block3(0x7B, 0, b"")
    else:
        content = b"Rar!\x1a\x07\x01\x00" + block5(b"\x01\x00" + vint(main_flags))
        for name, data in entries:
            name = name.encode("utf-8")
            body = (b"\x02" + vint(2 | file_flags) + vint(len(data)) + b"\x04"
                    + vint(len(data)) + b"\x20" + struct.pack("<I", zlib.crc32(data))
                    + b"\x00\x00" + vint(len(name)) + name)
            content += block5(body) + data
        content += block5(b"\x05\x00\x00")
    path.write_bytes(content)
    return path


class ArchiveToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-rar-tools-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_existing_extractor_avoids_any_download(self):
        executable = self.root / "installed" / "7z.exe"
        with patch.object(archive_tools, "find_seven_zip", return_value=executable), \
             patch.object(archive_tools, "download_verified") as download:
            self.assertEqual(archive_tools.ensure_seven_zip(self.root), executable)
        download.assert_not_called()
        self.assertFalse((self.root / "tools").exists())

    def test_download_is_hash_verified_and_size_limited(self):
        data = b"verified executable"
        digest = hashlib.sha256(data).hexdigest()
        with patch.object(archive_tools.urllib.request, "urlopen", return_value=io.BytesIO(data)):
            archive_tools.download_verified("tool.exe", digest, self.root / "valid.exe")
        with patch.object(archive_tools.urllib.request, "urlopen", return_value=io.BytesIO(data)):
            with self.assertRaisesRegex(ValueError, "checksum verification failed"):
                archive_tools.download_verified("tool.exe", "0" * 64, self.root / "invalid.exe")
        with patch.object(archive_tools.urllib.request, "urlopen", return_value=io.BytesIO(data)), \
             patch.object(archive_tools, "DOWNLOAD_LIMIT", 2):
            with self.assertRaisesRegex(ValueError, "size limit"):
                archive_tools.download_verified("tool.exe", digest, self.root / "oversized.exe")
        with patch.object(archive_tools.urllib.request, "urlopen", side_effect=urllib.error.URLError("offline")):
            with self.assertRaisesRegex(ValueError, "Check your connection"):
                archive_tools.download_verified("tool.exe", digest, self.root / "offline.exe")

    def test_portable_bootstrap_is_cached_without_running_installer(self):
        hashes = {name: hashlib.sha256(name.encode()).hexdigest() for name in ("7z.exe", "7z.dll")}

        def download(name, digest, destination):
            destination.write_bytes(b"download")

        def extract(arguments, timeout=30):
            self.assertEqual(Path(arguments[0]).name, "7zr.exe")
            portable = Path(arguments[3][2:])
            portable.mkdir()
            for name in ("7z.exe", "7z.dll", "License.txt"):
                (portable / name).write_bytes(name.encode())
            return subprocess.CompletedProcess(arguments, 0, "", "")

        with patch.object(archive_tools, "find_seven_zip", return_value=None), \
             patch.object(archive_tools.sys, "platform", "win32"), \
             patch.object(archive_tools.platform, "machine", return_value="AMD64"), \
             patch.object(archive_tools, "PORTABLE_HASHES", hashes), \
             patch.object(archive_tools, "supports_rar", return_value=True), \
             patch.object(archive_tools, "download_verified", side_effect=download) as fetch, \
             patch.object(archive_tools, "run_tool", side_effect=extract) as run:
            executable = archive_tools.ensure_seven_zip(self.root)
            self.assertEqual(executable, self.root / "tools" / "7zip" / archive_tools.SEVEN_ZIP_VERSION / "7z.exe")
            self.assertEqual(archive_tools.ensure_seven_zip(self.root), executable)
            self.assertEqual(fetch.call_count, 2)
            run.assert_called_once()
            self.assertTrue((executable.parent / "License.txt").is_file())
            (executable.parent / "License.txt").unlink()
            with self.assertRaisesRegex(ValueError, "missing its license"):
                archive_tools.ensure_seven_zip(self.root)
            (executable.parent / "License.txt").write_text("License")
            executable.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "verification failed"):
                archive_tools.ensure_seven_zip(self.root)
            self.assertEqual([entry.name for entry in executable.parent.parent.iterdir()],
                             [archive_tools.SEVEN_ZIP_VERSION])

    def test_failed_setup_does_not_leave_a_cached_extractor(self):
        with patch.object(archive_tools, "find_seven_zip", return_value=None), \
             patch.object(archive_tools.sys, "platform", "win32"), \
             patch.object(archive_tools.platform, "machine", return_value="AMD64"), \
             patch.object(archive_tools, "download_verified", side_effect=ValueError("checksum failed")):
            with self.assertRaisesRegex(ValueError, "checksum failed"):
                archive_tools.ensure_seven_zip(self.root)
        self.assertEqual(list((self.root / "tools" / "7zip").iterdir()), [])


class RarImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.extractor = archive_tools.find_seven_zip()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-rar-")
        self.root = Path(self.tmp.name)
        self.workspaces = patch.object(core, "WORKSPACES", self.root / "workspaces")
        self.workspaces.start()
        image = io.BytesIO()
        Image.new("RGB", (20, 30), "white").save(image, format="PNG")
        self.image = image.getvalue()

    def tearDown(self):
        self.workspaces.stop()
        self.tmp.cleanup()

    def test_rar3_and_rar5_natural_order_owned_conversion_and_reopen(self):
        if self.extractor is None:
            self.skipTest("An installed RAR-capable 7-Zip is needed for the real extraction check.")
        for version, extension in ((3, ".rar"), (5, ".cbr")):
            with self.subTest(version=version):
                source = write_rar(self.root / f"book{extension}", [
                    ("scans/page10.png", self.image), ("scans/page2.png", self.image), ("notes.txt", b"note"),
                ], version)
                inventory = core.inspect_source(source)
                self.assertEqual(inventory.pages, ["scans/page2.png", "scans/page10.png"])
                self.assertEqual(inventory.ignored, ["notes.txt"])
                project = core.create_project(source, inventory, 2, 2, extractor=self.extractor)
                source.unlink()
                self.assertEqual(core.page_image(project, "scans/page10.png").size, (20, 30))
                with zipfile.ZipFile(project / "source.cbz") as archive:
                    self.assertEqual(archive.namelist(), inventory.pages)
                    self.assertEqual(archive.read("scans/page2.png"), self.image)
                with core.connect(project) as db:
                    self.assertEqual(dict(db.execute("SELECT key, value FROM metadata"))["source_type"], "archive")
                    self.assertEqual([row["number"] for row in db.execute("SELECT * FROM pages")], [2])

    def test_rar_macos_metadata_entries_are_ignored_not_pages(self):
        source = write_rar(self.root / "finder.cbr", [
            ("__MACOSX/book/._001.png", b"\x00\x05\x16\x07"), ("book/._002.png", b"\x00\x05\x16\x07"),
            ("book/001.png", self.image),
        ])
        inventory = core.inspect_source(source)
        self.assertEqual(inventory.pages, ["book/001.png"])
        self.assertEqual(inventory.ignored, ["__MACOSX/book/._001.png", "book/._002.png"])

    def test_unsafe_duplicate_encrypted_and_multipart_rars_are_rejected(self):
        for version in (3, 5):
            for names in (["../page.png"], ["C:/page.png"], ["/page.png"], ["PAGE.png", "page.png"]):
                with self.subTest(version=version, names=names):
                    source = write_rar(self.root / "unsafe.rar", [(name, self.image) for name in names], version)
                    with self.assertRaisesRegex(ValueError, "Unsafe|Duplicate"):
                        core.inspect_source(source)
            source = write_rar(self.root / "multipart.rar", [("page.png", self.image)], version, main_flags=1)
            with self.assertRaisesRegex(ValueError, "Multipart"):
                core.inspect_source(source)
        source = write_rar(self.root / "encrypted.rar", [("page.png", self.image)], file_flags=4)
        with self.assertRaisesRegex(ValueError, "Encrypted"):
            core.inspect_source(source)

    def test_rar_comments_never_launch_an_implicit_extractor(self):
        source = write_rar(self.root / "comments.rar", [("page.png", self.image)])
        original = source.read_bytes()

        def block(kind, flags, body):
            header = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
            return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

        for old_style in (False, True):
            for declared_size in (0, 20):
                with self.subTest(old_style=old_style, declared_size=declared_size):
                    if old_style:
                        comment = block(0x75, 0, struct.pack("<HBBH", declared_size, 20, 0x33, 0) + b"x")
                        main = struct.pack("<BHH", 0x73, 2, 13 + len(comment)) + b"\x00" * 6
                        main = struct.pack("<H", zlib.crc32(main) & 0xFFFF) + main
                        source.write_bytes(original[:7] + main + comment + original[20:])
                    else:
                        body = core.rarfile.S_FILE_HDR.pack(
                            1, declared_size, 2, 0, (40 << 25) | (1 << 21) | (1 << 16),
                            20, 0x33, 3, 0,
                        ) + b"CMT"
                        source.write_bytes(original[:20] + block(0x7A, 0x8000, body) + b"x" + original[20:])
                    with patch.object(core.rarfile, "rar3_decompress",
                                      side_effect=AssertionError("Unexpected implicit extraction")):
                        self.assertEqual(core.inspect_source(source).pages, ["page.png"])

    def test_corruption_limits_and_failed_extraction_are_explicit(self):
        source = write_rar(self.root / "book.rar", [("page.png", self.image)])
        with patch.object(core, "MAX_PAGE_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "size limits"):
                core.inspect_source(source)
        inventory = core.inspect_source(source)
        with patch.object(core.subprocess, "Popen", side_effect=OSError("cannot start")):
            with self.assertRaisesRegex(ValueError, "cannot start"):
                core.create_project(source, inventory, 1, 1, extractor=Path("7z.exe"))
        self.assertEqual(list((self.root / "workspaces").iterdir()), [])
        with patch.object(core, "ensure_seven_zip", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                core.create_project(source, inventory, 1, 1)
        self.assertEqual(list((self.root / "workspaces").iterdir()), [])
        source.write_bytes(b"not an archive")
        with self.assertRaisesRegex(ValueError, "Cannot read RAR"):
            core.inspect_source(source)

    def test_corrupt_page_data_fails_without_a_project_database(self):
        if self.extractor is None:
            self.skipTest("An installed RAR-capable 7-Zip is needed for the real extraction check.")
        source = write_rar(self.root / "corrupt.cbr", [("page.png", self.image)])
        data = source.read_bytes()
        offset = data.index(self.image)
        source.write_bytes(data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1:])
        inventory = core.inspect_source(source)
        with self.assertRaisesRegex(ValueError, "Could not extract RAR page"):
            core.create_project(source, inventory, 1, 1, extractor=self.extractor)
        self.assertEqual(list((self.root / "workspaces").iterdir()), [])

    def test_solid_rar_pages_are_extracted_in_one_pass(self):
        if self.extractor is None:
            self.skipTest("An installed RAR-capable 7-Zip is needed for the real extraction check.")
        pages = [(f"p{number}.png", self.image + bytes([number])) for number in (3, 1, 2)]
        source = write_rar(self.root / "solid.cbr", [pages[0], ("notes.txt", b"note"), *pages[1:]],
                           main_flags=core.rarfile.RAR_MAIN_SOLID)
        inventory = core.inspect_source(source)
        destination = self.root / "owned.cbz"
        with patch.object(core.subprocess, "Popen", wraps=core.subprocess.Popen) as popen:
            core.convert_rar(source, destination, inventory, self.extractor)
        self.assertEqual(popen.call_count, 1)
        with zipfile.ZipFile(destination) as archive:
            self.assertEqual(archive.namelist(), ["p1.png", "p2.png", "p3.png"])
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, dict(pages))
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["owned.cbz", "solid.cbr"])

    def test_misaligned_or_oversized_extractor_output_is_rejected(self):
        class FakeProcess:
            returncode = 0

            def __init__(self, output):
                self.stdout = io.BytesIO(output)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stdout.close()

            def kill(self):
                self.returncode = 1

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        first, second = b"A" * 40, b"B" * 40
        source = write_rar(self.root / "book.rar", [("a.png", first), ("b.png", second)])
        inventory = core.inspect_source(source)
        for output, message in ((second + first, "b.png|a.png.*checksum"), (first + second + b"x", "undeclared")):
            with self.subTest(message=message):
                destination = self.root / "owned.cbz"
                with patch.object(core.subprocess, "Popen", return_value=FakeProcess(output)):
                    with self.assertRaisesRegex(ValueError, message):
                        core.convert_rar(source, destination, inventory, Path("7z.exe"))
                self.assertFalse(destination.exists())
                self.assertEqual([path.name for path in self.root.iterdir()], ["book.rar"])

    def test_cbr_gui_import_uses_owned_cbz_after_source_is_removed(self):
        if self.extractor is None:
            self.skipTest("An installed RAR-capable 7-Zip is needed for the real extraction check.")
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QDialog
        import app
        import whole_book_ui

        application = QApplication.instance() or QApplication([])
        source = write_rar(self.root / "Book.cbr", [("page.png", self.image)], version=5)
        with patch.object(core, "ensure_seven_zip", return_value=self.extractor), \
             patch.object(whole_book_ui, "PROJECTS", self.root / "projects"), \
             patch.object(whole_book_ui.QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
             patch.object(app.Preflight, "exec", return_value=QDialog.DialogCode.Accepted), \
             patch.object(whole_book_ui.QInputDialog, "getText", return_value=("Book", True)):
            window = whole_book_ui.WholeBookWindow()
            window.import_file()
        self.assertIsNotNone(window.project)
        project = window.project
        self.assertFalse(window.image.pixmap().isNull())
        window.close()
        source.unlink()
        reopened = whole_book_ui.WholeBookWindow()
        reopened.load_project(project)
        self.assertFalse(reopened.image.pixmap().isNull())
        reopened.close()
        application.processEvents()
