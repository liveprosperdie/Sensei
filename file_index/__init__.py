"""
file_index — High-performance local file indexing and search subsystem for Akira.
"""

import os
import time
import threading
from typing import Optional, Dict, Any, Callable

from .config import (
    IndexScopeConfig,
    resolve_saved_location,
    save_index_location,
    recommend_default_location,
    get_available_drives
)
from .db import (
    get_connection,
    init_schema,
    enable_ntfs_compression,
    maybe_vacuum_database,
    get_index_size_bytes,
    _db_lock
)
from .scanner import (
    initial_scan,
    scan_directory_tree,
    rescan_changed_files,
    export_directory_map,
    export_drives_map_to_downloads,
    load_drive_map,
    lookup_in_drive_map
)
from .watcher import IndexWatcher
from .content_extractor import ContentExtractionWorker
from .search import search_files as _search_files

_active_db_path: Optional[str] = None
_active_watcher: Optional[IndexWatcher] = None
_active_extractor: Optional[ContentExtractionWorker] = None
_active_roots: Optional[list[str]] = None
_manual_pause: Optional[bool] = None
_rescan_lock = threading.Lock()
_init_lock = threading.Lock()


def is_indexing_paused() -> bool:
    """True when background indexing is paused (manual pause or LIGHT load mode).

    Read-only searches via search_files() remain active even while paused.
    """
    if _manual_pause is not None:
        return _manual_pause
    try:
        import load_mode
        return load_mode.is_light()
    except Exception:
        return False


def set_indexing_paused(paused: Optional[bool]) -> bool:
    """Explicitly pause (True), unpause (False), or follow load_mode (None)."""
    global _manual_pause
    was_paused = is_indexing_paused()
    _manual_pause = paused
    now_paused = is_indexing_paused()
    if was_paused and not now_paused:
        rescan_after_resume(background=True)
    return now_paused


def rescan_after_resume(
    db_path: Optional[str] = None,
    roots: Optional[list[str]] = None,
    background: bool = True,
) -> Optional[dict[str, Any]]:
    """Rescan watched folders for files created/modified/deleted while indexing was paused."""
    target_db = db_path or _active_db_path
    if not target_db or not os.path.exists(target_db):
        return None
    target_roots = roots if roots is not None else (_active_roots or (list(_active_watcher.roots) if _active_watcher and _active_watcher.roots else None))

    def _run() -> dict[str, Any]:
        with _rescan_lock:
            stats = rescan_changed_files(
                target_db,
                roots=target_roots,
                pause_check_fn=is_indexing_paused,
            )
            print(f"[file_index] Post-pause rescan finished: {stats}")
            return stats

    if background:
        threading.Thread(target=_run, daemon=True, name="AkiraIndexResumeRescan").start()
        return None
    return _run()


def _on_load_mode_change_index(old_mode: str, new_mode: str) -> None:
    if new_mode == "light":
        print("[file_index] Load mode LIGHT: pausing background indexing (searches still work).")
    elif new_mode == "heavy":
        print("[file_index] Load mode HEAVY: resuming background indexing and rescanning changed files.")
        if _active_watcher is not None or _active_roots is not None:
            rescan_after_resume(background=True)


try:
    import load_mode as _lm_idx
    _lm_idx.register_listener(_on_load_mode_change_index)
except Exception:
    pass


def get_active_db_path() -> Optional[str]:
    global _active_db_path
    if not _active_db_path:
        path, _, _ = resolve_saved_location()
        _active_db_path = path
    return _active_db_path


def init_file_index(
    background: bool = True,
    prompt_callback: Optional[Callable[[str, str], str]] = None
) -> str:
    """
    Initialize index location, resolve drive changes, run one-time scan if fresh,
    start real-time watcher, start background content worker, and schedule VACUUM.
    """
    global _active_db_path, _active_watcher, _active_extractor

    with _init_lock:
        resolved_path, last_known, reason = resolve_saved_location()

        if not resolved_path:
            # Missing or first run — prompt user or choose recommended default
            suggested_path, is_single_drive = recommend_default_location()
            if prompt_callback:
                chosen_path = prompt_callback(last_known or suggested_path, reason or "")
            else:
                chosen_path = suggested_path

            save_index_location(chosen_path)
            resolved_path = chosen_path
            print(f"[file_index] Initialized search index at: {resolved_path}")

        _active_db_path = resolved_path
        index_dir = os.path.dirname(resolved_path)

        # Enable NTFS transparent compression on the index folder
        enable_ntfs_compression(index_dir)

        conn = get_connection(resolved_path)
        init_schema(conn)

        # Check if weekly VACUUM is due
        maybe_vacuum_database(conn)

        # Check if initial scan has ever run
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM index_meta WHERE key = 'initial_scan_completed';")
        has_completed = cursor.fetchone()

        def _startup_worker():
            while is_indexing_paused():
                time.sleep(0.5)
            if not has_completed:
                print("[file_index] Performing one-time initial disk scan...")
                initial_scan(resolved_path)
            else:
                # Ensure directory map exists and is up to date on boot
                try:
                    export_directory_map(resolved_path)
                except Exception as _map_err:
                    print(f"[file_index] warning exporting directory map: {_map_err}")

            # Export detailed map of D & E drives strictly to Downloads (accessed only by code)
            try:
                export_drives_map_to_downloads(resolved_path)
            except Exception as _drv_err:
                print(f"[file_index] warning exporting drive map to Downloads: {_drv_err}")

            # Start real-time filesystem watcher
            global _active_watcher
            if _active_watcher is None:
                _active_watcher = IndexWatcher(resolved_path)
                _active_watcher.start()

            # Start background content extraction worker
            global _active_extractor
            if _active_extractor is None:
                _active_extractor = ContentExtractionWorker(resolved_path)
                _active_extractor.start()

        if background:
            t = threading.Thread(target=_startup_worker, daemon=True, name="AkiraIndexStartup")
            t.start()
        else:
            _startup_worker()

        return resolved_path


