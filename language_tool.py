"""Project-owned, offline LanguageTool spelling server."""

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from typing import Generator

from core import ROOT, splits_apostrophe_word
from marker_backend import server_job


def utf16_span(text: str, offset: int, length: int) -> tuple[int, int]:
    encoded = text.encode("utf-16-le")
    start, end = offset * 2, (offset + length) * 2
    if offset < 0 or length <= 0 or end > len(encoded):
        raise ValueError("LanguageTool returned an invalid text span.")
    try:
        before = encoded[:start].decode("utf-16-le")
        selected = encoded[start:end].decode("utf-16-le")
    except UnicodeDecodeError as exc:
        raise ValueError("LanguageTool returned a span inside a Unicode character.") from exc
    return len(before), len(before) + len(selected)


class LanguageTool:
    def __init__(self, port: int, process: subprocess.Popen) -> None:
        self.port = port
        self.process = process

    def check(self, text: str) -> list[tuple[int, int, str, str | None]]:
        if self.process.poll() is not None:
            raise RuntimeError(f"Local LanguageTool exited with code {self.process.returncode}.")
        if not text.strip():
            return []
        body = urllib.parse.urlencode({"text": text, "language": "en-US"}).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            connection.request("POST", "/v2/check", body, {
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            })
            response = connection.getresponse()
            payload = response.read()
            if response.status != 200:
                raise RuntimeError(f"Local LanguageTool returned HTTP {response.status}: "
                                   f"{payload.decode('utf-8', errors='replace')[:500]}")
        except http.client.HTTPException as exc:
            raise RuntimeError(f"Local LanguageTool connection failed: {exc}") from exc
        finally:
            connection.close()
        try:
            data = json.loads(payload)
            matches = data["matches"]
            proposals: list[tuple[int, int, str, str | None]] = []
            for match in matches:
                if match["rule"]["issueType"] != "misspelling":
                    continue
                start, end = utf16_span(text, match["offset"], match["length"])
                context = match["context"]
                context_start, context_end = utf16_span(
                    context["text"], context["offset"], context["length"]
                )
                original = text[start:end]
                if original != context["text"][context_start:context_end]:
                    raise ValueError("LanguageTool returned inconsistent text spans.")
                if splits_apostrophe_word(text, start, end):
                    continue
                replacements = [item["value"] for item in match["replacements"]
                                if item["value"] and item["value"] != original]
                proposals.append((start, end, original, replacements[0] if replacements else None))
            return proposals
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Local LanguageTool returned an invalid response.") from exc


@contextmanager
def language_tool() -> Generator[LanguageTool, None, None]:
    if os.name != "nt":
        raise RuntimeError("The local LanguageTool server is currently configured for Windows only.")
    directory = ROOT / "tools" / "LanguageTool-6.6"
    java_candidates = list((ROOT / "tools" / "java").glob("*/bin/java.exe"))
    if len(java_candidates) != 1 or not (directory / "languagetool-server.jar").is_file():
        raise RuntimeError("Local LanguageTool or its Java runtime is missing. See README for setup.")
    scratch = ROOT / "tools" / "languagetool-cache"
    scratch.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", dir=scratch) as log:
        process = subprocess.Popen([
            str(java_candidates[0]), "-Duser.home=" + str(scratch),
            "-Djava.io.tmpdir=" + str(scratch), "-Xmx1500m", "-cp", "languagetool-server.jar",
            "org.languagetool.server.HTTPServer", "--port", str(port),
        ], cwd=directory, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS)
        try:
            with server_job(process):
                tool = LanguageTool(port, process)
                deadline = time.monotonic() + 120
                while True:
                    if process.poll() is not None:
                        log.flush()
                        log.seek(0)
                        raise RuntimeError(f"Local LanguageTool exited with code {process.returncode}: "
                                           f"{log.read()[-2000:]}")
                    try:
                        proposals = tool.check("This is teh text.")
                        if not any(original == "teh" for _, _, original, _ in proposals):
                            raise RuntimeError("Local LanguageTool failed its startup check.")
                        break
                    except (ConnectionRefusedError, ConnectionResetError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Local LanguageTool did not start within 120 seconds.")
                        time.sleep(0.5)
                yield tool
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
