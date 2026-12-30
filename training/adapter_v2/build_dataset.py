"""Build expanded synthetic training and validation datasets for Akira adapter-v2.

- Uses tiered_classifier._build_local_8b_router_prompt() byte-for-byte as system prompt.
- Uses the app's exact local-8B envelope format:
    {"mode":"command","actions":[{"action":"<name>","parameter":"<param>"}],"response":"<short ack>"}
- Generates ~25-30 varied examples per action (more for confusing pairs), varying wording
  AND values, strictly ~80% English / ~20% Hinglish per action.
- Reads existing training/adapter_v2/test.jsonl WITHOUT modifying it, and rejects any
  exact duplicate or near-copy (Jaccard >= 0.65) against test.jsonl.
- Scans for zero personal data, keys, file contents, or chat logs.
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

# ── Confusing pairs get extra varied wording templates (~40+ examples each) ──
CONFUSING_ACTIONS = frozenset({
    "restart_pc", "restart", "shutdown_pc", "shutdown", "sleep_pc", "lock_pc", "lock_screen",
    "open_application", "close_application",
    "search_file", "file_search", "open_file", "open_folder", "list_folder",
    "youtube_control", "spotify_control", "web_search", "open_url",
    "click", "click_element", "scroll", "switch_window",
})

# ── Diverse English wording wrappers (24 distinct structures -> ~24 EN per action) ──
EN_TEMPLATES = (
    "{p}",
    "please {p}",
    "could you {p}",
    "can you {p} for me",
    "go ahead and {p}",
    "i need you to {p}",
    "would you {p} right now",
    "hey akira, {p}",
    "akira please {p}",
    "help me {p}",
    "just {p}",
    "quickly {p}",
    "kindly {p}",
    "do me a favor and {p}",
    "let's {p}",
    "i want to {p}",
    "mind helping me {p}",
    "time to {p}",
    "can we {p} now",
    "please go and {p}",
    "could you quickly {p}",
    "hey, {p} please",
    "akira, can you {p}",
    "right away, {p}",
)

EN_EXTRA_CONFUSING = (
    "make sure to {p}",
    "specifically {p}",
    "yes, {p} now",
    "i'm asking you to {p}",
    "please just {p}",
    "hurry up and {p}",
    "don't forget to {p}",
    "execute this: {p}",
)

# ── Diverse Hinglish wording wrappers (6 distinct structures -> ~6 Hinglish per action = 20%) ──
HI_TEMPLATES = (
    "{p}",
    "zara {p}",
    "bhai {p}",
    "akira {p}",
    "please {p}",
    "ek baar {p}",
)

HI_EXTRA_CONFUSING = (
    "abhi {p}",
    "jaldi {p}",
)

# ── Multi-variant seeds per action: list of (en_phrase, hi_phrase, parameter, short_ack) ──
# Each action has 2-4 distinct value/wording variants so wording AND values both vary!
ACTION_VARIANTS: dict[str, list[tuple[str, str, str, str]]] = {
    "adjust_brightness": [
        ("set screen brightness to 80", "screen ki brightness 80 kar do", "80", "Setting brightness to 80."),
        ("dim the display to 30", "display ki brightness 30 pe kam karo", "30", "Dimming display to 30."),
        ("make the monitor brighter", "monitor ki roshni badha do", "up", "Increasing brightness."),
        ("lower the laptop screen brightness", "laptop screen ki brightness ghatao", "down", "Lowering brightness."),
    ],
    "adjust_volume": [
        ("set system volume to 45", "awaaz 45 percent pe set karo", "45", "Setting volume to 45."),
        ("turn the speakers louder", "speaker ki awaaz badha do", "+10", "Raising volume."),
        ("turn down the audio a bit", "awaaz thoda dheema kar do", "-10", "Lowering volume."),
        ("unmute the system audio", "audio unmute kar do", "unmute", "Unmuting audio."),
    ],
    "amazon_control": [
        ("search amazon for mechanical keyboard", "amazon pe mechanical keyboard dhundo", "search|mechanical keyboard", "Searching Amazon."),
        ("look up usb c hub on amazon", "amazon pe usb c hub search karo", "search|usb c hub", "Searching Amazon."),
        ("add this amazon product to cart", "ye amazon item cart mein daalo", "add to cart", "Adding to cart."),
    ],
    "background_status": [
        ("check background tasks status", "background jobs ka status dikhao", "", "Checking background tasks."),
        ("see what background jobs are running", "kaunse background tasks chal rahe hain batao", "", "Checking background status."),
    ],
    "bookmark_page": [
        ("bookmark this webpage", "is page ko bookmark kar do", "", "Bookmarking page."),
        ("save the current site to bookmarks", "ye site bookmarks mein save karo", "", "Saved bookmark."),
    ],
    "browser_control": [
        ("reload the current webpage", "browser page refresh karo", "reload", "Reloading page."),
        ("navigate back in the browser", "browser mein piche wale page pe jao", "back", "Going back."),
        ("go forward a page in browser", "browser mein aage jao", "forward", "Going forward."),
    ],
    "bulk_rename_files": [
        ("bulk rename jpg files in Photos to vacation", "saare jpg files ko vacation naam se rename karo", "jpg|vacation", "Bulk renaming files."),
        ("rename all png files to slide", "saare png files ko slide naam do", "png|slide", "Renaming PNG files."),
    ],
    "calendar_control": [
        ("show my calendar events for the next 3 days", "mere agle 3 din ke calendar events batao", "list|3", "Checking calendar."),
        ("list upcoming meetings this week", "is hafte ki meetings dikhao", "list|7", "Listing events."),
        ("schedule a team sync tomorrow at 10am", "kal subah 10 baje team sync schedule karo", "create|Team Sync|tomorrow 10:00|tomorrow 10:30|", "Creating event."),
    ],
    "clear_browser_cache": [
        ("clear browser cache", "browser ka cache saaf karo", "", "Clearing browser cache."),
        ("wipe cached web data", "web browser cache delete karo", "", "Clearing cache."),
    ],
    "clear_temp_files": [
        ("clean temporary files", "temp files saaf kar do", "", "Cleaning temp files."),
        ("remove temporary system files", "system ki temporary files hatao", "", "Cleaning temp files."),
    ],
    "click": [
        ("press the continue button", "continue button pe click karo", "continue", "Clicking continue."),
        ("tap on the save button", "save button dabao", "save", "Clicking save."),
        ("hit the upload icon", "upload icon pe click karo", "upload", "Clicking upload."),
        ("select the skip ad button", "skip ad button pe click karo", "skip ad", "Clicking skip ad."),
        ("click the profile menu", "profile menu pe click karo", "profile", "Clicking profile."),
    ],
    "click_element": [
        ("click element checkout", "element checkout pe click karo", "checkout", "Clicking checkout."),
        ("click the ui element filters", "filters element pe click karo", "filters", "Clicking filters."),
    ],
    "close_application": [
        ("close visual studio code", "visual studio code band karo", "vscode", "Closing VS Code."),
        ("exit calculator app", "calculator band kar do", "calculator", "Closing Calculator."),
        ("quit spotify player", "spotify band karo", "spotify", "Closing Spotify."),
        ("shut down discord window", "discord band kar de", "discord", "Closing Discord."),
        ("close microsoft edge", "microsoft edge band karo", "edge", "Closing Edge."),
    ],
    "close_tab": [
        ("close the wikipedia tab", "wikipedia wala tab band karo", "wikipedia", "Closing tab."),
        ("shut the current browser tab", "ye wala browser tab band karo", "", "Closing current tab."),
    ],
    "compress_files": [
        ("zip the project_alpha folder", "project_alpha folder ko zip bana do", "project_alpha|project_alpha.zip", "Compressing folder."),
        ("compress reports into a zip archive", "reports ko zip file banao", "reports|reports.zip", "Compressing files."),
    ],
    "copy_files": [
        ("copy budget.xlsx to Backup", "budget.xlsx ko Backup mein copy karo", "budget.xlsx|Backup", "Copying file."),
        ("duplicate slides.pptx into Desktop", "slides.pptx ko Desktop pe copy karo", "slides.pptx|Desktop", "Copying slides."),
    ],
    "create_file": [
        ("create a new file called todo.md", "todo.md naam ki nayi file banao", "todo.md|", "Creating file."),
        ("make an empty file named draft.txt", "draft.txt naam ki file banao", "draft.txt|", "Creating file."),
    ],
    "delete_files": [
        ("remove old_draft.docx", "old_draft.docx delete kar do", "old_draft.docx", "Opening file location."),
        ("trash temp_export.csv", "temp_export.csv hata do", "temp_export.csv", "Opening file location."),
    ],
    "docs_control": [
        ("create a google doc titled Sprint Plan", "Sprint Plan naam ka google doc banao", "create|Sprint Plan|", "Creating Google Doc."),
        ("generate a google doc about clean architecture", "clean architecture pe google doc banao", "generate|Clean Architecture|overview of clean architecture|short", "Generating Doc."),
    ],
    "download_image": [
        ("download the first image result", "pehli photo download kar do", "1|Pictures", "Downloading image."),
        ("save the second picture to Pictures", "dusri image Pictures mein save karo", "2|Pictures", "Downloading image."),
    ],
    "edit_file": [
        ("replace foo with bar in config.txt", "config.txt mein foo ko bar se badlo", "config.txt|foo|bar", "Editing file."),
        ("change draft to final in readme.md", "readme.md mein draft ko final karo", "readme.md|draft|final", "Editing file."),
    ],
    "empty_recycle_bin": [
        ("empty the recycle bin", "recycle bin khaali kar do", "", "Emptying recycle bin."),
        ("clear out deleted items in recycle bin", "recycle bin saaf karo", "", "Emptying recycle bin."),
    ],
    "extract_files": [
        ("unzip archive.zip into Downloads", "archive.zip ko Downloads mein extract karo", "archive.zip|Downloads", "Extracting archive."),
        ("unpack bundle.zip here", "bundle.zip ko unzip kar do", "bundle.zip|.", "Extracting archive."),
    ],
    "file_search": [
        ("locate quarterly_report.pdf on my drive", "quarterly_report.pdf kahan hai dhundo", "quarterly_report.pdf", "Searching files."),
        ("find where presentation_v2.pptx is saved", "presentation_v2.pptx kahan save hai dhundo", "presentation_v2.pptx", "Searching files."),
    ],
    "file_to_doc": [
        ("turn lecture_notes.txt into a google doc", "lecture_notes.txt se google doc banao", "lecture_notes.txt|Lecture Notes|extract", "Converting to Doc."),
        ("convert outline.md into a google document", "outline.md ko google doc mein badlo", "outline.md|Outline|extract", "Converting to Doc."),
    ],
    "fill": [
        ("fill the email field with test@example.com", "email box mein test@example.com bharo", "email|test@example.com", "Filling field."),
        ("enter rust lang in the search box", "search box mein rust lang bharo", "search|rust lang", "Filling search."),
    ],
    "fill_input": [
        ("fill input username with demo_user", "username input mein demo_user likho", "username|demo_user", "Filling input."),
        ("put Roadmap into the title input", "title input box mein Roadmap daalo", "title|Roadmap", "Filling input."),
    ],
    "flipkart_control": [
        ("search flipkart for wireless mouse", "flipkart pe wireless mouse dhundo", "search|wireless mouse", "Searching Flipkart."),
        ("look for laptop stand on flipkart", "flipkart pe laptop stand search karo", "search|laptop stand", "Searching Flipkart."),
    ],
    "folder_search": [
        ("find the folder named Projects", "Projects wala folder dhundo", "Projects", "Searching folder."),
        ("locate the Assignments directory", "Assignments folder kahan hai dhundo", "Assignments", "Searching folder."),
    ],
    "forget": [
        ("forget my old coffee preference", "ye baat bhool jao ki mujhe coffee pasand hai", "coffee preference", "Forgetting memory."),
        ("erase what you saved about my old address", "purane address wali memory hatao", "old address", "Forgetting memory."),
    ],
    "generate_to_clipboard": [
        ("draft a short thank you message to clipboard", "clipboard ke liye ek thank you message likh do", "short thank you message", "Generating to clipboard."),
        ("write a concise developer bio to clipboard", "clipboard pe ek short bio likh do", "concise developer bio", "Generating to clipboard."),
    ],
    "github_control": [
        ("search github repos for fastapi", "github pe fastapi repos dhundo", "search repos|fastapi", "Searching GitHub."),
        ("list my open github pull requests", "mere open github pull requests dikhao", "list prs|", "Listing PRs."),
        ("create a github branch named fix-ui", "github pe naya branch fix-ui banao", "create branch|fix-ui", "Creating branch."),
    ],
    "gmail_compose": [
        ("draft an email to alex about project timeline", "alex ko project timeline pe email draft karo", "generate|alex|Project Timeline|update on project timeline", "Drafting email."),
        ("compose a mail to priya about tomorrow meeting", "priya ko kal ki meeting ka email draft karo", "generate|priya|Tomorrow Meeting|confirming meeting time", "Drafting email."),
    ],
    "gmail_control": [
        ("check my unread emails", "mere unread emails dikhao", "unread|5", "Checking Gmail."),
        ("search gmail for flight tickets", "gmail mein flight tickets dhundo", "search|flight tickets", "Searching Gmail."),
    ],
    "hibernate": [
        ("hibernate the computer", "laptop ko hibernate karo", "", "Hibernating."),
        ("enter hibernation mode now", "system hibernate kar do", "", "Hibernating."),
    ],
    "hibernate_pc": [
        ("put the pc into hibernation", "pc hibernate mode mein daalo", "", "Hibernating PC."),
        ("hibernate my windows pc", "windows pc ko hibernate karo", "", "Hibernating PC."),
    ],
    "index_stats": [
        ("show file index statistics", "file index stats dikhao", "", "Checking index stats."),
        ("how many files are indexed", "kitni files index hui hain batao", "", "Checking index stats."),
    ],
    "insert_text": [
        ("insert the text see you at five", "text insert karo see you at five", "see you at five", "Copied, press Ctrl+V."),
        ("insert thanks for the update", "thanks for the update insert karo", "thanks for the update", "Copied, press Ctrl+V."),
    ],
    "list_folder": [
        ("list files inside Documents", "Documents folder ki files dikhao", "Documents", "Listing folder."),
        ("show what is inside Desktop folder", "Desktop folder ke andar kya hai dikhao", "Desktop", "Listing folder."),
        ("display contents of Pictures directory", "Pictures folder ka content dikhao", "Pictures", "Listing folder."),
    ],
    "list_tabs": [
        ("show all open tabs in browser", "kaunse browser tabs khule hain batao", "", "Listing tabs."),
        ("what tabs do i have open right now", "abhi kaunse tabs khule hain", "", "Listing tabs."),
    ],
    "lock_pc": [
        ("lock the workstation", "workstation lock kar do", "", "Locking PC."),
        ("lock windows right now", "windows lock karo", "", "Locking PC."),
        ("secure my computer immediately", "computer ko lock kar de", "", "Locking PC."),
    ],
    "lock_screen": [
        ("lock the display screen", "screen lock karo", "", "Locking screen."),
        ("put the screen on lock", "display screen lock kar do", "", "Locking screen."),
    ],
    "manage_index_scope": [
        ("exclude node_modules from file index", "node_modules ko file index se hatao", "exclude|node_modules", "Updating index scope."),
        ("include Projects folder in file index", "Projects folder ko index mein jodo", "include|Projects", "Updating index scope."),
    ],
    "maximize_window": [
        ("maximize the current window", "window ko full screen bada karo", "", "Maximizing window."),
        ("make this window full size", "is window ko maximize kar do", "", "Maximizing window."),
    ],
    "meet_control": [
        ("mute my microphone in google meet", "google meet pe mic mute kar do", "mute", "Muting mic."),
        ("leave the google meet call", "google meet call chhod do", "leave", "Leaving Meet."),
        ("turn off camera in google meet", "meet pe camera band kar do", "camera off", "Turning camera off."),
    ],
    "minimize_window": [
        ("minimize this window", "is window ko minimize karo", "", "Minimizing window."),
        ("hide the active window to taskbar", "current window ko neeche minimize karo", "", "Minimizing window."),
    ],
    "move_files": [
        ("move receipt.pdf to Taxes", "receipt.pdf ko Taxes folder mein move karo", "receipt.pdf|Taxes", "Moving file."),
        ("shift screenshot.png into Pictures", "screenshot.png ko Pictures mein daalo", "screenshot.png|Pictures", "Moving file."),
    ],
    "netflix_control": [
        ("search netflix for dark", "netflix pe dark search karo", "search|dark", "Searching Netflix."),
        ("play stranger things on netflix", "netflix pe stranger things chalao", "play title|stranger things", "Playing on Netflix."),
    ],
    "new_tab": [
        ("open a fresh browser tab", "naya browser tab kholo", "", "Opening new tab."),
        ("create a new tab in browser", "browser mein ek naya tab khol do", "", "Opening new tab."),
    ],
    "obsidian_control": [
        ("search obsidian for distributed systems", "obsidian mein distributed systems dhundo", "search|distributed systems", "Searching Obsidian."),
        ("read Daily Log note in obsidian", "obsidian mein Daily Log note padho", "read|Daily Log", "Reading note."),
    ],
    "office_control": [
        ("open microsoft word", "microsoft word kholo", "word|open", "Opening Word."),
        ("launch microsoft excel", "excel spreadsheet khol do", "excel|open", "Opening Excel."),
        ("open powerpoint presentation app", "powerpoint khol do", "powerpoint|open", "Opening PowerPoint."),
    ],
    "open_application": [
        ("launch visual studio code", "visual studio code kholo", "vscode", "Opening VS Code."),
        ("start calculator app", "calculator chalu karo", "calculator", "Opening Calculator."),
        ("open spotify music app", "spotify khol do", "spotify", "Opening Spotify."),
        ("run discord desktop app", "discord chalu karo", "discord", "Opening Discord."),
        ("launch vlc media player", "vlc player kholo", "vlc", "Opening VLC."),
    ],
    "open_file": [
        ("open budget_2026.xlsx", "budget_2026.xlsx khol do", "budget_2026.xlsx", "Opening file."),
        ("launch syllabus.pdf", "syllabus.pdf file kholo", "syllabus.pdf", "Opening file."),
        ("open architecture_diagram.png", "architecture_diagram.png khol do", "architecture_diagram.png", "Opening file."),
        ("open presentation.pptx", "presentation.pptx kholo", "presentation.pptx", "Opening file."),
    ],
    "open_folder": [
        ("open the Documents directory", "Documents folder khol do", "Documents", "Opening folder."),
        ("show me the Pictures folder", "Pictures folder kholo", "Pictures", "Opening folder."),
        ("open Desktop folder in explorer", "Desktop folder explorer mein kholo", "Desktop", "Opening folder."),
    ],
    "open_settings": [
        ("open windows settings", "system settings kholo", "", "Opening Settings."),
        ("launch pc settings panel", "windows settings app khol do", "", "Opening Settings."),
    ],
    "open_site_tab": [
        ("open the reddit tab", "reddit site tab kholo", "reddit", "Opening Reddit tab."),
        ("open the linkedin site tab", "linkedin ka tab khol do", "linkedin", "Opening LinkedIn tab."),
    ],
    "open_study_room": [
        ("open my study room workspace", "study room chalu karo", "", "Opening study room."),
        ("launch study mode workspace", "study room khol do", "", "Opening study room."),
    ],
    "open_system_tool": [
        ("open task manager", "task manager kholo", "task manager", "Opening Task Manager."),
        ("launch device manager", "device manager khol do", "device manager", "Opening Device Manager."),
    ],
    "open_url": [
        ("navigate to stackoverflow.com", "stackoverflow.com kholo", "https://stackoverflow.com", "Opening URL."),
        ("open wikipedia.org in browser", "wikipedia.org browser mein kholo", "https://wikipedia.org", "Opening URL."),
        ("go to news.ycombinator.com", "news.ycombinator.com khol do", "https://news.ycombinator.com", "Opening URL."),
    ],
    "organize_files": [
        ("organize files in my Downloads", "Downloads ki files ko sort kar do", "Downloads", "Organizing files."),
        ("sort all files on Desktop", "Desktop ki files organize karo", "Desktop", "Organizing files."),
    ],
    "organize_folder": [
        ("tidy up the Projects folder", "Projects folder ko organize karo", "Projects", "Organizing folder."),
        ("clean and organize Documents folder", "Documents folder ko theek se arrange karo", "Documents", "Organizing folder."),
    ],
    "performance_stats": [
        ("check system memory and processor load", "laptop ki cpu aur ram stats batao", "", "Checking performance stats."),
        ("how much ram and cpu am i using", "kitna cpu aur ram use ho raha hai", "", "Checking performance stats."),
    ],
    "preview_temp_cleanup": [
        ("preview how much temp space can be freed", "temp cleanup ka preview dikhao", "", "Previewing cleanup."),
        ("check temporary files size before cleaning", "temp files kitni space le rahi hain dekho", "", "Previewing cleanup."),
    ],
    "read_clipboard": [
        ("what is currently copied on my clipboard", "clipboard mein kya copy hai batao", "", "Reading clipboard."),
        ("show me the text on my clipboard", "clipboard ka content dikhao", "", "Reading clipboard."),
    ],
    "read_file": [
        ("read the contents of changelog.txt", "changelog.txt file padh ke batao", "changelog.txt", "Reading file."),
        ("show what is written in instructions.md", "instructions.md mein kya likha hai padho", "instructions.md", "Reading file."),
    ],
    "read_more": [
        ("read the next section aloud", "aage padh ke sunao", "", "Reading more."),
        ("continue reading the rest", "baaki ka text padho", "", "Reading more."),
    ],
    "recall": [
        ("what do you remember about my keyboard shortcut", "yaad karo maine keyboard shortcut ke baare mein kya kaha", "keyboard shortcut", "Recalling memory."),
        ("recall my saved exam schedule", "mera exam schedule yaad karo", "exam schedule", "Recalling memory."),
    ],
    "remember": [
        ("remember that I prefer dark mode everywhere", "yaad rakhna mujhe dark mode pasand hai", "preference|prefer dark mode everywhere", "Saved to memory."),
        ("save in memory that standup is at 10am", "yaad rakhna standup subah 10 baje hai", "schedule|standup at 10am", "Saved to memory."),
    ],
    "restart": [
        ("reboot the system now", "system ko reboot kar do", "", "Restarting."),
        ("do a fresh reboot of windows", "windows ko dubara reboot karo", "", "Restarting."),
    ],
    "restart_pc": [
        ("reboot my workstation now", "mera workstation dubara chalu karo", "", "Restarting PC."),
        ("do a full system restart", "computer ko restart kar do", "", "Restarting PC."),
        ("restart windows right now", "windows ko restart kar de", "", "Restarting PC."),
        ("reboot the laptop please", "laptop reboot kar do", "", "Restarting PC."),
    ],
    "run_disk_cleanup": [
        ("run windows disk cleanup", "disk cleanup chalao", "", "Running disk cleanup."),
        ("start the disk cleanup utility", "windows disk cleanup shuru karo", "", "Running disk cleanup."),
    ],
    "screenshot": [
        ("capture my current screen", "screen ka photo le lo", "", "Taking screenshot."),
        ("grab a screen capture now", "ek screenshot le lo", "", "Taking screenshot."),
    ],
    "scroll": [
        ("scroll up the webpage", "page ko upar scroll karo", "up", "Scrolling up."),
        ("scroll to the bottom of the page", "page ke bilkul neeche scroll karo", "bottom", "Scrolling to bottom."),
        ("scroll back to the top", "page ke top pe scroll karo", "top", "Scrolling to top."),
    ],
    "search_file": [
        ("search for tax_form.pdf on disk", "tax_form.pdf file dhundo", "tax_form.pdf", "Searching file."),
        ("look for contract.pdf in Documents", "Documents mein contract.pdf dhundo", "contract.pdf|Documents", "Searching file."),
        ("where is my assignment_3.pdf stored", "assignment_3.pdf kahan rakhi hai dhundo", "assignment_3.pdf", "Searching file."),
        ("find all files matching backup_2025", "backup_2025 naam ki files dhundo", "backup_2025", "Searching file."),
    ],
    "search_image": [
        ("search images of minimalist desk setup", "minimalist desk setup ki images dhundo", "minimalist desk setup", "Searching images."),
        ("find pictures of mountain sunset", "mountain sunset ki photos search karo", "mountain sunset", "Searching images."),
    ],
    "set_wallpaper": [
        ("set wallpaper to mountain.jpg", "desktop wallpaper mountain.jpg pe set karo", "mountain.jpg", "Setting wallpaper."),
        ("change desktop background to ocean.png", "background ocean.png pe badal do", "ocean.png", "Setting wallpaper."),
    ],
    "sheets_control": [
        ("create a google sheet named Expense Tracker", "Expense Tracker naam ki google sheet banao", "create|Expense Tracker|", "Creating Sheet."),
        ("make a new spreadsheet called Monthly Budget", "Monthly Budget naam ki sheet banao", "create|Monthly Budget|", "Creating Sheet."),
    ],
    "shutdown": [
        ("power off the machine", "machine ko power off kar do", "", "Shutting down."),
        ("switch off the system completely", "system ko poora band karo", "", "Shutting down."),
    ],
    "shutdown_pc": [
        ("turn off the workstation completely", "workstation poora band kar do", "", "Shutting down PC."),
        ("power down windows completely", "windows ko power down kar do", "", "Shutting down PC."),
        ("turn off my computer for the night", "computer ko poora shutdown kar de", "", "Shutting down PC."),
        ("power off the desktop pc", "desktop pc ko band kar do", "", "Shutting down PC."),
    ],
    "sign_out": [
        ("sign out of windows account", "windows se log out kar do", "", "Signing out."),
        ("log out of my current session", "current windows session se sign out karo", "", "Signing out."),
    ],
    "site_search": [
        ("search reddit for mechanical keyboards", "reddit pe mechanical keyboards search karo", "reddit|mechanical keyboards", "Searching Reddit."),
        ("look up black holes on wikipedia", "wikipedia pe black holes dhundo", "wikipedia|black holes", "Searching Wikipedia."),
    ],
    "sleep_pc": [
        ("put the workstation to sleep mode", "workstation ko sleep pe daal do", "", "Putting PC to sleep."),
        ("suspend the laptop now", "laptop ko sleep mode mein daalo", "", "Putting PC to sleep."),
        ("put windows to sleep", "windows ko sleep pe kar do", "", "Putting PC to sleep."),
    ],
    "slides_control": [
        ("create a google slides deck titled Q4 Review", "Q4 Review naam ki slides deck banao", "create|Q4 Review|", "Creating Slides."),
        ("generate a 5 slide deck on AI Basics", "AI Basics pe 5 slides ki deck banao", "generate|AI Basics|intro to AI|5", "Generating Slides."),
    ],
    "speak_clipboard": [
        ("read aloud what is on the clipboard", "clipboard ka text bol ke sunao", "", "Reading clipboard aloud."),
        ("speak the copied clipboard text", "clipboard mein jo copy hai wo bolo", "", "Reading clipboard aloud."),
    ],
    "spotify_control": [
        ("skip to next song on spotify", "spotify pe agla gaana bajao", "next", "Skipping track."),
        ("resume spotify music", "spotify wapas chalu karo", "resume", "Resuming Spotify."),
        ("play acoustic chill on spotify", "spotify pe acoustic chill chalao", "play|acoustic chill", "Playing on Spotify."),
        ("go to the previous track on spotify", "spotify pe pichla gaana lagao", "previous", "Previous track."),
    ],
    "stop_reading": [
        ("stop reading aloud", "padhna band karo", "", "Stopping reading."),
        ("quiet, stop speaking the text", "bolna band karo", "", "Stopping reading."),
    ],
    "summarize_file": [
        ("summarize research_paper.pdf for me", "research_paper.pdf ka summary do", "research_paper.pdf", "Summarizing file."),
        ("give me a summary of meeting_transcript.txt", "meeting_transcript.txt ka short summary batao", "meeting_transcript.txt", "Summarizing file."),
    ],
    "switch_tab": [
        ("switch to the gmail tab", "gmail wale tab pe jao", "gmail", "Switching tab."),
        ("jump to the github browser tab", "github wale tab pe switch karo", "github", "Switching tab."),
    ],
    "switch_window": [
        ("bring spotify window to the front", "spotify window pe switch karo", "spotify", "Switching window."),
        ("focus the visual studio code window", "vscode window samne lao", "vscode", "Switching window."),
        ("switch active window to notepad", "notepad window pe jao", "notepad", "Switching window."),
    ],
    "toggle_bluetooth": [
        ("turn bluetooth on", "bluetooth chalu kar do", "on", "Turning Bluetooth on."),
        ("disable bluetooth now", "bluetooth band kar do", "off", "Turning Bluetooth off."),
    ],
    "toggle_wifi": [
        ("turn wifi off", "wifi band kar do", "off", "Turning Wi-Fi off."),
        ("enable wifi connection", "wifi chalu kar do", "on", "Turning Wi-Fi on."),
    ],
    "type_text": [
        ("type the phrase on my way", "ye type karo on my way", "on my way", "Copied, press Ctrl+V."),
        ("type meeting starts in ten minutes", "meeting starts in ten minutes type karo", "meeting starts in ten minutes", "Copied, press Ctrl+V."),
    ],
    "vscode_control": [
        ("open terminal in vscode", "vscode mein terminal kholo", "terminal", "Opening VS Code terminal."),
        ("save the active file in vscode", "vscode mein file save karo", "save", "Saving in VS Code."),
    ],
    "web_search": [
        ("google best rust web frameworks", "internet pe rust web frameworks dhundo", "best rust web frameworks", "Searching the web."),
        ("search the web for python 3.12 release notes", "web pe python 3.12 release notes search karo", "python 3.12 release notes", "Searching the web."),
        ("look up docker compose networking online", "docker compose networking google karo", "docker compose networking", "Searching the web."),
    ],
    "write_clipboard": [
        ("copy meeting link ready to clipboard", "clipboard pe meeting link ready copy karo", "meeting link ready", "Copied to clipboard."),
        ("put call me at six on the clipboard", "call me at six clipboard mein copy karo", "call me at six", "Copied to clipboard."),
    ],
    "write_file": [
        ("write hello team into memo.txt", "memo.txt mein hello team likh do", "memo.txt|hello team", "Writing file."),
        ("save all checks passed into status.txt", "status.txt mein all checks passed likho", "status.txt|all checks passed", "Writing file."),
    ],
    "write_text": [
        ("write text good morning everyone", "text likho good morning everyone", "good morning everyone", "Copied, press Ctrl+V."),
        ("write out see you tomorrow", "see you tomorrow likh do", "see you tomorrow", "Copied, press Ctrl+V."),
    ],
    "youtube_control": [
        ("play ambient rain sounds on youtube", "youtube pe ambient rain sounds chalao", "play ambient rain sounds", "Playing on YouTube."),
        ("play jazz piano on youtube", "youtube pe jazz piano bajao", "play jazz piano", "Playing on YouTube."),
        ("pause the youtube video", "youtube video pause karo", "pause", "Pausing YouTube."),
        ("skip to the next youtube video", "youtube pe agla video chalao", "next", "Next YouTube video."),
        ("search system design lecture on youtube", "youtube pe system design lecture search karo", "search system design lecture", "Searching YouTube."),
    ],
}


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
    all_actions = set(guard_rules.ACTION_RULES.keys())
    covered = set(ACTION_VARIANTS.keys())
    missing = sorted(all_actions - covered)
    if missing:
        raise RuntimeError(f"Missing actions from ACTION_VARIANTS: {missing}")

    # 1. Read existing test.jsonl WITHOUT modifying it
    test_path = OUT_DIR / "test.jsonl"
    if not test_path.exists():
        raise RuntimeError(f"Expected existing held-out test set at {test_path}")
    test_rows = [json.loads(ln) for ln in test_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    held_out_texts = [r["messages"][1]["content"] for r in test_rows]

    # 2. Build ~25-30 varied examples per action (more for confusing pairs), strictly 80% EN / 20% Hinglish
    pool: list[dict[str, Any]] = []
    seen_utts: set[str] = set()
    dropped_near_copies = 0
    per_action_counts: dict[str, int] = {}

    for action, variants in sorted(ACTION_VARIANTS.items()):
        is_confusing = action in CONFUSING_ACTIONS
        en_tmpls = EN_TEMPLATES + (EN_EXTRA_CONFUSING if is_confusing else ())
        hi_tmpls = HI_TEMPLATES + (HI_EXTRA_CONFUSING if is_confusing else ())
        n_var = len(variants)
        act_cnt = 0

        # English (~24 for normal, ~32 for confusing)
        for idx, tmpl in enumerate(en_tmpls):
            en_p, _hi_p, param, ack = variants[idx % n_var]
            utt = tmpl.format(p=en_p)
            norm = re.sub(r"\s+", " ", utt.strip().lower())
            if norm in seen_utts:
                continue
            if _is_near_copy(utt, held_out_texts):
                dropped_near_copies += 1
                continue
            seen_utts.add(norm)
            env = {"mode": "command", "actions": [{"action": action, "parameter": param}], "response": ack}
            pool.append(_to_chat_row(utt, env, "en"))
            act_cnt += 1

        # Hinglish (~6 for normal, ~8 for confusing -> 80/20 ratio)
        for idx, tmpl in enumerate(hi_tmpls):
            _en_p, hi_p, param, ack = variants[idx % n_var]
            utt = tmpl.format(p=hi_p)
            norm = re.sub(r"\s+", " ", utt.strip().lower())
            if norm in seen_utts:
                continue
            if _is_near_copy(utt, held_out_texts):
                dropped_near_copies += 1
                continue
            seen_utts.add(norm)
            env = {"mode": "command", "actions": [{"action": action, "parameter": param}], "response": ack}
            pool.append(_to_chat_row(utt, env, "hinglish"))
            act_cnt += 1

        per_action_counts[action] = act_cnt

    # 3. Verify ZERO exact duplicates or near-copies against test.jsonl
    for row in pool:
        u = row["messages"][1]["content"]
        if _is_near_copy(u, held_out_texts):
            raise RuntimeError(f"Leakage detected: {u!r}")

    # 4. Deterministic 90/10 train/val split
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
        "actions_total": len(all_actions),
        "actions_covered": len(covered),
        "min_per_action": min(per_action_counts.values()),
        "max_per_action": max(per_action_counts.values()),
        "avg_per_action": round(sum(per_action_counts.values()) / len(per_action_counts), 1),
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
