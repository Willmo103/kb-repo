import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

import sqlite_utils
from kb_core.utils import (
    build_tree_string,
    get_uuid,
    hash_content,
    read_file_text,
    should_ignore_path,
)
from kb_core.target_exts import TARGET_EXTENSIONS
from kb_core.skip_dirs import SKIP_DIRS
from kb_core.skip_exts import SKIP_EXTENSIONS

logger = logging.getLogger(__name__)


def find_git_repos(root: Path) -> Iterable[Path]:
    """Yield parent directories of any .git folder found under root.

    Uses os.scandir for speed and skips directories named in SKIP_DIRS.
    """
    try:
        for entry in os.scandir(root):
            p = Path(entry.path)
            if not entry.is_dir(follow_symlinks=False):
                continue
            if should_ignore_path(p.resolve()):
                continue
            if (p / ".git").is_dir():
                yield p
                continue  # skip scanning inside a repo
            yield from find_git_repos(p)
    except (PermissionError, FileNotFoundError) as exc:
        logger.warning("Error accessing path %s: %s", root, exc)


def record_needs_update(file_path: str, repo_path: str, db: sqlite_utils.Database) -> bool:
    """Check if the record for file_path needs to be updated based on modification time."""
    sql = "SELECT modified FROM repo_files WHERE file_path = ? AND repo_path = ? LIMIT 1"
    result = db.execute_returning_dicts(sql, [file_path, repo_path])
    if not result:
        return True
    try:
        existing_modified = datetime.fromtimestamp(Path(file_path).stat().st_mtime)
        db_modified = datetime.fromisoformat(result[0]["modified"])
        return existing_modified > db_modified
    except OSError:
        return False


def discover_files(repo_path: Path, db: sqlite_utils.Database) -> list[dict]:
    """Return a list of dicts containing file metadata for repo_path."""
    records = []
    repo_path_str = repo_path.as_posix()
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if ".git" in dirs:
            dirs.remove(".git")
        if ".obsidian" in dirs:
            dirs.remove(".obsidian")

        for name in files:
            fp = Path(root) / name
            if fp.suffix.lower() not in TARGET_EXTENSIONS:
                continue
            if should_ignore_path(fp.resolve()):
                continue

            file_path_str = fp.as_posix()
            try:
                st = fp.stat()
            except OSError as exc:
                logger.warning("stat failed for %s: %s", fp, exc)
                continue

            # Check if record needs update
            if not record_needs_update(file_path_str, repo_path_str, db):
                continue

            records.append(
                {
                    "uuid": get_uuid(),
                    "repo_path": repo_path_str,
                    "file_path": file_path_str,
                    "relative_path": fp.relative_to(repo_path).as_posix(),
                    "file_name": name,
                    "extension": fp.suffix.lower(),
                    "size": st.st_size,
                    "created": datetime.fromtimestamp(st.st_birthtime if hasattr(st, "st_birthtime") else st.st_ctime).isoformat(),
                    "modified": datetime.fromtimestamp(st.st_mtime).isoformat(),
                    "mode": oct(st.st_mode),
                    "last_scanned": datetime.now().isoformat(),
                }
            )
    return records


