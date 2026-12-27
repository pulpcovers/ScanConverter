import contextlib
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import core
import marker_backend
import worker
from surya.inference.schema import BatchOutputItem


class WorkerTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "The Marker server runs on Windows.")
    def test_marker_server_starts_low_priority_without_a_console_window(self):
        with (patch.object(Path, "is_file", return_value=True),
              patch.object(Path, "mkdir"),
              patch.dict(os.environ),
              patch.object(subprocess, "Popen", side_effect=RuntimeError("launch intercepted")) as launch):
            with self.assertRaisesRegex(RuntimeError, "launch intercepted"):
                with marker_backend.marker_backend():
                    pass
        self.assertEqual(launch.call_args.kwargs["creationflags"],
                         subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS)

    @unittest.skipUnless(os.name == "nt", "Windows process priorities are required.")
    def test_worker_actually_lowers_its_process_priority(self):
        script = (
            "import ctypes, worker; from ctypes import wintypes; "
            "worker.set_low_priority(); "
            "kernel = ctypes.WinDLL('kernel32', use_last_error=True); "
            "kernel.GetCurrentProcess.restype = wintypes.HANDLE; "
            "kernel.GetPriorityClass.argtypes = [wintypes.HANDLE]; "
            "kernel.GetPriorityClass.restype = wintypes.DWORD; "
            "print(kernel.GetPriorityClass(kernel.GetCurrentProcess()))"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=core.ROOT, capture_output=True, text=True,
            check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(int(result.stdout.strip()), subprocess.IDLE_PRIORITY_CLASS)

    @unittest.skipUnless(os.name == "nt", "Windows process priorities are required.")
    def test_priority_failure_is_reported(self):
        with (patch.object(worker.ctypes, "WinDLL") as dll,
              patch.object(worker.ctypes, "WinError", return_value=OSError("priority failed"))):
            dll.return_value.SetPriorityClass.return_value = 0
            with self.assertRaisesRegex(OSError, "priority failed"):
                worker.set_low_priority()

    def test_furniture_alignment_requires_deletions_only(self):
        full = "Header\n\n# 1\n\nBody\n\n5"
        clean = "# 1\n\nBody"
        ranges = marker_backend.furniture_ranges(full, clean)
        self.assertEqual([full[start:end] for start, end in ranges], ["Header\n\n", "\n\n5"])
        self.assertEqual(marker_backend.furniture_ranges(clean, clean), ())
        with self.assertRaisesRegex(ValueError, "safely align"):
            marker_backend.furniture_ranges(full, "# 1\n\nChanged body")

    def test_incomplete_or_truncated_inference_fails(self):
        ok = BatchOutputItem(raw="text", token_count=4, error=False, finish_reason="stop")
        capped = BatchOutputItem(raw="partial", token_count=4, error=False, finish_reason="length")
        failed = BatchOutputItem(raw="", token_count=0, error=True)
        marker_backend.validate_responses([ok], 1)
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            marker_backend.validate_responses([], 1)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            marker_backend.validate_responses([failed], 1)
        with self.assertRaisesRegex(RuntimeError, "truncated"):
            marker_backend.validate_responses([capped], 1)

    def test_worker_processes_and_resumes_with_marker_backend(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-worker-") as directory:
            root = Path(directory)
            with patch.object(core, "WORKSPACES", root / "workspaces"):
                inventory = core.inspect_archive(fixture)
                project = core.create_project(fixture, inventory, 1, 2)
            calls = []

            def recognize(image, project_path):
                calls.append(project_path)
                return core.OcrResult(markdown="A *page* of text.", raw="raw model output")

            backend = types.SimpleNamespace(recognize=recognize)
            spelling = types.SimpleNamespace(check=lambda text: [])
            output = io.StringIO()
            with (patch.object(sys, "argv", ["worker.py", str(project)]),
                  patch.object(worker, "set_low_priority") as priority,
                  patch.object(worker, "language_tool", return_value=contextlib.nullcontext(spelling)) as lint,
                  patch.object(worker, "marker_backend", return_value=contextlib.nullcontext(backend)) as create,
                  contextlib.redirect_stdout(output)):
                worker.main()
                worker.main()
                create.assert_called_once()
                lint.assert_called_once()
                self.assertEqual(priority.call_count, 2)
            with core.connect(project) as db:
                pages = db.execute("SELECT status, raw_response, raw_text FROM pages ORDER BY number").fetchall()
            self.assertEqual(len(calls), 2)
            self.assertEqual([page["status"] for page in pages], ["complete", "complete"])
            self.assertEqual(pages[0]["raw_response"], "raw model output")
            self.assertIn("*page*", pages[0]["raw_text"])
            self.assertIn('"event": "done"', output.getvalue())

    def test_worker_stops_after_spelling_server_failure(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-worker-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 2)
            calls = []
            def recognize(*args):
                calls.append(1)
                return core.OcrResult("text", "raw")
            def fail(text):
                raise RuntimeError("checker stopped")
            with (patch.object(sys, "argv", ["worker.py", str(project)]),
                  patch.object(worker, "set_low_priority"),
                  patch.object(worker, "language_tool",
                               return_value=contextlib.nullcontext(types.SimpleNamespace(check=fail))),
                  patch.object(worker, "marker_backend", return_value=contextlib.nullcontext(
                      types.SimpleNamespace(recognize=recognize))),
                  contextlib.redirect_stdout(io.StringIO())):
                with self.assertRaisesRegex(RuntimeError, "checker stopped"):
                    worker.main()
            self.assertEqual(len(calls), 1)
            with core.connect(project) as db:
                pages = db.execute("SELECT status, error FROM pages ORDER BY number").fetchall()
            self.assertEqual([page["status"] for page in pages], ["failed", "pending"])
            self.assertIn("checker stopped", pages[0]["error"])

    @unittest.skipUnless(
        os.name == "nt"
        and (core.ROOT / "tools" / "LanguageTool-6.6" / "languagetool-server.jar").is_file()
        and list((core.ROOT / "tools" / "java").glob("*/bin/java.exe")),
        "The local LanguageTool and Java runtime are required.",
    )
    def test_actual_languagetool_rechecks_saved_ocr_without_marker(self):
        fixture = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-languagetool-") as directory:
            with patch.object(core, "WORKSPACES", Path(directory)):
                project = core.create_project(fixture, core.inspect_archive(fixture), 1, 1)
            raw = "😀 teh Cilgamesh walked."
            core.process_page(project, 1, core.SpellChecker(), types.SimpleNamespace(
                recognize=lambda *args: core.OcrResult(raw, "saved response")))
            result = subprocess.run(
                [sys.executable, str(core.ROOT / "worker.py"), str(project), "--recheck-spelling"],
                cwd=core.ROOT, capture_output=True, text=True, timeout=180,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('"event": "done"', result.stdout)
            with core.connect(project) as db:
                page = db.execute("SELECT raw_text, raw_response FROM pages").fetchone()
                suggestions = db.execute("SELECT * FROM suggestions ORDER BY start").fetchall()
            self.assertEqual((page["raw_text"], page["raw_response"]), (raw, "saved response"))
            self.assertEqual([(item["original"], item["replacement"]) for item in suggestions],
                             [("teh", "the"), ("Cilgamesh", "Gilgamesh")])
            self.assertTrue(all(raw[item["start"]:item["end"]] == item["original"] for item in suggestions))


if __name__ == "__main__":
    unittest.main()
