import ctypes
import json
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

from core import connect, process_page, recheck_page_spelling, require_legacy_editing
from language_tool import language_tool
from marker_backend import marker_backend
from project_worker_lock import project_worker_lock


def set_low_priority() -> None:
    if sys.platform != "win32":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.SetPriorityClass.restype = wintypes.BOOL
    if not kernel.SetPriorityClass(kernel.GetCurrentProcess(), subprocess.IDLE_PRIORITY_CLASS):
        raise ctypes.WinError(ctypes.get_last_error())


def emit(event: str, **fields: object) -> None:
    print("SC_EVENT " + json.dumps({"event": event, **fields}), flush=True)


def main() -> None:
    set_low_priority()
    project = Path(sys.argv[1])
    recheck = len(sys.argv) > 2 and sys.argv[2] == "--recheck-spelling"
    with project_worker_lock(project):
        run_project(project, recheck)


def run_project(project: Path, recheck: bool) -> None:
    from spellchecker import SpellChecker

    emit("loading")
    with connect(project) as db:
        require_legacy_editing(db)
        numbers = [row["number"] for row in db.execute(
            "SELECT number FROM pages WHERE status " + ("= 'complete'" if recheck else "!= 'complete'")
            + " ORDER BY number"
        )]
    if numbers:
        with language_tool() as spelling:
            if recheck:
                for number in numbers:
                    emit("processing", number=number)
                    recheck_page_spelling(project, number, spelling.check)
                    emit("page", number=number)
            else:
                checker = SpellChecker()
                with marker_backend() as manager:
                    for number in numbers:
                        emit("processing", number=number)
                        spelling_error: Exception | None = None

                        def check(text: str) -> list[tuple[int, int, str, str | None]]:
                            nonlocal spelling_error
                            try:
                                return spelling.check(text)
                            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                                spelling_error = exc
                                raise

                        process_page(project, number, checker, manager, check)
                        emit("page", number=number)
                        if spelling_error is not None:
                            raise RuntimeError(f"Local spelling check failed on page {number}: {spelling_error}") \
                                from spelling_error
    emit("done")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit("error", message=f"{type(exc).__name__}: {exc}")
        sys.exit(1)
