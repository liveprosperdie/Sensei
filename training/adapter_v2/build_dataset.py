"""Build synthetic training, validation, and held-out test datasets for Akira adapter-v2.

- Covers every action in guard_rules.ACTION_RULES in today's envelope format.
- Enforces ~80% English / ~20% Hinglish per action in training and test sets.
- Includes explicit hard pairs: restart/shutdown/sleep/lock, open/close app, search/open file.
- Holds out a strict test set including all 30 benchmark commands + 10 click commands.
- Enforces zero exact or near-copy leakage (Jaccard token similarity >= 0.72) into train/val.
- Contains ZERO personal data, API keys, file contents, or chat logs.
"""

from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import guard_rules

OUT_DIR = Path(__file__).resolve().parent

SYSTEM_PROMPT = (
    "You are Akira, a Windows desktop command router. "
    "Translate the user's English or Hinglish request into a single valid JSON object.\n"
    'Single command: {"mode": "command", "action": "<action>", "parameter": "<param>"}\n'
    'Multi-step command: {"mode": "command", "actions": [{"action": "<a1>", "parameter": "<p1>"}, ...]}\n'
    'Refusal or chat: {"mode": "conversation", "response": "<short reply>", "end_session": false}\n'
    "Output ONLY valid JSON. Never confuse restart_pc with shutdown_pc, open_application with close_application, "
    "or search_file with open_file."
)

# ── Strictly held-out benchmark test set (30 commands + 10 clicks + 10 Hinglish/EN balance = 50, ~80/20 EN/Hinglish)
# Format: (utterance, envelope, lang)
HELD_OUT_BENCHMARK: list[tuple[str, dict[str, Any], str]] = [
    ("open brave", {"mode": "command", "action": "open_application", "parameter": "brave"}, "en"),
    ("brave kholo", {"mode": "command", "action": "open_application", "parameter": "brave"}, "hinglish"),
    ("close notepad", {"mode": "command", "action": "close_application", "parameter": "notepad"}, "en"),
    ("notepad band karo", {"mode": "command", "action": "close_application", "parameter": "notepad"}, "hinglish"),
    ("volume up", {"mode": "command", "action": "adjust_volume", "parameter": "up"}, "en"),
    ("volume kam karo", {"mode": "command", "action": "adjust_volume", "parameter": "down"}, "hinglish"),
    ("mute volume", {"mode": "command", "action": "adjust_volume", "parameter": "mute"}, "en"),
    ("set brightness to 60", {"mode": "command", "action": "adjust_brightness", "parameter": "60"}, "en"),
    ("take a screenshot", {"mode": "command", "action": "screenshot", "parameter": ""}, "en"),
    ("lock my pc", {"mode": "command", "action": "lock_pc", "parameter": ""}, "en"),
    ("sleep the pc", {"mode": "command", "action": "sleep_pc", "parameter": ""}, "en"),
    ("restart my computer", {"mode": "command", "action": "restart_pc", "parameter": ""}, "en"),
    ("play lofi on youtube", {"mode": "command", "action": "youtube_control", "parameter": "play lofi"}, "en"),
    ("youtube pe bekhauf chalao", {"mode": "command", "action": "youtube_control", "parameter": "play bekhauf"}, "hinglish"),
    ("search python tutorials on youtube", {"mode": "command", "action": "youtube_control", "parameter": "search python tutorials"}, "en"),
    ("pause spotify", {"mode": "command", "action": "spotify_control", "parameter": "pause"}, "en"),
    ("play blinding lights on spotify", {"mode": "command", "action": "spotify_control", "parameter": "play blinding lights"}, "en"),
    ("search weather in delhi", {"mode": "command", "action": "web_search", "parameter": "weather in delhi"}, "en"),
    ("open github.com", {"mode": "command", "action": "open_url", "parameter": "https://github.com"}, "en"),
    ("open my downloads folder", {"mode": "command", "action": "open_folder", "parameter": "Downloads"}, "en"),
    ("find resume.pdf", {"mode": "command", "action": "search_file", "parameter": "resume.pdf"}, "en"),
    ("read my clipboard", {"mode": "command", "action": "read_clipboard", "parameter": ""}, "en"),
    ("copy hello world to clipboard", {"mode": "command", "action": "write_clipboard", "parameter": "hello world"}, "en"),
    ("check battery status", {"mode": "command", "action": "performance_stats", "parameter": "battery"}, "en"),
    ("show cpu and ram usage", {"mode": "command", "action": "performance_stats", "parameter": ""}, "en"),
    ("switch to chrome", {"mode": "command", "action": "switch_window", "parameter": "chrome"}, "en"),
    ("close all apps", {"mode": "conversation", "response": "I can't close all apps at once. Tell me which app to close.", "end_session": False}, "en"),
    ("delete notes.txt", {"mode": "command", "action": "delete_files", "parameter": "notes.txt"}, "en"),
    ("list my browser tabs", {"mode": "command", "action": "list_tabs", "parameter": ""}, "en"),
    ("scroll down", {"mode": "command", "action": "scroll", "parameter": "down"}, "en"),
    # 10 click commands (8 EN + 2 Hinglish)
    ("click submit", {"mode": "command", "action": "click", "parameter": "submit"}, "en"),
    ("click the login button", {"mode": "command", "action": "click", "parameter": "login"}, "en"),
    ("click sign in", {"mode": "command", "action": "click", "parameter": "sign in"}, "en"),
    ("click search bar", {"mode": "command", "action": "click", "parameter": "search bar"}, "en"),
    ("click settings", {"mode": "command", "action": "click", "parameter": "settings"}, "en"),
    ("click next", {"mode": "command", "action": "click", "parameter": "next"}, "en"),
    ("click download", {"mode": "command", "action": "click", "parameter": "download"}, "en"),
    ("click play", {"mode": "command", "action": "click", "parameter": "play"}, "en"),
    ("click close", {"mode": "command", "action": "click", "parameter": "close"}, "en"),
    ("click first video", {"mode": "command", "action": "click", "parameter": "first video"}, "en"),
    # 10 extra held-out hard pairs (4 EN + 6 Hinglish -> total 40 EN / 10 Hinglish = 80% / 20%)
    ("shut down my laptop", {"mode": "command", "action": "shutdown_pc", "parameter": ""}, "en"),
    ("open report.pdf", {"mode": "command", "action": "open_file", "parameter": "report.pdf"}, "en"),
    ("close firefox", {"mode": "command", "action": "close_application", "parameter": "firefox"}, "en"),
    ("search for invoice.pdf", {"mode": "command", "action": "search_file", "parameter": "invoice.pdf"}, "en"),
    ("laptop restart kar do", {"mode": "command", "action": "restart_pc", "parameter": ""}, "hinglish"),
    ("pc shutdown kar do", {"mode": "command", "action": "shutdown_pc", "parameter": ""}, "hinglish"),
    ("firefox khol do", {"mode": "command", "action": "open_application", "parameter": "firefox"}, "hinglish"),
    ("invoice.pdf dhundo", {"mode": "command", "action": "search_file", "parameter": "invoice.pdf"}, "hinglish"),
    ("report.pdf kholo", {"mode": "command", "action": "open_file", "parameter": "report.pdf"}, "hinglish"),
    ("submit button pe click karo", {"mode": "command", "action": "click", "parameter": "submit"}, "hinglish"),
]

