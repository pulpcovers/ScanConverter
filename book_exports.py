import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pypandoc

from core import atomic_output, save_book_markdown


def export_book(project: Path, destination: Path, format: str) -> Path:
    if format not in {"md", "docx", "odt"} or destination.suffix.casefold() != "." + format:
        raise ValueError("Choose an MD, DOCX, or ODT filename matching the export format.")
    snapshot = save_book_markdown(project)
    if snapshot is None:
        raise ValueError("Complete all selected pages before exporting the book.")
    markdown, _ = snapshot
    with atomic_output(destination) as temporary:
        if format == "md":
            temporary.write_text(markdown, encoding="utf-8", newline="\n")
        else:
            try:
                converter = pypandoc.get_pandoc_path()
                with tempfile.TemporaryDirectory(dir=project, prefix=".convert-") as directory:
                    environment = dict(os.environ, TMP=directory, TEMP=directory, TMPDIR=directory)
                    result = subprocess.run(
                        [converter, "--sandbox", "--fail-if-warnings",
                         "--from=commonmark_x-smart-yaml_metadata_block-raw_html-raw_attribute",
                         f"--to={format}", "--standalone", f"--output={temporary.resolve()}"],
                        input=markdown, text=True, encoding="utf-8", errors="strict",
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                        cwd=project, env=environment,
                        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f"Could not convert the book to {format.upper()}: {exc}") from exc
            if result.returncode != 0:
                raise ValueError(f"{format.upper()} conversion failed: {result.stderr[-4000:].strip()}")
    return destination
