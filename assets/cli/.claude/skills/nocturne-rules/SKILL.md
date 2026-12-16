---
name: nocturne-rules
description: Add, change, list or remove this project's coding rules in .nocturne/rules. Nocturne loads every rule when a session starts and reviews the lines each turn added against them, sending the agent back to fix a broken rule. Use when the user says add a rule, rule, never/always use X in code, or remove a rule.
disable-model-invocation: true
---

# Nocturne Rules

Everything after the command is the rule, in the user's own words, or
`list`, or `remove <name>`. If nothing was given, list the rules.

Rules live in `.nocturne/rules/<name>.md` under the directory this session
was started in, one rule per file. This skill's own files ship inside the
Nocturne app and are not part of the project: never search or read the
folder they live in.

What Nocturne does with them, by itself:

- **Session start** (startup, resume, clear, compact): every rule is loaded
  as one line, with an instruction to apply them strictly all session.
- **After every edit, in the background:** the lines the session added
  are matched with each rule's `forbid` pattern, and the agent is told
  privately (context the user doesn't see) what to fix, which rules to
  check itself and which command will run at the end.
- **Every turn's end (the Stop hook, like a reviewer):** each rule's
  `command` runs on the changed files and everything is checked again.
  Only what is still broken sends the agent back, with one short line,
  up to 3 times. The turn then ends with one printed report line: passed
  (or not passed, naming the unmet rules), how many files, and which
  rules applied, by pattern, command or the agent's own check.

This only writes rule files. Do not change source code to satisfy a new
rule unless the user asks; existing code is only reviewed once it is edited.
Use exactly these tools and nothing else:

- Claude: Glob or Read to list and read, Write or Edit to save, Bash `rm`
  to remove and Bash to test a rule.
- Codex: a plain shell command to list, read and test, and `apply_patch` to
  save or delete. In `apply_patch`, every line of an added file starts with
  `+`, the frontmatter `---` lines included.

## Adding a rule

1. List `.nocturne/rules/` and read each rule's frontmatter. If a rule
   already covers the same subject, change that file instead of adding one.
2. Write `.nocturne/rules/<name>.md`:

       ---
       name: <name>
       description: <the rule, one imperative sentence, at most 160 characters>
       files: <comma-separated globs it applies to; omit for every file>
       exclude: <comma-separated globs it never applies to; optional>
       forbid: <a Python regular expression no added line may match; optional>
       command: <a shell command that must exit 0; optional>
       ---

       <optional: why, and one bad and one good example>

   - `name`: 2 to 5 lowercase words joined by hyphens, equal to the file
     name without `.md` (`no-any-types`, `no-console-log`).
   - `description`: the rule itself, as the agent should read it, with the
     fix: "Avoid `any` in TypeScript types; use `unknown`, a generic or a
     precise type". This is the line loaded at session start.
   - `files`: match by file name or path (`*.ts, *.tsx`, `src/**/*.py`).
     Always set it when the rule is about one language.
   - `forbid`: give one whenever a pattern can find the broken code
     reliably. It is matched against each added line on its own, with the
     line's comment removed (add `comments: include` to check comments too).
     Write it narrow: a pattern that also hits correct code makes the agent
     rewrite correct code. Use one regex with `|` for several forms. Write
     it without surrounding quotes.
   - `command`: for rules a tool decides (a linter, a type check, a test).
     It runs from the project root with the changed files as arguments
     (`"$@"`), within 20 seconds, and its last output lines are shown when it
     fails. Example: `command: npx eslint --no-eslintrc --rule 'no-console: error' "$@"`.
   - Neither `forbid` nor `command`: the agent reviews its own changes
     against the description once per turn. Use this only for rules no
     pattern or tool can check ("prefer early returns").

3. Test the rule before you reply:

       "${NOCTURNE_HOOK_PYTHON:-python3}" "$NOCTURNE_HOOK" --check-rules . [file ...]

   With no files it checks every project file the rule's `files` match.
   Also try it on a scratch file holding one line that must be caught and
   one that must not (in the session's temporary folder, never the project),
   by naming that file. Fix the pattern until both are right. Hits in
   existing code are fine to report: they are only reviewed when edited.

Example, for "avoid using any in types":

    ---
    name: no-any-types
    description: Avoid `any` in TypeScript types; use `unknown`, a generic or a precise type
    files: *.ts, *.tsx, *.mts, *.cts
    exclude: *.d.ts
    forbid: (:\s*any\b|\bas\s+any\b|<any\b|\bany\[\]|,\s*any\s*[>,)])
    ---

## Listing

Read each rule's frontmatter and print one line per rule:
`<name>: <description> [files] (forbid | command | reviewed by the agent)`.

## Removing

When the request starts with `remove`, `delete` or `forget`, find the rule
that matches what follows and delete its file. If none matches, say so; if
more than one might, name them and ask which.

## Reply

One line per rule changed, nothing else:

    Rule added: <name>: <description> (<forbid | command | reviewed by the agent>; <N> existing hits)

or `Rule updated: ...`, or `Rule removed: <name>`. Do not explain the rule
system. New sessions load the rule; a running session gets it reviewed at
its next turn's end.