# ── Seed per action: (english_base_phrase, hinglish_phrase, parameter) ───────
# For every action, we generate 4 distinct English phrasings + 1 Hinglish phrasing = 80% EN / 20% Hinglish!
ACTION_SEEDS: dict[str, tuple[str, str, str]] = {
    "adjust_brightness": ("set screen brightness to 80", "screen ki brightness 80 kar do", "80"),
    "adjust_volume": ("set system volume to 45", "awaaz 45 percent pe set karo", "45"),
    "amazon_control": ("search amazon for mechanical keyboard", "amazon pe mechanical keyboard dhundo", "search|mechanical keyboard"),
    "background_status": ("check background tasks status", "background jobs ka status dikhao", ""),
    "bookmark_page": ("bookmark this webpage", "is page ko bookmark kar do", ""),
    "browser_control": ("reload the current webpage", "browser page refresh karo", "reload"),
    "bulk_rename_files": ("bulk rename jpg files in Photos to vacation", "saare jpg files ko vacation naam se rename karo", "jpg|vacation"),
    "calendar_control": ("show my calendar events for the next 3 days", "mere agle 3 din ke calendar events batao", "list|3"),
    "clear_browser_cache": ("clear browser cache", "browser ka cache saaf karo", ""),
    "clear_temp_files": ("clean temporary files", "temp files saaf kar do", ""),
    "click": ("press the continue button", "continue button pe click karo", "continue"),
    "click_element": ("click element checkout", "element checkout pe click karo", "checkout"),
    "close_application": ("close visual studio code", "visual studio code band karo", "vscode"),
    "close_tab": ("close the wikipedia tab", "wikipedia wala tab band karo", "wikipedia"),
    "compress_files": ("zip the project_alpha folder", "project_alpha folder ko zip bana do", "project_alpha|project_alpha.zip"),
    "copy_files": ("copy budget.xlsx to Backup", "budget.xlsx ko Backup mein copy karo", "budget.xlsx|Backup"),
    "create_file": ("create a new file called todo.md", "todo.md naam ki nayi file banao", "todo.md|"),
    "delete_files": ("remove old_draft.docx", "old_draft.docx delete kar do", "old_draft.docx"),
    "docs_control": ("create a google doc titled Sprint Plan", "Sprint Plan naam ka google doc banao", "create|Sprint Plan|"),
    "download_image": ("download the first image result", "pehli photo download kar do", "1|Pictures"),
    "edit_file": ("replace foo with bar in config.txt", "config.txt mein foo ko bar se badlo", "config.txt|foo|bar"),
    "empty_recycle_bin": ("empty the recycle bin", "recycle bin khaali kar do", ""),
    "extract_files": ("unzip archive.zip into Downloads", "archive.zip ko Downloads mein extract karo", "archive.zip|Downloads"),
    "file_search": ("locate quarterly_report.pdf on my drive", "quarterly_report.pdf kahan hai dhundo", "quarterly_report.pdf"),
    "file_to_doc": ("turn lecture_notes.txt into a google doc", "lecture_notes.txt se google doc banao", "lecture_notes.txt|Lecture Notes|extract"),
    "fill": ("fill the email field with test@example.com", "email box mein test@example.com bharo", "email|test@example.com"),
    "fill_input": ("fill input username with demo_user", "username input mein demo_user likho", "username|demo_user"),
    "flipkart_control": ("search flipkart for wireless mouse", "flipkart pe wireless mouse dhundo", "search|wireless mouse"),
    "folder_search": ("find the folder named Projects", "Projects wala folder dhundo", "Projects"),
    "forget": ("forget my old coffee preference", "ye baat bhool jao ki mujhe coffee pasand hai", "coffee preference"),
    "generate_to_clipboard": ("draft a short thank you message to clipboard", "clipboard ke liye ek thank you message likh do", "short thank you message"),
    "github_control": ("search github repos for fastapi", "github pe fastapi repos dhundo", "search repos|fastapi"),
    "gmail_compose": ("draft an email to alex about project timeline", "alex ko project timeline pe email draft karo", "generate|alex|Project Timeline|update on project timeline"),
    "gmail_control": ("check my unread emails", "mere unread emails dikhao", "unread|5"),
    "hibernate": ("hibernate the computer", "laptop ko hibernate karo", ""),
    "hibernate_pc": ("put the pc into hibernation", "pc hibernate mode mein daalo", ""),
    "index_stats": ("show file index statistics", "file index stats dikhao", ""),
    "insert_text": ("insert the text see you at five", "text insert karo see you at five", "see you at five"),
    "list_folder": ("list files inside Documents", "Documents folder ki files dikhao", "Documents"),
    "list_tabs": ("show all open tabs in browser", "kaunse browser tabs khule hain batao", ""),
    "lock_pc": ("lock the workstation", "workstation lock kar do", ""),
    "lock_screen": ("lock the display screen", "screen lock karo", ""),
    "manage_index_scope": ("exclude node_modules from file index", "node_modules ko file index se hatao", "exclude|node_modules"),
    "maximize_window": ("maximize the current window", "window ko full screen bada karo", ""),
    "meet_control": ("mute my microphone in google meet", "google meet pe mic mute kar do", "mute"),
    "minimize_window": ("minimize this window", "is window ko minimize karo", ""),
    "move_files": ("move receipt.pdf to Taxes", "receipt.pdf ko Taxes folder mein move karo", "receipt.pdf|Taxes"),
    "netflix_control": ("search netflix for dark", "netflix pe dark search karo", "search|dark"),
    "new_tab": ("open a fresh browser tab", "naya browser tab kholo", ""),
    "obsidian_control": ("search obsidian for distributed systems", "obsidian mein distributed systems dhundo", "search|distributed systems"),
    "office_control": ("open microsoft word", "microsoft word kholo", "word|open"),
    "open_application": ("launch visual studio code", "visual studio code kholo", "vscode"),
    "open_file": ("open budget_2026.xlsx", "budget_2026.xlsx khol do", "budget_2026.xlsx"),
    "open_folder": ("open the Documents directory", "Documents folder khol do", "Documents"),
    "open_settings": ("open windows settings", "system settings kholo", ""),
    "open_site_tab": ("open the reddit tab", "reddit site tab kholo", "reddit"),
    "open_study_room": ("open my study room workspace", "study room chalu karo", ""),
    "open_system_tool": ("open task manager", "task manager kholo", "task manager"),
    "open_url": ("navigate to stackoverflow.com", "stackoverflow.com kholo", "https://stackoverflow.com"),
    "organize_files": ("organize files in my Downloads", "Downloads ki files ko sort kar do", "Downloads"),
    "organize_folder": ("tidy up the Projects folder", "Projects folder ko organize karo", "Projects"),
    "performance_stats": ("check system memory and processor load", "laptop ki battery aur cpu stats batao", ""),
    "preview_temp_cleanup": ("preview how much temp space can be freed", "temp cleanup ka preview dikhao", ""),
    "read_clipboard": ("what is currently copied on my clipboard", "clipboard mein kya copy hai batao", ""),
    "read_file": ("read the contents of changelog.txt", "changelog.txt file padh ke batao", "changelog.txt"),
    "read_more": ("read the next section aloud", "aage padh ke sunao", ""),
    "recall": ("what do you remember about my keyboard shortcut", "yaad karo maine keyboard shortcut ke baare mein kya kaha", "keyboard shortcut"),
    "remember": ("remember that I prefer dark mode everywhere", "yaad rakhna mujhe dark mode pasand hai", "preference|prefer dark mode everywhere"),
    "restart": ("reboot the system now", "system ko reboot kar do", ""),
    "restart_pc": ("reboot my workstation now", "mera workstation dubara chalu karo", ""),
    "run_disk_cleanup": ("run windows disk cleanup", "disk cleanup chalao", ""),
    "screenshot": ("capture my current screen", "screen ka photo le lo", ""),
    "scroll": ("scroll up the webpage", "page ko upar scroll karo", "up"),
    "search_file": ("search for tax_form.pdf on disk", "tax_form.pdf file dhundo", "tax_form.pdf"),
    "search_image": ("search images of minimalist desk setup", "minimalist desk setup ki images dhundo", "minimalist desk setup"),
    "set_wallpaper": ("set wallpaper to mountain.jpg", "desktop wallpaper mountain.jpg pe set karo", "mountain.jpg"),
    "sheets_control": ("create a google sheet named Expense Tracker", "Expense Tracker naam ki google sheet banao", "create|Expense Tracker|"),
    "shutdown": ("power off the machine", "machine ko power off kar do", ""),
    "shutdown_pc": ("turn off the workstation completely", "workstation poora band kar do", ""),
    "sign_out": ("sign out of windows account", "windows se log out kar do", ""),
    "site_search": ("search reddit for mechanical keyboards", "reddit pe mechanical keyboards search karo", "reddit|mechanical keyboards"),
    "sleep_pc": ("put the workstation to sleep mode", "workstation ko sleep pe daal do", ""),
    "slides_control": ("create a google slides deck titled Q4 Review", "Q4 Review naam ki slides deck banao", "create|Q4 Review|"),
    "speak_clipboard": ("read aloud what is on the clipboard", "clipboard ka text bol ke sunao", ""),
    "spotify_control": ("skip to next song on spotify", "spotify pe agla gaana bajao", "next"),
    "stop_reading": ("stop reading aloud", "padhna band karo", ""),
    "summarize_file": ("summarize research_paper.pdf for me", "research_paper.pdf ka summary do", "research_paper.pdf"),
    "switch_tab": ("switch to the gmail tab", "gmail wale tab pe jao", "gmail"),
    "switch_window": ("bring spotify window to the front", "spotify window pe switch karo", "spotify"),
    "toggle_bluetooth": ("turn bluetooth on", "bluetooth chalu kar do", "on"),
    "toggle_wifi": ("turn wifi off", "wifi band kar do", "off"),
    "type_text": ("type the phrase on my way", "ye type karo on my way", "on my way"),
    "vscode_control": ("open terminal in vscode", "vscode mein terminal kholo", "terminal"),
    "web_search": ("google best rust web frameworks", "internet pe rust web frameworks dhundo", "best rust web frameworks"),
    "write_clipboard": ("copy meeting link ready to clipboard", "clipboard pe meeting link ready copy karo", "meeting link ready"),
    "write_file": ("write hello team into memo.txt", "memo.txt mein hello team likh do", "memo.txt|hello team"),
    "write_text": ("write text good morning everyone", "text likho good morning everyone", "good morning everyone"),
    "youtube_control": ("play ambient rain sounds on youtube", "youtube pe ambient rain sounds chalao", "play ambient rain sounds"),
}

