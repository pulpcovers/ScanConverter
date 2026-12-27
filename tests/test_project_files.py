import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import core
import project_files


class ProjectFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-project-files-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bundle = self.root / "app"
        self.bundle.mkdir()
        self.directory = self.bundle / "projects"
        workspaces = patch.object(core, "WORKSPACES", self.bundle / "workspaces")
        workspaces.start()
        self.addCleanup(workspaces.stop)
        source = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        self.project = core.create_project(source, core.inspect_source(source), 1, 1, "My Book")

    def test_duplicate_project_names_receive_distinct_files_without_overwriting(self):
        first = project_files.create_project_file(self.project, self.directory)
        first_content = first.read_bytes()
        source = core.ROOT / "test_inputs" / "galaxy-sample.cbz"
        other = core.create_project(source, core.inspect_source(source), 1, 1, "My Book")
        second = project_files.create_project_file(other, self.directory)
        self.assertEqual(first.name, "My Book.scanproject")
        self.assertEqual(second.name, "My Book (2).scanproject")
        self.assertEqual(first.read_bytes(), first_content)
        self.assertEqual(project_files.read_project_file(first), self.project.resolve())
        self.assertEqual(project_files.read_project_file(second), other.resolve())

    def test_creation_does_not_change_book_data_and_paths_survive_moving_app_folder(self):
        database = self.project / "project.sqlite3"
        before = database.read_bytes()
        saved = project_files.create_project_file(self.project, self.directory)
        self.assertEqual(database.read_bytes(), before)
        content = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(content["version"], 1)
        self.assertFalse(Path(content["database"]).is_absolute())
        moved = self.bundle.rename(self.root / "moved-app")
        pointer = moved / "projects" / saved.name
        self.assertEqual(project_files.read_project_file(pointer),
                         moved / "workspaces" / self.project.name)

    def test_invalid_project_files_are_explicit_errors(self):
        self.directory.mkdir()
        pointer = self.directory / "Broken.scanproject"
        for content in (
            "not JSON", "[]", '{"version": 2}', '{"version": true}', '{"version": 1}',
            '{"version": 1, "database": 3}', '{"version": 1, "database": ""}',
            '{"version": 1, "database": "other.sqlite3"}',
        ):
            with self.subTest(content=content):
                pointer.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    project_files.read_project_file(pointer)
        with self.assertRaisesRegex(ValueError, "Select a .scanproject"):
            project_files.read_project_file(self.project / "project.sqlite3")

    def test_missing_database_does_not_create_an_empty_replacement(self):
        pointer = project_files.create_project_file(self.project, self.directory)
        database = self.project / "project.sqlite3"
        database.unlink()
        with self.assertRaisesRegex(ValueError, "database is missing"):
            project_files.read_project_file(pointer)
        self.assertFalse(database.exists())
        with self.assertRaisesRegex(ValueError, "database is missing"):
            project_files.create_project_file(self.project, self.directory)
        self.assertFalse(database.exists())

    def test_failed_pointer_write_cleans_reservation_without_overwriting_existing_file(self):
        first = project_files.create_project_file(self.project, self.directory)
        before = first.read_bytes()
        with patch.object(project_files, "atomic_output", side_effect=OSError("locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                project_files.create_project_file(self.project, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [first])
        self.assertEqual(first.read_bytes(), before)
