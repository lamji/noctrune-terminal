---
name: notes-feature
description: Notes are a rail tab group after Terminals, saved as Markdown files outside the project
type: fact
keywords: notes, note-taking, notion, notespanel, paste, markdown, ctrl+shift+j
---

Notes is a workspace tab group. Its rail button sits right after Terminals (`TAB_GROUPS` in `nocturne.py`), and Ctrl+Shift+J opens the group or toggles its list.
Its side list has search that matches contents, followed by OPEN notes and the workspace's other NOTES. Clicking Notes again hides or shows the list.
Start with a blank note or use *Paste as note* to fill its body from the clipboard. Edit the title and Markdown body in the note tab, and use **Copy** to copy the text.
Each note is a timestamped Markdown file under `notes/<project path slug>/` beside `workspace.json` (`~/.config/nocturne/` by default). Titled notes begin with `# Title` and a blank line. Untitled notes contain only the body.
Notes autosave 500 ms after a change using a temporary file and an atomic replacement. Closing an empty note deletes its file. The first time a workspace starts after a restart, it restores saved note tabs whose files still exist. Opening a project from a paired phone can trigger this restoration in the background.
Decided with the user on 2026-10-19.
Check: `.nocturne/reports/20261019-095222-notes-feature.md` (full flow trace)