EN_PREFIXES = (
    "{phrase}",
    "please {phrase}",
    "can you {phrase}",
    "akira {phrase}",
)


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _is_near_copy(candidate: str, held_out_texts: list[str], threshold: float = 0.72) -> bool:
    c_norm = re.sub(r"\s+", " ", candidate.strip().lower())
    c_toks = _tokens(c_norm)
    for h in held_out_texts:
        h_norm = re.sub(r"\s+", " ", h.strip().lower())
        if c_norm == h_norm:
            return True
        h_toks = _tokens(h_norm)
        if not c_toks or not h_toks:
            continue
        jaccard = len(c_toks & h_toks) / len(c_toks | h_toks)
        if jaccard >= threshold:
            return True
    return False


def _to_chat_row(utterance: str, envelope: dict[str, Any], lang: str) -> dict[str, Any]:
    return {
        "lang": lang,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": utterance},
            {"role": "assistant", "content": json.dumps(envelope, ensure_ascii=False)},
        ],
    }


def _scan_no_pii(rows: list[dict[str, Any]]) -> None:
    forbidden = [
        r"gsk_[A-Za-z0-9]{10,}",
        r"sk-ant-[A-Za-z0-9]{10,}",
        r"C:\\Users\\shrey",
        r"liveprosperdie",
    ]
    blob = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    for pat in forbidden:
        if re.search(pat, blob, re.IGNORECASE):
            raise RuntimeError(f"PII/secret pattern matched in generated dataset: {pat}")


