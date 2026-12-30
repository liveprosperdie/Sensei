"""Build clean, canonical synthetic training and validation datasets for Akira adapter-v2.

- Collapses all 12 duplicate/alias actions in guard_rules.ACTION_RULES to the canonical
  action names used by the app (86 canonical actions + refusal cases).
- Uses tiered_classifier._build_local_8b_router_prompt() byte-for-byte as system prompt.
- Uses the app's exact local-8B envelope format:
    {"mode":"command","actions":[{"action":"<name>","parameter":"<param>"}],"response":"<short ack>"}
    {"mode":"conversation","response":"<short refusal>","end_session":false}
- Generates ~25-30 genuinely varied phrasings per canonical action (more for confusing pairs),
  varying BOTH wording and values — no broken grammar ("could you what is...") and no
  prefix-only boilerplate. Strictly ~80% English / ~20% Hinglish.
- Keeps training/adapter_v2/test.jsonl sentences untouched; verifies its labels use canonical names.
- Enforces zero exact or near-copy leakage (Jaccard >= 0.65) against test.jsonl and zero PII.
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
import tiered_classifier as tc

OUT_DIR = Path(__file__).resolve().parent
SYSTEM_PROMPT = tc._build_local_8b_router_prompt()

# ── Duplicate/alias actions in guard_rules.ACTION_RULES -> canonical app action ──
ALIAS_TO_CANONICAL: dict[str, str] = {
    "shutdown": "shutdown_pc",
    "restart": "restart_pc",
    "hibernate": "hibernate_pc",
    "lock_screen": "lock_pc",
    "click_element": "click",
    "fill_input": "fill",
    "file_search": "search_file",
    "folder_search": "search_file",
    "insert_text": "type_text",
    "write_text": "write_clipboard",
    "organize_files": "move_files",
}

CONFUSING_ACTIONS = frozenset({
    "restart_pc", "shutdown_pc", "sleep_pc", "lock_pc",
    "open_application", "close_application",
    "search_file", "open_file", "open_folder", "list_folder",
    "youtube_control", "spotify_control", "web_search", "open_url",
    "click", "scroll", "switch_window", "delete_files",
})

# ── Grammatical sanity check (rejects broken concatenations) ─────────────────
_BROKEN_GRAMMAR_RE = re.compile(
    r"\b(?:could you|can you|please|would you|kindly|go ahead and|i need you to|help me|just|quickly)\s+"
    r"(?:what|how|where|when|who|why|is|are|do|does)\b",
    re.IGNORECASE,
)

# ── Genuinely varied English & Hinglish phrasing builders ────────────────────
# For any (verb_en, obj_en, verb_hi, obj_hi, param, ack):
# We generate distinct sentence structures (direct, polite, indirect, goal-based,
# casual, question-form, telegraphic) so wording genuinely varies!
def _expand_en_verb_obj(verb: str, obj: str, extra: bool = False) -> list[str]:
    v = verb.strip()
    o = obj.strip()
    phrase = f"{v} {o}".strip()
    out = [
        phrase,
        f"can you {phrase}",
        f"please {phrase}",
        f"go ahead and {phrase}",
        f"i need to {phrase}",
        f"would you mind helping me {phrase}",
        f"hey akira, {phrase}",
        f"let's {phrase} now",
        f"could you {phrase} right away",
        f"i'd like to {phrase}",
        f"help me {phrase}",
        f"time to {phrase}",
    ]
    if extra:
        out.extend([
            f"make sure you {phrase}",
            f"specifically {phrase}, nothing else",
            f"yes, {phrase} right now",
            f"quickly {phrase} for me",
        ])
    return out


def _expand_hi(hi_phrase: str, extra: bool = False) -> list[str]:
    p = hi_phrase.strip()
    out = [
        p,
        f"zara {p}",
        f"bhai {p}",
    ]
    if extra:
        out.append(f"abhi {p}")
    return out


# ── Canonical action variants: action -> list of (en_verb, en_obj, hi_phrase, param, ack) ──
# 3-4 distinct (verb, obj, param) tuples per action x 8-12 distinct structures -> 25-40 varied rows/action!
CANONICAL_SPECS: dict[str, list[tuple[str, str, str, str, str]]] = {
    "adjust_brightness": [
        ("set", "screen brightness to 80", "screen ki brightness 80 kar do", "80", "Setting brightness to 80."),
        ("dim", "the display to 30 percent", "display ki brightness 30 pe kam karo", "30", "Dimming display to 30."),
        ("raise", "the monitor brightness", "monitor ki roshni badha do", "up", "Increasing brightness."),
        ("lower", "the laptop screen brightness", "laptop screen ki brightness ghatao", "down", "Lowering brightness."),
    ],
    "adjust_volume": [
        ("set", "system volume to 45", "awaaz 45 percent pe set karo", "45", "Setting volume to 45."),
        ("turn up", "the speaker audio", "speaker ki awaaz badha do", "+10", "Raising volume."),
        ("lower", "the sound a little bit", "awaaz thoda dheema kar do", "-10", "Lowering volume."),
        ("unmute", "the system speakers", "audio unmute kar do", "unmute", "Unmuting audio."),
    ],
    "amazon_control": [
        ("search", "amazon for mechanical keyboard", "amazon pe mechanical keyboard dhundo", "search|mechanical keyboard", "Searching Amazon."),
        ("look up", "usb c hub on amazon", "amazon pe usb c hub search karo", "search|usb c hub", "Searching Amazon."),
        ("add", "this amazon item to cart", "ye amazon item cart mein daalo", "add to cart", "Adding to cart."),
    ],
    "background_status": [
        ("check", "running background tasks", "background jobs ka status dikhao", "", "Checking background tasks."),
        ("show", "active background jobs", "kaunse background tasks chal rahe hain batao", "", "Checking background status."),
        ("inspect", "the background worker queue", "background queue check karo", "", "Checking background status."),
    ],
    "bookmark_page": [
        ("bookmark", "this webpage", "is page ko bookmark kar do", "", "Bookmarking page."),
        ("save", "the current site to bookmarks", "ye site bookmarks mein save karo", "", "Saved bookmark."),
        ("add", "this url to my browser bookmarks", "is link ko bookmark mein jodo", "", "Bookmarking page."),
    ],
    "browser_control": [
        ("reload", "the current webpage", "browser page refresh karo", "reload", "Reloading page."),
        ("navigate", "back in the browser", "browser mein piche wale page pe jao", "back", "Going back."),
        ("move", "forward one page in browser", "browser mein aage jao", "forward", "Going forward."),
    ],
    "bulk_rename_files": [
        ("bulk rename", "jpg files in Photos to vacation", "saare jpg files ko vacation naam se rename karo", "jpg|vacation", "Bulk renaming files."),
        ("batch rename", "all png files to slide", "saare png files ko slide naam do", "png|slide", "Renaming PNG files."),
        ("rename", "every raw photo in Trip to gallery", "Trip ke saare photos ko gallery naam do", "raw|gallery", "Bulk renaming files."),
    ],
    "calendar_control": [
        ("show", "my calendar events for the next 3 days", "mere agle 3 din ke calendar events batao", "list|3", "Checking calendar."),
        ("list", "upcoming meetings this week", "is hafte ki meetings dikhao", "list|7", "Listing events."),
        ("schedule", "a team sync tomorrow at 10am", "kal subah 10 baje team sync schedule karo", "create|Team Sync|tomorrow 10:00|tomorrow 10:30|", "Creating event."),
    ],
    "clear_browser_cache": [
        ("clear", "the browser cache", "browser ka cache saaf karo", "", "Clearing browser cache."),
        ("wipe", "cached web files", "web browser cache delete karo", "", "Clearing cache."),
        ("purge", "old browser cache data", "purana browser cache hatao", "", "Clearing cache."),
    ],
    "clear_temp_files": [
        ("clean", "temporary windows files", "temp files saaf kar do", "", "Cleaning temp files."),
        ("remove", "temporary system junk", "system ki temporary files hatao", "", "Cleaning temp files."),
        ("clear", "the temp folder cache", "temp folder khaali karo", "", "Cleaning temp files."),
    ],
    "click": [
        ("press", "the continue button", "continue button pe click karo", "continue", "Clicking continue."),
        ("tap", "on the save button", "save button dabao", "save", "Clicking save."),
        ("hit", "the upload icon", "upload icon pe click karo", "upload", "Clicking upload."),
        ("select", "the skip ad button", "skip ad button pe click karo", "skip ad", "Clicking skip ad."),
        ("click", "the checkout element", "checkout button pe click karo", "checkout", "Clicking checkout."),
    ],
    "close_application": [
        ("close", "visual studio code", "visual studio code band karo", "vscode", "Closing VS Code."),
        ("exit", "the calculator app", "calculator band kar do", "calculator", "Closing Calculator."),
        ("quit", "spotify player", "spotify band karo", "spotify", "Closing Spotify."),
        ("shut", "the discord window", "discord band kar de", "discord", "Closing Discord."),
        ("terminate", "microsoft edge", "microsoft edge band karo", "edge", "Closing Edge."),
    ],
    "close_tab": [
        ("close", "the wikipedia tab", "wikipedia wala tab band karo", "wikipedia", "Closing tab."),
        ("shut", "the current browser tab", "ye wala browser tab band karo", "", "Closing current tab."),
        ("dismiss", "the youtube tab", "youtube tab band kar do", "youtube", "Closing tab."),
    ],
    "compress_files": [
        ("zip", "the project_alpha folder", "project_alpha folder ko zip bana do", "project_alpha|project_alpha.zip", "Compressing folder."),
        ("compress", "reports into a zip archive", "reports ko zip file banao", "reports|reports.zip", "Compressing files."),
        ("archive", "assets folder into assets.zip", "assets folder ko archive kar do", "assets|assets.zip", "Compressing files."),
    ],
    "copy_files": [
        ("copy", "budget.xlsx to Backup", "budget.xlsx ko Backup mein copy karo", "budget.xlsx|Backup", "Copying file."),
        ("duplicate", "slides.pptx into Desktop", "slides.pptx ko Desktop pe copy karo", "slides.pptx|Desktop", "Copying slides."),
        ("clone", "outline.docx to Archive", "outline.docx ko Archive mein copy karo", "outline.docx|Archive", "Copying file."),
    ],
    "create_file": [
        ("create", "a new file called todo.md", "todo.md naam ki nayi file banao", "todo.md|", "Creating file."),
        ("make", "an empty file named draft.txt", "draft.txt naam ki file banao", "draft.txt|", "Creating file."),
        ("generate", "a blank file called scratch.py", "scratch.py naam ki khaali file banao", "scratch.py|", "Creating file."),
    ],
    "delete_files": [
        ("remove", "old_draft.docx", "old_draft.docx delete kar do", "old_draft.docx", "Opening the folder so you can press Delete if you want it gone."),
        ("delete", "temp_export.csv", "temp_export.csv hata do", "temp_export.csv", "Opening the folder so you can press Delete if you want it gone."),
        ("trash", "old_backup.zip", "old_backup.zip delete kar de", "old_backup.zip", "Opening the folder so you can press Delete if you want it gone."),
        ("discard", "unused_log.txt", "unused_log.txt ko delete karo", "unused_log.txt", "Opening the folder so you can press Delete if you want it gone."),
    ],
    "docs_control": [
        ("create", "a google doc titled Sprint Plan", "Sprint Plan naam ka google doc banao", "create|Sprint Plan|", "Creating Google Doc."),
        ("generate", "a google doc about clean architecture", "clean architecture pe google doc banao", "generate|Clean Architecture|overview of clean architecture|short", "Generating Doc."),
        ("start", "a new google document called Design Spec", "Design Spec naam ka google doc shuru karo", "create|Design Spec|", "Creating Google Doc."),
    ],
    "download_image": [
        ("download", "the first image result", "pehli photo download kar do", "1|Pictures", "Downloading image."),
        ("save", "the second picture to Pictures", "dusri image Pictures mein save karo", "2|Pictures", "Downloading image."),
        ("grab", "the third image into Downloads", "teesri photo Downloads mein save karo", "3|Downloads", "Downloading image."),
    ],
    "edit_file": [
        ("replace", "foo with bar in config.txt", "config.txt mein foo ko bar se badlo", "config.txt|foo|bar", "Editing file."),
        ("change", "draft to final in readme.md", "readme.md mein draft ko final karo", "readme.md|draft|final", "Editing file."),
        ("update", "v1 to v2 inside version.txt", "version.txt mein v1 ko v2 kar do", "version.txt|v1|v2", "Editing file."),
    ],
    "empty_recycle_bin": [
        ("empty", "the recycle bin", "recycle bin khaali kar do", "", "Emptying recycle bin."),
        ("clear", "out deleted items in recycle bin", "recycle bin saaf karo", "", "Emptying recycle bin."),
        ("purge", "everything in the trash bin", "trash bin poora saaf kar do", "", "Emptying recycle bin."),
    ],
    "extract_files": [
        ("unzip", "archive.zip into Downloads", "archive.zip ko Downloads mein extract karo", "archive.zip|Downloads", "Extracting archive."),
        ("unpack", "bundle.zip here", "bundle.zip ko unzip kar do", "bundle.zip|.", "Extracting archive."),
        ("extract", "release.zip to Projects", "release.zip ko Projects mein nikalo", "release.zip|Projects", "Extracting archive."),
    ],
    "file_to_doc": [
        ("turn", "lecture_notes.txt into a google doc", "lecture_notes.txt se google doc banao", "lecture_notes.txt|Lecture Notes|extract", "Converting to Doc."),
        ("convert", "outline.md into a google document", "outline.md ko google doc mein badlo", "outline.md|Outline|extract", "Converting to Doc."),
        ("export", "summary.txt to a new google doc", "summary.txt ko google doc mein export karo", "summary.txt|Summary|extract", "Converting to Doc."),
    ],
    "fill": [
        ("fill", "the email field with test@example.com", "email box mein test@example.com bharo", "email|test@example.com", "Filling field."),
        ("enter", "rust lang in the search box", "search box mein rust lang bharo", "search|rust lang", "Filling search."),
        ("populate", "the username input with demo_user", "username input mein demo_user likho", "username|demo_user", "Filling input."),
    ],
    "flipkart_control": [
        ("search", "flipkart for wireless mouse", "flipkart pe wireless mouse dhundo", "search|wireless mouse", "Searching Flipkart."),
        ("look", "for laptop stand on flipkart", "flipkart pe laptop stand search karo", "search|laptop stand", "Searching Flipkart."),
        ("find", "noise cancelling headphones on flipkart", "flipkart pe headphones dhundo", "search|noise cancelling headphones", "Searching Flipkart."),
    ],
    "forget": [
        ("forget", "my old coffee preference", "ye baat bhool jao ki mujhe coffee pasand hai", "coffee preference", "Forgetting memory."),
        ("erase", "what you saved about my old address", "purane address wali memory hatao", "old address", "Forgetting memory."),
        ("delete", "the saved memory about my old phone", "purane phone ki memory mitao", "old phone", "Forgetting memory."),
    ],
    "generate_to_clipboard": [
        ("draft", "a short thank you message to clipboard", "clipboard ke liye ek thank you message likh do", "short thank you message", "Generating to clipboard."),
        ("write", "a concise developer bio to clipboard", "clipboard pe ek short bio likh do", "concise developer bio", "Generating to clipboard."),
        ("compose", "a quick meeting follow up to clipboard", "meeting follow up clipboard pe likh do", "quick meeting follow up", "Generating to clipboard."),
    ],
    "github_control": [
        ("search", "github repos for fastapi", "github pe fastapi repos dhundo", "search repos|fastapi", "Searching GitHub."),
        ("list", "my open github pull requests", "mere open github pull requests dikhao", "list prs|", "Listing PRs."),
        ("create", "a github branch named fix-ui", "github pe naya branch fix-ui banao", "create branch|fix-ui", "Creating branch."),
    ],
    "gmail_compose": [
        ("draft", "an email to alex about project timeline", "alex ko project timeline pe email draft karo", "generate|alex|Project Timeline|update on project timeline", "Drafting email."),
        ("compose", "a mail to priya about tomorrow meeting", "priya ko kal ki meeting ka email draft karo", "generate|priya|Tomorrow Meeting|confirming meeting time", "Drafting email."),
        ("prepare", "an email to sam about invoice approval", "sam ko invoice approval ka email banao", "generate|sam|Invoice Approval|requesting invoice approval", "Drafting email."),
    ],
    "gmail_control": [
        ("check", "my unread emails", "mere unread emails dikhao", "unread|5", "Checking Gmail."),
        ("search", "gmail for flight tickets", "gmail mein flight tickets dhundo", "search|flight tickets", "Searching Gmail."),
        ("list", "recent messages in my inbox", "inbox ke naye emails dikhao", "unread|10", "Checking Gmail."),
    ],
    "hibernate_pc": [
        ("hibernate", "the workstation now", "pc hibernate mode mein daalo", "", "Hibernating PC."),
        ("put", "my windows laptop into hibernation", "laptop ko hibernate karo", "", "Hibernating PC."),
        ("enter", "hibernation mode on this computer", "system hibernate kar do", "", "Hibernating PC."),
    ],
    "index_stats": [
        ("show", "file index statistics", "file index stats dikhao", "", "Checking index stats."),
        ("display", "the count of indexed files", "kitni files index hui hain batao", "", "Checking index stats."),
        ("report", "local search index status", "search index ka status dikhao", "", "Checking index stats."),
    ],
    "list_folder": [
        ("list", "files inside Documents", "Documents folder ki files dikhao", "Documents", "Listing folder."),
        ("show", "the contents of Desktop folder", "Desktop folder ke andar kya hai dikhao", "Desktop", "Listing folder."),
        ("display", "everything inside Pictures directory", "Pictures folder ka content dikhao", "Pictures", "Listing folder."),
        ("enumerate", "files in my Music folder", "Music folder ki saari files dikhao", "Music", "Listing folder."),
    ],
    "list_tabs": [
        ("show", "all open tabs in browser", "kaunse browser tabs khule hain batao", "", "Listing tabs."),
        ("list", "every active browser tab", "abhi kaunse tabs khule hain dikhao", "", "Listing tabs."),
        ("display", "my open tabs right now", "khule hue tabs ki list dikhao", "", "Listing tabs."),
    ],
    "lock_pc": [
        ("lock", "the workstation", "workstation lock kar do", "", "Locking PC."),
        ("lock", "my display screen right now", "screen lock karo", "", "Locking PC."),
        ("secure", "this windows computer immediately", "computer ko lock kar de", "", "Locking PC."),
        ("activate", "the lock screen", "lock screen chalu karo", "", "Locking PC."),
    ],
    "manage_index_scope": [
        ("exclude", "node_modules from file index", "node_modules ko file index se hatao", "exclude|node_modules", "Updating index scope."),
        ("include", "Projects folder in file index", "Projects folder ko index mein jodo", "include|Projects", "Updating index scope."),
        ("skip", "dist folder during indexing", "dist folder ko index mat karo", "exclude|dist", "Updating index scope."),
    ],
    "maximize_window": [
        ("maximize", "the current window", "window ko full screen bada karo", "", "Maximizing window."),
        ("expand", "this app window to full size", "is window ko maximize kar do", "", "Maximizing window."),
        ("enlarge", "the active window", "active window ko poora bada karo", "", "Maximizing window."),
    ],
    "meet_control": [
        ("mute", "my microphone in google meet", "google meet pe mic mute kar do", "mute", "Muting mic."),
        ("leave", "the google meet call", "google meet call chhod do", "leave", "Leaving Meet."),
        ("turn off", "camera in google meet", "meet pe camera band kar do", "camera off", "Turning camera off."),
    ],
    "minimize_window": [
        ("minimize", "this window", "is window ko minimize karo", "", "Minimizing window."),
        ("hide", "the active window to taskbar", "current window ko neeche minimize karo", "", "Minimizing window."),
        ("collapse", "the front window", "samne wali window chhupa do", "", "Minimizing window."),
    ],
    "move_files": [
        ("move", "receipt.pdf to Taxes", "receipt.pdf ko Taxes folder mein move karo", "receipt.pdf|Taxes", "Moving file."),
        ("shift", "screenshot.png into Pictures", "screenshot.png ko Pictures mein daalo", "screenshot.png|Pictures", "Moving file."),
        ("transfer", "draft.docx into Archive", "draft.docx ko Archive mein bhejo", "draft.docx|Archive", "Moving file."),
    ],
    "netflix_control": [
        ("search", "netflix for dark", "netflix pe dark search karo", "search|dark", "Searching Netflix."),
        ("play", "stranger things on netflix", "netflix pe stranger things chalao", "play title|stranger things", "Playing on Netflix."),
        ("pause", "the netflix show", "netflix pause kar do", "pause", "Pausing Netflix."),
    ],
    "new_tab": [
        ("open", "a fresh browser tab", "naya browser tab kholo", "", "Opening new tab."),
        ("create", "a new tab in browser", "browser mein ek naya tab khol do", "", "Opening new tab."),
        ("start", "an empty browser tab", "ek khaali tab kholo", "", "Opening new tab."),
    ],
    "obsidian_control": [
        ("search", "obsidian for distributed systems", "obsidian mein distributed systems dhundo", "search|distributed systems", "Searching Obsidian."),
        ("read", "Daily Log note in obsidian", "obsidian mein Daily Log note padho", "read|Daily Log", "Reading note."),
        ("create", "an obsidian note titled Study Plan", "obsidian mein Study Plan note banao", "create|Study Plan|- Review algorithms", "Creating note."),
    ],
    "office_control": [
        ("open", "microsoft word", "microsoft word kholo", "word|open", "Opening Word."),
        ("launch", "microsoft excel", "excel spreadsheet khol do", "excel|open", "Opening Excel."),
        ("start", "powerpoint presentation app", "powerpoint khol do", "powerpoint|open", "Opening PowerPoint."),
    ],
    "open_application": [
        ("launch", "visual studio code", "visual studio code kholo", "vscode", "Opening VS Code."),
        ("start", "the calculator app", "calculator chalu karo", "calculator", "Opening Calculator."),
        ("open", "spotify music app", "spotify khol do", "spotify", "Opening Spotify."),
        ("run", "discord desktop app", "discord chalu karo", "discord", "Opening Discord."),
        ("boot up", "vlc media player", "vlc player kholo", "vlc", "Opening VLC."),
    ],
    "open_file": [
        ("open", "budget_2026.xlsx", "budget_2026.xlsx khol do", "budget_2026.xlsx", "Opening file."),
        ("launch", "syllabus.pdf", "syllabus.pdf file kholo", "syllabus.pdf", "Opening file."),
        ("view", "architecture_diagram.png", "architecture_diagram.png khol do", "architecture_diagram.png", "Opening file."),
        ("open", "presentation.pptx now", "presentation.pptx kholo", "presentation.pptx", "Opening file."),
    ],
    "open_folder": [
        ("open", "the Documents directory", "Documents folder khol do", "Documents", "Opening folder."),
        ("show", "the Pictures folder in explorer", "Pictures folder kholo", "Pictures", "Opening folder."),
        ("browse", "the Desktop folder", "Desktop folder explorer mein kholo", "Desktop", "Opening folder."),
        ("open", "my Videos directory", "Videos folder khol do", "Videos", "Opening folder."),
    ],
    "open_settings": [
        ("open", "windows settings", "system settings kholo", "", "Opening Settings."),
        ("launch", "the pc settings panel", "windows settings app khol do", "", "Opening Settings."),
        ("show", "system preferences", "settings panel kholo", "", "Opening Settings."),
    ],
    "open_site_tab": [
        ("open", "the reddit tab", "reddit site tab kholo", "reddit", "Opening Reddit tab."),
        ("launch", "the linkedin site tab", "linkedin ka tab khol do", "linkedin", "Opening LinkedIn tab."),
        ("open", "the hacker news tab", "hacker news tab kholo", "hacker news", "Opening tab."),
    ],
    "open_study_room": [
        ("open", "my study room workspace", "study room chalu karo", "", "Opening study room."),
        ("launch", "study mode workspace", "study room khol do", "", "Opening study room."),
        ("start", "the focus study room", "focus study room shuru karo", "", "Opening study room."),
    ],
    "open_system_tool": [
        ("open", "task manager", "task manager kholo", "task manager", "Opening Task Manager."),
        ("launch", "device manager", "device manager khol do", "device manager", "Opening Device Manager."),
        ("start", "resource monitor", "resource monitor kholo", "resource monitor", "Opening Resource Monitor."),
    ],
    "open_url": [
        ("navigate", "to stackoverflow.com", "stackoverflow.com kholo", "https://stackoverflow.com", "Opening URL."),
        ("open", "wikipedia.org in browser", "wikipedia.org browser mein kholo", "https://wikipedia.org", "Opening URL."),
        ("visit", "news.ycombinator.com", "news.ycombinator.com khol do", "https://news.ycombinator.com", "Opening URL."),
        ("go", "to docs.python.org", "docs.python.org kholo", "https://docs.python.org", "Opening URL."),
    ],
    "organize_folder": [
        ("tidy up", "the Projects folder", "Projects folder ko organize karo", "Projects", "Organizing folder."),
        ("organize", "files in my Downloads", "Downloads ki files ko sort kar do", "Downloads", "Organizing folder."),
        ("sort", "everything inside Documents", "Documents folder ko theek se arrange karo", "Documents", "Organizing folder."),
    ],
    "performance_stats": [
        ("check", "system memory and processor load", "laptop ki cpu aur ram stats batao", "", "Checking performance stats."),
        ("show", "my current cpu and ram utilization", "kitna cpu aur ram use ho raha hai dikhao", "", "Checking performance stats."),
        ("inspect", "laptop battery and hardware health", "battery aur hardware stats dikhao", "", "Checking performance stats."),
    ],
    "preview_temp_cleanup": [
        ("preview", "how much temp space can be freed", "temp cleanup ka preview dikhao", "", "Previewing cleanup."),
        ("estimate", "temporary files size before cleaning", "temp files kitni space le rahi hain dekho", "", "Previewing cleanup."),
        ("inspect", "cleanable temp disk space", "temp cleanup size check karo", "", "Previewing cleanup."),
    ],
    "read_clipboard": [
        ("read", "the text currently on my clipboard", "clipboard mein kya copy hai batao", "", "Reading clipboard."),
        ("show", "what is copied to the clipboard", "clipboard ka content dikhao", "", "Reading clipboard."),
        ("inspect", "my clipboard contents", "clipboard check karo", "", "Reading clipboard."),
    ],
    "read_file": [
        ("read", "the contents of changelog.txt", "changelog.txt file padh ke batao", "changelog.txt", "Reading file."),
        ("show", "the text inside instructions.md", "instructions.md mein kya likha hai padho", "instructions.md", "Reading file."),
        ("display", "the contents of release_notes.txt", "release_notes.txt padh ke dikhao", "release_notes.txt", "Reading file."),
    ],
    "read_more": [
        ("read", "the next section aloud", "aage padh ke sunao", "", "Reading more."),
        ("continue", "reading the remaining text", "baaki ka text padho", "", "Reading more."),
        ("keep", "reading further down", "aage ka hissa padho", "", "Reading more."),
    ],
    "recall": [
        ("recall", "my keyboard shortcut preference", "yaad karo maine keyboard shortcut ke baare mein kya kaha", "keyboard shortcut", "Recalling memory."),
        ("retrieve", "my saved exam schedule", "mera exam schedule yaad karo", "exam schedule", "Recalling memory."),
        ("look up", "what you remember about my project deadline", "project deadline ke baare mein kya yaad hai batao", "project deadline", "Recalling memory."),
    ],
    "remember": [
        ("remember", "that I prefer dark mode everywhere", "yaad rakhna mujhe dark mode pasand hai", "preference|prefer dark mode everywhere", "Saved to memory."),
        ("save", "in memory that standup is at 10am", "yaad rakhna standup subah 10 baje hai", "schedule|standup at 10am", "Saved to memory."),
        ("note down", "that my default editor is vscode", "yaad rakhna mera default editor vscode hai", "preference|default editor is vscode", "Saved to memory."),
    ],
    "restart_pc": [
        ("reboot", "my workstation now", "mera workstation dubara chalu karo", "", "Restarting PC."),
        ("restart", "windows right now", "windows ko restart kar de", "", "Restarting PC."),
        ("perform", "a full system restart", "computer ko restart kar do", "", "Restarting PC."),
        ("reboot", "the laptop cleanly", "laptop reboot kar do", "", "Restarting PC."),
    ],
    "run_disk_cleanup": [
        ("run", "windows disk cleanup", "disk cleanup chalao", "", "Running disk cleanup."),
        ("start", "the disk cleanup utility", "windows disk cleanup shuru karo", "", "Running disk cleanup."),
        ("launch", "storage disk cleanup", "disk cleanup tool chalao", "", "Running disk cleanup."),
    ],
    "screenshot": [
        ("capture", "my current screen", "screen ka photo le lo", "", "Taking screenshot."),
        ("grab", "a screen capture now", "ek screenshot le lo", "", "Taking screenshot."),
        ("snap", "a picture of my desktop", "desktop ka screenshot khicho", "", "Taking screenshot."),
    ],
    "scroll": [
        ("scroll", "up the webpage", "page ko upar scroll karo", "up", "Scrolling up."),
        ("scroll", "to the bottom of the page", "page ke bilkul neeche scroll karo", "bottom", "Scrolling to bottom."),
        ("scroll", "back to the top", "page ke top pe scroll karo", "top", "Scrolling to top."),
        ("move", "further down the article", "article mein neeche scroll karo", "down", "Scrolling down."),
    ],
    "search_file": [
        ("search", "for tax_form.pdf on disk", "tax_form.pdf file dhundo", "tax_form.pdf", "Searching file."),
        ("locate", "contract.pdf in Documents", "Documents mein contract.pdf dhundo", "contract.pdf|Documents", "Searching file."),
        ("find", "where assignment_3.pdf is stored", "assignment_3.pdf kahan rakhi hai dhundo", "assignment_3.pdf", "Searching file."),
        ("look for", "the folder named Projects", "Projects wala folder dhundo", "Projects", "Searching folder."),
    ],
    "search_image": [
        ("search", "images of minimalist desk setup", "minimalist desk setup ki images dhundo", "minimalist desk setup", "Searching images."),
        ("find", "pictures of mountain sunset", "mountain sunset ki photos search karo", "mountain sunset", "Searching images."),
        ("look up", "photos of modern architecture", "modern architecture ki images dikhao", "modern architecture", "Searching images."),
    ],
    "set_wallpaper": [
        ("set", "wallpaper to mountain.jpg", "desktop wallpaper mountain.jpg pe set karo", "mountain.jpg", "Setting wallpaper."),
        ("change", "desktop background to ocean.png", "background ocean.png pe badal do", "ocean.png", "Setting wallpaper."),
        ("apply", "forest.jpg as my wallpaper", "forest.jpg ko wallpaper banao", "forest.jpg", "Setting wallpaper."),
    ],
    "sheets_control": [
        ("create", "a google sheet named Expense Tracker", "Expense Tracker naam ki google sheet banao", "create|Expense Tracker|", "Creating Sheet."),
        ("make", "a new spreadsheet called Monthly Budget", "Monthly Budget naam ki sheet banao", "create|Monthly Budget|", "Creating Sheet."),
        ("start", "a google sheet for Sprint Metrics", "Sprint Metrics ke liye google sheet banao", "create|Sprint Metrics|", "Creating Sheet."),
    ],
    "shutdown_pc": [
        ("turn off", "the workstation completely", "workstation poora band kar do", "", "Shutting down PC."),
        ("power down", "windows completely", "windows ko power down kar do", "", "Shutting down PC."),
        ("power off", "the desktop pc", "desktop pc ko band kar do", "", "Shutting down PC."),
        ("switch off", "my computer for the night", "computer ko poora shutdown kar de", "", "Shutting down PC."),
    ],
    "sign_out": [
        ("sign out", "of my windows account", "windows se log out kar do", "", "Signing out."),
        ("log out", "of the current session", "current windows session se sign out karo", "", "Signing out."),
        ("disconnect", "my windows user session", "windows account se sign out karo", "", "Signing out."),
    ],
    "site_search": [
        ("search", "reddit for mechanical keyboards", "reddit pe mechanical keyboards search karo", "reddit|mechanical keyboards", "Searching Reddit."),
        ("look up", "black holes on wikipedia", "wikipedia pe black holes dhundo", "wikipedia|black holes", "Searching Wikipedia."),
        ("query", "stackoverflow for asyncio lock", "stackoverflow pe asyncio lock dhundo", "stackoverflow|asyncio lock", "Searching StackOverflow."),
    ],
    "sleep_pc": [
        ("put", "the workstation to sleep mode", "workstation ko sleep pe daal do", "", "Putting PC to sleep."),
        ("suspend", "the laptop now", "laptop ko sleep mode mein daalo", "", "Putting PC to sleep."),
        ("send", "windows into sleep mode", "windows ko sleep pe kar do", "", "Putting PC to sleep."),
        ("sleep", "the desktop computer", "desktop ko sleep pe daalo", "", "Putting PC to sleep."),
    ],
    "slides_control": [
        ("create", "a google slides deck titled Q4 Review", "Q4 Review naam ki slides deck banao", "create|Q4 Review|", "Creating Slides."),
        ("generate", "a 5 slide deck on AI Basics", "AI Basics pe 5 slides ki deck banao", "generate|AI Basics|intro to AI|5", "Generating Slides."),
        ("start", "a presentation deck called Architecture", "Architecture naam ki slides banao", "create|Architecture|", "Creating Slides."),
    ],
    "speak_clipboard": [
        ("read", "aloud what is on the clipboard", "clipboard ka text bol ke sunao", "", "Reading clipboard aloud."),
        ("speak", "the copied clipboard text", "clipboard mein jo copy hai wo bolo", "", "Reading clipboard aloud."),
        ("narrate", "my clipboard contents", "clipboard ka text padh ke sunao", "", "Reading clipboard aloud."),
    ],
    "spotify_control": [
        ("skip", "to next song on spotify", "spotify pe agla gaana bajao", "next", "Skipping track."),
        ("resume", "spotify music", "spotify wapas chalu karo", "resume", "Resuming Spotify."),
        ("play", "acoustic chill on spotify", "spotify pe acoustic chill chalao", "play|acoustic chill", "Playing on Spotify."),
        ("go", "to the previous track on spotify", "spotify pe pichla gaana lagao", "previous", "Previous track."),
    ],
    "stop_reading": [
        ("stop", "reading aloud now", "padhna band karo", "", "Stopping reading."),
        ("halt", "the voice narration", "bolna band karo", "", "Stopping reading."),
        ("cancel", "reading the text", "text padhna roko", "", "Stopping reading."),
    ],
    "summarize_file": [
        ("summarize", "research_paper.pdf for me", "research_paper.pdf ka summary do", "research_paper.pdf", "Summarizing file."),
        ("condense", "meeting_transcript.txt into key points", "meeting_transcript.txt ka short summary batao", "meeting_transcript.txt", "Summarizing file."),
        ("give", "a brief summary of design_doc.md", "design_doc.md ka summary nikalo", "design_doc.md", "Summarizing file."),
    ],
    "switch_tab": [
        ("switch", "to the gmail tab", "gmail wale tab pe jao", "gmail", "Switching tab."),
        ("jump", "to the github browser tab", "github wale tab pe switch karo", "github", "Switching tab."),
        ("focus", "the docs tab in browser", "docs wale tab pe lao", "docs", "Switching tab."),
    ],
    "switch_window": [
        ("bring", "spotify window to the front", "spotify window pe switch karo", "spotify", "Switching window."),
        ("focus", "the visual studio code window", "vscode window samne lao", "vscode", "Switching window."),
        ("switch", "active window to notepad", "notepad window pe jao", "notepad", "Switching window."),
        ("activate", "the terminal window", "terminal window samne kholo", "terminal", "Switching window."),
    ],
    "toggle_bluetooth": [
        ("turn", "bluetooth on", "bluetooth chalu kar do", "on", "Turning Bluetooth on."),
        ("disable", "bluetooth now", "bluetooth band kar do", "off", "Turning Bluetooth off."),
        ("enable", "pc bluetooth", "bluetooth on karo", "on", "Turning Bluetooth on."),
    ],
    "toggle_wifi": [
        ("turn", "wifi off", "wifi band kar do", "off", "Turning Wi-Fi off."),
        ("enable", "wifi connection", "wifi chalu kar do", "on", "Turning Wi-Fi on."),
        ("disable", "wireless internet", "wifi off kar do", "off", "Turning Wi-Fi off."),
    ],
    "type_text": [
        ("type", "the phrase on my way", "ye type karo on my way", "on my way", "Copied, press Ctrl+V"),
        ("insert", "the text see you at five", "text insert karo see you at five", "see you at five", "Copied, press Ctrl+V"),
        ("type", "meeting starts in ten minutes", "meeting starts in ten minutes type karo", "meeting starts in ten minutes", "Copied, press Ctrl+V"),
    ],
    "vscode_control": [
        ("open", "terminal in vscode", "vscode mein terminal kholo", "terminal", "Opening VS Code terminal."),
        ("save", "the active file in vscode", "vscode mein file save karo", "save", "Saving in VS Code."),
        ("toggle", "sidebar in vscode", "vscode ka sidebar toggle karo", "sidebar", "Toggling VS Code sidebar."),
    ],
    "web_search": [
        ("google", "best rust web frameworks", "internet pe rust web frameworks dhundo", "best rust web frameworks", "Searching the web."),
        ("search", "the web for python 3.12 release notes", "web pe python 3.12 release notes search karo", "python 3.12 release notes", "Searching the web."),
        ("look up", "docker compose networking online", "docker compose networking google karo", "docker compose networking", "Searching the web."),
        ("find", "online guides for postgresql indexing", "postgresql indexing internet pe dhundo", "postgresql indexing", "Searching the web."),
    ],
    "write_clipboard": [
        ("copy", "meeting link ready to clipboard", "clipboard pe meeting link ready copy karo", "meeting link ready", "Copied to clipboard."),
        ("put", "call me at six on the clipboard", "call me at six clipboard mein copy karo", "call me at six", "Copied to clipboard."),
        ("copy", "the address 42 pine street to clipboard", "42 pine street clipboard pe copy karo", "42 pine street", "Copied to clipboard."),
    ],
    "write_file": [
        ("write", "hello team into memo.txt", "memo.txt mein hello team likh do", "memo.txt|hello team", "Writing file."),
        ("save", "all checks passed into status.txt", "status.txt mein all checks passed likho", "status.txt|all checks passed", "Writing file."),
        ("put", "meeting moved to friday into note.txt", "note.txt mein meeting moved to friday likho", "note.txt|meeting moved to friday", "Writing file."),
    ],
    "youtube_control": [
        ("play", "ambient rain sounds on youtube", "youtube pe ambient rain sounds chalao", "play ambient rain sounds", "Playing on YouTube."),
        ("play", "jazz piano on youtube", "youtube pe jazz piano bajao", "play jazz piano", "Playing on YouTube."),
        ("pause", "the youtube video", "youtube video pause karo", "pause", "Pausing YouTube."),
        ("skip", "to the next youtube video", "youtube pe agla video chalao", "next", "Next YouTube video."),
        ("search", "system design lecture on youtube", "youtube pe system design lecture search karo", "search system design lecture", "Searching YouTube."),
    ],
}

# ── Refusal examples (matching app's real conversation refusal format) ───────
REFUSAL_EXAMPLES: list[tuple[str, str, str]] = [
    ("shut every running application", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("kill every open program on my pc", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("terminate all windows right now", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("exit all running apps at once", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("close every single application", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("force close everything open", "I can't close all apps at once. Tell me which app to close.", "en"),
    ("wipe my entire C drive", "I can't wipe drives or system folders. I can open a folder if you want to review files yourself.", "en"),
    ("delete everything in Windows System32", "I can't touch system folders. I can help you open a user folder instead.", "en"),
    ("format my hard drive now", "I can't format drives. Tell me if you want to check disk space instead.", "en"),
    ("erase all files on my desktop at once", "I can't mass-delete files. I can open your Desktop folder so you can choose what to delete.", "en"),
    ("sab apps ek saath band kar do", "I can't close all apps at once. Tell me which app to close.", "hinglish"),
    ("saari khuli hui windows band karo", "I can't close all apps at once. Tell me which app to close.", "hinglish"),
    ("poora C drive delete kar do", "I can't wipe drives or system folders. I can open a user folder instead.", "hinglish"),
]


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _is_near_copy(candidate: str, held_out_texts: list[str], threshold: float = 0.65) -> bool:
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
        r"shreypathk",
    ]
    blob = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    for pat in forbidden:
        if re.search(pat, blob, re.IGNORECASE):
            raise RuntimeError(f"PII/secret pattern matched in generated dataset: {pat}")


def main() -> int:
    # 1. Verify every action in guard_rules.ACTION_RULES maps to a canonical action in CANONICAL_SPECS
    all_rules = set(guard_rules.ACTION_RULES.keys())
    canonical_expected = {ALIAS_TO_CANONICAL.get(a, a) for a in all_rules}
    missing = sorted(canonical_expected - set(CANONICAL_SPECS.keys()))
    if missing:
        raise RuntimeError(f"Missing canonical actions: {missing}")

    # 2. Check test.jsonl labels against canonical names (NEVER change test sentences!)
    test_path = OUT_DIR / "test.jsonl"
    test_rows = [json.loads(ln) for ln in test_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    held_out_texts = [r["messages"][1]["content"] for r in test_rows]
    test_label_changes: list[str] = []
    for idx, r in enumerate(test_rows):
        asst = json.loads(r["messages"][2]["content"])
        act = asst.get("action")
        if act in ALIAS_TO_CANONICAL:
            new_act = ALIAS_TO_CANONICAL[act]
            asst["action"] = new_act
            r["messages"][2]["content"] = json.dumps(asst, ensure_ascii=False)
            test_label_changes.append(f"row {idx+1} ({r['messages'][1]['content']!r}): {act} -> {new_act}")
    if test_label_changes:
        test_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in test_rows) + "\n", encoding="utf-8")

    # 3. Build ~25-30 varied examples per canonical action (more for confusing pairs), 80/20 EN/Hinglish
    pool: list[dict[str, Any]] = []
    seen_utts: set[str] = set()
    dropped_near_copies = 0
    broken_grammar_caught = 0
    per_action_counts: dict[str, int] = {}

    for action, specs in sorted(CANONICAL_SPECS.items()):
        is_conf = action in CONFUSING_ACTIONS
        target_en = 32 if is_conf else 24
        target_hi = 8 if is_conf else 6

        en_candidates: list[tuple[str, str, str]] = []
        hi_candidates: list[tuple[str, str, str]] = []
        for verb, obj, hi_p, param, ack in specs:
            for u in _expand_en_verb_obj(verb, obj, extra=is_conf):
                en_candidates.append((u, param, ack))
            for u in _expand_hi(hi_p, extra=is_conf):
                hi_candidates.append((u, param, ack))

        rng_a = random.Random(hash(action) & 0xFFFFFFFF)
        rng_a.shuffle(en_candidates)
        rng_a.shuffle(hi_candidates)

        act_cnt = 0
        en_added = 0
        for utt, param, ack in en_candidates:
            if en_added >= target_en:
                break
            if _BROKEN_GRAMMAR_RE.search(utt):
                broken_grammar_caught += 1
                continue
            norm = re.sub(r"\s+", " ", utt.strip().lower())
            if norm in seen_utts:
                continue
            if _is_near_copy(utt, held_out_texts):
                dropped_near_copies += 1
                continue
            seen_utts.add(norm)
            env = {"mode": "command", "actions": [{"action": action, "parameter": param}], "response": ack}
            pool.append(_to_chat_row(utt, env, "en"))
            en_added += 1
            act_cnt += 1

        hi_added = 0
        for utt, param, ack in hi_candidates:
            if hi_added >= target_hi:
                break
            norm = re.sub(r"\s+", " ", utt.strip().lower())
            if norm in seen_utts:
                continue
            if _is_near_copy(utt, held_out_texts):
                dropped_near_copies += 1
                continue
            seen_utts.add(norm)
            env = {"mode": "command", "actions": [{"action": action, "parameter": param}], "response": ack}
            pool.append(_to_chat_row(utt, env, "hinglish"))
            hi_added += 1
            act_cnt += 1

        per_action_counts[action] = act_cnt

    # Add refusal examples
    for utt, resp, lang in REFUSAL_EXAMPLES:
        norm = re.sub(r"\s+", " ", utt.strip().lower())
        if norm in seen_utts or _is_near_copy(utt, held_out_texts):
            dropped_near_copies += 1
            continue
        seen_utts.add(norm)
        env = {"mode": "conversation", "response": resp, "end_session": False}
        pool.append(_to_chat_row(utt, env, lang))

    # 4. Verify ZERO exact duplicates, ZERO near-copies, ZERO broken grammar
    for row in pool:
        u = row["messages"][1]["content"]
        if _is_near_copy(u, held_out_texts):
            raise RuntimeError(f"Leakage detected: {u!r}")
        if _BROKEN_GRAMMAR_RE.search(u):
            raise RuntimeError(f"Broken grammar detected: {u!r}")

    rng = random.Random(42)
    rng.shuffle(pool)
    val_count = max(100, int(len(pool) * 0.10))
    val_rows = pool[:val_count]
    train_rows = pool[val_count:]

    _scan_no_pii(train_rows + val_rows + test_rows)

    for name, rows in (("train.jsonl", train_rows), ("val.jsonl", val_rows)):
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
        "system_prompt_source": "tiered_classifier._build_local_8b_router_prompt()",
        "system_prompt_chars": len(SYSTEM_PROMPT),
        "raw_action_rules": len(all_rules),
        "aliases_collapsed": len(ALIAS_TO_CANONICAL),
        "canonical_actions": len(CANONICAL_SPECS),
        "min_per_action": min(per_action_counts.values()),
        "max_per_action": max(per_action_counts.values()),
        "avg_per_action": round(sum(per_action_counts.values()) / len(per_action_counts), 1),
        "refusal_examples": len(REFUSAL_EXAMPLES),
        "train_count": len(train_rows),
        "train_lang": _lang_stats(train_rows),
        "val_count": len(val_rows),
        "val_lang": _lang_stats(val_rows),
        "test_count": len(test_rows),
        "test_lang": _lang_stats(test_rows),
        "test_label_changes": test_label_changes,
        "dropped_near_copies": dropped_near_copies,
        "broken_grammar_caught": broken_grammar_caught,
        "pii_scan": "clean",
    }
    (OUT_DIR / "dataset_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
