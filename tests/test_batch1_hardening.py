"""Tests for batch 1 executor safety hardening (mocks & temp folders only)."""

from __future__ import annotations

import os
import zipfile
from unittest.mock import MagicMock, patch

import pytest

import executor


def test_close_application_blocks_all_and_critical_and_confirms_force_kill():
    # "all" is strictly blocked — never enumerates or kills processes
    with patch.object(executor.psutil, "process_iter", side_effect=AssertionError("must not iterate procs")):
        res = executor.close_application("all")
        assert isinstance(res, str) and "blocked" in res.lower()

    # Critical process blocked even if passed directly
    with patch.object(executor.subprocess, "run", side_effect=AssertionError("must not run taskkill")):
        res_crit = executor.close_application("csrss.exe")
        assert "blocked" in str(res_crit).lower()

    # Invalid name with slashes/wildcards blocked
    res_bad = executor.close_application("..\\evil*")
    assert "invalid" in str(res_bad).lower()

    # Graceful close first when window exists — no taskkill called
    fake_win = MagicMock()
    with patch.object(executor.gw, "getWindowsWithTitle", return_value=[fake_win]), \
         patch.object(executor.subprocess, "run", side_effect=AssertionError("must not force-kill when graceful succeeds")):
        res_ok = executor.close_application("notepad")
        fake_win.close.assert_called_once()
        assert "closed" in str(res_ok).lower()

    # When graceful misses, MUST require confirmation before taskkill /F
    with patch.object(executor.gw, "getWindowsWithTitle", return_value=[]), \
         patch.object(executor.subprocess, "run") as mock_run:
        res_gate = executor.close_application("notepad")
        assert isinstance(res_gate, dict)
        assert res_gate.get("needs_confirmation") is True
        assert "notepad" in res_gate.get("confirm_message", "").lower()
        mock_run.assert_not_called()
        # Only executing the returned closure after user approval calls taskkill
        mock_run.return_value = MagicMock(returncode=0)
        out = res_gate["_execute"]()
        assert out["success"] is True
        mock_run.assert_called_once()


def test_open_application_and_open_file_guards(tmp_path, monkeypatch):
    monkeypatch.setenv("AKIRA_HEADLESS_TEST", "1")

    # Block UNC and unknown URI schemes
    for bad in (r"\\evil-server\share\run.exe", "//evil-server/share/a.exe", "customscheme://payload"):
        assert "blocked" in str(executor.open_application(bad)).lower()

    # Safe document opens normally
    doc = tmp_path / "notes.txt"
    doc.write_text("hello", encoding="utf-8")
    r_doc = executor.open_file(str(doc))
    assert r_doc["success"] is True

    # Executable / script requires confirmation showing FULL path
    script = tmp_path / "run_me.bat"
    script.write_text("@echo off\n", encoding="utf-8")
    r_exe = executor.open_file(str(script))
    assert r_exe.get("needs_confirmation") is True
    assert os.path.realpath(str(script)) in r_exe.get("confirm_message", "")

    # Block ADS and UNC in open_file
    assert executor.open_file(str(doc) + ":hidden")["success"] is False
    assert executor.open_file(r"\\host\share\doc.txt")["success"] is False


def test_direct_calls_block_protected_paths_and_ads_and_unc(tmp_path):
    bad_paths = [
        "C:\\",
        "C:",
        "D:\\",
        "C:\\Windows",
        "C:\\Windows\\System32\\config",
        "C:\\Program Files\\Test",
        "C:\\ProgramData\\Test",
        r"C:\Users\me\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\evil.bat",
        r"\\server\share\file.txt",
        str(tmp_path / "file.txt") + ":ads",
    ]
    for p in bad_paths:
        assert executor.delete_files(p)["success"] is False, f"delete_files allowed {p}"
        assert executor.create_file(f"{p}|hi")["success"] is False, f"create_file allowed {p}"
        assert executor.write_file(f"{p}|hi")["success"] is False, f"write_file allowed {p}"
        assert executor.edit_file(f"{p}|a|b")["success"] is False, f"edit_file allowed {p}"


