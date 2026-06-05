import json
from pathlib import Path
import pytest
import sqlite_utils

import kb_repo.process
from kb_repo.config import Config
from kb_repo.database import init_repo_db
from kb_repo.process import find_git_repos, scan_and_index_repos


@pytest.fixture(autouse=True)
def mock_should_ignore_path(monkeypatch):
    """Monkeypatch should_ignore_path to prevent skipping system temp folders during tests."""
    from kb_core.utils import should_ignore_path as original_should_ignore
    import tempfile

    temp_dir = Path(tempfile.gettempdir()).resolve()

    def fake_should_ignore(path):
        resolved_path = Path(path).resolve()
        if temp_dir in resolved_path.parents or temp_dir == resolved_path:
            # For testing inside system temp directories, only check standard git/build dirs
            name = resolved_path.name
            if name in (".git", "node_modules", "__pycache__", ".venv", ".obsidian"):
                return True
            if resolved_path.suffix.lower() in (".pyc", ".pyo"):
                return True
            return False
        return original_should_ignore(path)

    monkeypatch.setattr(kb_repo.process, "should_ignore_path", fake_should_ignore)


@pytest.fixture
def temp_kb_dir(tmp_path):
    """Fixture to setup a temporary ~/.kb environment."""
    root = tmp_path / ".kb"
    configs = root / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    return root


def test_config_load_and_save(temp_kb_dir):
    cfg = Config()
    cfg.root = temp_kb_dir
    cfg.configs_dir = temp_kb_dir / "configs"
    cfg.fallback_config_path = temp_kb_dir / "nonexistent_scan_config.json"

    # Test default
    repo_cfg = cfg.load_repo_config()
    assert "scan_paths" in repo_cfg
    assert repo_cfg["scan_paths"] == []

    # Test save and load
    repo_cfg["scan_paths"] = ["/some/path"]
    cfg.save_repo_config(repo_cfg)

    loaded = cfg.load_repo_config()
    assert loaded["scan_paths"] == ["/some/path"]


def test_database_initialization(temp_kb_dir):
    db_path = temp_kb_dir / "kb.db"
    db = sqlite_utils.Database(str(db_path))
    init_repo_db(db)

    # Verify tables
    assert "repo_paths" in db.table_names()
    assert "repo_files" in db.table_names()
    assert "repo_file_contents" in db.table_names()
    assert "content_versions" in db.table_names()

    # Verify views
    assert "repos" in db.view_names()
    assert "repo_master" in db.view_names()


def test_find_git_repos(tmp_path):
    # Setup folders
    repo1 = tmp_path / "repo1"
    repo1.mkdir()
    (repo1 / ".git").mkdir()

    repo2 = tmp_path / "subdir" / "repo2"
    repo2.mkdir(parents=True)
    (repo2 / ".git").mkdir()

    non_repo = tmp_path / "non_repo"
    non_repo.mkdir()

    found = list(find_git_repos(tmp_path))
    found_paths = [p.as_posix() for p in found]

    assert repo1.as_posix() in found_paths
    assert repo2.as_posix() in found_paths
    assert non_repo.as_posix() not in found_paths


def test_scan_and_index_repos(temp_kb_dir, tmp_path):
    # Create test repo
    repo = tmp_path / "my_project"
    repo.mkdir()
    (repo / ".git").mkdir()

    # Create test source files
    py_file = repo / "main.py"
    py_file.write_text("print('hello')", encoding="utf-8")

    ignored_file = repo / "main.pyc"
    ignored_file.write_text("binary", encoding="utf-8")

    db_path = temp_kb_dir / "kb.db"
    db = sqlite_utils.Database(str(db_path))
    init_repo_db(db)

    # Perform scan
    scan_and_index_repos([tmp_path.as_posix()], db)

    # Verify db records
    repos = db.execute_returning_dicts("SELECT * FROM repo_paths")
    assert len(repos) == 1
    assert repos[0]["name"] == "my_project"
    assert repos[0]["path"] == repo.as_posix()
    assert repos[0]["tree"] != ""

    files = db.execute_returning_dicts("SELECT * FROM repo_files")
    assert len(files) == 1
    assert files[0]["file_name"] == "main.py"
    assert files[0]["extension"] == ".py"

    contents = db.execute_returning_dicts("SELECT * FROM repo_file_contents")
    assert len(contents) == 1
    assert contents[0]["content"] == "print('hello')"
    assert contents[0]["version"] == 1

    # Test trigger updating content and creating a version
    py_file.write_text("print('hello world')", encoding="utf-8")
    scan_and_index_repos([tmp_path.as_posix()], db)

    updated_contents = db.execute_returning_dicts("SELECT * FROM repo_file_contents")
    assert len(updated_contents) == 1
    assert updated_contents[0]["content"] == "print('hello world')"
    assert updated_contents[0]["version"] == 2

    versions = db.execute_returning_dicts("SELECT * FROM content_versions")
    assert len(versions) == 1
    assert versions[0]["content"] == "print('hello')"
    assert versions[0]["version"] == 1