def scan_and_index_repos(scan_paths: list[str], db: sqlite_utils.Database, dry_run: bool = False) -> int:
    """Find local Git repositories, record their metadata, scan files, and import contents."""
    start_time = time.time()
    logger.info("Starting scan_and_index_repos, dry_run=%s", dry_run)

    # 1. Discover repo paths
    discovered_repos: list[Path] = []
    for path_str in scan_paths:
        p = Path(path_str)
        if not p.is_dir():
            logger.warning("Scan path is not a directory: %s", path_str)
            continue
        discovered_repos.extend(find_git_repos(p))

    logger.info("Found %d repository paths on disk", len(discovered_repos))
    if dry_run:
        print(f"Dry-run: Discovered {len(discovered_repos)} repositories.")
        return len(discovered_repos)

    # 2. Store repo paths metadata
    for repo in discovered_repos:
        repo_path_str = repo.as_posix()
        try:
            st = repo.stat()
        except OSError:
            continue

        existing = db.execute_returning_dicts("SELECT * FROM repo_paths WHERE path = ?", [repo_path_str])
        modified_time = datetime.fromtimestamp(st.st_mtime).isoformat()
        if existing:
            db["repo_paths"].update(
                repo_path_str,
                {
                    "last_scanned": datetime.now().isoformat(),
                    "modified": modified_time,
                }
            )
        else:
            db["repo_paths"].insert(
                {
                    "uuid": get_uuid(),
                    "name": repo.name,
                    "path": repo_path_str,
                    "created": datetime.fromtimestamp(st.st_birthtime if hasattr(st, "st_birthtime") else st.st_ctime).isoformat(),
                    "modified": modified_time,
                    "tree": "",
                    "last_scanned": datetime.now().isoformat(),
                },
                pk="path",
                replace=True,
            )

    # 3. Scan and store file metadata, building trees
    all_file_records = []
    for repo in discovered_repos:
        repo_path_str = repo.as_posix()
        files = discover_files(repo, db)

        # Generate and save ASCII tree string
        # Fetch all relative paths of files currently in DB plus new ones
        existing_files = db.execute_returning_dicts("SELECT relative_path FROM repo_files WHERE repo_path = ?", [repo_path_str])
        all_rel_paths = list(set([f["relative_path"] for f in existing_files] + [f["relative_path"] for f in files]))
        tree = build_tree_string(repo_path_str, all_rel_paths)
        db["repo_paths"].update(repo_path_str, {"tree": tree})

        all_file_records.extend(files)
        logger.info("Scanned repo %s, found %d modified/new files", repo_path_str, len(files))

    if all_file_records:
        db["repo_files"].insert_all(all_file_records, replace=True)
        logger.info("Stored %d file metadata records", len(all_file_records))
        print(f"Stored {len(all_file_records)} file metadata records.")

    # 4. Import file contents for files with missing or updated contents
    # Query files in repo_files that do not have matching contents in repo_file_contents
    query = """
        SELECT rf.repo_path, rf.file_path
        FROM repo_files rf
        LEFT JOIN repo_file_contents fc ON fc.file_path = rf.file_path AND fc.repo_path = rf.repo_path
        WHERE fc.content_hash IS NULL;
    """
    missing_contents = db.execute_returning_dicts(query)
    
    # Combine missing files and files that were modified/added in this scan run
    to_import_set = {(row["repo_path"], row["file_path"]) for row in missing_contents}
    for rf in all_file_records:
        to_import_set.add((rf["repo_path"], rf["file_path"]))

    logger.info("Found %d files needing content import/update", len(to_import_set))

    content_inserts = 0
    for repo_path_str, file_path_str in to_import_set:
        fp = Path(file_path_str)
        if not fp.is_file():
            continue

        content = read_file_text(fp)
        current_hash = hash_content(content)

        # Check update necessity
        existing = db.execute_returning_dicts(
            "SELECT uuid, content_hash FROM repo_file_contents WHERE file_path = ? AND repo_path = ? LIMIT 1",
            [file_path_str, repo_path_str]
        )
        if existing:
            if existing[0]["content_hash"] != current_hash:
                db["repo_file_contents"].update(
                    [repo_path_str, file_path_str],
                    {
                        "content": content,
                        "content_hash": current_hash,
                    }
                )
                content_inserts += 1
        else:
            db["repo_file_contents"].insert(
                {
                    "uuid": get_uuid(),
                    "repo_path": repo_path_str,
                    "file_path": file_path_str,
                    "content": content,
                    "content_hash": current_hash,
                    "version": 1,
                },
                replace=True,
            )
            content_inserts += 1

    logger.info("Successfully imported %d file contents in %.2f seconds", content_inserts, time.time() - start_time)
    print(f"Imported/updated {content_inserts} file contents.")
    return len(discovered_repos)