def test_no_silent_overwrite_and_no_inline_confirmed_bypass(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("orig", encoding="utf-8")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    existing = dest_dir / "a.txt"
    existing.write_text("existing", encoding="utf-8")

    # write_file on existing file must gate, never silently overwrite
    r_write = executor.write_file(f"{src}|NEW CONTENT")
    assert r_write.get("needs_confirmation") is True
    assert src.read_text(encoding="utf-8") == "orig"

    # copy_files must refuse to overwrite existing destination file
    r_copy = executor.copy_files(f"{src}|{dest_dir}")
    assert r_copy["success"] is False
    assert existing.read_text(encoding="utf-8") == "existing"

    # move_files must refuse collision AND ignore inline |confirmed
    r_move_col = executor.move_files(f"{src}|{dest_dir}|confirmed")
    assert r_move_col["success"] is False
    assert src.exists()

    clean_dest = tmp_path / "clean_dest"
    clean_dest.mkdir()
    r_move_bypass = executor.move_files(f"{src}|{clean_dest}|confirmed")
    assert r_move_bypass.get("needs_confirmation") is True
    assert src.exists()

    # organize_folder must ignore inline |confirmed
    org_dir = tmp_path / "org"
    org_dir.mkdir()
    (org_dir / "pic.png").write_bytes(b"png")
    r_org = executor.organize_folder(f"{org_dir}|confirmed")
    assert r_org.get("needs_confirmation") is True
    assert (org_dir / "pic.png").exists()


def test_compress_traversal_and_extract_limits(tmp_path):
    f = tmp_path / "ok.txt"
    f.write_text("hello", encoding="utf-8")

    # compress_files must reject path traversal in archive name
    r_trav = executor.compress_files(f"{f}|..\\..\\escape.zip")
    assert r_trav["success"] is False

    # extract_files must block protected destination
    zpath = tmp_path / "test.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("hello.txt", "world")
    assert executor.extract_files(f"{zpath}|C:\\Windows\\TempEvil")["success"] is False

    # extract_files must enforce file-count limit (zip bomb protection)
    with patch.object(executor, "_MAX_EXTRACT_FILES", 2):
        many = tmp_path / "many.zip"
        with zipfile.ZipFile(many, "w") as zf:
            for i in range(5):
                zf.writestr(f"f{i}.txt", "x")
        r_many = executor.extract_files(f"{many}|{tmp_path / 'out'}")
        assert r_many["success"] is False
        assert "limit" in r_many["message"].lower()


def test_sleep_pc_requires_confirmation_even_on_direct_call():
    import system_control

    with patch.object(system_control.subprocess, "Popen", side_effect=AssertionError("must not sleep before confirmation")) as mock_popen:
        res = system_control.sleep_pc()
        assert isinstance(res, dict)
        assert res.get("needs_confirmation") is True
        assert callable(res.get("_execute"))
        mock_popen.assert_not_called()

    # Executing the returned closure after user confirmation invokes Popen (mocked, never sleeps)
    with patch.object(system_control.subprocess, "Popen") as mock_popen, \
         patch.object(system_control.time, "sleep"):
        out = res["_execute"]()
        assert out["success"] is True
        mock_popen.assert_called_once()


def test_type_text_insert_text_clipboard_only_no_generate_and_undo():
    executor._prev_clipboard = None
    assert executor._ACTION_MAP["type_text"] is executor._clipboard_only_alias
    assert executor._ACTION_MAP["insert_text"] is executor._clipboard_only_alias

    # Refuses generate| prefix (case-insensitive)
    with patch.object(executor, "write_clipboard", side_effect=AssertionError("must not call write_clipboard")):
        r1 = executor._ACTION_MAP["type_text"]("generate|write an essay")
        r2 = executor._ACTION_MAP["insert_text"]("GENERATE|poem")
        assert r1["success"] is False
        assert r2["success"] is False

    # Saves previous clipboard, copies text, replies "Copied, press Ctrl+V", and undo restores it
    with patch.object(executor, "_ps_read_clipboard", return_value="old clip"), \
         patch.object(executor, "write_clipboard", return_value={"success": True, "message": "ok"}) as mock_wc:
        res = executor._ACTION_MAP["type_text"]("hello world")
        assert res["success"] is True
        assert res["message"] == "Copied, press Ctrl+V"
        assert executor._prev_clipboard == "old clip"
        mock_wc.assert_called_once_with("hello world")

        undo_res = executor.undo_clipboard()
        assert undo_res["success"] is True
        assert mock_wc.call_args.args == ("old clip",)
        assert executor._prev_clipboard is None