def search_files(
    query: str,
    root: Optional[str] = None,
    content: bool = False,
    max_results: int = 20
) -> Dict[str, Any]:
    """Execute search query using active SQLite database."""
    db_path = get_active_db_path()
    if not db_path or not os.path.exists(db_path):
        db_path = init_file_index(background=False)
    return _search_files(db_path, query, root=root, content=content, max_results=max_results)


def manage_index_scope(action: str, folder_path: Optional[str] = None) -> Dict[str, Any]:
    """Include or exclude specific folders, updating config, SQLite rows, and live watcher."""
    scope = IndexScopeConfig()
    act = action.strip().lower()

    if act == "status":
        return {
            "success": True,
            "speak": True,
            "message": f"Index scope: {len(scope.custom_excludes)} custom excludes, {len(scope.custom_includes)} custom includes.",
            "excludes": list(scope.custom_excludes),
            "includes": list(scope.custom_includes)
        }

    if not folder_path or not folder_path.strip():
        return {"success": False, "message": "Please specify a folder path to manage."}

    norm_path = os.path.normpath(folder_path.strip())
    db_path = get_active_db_path()

    if act in ("exclude", "remove"):
        stored_path = scope.exclude_folder(norm_path)
        # Prune existing entries from database under this folder
        if db_path and os.path.exists(db_path):
            conn = get_connection(db_path)
            with _db_lock:
                with conn:
                    cur = conn.cursor()
                    base = os.path.basename(norm_path)
                    cur.execute("SELECT id FROM folders WHERE name = ?;", (base,))
                    rows = cur.fetchall()
                    for (fid,) in rows:
                        cur.execute("DELETE FROM folders WHERE id = ?;", (fid,))

        # Regenerate drive map in Downloads immediately to reflect exclusion
        try:
            threading.Thread(target=export_drives_map_to_downloads, daemon=True, name="AkiraMapScopeRefresh").start()
        except Exception:
            pass

        return {
            "success": True,
            "speak": True,
            "message": f"Excluded {norm_path} from search index and updated your drive map in Downloads."
        }

    if act in ("include", "add"):
        if not os.path.exists(norm_path):
            return {"success": False, "message": f"Folder does not exist: {norm_path}"}
        stored_path = scope.include_folder(norm_path)
        # Trigger targeted scan of just this newly included folder
        if db_path and os.path.exists(db_path):
            conn = get_connection(db_path)
            scan_directory_tree(conn, norm_path, scope)
        return {
            "success": True,
            "speak": True,
            "message": f"Included {norm_path} in search index and scanned its contents."
        }

    return {"success": False, "message": f"Unknown scope action: {action}. Use include, exclude, or status."}


def get_index_stats() -> Dict[str, Any]:
    """Report current index database size on disk and file statistics."""
    db_path = get_active_db_path()
    if not db_path or not os.path.exists(db_path):
        return {
            "success": False,
            "message": "Search index is not initialized yet.",
            "size_mb": 0.0
        }

    size_bytes = get_index_size_bytes(db_path)
    size_mb = size_bytes / (1024 * 1024)

    conn = get_connection(db_path)
    with _db_lock:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM files;")
        total_files = cur.fetchone()[0]

        cur.execute("SELECT COUNT(*) FROM folders;")
        total_folders = cur.fetchone()[0]

        cur.execute("SELECT COUNT(*) FROM content_progress WHERE status = 'indexed';")
        content_docs = cur.fetchone()[0]

    return {
        "success": True,
        "speak": True,
        "message": f"Your search index contains {total_files:,} files ({content_docs:,} document contents indexed) and uses {size_mb:.1f} MB on disk.",
        "size_mb": round(size_mb, 2),
        "total_files": total_files,
        "file_count": total_files,
        "folder_count": total_folders,
        "content_docs": content_docs,
        "db_path": db_path
    }
