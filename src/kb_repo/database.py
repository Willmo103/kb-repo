import logging
import sqlite_utils

logger = logging.getLogger(__name__)


def init_repo_db(db: sqlite_utils.Database):
    """Initialize all repository-related tables, indices, triggers, and views in the SQLite database."""
    # Ensure config and DB directories exist (done by Config)

    # 1. repo_paths table
    if "repo_paths" not in db.table_names():
        db["repo_paths"].create(
            {
                "uuid": str,
                "name": str,
                "path": str,
                "created": str,
                "modified": str,
                "tree": str,
                "last_scanned": str,
            },
            pk="path",
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_paths_path ON repo_paths(path);")
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_paths_uuid ON repo_paths(uuid);")

    # 2. repo_files table
    if "repo_files" not in db.table_names():
        db.create_table(
            "repo_files",
            {
                "uuid": str,
                "repo_path": str,
                "file_path": str,
                "relative_path": str,
                "file_name": str,
                "extension": str,
                "size": int,
                "created": str,
                "modified": str,
                "mode": str,
                "last_scanned": str,
            },
            pk=("repo_path", "file_path"),
            foreign_keys=[("repo_path", "repo_paths", "path")],
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_file_meta_path ON repo_files(file_path);")

    # 3. content_versions table for trigger-based history tracking
    if "content_versions" not in db.table_names():
        db.create_table(
            "content_versions",
            {
                "source": str,
                "file_path": str,
                "content": str,
                "content_hash": str,
                "version": int,
            },
            pk=("source", "file_path", "version"),
        )

    # 4. repo_file_contents table (with FTS enabled)
    if "repo_file_contents" not in db.table_names():
        db.create_table(
            "repo_file_contents",
            {
                "uuid": str,
                "repo_path": str,
                "file_path": str,
                "content": str,
                "content_hash": str,
                "version": int,
            },
            pk=("repo_path", "file_path"),
            foreign_keys=[("repo_path", "repo_paths", "path")],
        )
        db["repo_file_contents"].enable_fts(["content"])
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_file_content_hash ON repo_file_contents(content_hash);")
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_file_content_path ON repo_file_contents(file_path);")

        # Triggers
        sql_trigger_update = """
        CREATE TRIGGER IF NOT EXISTS copy_repo_file_to_versions_table_on_hash_change
        AFTER UPDATE OF content_hash ON repo_file_contents
        WHEN NEW.content_hash != OLD.content_hash
        BEGIN
            INSERT INTO content_versions (source, file_path, content, content_hash, version)
            VALUES (OLD.repo_path, OLD.file_path, OLD.content, OLD.content_hash, COALESCE((SELECT MAX(version) FROM content_versions WHERE source = OLD.repo_path AND file_path = OLD.file_path), 0) + 1);
            UPDATE repo_file_contents SET version = COALESCE((SELECT MAX(version) FROM content_versions WHERE source = NEW.repo_path AND file_path = NEW.file_path), 0) + 1 WHERE repo_path = NEW.repo_path AND file_path = NEW.file_path;
        END;
        """
        db.execute(sql_trigger_update)

        sql_trigger_delete = """
        CREATE TRIGGER IF NOT EXISTS delete_repo_file_versions_on_file_delete
        AFTER DELETE ON repo_file_contents
        BEGIN
            DELETE FROM content_versions WHERE source = OLD.repo_path AND file_path = OLD.file_path;
        END;
        """
        db.execute(sql_trigger_delete)

    # 5. repo_file_descriptions / repo_descriptions / repo_tags / repo_file_tags tables
    if "repo_file_descriptions" not in db.table_names():
        db["repo_file_descriptions"].create(
            {
                "content_hash": str,
                "description": str,
                "repo_path": str,
                "file_path": str,
            },
            pk="content_hash",
        )
    if "repo_descriptions" not in db.table_names():
        db["repo_descriptions"].create(
            {
                "repo_uuid": str,
                "repo_path": str,
                "description": str,
            },
            pk="repo_path",
        )
    if "repo_tags" not in db.table_names():
        db["repo_tags"].create({"tag": str}, pk="tag")
    if "repo_file_tags" not in db.table_names():
        db["repo_file_tags"].create({"repo_path": str, "file_path": str, "tag": str})

    # 6. repo_file_neighbors table
    if "repo_file_neighbors" not in db.table_names():
        db["repo_file_neighbors"].create(
            {
                "source_content_hash": str,
                "source_repo_path": str,
                "source_file_path": str,
                "target_content_hash": str,
                "target_repo_path": str,
                "target_file_path": str,
                "similarity_score": float,
                "rank": int,
            },
            pk=("source_content_hash", "target_content_hash"),
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_neighbor_source ON repo_file_neighbors(source_content_hash);")
        db.execute("CREATE INDEX IF NOT EXISTS idx_repo_neighbor_target ON repo_file_neighbors(target_content_hash);")

    # 7. embeddings tables
    if "repo_file_description_embeddings" not in db.table_names():
        db["repo_file_description_embeddings"].create(
            {"repo_path": str, "file_path": str, "embedding": str},
            pk=("repo_path", "file_path"),
        )
    if "repo_file_embeddings" not in db.table_names():
        db["repo_file_embeddings"].create(
            {
                "content_hash": str,
                "repo_path": str,
                "file_path": str,
                "embedding": str,
            },
            pk="content_hash",
        )

    # 8. views
    if "empty_repo_files" not in db.view_names():
        db.create_view("empty_repo_files", "SELECT repo_path, file_path FROM repo_files WHERE size = 0")
    if "large_repo_files" not in db.view_names():
        db.create_view(
            "large_repo_files",
            "SELECT repo_path, file_path FROM repo_files WHERE size > 102400 ORDER BY size DESC",
        )
    if "repos" not in db.view_names():
        db.create_view(
            "repos",
            """
            SELECT
                rp.uuid,
                rp.name,
                rp.path,
                rp.tree,
                rp.created,
                COUNT(rf.file_path) AS files
            FROM repo_paths rp
            LEFT JOIN repo_files rf ON rp.path = rf.repo_path
            GROUP BY rp.uuid, rp.name, rp.path
            """,
        )
    if "repo_master" not in db.view_names():
        db.create_view(
            "repo_master",
            """
            SELECT
                rp.name as repo_name,
                rp.uuid as rp_uuid,
                rc.uuid as rfc_uuid,
                rf.uuid as rf_uuid,
                rf.relative_path,
                rf.created,
                rf.modified,
                rf.file_name,
                rf.extension,
                rf.size,
                rc.content_hash,
                rc.content,
                rc.version,
                fd.description
            FROM repo_files rf
            JOIN repo_paths rp ON rp.path = rf.repo_path
            LEFT JOIN repo_file_contents rc ON rf.repo_path = rc.repo_path and rf.file_path = rc.file_path
            LEFT JOIN repo_file_descriptions fd ON rc.content_hash = fd.content_hash
            WHERE rc.content IS NOT NULL
            """,
        )
    if "repo_scripts" not in db.view_names():
        db.create_view(
            "repo_scripts",
            """
            SELECT * FROM repo_files WHERE (
                file_path LIKE '%.ps1' OR
                file_path LIKE '%.bat' OR
                file_path LIKE '%.cmd' OR
                file_path LIKE '%.sh'
            ) AND (file_path NOT LIKE '%.md.%' AND file_path NOT LIKE '%.md') AND size > 0
            """,
        )
    if "python_scripts" not in db.view_names():
        db.create_view(
            "python_scripts",
            """
            SELECT * FROM repo_file_contents WHERE content LIKE '%# /// script%' AND
            (repo_path NOT LIKE '%.md.%' AND repo_path NOT LIKE '%.md')
            """,
        )
