import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from core import ROOT, atomic_output, safe_project_filename

PROJECTS = ROOT / "projects"
PROJECT_EXTENSION = ".scanproject"


def create_project_file(project: Path, directory: Path) -> Path:
    database = (project / "project.sqlite3").resolve()
    if not database.is_file():
        raise ValueError(f"The project database is missing: {database}")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        name = db.execute("SELECT value FROM metadata WHERE key = 'project_name'").fetchone()
    if name is None or not isinstance(name[0], str) or not name[0].strip():
        raise ValueError("The project database has no project name.")
    stem = safe_project_filename(name[0], max_length=48)
    directory = directory.resolve()
    reference = (os.path.relpath(database, directory) if database.drive == directory.drive else str(database))
    content = json.dumps({"version": 1, "database": reference}, indent=2) + "\n"
    directory.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        suffix = "" if number == 1 else f" ({number})"
        destination = directory / f"{stem}{suffix}{PROJECT_EXTENSION}"
        try:
            # Reserve the name exclusively so simultaneous imports cannot overwrite it.
            with destination.open("x", encoding="utf-8"):
                pass
        except FileExistsError:
            number += 1
            continue
        try:
            with atomic_output(destination) as temporary:
                temporary.write_text(content, encoding="utf-8", newline="\n")
        except OSError:
            destination.unlink()
            raise
        return destination


def read_project_file(filename: Path) -> Path:
    if filename.suffix.casefold() != PROJECT_EXTENSION:
        raise ValueError(f"Select a {PROJECT_EXTENSION} project file.")
    try:
        data = json.loads(filename.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"Invalid project file {filename.name}: {exc}") from exc
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1):
        raise ValueError("Invalid or unsupported project file version.")
    reference = data.get("database")
    if not isinstance(reference, str) or not reference.strip() or "\x00" in reference:
        raise ValueError("The project file must contain a database path.")
    database = (filename.resolve().parent / reference).resolve()
    if database.name.casefold() != "project.sqlite3":
        raise ValueError("The project file must point to a project.sqlite3 database.")
    if not database.is_file():
        raise ValueError(f"The project database is missing: {database}\nUpdate the project file if it was moved.")
    return database.parent