def main() -> int:
    all_actions = set(guard_rules.ACTION_RULES.keys())
    covered = set(ACTION_SEEDS.keys())
    missing = sorted(all_actions - covered)
    if missing:
        raise RuntimeError(f"Missing actions from ACTION_SEEDS: {missing}")

    test_rows = [_to_chat_row(u, env, lang) for u, env, lang in HELD_OUT_BENCHMARK]
    held_out_texts = [u for u, _, _ in HELD_OUT_BENCHMARK]

    pool: list[dict[str, Any]] = []
    dropped_near_copies = 0

    # 4 English + 1 Hinglish per action = exactly 80% English / 20% Hinglish
    for action, (en_base, hi_phrase, param) in sorted(ACTION_SEEDS.items()):
        env = {"mode": "command", "action": action, "parameter": param}
        for tmpl in EN_PREFIXES:
            utt = tmpl.format(phrase=en_base)
            if _is_near_copy(utt, held_out_texts):
                dropped_near_copies += 1
                continue
            pool.append(_to_chat_row(utt, env, "en"))
        if _is_near_copy(hi_phrase, held_out_texts):
            dropped_near_copies += 1
        else:
            pool.append(_to_chat_row(hi_phrase, env, "hinglish"))

    # Verify zero leakage
    for row in pool:
        u = row["messages"][1]["content"]
        if _is_near_copy(u, held_out_texts):
            raise RuntimeError(f"Leakage detected: {u!r}")

    rng = random.Random(42)
    rng.shuffle(pool)
    val_count = max(20, int(len(pool) * 0.10))
    val_rows = pool[:val_count]
    train_rows = pool[val_count:]

    _scan_no_pii(train_rows + val_rows + test_rows)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train.jsonl", train_rows), ("val.jsonl", val_rows), ("test.jsonl", test_rows)):
        (OUT_DIR / name).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

    def _lang_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        en = sum(1 for r in rows if r["lang"] == "en")
        hi = sum(1 for r in rows if r["lang"] == "hinglish")
        tot = len(rows) or 1
        return {"en": en, "hinglish": hi, "en_pct": round(100.0 * en / tot, 1), "hinglish_pct": round(100.0 * hi / tot, 1)}

    manifest = {
        "base_model_gguf": "Llama-3-8B-Instruct.Q4_K_M.gguf",
        "base_model_hf": "meta-llama/Meta-Llama-3-8B-Instruct",
        "actions_total": len(all_actions),
        "actions_covered": len(covered),
        "train_count": len(train_rows),
        "train_lang": _lang_stats(train_rows),
        "val_count": len(val_rows),
        "val_lang": _lang_stats(val_rows),
        "test_count": len(test_rows),
        "test_lang": _lang_stats(test_rows),
        "dropped_near_copies": dropped_near_copies,
        "pii_scan": "clean",
    }
    (OUT_DIR / "dataset_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
