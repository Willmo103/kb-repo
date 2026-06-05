import logging
import time
from datetime import datetime
from pathlib import Path
import sqlite_utils
from watchfiles import watch, Change

from kb_core.utils import (
    build_tree_string,
    get_uuid,
    hash_content,
    read_file_text,
    should_ignore_path,
)
from kb_core.target_exts import TARGET_EXTENSIONS
from .config import Config

logger = logging.getLogger(__name__)


def find_containing_repo(file_path: Path, db: sqlite_utils.Database) -> Optional[str]:
    """Find the path of a tracked repository containing the given file path."""
    file_path_str = file_path.as_posix()
    repos = db.execute_returning_dicts("SELECT path FROM repo_paths")
    # Order repos by path length descending to match the most specific parent repo first
    sorted_repos = sorted([r["path"] for r in repos], key=len, reverse=True)
    for repo_path in sorted_repos:
        if file_path_str.startswith(repo_path + "/"):
            return repo_path
    return None


def update_file_record(file_path: Path, repo_path_str: str, db: sqlite_utils.Database):
    """Add or update the database record and FTS content for a modified/added file."""
    file_path_str = file_path.as_posix()
    try:
        st = file_path.stat()
    except OSError as exc:
        logger.warning("Failed to stat changed file %s: %s", file_path_str, exc)
        return

    # 1. Update repo_files table
    # Check if file already exists in repo_files
    existing_file = db.execute_returning_dicts(
        "SELECT uuid FROM repo_files WHERE file_path = ? AND repo_path = ? LIMIT 1",
        [file_path_str, repo_path_str]
    )

    modified_time = datetime.fromtimestamp(st.st_mtime).isoformat()
    created_time = datetime.fromtimestamp(st.st_birthtime if hasattr(st, "st_birthtime") else st.st_ctime).isoformat()

    if existing_file:
        file_uuid = existing_file[0]["uuid"]
        db["repo_files"].update(
            [repo_path_str, file_path_str],
            {
                "size": st.st_size,
                "modified": modified_time,
                "mode": oct(st.st_mode),
                "last_scanned": datetime.now().isoformat(),
            }
        )
    else:
        file_uuid = get_uuid()
        db["repo_files"].insert(
            {
                "uuid": file_uuid,
                "repo_path": repo_path_str,
                "file_path": file_path_str,
                "relative_path": file_path.relative_to(Path(repo_path_str)).as_posix(),
                "file_name": file_path.name,
                "extension": file_path.suffix.lower(),
                "size": st.st_size,
                "created": created_time,
                "modified": modified_time,
                "mode": oct(st.st_mode),
                "last_scanned": datetime.now().isoformat(),
            },
            pk=("repo_path", "file_path"),
            replace=True,
        )

    # 2. Update repo_file_contents table
    content = read_file_text(file_path)
    current_hash = hash_content(content)

    existing_content = db.execute_returning_dicts(
        "SELECT uuid, content_hash FROM repo_file_contents WHERE file_path = ? AND repo_path = ? LIMIT 1",
        [file_path_str, repo_path_str]
    )

    if existing_content:
        if existing_content[0]["content_hash"] != current_hash:
            db["repo_file_contents"].update(
                [repo_path_str, file_path_str],
                {
                    "content": content,
                    "content_hash": current_hash,
                }
            )
            logger.info("Updated content for %s", file_path_str)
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
        logger.info("Indexed content for new file %s", file_path_str)


def delete_file_record(file_path: Path, repo_path_str: str, db: sqlite_utils.Database):
    """Delete the database record and FTS content for a deleted file."""
    file_path_str = file_path.as_posix()
    try:
        db["repo_files"].delete([repo_path_str, file_path_str])
        db["repo_file_contents"].delete([repo_path_str, file_path_str])
        logger.info("Deleted database records for %s", file_path_str)
    except Exception as exc:
        logger.error("Failed to delete records for %s: %s", file_path_str, exc)


def rebuild_repo_tree(repo_path_str: str, db: sqlite_utils.Database):
    """Rebuild the ASCII visual tree for the repository after modifications."""
    try:
        files = db.execute_returning_dicts(
            "SELECT relative_path FROM repo_files WHERE repo_path = ?", [repo_path_str]
        )
        all_rel_paths = [f["relative_path"] for f in files]
        tree = build_tree_string(repo_path_str, all_rel_paths)
        db["repo_paths"].update(repo_path_str, {"tree": tree})
    except Exception as exc:
        logger.error("Failed to rebuild tree for repo %s: %s", repo_path_str, exc)


def handle_file_change(change_type: Change, file_path: Path, db: sqlite_utils.Database):
    """Process a watchfiles change event, verifying targets and containment."""
    if file_path.suffix.lower() not in TARGET_EXTENSIONS:
        return
    if should_ignore_path(file_path.resolve()):
        return

    repo_path_str = find_containing_repo(file_path, db)
    if not repo_path_str:
        return

    logger.info("Change detected: %s -> %s (Repo: %s)", change_type.name, file_path, repo_path_str)

    if change_type in (Change.added, Change.modified):
        update_file_record(file_path, repo_path_str, db)
    elif change_type == Change.deleted:
        delete_file_record(file_path, repo_path_str, db)

    rebuild_repo_tree(repo_path_str, db)


def run_watcher():
    """Start the real-time background directory watcher."""
    config = Config()
    db = config.get_db()

    # Initialize DB schema dynamically to be safe
    from .database import init_repo_db
    init_repo_db(db)

    repo_config = config.load_repo_config()
    scan_paths = repo_config.get("scan_paths", [])
    valid_paths = [Path(p) for p in scan_paths if Path(p).is_dir()]

    if not valid_paths:
        logger.warning("No valid scan paths configured for kb-repo watcher. Exiting.")
        print("No valid scan paths configured for kb-repo watcher.")
        return

    logger.info("Starting watchfiles listener on paths: %s", [p.as_posix() for p in valid_paths])
    print(f"Monitoring directories: {[p.as_posix() for p in valid_paths]}")

    try:
        for changes in watch(*valid_paths):
            for change_type, filepath_str in changes:
                try:
                    handle_file_change(change_type, Path(filepath_str), db)
                except Exception as exc:
                    logger.error("Error processing file change for %s: %s", filepath_str, exc)
    except KeyboardInterrupt:
        logger.info("Watcher interrupted by user.")
    except Exception as exc:
        logger.critical("Watcher crashed with critical error: %s", exc)
        raise
