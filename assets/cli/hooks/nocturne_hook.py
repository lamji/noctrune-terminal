#!/usr/bin/env python3
"""The hooks of the Claude, Codex and Gemini sessions Nocturne starts.

    nocturne_hook.py session-start|prompt|pre-tool|post-tool|stop claude|codex|gemini    (event JSON on stdin)
    nocturne_hook.py --diff                                                              (impact of the working-tree diff)

Nocturne hands each CLI these hooks on its own command line (Claude: --settings, Codex: -c), so nothing is
written to ~/.claude or ~/.codex settings; Gemini has no such switch, so its hooks come with Nocturne's extension
(see gemini_event() and gemini_output() for how its events and answers differ). What each hook may do is read from the Nocturne settings file named
by NOCTURNE_TOOLS on every call, so a toggle in the Skills & Hooks screen applies to running sessions too.

Plain Python, standard library only: it runs on the interpreter Nocturne itself runs on. A hook never fails a
session: anything unexpected lets the tool call, prompt or stop go ahead.
"""
import ast
from collections import deque
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import socket
import subprocess
import sys
import time
import tokenize
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORTS = '.nocturne/reports'
MEMORY = '.nocturne/memory'
COMMAND = {'claude': '/', 'codex': '$', 'gemini': '/'}
AGENT_CLIS = ('claude', 'codex', 'gemini')  # The CLIs whose own turn loop these hooks follow (Nocturne Agent keeps its own).
STDIN_WAIT = 1.5  # A shell may hand over a stdin it never closes; the event is optional.
APPROVAL_WAIT = 120  # Seconds a Codex or Gemini command waits for an answer in Nocturne before it is refused.
PROJECT = None  # The session's directory, for the activity log.

# The hooks Nocturne ships. Each can be switched off in agent-tools.json. None of them loads a skill by itself.
BUILTIN_HOOKS = (
    {'id': 'scope-lock', 'name': 'Scope lock', 'when': 'Before edits',
     'what': 'Loads the user\'s scope rule with each prompt before edit checks. An edit is paused only if that '
             'prompt context was missed; ordinary reads, commands and edits proceed normally.'},
    {'id': 'session-context', 'name': 'Reports after a compact', 'when': 'After a compact',
     'what': 'Loads the session\'s own flow reports again once its conversation is compacted. Nothing is added when a '
             'session starts or resumes.'},
    {'id': 'project-memory', 'name': 'Recall project memory', 'when': 'Before each task prompt',
     'what': 'Loads saved project corrections and facts before investigation, with corrections first and a bounded context.'},
    {'id': 'notes-first', 'name': 'Notes before code search', 'when': 'Before a code search',
     'what': 'When saved notes cover the request or the search, the code search is refused and the notes are given to the agent '
             'again, once for each note, so it answers from them first. A prompt that asks to search the code is not stopped.'},
    {'id': 'notes-before-checks', 'name': 'Notes before checks and tests', 'when': 'Before a check or test run',
     'what': 'Before the agent runs a test suite or a check script, the saved notes that cover the request or say how this '
             'project is checked are given to it again, once for each note, so it follows them first (for example which check '
             'to run, and the full suite only when asked). A prompt that asks to run the tests or checks is not stopped.'},
    {'id': 'impact-check', 'name': 'Impact check', 'when': 'Before and after a file edit',
     'what': 'Lists every place in the repository that calls, imports or references the code an edit changes '
             '(Python, JavaScript, TypeScript), so the edit does not break them. Never blocks the edit.'},
    {'id': 'report-upkeep', 'name': 'Keep reports current', 'when': 'Turn end',
     'what': 'When a cited file changed, a private background CLI updates affected flow reports. '
             'The visible agent turn ends normally; failed jobs stay queued for a later retry.'},
    {'id': 'memory-upkeep', 'name': 'Keep memory current', 'when': 'Before each prompt',
     'what': 'Each task saves what it settled (a feature decided with you, a fix whose cause matters, an environment detail) to '
             'project memory before its final reply, and a correction or rule you state is saved as part of the task, '
             'without interrupting it: it updates the entry that already covers the subject instead of adding another, and '
             'merges overlapping entries. Entries it writes are checked against the memory standard.'},
    {'id': 'project-rules', 'name': 'Project rules review', 'when': 'Session start and turn end',
     'what': 'Loads the project\'s rules (.nocturne/rules) when a session starts, and at the end of every turn reviews the lines the '
             'session added against them, telling the agent privately after each edit; only a rule still broken at the end '
             'sends it back (one short line, up to 3 times), and each reviewed turn ends with a one-line report of the rules applied.'},
    {'id': 'close-audit', 'name': 'Audit before closing', 'when': 'Turn end',
     'what': 'Strict check before the agent closes a task that changed files: leftovers in what it added (unfinished markers, debug '
             'statements, skipped tests, suppressed errors, swallowed exceptions), broken Python or JSON, code edited but never run, '
             'and a closing reply that has no "Audit: no open gaps" line, lists open items or contradicts itself. Each problem sends '
             'the agent back (at most twice); every audited turn ends with a one-line report.'},
    {'id': 'git-flow', 'name': 'Git: confirm commit, push and PR', 'when': 'Before a shell command',
     'what': 'git commit, git push and gh pr create need your approval. Status, diff and staging are not touched.'},
    {'id': 'git-branch', 'name': 'Git: ask before switching branches', 'when': 'Before a shell command',
     'what': 'git switch, git checkout of a branch, git worktree add / remove / move / prune and gh pr checkout need your '
             'approval, so only the branch and folder you chose stay active. Restoring files (git checkout -- file) is not touched.'},
    {'id': 'database', 'name': 'Database: ask first', 'when': 'Before a shell command',
     'what': 'Database clients, migrations, dumps and SQL that changes data or schema need your approval.'},
    {'id': 'packages', 'name': 'Package manager: ask first', 'when': 'Before a shell command',
     'what': 'Installing, removing, updating or publishing packages, and running packages fetched from the registry '
             '(dlx), need your approval. Project scripts (test, build, lint, typecheck) run without asking.'},
    {'id': 'dev-server', 'name': 'One dev server at a time', 'when': 'Before a shell command',
     'what': 'Refuses to start a dev server when its port is already taken, and points the agent at the one '
             'that is running.'},
    {'id': 'protected-branch', 'name': 'Protected branches are read-only', 'when': 'Before an edit or commit',
     'what': 'No edits, commits or pushes while the checkout is on a protected branch. Set the branch names below.'},
)
RULE_EVENTS = (('pre-tool', 'Before a tool call'), ('post-tool', 'After a tool call'), ('prompt', 'When a prompt is sent'),
               ('stop', 'When a turn ends'))
RULE_ACTIONS = (('block', 'Block'), ('annotate', 'Add a note'), ('command', 'Run a command'), ('allow', 'Allow (skip later rules)'))


# Plumbing

def read_stdin():
    if sys.stdin is None or sys.stdin.isatty():
        return ''
    chunks, deadline = [], time.time() + STDIN_WAIT
    fd = sys.stdin.fileno()
    while True:
        left = deadline - time.time()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break
        data = os.read(fd, 65536)
        if not data:
            break
        chunks.append(data)
    return b''.join(chunks).decode('utf-8', 'replace')


def parse_event(text):
    try:
        value = json.loads(text.lstrip('﻿'))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# Gemini CLI's hooks speak almost Claude's language (session_id, transcript_path, cwd, prompt, tool_name, tool_input,
# stop_hook_active), but name the tools differently and answer differently. Everything below this one place keeps
# reading Claude's shapes, so a rule, a guard or the impact check behaves the same on every CLI.
GEMINI_TOOLS = {'run_shell_command': 'Bash', 'write_file': 'Write', 'replace': 'Edit', 'read_file': 'Read', 'read_many_files': 'Read',
                'glob': 'Glob', 'grep_search': 'Grep', 'search_file_content': 'Grep', 'list_directory': 'LS',
                'web_fetch': 'WebFetch', 'google_web_search': 'WebSearch'}
GEMINI_EVENTS = {'session-start': 'SessionStart', 'prompt': 'BeforeAgent', 'pre-tool': 'BeforeTool', 'post-tool': 'AfterTool',
                 'stop': 'AfterAgent'}
GEMINI_STASH = 600  # Seconds a note kept for the tool's own AfterTool answer stays valid.


def gemini_event(event):
    """Gemini's hook input as Claude's: tool names (run_shell_command is Bash, replace is Edit, write_file is Write,
    mcp_<server>_<tool> is mcp__<server>__<tool>) with their arguments, and the turn's answer as last_assistant_message."""
    event = dict(event)
    tool, data = event.get('tool_name'), event.get('tool_input')
    if isinstance(tool, str):
        mcp = re.fullmatch(r'mcp_([^_]+)_(.+)', tool)
        name = GEMINI_TOOLS.get(tool) or (f'mcp__{mcp[1]}__{mcp[2]}' if mcp else tool)
        if tool == 'replace' and isinstance(data, dict):
            if data.get('old_string') == '' and isinstance(data.get('new_string'), str):
                name, data = 'Write', {'file_path': data.get('file_path'), 'content': data['new_string']}  # An empty match creates the file.
            else:
                data = {**{k: v for k, v in data.items() if k != 'allow_multiple'}, **({'replace_all': True} if data.get('allow_multiple') is True else {})}
        event['tool_name'], event['tool_input'] = name, data
    if isinstance(event.get('prompt_response'), str):
        event.setdefault('last_assistant_message', event['prompt_response'])
    return event


def gemini_stash(event, name, notes=None):
    """Gemini ignores `additionalContext` from BeforeTool (only AfterTool and BeforeAgent carry it), so what a pre-tool
    check wants the model to know waits here for the same tool's AfterTool answer. Returns the waiting notes when none given."""
    root, session = cli_dir(), event.get('session_id') or ''
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session):
        return []
    path = root / 'pretool' / f'{session}.json'
    try:
        held = json.loads(path.read_text())
    except (OSError, ValueError):
        held = {}
    held = held if isinstance(held, dict) else {}
    key = str(event.get('tool_name') or '')
    if notes is not None:
        held = {k: v for k, v in held.items() if time.time() - v.get('at', 0) < GEMINI_STASH}
        held[key] = {'at': time.time(), 'notes': notes}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(held))
        except OSError:
            pass
        return []
    found = held.pop(key, None)
    try:
        path.write_text(json.dumps(held)) if held else path.unlink()
    except OSError:
        pass
    return found['notes'] if found and time.time() - found.get('at', 0) < GEMINI_STASH else []


def gemini_output(output, name, event):
    """Our answer in Gemini's words. A refusal is `decision: deny` with its `reason`, which also stands for Claude's `block`
    (a prompt or an answer it rejects; a deny on AfterTool would hide the tool's result, so there it becomes context).
    BeforeTool's context is kept for AfterTool, and the event names are Gemini's own."""
    out = dict(output)
    special = out.get('hookSpecificOutput')
    if isinstance(special, dict):
        special = dict(special, hookEventName=GEMINI_EVENTS.get(name, special.get('hookEventName')))
        if special.pop('permissionDecision', None) == 'deny':
            out['decision'], out['reason'] = 'deny', special.pop('permissionDecisionReason', '') or 'Refused by Nocturne.'
        special.pop('permissionDecisionReason', None)
        if name == 'pre-tool' and isinstance(special.get('additionalContext'), str):
            gemini_stash(event, name, [special.pop('additionalContext')])
        if len(special) > 1 or special.get('additionalContext'):
            out['hookSpecificOutput'] = special
        else:
            out.pop('hookSpecificOutput')
    if name == 'post-tool':
        waiting = gemini_stash(event, name)
        reason = out.pop('reason', None) if out.get('decision') in ('block', 'deny') else None
        if reason:
            out.pop('decision', None)
        notes = [*waiting, *([reason] if reason else []), *([out['hookSpecificOutput']['additionalContext']]
                                                           if isinstance(out.get('hookSpecificOutput'), dict) and out['hookSpecificOutput'].get('additionalContext') else [])]
        if notes:
            out['hookSpecificOutput'] = {'hookEventName': 'AfterTool', 'additionalContext': '\n\n'.join(notes)}
    elif out.get('decision') == 'block':
        out['decision'] = 'deny'
    return out


def settings(strict=False):
    try:
        value = json.loads(Path(os.environ['NOCTURNE_TOOLS']).read_text())
    except FileNotFoundError:
        return {}
    except (KeyError, OSError, ValueError):
        if strict:
            raise
        return {}
    if strict and not isinstance(value, dict):
        raise ValueError('Invalid Nocturne check settings.')
    return value if isinstance(value, dict) else {}


def hook_on(config, hook_id):
    return (config.get('hooks') or {}).get(hook_id, True) is not False


SCOPE_LOCK_RULES = (
    'Nocturne scope rule — apply before every edit. Compare the proposed change with the latest user request. Read any '
    'requirements document it names before changing UI; if it is unavailable, ask the user. Change only the requested '
    'behavior and the code, focused tests, or documentation '
    'directly needed for it. Preserve existing UI layout, labels, descriptions, badges, fields, defaults, and data meaning '
    'unless the user explicitly asks to change them. Do not add nearby improvements or speculative fixes. If the request '
    'does not establish a new UI element, do not invent one. If the scope is unclear, ask the user before changing it.'
)


def scope_lock_file(session):
    root = cli_dir()
    if not root or not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session):
        return None
    return root / 'scope-lock' / f'{session}.json'


def scope_lock_state(event, action='check'):
    """Whether this session received the scope rule with its latest prompt; store no prompt text."""
    path = scope_lock_file(event.get('session_id') or '')
    if path is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.with_suffix('.lock').open('a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = time.time()
            if action == 'loaded':
                temporary = path.with_suffix(f'.{os.getpid()}.tmp')
                temporary.write_text(json.dumps({'loaded_at': now}))
                temporary.replace(path)
                return True
            try:
                loaded = json.loads(path.read_text()).get('loaded_at')
            except (OSError, ValueError, AttributeError):
                return False
            return isinstance(loaded, (int, float)) and 0 <= now - loaded < 86400
    except (OSError, TypeError, ValueError):
        return None


def global_rule_context(config):
    """User-written instructions shared by every project; kept separate from tool guard rules."""
    rules = config.get('agent_rules') or []
    if not isinstance(rules, list):
        return ''
    rules = [rule.strip() for rule in rules if isinstance(rule, str) and rule.strip()]
    return ('Global agent rules (apply in every project and after compaction):\n' +
            '\n'.join(f'{index}. {rule}' for index, rule in enumerate(rules, 1))) if rules else ''


def cli_dir():
    value = os.environ.get('NOCTURNE_CLI_DIR')
    return Path(value) if value else None


def log(entry):
    """One line in Nocturne's activity log, which the Skills & Hooks screen shows. A record, never a gate."""
    root = cli_dir()
    if not root:
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        path = root / 'activity.jsonl'
        with path.open('a') as out:
            out.write(json.dumps({'at': time.time(), 'term': os.environ.get('NOCTURNE_TERM_ID'), 'project': PROJECT, **entry}) + '\n')
        if path.stat().st_size > 256 << 10:
            lines = path.read_text().splitlines()[-400:]
            path.write_text('\n'.join(lines) + '\n')
    except OSError:
        pass


def emit(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=True))


def frontmatter(text):
    """Top-level `key: value` pairs of a leading --- block."""
    fields = {}
    body = text.lstrip('﻿')
    if not body.startswith('---'):
        return fields
    end = body.find('\n---', 3)
    if end == -1:
        return fields
    for line in body[3:end].splitlines():
        match = re.match(r'^([A-Za-z_]+):\s*(.*)$', line)
        if match:
            fields[match[1]] = match[2].strip().strip('"\'')
    return fields


def read_head(path, size=4096):
    try:
        with open(path, encoding='utf-8', errors='replace') as source:
            return source.read(size)
    except OSError:
        return ''


def list_dir(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


# Skills, reports and memory

def skills_dir():
    return Path(os.environ.get('NOCTURNE_SKILLS_DIR') or HERE.parent / '.claude' / 'skills')


def list_skills(root=None):
    found = []
    root = Path(root) if root else skills_dir()
    for name in list_dir(root):
        path = root / name / 'SKILL.md'
        if not path.is_file():
            continue
        fields = frontmatter(read_head(path))
        found.append({'name': fields.get('name') or name, 'description': fields.get('description', ''), 'file': str(path)})
    return sorted(found, key=lambda s: s['name'])


def list_reports(cwd):
    folder = Path(cwd, REPORTS)
    found = []
    for name in list_dir(folder):
        if not name.endswith('.md'):
            continue
        path = folder / name
        fields = frontmatter(read_head(path))
        try:
            at = path.stat().st_mtime
        except OSError:
            continue
        found.append({'id': name[:-3], 'session': fields.get('session'), 'title': fields.get('title') or name[:-3], 'at': at, 'file': str(path)})
    return sorted(found, key=lambda r: -r['at'])


def read_report(cwd, report_id, limit=12000):
    try:
        text = Path(cwd, REPORTS, f'{report_id}.md').read_text(errors='replace').lstrip('﻿')
    except OSError:
        return None
    return text if len(text) <= limit else text[:limit] + '\n[... cut; read the file for the rest]'


MEMORY_ORDER = ('correction', 'naming', 'environment', 'preference', 'fact')  # Recall corrections before general facts.
MEMORY_STOPWORDS = {  # Words too common in requests to say which memory entry they are about.
    'on', 'in', 'at', 'to', 'of', 'by', 'as', 'is', 'it', 'or', 'an', 'be', 'do', 'if', 'no', 'so', 'we', 'my', 'me', 'us', 'am',
    'dont', 'doesnt', 'didnt', 'isnt', 'wasnt', 'cant', 'wont', 'shouldnt', 'couldnt', 'arent', 'thats', 'whats', 'lets', 'ive', 'youre',
    'through', 'thought', 'thoughts', 'anywhere', 'everywhere', 'somewhere', 'sanity', 'heads',
    'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'twenty', 'hundred',
    'what', 'when', 'where', 'which', 'with', 'this', 'that', 'from', 'have', 'does', 'into', 'about', 'there', 'their', 'should',
    'would', 'could', 'how', 'why', 'the', 'and', 'for', 'you', 'please', 'make', 'need', 'want', 'works', 'work', 'working', 'setup',
    'set', 'up', 'local', 'locally', 'use', 'using', 'used', 'fix', 'get', 'run', 'running', 'can', 'are', 'not', 'but', 'its', 'all',
    'any', 'new', 'now', 'then', 'than', 'also', 'just', 'like', 'some', 'show', 'tell', 'explain', 'check', 'again', 'still', 'only',
    'one', 'our', 'out', 'was', 'were', 'will', 'here', 'they', 'them', 'these', 'those', 'your', 'yours', 'has', 'had', 'did', 'done',
    # Words every coding request uses: they never say which memory entry a request is about.
    'repository', 'project', 'file', 'files', 'folder', 'directory', 'code', 'function', 'functions', 'method', 'thing', 'things',
    'issue', 'issues', 'problem', 'problems', 'attached', 'pasted',
    # Conversation words: they carry no subject.
    'via', 'already', 'try', 'need', 'needed', 'needs', 'sure', 'fine', 'yes', 'yeah', 'okay', 'thanks', 'thank', 'continue',
    'proceed', 'good', 'great', 'looks', 'maybe', 'really', 'actually', 'means', 'mean', 'whats', 'kind', 'way', 'able', 'after',
    'before', 'everything', 'anything', 'nothing', 'same', 'other', 'each', 'every', 'more', 'most', 'very', 'should',
    'something', 'many', 'much', 'find', 'look', 'add', 'added', 'change', 'changed', 'changes', 'update', 'updated', 'also', 'list',
    'app', 'apps', 'application',
    # Review and chat shorthand: lgtm, ptal, wip, nit...
    'lgtm', 'ptal', 'wip', 'nit', 'nits', 'sgtm', 'ack', 'nack', 'tbd', 'fyi', 'imo', 'imho', 'afaik', 'eta', 'asap', 'btw', 'tldr',
    'iirc', 'pls', 'plz', 'thx', 'based', 'basically', 'currently', 'probably', 'somehow', 'anyway', 'today', 'yesterday', 'tomorrow',
    'last', 'night', 'week', 'twice', 'again'}


def word_stem(word):
    stem = suffix_stem(word)
    for _ in range(3):  # To a fixed point: numbering, numbers and number are one word (numb); processes and process too.
        if stem == word or len(stem) < 5 or suffix_stem(stem) == stem:
            break
        stem = suffix_stem(stem)
    if stem != word and stem in MEMORY_STOPWORDS:
        # "locale" must not become the stopword "local": keep the word, minus a plural s.
        return word[:-1] if word.endswith('s') and not word.endswith('ss') else word
    return stem


def suffix_stem(word):
    if len(word) < 4:
        return word  # No suffix to strip, and word[-2] below needs two letters (a lone "s" crashed the hook).
    if word in IRREGULAR_STEMS:
        return IRREGULAR_STEMS[word]
    if word.endswith('ies') and len(word) >= 6:
        return word[:-3] + 'y'  # queries, entries, policies: the same word as query, entry, policy.
    for suffix in ('ations', 'ation', 'ates', 'ated', 'ate', 'ings', 'ing', 'ions', 'ion', 'ers', 'er', 'ed', 'es', 's', 'e'):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 + (suffix in ('e', 'es') or suffix == 's' and word[-2] in 'sua'):
            stem = word[:-len(suffix)]
            if suffix in ('ed', 'ing', 'er', 'ers', 'ings') and len(stem) >= 4 and stem[-1] == stem[-2] and stem[-1] not in 'lsz':
                stem = stem[:-1]  # tagged, planned, running: tag, plan, run.
            if len(stem) >= 4 or suffix in ('ed', 'ing', 'er', 'ers', 'ings', 's'):  # logs: log, tags: tag
                return stem  # Else a shorter suffix may fit: actions -> action, located -> locat (as location).
    return word


IRREGULAR_STEMS = {'comparison': 'compar', 'comparisons': 'compar'}  # "do a comparison" asks to compare.

# Products named in an entry about their cloud platform: an entry declared about GCP (keyword, acronym or name) that
# mentions BigQuery is about BigQuery too, so "is the number correct from big query?" finds how to reach BigQuery locally.
PLATFORM_PRODUCTS = {
    'gcp': {'big query': r'\bbig\s*query\b|\bbq\b', 'gcs': r'\bgcs\b|\bcloud storage\b', 'pub sub': r'\bpub\s*/?\s*sub\b',
            'gke': r'\bgke\b', 'cloud run': r'\bcloud run\b', 'cloud sql': r'\bcloud\s*sql\b', 'firestore': r'\bfirestore\b',
            'vertex': r'\bvertex\b', 'dataflow': r'\bdataflow\b', 'spanner': r'\bspanner\b', 'bigtable': r'\bbig\s*table\b'},
    'aws': {'s3': r'\bs3\b', 'ec2': r'\bec2\b', 'lambda': r'\blambda\b', 'dynamodb': r'\bdynamo\s*db\b', 'rds': r'\brds\b',
            'sqs': r'\bsqs\b', 'sns': r'\bsns\b', 'cloudwatch': r'\bcloud\s*watch\b', 'cloudfront': r'\bcloud\s*front\b',
            'redshift': r'\bredshift\b', 'athena': r'\bathena\b', 'eks': r'\beks\b'},
    'azure': {'cosmos db': r'\bcosmos\s*db\b', 'aks': r'\baks\b', 'blob storage': r'\bblob\s*storage\b'},
}
PLATFORM_NAMES = {'gcp': 'gcp', 'googlecloud': 'gcp', 'aws': 'aws', 'amazonwebservice': 'aws', 'azure': 'azure'}


def platform_products(declared, text):
    """The product stems an entry about a cloud platform names in its text (see PLATFORM_PRODUCTS)."""
    found = set()
    lowered = text.lower()
    for platform in {PLATFORM_NAMES[t] for t in declared if t in PLATFORM_NAMES}:
        found |= {join_stem(re.findall(r'[a-z0-9]+', name)) for name, pattern in PLATFORM_PRODUCTS[platform].items()
                  if re.search(pattern, lowered)}
    return found


def join_stem(parts):
    """One term for words written together ("chart library", charts-library, chartsLib): each part aliased and stemmed,
    unless the whole is an alias itself (end-to-end: e2e)."""
    whole = ''.join(parts)
    if whole in TERM_ALIASES or whole in DICTIONARY['aliases']:
        return word_stem(alias(whole))
    return ''.join(word_stem(alias(p)) for p in parts)


TERM_ALIASES = {  # Short or variant words mapped to one form, so "db" in a request finds "database" in memory and back.
    'db': 'database', 'dbs': 'database', 'postgres': 'postgresql', 'pg': 'postgresql', 'psql': 'postgresql',
    'repo': 'repository', 'repos': 'repository', 'env': 'environment', 'envs': 'environment', 'config': 'configuration',
    'cfg': 'configuration', 'conf': 'configuration', 'k8s': 'kubernetes', 'bq': 'bigquery', 'pr': 'pullrequest',
    'prs': 'pullrequest', 'js': 'javascript', 'ts': 'typescript', 'py': 'python', 'creds': 'credentials', 'cred': 'credentials',
    'perms': 'permissions', 'perm': 'permissions', 'deps': 'dependencies', 'dep': 'dependencies', 'docs': 'documentation',
    'doc': 'documentation', 'prod': 'production', 'auth': 'authentication', 'authn': 'authentication',
    'authz': 'authorization', 'msg': 'message', 'msgs': 'message', 'img': 'image', 'imgs': 'image', 'ci': 'pipeline',
}
# Developer shorthand (numeronyms, tool nicknames, review and chat abbreviations), so "k8s", "tf plan" or "gql" find the
# entry that writes the word out. Checked against common lists (computing abbreviations, code review terms, numeronyms).
TERM_ALIASES.update({
    'k8s': 'kubernetes', 'kube': 'kubernetes', 'kubectl': 'kubernetes', 'tf': 'terraform', 'gql': 'graphql', 'pd': 'pagerduty',
    'rmq': 'rabbitmq', 'rabbit': 'rabbitmq', 'es': 'elasticsearch', 'elastic': 'elasticsearch', 'gh': 'github', 'gha': 'githubactions',
    'gl': 'gitlab', 'mr': 'pullrequest', 'mrs': 'pullrequest', 'l10n': 'localization', 'a11y': 'accessibility', 'endtoend': 'e2e',
    'mfa': '2fa', 'twofactor': '2fa', 'contentsecuritypolicy': 'csp', 'firebasecloudmessaging': 'fcm', 'cicd': 'pipeline',
    'mongo': 'mongodb', 'rb': 'ruby', 'nodejs': 'node', 'oauth2': 'oauth', 'mig': 'migration', 'migs': 'migration',
    'infra': 'infrastructure', 'svc': 'service', 'svcs': 'service', 'ns': 'namespace', 'lb': 'loadbalancer', 'ws': 'websocket',
    'wss': 'websocket', 'perf': 'performance', 'mgmt': 'management', 'prefs': 'preferences', 'notif': 'notification',
    'notifs': 'notification', 'err': 'error', 'errs': 'error', 'exc': 'exception', 'req': 'request', 'reqs': 'request',
    'resp': 'response', 'ctx': 'context', 'impl': 'implementation', 'fn': 'function', 'func': 'function', 'args': 'arguments',
    'param': 'parameter', 'params': 'parameter', 'prop': 'property', 'props': 'property', 'attr': 'attribute', 'attrs': 'attribute',
    'idx': 'index', 'num': 'number', 'obj': 'object', 'str': 'string', 'tmp': 'temporary', 'util': 'utility', 'utils': 'utility',
    'dir': 'directory', 'dirs': 'directory', 'src': 'source', 'dest': 'destination', 'spec': 'specification', 'specs': 'specification',
    'sched': 'schedule', 'stg': 'staging', 'pkg': 'package', 'pkgs': 'package', 'lib': 'library', 'libs': 'library', 'cert': 'certificate',
    'certs': 'certificate', 'ff': 'featureflag', 'ld': 'launchdarkly', 'regexp': 'regex', 'fe': 'frontend', 'sev': 'severity',
    'org': 'organization', 'orgs': 'organization', 'tz': 'timezone', 'datetime': 'date', 'ts': 'typescript', 'yml': 'yaml',
})

# The dictionary a user, an agent or the training adds words to (dictionary_paths(): a global one beside Nocturne's
# settings and .nocturne/dictionary.json in the project): "aliases" map a word to the word memory uses (gke -> kubernetes),
# "common" words are too generic here to say which entry a request is about, "specific" words are never generic here
# (monitor, in a terminal app with a screenshot tool). use_dictionary() loads it; the index is rebuilt when it changes.
DICTIONARY = {'aliases': {}, 'common': set(), 'specific': set(), 'common_stems': set(), 'specific_stems': set()}
DICTIONARY_EXTRA = {}  # Words being tried by train_dictionary(), on top of the files.


def alias(word):
    return DICTIONARY['aliases'].get(word) or TERM_ALIASES.get(word, word)


def stopword(word):
    return word in MEMORY_STOPWORDS and word not in DICTIONARY['specific']


def dictionary_paths(cwd):
    root = cli_dir()
    return ([root.parent / 'memory-dictionary.json'] if root else []) + [Path(cwd, '.nocturne', 'dictionary.json')]


def read_dictionary(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    word = lambda value: re.sub(r'[^a-z0-9+]', '', str(value).lower())
    aliases = data.get('aliases') if isinstance(data.get('aliases'), dict) else {}
    found = {'aliases': {word(k): word(v) for k, v in aliases.items() if word(k) and word(v) and word(k) != word(v)}}
    for key in ('common', 'specific'):
        found[key] = sorted({word(w) for w in data.get(key) or () if word(w)}) if isinstance(data.get(key), list) else []
    return found


def use_dictionary(cwd):
    """Loads the global and the project dictionary (and any words under trial) and returns their fingerprint, which the
    index keeps: words added to the dictionary change how files are indexed."""
    import hashlib
    merged = {'aliases': {}, 'common': set(), 'specific': set()}
    for data in [read_dictionary(path) for path in dictionary_paths(cwd)] + [DICTIONARY_EXTRA]:
        merged['aliases'].update(data.get('aliases') or {})
        merged['common'] |= set(data.get('common') or ())
        merged['specific'] |= set(data.get('specific') or ())
    DICTIONARY.update(merged, common_stems=set(), specific_stems=set())
    DICTIONARY['common_stems'] = {word_stem(alias(w)) for w in merged['common']}
    DICTIONARY['specific_stems'] = {word_stem(alias(w)) for w in merged['specific']}
    plain = {'aliases': sorted(merged['aliases'].items()), 'common': sorted(merged['common']), 'specific': sorted(merged['specific'])}
    return hashlib.sha1(json.dumps(plain).encode()).hexdigest()[:16] if any(plain.values()) else ''


FILE_EXTENSIONS = r'py|pyi|ipynb|ts|tsx|js|jsx|mjs|cjs|go|rs|rb|java|kt|kts|swift|php|cs|cpp|cc|hpp|h|c|m|md|mdx|json|yaml|yml|toml|' \
                  r'css|scss|less|html|vue|svelte|sh|bash|zsh|sql|txt|cfg|ini|lock|xml|csv|tf|proto|graphql|gql'


def split_camel(text):
    """tagMerge, s3Bucket: two words; A11Y, E2E, 2FA, I18N, PostgreSQL, GraphQL, iOS stay one. A file name's extension is no word: kafka_events.py
    is not about Python, app.tsx not about TypeScript (the language named on its own still is). "Log in" is login."""
    text = re.sub(r'(?<=[A-Za-z0-9_])\.(?:' + FILE_EXTENSIONS + r')\b', ' ', text, flags=re.I)
    text = re.sub(r"(?<=[A-Za-z])['’](?=[A-Za-z])", '', text)  # Let's Encrypt: letsencrypt, as its keyword; don't: dont.
    text = re.sub(r'\b(?:(log)(?:ged)?|(sign)(?:s|ed|ing)?)\s+(in|into|out|up)\b', lambda m: (m[1] or m[2]) + ('in' if m[3] == 'into' else m[3]),
                  text, flags=re.I)  # "logged in" is login; "logging in prod" and "logs in staging" stay logs.
    return re.sub(r'([a-z][0-9]+)([A-Z][a-z])', r'\1 \2', re.sub(r'([a-z])([A-Z])(?![A-Z]+\b)', r'\1 \2', text))


def text_words(text):
    """(stem, surface word) pairs of a text: identifiers like lite-query-switch or compareAllocationQueries are split into
    their words (the joined identifier is kept too), aliases are unified, and common request words are dropped."""
    text = split_camel(text)
    pairs = []
    for raw in re.findall(r'[A-Za-z0-9_\-]{2,}', text):
        parts = [w for w in re.split(r'[_\-]', raw.lower()) if w]
        joined = len(parts) > 1 and not any(w.isdigit() for w in parts)
        for word in parts:
            word = alias(word)
            if len(word) >= 3 and not stopword(word) and not word.isdigit():
                pairs.append((word_stem(word), word))
        if joined:
            pairs.append((join_stem(parts), ''.join(parts)))
    return pairs


def joined_terms(text):
    """Stems of the glued identifiers text_words adds (litequeryswitch): good for matching, noise in a contents page."""
    text = split_camel(text)
    found = set()
    for raw in re.findall(r'[A-Za-z0-9_\-]{2,}', text):
        parts = [w for w in re.split(r'[_\-]', raw.lower()) if w]
        if len(parts) > 1 and not any(w.isdigit() for w in parts):
            found.add(join_stem(parts))
    return found


# Cleaned out of a prompt before it is looked up, so only words that name a subject are matched: hook lines pasted back
# from a terminal, and conversational phrases ("yes, that is how it works", "make sure", "note that", "do this").
PROMPT_NOISE = (
    re.compile(r'(?im)^\s*(?:[↳•└›>]\s*)*(?:hook\b|nocturne checked|worked for|working \(|memory:|relevant to this request|'
               r'=== \.nocturne/|flow reports about this request|only the matching entries).*$'),
    re.compile(r'(?i)\[(?:image|pasted text|pasted|file)\b[^\]]*\]'),  # [Image #21], [Pasted text #2 +40 lines]
    re.compile(r"(?i)\b(?:yes|yeah|yep|ok(?:ay)?|sure|thanks?|thank you|please|pls|fine|great|nice|cool|lgtm|"
               r"that(?:'s| is) (?:fine|right|correct|good|how it works)|looks good|go ahead|make sure|note that|keep in mind|"
               r"do (?:it|this|that)|try (?:it|this|that)|never ?mind|if you have (?:a )?better idea|or if you have [^.?!]*)\b"),
)


def clean_prompt(prompt):
    for pattern in PROMPT_NOISE:
        prompt = pattern.sub(' ', prompt)
    return prompt


def keyword_terms(field):
    """The stems of a keywords line, where a phrase ("pull request") is one term (pullrequest), not two loose words."""
    found = set()
    for keyword in (k.strip() for k in field.split(',')):
        if re.search(r'[ +\-]', keyword):  # "pull request", "ctrl+shift+j", "file-based"
            found.add(join_stem(re.findall(r'[a-z0-9]+', keyword.lower())))
        else:
            found |= {stem for stem, _ in text_words(keyword)}
    return found


def code_names(text):
    """Exact code identifiers in a text, lowercased: camelCase and snake_case names and file names (CreateBudgetWizard.tsx
    gives createbudgetwizard). The most precise words a request can share with a memory entry or a report."""
    found = set()
    for raw in re.findall(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9]{0,4})?', text):
        base = raw.split('.')[0]
        if len(base) >= 6 and (re.search(r'[a-z][A-Z]', base) or '_' in base.strip('_') or '.' in raw):
            found.add(base.lower())
    return found


def prompt_words(prompt):
    """The request's words in order, lowercased, after clean_prompt() and without file extensions."""
    return re.findall(r'[a-z0-9]+', split_camel(clean_prompt(prompt)).lower()) if prompt else []


def prompt_terms(prompt):
    """The meaningful words of a request, stemmed, with identifiers split into their words and aliases unified, after
    clean_prompt() has dropped pasted hook lines and conversational phrases."""
    cleaned = clean_prompt(prompt)
    words = [w for w in re.findall(r'[a-z0-9]+', split_camel(cleaned).lower())]
    pairs = {join_stem([a, b]) for a, b in zip(words, words[1:])
             if len(a) >= 2 and len(b) >= 3 and not a.isdigit() and not b.isdigit()
             and not stopword(a) and not stopword(b)}  # "alert center", never "but the".
    tokens = [t.replace('-', '') for t in re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)+|[a-z0-9]+', split_camel(cleaned).lower())]
    pairs |= {join_stem([a, b]) for a, b in zip(tokens, tokens[1:]) if ('-' in cleaned) and len(a) >= 2 and len(b) >= 3
              and not stopword(a) and not stopword(b) and not a.isdigit() and not b.isdigit()}  # "on-call rotation": oncallrotation
    shortcuts = {re.sub(r'[^a-z0-9]', '', k) for k in re.findall(r'(?:ctrl|alt|shift|super|cmd|meta)(?:\+[a-z0-9]+)+', cleaned.lower())}
    pairs |= {join_stem([a, b, c]) for a, b, c in zip(words, words[1:], words[2:]) if a + b + c in TERM_ALIASES or a + b + c in DICTIONARY['aliases']
              or (min(len(a), len(b), len(c)) >= 3 and not any(stopword(w) or w.isdigit() for w in (a, b, c)))}  # feature toggle cleanup
    return {stem for stem, _ in text_words(cleaned)} | pairs | {word_stem(k) for k in shortcuts}


# The memory index: like a book's table of contents and index, so a prompt loads only the memory it needs. It covers the
# memory entries and the flow reports; .nocturne/index/index.json caches it (rebuilt per file when one changes) and
# .nocturne/index/CONTENTS.md is the readable table of contents and alphabetical index the agent can open.
INDEX_DIR = '.nocturne/index'
INDEX_VERSION = 19
FIELD_WEIGHT = {'head': 3, 'heading': 2, 'body': 1}  # Where a word appears: name / description / keywords, a heading, the text.


# Words too common to say which document a request is about: alone, one of them never qualifies a document, and a
# document's subject words that are common need a rarer word from the same document beside them.
WEAK_SUBJECT = {word_stem(w) for w in (
    'test', 'tests', 'testing', 'feature', 'features', 'center', 'cache', 'cached', 'page', 'pages', 'error', 'errors', 'data',
    'list', 'lists', 'value', 'values', 'type', 'types', 'flow', 'flows', 'request', 'requests', 'response', 'create', 'creating',
    'delete', 'deleting', 'edit', 'editing', 'save', 'saving', 'load', 'loading', 'user', 'users', 'item', 'items', 'field',
    'fields', 'form', 'forms', 'button', 'table', 'result', 'results', 'end', 'local', 'global', 'run', 'running',
    'setup', 'set', 'path', 'paths', 'name', 'names', 'time', 'date', 'state', 'status', 'build', 'refresh', 'validation',
    'validate', 'manual', 'original', 'preserve', 'compare', 'exact', 'query', 'queries', 'cost', 'costs', 'source', 'group',
    'panel', 'tool', 'tools', 'step', 'steps', 'check', 'checks', 'model', 'service', 'services', 'record', 'records',
    # Words any software project uses: one of them names no entry (seen as wrong pulls in memory_check.py).
    'email', 'emails', 'mail', 'rule', 'rules', 'history', 'monitor', 'monitors', 'dashboard', 'percent', 'nightly', 'daily',
    'hourly', 'weekly', 'owner', 'json', 'yaml', 'xml', 'csv', 'cli', 'url', 'urls', 'http', 'https', 'backend', 'frontend',
    'server', 'client', 'line', 'lines', 'format', 'formatting', 'unit', 'module', 'modules', 'class', 'component', 'components',
    'screen', 'screens', 'window', 'tab', 'tabs', 'icon', 'icons', 'menu', 'modal', 'dialog', 'header', 'footer', 'sidebar',
    'link', 'links', 'message', 'messages', 'notification', 'notifications', 'search', 'filter', 'export', 'import', 'upload',
    'download', 'report', 'reports', 'job', 'jobs', 'task', 'tasks', 'account', 'accounts', 'profile', 'settings', 'option',
    'options', 'default', 'version', 'number', 'count', 'total', 'totals', 'amount', 'sign', 'string', 'text', 'color', 'size',
    'row', 'rows', 'column', 'columns', 'key', 'keys', 'session', 'sessions', 'start', 'stop', 'open', 'close', 'switch',
    'toggle', 'slow', 'fast', 'second', 'first', 'last', 'directly', 'every', 'per',
    # More words any codebase uses (wrong pulls in the 115-entry corpus of memory_check.py).
    'variable', 'variables', 'plan', 'plans', 'approval', 'approvals', 'approve', 'rotate', 'rotation', 'method', 'parameter',
    'argument', 'arguments', 'property', 'attribute', 'object', 'index', 'config', 'configuration', 'environment', 'exception',
    'exceptions', 'release', 'releases', 'policy', 'access', 'performance', 'metric', 'metrics', 'queue', 'queues', 'worker',
    'workers', 'schedule', 'scheduler', 'schema', 'schemas', 'endpoint', 'endpoints', 'story', 'theme', 'signup', 'consumer', 'pipeline',
    'label', 'labels', 'sequence', 'country', 'match', 'push', 'retry', 'retries', 'duplicate', 'duplicates', 'workspace', 'node',
    'nodes', 'comment', 'comments', 'chart', 'charts', 'context', 'implementation', 'utility', 'directory', 'source', 'destination',
    'specification', 'library', 'package', 'packages', 'temporary', 'response', 'number', 'string', 'function', 'management',
    'commit', 'commits', 'merge', 'merging',
    'deprecate', 'deprecated', 'deprecation', 'refactor', 'rollback', 'upgrade', 'cleanup', 'rename', 'fix', 'fixes', 'bug', 'bugs')}


def phrase_terms(text):
    words = [w for w in re.findall(r'[a-z0-9]+', split_camel(text).lower()) if not stopword(w) and len(w) >= 2 and not w.isdigit()]
    return sorted({join_stem([a, b]) for a, b in zip(words, words[1:])})


def index_document(path, kind, rel):
    """One memory entry or flow report: title, summary, sections (with lines) and the words in each."""
    text = read_head(path, 400_000).lstrip('﻿')
    fields = frontmatter(text)
    lines = text.splitlines()
    body_from = 0
    if text.startswith('---'):
        closing = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == '---'), 0)
        body_from = closing + 1
    sections, fence, first_line = [], False, ''
    current = {'title': '', 'line': body_from + 1, 'words': []}
    for number, line in enumerate(lines[body_from:], body_from + 1):
        if line.lstrip().startswith('```'):
            fence = not fence
        heading = None if fence else re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$', line)
        if heading:
            if current['title'] or current['words']:
                sections.append(current)
            current = {'title': heading[2].strip(), 'line': number, 'level': len(heading[1]), 'words': text_words(heading[2])}
            current['heading_terms'] = sorted({stem for stem, _ in current['words']})
            continue
        if not first_line and line.strip() and not fence:
            first_line = re.sub(r'[*_`>#\[\]]', '', line).strip()
        current['words'] = current['words'] + text_words(line)
    if current['title'] or current['words']:
        sections.append(current)
    name = fields.get('name') or Path(rel).stem
    title = fields.get('title') or (next((x['title'] for x in sections if x['title']), '') if kind == 'report' else '') or name
    summary = ' '.join((fields.get('description') or first_line).split())[:200]
    phrases = phrase_terms(f'{title}. {summary}' if kind == 'memory' else title)
    keywords = [k for k in re.split(r'[,\s]+', fields.get('keywords') or fields.get('tags') or '') if k]
    declared_keywords = keyword_terms(fields.get('keywords') or fields.get('tags') or '')
    implied = platform_products(declared_keywords | {stem for stem, _ in text_words(f'{name} {summary}')}, text) if kind == 'memory' else set()
    head = text_words(' '.join([name, Path(rel).stem, title, summary, ' '.join(keywords)])) + [(stem, stem) for stem in sorted(implied)]
    weight, display = {}, {}
    for field, pairs in [('head', head)] + [('heading', [(s, w) for s, w in x['words'] if s in x.get('heading_terms', [])]) for x in sections] + \
                        [('body', x['words']) for x in sections]:
        for stem, word in pairs:
            weight[stem] = weight.get(stem, 0) + FIELD_WEIGHT[field]
            display.setdefault(stem, {}).setdefault(word, 0)
            display[stem][word] += 1
    try:
        stat = path.stat()
    except OSError:
        stat = None
    return {
        'file': rel, 'kind': kind, 'type': fields.get('type', 'fact') if kind == 'memory' else 'report', 'name': name,
        'title': title, 'summary': summary, 'keywords': keywords, 'lines': len(lines), 'chars': len(text),
        'mtime': stat.st_mtime if stat else 0, 'size': stat.st_size if stat else 0,
        'head': sorted({stem for stem, _ in head}),
        # What it is about: a memory entry's description states its fact; a report's summary retells a whole request, so
        # a report is about its title only.
        'subject': sorted({stem for stem, _ in text_words(' '.join([name, title] + ([summary] if kind == 'memory' else [])))}
                          | set(phrases)),
        # Two-word phrases of the description and title ("service account"): specific even when both words are common.
        'phrases': phrases,
        # What it is declared to be about: its name and title, and the acronyms of a memory entry's description (ADC, GCP).
        'named': sorted({stem for stem, _ in text_words(f'{name} {title}')}),
        'name_words': sorted({stem for stem, _ in text_words(re.sub(r'[_\-]', ' ', f'{name} {title}'))}),  # Without joined forms.
        'acronyms': sorted({stem for stem, _ in text_words(' '.join(a for a in re.findall(r'\b[A-Z][A-Z0-9]{1,5}\b', summary)
                                                                     if a.lower() not in COMMON_ACRONYMS))}
                           - WEAK_SUBJECT - COMMON_ACRONYMS) if kind == 'memory' else [],
        'keyword_terms': sorted(declared_keywords | implied),
        'code_names': sorted(code_names(text)),
        'sections': [{'title': x['title'], 'line': x['line'], 'level': x.get('level', 0), 'heading': x.get('heading_terms', []),
                      'terms': sorted({stem for stem, _ in x['words']})} for x in sections],
        'weight': weight, 'display': {stem: max(words, key=words.get) for stem, words in display.items()},
        # Every other spelling of a word (routes beside routing), so a typo of any of them is recognized.
        'forms': sorted({w for words in display.values() for w in words if w.isalpha() and len(w) >= 5} - {max(words, key=words.get) for words in display.values()}),
        'joined': sorted(joined_terms(text + ' ' + rel) - {stem for stem, _ in text_words(' '.join(keywords))}),
    }


def memory_documents(cwd):
    """Every memory entry and flow report as (path, kind, relative path)."""
    found = []
    for folder, kind in ((MEMORY, 'memory'), (REPORTS, 'report')):
        for name in list_dir(Path(cwd, folder)):
            path = Path(cwd, folder, name)
            if path.suffix == '.md' and not path.is_symlink() and path.is_file():
                found.append((path, kind, f'{folder}/{name}'))
    return found


def write_if_changed(path, text):
    try:
        if path.exists() and path.read_text(errors='replace') == text:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        temporary.write_text(text)
        os.replace(temporary, path)
    except OSError:
        pass


def memory_index(cwd):
    """The index of this project's memory and reports, refreshed for files that changed since it was last built."""
    cache = Path(cwd, INDEX_DIR, 'index.json')
    words = use_dictionary(cwd)
    try:
        saved = json.loads(cache.read_text())
        docs = saved.get('docs', {}) if saved.get('version') == INDEX_VERSION and saved.get('dictionary', '') == words else {}
    except (OSError, ValueError, AttributeError):
        docs = {}
    # A damaged or hand-edited cache is rebuilt, never trusted: one bad record must not hide the memory.
    needed = ('kind', 'head', 'sections', 'weight', 'display', 'subject', 'named', 'name_words', 'acronyms', 'phrases', 'mtime', 'ctime',
              'size')
    docs = {rel: doc for rel, doc in docs.items() if isinstance(doc, dict) and all(k in doc for k in needed)} \
        if isinstance(docs, dict) else {}
    fresh, changed = {}, False
    for path, kind, rel in memory_documents(cwd):
        try:
            stat = path.stat()
        except OSError:
            continue
        old = docs.get(rel)
        # ctime too: every write changes it, and unlike mtime nothing can set it back (a same-size edit within one
        # mtime tick, or a restored mtime, is still seen).
        if old and (old.get('mtime'), old.get('ctime'), old.get('size')) == (stat.st_mtime, stat.st_ctime_ns, stat.st_size):
            fresh[rel] = old
        else:
            fresh[rel] = dict(index_document(path, kind, rel), mtime=stat.st_mtime, ctime=stat.st_ctime_ns, size=stat.st_size)
            changed = True
    changed = changed or set(fresh) != set(docs)  # A changed dictionary emptied docs above, so every file is rebuilt.
    if not fresh and not Path(cwd, INDEX_DIR).is_dir():
        return {}  # No memory and never had any: create nothing in the project.
    if changed or not Path(cwd, INDEX_DIR, 'CONTENTS.md').exists():
        exclude_from_git(cwd)
        write_if_changed(cache, json.dumps({'version': INDEX_VERSION, 'dictionary': words, 'docs': fresh}, ensure_ascii=True, sort_keys=True))
        write_if_changed(Path(cwd, INDEX_DIR, 'CONTENTS.md'), contents_page(fresh))
    return fresh


def memory_sort_key(doc):
    return (doc['kind'] != 'memory', MEMORY_ORDER.index(doc['type']) if doc['type'] in MEMORY_ORDER else len(MEMORY_ORDER), doc['file'])


def key_terms(doc, count=8):
    joined = set(doc.get('joined', ()))
    ranked = sorted(((stem, w) for stem, w in doc['weight'].items() if stem not in joined), key=lambda item: (-item[1], item[0]))
    return [doc['display'].get(stem, stem) for stem, _ in ranked[:count]]


def contents_page(docs):
    """The readable table of contents (every entry, its summary, sections with line numbers and key terms) and the
    alphabetical index (each notable word and where it appears)."""
    ordered = sorted(docs.values(), key=memory_sort_key)
    memory = [d for d in ordered if d['kind'] == 'memory']
    reports = sorted((d for d in ordered if d['kind'] == 'report'), key=lambda d: d['file'], reverse=True)
    out = ['# Project memory: table of contents and index', '',
           f'Generated by Nocturne from `{MEMORY}/` and `{REPORTS}/`; rebuilt whenever they change, so do not edit it.',
           f'{len(memory)} memory entr{"y" if len(memory) == 1 else "ies"} · {len(reports)} flow report{"" if len(reports) == 1 else "s"}.',
           'Find the subject here, then open only the files (and lines) it points to. In the index, each word is listed with '
           'the subject it appears in ("alert — in Budgets …; in Alert Center …"): pick the one the request is about.', '',
           '## Table of contents', '']
    for heading, group in (('Memory', memory), ('Flow reports', reports)):
        if not group:
            continue
        out += [f'### {heading}', '']
        for number, doc in enumerate(group, 1):
            updated = time.strftime('%Y-%m-%d', time.localtime(doc['mtime'])) if doc['mtime'] else '?'
            kind = f'{doc["type"]} · ' if doc['kind'] == 'memory' else ''
            out.append(f'{number}. **{doc["title"]}** — `{doc["file"]}` · {kind}{doc["lines"]} lines · updated {updated}')
            if doc['summary']:
                out.append(f'   {doc["summary"]}')
            sub = 0
            for section in doc['sections']:
                if section['title']:
                    sub += 1
                    indent = '   ' + '  ' * max(0, section['level'] - 2)
                    out.append(f'{indent}- {number}.{sub} {section["title"]} — line {section["line"]}')
            about = sorted(set(doc.get('subject', ())) - set(doc.get('joined', ())) - joined_terms(doc['name']))[:10]
            out.append(f'   - About: {", ".join(doc["display"].get(t, t) for t in about)}')
            out.append(f'   - Key terms: {", ".join(key_terms(doc))}')
        out.append('')
    # The index, like a book's: one entry per word (alert and alerts together), and under it each subject it appears in,
    # so "alert" reads "in Alert Center …", "in Budgets …", "in api-validation-workflow". Words that tell nothing apart are
    # left out: ones with digits (ids, hashes), the user's name from paths, and the words of headings most flow reports
    # repeat from their template ("Actor And Identity Context") unless some document is about them.
    template, subject_words = {}, set()
    for doc in ordered:
        subject_words |= set(doc.get('subject', ()))
        if doc['kind'] == 'report':
            for stem in {t for x in doc['sections'] for t in x['heading']}:
                template[stem] = template.get(stem, 0) + 1
    report_count = sum(doc['kind'] == 'report' for doc in ordered)
    skip = {word_stem(Path.home().name.lower()), Path.home().name.lower()}
    places, shown = {}, {}
    for doc in ordered:
        label = f'in {doc["name"]} (memory)' if doc['kind'] == 'memory' else f'in {doc["title"]} (`{Path(doc["file"]).name}`)'
        notable = (set(doc['head']) | {t for x in doc['sections'] for t in x['heading']} |
                   {stem for stem, _ in sorted(doc['weight'].items(), key=lambda item: -item[1])[:30]}) - set(doc.get('joined', ()))
        for stem in notable:
            if re.search(r'\d', stem) or stem in skip or (report_count >= 3 and template.get(stem, 0) > report_count / 2
                                                            and stem not in subject_words):
                continue
            where = [f'§ {x["title"]} (line {x["line"]})' for x in doc['sections'] if x['title'] and stem in x['terms']][:3]
            places.setdefault(stem, []).append(label + (': ' + ', '.join(where) if where else ''))
            word = doc['display'].get(stem, stem)
            shown.setdefault(stem, {}).setdefault(word, 0)
            shown[stem][word] += 1
    out += ['## Index', '']
    for stem in sorted(places, key=lambda t: min(shown[t], key=len).lower()):
        word = ' / '.join(sorted(shown[stem], key=lambda w: (len(w), w)))
        if len(places[stem]) == 1:
            out.append(f'- **{word}** — {places[stem][0]}')
        else:
            out.append(f'- **{word}**')
            out += [f'  - {place}' for place in sorted(places[stem])]
    learned = sorted(learned_common(docs))
    if learned or any(DICTIONARY[key] for key in ('aliases', 'common', 'specific')):
        out += ['', '## Dictionary', '', 'How this project\'s words are read. Add words in `.nocturne/dictionary.json` ("aliases", "common", "specific").', '']
        if DICTIONARY['aliases']:
            out.append('- Aliases: ' + ', '.join(f'{k} → {v}' for k, v in sorted(DICTIONARY['aliases'].items())))
        if learned:
            out.append('- Common here, learned from the entries (never enough alone): ' + ', '.join(learned))
        if DICTIONARY['common']:
            out.append('- Common here, added: ' + ', '.join(sorted(DICTIONARY['common'])))
        if DICTIONARY['specific']:
            out.append('- Specific here (never treated as common): ' + ', '.join(sorted(DICTIONARY['specific'])))
    return '\n'.join(out) + '\n'


# Everyday words that may be in a title or description but never say on their own what a request is about: they qualify
# a document only next to a more specific word ("budget page cache" yes, "cache the response" no).
# Words a request uses about what it shows or attaches ("see the screenshot", "this image"): they are a document's
# subject only when its name or keywords say so (the screenshot tool), and never when the request names another subject.
def soft_container(words, fixed=None):
    """True when a screenshot or image only carries the request: "screenshot of", "image showing", "this screenshot",
    "attached image" (misspelt too: "screnshot of")."""
    stems = [(fixed or {}).get(word_stem(alias(w)), word_stem(alias(w))) for w in words]
    after = {'of', 'from', 'showing', 'shows', 'where'}
    before = {'this', 'attached', 'the', 'see', 'here', 'heres', 'my'}
    return any(a in SOFT_SUBJECT and w2 in after or w1 in before and b in SOFT_SUBJECT
               for (a, b), (w1, w2) in zip(zip(stems, stems[1:]), zip(words, words[1:])))


SOFT_SUBJECT = {word_stem(w) for w in ('screenshot', 'screenshots', 'image', 'images', 'picture', 'pictures', 'photo', 'photos')}

LEARN_FROM = 20  # With this many memory entries, a word in the subjects of LEARN_SHARE of them is learned as common.
LEARN_SHARE = 0.12


def learned_common(docs):
    """Words this project's memory uses so widely ("tenant" in a multi-tenant app) that they cannot say which entry a
    request is about: learned from the entries themselves, so the dictionary grows with the project."""
    memory = [d for d in docs.values() if d['kind'] == 'memory']
    if len(memory) < LEARN_FROM:
        return set()
    use = {}
    for doc in memory:
        for stem in (set(doc.get('name_words', ())) | set(doc.get('subject', ())) | set(doc.get('keyword_terms', ()))) - set(doc.get('phrases', ())):
            use[stem] = use.get(stem, 0) + 1
    limit = max(5, int(len(memory) * LEARN_SHARE))
    return {stem for stem, count in use.items() if count >= limit}


def weak_terms(docs):
    return (WEAK_SUBJECT | DICTIONARY['common_stems'] | learned_common(docs)) - DICTIONARY['specific_stems']


COMMON_ACRONYMS = {'api', 'apis', 'ui', 'ux', 'id', 'ids', 'url', 'uri', 'http', 'https', 'json', 'xml', 'html', 'css', 'js', 'ts', 'sql',
                   'db', 'ci', 'cd', 'pr', 'cli', 'sdk', 'os', 'io', 'ip', 'tcp', 'udp', 'dns', 'ssh', 'ssl', 'tls', 'jwt', 'csv', 'pdf',
                   'png', 'svg', 'gui', 'cpu', 'gpu', 'ram', 'ok', 'faq', 'todo', 'env', 'dev', 'qa', 'utf'}
COMMON_TERMS = {word_stem(alias(w)) for w in COMMON_ACRONYMS}  # pr: pullrequest, ci: pipeline.
NAME_FILLER = {word_stem(w) for w in ('tool', 'tools', 'feature', 'features', 'flow', 'flows', 'workflow', 'page', 'pages', 'panel',
                                       'screen', 'setup', 'command', 'center', 'end', 'fact', 'facts', 'info', 'details', 'guide',
                                       'overview')}


def subjects(docs):
    """What each document is about, as stems: its name, title and description, plus the keywords no other document is
    about. A keyword another document shares ("alert" in an API-testing habit, while the Alert Center report is about
    alerts) says nothing about which one a request means, so on its own it never makes a match."""
    shared = {}
    for doc in docs.values():
        for stem in set(doc.get('keyword_terms', ())) | set(doc.get('subject', ())):
            shared[stem] = shared.get(stem, 0) + 1
    about = {}
    for rel, doc in docs.items():
        declared = set(doc.get('keyword_terms', ())) | {stem for stem, _ in text_words(doc.get('name', ''))}
        subject = set(doc.get('subject', doc['head'])) | {k for k in doc.get('keyword_terms', ()) if shared[k] == 1}
        about[rel] = {stem for stem in subject if stem not in SOFT_SUBJECT or stem in declared}
    return about


def one_slip(typed, word):
    """Whether typed is word with two neighbouring letters swapped, or with one letter inside it left out."""
    if len(typed) == len(word):
        diff = [i for i in range(len(word)) if typed[i] != word[i]]
        return len(diff) == 2 and diff[1] == diff[0] + 1 and typed[diff[0]] == word[diff[1]] and typed[diff[1]] == word[diff[0]]
    return len(word) == len(typed) + 1 and any(word[:i] + word[i + 1:] == typed for i in range(1, len(word) - 1))


SPELLING = []  # [docs, (vocabulary, spelled, inflected, declared)] of the index last looked up: a prompt looks its words up twice.
FUZZY_WORD_THRESHOLD = 0.80


def fuzzy_matches(word, candidates, threshold=FUZZY_WORD_THRESHOLD):
    """Return every indexed spelling within the dynamic similarity threshold, closest first.

    The candidate list comes from the current project's memory index, so new project terms become searchable without a
    global dictionary update. Short words are left exact to avoid turning ordinary words into unrelated project names.
    """
    import difflib
    if len(word) < 5:
        return []

    def distance(first, second):
        row = list(range(len(second) + 1))
        for i, char in enumerate(first, 1):
            next_row = [i]
            for j, other in enumerate(second, 1):
                next_row.append(min(next_row[-1] + 1, row[j] + 1, row[j - 1] + (char != other)))
            row = next_row
        return row[-1]

    matches = []
    max_delta = max(2, int(len(word) * (1 - threshold)) + 1)
    for candidate in candidates:
        if not candidate or abs(len(candidate) - len(word)) > max_delta:
            continue
        aligned = word[1:] == candidate or candidate[1:] == word
        if word[0].lower() != candidate[0].lower() and not aligned:
            continue
        ratio = difflib.SequenceMatcher(None, word.lower(), candidate.lower()).ratio()
        if ratio < threshold:
            continue
        # A similarity score alone makes unrelated short words such as "eslint" and "lint" look close.
        # Keep edits to roughly one fifth of the word, plus a single adjacent transposition; permit a missing first
        # character too, since that is a common typo and still has a clear alignment.
        edits = distance(word.lower(), candidate.lower())
        # A long word may miss two letters when it is still very close ("scrnshot": screenshot, ratio 0.89; "eslint": lint is not).
        plausible = edits <= max(1, int(len(word) * (1 - threshold))) or one_slip(word, candidate) or (edits == 2 and len(word) >= 8 and ratio >= 0.85)
        if plausible or aligned:
            matches.append((candidate, ratio))
    return sorted(matches, key=lambda item: (-item[1], item[0]))


def spelling(docs):
    """The index's vocabulary (stems), its spelled words (word -> stem: the words as written, and the shorthand that means
    one), the inflections of them that stem back to the same word ("routes" for rout, "anomalies" for anomaly), and its
    declared terms (names, keywords, descriptions), for typo correction."""
    if SPELLING and SPELLING[0] is docs:
        return SPELLING[1]
    vocabulary = {stem for doc in docs.values() for field in ('weight', 'subject', 'keyword_terms', 'phrases') for stem in doc.get(field, ())}
    declared = {stem for doc in docs.values() for field in ('subject', 'keyword_terms', 'named') for stem in doc.get(field, ())}
    spelled = {}
    for doc in docs.values():
        for stem, word in doc.get('display', {}).items():
            spelled.setdefault(word, stem)
    for doc in docs.values():
        for word in doc.get('forms', ()):
            spelled.setdefault(word, word_stem(alias(word)))
    for short, full in list(TERM_ALIASES.items()) + list(DICTIONARY['aliases'].items()):
        if len(short) >= 5 and word_stem(full) in vocabulary:
            spelled.setdefault(short, word_stem(full))  # "postgres" for postgresql: so "pstgres" finds it.
    inflected = {}
    for word, stem in list(spelled.items()) + [(stem, stem) for stem in vocabulary]:
        if word.isalpha() and len(word) >= 4:
            base = word[:-1] if word.endswith('e') else word
            for form in (word + 's', word + 'es', word + 'ed', word + 'ing', word + 'e', word + 'er', word + 'ion', word + 'ation',
                         base + 'ing', base + 'ed', base + 'ion', base + 'ation', base + 'ions', word[:-1] + 'ies' if word.endswith('y') else word):
                if form not in spelled and form not in inflected and word_stem(alias(form)) == stem:
                    inflected[form] = stem
    SPELLING[:] = [docs, (vocabulary, spelled, inflected, declared)]
    return SPELLING[1]


def known_terms(docs, terms, prompt='', corrected=None):
    """The prompt's words, with a misspelt or longer form of an indexed word mapped to it: "distributiong" to distribution,
    "budgts" to budget, "alocation" to allocation. Only words the index doesn't know are mapped, and only to a close word
    with the same first letter. Misspellings are compared as whole words (the prompt's and the index's), since a typo
    can change the stem ("alocation" stems to aloc, "allocation" to alloc). The words as written in the index come first,
    then their inflections; between two candidates, a declared word (a name, keyword or description word) wins, then
    one that pairs with a neighbour into an indexed phrase ("css modles": css modules, not models)."""
    import difflib
    vocabulary, spelled, inflected, declared = spelling(docs)
    surface = {stem: word for stem, word in text_words(clean_prompt(prompt))} if prompt else {}
    found = set()
    words = prompt_words(prompt)
    stems = [word_stem(alias(w)) for w in words if not stopword(w)]
    if prompt:  # A keyword phrase written with a common word in it ("make up", "set up"), matched exactly.
        phrases = {k for doc in docs.values() for k in doc.get('keyword_terms', ())}
        found |= {join_stem([a, b]) for a, b in zip(words, words[1:]) if len(a) >= 2 and len(b) >= 2} & phrases  # "code owner"

    def pairs(typed, c):
        neighbours = {stems[i + d] for i, stem in enumerate(stems) if stem == typed for d in (-1, 1) if 0 <= i + d < len(stems)}
        return any(c + n in vocabulary or n + c in vocabulary for n in neighbours)

    spellings_by_stem = {}
    for written, stem in spelled.items():
        spellings_by_stem.setdefault(stem, []).append(written)

    def best(typed, near):
        def similarity(stem):
            forms = spellings_by_stem.get(stem, (stem,))
            return max((difflib.SequenceMatcher(None, typed, form).ratio() for form in forms), default=0)
        return max(set(near), key=lambda c: (similarity(c), c in declared, pairs(typed, c), len(c), c))

    corrected = {} if corrected is None else corrected  # Typed stem -> the indexed stem it was taken for.
    for term in terms:
        word = surface.get(term, term)
        typed_word = term in surface or not prompt  # A typed word, not a pair of them.
        if typed_word and term not in vocabulary:
            near = []
            if len(word) >= 5:  # One swapped pair ("ntoes", "authentictaor") or one missing inner letter ("budgt", "pstgres").
                for table in (spelled, inflected):
                    near = near or [table[v] for v in table if v[0] == word[0] and one_slip(word, v)]
                near = near or [v for v in vocabulary if len(term) >= 5 and v[0] == term[0] and one_slip(term, v)]  # budgts: budgt
            if not near:
                near = [spelled[v] for v, _ in fuzzy_matches(word, spelled)]
            if not near:  # A longer form of an indexed word ("distributiong").
                near = [v for v in vocabulary if len(term) >= 6 and len(v) >= 6 and term.startswith(v) and len(term) - len(v) <= 4]
            if near:
                corrected[term] = best(term, near)
                term = corrected[term]
        elif typed_word and prompt and len(word) >= 6 and word not in spelled:  # Written in no entry (an inflection we made up is no proof).
            # A typo that stems to another indexed word ("factores" is not factor): only a declared word one slip away, and
            # when the typed stem is declared too, only one that pairs with a neighbour ("test factores": test factories).
            near = [spelled[v] for v in spelled if v[0] == word[0] and one_slip(word, v) and spelled[v] in declared and spelled[v] != term]
            near = near or [spelled[v] for v, _ in fuzzy_matches(word, spelled)
                            if spelled[v] in declared and spelled[v] != term]
            near = [c for c in near if term not in declared or pairs(term, c)]
            if near:
                corrected[term] = best(term, near)
                term = corrected[term]
        found.add(term)
    if corrected:  # Corrected words pair up again: "sesison start" is session start.
        fixed = [corrected.get(stem, stem) for stem in stems]
        found |= {a + b for a, b, x, y in zip(fixed, fixed[1:], stems, stems[1:]) if (a, b) != (x, y) and len(a) >= 2 and len(b) >= 3}
        found |= {a + b + c for a, b, c, x, y, z in zip(fixed, fixed[1:], fixed[2:], stems, stems[1:], stems[2:])
                  if (a, b, c) != (x, y, z) and min(len(a), len(b), len(c)) >= 3}
    return found


def score_documents(docs, terms, prompt='', soft=True):
    """The documents relevant to the request, with their scores, read like a book's index: every word belongs to a
    context ("alert" in budgets, in the Alert Center, in API testing), so a document counts only when the request names
    what it is about (its subject) or one of its section headings; then its shared words add by where they appear (name /
    description / keywords, a heading, the text) and how rare they are. In long flow reports a word in the text counts
    fully only when it recurs. Weak matches (under 40% of the best one) are dropped, so the hook loads what the request is
    about and nothing that merely shares a word with it."""
    import math
    names = code_names(clean_prompt(prompt)) if prompt else set()
    fixed = {}
    if prompt:
        known_terms(docs, prompt_terms(prompt), prompt, fixed)
    terms = known_terms(docs, terms, prompt)
    total = len(docs) or 1
    name_frequency = {}
    for doc in docs.values():
        for name in doc.get('code_names', ()):
            name_frequency[name] = name_frequency.get(name, 0) + 1
    frequency = {}
    for doc in docs.values():
        for stem in doc['weight']:
            frequency[stem] = frequency.get(stem, 0) + 1
    about = subjects(docs)
    weak = weak_terms(docs)
    keyword_use = {}  # Per kind: a flow report's title doesn't make an entry's keyword ("stripe") any less specific.
    for doc in docs.values():
        for stem in set(doc.get('keyword_terms', ())) | set(doc.get('subject', ())):
            keyword_use[doc['kind'], stem] = keyword_use.get((doc['kind'], stem), 0) + 1
    # "A screenshot of the notes page": the notes are the subject, the screenshot only how the request shows it (SOFT_CONTAINER:
    # "screenshot of", "this image"), when the request without the word still finds a document that isn't about
    # screenshots. "Screenshot keeps failing in CI" is about the screenshot tool.
    if terms & SOFT_SUBJECT and soft and soft_container(prompt_words(prompt), fixed):
        others = score_documents(docs, terms - SOFT_SUBJECT, prompt, soft=False)
        if any(not about[rel] & terms & SOFT_SUBJECT for rel in others):
            return others
    # Report titles are pointers, one line each: a title word no other report's title has names that report.
    title_use = {}
    for doc in docs.values():
        if doc['kind'] == 'report':
            for stem in set(doc.get('named', ())) - weak - NAME_FILLER:
                title_use[stem] = title_use.get(stem, 0) + 1
    # Two words a keyword names together ("brute force") are that keyword: for a document without it, "force" alone is
    # not a hit (branch protection's force pushes).
    said = prompt_words(prompt)
    keyword_phrases = {k for doc in docs.values() for k in doc.get('keyword_terms', ())}
    consumed = {}
    for a, b in zip(said, said[1:]):
        joined = join_stem([a, b])
        joined = fixed.get(joined, ''.join(fixed.get(word_stem(alias(w)), word_stem(alias(w))) for w in (a, b)) if fixed else joined)
        if len(a) >= 2 and len(b) >= 2 and joined in terms and joined in keyword_phrases:
            consumed[joined] = {fixed.get(word_stem(alias(w)), word_stem(alias(w))) for w in (a, b)}
    name_use = {}
    for doc in docs.values():
        for stem in set(doc.get('name_words', ())):
            name_use[stem] = name_use.get(stem, 0) + 1
    scores, coverage, own_name, unique, subject_of = {}, {}, {}, {}, {}
    for rel, doc in docs.items():
        shared_names = names & set(doc.get('code_names', ()))
        own = set(doc.get('keyword_terms', ())) | about[rel]
        gone = {w for joined, parts in consumed.items() if joined not in own for w in parts}
        hits = (terms - gone) & about[rel]
        # Words are counted as words; a description phrase ("service account") only adds a declared term that the rest
        # of the request has to support, so "unit tests" never counts three times.
        distinct = hits - set(doc.get('phrases', ()))
        strong = hits - weak
        named = set(doc.get('named', ())) - weak
        words = set(doc.get('name_words', ())) - NAME_FILLER  # The name's own words: screenshot-tool is one word.
        declared = named | set(doc.get('keyword_terms', ())) | set(doc.get('acronyms', ())) | set(doc.get('phrases', ()))
        # A word that names only this document qualifies it alone: a keyword no other document uses, a specific acronym
        # (ADC), or a one-word name (screenshot-tool). One word of a longer name ("agent" of agent-rules, "login" of
        # google-login) or a description word ("Agent" in the notes entry's prose) could mean another thing, so the
        # request's other words have to show up in the document too ("login alert banner": google-login says the login
        # page shows an alert banner).
        alone = {k for k in doc.get('keyword_terms', ()) if keyword_use.get((doc['kind'], k)) == 1 and k not in COMMON_ACRONYMS} \
            | set(doc.get('acronyms', ())) | (words - weak if len(words) == 1 else set())
        if len(words - weak) == 1 and name_use.get(next(iter(words - weak))) == 1:  # redis-cache, keyworded redis: "redis" alone.
            alone |= words - weak - COMMON_ACRONYMS & set(doc.get('keyword_terms', ()))  # Never "api" of api-validation.
        alone |= set(doc.get('named', ())) - set(doc.get('name_words', ()))  # The whole name ("s3 uploads", "on-call rotation").
        if doc['kind'] == 'report':
            alone |= {stem for stem in words if title_use.get(stem) == 1}
        found = set(doc['weight']) if doc['kind'] == 'memory' else {t for x in doc['sections'] for t in x['heading']}
        support = (terms - gone - hits - weak) & found
        if {w for w in strong & words - NAME_FILLER - COMMON_TERMS if name_use.get(w) == 1}:  # Names this entry only ("terraform"): "plan" supports too.
            support |= (terms - gone - hits) & found
        if (strong & alone) or len(hits & words) >= 2 or len(distinct - weak) >= 2 or ((distinct - weak) & declared and len(distinct) >= 2) or shared_names \
                or (hits & declared and len(support) >= (1 if strong & declared else 2)):
            counted = (terms - gone) & set(doc['weight'])
            coverage[rel] = (terms - gone) & (about[rel] | set(doc['weight']) | found)
            unique[rel], subject_of[rel] = strong & alone, declared | about[rel]
            if strong & alone & words:
                own_name[rel] = True  # Named by its own name word ("pnpm"): another entry that only mentions it can't explain it away.
        else:  # Not the document's subject: only a section whose heading the request names (two of its words).
            counted = {t for x in doc['sections'] if len(terms & set(x['heading'])) >= 2 for t in x['terms']} & terms
        # "big query" counts once where only the text has its parts; a name made of them ("invoice api") keeps them.
        counted -= {w for joined, parts in consumed.items() if joined in counted for w in parts} - about[rel] - declared
        head = set(doc['head'])
        headings = {t for x in doc['sections'] for t in x['heading']}
        score = sum(FIELD_WEIGHT['head'] * (1 + math.log(total / name_frequency[name])) for name in shared_names)
        for stem in counted:
            rarity = 1 + math.log(total / frequency[stem])
            if stem in head:
                score += FIELD_WEIGHT['head'] * rarity
            elif stem in headings:
                score += FIELD_WEIGHT['heading'] * rarity
            else:
                score += rarity * (min(1.0, doc['weight'][stem] / 3) if doc['kind'] == 'report' else 1.0)
        if score >= 1.0:
            scores[rel] = score
    # The most specific context wins: a document whose named subject words are all inside another document's (of the same
    # kind) is what the request merely touches ("cache" alone, when another report is about the budget's cache).
    named = {rel: (terms & about[rel]) | {'code:' + n for n in names & set(docs[rel].get('code_names', ()))} for rel in scores}
    for rel in list(scores):
        if named[rel] and any(named[rel] < named[other] and (docs[rel]['kind'] != 'memory' or not coverage.get(rel, set()) - coverage.get(other, set()))
                              for other in scores if docs[other]['kind'] == docs[rel]['kind']):
            del scores[rel]
    # Explained away: a document that explains only some of the words another one explains in full ("purge the cdn after
    # the release": the CDN entry says exactly that, the GDPR entry only has "purge").
    # An entry named by its own unique keyword ("token" of the credentials entry) is explained only by one that declares that
    # word too, or that says the whole request ("purge the cdn after the release"); one that merely mentions it in passing,
    # while other asks of the request ("is the number correct", "do a comparison") stay unexplained, does not.
    request = {fixed.get(word_stem(alias(w)), word_stem(alias(w))) for w in said if not stopword(w)} - weak
    for rel in [rel for rel in scores if rel in coverage and docs[rel]['kind'] == 'memory' and not own_name.get(rel)]:
        if any(coverage[rel] < coverage[other] and (unique.get(rel, set()) <= subject_of.get(other, set()) or request <= coverage[other])
               for other in scores if other in coverage and docs[other]['kind'] == 'memory'):
            del scores[rel]
    # Per kind: a report pointer is judged against the other reports, not against a memory entry's score.
    best = {}
    for rel, score in scores.items():
        best[docs[rel]['kind']] = max(best.get(docs[rel]['kind'], 0), score)
    return {rel: score for rel, score in scores.items() if score >= 0.4 * best[docs[rel]['kind']]}


def section_text(cwd, doc, terms, limit):
    """A relevant entry for the context: whole when short, else its heading block plus only the sections that match."""
    text = read_head(Path(cwd, doc['file']), limit + 1).lstrip('﻿')
    if doc['chars'] <= limit:
        return text
    lines = read_head(Path(cwd, doc['file']), 400_000).lstrip('﻿').splitlines()
    sections = doc['sections']
    keep = [i for i, x in enumerate(sections) if terms & set(x['terms'])]
    if not keep or not sections:
        return text[:limit] + '\n[truncated; read the file for the rest]'
    parts = ['\n'.join(lines[:max(0, sections[0]['line'] - 1)][:20])]
    for i in keep:
        stop = sections[i + 1]['line'] - 1 if i + 1 < len(sections) else len(lines)
        parts.append('\n'.join(lines[sections[i]['line'] - 1:stop]))
    shown = '\n'.join(part for part in parts if part.strip())[:limit]
    others = [x['title'] for j, x in enumerate(sections) if j not in keep and x['title']]
    if others:
        shown += f'\n[Only the matching sections are shown; also in this file: {", ".join(others[:8])}]'
    return shown


FOLLOW_UP = re.compile(r"\b(it|this|that|these|those|them|same|again|above|previous|earlier|memory|memories)\b", re.I)
CONFIRMATION_PROMPT = re.compile(r'^\s*(?:go|yes|yeah|yep|ok(?:ay)?|confirmed?|sure|do it|do that|proceed|sounds good|option\s+[1-9]|[1-9])(?:[.!?]|\s|$)', re.I)
REFERENTIAL_ACTION = re.compile(r'^\s*(?:remove|delete|keep|make|set|switch|check\s*out|checkout|use|apply|implement|run|do|choose|create|move|open|close|take|go\s+with)\b.{0,300}\b(?:it|this|that|these|those|them|same|one|other|option\s+[1-9])\b', re.I | re.S)


# "How do I run this backend?": "run" and "local" are too common to pick a note by, so a question about starting the
# project loads its environment notes about running it (a real miss: `local-pages-local-runtime` was never loaded).
RUN_QUESTION = re.compile(
    r'(?i)(?:\bhow\s+(?:do|can|should|would|to|ti)\b[^?.\n]{0,40}?\b(?:run|start|launch|serve|boot)(?:\s+up)?\s+'
    r'(?:(?:[\w-]+\s+){0,3}?(?:backend|frontend|app|server|services?|project|site|stack)\b|(?:it|this|everything)\b(?!\s+(?:test|migration))|locally\b)'
    r'|\b(?:run|start|launch)\s+(?:this|the|our|my)\s+(?:[\w-]+\s+){0,3}?(?:backend|frontend|app|server|services?|project|site|stack)\b)')
# A run note says so in its name or keywords, or its description says how something is started or run locally. A fact that
# something merely runs ("production runs on Kubernetes", "backups run every 6 hours") is not one.
RUN_DECLARED = re.compile(r'(?i)\b(?:run|runtime|startup|run commands|local setup|local run|dev server)\b')
RUN_STATED = re.compile(r'(?i)\b(?:runs?|running|starts?)\b[^.]{0,30}?\blocally\b|\blocally\b[^.]{0,30}?\b(?:run|start)|'
                        r'\b(?:services?|app|server|backend|frontend|site|project)\b[^.]{0,20}?\bstarts? (?:with|from)\b')
RUN_NOTES = 4


def run_notes(memory, terms):
    """The environment entries about running the project, those sharing most words with the request first."""
    found = [rel for rel, doc in memory.items() if doc['type'] == 'environment'
             and (RUN_DECLARED.search(f'{doc["name"]} {" , ".join(doc["keywords"])}'.replace('-', ' ')) or RUN_STATED.search(doc['summary']))]
    return sorted(found, key=lambda rel: (-len(terms & set(memory[rel]['weight'])), rel))[:RUN_NOTES]


def uses_previous_context(prompt):
    cleaned = clean_prompt(prompt).strip()
    return bool(CONFIRMATION_PROMPT.search(cleaned) or (len(cleaned) <= 500 and REFERENTIAL_ACTION.search(cleaned)))


def memory_context(cwd, limit=9000, prompt='', earlier=()):
    """The project's memory for this prompt. The hook looks the request up in the memory index first (table of contents and
    index, below), so it already knows what to load: only the matching entries (whole, or just their matching sections)
    and pointers to matching flow reports. Nothing else enters the context. Returns (context, info). Never writes memory.
    `earlier` is the previous prompt's subject: a follow-up that names nothing itself ("check the memory on how to do it")
    is looked up with it; info['subject'] is the subject to keep for the next prompt."""
    docs = memory_index(cwd)
    memory = {rel: d for rel, d in docs.items() if d['kind'] == 'memory'}
    info = {'entries': len(memory), 'relevant': [], 'reports': [], 'loaded': 0, 'total': sum(d['chars'] for d in memory.values())}
    if not memory:
        return '', info
    terms = known_terms(docs, prompt_terms(prompt), prompt)  # Misspelt words mapped, so sections are picked by the right words too.
    scores = score_documents(docs, terms, prompt)
    info['subject'] = sorted(terms)[:60]
    confirmation = uses_previous_context(prompt)
    if earlier and confirmation:
        terms |= set(earlier)
        scores = score_documents(docs, terms, prompt)
        info['subject'] = sorted(terms)[:60]
    elif not scores and earlier and FOLLOW_UP.search(clean_prompt(prompt) or prompt):
        terms = terms | set(earlier)
        scores = score_documents(docs, terms, prompt)
        info['subject'] = sorted(terms)[:60]  # Kept, so a second follow-up still knows what "it" is.
    if RUN_QUESTION.search(prompt.split('\n\nPrevious assistant context:')[0]):
        top = max(scores.values(), default=0)
        for rank, rel in enumerate(run_notes(memory, terms)):
            scores[rel] = top + RUN_NOTES - rank
    relevant = sorted((rel for rel in memory if rel in scores), key=lambda rel: (-scores[rel], memory_sort_key(memory[rel])))
    reports = sorted((rel for rel in docs if rel in scores and docs[rel]['kind'] == 'report'), key=lambda rel: -scores[rel])[:3]
    info['relevant'] = [Path(rel).name for rel in relevant]
    info['reports'] = [Path(rel).name for rel in reports]
    if not relevant and not reports:
        # The hook already checked the index: nothing to load. One line, so the agent knows memory exists without reading it.
        return (f'Project memory ({MEMORY}/): Nocturne checked its index for this request and no entry matched, so none was '
                f'loaded. If the request turns out to depend on project facts, look them up in {INDEX_DIR}/CONTENTS.md '
                '(table of contents and index) and open only the entries it points to. That folder is generated: never edit it.'), info
    lines = [f'Project memory ({MEMORY}/) — facts the user confirmed for this project, picked for this request by Nocturne '
             f'from its memory index. Read them before investigating.',
             'If an entry answers the request, answer from it: do not search the web and do not re-investigate code it '
             f'already covers. Name the memory file you used ({MEMORY}/<name>.md).',
             'Search the code or the web only for what memory does not cover, and say that you are doing so. If something you '
             'find contradicts an entry, say so and update that entry. The current user prompt wins over stale memory.',
             f'Only the matching entries are loaded ({len(relevant)} of {len(memory)}). For anything else, look it up in '
             f'{INDEX_DIR}/CONTENTS.md (table of contents and index) and open only what it points to; do not read every entry.',
             'When the user supplies a lasting correction, update the matching memory entry, preserving unrelated facts. Never save secrets.',
             f'{INDEX_DIR}/ is generated by Nocturne from memory: never edit it, and look facts up in {MEMORY}/, not in the index.']
    if relevant:
        lines.append('Relevant to this request: ' + ', '.join(f'{MEMORY}/{Path(rel).name}' for rel in relevant) + '.')
    if reports:
        lines += ['', 'Flow reports about this request (open them for the traced code paths):']
        for rel in reports:
            doc = docs[rel]
            where = [f'§ {x["title"]} (line {x["line"]})' for x in doc['sections'] if x['title'] and terms & set(x['terms'])][:4]
            lines.append(f'- {rel} — {doc["title"]}' + (' · ' + ', '.join(where) if where else ''))
    budget = limit
    for rel in relevant:
        if budget < 400:
            lines.append(f'\n[More relevant entries were not loaded for space: open them through {INDEX_DIR}/CONTENTS.md.]')
            break
        text = section_text(cwd, memory[rel], terms, min(3000, budget))
        lines.append(f'\n=== {rel}  (relevant to this request) ===\n{text}')
        budget -= len(text)
        info['loaded'] += len(text)
    return '\n'.join(lines), info


def confirmation_context(event, provider):
    """The last assistant text in this CLI session, used only to resolve a short user confirmation or referential action."""
    session = event.get('session_id') or ''
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', session):
        return ''
    supplied = event.get('transcript_path')
    transcript = Path(supplied) if isinstance(supplied, str) and supplied else None
    if transcript is None and provider == 'claude':
        project = os.environ.get('NOCTURNE_PROJECT') or event.get('cwd') or os.getcwd()
        folder = re.sub(r'[^A-Za-z0-9]', '-', project)
        root = Path(os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude'))) / 'projects' / folder
        transcript = root / f'{session}.jsonl'
    elif transcript is None and provider == 'codex':
        root = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'sessions'
        matches = list(root.glob(f'*/*/*/rollout-{session}.jsonl'))
        transcript = max(matches, key=lambda path: path.stat().st_mtime_ns) if matches else None
    if not transcript or not transcript.is_file():
        return ''

    def text_blocks(value):
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [text for item in value for text in text_blocks(item)]
        if isinstance(value, dict):
            if value.get('type') in ('text', 'output_text', 'input_text') and isinstance(value.get('text'), str):
                return [value['text']]
            if 'content' in value:
                return text_blocks(value['content'])
        return []

    try:
        with transcript.open(errors='replace') as handle:
            recent = list(deque(handle, maxlen=300))
        for line in reversed(recent):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            payload = row.get('payload')
            payload = payload if isinstance(payload, dict) else row
            message = payload.get('message') if isinstance(payload.get('message'), dict) else payload
            role = message.get('role') or payload.get('role') or row.get('type')
            if role == 'gemini':
                role = 'assistant'
            if role != 'assistant':
                continue
            parts = text_blocks(message.get('content'))
            value = '\n'.join(part.strip() for part in parts if part.strip())
            if value:
                return value[-5000:]
    except OSError:
        pass
    return ''


def memory_notice(info):
    """The line shown in the conversation each time memory is checked, so the user can see it was read and what it cost."""
    count, relevant = info['entries'], info['relevant']
    entries = f'{count} entr{"y" if count == 1 else "ies"}'
    size = lambda chars: f'{chars / 1000:.1f}k' if chars >= 1000 else str(chars)
    if relevant:
        names = ', '.join(relevant[:3]) + (f' +{len(relevant) - 3} more' if len(relevant) > 3 else '')
        found = f'{len(relevant)} matched ({names}); loaded {size(info["loaded"])} of {size(info["total"])} chars'
    else:
        found = 'none matched this prompt, nothing loaded'
    reports = f' · {len(info["reports"])} flow report{"" if len(info["reports"]) == 1 else "s"} point here' if info['reports'] else ''
    return f'Nocturne checked the memory index: {entries}, {found}{reports}'


def compact_context(cwd, session):
    """After a compact, the session's own flow reports, loaded again so their findings are not lost. A session that
    starts or resumes gets no added context; the only skill that runs by itself is the impact check around edits."""
    mine = [r for r in list_reports(cwd) if session and r['session'] == session]
    lines = ['The conversation was just compacted. This session\'s own flow reports, loaded again so their findings',
             'are not lost (check what they cite before relying on a line that may have changed):']
    reloaded = 0
    for report in mine[:3]:
        text = read_report(cwd, report['id'])
        if text:
            lines += ['', f'=== {REPORTS}/{report["id"]}.md ===', text]
            reloaded += 1
    return ('\n'.join(lines) if reloaded else ''), reloaded


COMPACT_MEMORY = 10  # Memory entries remembered per session, to load again after a compact.


def compact_memory(cwd, names, limit=9000):
    """After a compact, the memory entries this session's prompts loaded (kept in its memory-turns record), loaded again:
    both CLIs drop hook context when they compact, and Codex keeps none of it. Returns (context, names loaded)."""
    lines = [f'The conversation was just compacted. Project memory ({MEMORY}/) this session had loaded, loaded again: facts the '
             'user confirmed for this project. The current user prompt wins over them; name the file when you use one.']
    loaded, budget = [], limit
    for name in names or ():
        if not isinstance(name, str) or not re.fullmatch(r'[\w.-]{1,120}\.md', name):
            continue
        try:
            text = Path(cwd, MEMORY, name).read_text(errors='replace').strip()
        except OSError:
            continue  # Deleted or renamed since: nothing to bring back.
        if budget < 400:
            lines.append(f'\n[More entries were not loaded for space: open them through {INDEX_DIR}/CONTENTS.md.]')
            break
        text = text[:min(3000, budget)]
        lines.append(f'\n=== {MEMORY}/{name} ===\n{text}')
        budget -= len(text)
        loaded.append(name)
    return ('\n'.join(lines) if loaded else ''), loaded


def exclude_from_git(cwd):
    """Keep .nocturne/ out of commits without touching a tracked file: .git/info/exclude is local to the clone."""
    try:
        git = Path(cwd, '.git')
        if not git.is_dir():
            return
        exclude = git / 'info' / 'exclude'
        text = exclude.read_text() if exclude.exists() else ''
        if not re.search(r'^/?\.nocturne/?$', text, re.M):
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(text + ('' if not text or text.endswith('\n') else '\n') + '.nocturne/\n')
    except OSError:
        pass


# Tool calls: what a call runs and what it edits

def shell_command(tool_input):
    """The shell command a tool call runs, from Claude's Bash or Codex's shell tools."""
    if not isinstance(tool_input, dict):
        return ''
    for key in ('command', 'cmd'):
        value = tool_input.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            if len(value) >= 3 and os.path.basename(value[0]) in ('bash', 'sh', 'zsh', 'dash') and value[1] in ('-c', '-lc'):
                return value[2]
            return ' '.join(value)
    return ''


def all_strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in all_strings(v)]
    if isinstance(value, dict):
        return [s for v in value.values() for s in all_strings(v)]
    return []


def patch_edits(patch, when='before'):
    """The files an apply_patch changes, with the lines it removes (before) or adds (after)."""
    marker = '+' if when == 'after' else '-'
    edits, current = [], None
    for line in patch.splitlines():
        header = re.match(r'^\*\*\* (Update|Delete|Add) File: (.+)$', line)
        if header:
            current = None
            if (header[1] == 'Add' and when == 'before') or (header[1] == 'Delete' and when == 'after'):
                continue
            current = {'file': header[2].strip(), 'edits': [] if header[1] == 'Update' else None}
            edits.append(current)
            continue
        if current and current['edits'] is not None and line.startswith(marker) and line[1:].strip():
            current['edits'].append(line[1:])
    return edits


def file_edits(provider, tool, tool_input, when='before'):
    """[{'file', 'edits'}]: the text each edit replaces (before) or wrote (after); edits None for a whole-file write."""
    if not isinstance(tool_input, dict):
        return []
    patches = [s for s in all_strings(tool_input) if '*** Begin Patch' in s]
    if patches:
        return [e for patch in patches for e in patch_edits(patch, when)]
    path = tool_input.get('file_path') or tool_input.get('notebook_path')
    if not isinstance(path, str):
        return []
    key = 'new_string' if when == 'after' else 'old_string'
    if tool == 'Write':
        return [{'file': path, 'edits': None}]
    if tool == 'Edit' and isinstance(tool_input.get(key), str):
        return [{'file': path, 'edits': [tool_input[key]], 'every': tool_input.get('replace_all') is True}]
    if tool == 'MultiEdit' and isinstance(tool_input.get('edits'), list):
        edits = [e for e in tool_input['edits'] if isinstance(e, dict) and isinstance(e.get(key), str)]
        return [{'file': path, 'edits': [e[key] for e in edits], 'every': any(e.get('replace_all') is True for e in edits)}]
    if tool == 'NotebookEdit':
        return [{'file': path, 'edits': None}]
    return []


def scope_capable(tool, tool_input, edits, command):
    """Any tool call that can change files, including an Add/Delete patch with no before/after lines."""
    return bool(re.search(r'(edit|write|patch)', tool or '', re.I) or edits or
                any('*** Begin Patch' in value for value in all_strings(tool_input)) or
                command and not read_only(command))


# Memory that forbids a tool must hold whatever the prompt was about: the prompt lookup only loads entries the request
# names, so "check the Settings page" never loaded "never use Chrome DevTools" and the agent opened the browser.
TOOL_BAN = re.compile(r"\b(?:never|do not|don't|dont|must not|should not|shouldn't|no longer|stop)\s+(?:use|using|call|calling|run|running|"
                      r"open|opening|launch|launching|touch)\b|\bnot allowed\b|\bforbidden\b|\bbanned\b", re.I)
NATIVE_TOOL_SERVERS = {'browser_call': 'chrome-devtools', 'browser_tools': 'chrome-devtools'}  # Nocturne Agent's MCP bridge.


def tool_phrase(text):
    """A tool or MCP server name as plain words: chrome-devtools, ChromeDevTools and "Chrome DevTools" are all "chrome devtools"."""
    text = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', text)
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split())


def banned_tool(project, tool):
    """(entry, description) of a memory entry that says not to use this tool, else None. Only a whole tool counts: an MCP
    server (`mcp__server__*`, or the server named in words) or a tool named with two or more words (WebFetch); a one-word
    built-in such as Bash or Edit is never banned this way, since "don't use Edit on generated files" is about the files."""
    server = NATIVE_TOOL_SERVERS.get(tool) or (tool.split('__')[1] if tool.startswith('mcp__') and tool.count('__') >= 2 else '')
    phrases = {tool_phrase(name) for name in (server, '' if server else tool)} - {''}
    phrases = {phrase for phrase in phrases if len(phrase.split()) > 1 or server}
    if not phrases:
        return None
    folder = Path(project, MEMORY)
    for name in list_dir(folder):
        if not name.endswith('.md'):
            continue
        text = read_head(folder / name, 20_000)
        if not TOOL_BAN.search(text):
            continue
        for clause in re.split(r'[.;!?\n]+|,\s*but\b', text):
            cue = TOOL_BAN.search(clause)
            if not cue:
                continue
            after = clause[cue.end():]
            named = {pattern for pattern in re.findall(r'`(mcp__[\w-]+?)(?:__[\w*-]*)?`', after)}
            words = f' {tool_phrase(after)} '
            if (server and f'mcp__{server}' in named) or any(f' {phrase} ' in words for phrase in phrases):
                fields = frontmatter(text)
                return f'{MEMORY}/{name}', ' '.join((fields.get('description') or clause).split())[:200]
    return None


# Notes before code search (asked for by the user: an agent searched instead of using the saved note). A code search that
# saved notes cover is refused and the notes are given again, each note once per prompt so it can never trap an agent;
# a prompt that asks to search the code is not gated.
SEARCH_ASKED = re.compile(
    r'(?i)\b(?:search|grep|scan|explore|trace|investigate|dig|look|check|read|find|review|audit|inspect|analy[sz]e)\b[^.?!\n]{0,40}?'
    r'\b(?:code|codebase|source|repo|repository|implementation)\b|\bwhere\s+(?:is|are|does|do)\b[^.?!\n]{0,60}?'
    r'\b(?:defined|used|called|implemented|declared)\b|(?:^|\s)[/$](?:nocturne-(?:init-feature|review|debugging|impact-check)|code-review)\b')
SEARCH_REFUSED = re.compile(r"(?i)\b(?:don'?t|do not|never|no need to|without|instead of|stop|didn'?t|did not|not)\b[^.?!,\n]{0,25}$")
SEARCHERS = ('rg', 'grep', 'egrep', 'fgrep', 'ag', 'ack', 'fd', 'fdfind', 'find', 'tree')
SEARCH_WRAPPERS = ('sudo', 'time', 'nice', 'command', 'env', 'timeout', 'stdbuf')
NOTES_PARALLEL = 2  # Seconds: searches started together with a refused one are refused too; a retry after reading takes longer.
NOTES_BUDGET = 8000


def asks_code_search(prompt):
    return any(not SEARCH_REFUSED.search(prompt[:match.start()]) for match in SEARCH_ASKED.finditer(prompt))


CHECK_ASKED = re.compile(
    r'(?i)(?:^|[.!?\n]\s*|\b(?:please|then|and|now|also|just|go|you can|can you|could you|should|must|need to|have to)\s+)'
    r'(?:run|execute|start|kick off|do|re-?run)\b[^.?!\n]{0,40}?\b(?:tests?|checks?|test suite|suite|pytest|check\.py)\b')


def asks_checks(prompt):
    """Whether the prompt tells the agent to run the tests or checks ("run the full check", "can you run the tests")."""
    return any(not SEARCH_REFUSED.search(prompt[:match.start()]) for match in CHECK_ASKED.finditer(prompt))


CHECK_PROGRAMS = ('pytest', 'py.test', 'tox', 'nox', 'jest', 'vitest', 'mocha', 'phpunit', 'rspec', 'ctest', 'playwright', 'cypress',
                  'nosetests', 'bats', 'behave', 'karma')
CHECK_SCRIPT = re.compile(r'(?:^|/)(?:checks?|tests?|test[_-]\w+|\w+[_-](?:checks?|tests?))\.py$')
CHECK_SHELL = re.compile(r'(?:^|/)(?:run[_-]?)?(?:tests?|checks?)(?:[_.-]\w+)*\.sh$')
CHECK_TARGETS = {'go': ('test', 'vet'), 'cargo': ('test', 'check', 'nextest'), 'make': ('test', 'tests', 'check', 'verify'),
                 'mvn': ('test', 'verify'), 'gradle': ('test', 'check'), 'gradlew': ('test', 'check'), 'dotnet': ('test',),
                 'mix': ('test',), 'bundle': ('exec rspec',)}
PACKAGE_RUNNERS = ('npm', 'pnpm', 'yarn', 'bun')
CHECK_SCRIPT_NAMES = ('test', 'check', 'e2e', 'typecheck', 'verify')


def check_runs(command, depth=0):
    """The test suites and check scripts a shell command runs ("pytest", "python3 check.py", "npm test", "go test"…), by
    name; empty when it runs none. Heredoc bodies and the text of other commands' arguments are not looked at."""
    command = re.sub(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?:\n|$)", ' ', command or '', flags=re.S)
    found = []
    for segment in re.split(r'&&|\|\||[;|\n]', command):
        try:
            words = shlex.split(segment, comments=False)
        except ValueError:
            words = segment.split()
        while words and (re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*', words[0]) or words[0] in SEARCH_WRAPPERS or re.fullmatch(r'\d+[smhd]?', words[0])):
            words.pop(0)
        if not words:
            continue
        program, args = os.path.basename(words[0]), words[1:]
        flags = [a for a in args if a.startswith('-')]
        positional = [a for a in args if not a.startswith('-')]
        if program in ('bash', 'sh', 'zsh', 'dash') and depth < 2:
            script = next((a for a in args if a == '-c' or (a.startswith('-') and a.endswith('c'))), None)
            if script and args.index(script) + 1 < len(args):
                found += check_runs(args[args.index(script) + 1], depth + 1)
                continue
            if positional and CHECK_SHELL.search(positional[0]):
                found.append(f'{program} {positional[0]}')
            continue
        if re.fullmatch(r'python[\d.]*', program):
            if '-m' in args and args.index('-m') + 1 < len(args):
                module = args[args.index('-m') + 1]
                if module.split('.')[0] in ('pytest', 'unittest', 'tox', 'nose', 'nose2', 'coverage', 'doctest'):
                    found.append(f'{program} -m {module}')
            elif positional and CHECK_SCRIPT.search(positional[0]):
                found.append(f'{program} {positional[0]}')
        elif program in CHECK_PROGRAMS:
            found.append(program)
        elif program in PACKAGE_RUNNERS:
            sub = positional[0] if positional else ''
            nxt = positional[1] if len(positional) > 1 else ''
            if sub in ('t', 'tst') or sub.split(':')[0] in CHECK_SCRIPT_NAMES or (sub in ('run', 'run-script') and nxt.split(':')[0] in CHECK_SCRIPT_NAMES):
                found.append(f'{program} {sub} {nxt}'.strip())
            elif sub in ('exec', 'dlx', 'x') and nxt in CHECK_PROGRAMS:
                found.append(f'{program} {sub} {nxt}')
        elif program in ('npx', 'bunx') and positional and positional[0] in CHECK_PROGRAMS:
            found.append(f'{program} {positional[0]}')
        elif program in CHECK_TARGETS and positional and ' '.join(positional[:2]) in CHECK_TARGETS[program] + tuple(t for t in CHECK_TARGETS[program]):
            found.append(f'{program} {positional[0]}')
        elif program in CHECK_TARGETS and positional and positional[0] in CHECK_TARGETS[program]:
            found.append(f'{program} {positional[0]}')
        elif CHECK_SHELL.search(words[0]):
            found.append(program)
    return found


CHECK_DECLARED = re.compile(r'(?i)\b(?:checks?|tests?|testing|test suite|check\.py|headless|focused checks?)\b')
CHECK_NOTES = 4


def check_notes(docs, terms):
    """The memory entries that say how this project is checked or tested (a name or keyword says so), those sharing most
    words with the request first."""
    found = [rel for rel, doc in docs.items() if doc['kind'] == 'memory'
             and CHECK_DECLARED.search(f'{doc["name"]} {" , ".join(doc["keywords"])}'.replace('-', ' ').replace('_', ' '))]
    return sorted(found, key=lambda rel: (-len(terms & set(docs[rel]['weight'])), rel))[:CHECK_NOTES]


def is_code_place(path, project):
    """Inside the project, and neither its saved notes nor a log."""
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(project))
    return rel.split(os.sep)[0] not in ('..', '.nocturne') and not rel.endswith(('.log', '.jsonl'))


def shell_searches(command, cwd, project, depth=0):
    """The patterns of the code searches a shell command runs. A search that filters another command's output
    (`npm test | grep FAIL`) or only looks outside the project or in its saved notes is not one."""
    try:
        lexer = shlex.shlex(command.replace('\n', ' ; '), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    found, statement = [], []
    for token in [*tokens, ';']:
        if token not in (';', '&&', '||', '&', '(', ')', ';;'):
            statement.append(token)
            continue
        first = statement[:statement.index('|')] if '|' in statement else statement
        statement = []
        while first and (re.match(r'^\w+=', first[0]) or os.path.basename(first[0]) in SEARCH_WRAPPERS
                         or first[0].startswith('-') or first[0].isdigit()):
            first = first[1:]
        if not first:
            continue
        program, args = os.path.basename(first[0]), first[1:]
        for index, token in enumerate(args):  # Redirections and what they point at are not places searched.
            if token.startswith(('>', '<')):
                args = args[:index - 1 if index and args[index - 1].isdigit() else index]
                break
        if program == 'cd' and args:
            cwd = os.path.join(cwd, os.path.expanduser(args[0]))
            continue
        if program in ('bash', 'sh', 'zsh') and depth < 2:
            script = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ('-c', '-lc')), '')
            found += shell_searches(script, cwd, project, depth + 1)
            continue
        if program == 'git':
            words = [a for i, a in enumerate(args) if not a.startswith('-') and (not i or args[i - 1] not in ('-C', '-c'))]
            if not words or words[0] not in ('grep', 'ls-files'):
                continue
            program, args = 'grep' if words[0] == 'grep' else 'tree', args[args.index(words[0]) + 1:]
        elif program == 'ls' and any(re.match(r'^-\w*R', a) for a in args):
            program = 'tree'
        if program not in SEARCHERS:
            continue
        positional = [a for a in args if not a.startswith('-')]
        pattern = ''
        if program not in ('find', 'tree') and positional and not any(a in ('-e', '-f', '--files') for a in args):
            pattern, positional = positional[0], positional[1:]
        elif program == 'find':
            pattern = ' '.join(args[i + 1] for i, a in enumerate(args[:-1]) if a in ('-name', '-iname', '-path', '-regex'))
            positional = args[:next((i for i, a in enumerate(args) if a.startswith(('-', '!'))), len(args))]
        places = [os.path.join(cwd, os.path.expanduser(a)) for a in positional]
        places = [p for p in places if os.path.exists(p) or '*' in p or os.sep in p[len(cwd):].lstrip(os.sep)]
        if any(is_code_place(p, project) for p in places or [cwd]):
            found.append(pattern)
    return found


def code_searches(provider, tool, tool_input, command, cwd, project):
    """The patterns of the code searches this tool call makes; empty when it searches no code."""
    if command:
        return shell_searches(command, cwd, project)
    if tool not in ('Grep', 'Glob') or not isinstance(tool_input, dict) or (provider == 'nocturne' and tool == 'Glob'):
        return []  # Nocturne Agent's Glob is its directory listing.
    place = os.path.join(cwd, tool_input.get('path') if isinstance(tool_input.get('path'), str) else '.')
    return [str(tool_input.get('pattern') or '')] if is_code_place(place, project) else []


def notes_file(session):
    root = cli_dir()
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session or ''):
        return None
    return root / 'notes-first' / f'{session}.json'


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def notes_prompt(session, prompt, info):
    """What this prompt's code searches are checked against: the notes it matched and its words (never its text)."""
    path = notes_file(session)
    if not path:
        return
    state = {'allow': asks_code_search(prompt), 'checks_ok': asks_checks(prompt), 'terms': sorted(prompt_terms(prompt))[:60], 'fed': {},
             'notes': [f'{MEMORY}/{name}' for name in info.get('relevant', ())] + [f'{REPORTS}/{name}' for name in info.get('reports', ())]}
    try:
        write_private(path, state)
        for old in [*path.parent.glob('*.json'), *path.parent.glob('*.lock')]:  # Sessions idle for 14 days.
            if time.time() - old.stat().st_mtime > 14 * 86400 and old.stem != path.stem:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def notes_first(session, project, patterns, flag='allow', pick=None,
                heading='Saved notes for this search. The user did not ask you to search the code: use these first.'):
    """(names, text) of the saved notes to give before these code searches (or, with flag='checks_ok' and `pick`, before a
    check or test run), or None to let them run."""
    path = notes_file(session)
    if not path or not path.is_file():
        return None
    try:
        with open(path.with_suffix('.lock'), 'a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # Parallel tool calls run their hooks at once.
            state = json.loads(path.read_text())
            if state.get(flag):
                return None
            docs = memory_index(project)
            words = ' '.join(patterns)
            terms = set(state.get('terms') or ()) | prompt_terms(words)
            scores = score_documents(docs, terms, words)
            matched = [rel for rel in state.get('notes') or () if rel in docs]
            matched += [rel for rel in sorted(scores, key=lambda rel: -scores[rel]) if rel not in matched]
            matched += [rel for rel in (pick(docs, terms) if pick else ()) if rel not in matched]
            fed, now = state.get('fed') or {}, time.time()
            new = [rel for rel in matched if rel not in fed or now - fed[rel] < NOTES_PARALLEL]
            if not new:
                return None
            state['fed'] = dict({rel: now for rel in new}, **fed)
            write_private(path, state)
    except (OSError, ValueError, AttributeError, TypeError):
        return None  # A damaged record never blocks a search.
    parts, budget = [heading], NOTES_BUDGET
    for rel in new:
        doc = docs[rel]
        if doc['kind'] == 'report':
            parts.append(f'Flow report: {rel} — {doc["title"]} (open it for the traced code paths).')
        elif budget >= 400:
            text = section_text(project, doc, terms, min(3000, budget))
            budget -= len(text)
            parts.append(f'=== {rel} ===\n{text}')
        else:
            parts.append(f'Also read: {rel}')
    return [Path(rel).name for rel in new], '\n\n'.join(parts)


def tool_names(tool, command, edits):
    """Names a rule's matcher can use for a call: the CLI's own, plus Bash / Edit for Codex's shell and patch tools."""
    names = {tool.lower()} if tool else set()
    if command:
        names.add('bash')
    if edits:
        names.update(('edit', 'write'))
    return names


def matches_tool(matcher, names):
    matcher = (matcher or '').strip()
    return matcher in ('', '*') or any(m.strip().lower() in names for m in matcher.split('|'))


def glob_match(pattern, path):
    path = path.replace(os.sep, '/')
    return any(fnmatch.fnmatch(candidate, p) for p in {pattern, pattern.replace('**/', '')} for candidate in (path, os.path.basename(path)))


# Built-in command guards (from Atelier's): each returns (operation, reason) or None.

READ_PREFIX = re.compile(r'^\s*(rg|grep|egrep|cat|head|tail|less|more|git|ls|echo|which|type|code)\b', re.I)
GIT_FLOW = (('commit', re.compile(r'\bgit\b[^\n&|;]*\bcommit\b', re.I)), ('push', re.compile(r'\bgit\b[^\n&|;]*\bpush\b', re.I)),
            ('pull request', re.compile(r'\bgh\b[^\n&|;]*\bpr\b[^\n&|;]*\bcreate\b', re.I)))
DB_RULES = (
    ('database client', re.compile(r'\b(psql|mysql|mariadb|mongosh|mongo|sqlite3|redis-cli|clickhouse-client|cqlsh|surreal)\b', re.I), False),
    ('migration', re.compile(r'\b(prisma\s+(migrate|db\s+(push|execute|seed))|drizzle-kit\s+(push|migrate|drop)|knex\s+(migrate|seed)|'
                             r'sequelize\s+db:|typeorm\s+(migration|schema):|alembic\s+(upgrade|downgrade)|rails\s+db:|artisan\s+(migrate|db:)|'
                             r'flyway\s+(migrate|clean)|liquibase\s+(update|rollback)|goose\s+(up|down)|atlas\s+schema|manage\.py\s+(migrate|flush|dbshell))', re.I), False),
    ('migration', re.compile(r'\b(npm|pnpm|yarn|bun)\s+(run\s+)?(db|database|migrate|migration|seed|prisma)[\w:-]*\b', re.I), False),
    ('hosted database', re.compile(r'\b(supabase\s+db|wrangler\s+d1|turso\s+db|pscale\s+|fly\s+postgres|heroku\s+pg)', re.I), False),
    ('dump or restore', re.compile(r'\b(pg_dump|pg_dumpall|pg_restore|mysqldump|mongodump|mongorestore)\b', re.I), False),
    ('SQL statement', re.compile(r'\b(drop\s+(table|database|schema|index|view)|truncate\s+(table\s+)?\w|delete\s+from\s+\w|alter\s+table\s+\w|'
                                 r'update\s+\w+\s+set\s|insert\s+into\s+\w|create\s+(table|database|schema))\b', re.I), True),
)
PACKAGE_MANAGERS = ('npm', 'pnpm', 'yarn', 'bun')
# Subcommands that change dependencies, publish, or fetch and run code from the registry (dlx). Anything else (run, test,
# build, exec, `yarn <script>`, npx, which mostly runs the project's own binaries such as `npx tsc`) needs no approval.
PACKAGE_CHANGES = {'install', 'i', 'in', 'ins', 'inst', 'add', 'remove', 'rm', 'r', 'uninstall', 'un', 'unlink', 'update', 'up',
                   'upgrade', 'upgrade-interactive', 'ci', 'clean-install', 'install-test', 'it', 'link', 'ln', 'publish',
                   'unpublish', 'dlx', 'create', 'init', 'innit', 'dedupe', 'prune', 'patch', 'global'}
REFUSAL_MEMORY = 120  # Seconds a refused command is refused again without asking, so a retry loop doesn't flood the user.
DEV_RUNNERS = ((r'\bnext\s+(dev|start)\b', 3000), (r'(?:^|\s)(?:npx\s+|pnpm\s+exec\s+|bunx\s+)?vite(?![\w.-])(?!\s+build)', 5173),
               (r'\bnuxt\s+(dev|start|preview)\b', 3000), (r'\bng\s+serve\b', 4200), (r'\breact-scripts\s+start\b', 3000),
               (r'\bastro\s+(dev|preview)\b', 4321), (r'\bgatsby\s+(develop|serve)\b', 8000), (r'\bnest\s+start\b', 3000),
               (r'\b(storybook\s+dev|start-storybook)\b', 6006), (r'\b(webpack\s+serve|webpack-dev-server)\b', 8080),
               (r'\bexpo\s+start\b', 8081), (r'\bmanage\.py\s+runserver\b', 8000), (r'\bflask\s+run\b', 5000),
               (r'\b(uvicorn|fastapi\s+dev)\b', 8000), (r'\brails\s+(s|server)\b', 3000), (r'\bhugo\s+server\b', 1313),
               (r'\b(npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|preview)\b(?![:\w-])', None))


# Changing the checked-out branch, or adding and removing checkouts: the user keeps one branch active, in the folder they
# chose, and switches it themselves. An agent once made worktrees beside the official folders, then moved work between them.
BRANCH_CHANGE = re.compile(r'\bgit\b(?:\s+-[cC]\s+\S+|\s+--?[\w-]+(?:=\S+)?)*\s+(switch|checkout|worktree\s+(?:add|remove|move|prune))\b'
                           r'|\bgh\s+pr\s+checkout\b', re.I)


def branch_change(command, cwd):
    """The branch or worktree change a shell command makes ('git switch', 'git worktree add', 'gh pr checkout'...), else
    None. git checkout only counts for a branch: restoring files (`--`, or paths that exist) is not a switch."""
    for segment in re.split(r'&&|\|\||[;|\n]', command):
        match = BRANCH_CHANGE.search(segment)
        if not match:
            continue
        verb = ' '.join(match[1].lower().split()) if match[1] else None
        if verb != 'checkout':
            return f'git {verb}' if verb else 'gh pr checkout'
        try:
            words = shlex.split(segment[match.end():])
        except ValueError:
            words = segment[match.end():].split()
        args = [w for w in words if not w.startswith('-')]
        if '--' in words or not words or (args and all(os.path.exists(os.path.join(cwd, a)) for a in args)
                                          and not {'-b', '-B', '--orphan'} & set(words)):
            continue
        return 'git checkout'
    return None


def git_flow_intent(command):
    hits = [(m.start(), name) for name, pattern in GIT_FLOW for m in [pattern.search(command)] if m]
    return min(hits)[1] if hits else None


def db_intent(command):
    searching = bool(READ_PREFIX.match(command))
    for operation, pattern, sql_only in DB_RULES:
        if (not sql_only or not searching) and pattern.search(command):
            return operation
    return None


def package_intent(command):
    for segment in (s.strip() for s in re.split(r'&&|\|\||;|\n', command)):
        if not segment or READ_PREFIX.match(segment):
            continue
        tokens = segment.split()
        manager = tokens.pop(0).lower()
        if manager not in PACKAGE_MANAGERS:
            continue
        while tokens and re.match(r'^(--?[\w-]+)(=\S*)?$', tokens[0]):
            flag = tokens.pop(0)
            if flag in ('--filter', '-F', '-C', '--dir', '--prefix', '-w', '--workspace') and tokens:
                tokens.pop(0)
        if not tokens:
            if manager in ('yarn', 'pnpm', 'bun'):
                return f'{manager} install'  # A bare `yarn` installs the dependencies.
            continue
        if tokens[0].lower() in PACKAGE_CHANGES:
            return f'{manager} {tokens[0].lower()}'
    return None


def dev_server_ports(command):
    """Ports a dev-server start would bind, or None when the command does not start one."""
    if READ_PREFIX.match(command):
        return None
    explicit = [int(p) for p in re.findall(r'(?:--port[= ]|-p\s+|\bPORT=)(\d{2,5})\b', command)]
    for pattern, port in DEV_RUNNERS:
        if re.search(pattern, command, re.I):
            return explicit or ([port] if port else [3000, 5173, 8080])
    return None


def listening(port):
    for host in ('127.0.0.1', '::1'):
        try:
            with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def current_branch(cwd):
    try:
        result = subprocess.run(['git', '-C', cwd, 'symbolic-ref', '--short', '-q', 'HEAD'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def protected_match(branch, patterns):
    name = branch.strip().lower()
    for pattern in patterns:
        rule = pattern.strip().lower()
        if rule and (rule == name or ('*' in rule and fnmatch.fnmatch(name, rule))):
            return pattern
    return None


def guard_decisions(config, cwd, command, edits):
    """Built-in guards, in order. Each result: (hook id, 'ask' | 'deny', reason)."""
    found = []
    flow = git_flow_intent(command) if command else None
    if command and hook_on(config, 'git-flow') and flow:
        found.append(('git-flow', 'ask', f'The {flow} step needs the user\'s confirmation. Attempted: {command.strip()[:300]}. '
                                         'If it is refused, do not retry it: say the changes are ready and let the user run it.'))
    change = branch_change(command, cwd) if command and hook_on(config, 'git-branch') else None
    if change:
        found.append(('git-branch', 'ask', f'{change} changes the checked-out branch or folders, which needs the user\'s permission: they '
                                           f'keep one branch active in the folder they chose. Attempted: {command.strip()[:200]}. If it is '
                                           'refused, do not retry or work around it (no other worktree, clone or checkout): stay on the '
                                           'current branch and tell the user what you need.'))
    patterns = [p for p in config.get('protected_branches') or [] if isinstance(p, str) and p.strip()]
    if hook_on(config, 'protected-branch') and patterns and (edits or flow in ('commit', 'push')):
        branch = current_branch(cwd)
        matched = branch and protected_match(branch, patterns)
        if matched:
            act = 'change files on it' if edits else f'{flow} to it'
            found.append(('protected-branch', 'deny', f'"{branch}" is a protected branch, so this session may not {act} (rule "{matched}"). '
                                                      'Do not switch branches yourself and do not retry. Say what you would change and in '
                                                      'which file, and ask the user to create a working branch or remove the protection in '
                                                      'Nocturne\'s Skills & Hooks screen.'))
    operation = db_intent(command) if command and hook_on(config, 'database') else None
    if operation:
        found.append(('database', 'ask', f'Database operation ({operation}) needs the user\'s approval: {command.strip()[:300]}'))
    operation = package_intent(command) if command and hook_on(config, 'packages') and not operation else None
    if operation:
        found.append(('packages', 'ask', f'Package command ({operation}) needs the user\'s approval: {command.strip()[:300]}'))
    ports = dev_server_ports(command) if command and hook_on(config, 'dev-server') else None
    busy = [p for p in ports or [] if listening(p)]
    if busy:
        found.append(('dev-server', 'deny', f'Something is already listening on http://localhost:{busy[0]}, so this dev server would '
                                            'clash with it. Use the server that is running. If it has to restart, ask the user to stop it.'))
    return found


def run_command(argument, cwd, extra):
    try:
        result = subprocess.run(argument, shell=True, cwd=cwd, capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, **{k: v or '' for k, v in extra.items()}))
    except subprocess.TimeoutExpired:
        return 124, 'Timed out after 15 seconds.'
    except OSError as error:
        return 127, str(error)
    output = (result.stdout + result.stderr).strip()
    return result.returncode, output[-1000:]


def rule_results(config, event, cwd, names=(), paths=(), prompt='', extra=None):
    """The user's own rules for one event, in order: ('block' | 'note', rule, text). An allow rule ends the list."""
    results = []
    for rule in config.get('rules') or []:
        if not isinstance(rule, dict) or not rule.get('enabled', True) or rule.get('event') != event:
            continue
        matcher = (rule.get('matcher') or '').strip()
        if event in ('pre-tool', 'post-tool'):
            if not matches_tool(matcher, names):
                continue
            if rule.get('path') and not any(glob_match(rule['path'], p) for p in paths):
                continue
        elif event == 'prompt' and matcher not in ('', '*') and matcher.lower() not in prompt.lower():
            continue
        name = rule.get('name') or 'Unnamed hook'
        action, argument = rule.get('action'), (rule.get('argument') or '').strip()
        if action == 'allow':
            break
        if action == 'block':
            results.append(('block', rule, argument or f'Blocked by the hook "{name}".'))
            break
        if action == 'annotate' and argument:
            results.append(('note', rule, argument))
        if action == 'command' and argument:
            status, output = run_command(argument, cwd, extra or {})
            if status:
                results.append(('block', rule, f'The hook "{name}" failed (exit {status}): {output}'))
                break
            if output:
                results.append(('note', rule, f'{name}: {output}'))
    return results


# Approvals for Codex and Gemini, which have no "ask" of their own in a hook: Nocturne asks instead.

def ask_nocturne(cwd, provider, session, title, reason, command):
    """True when the user allowed it in Nocturne, False when refused, None when nobody answered."""
    root = cli_dir()
    if not root:
        return None
    folder = root / 'approvals'
    try:
        alive = time.time() - (root / 'alive').stat().st_mtime < 10
    except OSError:
        alive = False
    if not alive:
        return None
    refused_file = folder / 'refused.json'
    key = f'{session}:{command.strip()}'
    try:
        refused = json.loads(refused_file.read_text())
    except (OSError, ValueError):
        refused = {}
    now = time.time()
    # Only a recent refusal stands: a single "no" must never block the same command for the rest of the session.
    refused = {k: at for k, at in refused.items() if now - at < REFUSAL_MEMORY} if isinstance(refused, dict) else {}
    if key in refused:
        return False
    request_id = uuid.uuid4().hex
    request, answer = folder / f'{request_id}.json', folder / f'{request_id}.answer'
    try:
        folder.mkdir(parents=True, exist_ok=True)
        request.write_text(json.dumps({'id': request_id, 'cli': provider, 'project': cwd, 'term': os.environ.get('NOCTURNE_TERM_ID'),
                                       'title': title, 'reason': reason, 'command': command, 'at': time.time(),
                                       'expires': time.time() + APPROVAL_WAIT}))
    except OSError:
        return None
    verdict = None
    deadline = time.time() + APPROVAL_WAIT
    while time.time() < deadline:
        if answer.exists():
            verdict = answer.read_text().strip() == 'yes'
            break
        time.sleep(0.25)
    for path in (request, answer):
        try:
            path.unlink()
        except OSError:
            pass
    if verdict is False:
        try:
            refused_file.write_text(json.dumps(dict(refused, **{key: time.time()})))
        except OSError:
            pass
    return verdict


# Impact check: what an edit can break. Python is read with ast and tokenize; JS and TS with a small lexer.

JS_EXTS = ('.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs')
CODE_PATHSPECS = ['*.py', *(f'*{ext}' for ext in JS_EXTS)]
# Tree-sitter, through Node, parses these; without Node the impact check falls back to Python's ast and a JS/TS scanner.
TREESITTER = HERE.parent / 'treesitter'
TS_LANGS = {'.py': 'python', '.pyi': 'python', '.js': 'javascript', '.jsx': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
            '.ts': 'typescript', '.mts': 'typescript', '.cts': 'typescript', '.tsx': 'tsx', '.go': 'go', '.rs': 'rust', '.java': 'java'}
TS_ONLY = ('.go', '.rs', '.java')
TS_FAILED = False
TEST_FILE = re.compile(r'(^|/)(__tests__|tests?)/|\.(test|spec)\.[cm]?[jt]sx?$|(^|/)test_[^/]*\.py$|_test\.py$')
SKIP_DIRS = {'.git', 'node_modules', 'dist', 'build', '.next', '.venv', 'venv', '__pycache__', '.nocturne', 'target', 'coverage'}
MAX_FILES, MAX_SITES = 50, 60
JS_KEYWORDS = {'if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'with', 'else', 'do', 'try', 'new', 'typeof', 'await', 'constructor'}


def source_path(name):
    """Ignore generated and dependency trees even when git tracks them."""
    return all(part not in SKIP_DIRS and not part.startswith('.') for part in name.replace('\\', '/').split('/')[:-1])


def node_binary():
    return os.environ.get('NOCTURNE_NODE') or shutil.which('node')


def ts_ready():
    return not TS_FAILED and (TREESITTER / 'impact.cjs').is_file() and bool(node_binary())


def ts_run(jobs):
    """Run tree-sitter on files: [{'path', 'lang', 'names', 'skip'}] -> one result each, or None when it cannot run."""
    global TS_FAILED
    if not jobs:
        return []
    if not ts_ready():
        return None
    try:
        result = subprocess.run([node_binary(), str(TREESITTER / 'impact.cjs')], input=json.dumps({'jobs': jobs}),
                                capture_output=True, text=True, timeout=25)
        results = json.loads(result.stdout)['results'] if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        results = None
    if results is None or len(results) != len(jobs):
        TS_FAILED = True  # Fall back to the built-in parsers for the rest of this run.
        return None
    return results


def family(path):
    """Code can only use a name from its own language family: JS and TS together, the others each on their own."""
    lang = TS_LANGS.get(os.path.splitext(path)[1].lower())
    return 'js' if lang in ('javascript', 'typescript', 'tsx') else lang


def language(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in ('.py', '.pyi'):
        return 'python'
    if ext in JS_EXTS:
        return 'js'
    return TS_LANGS[ext] if ext in TS_ONLY and ts_ready() else None


def js_mask(source):
    """The source with comments and string contents blanked, newlines and offsets kept."""
    out, i, n = list(source), 0, len(source)

    def blank(start, end):
        for k in range(start, min(end, n)):
            if out[k] != '\n':
                out[k] = ' '
    while i < n:
        c = source[i]
        if c == '/' and source.startswith('//', i):
            j = source.find('\n', i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
        elif c == '/' and source.startswith('/*', i):
            j = source.find('*/', i + 2)
            j = n if j == -1 else j + 2
            blank(i, j)
            i = j
        elif c in '\'"`':
            j = i + 1
            while j < n and source[j] != c:
                if source[j] == '\\':
                    j += 1
                elif c != '`' and source[j] == '\n':
                    break
                j += 1
            blank(i + 1, j)
            i = j + 1
        else:
            i += 1
    return ''.join(out)


def statement_end(masked, start):
    """The last row of the declaration that begins at offset start: its braces, or its statement."""
    depth, opened, row = 0, False, masked.count('\n', 0, start)
    line_start = start
    for k in range(start, len(masked)):
        c = masked[k]
        if c in '([{':
            depth += 1
            opened = opened or c == '{'
        elif c in ')]}':
            depth -= 1
            if depth <= 0 and opened and c == '}':
                return row
        elif c == ';' and depth == 0:
            return row
        elif c == '\n':
            text = masked[line_start:k].rstrip()
            if depth == 0 and text and text[-1] not in '=,(+-*/?:&|{[<>.' and not opened:
                return row
            row += 1
            line_start = k + 1
    return row


JS_DECLARATIONS = (
    (re.compile(r'^\s*(export\s+)?(default\s+)?(async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)'), 'function'),
    (re.compile(r'^\s*(export\s+)?(default\s+)?(abstract\s+)?class\s+([A-Za-z_$][\w$]*)'), 'class'),
    (re.compile(r'^\s*(export\s+)?(declare\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)\s*(:[^=]+)?='), 'variable'),
    (re.compile(r'^\s*(export\s+)?(declare\s+)?(interface|type|enum)\s+([A-Za-z_$][\w$]*)'), 'type'),
)
JS_METHOD = re.compile(r'^\s*((?:public|private|protected|static|async|readonly|override|get|set)\s+)*\*?\s*([A-Za-z_$][\w$]*)\s*(<[^>]*>)?\s*\([^;]*$')


def js_symbols(source):
    masked = js_mask(source)
    lines = masked.split('\n')
    offsets, total = [], 0
    for line in lines:
        offsets.append(total)
        total += len(line) + 1
    symbols, classes = [], []
    depth = 0
    for row, line in enumerate(lines):
        found = None
        top_level, depth = depth <= 0, depth + line.count('{') - line.count('}')
        for pattern, kind in JS_DECLARATIONS:
            match = pattern.match(line)
            if match and kind == 'variable' and not top_level:
                break  # A `const` inside a function or class is a local, as in tree-sitter.
            if match:
                name = match[4]
                if kind == 'variable' and re.search(r'=>|\bfunction\b', line):
                    kind = 'function'
                found = (name, kind, bool(match[1]))
                break
        if not found and classes and any(c['start'] < row <= c['end'] for c in classes):
            match = JS_METHOD.match(line)
            if match and match[2] not in JS_KEYWORDS and '{' in ''.join(lines[row:row + 4]):
                found = (match[2], 'method', False)
        if not found:
            continue
        name, kind, exported = found
        end = statement_end(masked, offsets[row])
        symbol = {'name': name, 'kind': kind, 'exported': exported, 'start': row, 'end': max(end, row), 'parent': None}
        if kind == 'method':
            symbol['parent'] = next((c['name'] for c in classes if c['start'] < row <= c['end']), None)
        symbols.append(symbol)
        if kind == 'class':
            classes.append(symbol)
    exported_names = set()
    for match in re.finditer(r'export\s*\{([^}]*)\}', masked):
        exported_names.update(re.findall(r'([A-Za-z_$][\w$]*)(?:\s+as\s+[\w$]+)?', match[1]))
    exported_names.update(re.findall(r'(?:module\.)?exports\.([A-Za-z_$][\w$]*)', masked))
    if re.search(r'module\.exports\s*=', masked):
        for match in re.finditer(r'module\.exports\s*=\s*\{([^}]*)\}', masked):
            exported_names.update(re.findall(r'([A-Za-z_$][\w$]*)', match[1]))
    for symbol in symbols:
        symbol['exported'] = symbol['exported'] or (symbol['name'] in exported_names and not symbol['parent'])
        if symbol['kind'] == 'method' and len(symbol['name']) >= 6:
            symbol['exported'] = True  # A distinctive method name is worth looking for in other files.
    return symbols, masked


def py_symbols(source):
    tree = ast.parse(source)
    symbols = []

    def visit(node, parent):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                method = parent is not None and parent['kind'] == 'class'
                kind = 'class' if isinstance(child, ast.ClassDef) else 'method' if method else 'function'
                start = min([child.lineno] + [d.lineno for d in child.decorator_list]) - 1
                private = child.name.startswith('_')
                symbol = {'name': child.name, 'kind': kind, 'start': start, 'end': (child.end_lineno or child.lineno) - 1,
                          'parent': parent['name'] if parent else None,
                          'exported': not private and (parent is None or (method and len(child.name) >= 6))}
                symbols.append(symbol)
                visit(child, symbol)
            else:
                visit(child, parent)
    visit(tree, None)
    # Module-level names (constants, tables, CSS): an edit to one changes every place that reads it. A name assigned more
    # than once at the top is a script's working variable (check.py's `out`, `context`), not a constant.
    found = []
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for target in targets:
            for name in ([target] if isinstance(target, ast.Name) else target.elts if isinstance(target, (ast.Tuple, ast.List)) else []):
                if isinstance(name, ast.Name):
                    found.append({'name': name.id, 'kind': 'variable', 'start': node.lineno - 1, 'end': (node.end_lineno or node.lineno) - 1,
                                  'parent': None, 'exported': not name.id.startswith('_')})
    counts = {}
    for symbol in found:
        counts[symbol['name']] = counts.get(symbol['name'], 0) + 1
    return sorted(symbols + [s for s in found if counts[s['name']] == 1], key=lambda s: s['start'])


def parse_file(path, ts=None):
    """{'path', 'source', 'lines', 'symbols', 'lang', 'masked', 'ts'} for a code file, or None. With tree-sitter the
    symbols come from its parse; `ts` is an already-run tree-sitter result for this file."""
    lang = language(path)
    if not lang:
        return None
    try:
        if os.path.getsize(path) > 2 << 20:
            return None
        source = Path(path).read_text(errors='replace').replace('\r\n', '\n')
    except OSError:
        return None
    tslang = TS_LANGS.get(os.path.splitext(path)[1].lower())
    if ts is None and tslang and ts_ready():
        ts = (ts_run([{'path': path, 'lang': tslang, 'names': None}]) or [None])[0]
    if ts and 'error' not in ts:
        return {'path': path, 'source': source, 'lines': source.split('\n'), 'symbols': ts['symbols'], 'lang': lang, 'masked': None,
                'ts': tslang, 'uses': ts.get('uses')}
    if lang not in ('python', 'js'):
        return None
    try:
        if lang == 'python':
            return {'path': path, 'source': source, 'lines': source.split('\n'), 'symbols': py_symbols(source), 'lang': lang, 'masked': None}
        symbols, masked = js_symbols(source)
        return {'path': path, 'source': source, 'lines': source.split('\n'), 'symbols': symbols, 'lang': lang, 'masked': masked}
    except (SyntaxError, ValueError, RecursionError):
        return {'path': path, 'source': source, 'lines': source.split('\n'), 'symbols': [], 'lang': lang, 'masked': None}


def enclosing(symbols, row):
    inside = [s for s in symbols if s['start'] <= row <= s['end']]
    return min(inside, key=lambda s: s['end'] - s['start'])['name'] if inside else None


def py_uses(parsed, names, skip):
    """Uses of names in Python code, from its tokens: a name in a comment or a string is not a use."""
    found = []
    try:
        tokens = [t for t in tokenize.generate_tokens(io.StringIO(parsed['source']).readline)
                  if t.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return found
    for i, token in enumerate(tokens):
        if token.type != tokenize.NAME or token.string not in names:
            continue
        row = token.start[0] - 1
        if any(start <= row <= end for start, end in skip) or (i and tokens[i - 1].string in ('def', 'class')):
            continue
        text = parsed['lines'][row].strip()
        kind = ('import' if re.match(r'(from|import)\s', text) else
                'call' if i + 1 < len(tokens) and tokens[i + 1].string == '(' else 'reference')
        found.append((row, kind))
    return found


def js_uses(parsed, names, skip):
    found = []
    masked = parsed['masked'] if parsed['masked'] is not None else js_mask(parsed['source'])
    pattern = re.compile(r'(?<![\w$])(' + '|'.join(re.escape(n) for n in names) + r')(?![\w$])')
    for row, line in enumerate(masked.split('\n')):
        if any(start <= row <= end for start, end in skip):
            continue
        for match in pattern.finditer(line):
            rest = line[match.end():].lstrip()
            kind = ('import' if re.match(r'\s*(import\b|export\s*\{.*\}\s*from\b)', line) or 'require(' in line else
                    'call' if rest.startswith(('(', '`')) or re.match(r'<[^<>]*>\s*\(', rest) else 'reference')
            found.append((row, kind))
    return found


FILE_SITES = 400


def uses_in(rel, parsed, names, skip, raw=None):
    sites, seen = [], set()
    if raw is None:
        raw = py_uses(parsed, set(names), skip) if parsed['lang'] == 'python' else js_uses(parsed, names, skip)
    for row, kind in raw:
        if (row, kind) in seen:
            continue
        if len(seen) >= FILE_SITES:  # Each site looks up its function among every symbol; more would not be read anyway.
            break
        seen.add((row, kind))
        sites.append({'file': rel, 'line': row + 1, 'kind': kind, 'inside': None if kind == 'import' else enclosing(parsed['symbols'], row),
                      'text': parsed['lines'][row].strip()[:160]})
    return sites


def repo_root(directory):
    try:
        result = subprocess.run(['git', '-C', directory, 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def files_mentioning(root, names, is_git):
    if not names:
        return []
    if is_git:
        argv = ['git', '-C', root, 'grep', '-l', '-I', '-w', '--untracked']
        for name in names:
            argv += ['-e', name]
        try:
            specs = CODE_PATHSPECS + ([f'*{ext}' for ext in TS_ONLY] if ts_ready() else [])
            result = subprocess.run(argv + ['--', *specs], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return []
        return [line for line in result.stdout.splitlines() if line and language(line) and source_path(line)]
    pattern = re.compile(r'\b(' + '|'.join(re.escape(n) for n in names) + r')\b')
    found, seen = [], 0
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
        for name in files:
            if not language(name):
                continue
            seen += 1
            if seen > 4000:
                return found
            path = os.path.join(directory, name)
            try:
                if os.path.getsize(path) < 2 << 20 and pattern.search(Path(path).read_text(errors='replace')):
                    found.append(os.path.relpath(path, root))
            except OSError:
                pass
    return found


def rows_of(content, text, every=False):
    """The (first, last) rows the text spans in content: its first occurrence, or every one (replace_all)."""
    needle = text.replace('\r\n', '\n')
    found, index = [], content.find(needle) if needle.strip() else -1
    while index != -1:
        start = content.count('\n', 0, index)
        found.append((start, start + needle.count('\n')))
        index = content.find(needle, index + len(needle)) if every else -1
    return found


# Which other files can reach a symbol: those that import it from the edited module (or from a module that re-exports it).
# A file that only shares the name (another module's `load`, a local variable) is listed apart, not as a use.

PY_FROM = re.compile(r'^[ \t]*from[ \t]+([.\w]+)[ \t]+import[ \t]+(\([^)]*\)|[^\n#;]*)', re.M)
PY_IMPORT = re.compile(r'^[ \t]*import[ \t]+([^\n#;]+)', re.M)
# The clause stops at `=` and `(`, which an import or re-export never holds, and is bounded: otherwise every `export const`
# line of a file without `;` or quotes scanned to its end looking for `from` (minutes for a few thousand lines).
JS_FROM = re.compile(r'(?:^|[\n;])[ \t]*(import|export)\b([^;\'"`=(]{0,4000}?)\bfrom[ \t]*([\'"])([^\'"\n]+)\3')
JS_DYNAMIC = re.compile(r'\bimport\(\s*([\'"])([^\'"\n]+)\1\s*\)')
JS_REQUIRE = re.compile(r'\b(?:const|let|var)\s+(\{[^}]*\}|[\w$]+)\s*=\s*require\(\s*([\'"])([^\'"\n]+)\2\s*\)')


def module_paths(rel):
    """The import paths (without extension) a file answers to: the module, and its folder for __init__ / index."""
    base = os.path.splitext(rel.replace(os.sep, '/'))[0]
    return {base} | ({os.path.dirname(base)} if os.path.basename(base) in ('__init__', 'index') and '/' in base else set())


def import_entries(rel, text, lang):
    """[{'target', 'names': {imported: local}, 'star', 'alias', 'export', 'absolute'}] for the imports in a file."""
    here = os.path.dirname(rel.replace(os.sep, '/'))
    entries = []
    if lang == 'python':
        def target(module):
            dots = len(module) - len(module.lstrip('.'))
            rest = module.lstrip('.').replace('.', '/')
            if not dots:
                return rest, True
            base = here
            for _ in range(dots - 1):
                base = os.path.dirname(base)
            joined = os.path.normpath(os.path.join(base, rest)).replace(os.sep, '/') if rest or base else ''
            return ('' if joined == '.' else joined), False
        for module, items in PY_FROM.findall(text):
            path, absolute = target(module)
            names = {}
            for item in items.strip('()').replace('\n', ' ').split(','):
                parts = item.split()
                if parts:
                    names[parts[0]] = parts[2] if len(parts) == 3 and parts[1] == 'as' else parts[0]
            entries.append({'target': path, 'names': names, 'star': '*' in names, 'alias': None, 'export': True, 'absolute': absolute})
            for name, local in names.items():  # `from shop import pricing`: a submodule under a local name.
                if name != '*':
                    entries.append({'target': f'{path}/{name}' if path else name, 'names': {}, 'star': False, 'alias': local,
                                    'export': False, 'absolute': absolute})
        for items in PY_IMPORT.findall(text):
            for item in items.split(','):
                parts = item.split()
                if parts:
                    local = parts[2] if len(parts) == 3 and parts[1] == 'as' else parts[0]
                    entries.append({'target': parts[0].replace('.', '/'), 'names': {}, 'star': False, 'alias': local, 'export': False, 'absolute': True})
        return entries

    def target(source):
        source = re.sub(r'\.(?:[cm]?[jt]sx?)$', '', source)
        if source.startswith('.'):
            return os.path.normpath(os.path.join(here, source)).replace(os.sep, '/'), False
        return re.sub(r'^[@~#]/', '', source), True
    for keyword, clause, _, source in JS_FROM.findall(text):
        path, absolute = target(source)
        names, alias = {}, None
        star = re.search(r'\*\s*as\s+([\w$]+)', clause)
        if star:
            alias = star[1]
        braces = re.search(r'\{([^}]*)\}', clause)
        for item in (braces[1].split(',') if braces else []):
            parts = re.sub(r'^\s*type\s+', '', item).split()
            if parts:
                names[parts[0]] = parts[2] if len(parts) == 3 and parts[1] == 'as' else parts[0]
        default = re.match(r'\s*(?:type\s+)?([\w$]+)\s*(?:,|$)', clause)
        if default and keyword == 'import':
            names.setdefault(default[1], default[1])
        entries.append({'target': path, 'names': names, 'star': clause.strip() == '*', 'alias': alias, 'export': keyword == 'export',
                        'absolute': absolute})
    for _, source in JS_DYNAMIC.findall(text):
        path, absolute = target(source)
        entries.append({'target': path, 'names': {}, 'star': False, 'alias': None, 'export': False, 'absolute': absolute, 'dynamic': True})
    for clause, _, source in JS_REQUIRE.findall(text):
        path, absolute = target(source)
        names = {}
        if clause.startswith('{'):
            for item in clause.strip('{}').split(','):
                parts = [p.strip() for p in item.split(':')]
                if parts[0]:
                    names[parts[0]] = parts[-1]
        entries.append({'target': path, 'names': names, 'star': False, 'alias': None if names else clause, 'export': False, 'absolute': absolute})
    return entries


def from_module(entry, providers):
    path = entry['target']
    if not path:
        return False
    if not entry['absolute']:
        return path in providers
    # An absolute import names the module from some source root (`shop.pricing`, `@/utils/money`): match the path's end.
    return any(p == path or p.endswith('/' + path) for p in providers)


def bindings(rel, text, lang, providers, names, target=None):
    """How a file reaches names from the edited module: names it can use bare, qualifiers it writes before them
    (`alias.name`, `module::name`), whether it imports from the module at all, and the names it passes on (re-exports)."""
    if lang == 'go':
        return go_bindings(rel, text, names, target)
    if lang == 'rust':
        return rust_bindings(rel, text, names, target)
    if lang == 'java':
        return java_bindings(rel, text, names, target)
    every = import_entries(rel, text, lang)
    entries = [e for e in every if from_module(e, providers)]
    bare = {name for name in names if any(name in e['names'] or e['star'] for e in entries)}
    renamed = {e['names'][name]: name for e in entries for name in names if e['names'].get(name, name) != name}
    return {'bare': bare | set(renamed), 'renamed': renamed, 'aliases': {e['alias'] for e in entries if e['alias']}, 'any': bool(entries),
            'dynamic': any(e.get('dynamic') for e in entries), 'foreign': {e['alias'] for e in every if e['alias'] and e not in entries},
            'exports': {name for name in names if any((name in e['names'] or e['star']) and e['export'] for e in entries)}}


def unbound():
    return {'bare': set(), 'renamed': {}, 'aliases': set(), 'any': False, 'dynamic': False, 'foreign': set(), 'exports': set()}


def target_info(root, rel, lang, text):
    """What other files of a language write to reach the edited file: its Go import path, Rust module path, Java package."""
    folder = os.path.dirname(rel)
    if lang == 'go':
        here = Path(root, folder)
        for parent in [here, *here.parents]:
            mod = parent / 'go.mod'
            if mod.is_file():
                name = re.search(r'^module\s+(\S+)', mod.read_text(errors='replace'), re.M)
                inner = os.path.relpath(here, parent).replace(os.sep, '/')
                return {'dir': folder, 'path': (name[1] + ('' if inner == '.' else '/' + inner)) if name else None}
            if parent == Path(root):
                break
        return {'dir': folder, 'path': None}
    if lang == 'rust':
        parts = rel.split('/')
        source = len(parts) - 1 - parts[::-1].index('src') if 'src' in parts[:-1] else None
        crate, module = None, []
        if source is not None:
            cargo = Path(root, *parts[:source], 'Cargo.toml')
            if cargo.is_file():
                found = re.search(r'^\s*name\s*=\s*"([^"]+)"', cargo.read_text(errors='replace'), re.M)
                crate = found[1].replace('-', '_') if found else None
            module = parts[source + 1:]
            module[-1] = os.path.splitext(module[-1])[0]
            if module[-1] in ('mod', 'lib', 'main'):
                module = module[:-1]
        return {'crate': crate, 'module': module}
    if lang == 'java':
        package = re.search(r'^\s*package\s+([\w.]+)\s*;', text, re.M)
        return {'package': package[1] if package else '', 'dir': folder, 'class': os.path.splitext(os.path.basename(rel))[0]}
    return None


GO_IMPORT = re.compile(r'(?:^|\n)\s*import\s+(?:([\w.]+)\s+)?"([^"]+)"|(?:^|\n)\s*import\s*\(([^)]*)\)')


def go_bindings(rel, text, names, target):
    found = unbound()
    if os.path.dirname(rel) == target['dir']:  # The same package: every name, bare.
        found.update(bare=set(names), any=True)
        return found
    imports = []
    for alias, path, block in GO_IMPORT.findall(text):
        if block:
            imports += re.findall(r'(?:([\w.]+)\s+)?"([^"]+)"', block)
        else:
            imports.append((alias, path))
    for alias, path in imports:
        last = path.rsplit('/', 1)[-1]
        if path == target['path'] or (not target['path'] and last == os.path.basename(target['dir'])):
            found['any'] = True
            if alias == '.':
                found['bare'] |= set(names)
            elif alias != '_':
                found['aliases'].add(alias or last)
    return found


RUST_USE = re.compile(r'(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);')


def rust_paths(tree):
    """`a::{b, c::d as e}` -> [(['a', 'b'], 'b'), (['a', 'c', 'd'], 'e')]."""
    tree = tree.strip()
    brace = tree.find('{')
    if brace == -1:
        parts = tree.split(' as ')
        segments = [s.strip() for s in parts[0].split('::') if s.strip()]
        return [(segments, parts[1].strip() if len(parts) > 1 else (segments[-1] if segments else ''))]
    prefix = [s.strip() for s in tree[:brace].split('::') if s.strip()]
    inner, depth, items, current = tree[brace + 1:tree.rfind('}')], 0, [], ''
    for c in inner:
        depth += c == '{'
        depth -= c == '}'
        if c == ',' and depth == 0:
            items.append(current)
            current = ''
        else:
            current += c
    items.append(current)
    return [(prefix + ([] if segments == ['self'] else segments), alias) for item in items if item.strip()
            for segments, alias in rust_paths(item)]


def rust_bindings(rel, text, names, target):
    found = unbound()
    module = target['module']
    parts = rel.split('/')
    here = []
    if 'src' in parts[:-1]:
        source = len(parts) - 1 - parts[::-1].index('src')
        here = parts[source + 1:]
        here[-1] = os.path.splitext(here[-1])[0]
        if here[-1] in ('mod', 'lib', 'main'):
            here = here[:-1]
    for tree in RUST_USE.findall(text):
        for segments, alias in rust_paths(tree):
            if not segments:
                continue
            head = segments[0]
            if head in ('crate', target['crate']) or (not target['crate'] and head not in ('std', 'core', 'alloc', 'self', 'super')):
                path = segments[1:]  # Without Cargo.toml the crate's name is unknown: any non-std first segment may be it.
            elif head == 'self':
                path = here + segments[1:]
            elif head == 'super':
                path, rest = list(here), segments
                while rest and rest[0] == 'super':
                    path, rest = path[:-1], rest[1:]
                path += rest
            else:
                path = segments
            if path == module:
                found['any'] = True
                found['aliases'].add(alias)
            elif path[:-1] == module:  # `use crate::m::{name, Type}`: it imports from the module.
                found['any'] = True
                found['bare'] |= set(names) if path[-1] == '*' else {path[-1]} & set(names)
    if module:  # `crate::shop::price()` needs no `use`.
        found['aliases'].add(module[-1])
        found['any'] = found['any'] or re.search(r'(?<![\w$])' + re.escape(module[-1]) + r'\s*::', text) is not None
    elif target['crate']:
        found['aliases'] |= {'crate', target['crate']}
    return found


def java_bindings(rel, text, names, target):
    found = unbound()
    package = re.search(r'^\s*package\s+([\w.]+)\s*;', text, re.M)
    if (package[1] if package else '') == target['package'] and (target['package'] or os.path.dirname(rel) == target['dir']):
        found.update(bare=set(names), any=True)  # The same package: its classes need no import.
        return found
    full = f'{target["package"]}.{target["class"]}' if target['package'] else target['class']
    for static, path in re.findall(r'^\s*import\s+(static\s+)?([\w.*]+)\s*;', text, re.M):
        if path in (full, f'{target["package"]}.*') or (static and path.rsplit('.', 1)[0] == full):
            found['any'] = True
            found['bare'] |= set(names) if path.endswith('*') or not static else {path.rsplit('.', 1)[1]}
            found['bare'].add(target['class'])
    if full in text:  # A fully qualified name needs no import.
        found['any'] = True
        found['aliases'].add(full.rsplit('.', 1)[0] or target['class'])
    return found


DYNAMIC_PY = re.compile(r'\b(?:importlib|spec_from_file_location|import_module|__import__|SourceFileLoader|runpy)\b')


def loaders(text, lang, stem):
    """Top-level functions that load the edited module at run time (`importlib` naming its file or module, directly or
    through a variable), or [] when the file doesn't: a file that calls one can reach every name of the module as an attribute."""
    if lang != 'python' or not DYNAMIC_PY.search(text):
        return []
    names = re.compile(r'[\'"](?:[^\'"\n]*[./])?' + re.escape(stem) + r'(?:\.py)?[\'"]')
    holders = {var for var, value in re.findall(r'^[ \t]*(\w+)\s*=\s*(.+)$', text, re.M) if names.search(value)}
    found, current = [], None
    for line in text.split('\n'):
        top = re.match(r'(?:async\s+)?def\s+(\w+)', line)
        if top:
            current = top[1]
        elif line and not line[0].isspace():
            current = None
        if DYNAMIC_PY.search(line) and (names.search(line) or holders & set(re.findall(r'\w+', line))):
            found.append(current or '<module>')
    return list(dict.fromkeys(found))


TYPE_PATTERNS = {
    'python': [re.compile(r'(?<![\w$.])([A-Za-z_]\w*)\s*(?::[^=\n]*)?=\s*(?:await\s+)?(?:\w+\.)*([A-Z]\w*)\s*\('),
               re.compile(r'(?<![\w$.\'"])([A-Za-z_]\w*)\s*:\s*(?:\w+\.)*([A-Z]\w*)\b')],
    'js': [re.compile(r'(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?::[^=\n]*)?=\s*(?:await\s+)?(?:new\s+)?(?:[\w$]+\.)*([A-Z][\w$]*)\s*[(<]'),
           re.compile(r'(?<![\w$.\'"])([A-Za-z_$][\w$]*)\s*\??:\s*(?:[\w$]+\.)*([A-Z][\w$]*)\b')],
    'go': [re.compile(r'([a-z_]\w*)\s*:=\s*&?(?:\w+\.)?([A-Z]\w*)\s*\{'), re.compile(r'\bvar\s+(\w+)\s+\*?(?:\w+\.)?([A-Z]\w*)'),
           re.compile(r'[(,]\s*([a-z_]\w*)\s+\*?(?:\w+\.)?([A-Z]\w*)\s*(?=[,)])')],
    'rust': [re.compile(r'\blet\s+(?:mut\s+)?(\w+)\s*:\s*&?(?:mut\s+)?(?:\w+::)*([A-Z]\w*)'),
             re.compile(r'\blet\s+(?:mut\s+)?(\w+)\s*=\s*&?(?:\w+::)*([A-Z]\w*)\s*(?:::|\{|\()'),
             re.compile(r'[(,]\s*([a-z_]\w*)\s*:\s*&?(?:mut\s+)?(?:\w+::)*([A-Z]\w*)')],
    'java': [re.compile(r'\b([A-Z][\w$]*)(?:<[^<>\n]*>)?(?:\[\])?\s+([a-z_$][\w$]*)\s*(?=[=;,)])'),
             re.compile(r'\bvar\s+([a-z_$][\w$]*)\s*=\s*new\s+([A-Z][\w$]*)')],
}


def variable_types(lines, start, end, lang):
    """{variable: class} declared or created in rows start..end; None for a variable given two different classes."""
    types = {}
    for line in lines[start:end + 1]:
        for pattern in TYPE_PATTERNS.get(lang, ()):
            for match in pattern.finditer(line):
                var, kind = (match[2], match[1]) if lang == 'java' and pattern is TYPE_PATTERNS['java'][0] else (match[1], match[2])
                types[var] = kind if types.get(var, kind) == kind else None
    return types


def subclasses(texts, owners):
    """The owner classes and every class that extends one of them (`class B(A)`, `extends A`, `impl A for B`), transitively."""
    found, grew = set(owners), True
    pairs = []
    for text in texts:
        pairs += [(sub, base.rsplit('.', 1)[-1].strip()) for sub, bases in re.findall(r'\bclass\s+(\w+)\s*\(([^)]*)\)', text)
                  for base in bases.split(',') if base.strip()]
        pairs += [(sub, base.rsplit('.', 1)[-1]) for sub, base in re.findall(r'\bclass\s+(\w+)[^{;\n]*?\bextends\s+([\w$.]+)', text)]
    while grew:
        grew = False
        for sub, base in pairs:
            if base in found and sub not in found:
                found.add(sub)
                grew = True
    return found


def py_shadowed(source, names):
    """{name: [(first, last) rows]} of the Python functions where a name is a parameter or a local variable."""
    found = {}
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return found
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        args = node.args
        local = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg] if a}
        declared = set()
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                local.add(child.id)
            elif isinstance(child, (ast.Global, ast.Nonlocal)):
                declared.update(child.names)
        for name in (local - declared) & set(names):
            found.setdefault(name, []).append((node.lineno - 1, (node.end_lineno or node.lineno) - 1))
    return found


class SiteFilter:
    """Decides whether a reported line really uses an edited name, file by file: bare names the file can reach (not
    shadowed by a local), `qualifier.name` through a module alias, `.name` after a run-time load, and methods on a
    receiver that is (or may be) an instance of the edited class."""

    def __init__(self, parsed, lang, bind, owners, own=False, local=None, edited=()):
        self.lines, self.symbols, self.lang = parsed['lines'], parsed['symbols'], lang
        self.bind, self.owners, self.own, self.local, self.edited = bind, owners, own, local or {}, edited
        self.shadow = py_shadowed(parsed['source'], bind['bare']) if lang == 'python' else {}
        self.types, self.module_types = {}, None
        self.sep = r'\s*::\s*' if lang == 'rust' else r'\s*\.\s*'

    def scope(self, row):
        inside = [s for s in self.symbols if s['kind'] in ('function', 'method') and s['start'] <= row <= s['end']]
        return min(inside, key=lambda s: s['end'] - s['start']) if inside else None

    def type_of(self, var, row):
        scope = self.scope(row)
        if scope is not None:
            key = (scope['start'], scope['end'])
            if key not in self.types:
                self.types[key] = variable_types(self.lines, scope['start'], scope['end'], self.lang)
            if var in self.types[key]:
                return self.types[key][var]
        if self.module_types is None:
            self.module_types = variable_types(self.lines, 0, len(self.lines) - 1, self.lang)
        return self.module_types.get(var)

    def enclosing_class(self, row):
        inside = [s for s in self.symbols if s['kind'] == 'class' and s['start'] <= row <= s['end']]
        if inside:
            return min(inside, key=lambda s: s['end'] - s['start'])['name']
        methods = [s for s in self.symbols if s['kind'] == 'method' and s['parent'] and s['start'] <= row <= s['end']]
        return min(methods, key=lambda s: s['end'] - s['start'])['parent'] if methods else None  # A Rust impl, a Go receiver.

    def method(self, line, row, name, owners):
        hits = list(re.finditer(r'([\w$]+|[)\]])\s*(?:\?\.|\.|::|->)\s*' + re.escape(name) + r'(?![\w$])', line))
        for hit in hits:
            receiver = hit[1]
            if receiver in (')', ']'):
                return True  # The result of a call or an index: its type is unknown.
            if receiver in self.bind['foreign']:
                continue  # Another module's `alias.name`: a function there, not this method.
            if receiver in ('self', 'this', 'cls', 'super', 'Self'):
                enclosing = self.enclosing_class(row)
                if enclosing is None or enclosing in owners:
                    return True
                continue
            if receiver[0].isupper():
                if receiver in owners:
                    return True  # A static call or `Type::name`.
                continue
            kind = self.type_of(receiver, row)
            if kind is None or kind in owners:
                return True
        if not hits and re.search(r'(?<![\w$.])' + re.escape(name) + r'(?![\w$])', line):
            # Called bare: inside its own class (Java, Kotlin style) or through a static import.
            return (self.own and self.enclosing_class(row) in owners) or name in self.bind['bare']
        return False

    def keep(self, row, names, methods):
        line = self.lines[row] if row < len(self.lines) else ''
        for name in names:
            if self.own and any(start <= row <= end for start, end in self.edited.get(name, ())):
                continue  # Its own definition.
            if name in self.local:
                if any(c['start'] <= row <= c['end'] for c in self.local[name]) and \
                        re.search(r'(?<![\w$.])(?<!::)' + re.escape(name) + r'(?![\w$])', line):
                    return True
                continue
            if name in methods:
                if self.method(line, row, name, methods[name]):
                    return True
                continue
            plain = name in self.bind['bare'] and not any(start <= row <= end for start, end in self.shadow.get(name, ()))
            if plain and re.search(r'(?<![\w$.])(?<!::)' + re.escape(name) + r'(?![\w$])', line):
                return True
            if any(re.search(r'(?<![\w$])' + re.escape(alias) + self.sep + re.escape(name) + r'(?![\w$])', line) for alias in self.bind['aliases']):
                return True
            if self.bind['dynamic'] and any(hit[1] not in self.bind['foreign'] for hit in
                                            re.finditer(r'([\w$]+|[)\]])\s*\.\s*' + re.escape(name) + r'(?![\w$])', line)):
                return True  # Loaded at run time: `mod.name`, `hooklib().name`, never another module's `alias.name`.
        return False


IMPACT_SYMBOLS = 150


def touched(symbols, ranges):
    """The innermost symbols the edited rows land in. Only symbols starting inside a hit can sit inside it, so each hit is
    compared with those (found by bisection), not with every other: an edit spanning thousands of symbols stays fast."""
    import bisect
    found, seen = [], set()
    for start, end in ranges:
        hits = sorted((s for s in symbols if s['start'] <= end and s['end'] >= start), key=lambda s: s['start'])
        starts = [s['start'] for s in hits]
        for hit in hits:
            first, last = bisect.bisect_left(starts, hit['start']), bisect.bisect_right(starts, hit['end'])
            holds_another = any(o is not hit and o['end'] - o['start'] < hit['end'] - hit['start'] and o['end'] <= hit['end']
                                for o in hits[first:last])
            if not holds_another and id(hit) not in seen:
                seen.add(id(hit))
                found.append(hit)
    return sorted(found, key=lambda s: s['start'])


def local_scopes(symbols, chosen):
    """{id(symbol): the function it is nested in} for chosen symbols defined inside a function or method, plus the outermost
    such functions: a nested helper is only reachable from its parent, so the parent's callers are what an edit can break."""
    scopes, outer = {}, []
    functions = [c for c in symbols if c['kind'] in ('function', 'method')]
    for symbol in chosen:
        holders = [c for c in functions if c is not symbol and c['start'] <= symbol['start']
                   and symbol['end'] <= c['end'] and c['end'] - c['start'] > symbol['end'] - symbol['start']]
        if holders:
            scopes[id(symbol)] = min(holders, key=lambda c: c['end'] - c['start'])
            top = max(holders, key=lambda c: c['end'] - c['start'])
            if top not in chosen and top not in outer:
                outer.append(top)
    return scopes, outer


def package_files(root, rel):
    """__init__.py / index.* files in the folders above rel: they may re-export its names without naming them (`export *`)."""
    found, folder = [], os.path.dirname(rel)
    while folder and len(found) < 6:
        for name in ('__init__.py', 'index.ts', 'index.tsx', 'index.js', 'index.mjs'):
            if Path(root, folder, name).is_file() and f'{folder}/{name}' != rel:
                found.append(f'{folder}/{name}')
        folder = os.path.dirname(folder)
    return found


def analyze_edit(cwd, file, edits, ranges=None, every=False):
    """The impact of editing file. edits: the text each edit replaces (None for a whole-file write); ranges: rows instead;
    every: the edit replaces every occurrence (replace_all)."""
    path = os.path.normpath(os.path.join(cwd, file))
    parsed = parse_file(path)
    if not parsed:
        return None
    root = repo_root(os.path.dirname(path))
    is_git = bool(root)
    if not root:  # Outside git: the working folder when the file is in it, else the file's own folder (never an unrelated tree).
        base = os.path.abspath(cwd)
        root = base if os.path.commonpath([base, path]) == base else os.path.dirname(path)
    rel = os.path.relpath(path, root).replace(os.sep, '/')
    project_checks = (Path(root, 'nocturne.py').is_file() and Path(root, 'check.py').is_file())
    if ranges is not None:
        symbols = touched(parsed['symbols'], ranges)
    elif edits is None:
        symbols = [s for s in parsed['symbols'] if s['exported'] and not s['parent']]
    else:
        rows = [r for e in edits for r in rows_of(parsed['source'], e, every)]
        if edits and not rows:
            return None  # The text isn't in the file, so the edit can't apply: nothing to check.
        symbols = touched(parsed['symbols'], rows)
    # An edit spanning hundreds of symbols is a rewrite: its first ones are checked, so a huge edit can't stall the agent.
    symbols = symbols[:IMPACT_SYMBOLS]
    scopes, outer = local_scopes(parsed['symbols'], symbols)
    symbols += outer
    for symbol in list(symbols):  # A constructor change reaches every place that creates the class.
        if symbol['kind'] == 'method' and symbol['name'] in ('__init__', '__new__', 'constructor', symbol['parent']):
            owner = next((c for c in parsed['symbols'] if c['kind'] == 'class' and c['name'] == symbol['parent']
                          and c['start'] <= symbol['start'] <= c['end']), None)
            if owner and owner not in symbols:
                symbols.append(owner)
    symbols.sort(key=lambda s: s['start'])
    if not symbols:
        # Top-level statements (imports, calls) can change behavior without touching a named function or constant.
        return {'file': rel, 'symbols': [], 'sites': [], 'tests': [], 'truncated': False, 'mentions': [],
                'scope': 'whole-file code' if edits is None else 'module-level code', 'project_checks': project_checks}
    lang = parsed['lang']
    names = list(dict.fromkeys(s['name'] for s in symbols))
    wanted = [s for s in symbols if id(s) not in scopes and
              (s['exported'] if s['kind'] != 'method' else not s['name'].startswith('_') and s['name'] != s['parent'])]
    exported = list(dict.fromkeys(s['name'] for s in wanted))
    tops = {s['name'] for s in wanted if s['kind'] != 'method'}
    target = target_info(root, rel, lang, parsed['source'])
    stem = os.path.splitext(os.path.basename(rel))[0]
    texts = {}

    def text_of(name):
        if name not in texts:
            try:
                texts[name] = Path(root, name).read_text(errors='replace')
            except OSError:
                texts[name] = ''
        return texts[name]

    def same_family(found):
        return [f.replace(os.sep, '/') for f in found if f.replace(os.sep, '/') != rel and family(f) == family(path)]
    others, mentions, binds = [], [], {}
    candidates = same_family(files_mentioning(root, exported, is_git)) if exported and source_path(rel) else []
    providers = module_paths(rel)
    if candidates and lang in ('python', 'js'):
        relay = [f for f in package_files(root, rel) if family(f) == family(path)]
        for _ in range(4):  # Modules that import the names from here and pass them on provide them too.
            grew = False
            for name in dict.fromkeys(candidates + relay):
                found = bindings(name, text_of(name), lang, providers, tops)
                passes = found['exports'] if lang == 'js' else found['bare']  # `export *` / `from .x import *` too.
                if passes and not module_paths(name) <= providers:
                    providers |= module_paths(name)
                    grew = True
            if not grew:
                break
    # Modules that load this one at run time (importlib with its file name), and the files that call their loader.
    dynamic = {}
    if candidates and lang == 'python':
        for name in same_family(files_mentioning(root, [stem], is_git)):
            found = loaders(text_of(name), lang, stem)
            if found:
                dynamic[name] = found
    owner_names = {s['parent'] for s in symbols if s['kind'] == 'method' and s['parent']}
    owner_texts = [parsed['source']] + [text_of(f) for f in same_family(files_mentioning(root, sorted(owner_names), is_git))] if owner_names else []
    owners = subclasses(owner_texts, owner_names) if owner_names else set()
    methods = {s['name']: owners for s in symbols if s['kind'] == 'method'}
    for name in candidates:
        found = bindings(name, text_of(name), lang, providers, tops, target)
        if name in dynamic or any(re.search(r'\b' + re.escape(loader) + r'\s*\(', text_of(name)) and
                                  bindings(name, text_of(name), lang, module_paths(holder), set())['any']
                                  for holder, names_ in dynamic.items() for loader in names_ if loader != '<module>'):
            found['dynamic'] = True
        if found['aliases'] and not (found['bare'] or found['dynamic'] or (methods and found['any'])):
            # Reached only through a qualifier (`pkg.Name`, `module::name`): the file has to write one.
            written = '|'.join(re.escape(n) for n in exported)
            sep = r'\s*::\s*' if lang == 'rust' else r'\s*\.\s*'
            if not any(re.search(r'(?<![\w$])' + re.escape(alias) + sep + r'(?:' + written + r')(?![\w$])', text_of(name)) for alias in found['aliases']):
                found['aliases'] = set()
        binds[name] = found
        (others if found['bare'] or found['aliases'] or found['dynamic'] or (methods and found['any']) else mentions).append(name)
    truncated = len(others) > MAX_FILES
    others = others[:MAX_FILES]
    # With tree-sitter, one Node run reads this file's own uses and every other file's.
    batch = None
    if parsed.get('ts'):
        jobs = [{'path': path, 'lang': parsed['ts'], 'names': names, 'skip': []}]
        jobs += [{'path': os.path.join(root, o), 'lang': TS_LANGS[os.path.splitext(o)[1].lower()],
                  'names': exported + sorted(binds[o]['renamed']), 'skip': []} for o in others if os.path.splitext(o)[1].lower() in TS_LANGS]
        batch = ts_run(jobs)
        if batch is None:
            return analyze_edit(cwd, file, edits, ranges, every)  # Node failed: TS_FAILED is set, so this reruns on the built-in parsers.
    if batch:
        own = batch.pop(0)
        sites = uses_in(rel, parsed, names, [], own.get('uses') or [])
        found = dict(zip([o for o in others if os.path.splitext(o)[1].lower() in TS_LANGS], batch))
    else:
        sites = uses_in(rel, parsed, names, [])
        found = {}
    plain = {s['name'] for s in symbols if s['kind'] != 'method'}  # In its own file a function or constant is used bare.
    local = {}
    for symbol in symbols:
        if id(symbol) in scopes:
            local.setdefault(symbol['name'], []).append(scopes[id(symbol)])
    edited = {}
    for symbol in symbols:
        edited.setdefault(symbol['name'], []).append((symbol['start'], symbol['end']))
    foreign = {e['alias'] for e in import_entries(rel, parsed['source'], lang) if e['alias']} if lang in ('python', 'js') else set()
    mine = SiteFilter(parsed, lang, dict(unbound(), bare=plain, any=True, foreign=foreign), owners, own=True, local=local, edited=edited)
    sites = [s for s in sites if mine.keep(s['line'] - 1, names, methods)]
    for other in others:
        result = found.get(other)
        theirs = parse_file(os.path.join(root, other), ts=result) if batch else parse_file(os.path.join(root, other))
        if not theirs:
            continue
        reached = exported + sorted(binds[other]['renamed'])  # Under the names this file imported them as, too.
        raw = uses_in(other, theirs, reached, [], (result or {}).get('uses') if theirs.get('ts') else None)
        check = SiteFilter(theirs, lang, binds[other], owners)
        kept = [s for s in raw if check.keep(s['line'] - 1, reached, {m: o for m, o in methods.items() if m in exported})]
        sites += kept
        if raw and not kept:
            mentions.append(other)  # It imports from here, but its uses of the name are another thing's.
    sites.sort(key=lambda s: (s['file'], s['line']))
    truncated = truncated or len(sites) > MAX_SITES
    return {'file': rel, 'symbols': [dict(s, start=s['start'] + 1, end=s['end'] + 1) for s in symbols], 'sites': sites[:MAX_SITES],
            'tests': sorted({s['file'] for s in sites if TEST_FILE.search(s['file'])}), 'truncated': truncated,
            'mentions': sorted(mentions), 'project_checks': project_checks}


def impact_notice(impact):
    """One line for the user: what the edit changes and how far it reaches."""
    what = ', '.join(s['name'] for s in impact['symbols'][:3]) + (f' +{len(impact["symbols"]) - 3}' if len(impact['symbols']) > 3 else '')
    files = len({s['file'] for s in impact['sites']})
    reach = (f'{len(impact["sites"])}{"+" if impact["truncated"] else ""} use(s) in {files} file(s)' if impact['sites'] else 'no other uses')
    return f'Nocturne impact check: {impact["file"]} — {what or impact.get("scope", "code")}, {reach}'


def format_impact(impact, when='before'):
    def describe(symbol):
        return f'{symbol["name"]} ({symbol["kind"]}{", exported" if symbol["exported"] else ""}, lines {symbol["start"]}-{symbol["end"]})'
    files = len({s['file'] for s in impact['sites']})
    lines = [f'Nocturne impact check after editing {impact["file"]}.' if when == 'after' else f'Nocturne impact check for {impact["file"]}.',
             f'{"Changed" if when == "after" else "Changing"}: ' +
             ('; '.join(describe(s) for s in impact['symbols'][:12]) + (f'; and {len(impact["symbols"]) - 12} more' if len(impact['symbols']) > 12 else '')
              if impact['symbols'] else impact['scope'])]
    if not impact['sites']:
        lines.append('No named symbol encloses this edit; check module initialization and its consumers.' if not impact['symbols'] else
                     'Nothing else in the repo uses it directly.')
    else:
        lines.append(f'Used at {len(impact["sites"])} site(s) in {files} file(s){" (more not listed)" if impact["truncated"] else ""}:')
        for site in impact['sites']:
            inside = f' in {site["inside"]}' if site['inside'] else ''
            lines.append(f'- {site["file"]}:{site["line"]} {site["kind"]}{inside}: {site["text"]}')
    if impact.get('mentions'):
        more = len(impact['mentions']) - 6
        lines.append(f'Also named in {len(impact["mentions"])} file(s) that do not import it from here (another symbol with the same name, '
                     f'or a dynamic use): {", ".join(impact["mentions"][:6])}{f" (+{more} more)" if more > 0 else ""}.')
    if impact['tests']:
        lines.append('Tests: ' + ', '.join(impact['tests']))
    if impact.get('project_checks'):
        if not impact['tests'] and impact['file'] != 'check.py':
            lines.append('No direct test reference was found. Add a behavior case to check.py for changed UI or state flows.')
        lines.append('Project validation: python3 -m py_compile nocturne.py; python3 check.py.')
    lines.append('Re-check each site above against the change just made, update any that no longer fits, then run the tests above.'
                 if when == 'after' else
                 'Keep every site above working: if the signature, return value or behaviour changes, update or re-check each one. '
                 'After the fix, re-check them and run the tests above (nocturne-impact-check skill).')
    return '\n'.join(lines)


def diff_ranges(cwd):
    ranges = {}
    try:
        diff = subprocess.run(['git', '-C', cwd, 'diff', 'HEAD', '--unified=0', '--no-color', '--no-ext-diff'],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ranges
    root = repo_root(cwd) or cwd
    current = None
    for line in diff.splitlines():
        target = re.match(r'^\+\+\+ (?:b/)?(.+)$', line)
        if target:
            current = os.path.join(root, target[1]) if target[1] != '/dev/null' and source_path(target[1]) else None
            continue
        hunk = re.match(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@', line)
        if hunk and current:
            start = max(0, int(hunk[1]) - 1)
            count = 1 if hunk[2] is None else int(hunk[2])
            ranges.setdefault(current, []).append((start, start + max(0, count - 1)))
    return ranges


def diff_check(cwd):
    reports = [format_impact(impact, 'after') for file, ranges in diff_ranges(cwd).items()
               for impact in [analyze_edit(cwd, file, [], ranges)] if impact]
    return '\n\n'.join(reports) + '\n' if reports else 'No changed Python, JS or TS function in the working tree.\n'


# Edits made by shell commands (sed -i, cat > file, scripts): snapshot the code files before, compare after.

READ_ONLY = re.compile(r'^\s*(rg|grep|egrep|fgrep|cat|head|tail|less|more|ls|echo|which|type|pwd|wc|find|tree|stat|file|du|df|cmp|diff|env|printenv|'
                       r'cd|true|sleep|ps|date|git\s+(status|log|diff|show|grep|branch|rev-parse|ls-files|blame|remote|fetch|config\s+--get))\b', re.I)
SNAP_FILES, SNAP_KEEP, SHELL_REPORTS = 20000, 200, 8


def read_only(command):
    """True when every part of a command only reads: no redirect into a file and no writing program."""
    plain = re.sub(r'\d*>&\d|\d*>\s*/dev/null|<<-?\s*\S+', '', command)
    if '>' in plain or re.search(r'\b(sed|perl)\s+(-\w*\s+)*-\w*i|\btee\b|\bfind\b.*-(delete|exec)', plain):
        return False
    return all(READ_ONLY.match(part) for part in re.split(r'&&|\|\||[;|\n]', plain) if part.strip())


def code_files(root, is_git):
    """{relative path: [mtime_ns, size]} for the code files under root that the impact check reads."""
    if is_git:
        try:
            out = subprocess.run(['git', '-C', root, 'ls-files', '-co', '--exclude-standard', '-z'], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
        names = [n for n in out.split('\0') if n and language(n) and source_path(n)][:SNAP_FILES]
    else:
        names = []
        for directory, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
            names += [os.path.relpath(os.path.join(directory, f), root) for f in files if language(f)]
            if len(names) > 4000:
                break
    found = {}
    for name in names:
        try:
            info = os.stat(os.path.join(root, name))
            found[name] = [info.st_mtime_ns, info.st_size]
        except OSError:
            pass
    return found


def snapshot_path(event):
    root = cli_dir()
    if not root:
        return None
    key = event.get('tool_use_id') or event.get('call_id') or ''
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', key):
        raw = f'{event.get("session_id") or ""}\0{shell_command(event.get("tool_input") or {})}'
        key = 'cmd-' + __import__('hashlib').sha1(raw.encode()).hexdigest()
    return root / 'snapshots' / f'{key}.json'


def report_stats(cwd):
    """{absolute path: [mtime_ns, size]} of the project's flow reports."""
    found = {}
    for name in list_dir(Path(cwd, REPORTS)):
        try:
            info = os.stat(Path(cwd, REPORTS, name))
            found[os.path.realpath(Path(cwd, REPORTS, name))] = [info.st_mtime_ns, info.st_size]
        except OSError:
            pass
    return found


def take_snapshot(event, cwd):
    """Before a shell command: the code files' stats, plus the text of the ones already changed since HEAD."""
    path = snapshot_path(event)
    root = repo_root(cwd)
    is_git = bool(root)
    root = root or cwd
    if not path or not os.path.isdir(root):
        return
    files = code_files(root, is_git)
    dirty = {}
    if is_git:
        try:
            out = subprocess.run(['git', '-C', root, 'status', '--porcelain', '-z', '-uall'], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            out = ''
        for entry in out.split('\0'):
            name = entry[3:]
            if len(entry) > 3 and name in files and files[name][1] < 512 << 10 and len(dirty) < SNAP_KEEP:
                try:
                    dirty[name] = Path(root, name).read_text(errors='replace')
                except OSError:
                    pass
    project = os.environ.get('NOCTURNE_PROJECT') or cwd
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        for old in path.parent.glob('*.json'):  # Calls that never reached post-tool.
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        path.write_text(json.dumps({'root': root, 'git': is_git, 'files': files, 'dirty': dirty,
                                    'project': project, 'taken_at_ns': time.time_ns(), 'reports': report_stats(project)}))
    except OSError:
        pass


def changed_rows(before, after):
    """0-based (start, end) rows of `after` that differ from `before`."""
    import difflib
    ranges, rows = [], after.splitlines()
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, before.splitlines(), rows, autojunk=False).get_opcodes():
        if tag == 'delete':  # Lines removed: the rows on either side of the gap.
            ranges.append((max(0, j1 - 1), min(j1, len(rows) - 1)))
        elif tag != 'equal':
            ranges.append((j1, j2 - 1))
    return [r for r in ranges if r[1] >= 0]


def shell_edits(event, cwd, befores=False):
    """After a shell command: ([(absolute path, rows, or None for the whole file)], [absolute paths of every code file and flow
    report it changed], {absolute path: its text before the command, None for a new file, False when unknown} when `befores`),
    or None."""
    path = snapshot_path(event)
    if not path or not path.is_file():
        return None
    try:
        snap = json.loads(path.read_text())
        path.unlink()
    except (OSError, ValueError):
        return None
    root, is_git = snap['root'], snap['git']
    now = code_files(root, is_git)
    changed = sorted(name for name, stat in now.items() if snap['files'].get(name) != stat)
    written = [os.path.join(root, name) for name in changed]
    if 'reports' in snap:
        # Pre/Post events may report different working directories. An old report that appears only in the later
        # directory was not written by this command; accepting it made every report look owned by this session.
        project = snap.get('project') or os.environ.get('NOCTURNE_PROJECT') or cwd
        cutoff = snap.get('taken_at_ns', 0) - 1_000_000_000
        written += [name for name, stat in report_stats(project).items()
                    if snap['reports'].get(name) != stat and (name in snap['reports'] or stat[0] >= cutoff)]
    found = []
    for name in changed[:SHELL_REPORTS]:
        full = os.path.join(root, name)
        try:
            after = Path(full).read_text(errors='replace')
        except OSError:
            continue
        before = snap['dirty'].get(name)
        if before is None and is_git and name in snap['files']:
            before = git_out_text(root, 'show', f'HEAD:{name}')
        if before is None:
            found.append((full, None))  # A new file, or no git to show the old text: judge the whole file.
        elif before != after:
            rows = changed_rows(before, after)
            if rows:
                found.append((full, rows))
    texts = {}
    for name in changed[:50] if befores else []:
        before = snap['dirty'].get(name)
        if before is None and name in snap['files']:
            before = git_out_text(root, 'show', f'HEAD:{name}') if is_git else None
            before = False if before is None else before
        texts[os.path.join(root, name)] = before
    return found, written, texts


def git_out_text(root, *args):
    try:
        result = subprocess.run(['git', '-C', root, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


# Report upkeep: which reports cite files written after them. The files a session writes are recorded (cli/edited/<session>.json),
# because a report's `session` line can't say who wrote it (Codex doesn't know its id and writes `unknown`).

CITATION = re.compile(r'`?([\w./@-]+\.[A-Za-z0-9]{1,6}):\d+(?:-\d+)?`?')


def edited_file(session):
    root = cli_dir()
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session or ''):
        return None
    return root / 'edited' / f'{session}.json'


def session_edits(session):
    """{absolute path: time} of the files this session wrote."""
    path = edited_file(session)
    try:
        files = json.loads(path.read_text()).get('files') if path else None
    except (OSError, ValueError, AttributeError):
        files = None
    return files if isinstance(files, dict) else {}


def record_edits(session, paths):
    path = edited_file(session)
    if not path or not paths:
        return
    files = session_edits(session)
    now = time.time()
    files.update({os.path.realpath(p): now for p in paths})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'files': dict(sorted(files.items(), key=lambda f: f[1])[-2000:])}))
        for old in path.parent.glob('*.json'):  # Sessions idle for 14 days.
            if now - old.stat().st_mtime > 14 * 86400:
                old.unlink()
    except OSError:
        pass


def stale_reports(cwd, session, edited=None):
    """This session's own reports (its id in the frontmatter, or written by it) with any cited file written after them, and any other
    report, another session's or `session: unknown`, citing a file this session wrote after the report."""
    edited = session_edits(session) if edited is None else edited
    due = []
    for report in list_reports(cwd):
        report_edit = edited.get(os.path.realpath(report['file']), 0)
        # An older report cannot have been written at the time recorded for this session. This also rejects
        # ownership entries left by the former shell snapshot bug without changing the user's report files.
        own = report['session'] == session or bool(report_edit and report['at'] >= report_edit - 1)
        try:
            text = Path(report['file']).read_text(errors='replace')
        except OSError:
            continue
        changed, latest = [], 0
        for cited in dict.fromkeys(CITATION.findall(text)):
            path = os.path.realpath(os.path.join(cwd, cited))
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            source_edit = edited.get(path, 0)
            wrote_source = source_edit > report['at'] and mtime >= source_edit - 1
            if mtime > report['at'] + 1 and (own or wrote_source):
                changed.append(cited)
                latest = max(latest, mtime)
        if changed:
            due.append({'id': report['id'], 'changed': changed, 'at': latest})
    return due


def queue_report_upkeep(cwd, session):
    """Queue stale reports without continuing the visible agent turn. One worker serializes the CLI jobs."""
    root = cli_dir()
    due = stale_reports(cwd, session)[:3] if root else []
    if not due:
        return []
    folder = root / 'report-upkeep'
    job_id = hashlib.sha256(f'{os.path.realpath(cwd)}\0{session}'.encode()).hexdigest()[:24]
    job = folder / f'{job_id}.json'
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.chmod(0o700)
        temporary = folder / f'.{job_id}.{os.getpid()}.tmp'
        temporary.write_text(json.dumps({'cwd': os.path.realpath(cwd), 'session': session,
                                         'reports': due, 'queued_at': time.time()}))
        temporary.chmod(0o600)
        temporary.replace(job)
        (folder / f'{job_id}.status').write_text('queued')
        if os.environ.get('NOCTURNE_UPKEEP_AUTOSTART') != '0':
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--report-upkeep-worker'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
    except OSError as error:
        log({'cli': 'nocturne', 'event': 'stop', 'hook': 'report-upkeep', 'outcome': 'error', 'detail': str(error)[:300]})
        return []
    return due


def report_upkeep_worker():
    """Run queued report edits in an ephemeral CLI, away from the terminal and one at a time."""
    root = cli_dir()
    if not root:
        return
    folder = root / 'report-upkeep'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'worker.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            os.nice(10)
        except OSError:
            pass
        for job in sorted(folder.glob('*.json')):
            try:
                raw = job.read_text()
                data = json.loads(raw)
                cwd = Path(data['cwd']).resolve()
                reports = [r for r in data['reports'] if re.fullmatch(r'[A-Za-z0-9_-]{1,100}', r['id'])]
                if not cwd.is_dir() or not reports:
                    job.unlink(missing_ok=True)
                    continue
                reports = [r for r in reports if not Path(cwd, REPORTS, r['id'] + '.md').exists() or
                           Path(cwd, REPORTS, r['id'] + '.md').stat().st_mtime < r['at']]
                if not reports:
                    if job.read_text() == raw:
                        job.unlink(missing_ok=True)
                    continue
                skill = HERE.parent / 'skills' / '.claude' / 'skills' / 'nocturne-init-feature' / 'SKILL.md'
                lines = [f'- {r["id"]}: changed {", ".join(r["changed"])}' for r in reports]
                prompt = ('Automatic Nocturne flow-report upkeep. Work in the background without user interaction.\n'
                          f'Read the "Updating a report" section in {skill} and follow it with file tools.\n'
                          'Update only the named reports and their companion memory when the skill requires it. '
                          'Do not change source code, run GUI programs, take screenshots, or run builds and tests.\n'
                          'Reports to update:\n' + '\n'.join(lines))
                shared_rules = global_rule_context(settings())
                if shared_rules:
                    prompt += '\n\n' + shared_rules
                command = [shutil.which('codex') or 'codex', 'exec', '--ignore-user-config', '--disable', 'hooks',
                           '--ephemeral', '--skip-git-repo-check', '--sandbox', 'workspace-write',
                           '--color', 'never', '--cd', str(cwd), '-']
                log_path = folder / f'{job.stem}.log'
                with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as output:
                    result = subprocess.run(command, input=prompt, text=True, stdout=output, stderr=subprocess.STDOUT,
                                            timeout=900, cwd=cwd)
                done = result.returncode == 0 and all(
                    Path(cwd, REPORTS, r['id'] + '.md').is_file() and
                    Path(cwd, REPORTS, r['id'] + '.md').stat().st_mtime >= r['at'] for r in reports)
                (folder / f'{job.stem}.status').write_text('done' if done else f'failed: exit {result.returncode}')
                if done and job.exists() and job.read_text() == raw:
                    job.unlink()
                log({'cli': 'nocturne', 'event': 'background', 'hook': 'report-upkeep',
                     'outcome': 'done' if done else 'failed', 'detail': ', '.join(r['id'] for r in reports)})
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                (folder / f'{job.stem}.status').write_text(f'failed: {type(error).__name__}: {error}'[:300])
                log({'cli': 'nocturne', 'event': 'background', 'hook': 'report-upkeep',
                     'outcome': 'failed', 'detail': f'{job.name}: {error}'[:300]})


# Project rules: short rules in .nocturne/rules/<name>.md, loaded when a session starts and reviewed at every turn's end, like a
# reviewer. A session's edits are reviewed against the text each file had before its first edit since the last clean review
# (cli/rule-review/<session>.json): a rule's `forbid` pattern is matched with the lines it added, its `command` runs on the changed
# files, and a rule with neither is reviewed by the agent itself, once. A broken rule continues the turn (Stop's decision: block)
# with a short list of what to fix, at most REVIEW_ROUNDS times, and not again when a round changed nothing.

RULES = '.nocturne/rules'
REVIEW_ROUNDS = 3  # Turns continued to fix the same changes; then the user is told what is left.
REVIEW_BUDGET = 20  # Seconds all rule commands of one review may take: Stop hooks have 30.
REVIEW_TEXT = 512 << 10  # Larger files are not reviewed.
REVIEW_FILES = 300
REVIEW_STORED = 16 << 20  # Text kept for the files of one review; beyond it a file is not reviewed.
REVIEW_LINE = 2000  # Characters of a line a pattern is matched with (minified code).
RULE_HITS = 6  # Lines listed per rule, and
RULE_LIST = 8  # rules listed per review, so the reason stays short.
SLASH_COMMENTS = ('.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts', '.go', '.rs', '.java', '.kt', '.kts', '.swift', '.c',
                  '.h', '.cc', '.cpp', '.hpp', '.cs', '.php', '.scala', '.dart', '.css', '.scss', '.less', '.vue', '.svelte')
HASH_COMMENTS = ('.py', '.pyi', '.sh', '.bash', '.zsh', '.rb', '.pl', '.r', '.yaml', '.yml', '.toml', '.cfg', '.ini', '.tf')


def unquote(value):
    """A YAML-style quoted value as written: "..." with its backslashes unescaped, '...' with '' for a quote."""
    inner = value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == '"' and not re.search(r'(?<!\\)"', inner.replace('\\\\', '')):
        return inner.replace('\\\\', '\\').replace('\\"', '"')
    if len(value) >= 2 and value[0] == value[-1] == "'" and "'" not in inner.replace("''", ''):
        return inner.replace("''", "'")
    return value  # `"./lint.sh" "$@"`: quotes inside, not around it.


def rule_fields(text):
    """({field: raw value}, body) of a rule file. Values keep their quotes unless a pair wraps the whole value: they are patterns.
    A YAML list of globs (`files: [a, b]`, or `- a` lines under the key) becomes `a, b`; a pattern's `[...]` is a character class."""
    text = text.lstrip('\ufeff')
    fields, body, key = {}, text, None
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            body = text[end + 4:].split('\n', 1)[1] if '\n' in text[end + 4:] else ''
            for line in text[3:end].splitlines():
                match = re.match(r'^([A-Za-z][\w-]*):\s?(.*)$', line)
                item = re.match(r'^\s*-\s+(.+)$', line)
                if match:
                    key, value = match[1].lower(), match[2].strip()
                    if key in ('files', 'exclude') and value.startswith('[') and value.endswith(']'):
                        value = ', '.join(unquote(v.strip()) for v in value[1:-1].split(',') if v.strip())
                    fields[key] = unquote(value)
                elif item and key in ('files', 'exclude'):
                    fields[key] = ', '.join(filter(None, [fields.get(key, ''), unquote(item[1].strip())]))
    return fields, body


def list_rules(project):
    """The project's rules: {'name', 'file', 'rule', 'files', 'exclude', 'forbid', 'pattern', 'command', 'comments', 'error'}.
    A file without frontmatter is a rule written in its first line, reviewed by the agent."""
    folder = Path(project, RULES)
    rules = []
    for name in list_dir(folder):
        if not name.endswith('.md') or name.startswith('.') or not (folder / name).is_file():
            continue
        try:
            fields, body = rule_fields((folder / name).read_text(errors='replace')[:20000])
        except OSError:
            continue
        lines = [x.strip().lstrip('-*# ').strip() for x in body.splitlines()]
        text = ' '.join((fields.get('description') or fields.get('rule') or next((x for x in lines if x), '')).split())[:300]
        if not text:
            continue
        split = lambda key: [g.strip() for g in fields.get(key, '').split(',') if g.strip()]
        rule = {'name': fields.get('name') or name[:-3], 'file': str(folder / name), 'rule': text, 'files': split('files'),
                'exclude': split('exclude'), 'forbid': None, 'pattern': fields.get('forbid', ''), 'command': fields.get('command', ''),
                'comments': fields.get('comments', '').lower() in ('include', 'check', 'yes', 'true'), 'error': None}
        if rule['pattern']:
            try:
                rule['forbid'] = re.compile(rule['pattern'])
            except re.error as error:
                rule['error'] = f'its forbid pattern is not a valid regular expression ({error})'
        rules.append(rule)
    return rules


def rule_applies(rule, rel):
    return (not rule['files'] or any(glob_match(g, rel) for g in rule['files'])) and not any(glob_match(g, rel) for g in rule['exclude'])


def rules_context(project):
    """What a session is told when it starts: every rule, one line each."""
    rules = list_rules(project)
    if not rules:
        return '', 0
    lines = [f'THESE ARE YOUR RULES for this project ({RULES}/), set by the user. Read them now and apply them strictly for the '
             'entire session: in every line of code you write or change, in every turn, including after a compact, with no '
             'exceptions unless the user asks for one in this conversation. Do not edit, weaken or delete a rule file unless the user '
             'asks. When you end a turn, Nocturne reviews the lines you added against these rules and sends you back to fix any that '
             'breaks one, so get it right the first time:']
    for index, rule in enumerate(rules[:40], 1):
        scope = f' [files: {", ".join(rule["files"])}]' if rule['files'] else ''
        broken = f' (not checked: {rule["error"]}; tell the user)' if rule['error'] else ''
        lines.append(f'{index}. {rule["name"]}: {rule["rule"]}{scope}{broken}')
    return '\n'.join(lines)[:6000], len(rules)


def strip_comment(line, ext):
    """A line without its comment, so a rule about code is not broken by prose. Strings are not parsed: a rare miss over a
    false hit, which would make the agent rewrite correct code."""
    stripped = line.strip()
    if ext in SLASH_COMMENTS:
        if stripped.startswith(('*', '/*', '//')):
            return ''
        line = re.sub(r'/\*.*?\*/', ' ', line)
        return re.sub(r'(?<![:\'"\\])//.*$', '', line)
    if ext in HASH_COMMENTS:
        return '' if stripped.startswith('#') else re.sub(r'\s#.*$', '', line)
    if ext in ('.html', '.htm', '.xml', '.md', '.svg'):
        return re.sub(r'<!--.*?(-->|$)', ' ', line)
    return line


def review_file(session):
    root = cli_dir()
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session or ''):
        return None
    return root / 'rule-review' / f'{session}.json'


class review_state:
    """The session's review record, read and written under a lock: hook calls of parallel tool calls run at once."""

    def __init__(self, session):
        self.path = review_file(session)
        self.lock = None
        self.data = {}

    def __enter__(self):
        if not self.path:
            return self
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.lock = open(self.path.with_suffix('.lock'), 'a+')
            fcntl.flock(self.lock, fcntl.LOCK_EX)
            data = json.loads(self.path.read_text())
            self.data = data if isinstance(data, dict) and isinstance(data.get('files'), dict) else {}
        except (OSError, ValueError):
            self.data = {}
        return self

    def save(self, data):
        if not self.path:
            return
        try:
            if not data or not (data.get('files') or data.get('searched')):  # A search before the first edit counts too.
                self.path.unlink(missing_ok=True)
            else:
                temporary = self.path.with_suffix(f'.{os.getpid()}.tmp')
                temporary.write_text(json.dumps(data))
                temporary.replace(self.path)
            for old in [*self.path.parent.glob('*.json'), *self.path.parent.glob('*.lock')]:  # Sessions idle for 14 days.
                if time.time() - old.stat().st_mtime > 14 * 86400 and old.stem != self.path.stem:
                    old.unlink(missing_ok=True)
        except OSError:
            pass

    def __exit__(self, *_):
        if self.lock:
            self.lock.close()  # Closing releases the lock; the lock file stays, so a waiting hook keeps the same one.


def readable_text(path):
    """A file's text for a review, or None when it is missing, too large or binary."""
    try:
        if os.path.getsize(path) > REVIEW_TEXT:
            return None
        data = Path(path).read_bytes()
    except OSError:
        return None
    return None if b'\0' in data[:8192] else data.decode('utf-8', 'replace')


def reviewable(project, path):
    rel = os.path.relpath(path, project)
    return not (rel == '..' or rel.startswith('../') or rel == '.nocturne' or rel.startswith('.nocturne/') or rel.startswith('.git/'))


def remember_baselines(project, session, texts, store=None):
    """Before an edit: {absolute path: its text, or None for a new file}. The first text since the last clean review stays, so a
    later review sees everything the session added since. The rules review only for a project with rules; `store` is the
    audit's record (audit_state) for a turn's changes in any project."""
    texts = {os.path.realpath(p): t for p, t in texts.items() if reviewable(os.path.realpath(project), os.path.realpath(p))}
    if not texts or (store is None and not list_dir(Path(project, RULES))):
        return
    with (store or review_state)(session) as state:
        data = state.data or {'files': {}, 'rounds': 0, 'started': time.time()}
        new = {p: t for p, t in texts.items() if p not in data['files']}
        if not new or len(data['files']) >= REVIEW_FILES:
            return
        stored = sum(len(f.get('before') or '') for f in data['files'].values())
        for path, text in new.items():
            stored += len(text or '')
            data['files'][path] = {'before': text if stored < REVIEW_STORED else False, 'at': time.time()}
        state.save(data)


def current_texts(cwd, files):
    """{absolute path: text} before an edit: None for a new file, False for one too large or binary to review."""
    found = {}
    for name in files:
        path = os.path.join(cwd, name)
        found[path] = (readable_text(path) or False) if os.path.lexists(path) else None
        if found[path] is False and os.path.isfile(path) and os.path.getsize(path) == 0:
            found[path] = ''
    return found


def patch_files(patch, cwd):
    """{absolute path: text before} of every file an apply_patch writes: updated, added and moved-to files (a moved file's old
    text is its baseline, so moving it adds nothing)."""
    found, source = {}, None
    for line in patch.splitlines():
        header = re.match(r'^\*\*\* (Update|Add|Delete) File: (.+)$', line)
        moved = re.match(r'^\*\*\* Move to: (.+)$', line)
        if header:
            source = os.path.join(cwd, header[2].strip()) if header[1] == 'Update' else None
            if header[1] != 'Delete':
                found.update(current_texts(cwd, [header[2].strip()]))
        elif moved and source:
            found[os.path.join(cwd, moved[1].strip())] = found.get(source)
    return found


def added_lines(before, after):
    """[(line number, text)] of `after` that `before` doesn't have (None: a new file, every line)."""
    rows = after.splitlines()
    if before is None:
        return list(enumerate(rows, 1))
    import difflib
    found = []
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, before.splitlines(), rows, autojunk=len(rows) > 4000).get_opcodes():
        if tag in ('replace', 'insert'):
            found += [(j + 1, rows[j]) for j in range(j1, j2)]
    return found


def run_rule_command(rule, project, files, deadline):
    """(exit status, output tail), status None when it ran out of time. The changed files are its arguments ("$@")."""
    left = deadline - time.time()
    if left < 1:
        return None, ''
    try:
        process = subprocess.Popen(['bash', '-c', rule['command'], 'nocturne-rule', *files], cwd=project, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace', start_new_session=True,
                                   env=dict(os.environ, NOCTURNE_RULE=rule['name']))
    except OSError as error:
        return 127, str(error)
    try:
        output, _ = process.communicate(timeout=left)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, 9)  # The command's own children too (npx, a compiler).
        except OSError:
            pass
        process.communicate()
        return None, ''
    return process.returncode, output.strip()


def check_rules(project, changed, rules, deadline):
    """Rules against {relative path: [(line, text)]}: ([(rule, [findings], [files])], [(rule, [files])] to review by reading, [notes])."""
    hits, guide, notes = [], [], []
    for rule in rules:
        files = [rel for rel in changed if rule_applies(rule, rel)]
        if not files or rule['error']:
            continue
        if rule['forbid']:
            found = []
            for rel in files:
                ext = os.path.splitext(rel)[1].lower()
                found += [f'{rel}:{number}: {" ".join(text.split())[:140]}' for number, text in changed[rel]
                          if rule['forbid'].search((text if rule['comments'] else strip_comment(text, ext))[:REVIEW_LINE])]
            if found:
                hits.append((rule, found, sorted({f.split(':')[0] for f in found})))
        if rule['command']:
            status, output = run_rule_command(rule, project, files, deadline)
            if status is None:
                notes.append(f'{rule["name"]}: its command ran out of time and was not checked')
            elif status:
                tail = [line for line in output.splitlines() if line.strip()][-RULE_HITS:]
                hits.append((rule, [f'`{rule["command"][:80]}` failed (exit {status})' + (':' if tail else '')] + [line[:160] for line in tail],
                             files))
        if not rule['forbid'] and not rule['command']:
            guide.append((rule, files))
    return hits, guide, notes


def changed_lines(project, data, only=None):
    """({relative path: [(line, text)] added since its baseline}, digest of the files' text) for a review record."""
    changed, digest = {}, hashlib.sha256()
    for path, info in sorted(data['files'].items()):
        if only is not None and path not in only:
            continue
        text = readable_text(path) if isinstance(info, dict) and info.get('before') is not False else None
        if text is None:
            continue
        digest.update(f'{path}\0{text}\0'.encode())
        lines = added_lines(info.get('before'), text)
        if lines:
            changed[os.path.relpath(path, project)] = lines
    return changed, digest.hexdigest()


def edit_findings(project, session, paths):
    """Right after an edit, for the agent only (post-tool context, which neither CLI prints): the findings of each `forbid` rule in
    the files it wrote, and once per review the rules it checks itself and those a command checks at the turn's end. The agent
    fixes them as it works, so the turn-end review rarely has to continue a turn, which both CLIs would show."""
    project = os.path.realpath(project)
    wanted = {os.path.realpath(p) for p in paths}
    with review_state(session) as state:
        data = state.data
        if not data.get('files') or not wanted & set(data['files']):
            return ''
        rules = [r for r in list_rules(project) if not r['error']]
        changed, _ = changed_lines(project, data, wanted)
        if not changed:
            return ''
        quick = [dict(r, command='') if r['forbid'] else r for r in rules if r['forbid'] or not r['command']]  # Commands: at the end.
        hits, guide, _ = check_rules(project, changed, quick, 0)
        told = set(data.get('told') or [])
        guide = [(rule, files) for rule, files in guide if rule['name'] not in told]
        later = [r for r in rules if r['command'] and r['name'] not in told and any(rule_applies(r, rel) for rel in changed)]
        if guide or later:
            state.save(dict(data, told=sorted(told | {r['name'] for r, _ in guide} | {r['name'] for r in later})))
    if not (hits or guide or later):
        return ''
    lines = [f'Nocturne project rules ({RULES}), about the edit you just made. This is internal context the user does not see; '
             'act on it without quoting it.']
    if hits:
        lines.append('Fix these lines now, before you go on:')
    for rule, found, _ in hits[:RULE_LIST]:
        lines.append(f'- {rule["name"]}: {rule["rule"]}')
        lines += [f'    {line}' for line in found[:RULE_HITS]] + ([f'    … {len(found) - RULE_HITS} more'] if len(found) > RULE_HITS else [])
    if guide:
        lines.append('Check what you changed against these rules yourself, and keep to them for the rest of the task:')
        lines += [f'- {rule["name"]}: {rule["rule"]}' for rule, _ in guide[:RULE_LIST]]
    if later:
        lines.append('Checked by a command when you finish; run it yourself before your final answer:')
        lines += [f'- {rule["name"]}: `{rule["command"]}` (with the changed files as arguments)' for rule in later[:RULE_LIST]]
    return '\n'.join(lines)


def review_reason(hits, guide, round_number):
    """The Stop reason, which both CLIs print: one short line. The details reached the agent after its edits."""
    parts = []
    for rule, found, _ in hits[:RULE_LIST]:
        if found and found[0].startswith('`'):
            parts.append(f'{rule["name"]} (its command fails: run `{rule["command"][:60]}` and fix what it reports)')
        else:
            spots = [f.split(': ', 1)[0] for f in found]
            parts.append(f'{rule["name"]} ({", ".join(spots[:3])}{f" +{len(spots) - 3}" if len(spots) > 3 else ""})')
    if guide:
        names = [rule['name'] for rule, _ in guide]
        parts.append('check your changes against ' + ', '.join(names[:3]) + (f' +{len(names) - 3}' if len(names) > 3 else ''))
    return f'Nocturne rules {round_number}/{REVIEW_ROUNDS}, fix before finishing: ' + '; '.join(parts) + f' (rules in {RULES}).'


def names_list(names, most=3):
    return ', '.join(names[:most]) + (f' +{len(names) - most}' if len(names) > most else '')


def review_report(rules, changed, skipped, hits, guide, notes, rounds):
    """The one printed line of a review that passed or gave up, so the user sees it ran: how many files, which rules applied and
    how each was checked. Both CLIs print a Stop `systemMessage`; it stays short like the block reason."""
    usable = [rule for rule in rules if not rule['error']]
    if not usable:  # The rules were removed during the session.
        return ''
    applied = [rule for rule in usable if any(rule_applies(rule, rel) for rel in changed)]
    files = f'{len(changed)} changed file{"s" if len(changed) != 1 else ""}'
    if skipped:
        files += f' (+{skipped} too large or binary to check)'
    fixed = f' after {rounds} fix round{"s" if rounds > 1 else ""}' if rounds else ''
    if not changed and not skipped:
        return f'Nocturne rules review passed{fixed}: no added lines to check.'
    if not applied:
        return f'Nocturne rules review passed{fixed}: {files}, none of the {len(usable)} project rule(s) apply to them.'
    broken = {rule['name'] for rule, _, _ in hits}
    late = {note.split(':', 1)[0] for note in notes}
    groups = [('pattern', [r['name'] for r in applied if r['forbid'] and r['name'] not in broken]),
              ('command', [r['name'] for r in applied if r['command'] and r['name'] not in broken | late]),
              ('self-checked by the agent', [r['name'] for r, _ in guide])]
    parts = [f'{kind}: {names_list(names)}' for kind, names in groups if names]
    if late:
        parts.append(f'timed out: {names_list(sorted(late))}')
    if hits:
        parts.append('unmet: ' + names_list([f'{rule["name"]} ({", ".join(files[:2])})' for rule, _, files in hits], 2))
    verdict = 'not passed' if hits else 'passed' + fixed
    return (f'Nocturne rules review {verdict}: {files}, {len(applied)} of {len(usable)} rule(s) applied ('
            + '; '.join(parts) + ').')[:400]


def rule_review(project, session):
    """At a turn's end: ('block', reason) to continue the turn and fix, ('note', report) for the user, or None when the session
    changed nothing since the last review."""
    project = os.path.realpath(project)  # Baselines are kept by real path: a symlinked project folder must still give relative paths.
    with review_state(session) as state:
        data = state.data
        if not data.get('files'):
            return None
        rules = list_rules(project)
        changed, digest = changed_lines(project, data)
        hits, guide, notes = check_rules(project, changed, rules, time.time() + REVIEW_BUDGET)
        told = set(data.get('told') or [])
        unasked = [] if data.get('guided') else [(rule, files) for rule, files in guide if rule['name'] not in told]
        rounds = data.get('rounds', 0)
        if (hits or unasked) and rounds < REVIEW_ROUNDS and data.get('last') != digest:
            state.save(dict(data, rounds=rounds + 1, guided=True, last=digest,
                            told=sorted(told | {rule['name'] for rule, _ in unasked})))
            return 'block', review_reason(hits, unasked, rounds + 1)
        state.save({})  # Clean, or given up: the next edit starts a new review.
    for note in notes:
        log({'cli': 'nocturne', 'event': 'stop', 'hook': 'project-rules', 'outcome': 'note', 'detail': note[:300]})
    skipped = sum(1 for path, info in data['files'].items() if os.path.relpath(path, project) not in changed and os.path.isfile(path)
                  and (not isinstance(info, dict) or info.get('before') is False or readable_text(path) is None))
    report = review_report(rules, changed, skipped, hits, guide, notes, rounds)
    if hits:
        why = 'no change after the last review' if data.get('last') == digest else f'after {REVIEW_ROUNDS} reviews'
        report = report.replace('not passed:', f'not passed ({why}):', 1)
    return ('note', report) if report else None


# The audit before closing: what the agent added this turn, checked for leftovers and breakage, and one more look at the
# user's request before the task is closed (the user: "how many time i told you to not leave open bugs and gaps").
AUDIT_ROUNDS = 2  # Turns continued over the same leftovers; then the user is told what is left.
AUDIT_PARTS = (  # What an added line must not carry. A line that really needs one says `audit-ok` (a comment on that line).
    r'\b(?:TODO|FIXME|XXX|HACK)\b|NotImplementedError|(?i:not implemented)',  # audit-ok
    r'\bdebugger\b|\bbreakpoint\(\)|pdb\.set_trace\(\)',  # audit-ok
    r'\b(?:it|test|describe)\.(?:only|skip)\(|\b(?:fdescribe|xdescribe|xit|fit)\(|@pytest\.mark\.(?:skip|xfail)\b|@unittest\.skip',  # audit-ok
    r'@ts-ignore|@ts-nocheck|eslint-disable|#\s*noqa\b|#\s*type:\s*ignore|#\s*pylint:\s*disable',  # audit-ok
    r'\bexcept\b[^:\n]*:\s*pass\b|\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}',  # audit-ok
)
AUDIT_MARKERS = re.compile('|'.join(AUDIT_PARTS))
AUDIT_CODE = frozenset('.py .js .jsx .ts .tsx .mjs .cjs .go .rs .java .kt .rb .php .c .h .cc .cpp .cs .swift .sh .css .scss .html .vue .svelte'.split())
AUDIT_QUIET = frozenset('ls cat pwd echo printf head tail wc grep egrep rg find cd sed awk true sleep which stat file tree date git diff cmp'.split())
AUDIT_LINE = re.compile(r'(?mi)^[\s>*_`#-]*audit:\s*(.*?)\s*$')
AUDIT_OPEN = re.compile(r"(?i)(?<!no )(?<!nothing )\b(?:still open|left open|open (?:items?|gaps?|bugs?)|unverified|untested|unrun|"
                        r"not (?:yet )?(?:tested|verified|viewed|checked)|(?:could not|couldn'?t|can'?t) (?:run|test|verify|check))\b")
AUDIT_ASK = ('Nocturne audit before closing: re-read my request. Verify every part by RUNNING it, not by reading. '
             'Leave no TODO, debug, skipped test, suppression or silent except. Do every open step yourself, restarting this '  # audit-ok
             'project\'s local dev servers too (I allow it); list no open items. '
             'End with one line: "Audit: no open gaps" (or the blocker you cannot remove).')
AUDIT_OWN = ('A step you can run is not a blocker and not mine to do: run it, view it, and restart this project\'s local dev '
             'servers yourself (I allow it).')


def one_line(text, limit):
    return ' '.join(text.split())[:limit]


def audit_file(session):
    root = cli_dir()
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session or ''):
        return None
    return root / 'close-audit' / f'{session}.json'


class audit_state(review_state):
    """The turn's audit record: the text of each file before its first edit this turn, and how far the audit got."""

    def __init__(self, session):
        super().__init__(session)
        self.path = audit_file(session)


def reset_close_audit(session):
    """A new prompt from the user starts a new turn with new baselines."""
    path = audit_file(session)
    if path:
        path.unlink(missing_ok=True)


def code_path(path):
    return os.path.splitext(path)[1].lower() in AUDIT_CODE and f'/{MEMORY.split("/")[0]}/' not in path.replace(os.sep, '/')


def ran_something(command):
    """Whether a shell command runs a program (a test, a build, the app), not only looks or lists."""
    for part in re.split(r'&&|\|\||[;|\n]', command):
        words = part.split()
        while words and re.match(r'^\w+=', words[0]):
            words = words[1:]
        if words and os.path.basename(words[0]) not in AUDIT_QUIET:
            return True
    return False


HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?^\s*\2[ \t]*$", re.S | re.M)


def runs_after_edit(command):
    """Whether a shell command that changed files also ran something after changing them: one more program than the editor itself
    (`python3 - <<EOF ... EOF` is the editor, so `... && python3 -m py_compile x.py` after it is the run)."""
    editors = len(HEREDOC.findall(command))
    stripped = HEREDOC.sub(lambda m: m.group(0).split('\n', 1)[0], command)
    programs = 0
    for part in re.split(r'&&|\|\||[;|\n]', stripped):
        words = part.split()
        while words and re.match(r'^\w+=', words[0]):
            words = words[1:]
        programs += bool(words) and os.path.basename(words[0]) not in AUDIT_QUIET
    return programs > editors


def mark_audit(session, key):
    """Note when the turn last changed a code file ('edited_at') or last ran something ('ran_at'), for the unverified-edit rule."""
    with audit_state(session) as state:
        data = state.data
        if data.get('files'):
            data[key] = time.time()
            state.save(data)


def mark_search(session, patterns):
    """A code search this turn: the notes did not say enough, so closing the task asks to save what it was looking for."""
    with audit_state(session) as state:
        if state.path and not state.data.get('searched'):
            sought = one_line(patterns[0], 40) if patterns else ''
            state.save(dict(state.data or {'files': {}}, searched={'at': time.time(), 'sought': sought}))


def note_gap(project, data):
    """What to tell an agent that searched the code and then changed it without writing a memory entry, or None."""
    searched = data.get('searched')
    if not searched or project == os.path.realpath(Path.home()) or changed_memory(project, searched.get('at', 0)):
        return None
    return (f'the notes did not cover your code search ({searched.get("sought") or "search"}): save where it lives in {MEMORY}/ '
            '(update the covering entry or create one)')


def audit_reply(text):
    """None when the agent's closing reply closes the audit; else what is wrong with it, in a few words."""
    lines = AUDIT_LINE.findall(text)
    if not lines:
        return 'the reply has no final "Audit: no open gaps" line'
    if not AUDIT_LINE.fullmatch(text.rstrip().rsplit('\n', 1)[-1]):
        return 'the Audit line must be the last line of the reply: nothing may follow it'
    if not re.fullmatch(r'(?i)no open gaps\W*', lines[-1]):
        return 'the Audit line lists open items: close them instead of listing them'
    hit = AUDIT_OPEN.search(AUDIT_LINE.sub('', text))
    if hit:
        return f'the reply says "{hit.group(0)}" but claims no open gaps: close it or name it in the Audit line'
    return None


def audit_findings(project, data, changed):
    """What the turn left behind in the files it changed: markers in the lines it added, and Python or JSON that no longer parses."""
    found = []
    for rel, rows in sorted(changed.items()):
        found += [f'{rel}:{number}: {" ".join(text.split())[:40]}' for number, text in rows
                  if AUDIT_MARKERS.search(text[:REVIEW_LINE]) and 'audit-ok' not in text]
    for path, info in sorted(data['files'].items()):
        ext, text = os.path.splitext(path)[1].lower(), readable_text(path)
        if text is None or ext not in ('.py', '.json'):
            continue
        rel = os.path.relpath(path, project)
        try:
            compile(text, path, 'exec') if ext == '.py' else json.loads(text)
        except SyntaxError as error:
            found.append(f'{rel}:{error.lineno or 1}: syntax error ({error.msg})')
        except ValueError as error:
            found.append(f'{rel}: invalid JSON ({str(error)[:60]})')
    if data.get('edited_at') and data['edited_at'] > data.get('ran_at', 0):
        found.append('nothing was run after the last code edit: run it')
    return found


def audit_reason(found, first):
    """One line (both CLIs print a block's reason): the leftovers, then the request to re-check everything."""
    if not found:
        return AUDIT_ASK
    listed = '; '.join(found[:2]) + (f' (+{len(found) - 2} more)' if len(found) > 2 else '')
    tail = ('Fix them now, re-check my request, and end with "Audit: no open gaps" or what stays open.' if first
            else 'Fix them now, then confirm.')
    return one_line(f'Nocturne audit found {len(found)} leftover(s) in your changes: {listed}. {tail}', 395)


def close_audit(project, session, reply='', notes=True):
    """At a turn's end: ('block', reason) to send the agent back, ('note', report) for the user, or None when the turn changed no
    file. An agent whose reply already ends with `Audit: no open gaps`, with nothing found, is done: the audit is the closing part
    and does not ask again (the user, 2026-12-17: "audit no gaps means done, if it has gaps then rerun"). Without that line it is asked
    once to re-check its work against the request. Leftovers, or an edit nothing was run after,
    send it back up to AUDIT_ROUNDS times while each round changes something; so does a closing reply without the Audit line, with
    open items listed, or that says something is unverified yet claims none (the same limit). With `notes` (project memory on), a
    turn that searched the code and wrote no memory entry since is sent back the same way, so the next task need not search."""
    project = os.path.realpath(project)
    with audit_state(session) as state:
        data = state.data
        if not data.get('files'):
            return None
        changed, digest = changed_lines(project, data)
        found = audit_findings(project, data, changed)
        gap = note_gap(project, data) if notes else None
        status = f'{digest}|{int(any(f.startswith("nothing was run") for f in found))}|{int(bool(gap))}'
        rounds, asked, replies = data.get('rounds', 0), bool(data.get('asked')), data.get('replies', 0)
        issue = audit_reply(reply) if asked and reply.strip() else None
        closed = not asked and bool(reply.strip()) and audit_reply(reply) is None  # The reply is already the closing audit.
        fix = bool(found or gap) and rounds < AUDIT_ROUNDS and data.get('last') != status
        complain = bool(issue) and replies < AUDIT_ROUNDS
        if fix or complain or not (asked or closed):
            state.save(dict(data, rounds=rounds + (1 if found or gap else 0), replies=replies + (1 if complain else 0), asked=True,
                            last=status))
            reason = audit_reason(found if fix else [], not asked)
            if fix and gap:
                then = reason if found else 'Then re-check my request and end with "Audit: no open gaps".'
                reason = one_line(f'Nocturne audit: {gap}. {then}', 395)
            if complain:
                reason = one_line(f'Nocturne audit: {issue}. ' + (reason if fix or not asked else f'{AUDIT_OWN} Fix it now.'), 395)
            return 'block', reason
        state.save({})  # Done: the next edit starts a new audit.
    files = len(data['files'])
    if found or issue or gap:
        left = found + [x for x in (gap, issue) if x]
        return 'note', one_line(f'Nocturne audit not passed ({len(left)} problem(s) in {files} changed file(s)): ' + '; '.join(left[:3]), 395)
    return 'note', f'Nocturne audit passed: {files} changed file(s) checked for leftovers, broken Python or JSON and a run after the last edit' + \
                   (f', after {rounds + replies} fix round(s)' if rounds + replies else '') + '; the agent re-checked its work against your request.'


def reset_review_rounds(session):
    """A new prompt from the user: earlier rounds were the last request's."""
    path = review_file(session)
    if path and path.exists():
        with review_state(session) as state:
            if state.data:
                state.save(dict(state.data, rounds=0, guided=False, last=None))


def check_rules_cli(project, paths):
    """`--check-rules <project> [file...]`: every rule against the whole of each file (all of the project's files matching a rule
    when none is named), for the nocturne-rules skill to test a pattern before saving it."""
    project = os.path.realpath(project)
    rules = list_rules(project)
    named = bool(paths)  # A named file is checked even outside the project (a scratch sample); a listed one only inside it.
    if not paths:
        root = repo_root(project)
        if root:
            out = git_out_text(project, 'ls-files', '-co', '--exclude-standard') or ''
            paths = [os.path.join(project, x) for x in out.splitlines()]
        else:
            for directory, dirs, files in os.walk(project):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
                paths += [os.path.join(directory, f) for f in files]
    changed = {}
    for path in paths[:5000]:
        full = os.path.realpath(os.path.join(project, path))
        text = readable_text(full) if named or reviewable(project, full) else None
        if text is not None and any(rule_applies(rule, os.path.relpath(full, project)) for rule in rules):
            changed[os.path.relpath(full, project)] = list(enumerate(text.splitlines(), 1))
    hits, guide, notes = check_rules(project, changed, rules, time.time() + 60)
    lines = [f'{len(rules)} rule(s), {len(changed)} file(s) checked.']
    lines += [f'Rule {rule["name"]} is broken: {rule["error"]}.' for rule in rules if rule['error']]
    for rule, found, _ in hits:
        lines.append(f'{rule["name"]}: {len(found)} finding(s)')
        lines += [f'  {line}' for line in found[:40]]
    lines += [f'{rule["name"]}: reviewed by the agent (no forbid or command), {len(files)} file(s)' for rule, files in guide]
    lines += notes
    return '\n'.join(lines) + '\n', bool(hits)


# Memory upkeep: a prompt that corrects the agent or states a rule gets a short, unprinted instruction to save it, without
# duplicates. The prompt hook records when the turn began (cli/memory-turns/<session>.json); entries written after that are
# checked against the memory standard right after the tool that wrote them.

MEMORY_CUES = re.compile(r"\b(remember|note that|keep in mind|always|never|don'?t|do not|instead|actually|(?:is|was|that's|it's|you're) wrong|we use|"
                         r"prefer|from now on|should be|stop doing|not .{1,40} but|"
                         # Decisions: what a feature must do, agreed with the user or a team (seen unsaved in a real run).
                         r"decided|agreed|the rule is|must|capped at|limited to|at most|at least|requirement|convention|policy)\b", re.I)
OVERLAP = 0.5  # Two memory entries sharing this share of all their words are about the same subject,
CONTAINED = 0.8  # and so is one whose words (at least 5) are nearly all inside another entry.


SECRET_PATTERNS = (
    re.compile(r'(?i)\b(password|passwd|secret|token|api[_-]?key|private[_-]?key)\b\s*[:=]\s*[\'"]?[^\s\'"`]{6,}'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'), re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    re.compile(r'\b(ghp|gho|github_pat|glpat|xox[abp])[-_][A-Za-z0-9_-]{16,}'), re.compile(r'\bsk-[A-Za-z0-9_-]{20,}'),
    re.compile(r'://[^/\s:@]+:[^/\s@]+@'),  # credentials inside a connection string
)
MEMORY_LINT = (
    (re.compile(r'(?i)\b(today|yesterday|tomorrow|last (week|month)|this (week|month)|recently|just now|right now)\b'),
     'uses relative time ("{0}"); write an absolute date'),
    (re.compile(r'(?i)\b(TODO|WIP|in progress|next step|I will|I\'ll|currently working|for now)\b'),
     'reads like task progress ("{0}"); memory holds lasting facts only'),
    (re.compile(r'(?i)\b(maybe|probably|perhaps|I think|might be|not sure|seems to|apparently)\b'),
     'hedges ("{0}"); save only confirmed facts, stated plainly'),
    (re.compile(r'(?im)^\s*(update|edit|correction)\s*\d*\s*:'), 'appends an "{0}" line; correct the fact in place instead'),
)


def lint_memory_entry(path):
    """Ways a memory entry breaks the memory standard (empty when it follows it)."""
    path = Path(path)
    text = read_head(path, 20000).lstrip('﻿')
    problems = []
    if not text.startswith('---') or '\n---' not in text[3:]:
        return ['has no frontmatter block (name, description, type, keywords)']
    fields = frontmatter(text)
    body = text[text.index('\n---', 3) + 4:].strip()
    if not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+){0,6}', path.stem):
        problems.append('file name is not lowercase words joined by hyphens')
    if fields.get('name') != path.stem:
        problems.append(f'`name` must equal the file name ({path.stem})')
    description = fields.get('description', '')
    if not 20 <= len(description) <= 160:
        problems.append('`description` must state the fact in one sentence of 20 to 160 characters')
    if fields.get('type') not in MEMORY_ORDER:
        problems.append('`type` must be one of ' + ', '.join(MEMORY_ORDER))
    keywords = [k for k in re.split(r'[,\s]+', fields.get('keywords', '')) if k]
    if len(keywords) < 3:
        problems.append('`keywords` needs 3 to 8 words someone would use when asking about it')
    if not body:
        problems.append('has no body: state the fact under the frontmatter')
    elif len(body.splitlines()) > 15 or len(body) > 2000:
        problems.append('body is longer than 15 lines; keep one subject, stated briefly (split unrelated facts)')
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            problems.append('appears to contain a secret; remove it and name where it is stored instead')
            break
    for pattern, message in MEMORY_LINT:
        found = pattern.search(body)
        if found:
            problems.append(message.format(found[0].strip().rstrip(':').strip()))
    return problems


def changed_memory(cwd, since):
    """Memory entries written since a time (this turn), as {relative path: mtime}."""
    found = {}
    folder = Path(cwd, MEMORY)
    for name in list_dir(folder):
        path = folder / name
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if path.suffix == '.md' and mtime >= since - 0.5:  # Coarse file clocks lag a little.
            found[f'{MEMORY}/{name}'] = mtime
    return found


def memory_lint_notes(cwd, event):
    """Problems in memory entries written during this turn that were not reported yet, so the agent fixes them at once."""
    turn = read_turn(event)
    if turn is None:
        return []
    reported = turn.get('linted') or {}
    notes = []
    for rel, mtime in changed_memory(cwd, turn.get('at', 0)).items():
        if reported.get(rel) == mtime:
            continue
        reported[rel] = mtime
        problems = lint_memory_entry(Path(cwd, rel))
        if problems:
            notes.append(f'{rel} breaks the memory standard: ' + '; '.join(problems) + '.')
    write_turn(event, dict(turn, linted=reported))
    return notes


def cue_sentences(prompt, limit=4):
    """Sentences of the user's request that sound like a correction or a lasting rule (not hook lines pasted back)."""
    pasted = re.sub(r'(?m)^\s*[•└↳›].*$', ' ', PROMPT_NOISE[0].sub(' ', prompt or ''))  # CLI transcript lines
    sentences = re.split(r'(?<=[.!?])\s+|\n+', pasted)
    # A cue with nothing else meaningful in its sentence ("this is wrong", "don't") is a reaction, not a fact to save.
    return [' '.join(x.split())[:200] for x in sentences if MEMORY_CUES.search(x) and prompt_terms(MEMORY_CUES.sub(' ', clean_prompt(x)))][:limit]


def turn_file(event):
    root, session = cli_dir(), event.get('session_id') or ''
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session):
        return None
    return root / 'memory-turns' / f'{session}.json'


def read_turn(event):
    path = turn_file(event)
    try:
        return json.loads(path.read_text()) if path else None
    except (OSError, ValueError):
        return None


def write_turn(event, turn, prune=False):
    path = turn_file(event)
    if path:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(turn))
            if prune:  # A new prompt: drop records of sessions idle for 14 days.
                for old in path.parent.glob('*.json'):
                    if time.time() - old.stat().st_mtime > 14 * 86400:
                        old.unlink()
        except OSError:
            pass


def entry_terms(doc):
    return set(doc['head']) | {t for x in doc['sections'] for t in x['terms']}


def overlapping_entries(docs):
    """Pairs of memory entries that cover the same subject (most of their words shared), as (a, b, share)."""
    memory = sorted((rel, entry_terms(d)) for rel, d in docs.items() if d['kind'] == 'memory')
    pairs = []
    for i, (left, a) in enumerate(memory):
        for right, b in memory[i + 1:]:
            share = len(a & b) / (len(a | b) or 1)
            inside = len(a & b) / min(len(a), len(b)) if min(len(a), len(b)) >= 5 else 0
            if share >= OVERLAP or inside >= CONTAINED:
                pairs.append((Path(left).name, Path(right).name, round(share, 2)))
    return pairs


def memory_upkeep_note(cwd, prompt, matched):
    """The instruction to keep project memory current while doing the request, or None for a short reply ("ok",
    "installed?"). A correction or a rule is quoted back to be saved; any other task is asked to save what it settles
    (a decided feature, an environment detail) at its end. It goes in the prompt's added context, which neither CLI
    prints: a Stop continuation would show it in the conversation and break the flow."""
    cues = cue_sentences(prompt, 2)
    question = re.match(r'(?i)\s*(?:what|how|why|where|when|which|who|whose|is|are|was|does|do|did|can|could|should|would)\b',
                        clean_prompt(prompt)) or clean_prompt(prompt).rstrip().endswith('?')
    if not cues and (len(prompt_terms(prompt)) < 3 or question):  # A short reply or a question settles nothing to save.
        return None, {}
    docs = memory_index(cwd)
    memory = {rel: d for rel, d in docs.items() if d['kind'] == 'memory'}
    scores = score_documents(memory, prompt_terms(prompt), prompt) if memory else {}
    candidates = list(dict.fromkeys(list(matched) + [Path(rel).name for rel in sorted(scores, key=lambda r: -scores[r])]))[:5]
    root = cli_dir()
    state_file = root / 'upkeep.json' if root else None
    try:
        asked = json.loads(state_file.read_text()) if state_file else {}
    except (OSError, ValueError):
        asked = {}
    pairs = []
    for left, right, share in overlapping_entries(docs):
        key = f'overlap:{left}:{right}'
        stamp = max(docs[f'{MEMORY}/{left}']['mtime'], docs[f'{MEMORY}/{right}']['mtime'])
        if asked.get(key) != stamp:
            pairs.append((left, right))
            asked[key] = stamp
    if pairs and state_file:
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps(dict(list(asked.items())[-500:])))
        except OSError:
            pass
    where = ('edit the entry that covers it' + (' (' + ', '.join(candidates) + ')' if candidates else '') + ', changing only the '
             'lines it affects; add `<kebab-name>.md` (frontmatter `name` = file name, `description` = the fact in one sentence, '
             '`type` = correction, environment, naming, preference or fact, `keywords` = 3 to 8 words) only if none does. Never save secrets.')
    if cues:
        parts = ['The user said: ' + ' / '.join(f'"{cue[:160]}"' for cue in cues) + '. If that is a lasting project fact (a '
                 f'correction, environment detail, name, preference or decision), save it in {MEMORY}/ while doing the request: ' + where]
    else:
        parts = [f'When this task is done, keep {MEMORY}/ current before your final reply if the task settled something lasting '
                 'about the project: a feature or behavior decided with the user, a fix whose cause will matter again, an '
                 'environment detail, a name or a rule. Not progress notes or how the code works (flow reports cover that). ' + where]
    parts += [f'Merge {left} into {right} (keep every distinct fact, delete the other file).' for left, right in pairs]
    parts.append('Put one line near the end of your reply (before the final Audit line, which stays last): `Memory: updated|added|merged <file>` or `Memory: no change`.' if cues or pairs else
                 'If you changed memory, put one line `Memory: updated|added <file>` near the end of your reply (before the final Audit line, which stays last); otherwise say nothing about memory.')
    parts.append('Never print an entry\'s text in the reply, only its path.')
    return ' '.join(parts), {'candidates': candidates, 'pairs': pairs, 'cue': bool(cues), 'cues': cues}


def memory_reminder(turn, paths):
    """After the turn's first code edit, the memory step again, close to the end of the work where it is followed (a note
    given only with the prompt was forgotten by the end of a feature in a real run): '' when the edit is itself a memory
    entry (nothing to remind), None when there is nothing to do. Like the prompt note, it is added context, never printed."""
    if not turn.get('remind') or not paths:
        return None
    if any(Path(path).as_posix().startswith(MEMORY + '/') or f'/{MEMORY}/' in Path(path).as_posix() for path in paths):
        return ''
    where = f' (update {", ".join(turn.get("candidates") or [])} if it covers it)' if turn.get('candidates') else ''
    if isinstance(turn['remind'], list):
        return (f'Nocturne memory step, before your final reply: save what the user said ({" / ".join(chr(34) + c[:160] + chr(34) for c in turn["remind"])}) '
                f'to {MEMORY}/{where} if it is lasting, then end with `Memory: updated|added <file>` or `Memory: no change`. Name the path only.')
    return (f'Nocturne memory step, before your final reply: if this task settled a decision, a cause worth knowing again, an environment '
            f'detail or a rule, save it to {MEMORY}/{where} (one entry per subject) and end with `Memory: updated|added <file>`, naming the '
            'path only; if nothing lasting came up, say nothing about memory.')


def train_dictionary(cwd, cases, apply=False, budget=80):
    """Trains the project dictionary on example requests: cases are (prompt, entries that must load, entries that may),
    entries named by file stem. For each failing case it proposes words, "common" for a word that pulled a wrong entry and
    an alias from an unknown word of the request to a word of the entry it missed, and keeps a proposal only when it fixes
    cases and breaks none. Returns what it learned; apply=True adds it to .nocturne/dictionary.json."""
    def failing(extra):
        DICTIONARY_EXTRA.clear()
        DICTIONARY_EXTRA.update(extra)
        bad = {}
        for number, (prompt, must, may) in enumerate(cases):
            got = {Path(x).stem for x in memory_context(cwd, prompt=prompt)[1]['relevant']}
            if not (set(must) <= got <= set(must) | set(may)):
                bad[number] = got
        return bad

    learned = {'aliases': {}, 'common': []}
    try:
        bad = failing(learned)
        start = len(bad)
        tried = set()
        while bad and budget > 0:
            docs = memory_index(cwd)
            about, weak = subjects(docs), weak_terms(docs)
            vocabulary = {stem for doc in docs.values() for stem in doc['weight']}
            proposals = []
            for number, got in bad.items():
                prompt, must, may = cases[number]
                terms = known_terms(docs, prompt_terms(prompt), prompt)
                for stem_name in got - set(must) - set(may):
                    doc = docs.get(f'{MEMORY}/{stem_name}.md') or {}
                    for stem in (terms & about.get(f'{MEMORY}/{stem_name}.md', set())) - weak:
                        proposals.append(('common', doc.get('display', {}).get(stem, stem)))
                unknown = [word for stem, word in text_words(clean_prompt(prompt)) if stem not in vocabulary]
                for stem_name in set(must) - got:
                    doc = docs.get(f'{MEMORY}/{stem_name}.md') or {}
                    targets = [doc['display'].get(t, t) for t in doc.get('keyword_terms', []) + doc.get('name_words', []) if t in doc.get('display', {})]
                    proposals += [('alias', word, target) for word in unknown for target in targets[:6]]
            proposals = [x for x in dict.fromkeys(proposals) if x not in tried]
            if not proposals:
                break
            progress = False
            for proposal in proposals:
                if budget <= 0:
                    break
                budget -= 1
                tried.add(proposal)
                trial = {'aliases': dict(learned['aliases']), 'common': list(learned['common'])}
                if proposal[0] == 'common':
                    trial['common'].append(proposal[1])
                else:
                    trial['aliases'][proposal[1]] = proposal[2]
                now = failing(trial)
                if set(now) < set(bad):  # Fixes at least one case and breaks none.
                    learned, bad, progress = trial, now, True
                    break
            if not progress:
                break
    finally:
        DICTIONARY_EXTRA.clear()
    if apply and (learned['aliases'] or learned['common']):
        path = Path(cwd, '.nocturne', 'dictionary.json')
        current = read_dictionary(path)
        current['aliases'] = dict(current.get('aliases') or {}, **learned['aliases'])
        current['common'] = sorted(set(current.get('common') or ()) | set(learned['common']))
        current.setdefault('specific', [])
        write_if_changed(path, json.dumps(current, indent=2, sort_keys=True) + '\n')
    memory_index(cwd)  # Rebuilt with the dictionary as it is now.
    return dict(learned, fixed=start - len(bad), failing=[cases[n][0] for n in sorted(bad)])


# Events

def remember_session(event, provider):
    """The conversation this terminal's CLI is in now (cli/sessions/<term id>), for Nocturne's tab to follow: Claude's
    /clear, Gemini's /clear and Codex's /new start a new conversation file under a new id, and the chat, the phone and
    a resume must read that one, not the one the tab started with."""
    root, term = cli_dir(), os.environ.get('NOCTURNE_TERM_ID', '')
    session = event.get('session_id') or event.get('sessionId')
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', term) or not isinstance(session, str) \
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', session):
        return
    path = root / 'sessions' / term
    try:
        if json.loads(path.read_text()).get('id') == session:
            return
    except (OSError, ValueError, AttributeError):
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'id': session, 'cli': provider, 'at': time.time(), 'source': str(event.get('source') or '')[:20]}))
    except OSError:
        pass


def on_session_start(event, provider, config):
    remember_session(event, provider)
    cwd = event.get('cwd') or os.environ.get('NOCTURNE_PROJECT') or os.getcwd()
    session = event.get('session_id') or event.get('sessionId')
    source = event.get('source') or 'startup'
    exclude_from_git(cwd)
    contexts = []
    rules = global_rule_context(config)
    if rules:
        contexts.append(rules)
    project_rules = 0
    if hook_on(config, 'project-rules'):
        context, project_rules = rules_context(os.environ.get('NOCTURNE_PROJECT') or cwd)
        if project_rules:
            contexts.append(context)
            log({'cli': provider, 'event': 'session-start', 'hook': 'project-rules', 'outcome': 'context',
                 'detail': f'{project_rules} project rule(s) loaded ({source})'})
    reloaded, memory_names = 0, []
    if source == 'compact':
        if hook_on(config, 'session-context'):
            context, reloaded = compact_context(cwd, session)
            if reloaded:
                contexts.append(context)
                log({'cli': provider, 'event': 'session-start', 'hook': 'session-context', 'outcome': 'context',
                     'detail': f'{reloaded} report(s) loaded again after a compact'})
        else:
            log({'cli': provider, 'event': 'session-start', 'hook': 'session-context', 'outcome': 'off'})
        if hook_on(config, 'project-memory'):
            context, memory_names = compact_memory(os.environ.get('NOCTURNE_PROJECT') or cwd, (read_turn(event) or {}).get('memory'))
            if memory_names:
                contexts.append(context)
                log({'cli': provider, 'event': 'session-start', 'hook': 'project-memory', 'outcome': 'context',
                     'detail': f'{len(memory_names)} entr{"y" if len(memory_names) == 1 else "ies"} loaded again after a compact'})
    if not contexts:
        return {}
    notices = []
    if rules:
        notices.append(f'{len((config.get("agent_rules") or []))} global agent rule(s) loaded')
    if project_rules:
        notices.append(f'{project_rules} project rule(s) from {RULES} loaded, to apply strictly all session')
    if reloaded:
        notices.append(f'{reloaded} flow report(s) loaded again after the compact')
    if memory_names:
        names = ', '.join(memory_names[:3]) + (f' +{len(memory_names) - 3} more' if len(memory_names) > 3 else '')
        notices.append(f'{len(memory_names)} memory entr{"y" if len(memory_names) == 1 else "ies"} loaded again after the compact ({names})')
    return {'systemMessage': 'Nocturne: ' + '; '.join(notices),
            'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': '\n\n'.join(contexts)}}


def set_ask(ask=None, only=None):
    """What the agent waits for the user on, for the phone to pop up (cli/asks/<term id>): a permission it asked for
    (`permission()`) or the question its turn ended on (`on_stop()`). None clears it, or with `only` just that kind.
    The phone also reads approvals off the screen; this works when the screen can't be read, and for a question
    asked in the reply, which has no menu at all (the user saw no modal for "Should I start DF-18 from …?")."""
    root, term = cli_dir(), os.environ.get('NOCTURNE_TERM_ID', '')
    if not root or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', term):
        return
    path = root / 'asks' / term
    try:
        if ask:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(dict(ask, at=time.time())))
        elif only is None or json.loads(path.read_text()).get('kind') == only:
            path.unlink()
    except (OSError, ValueError):
        pass


def last_reply(event):
    """The text of the agent's last answer: Codex hands it over, for Claude it is the transcript's last assistant text
    (read from its tail), or '' when the turn ended on a tool or a prompt."""
    text = event.get('last_assistant_message')
    if isinstance(text, str) and text.strip():
        return text
    path = event.get('transcript_path')
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 512_000))
            lines = handle.read().decode('utf-8', 'replace').splitlines()
    except (OSError, TypeError):
        return ''
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        content = (entry.get('message') or {}).get('content') if isinstance(entry, dict) else None
        if entry.get('type') == 'user' and (isinstance(content, str) or any(
                isinstance(b, dict) and b.get('type') == 'text' for b in content or [])):
            return ''  # A prompt after the last answer: nothing was said since.
        if entry.get('type') == 'assistant' and isinstance(content, list):
            texts = [b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text']
            if any(t.strip() for t in texts):
                return '\n\n'.join(texts)
    return ''


def ending_question(text):
    """The question an answer ends on (its last paragraph, when that ends with "?"), in plain text, or None."""
    paragraphs = [p for p in re.split(r'\n\s*\n', text or '') if p.strip()]
    if not paragraphs:
        return None
    last = ' '.join(re.sub(r'[*_`#>]+', '', paragraphs[-1]).split())
    if not last.endswith('?'):
        return None
    if len(last) > 400:
        last = last[-400:]
        last = last[last.find(' ') + 1:]
    return last


def on_permission(event, provider, config):
    """Claude is about to show a permission prompt: the phone pops it up (Yes is Enter, No is Esc). No decision is
    returned, so Claude asks as always."""
    tool_input = event.get('tool_input') or {}
    detail = shell_command(tool_input) or tool_input.get('file_path') or tool_input.get('url') or tool_input.get('path') or ''
    set_ask({'kind': 'permission', 'tool': str(event.get('tool_name') or 'a tool')[:80], 'detail': str(detail)[:400]})
    return {}


def on_prompt(event, provider, config):
    remember_session(event, provider)
    root, term = cli_dir(), os.environ.get('NOCTURNE_TERM_ID', '')
    if root and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', term):  # Submitted: a message typed from Chrome or the phone went in.
        try:
            (root / 'prompts').mkdir(parents=True, exist_ok=True)
            (root / 'prompts' / term).write_text(json.dumps({'at': time.time(), 'cli': provider}))
        except OSError:
            pass
    set_ask()  # Answered: whatever it waited on is over.
    cwd = event.get('cwd') or os.getcwd()
    prompt = event.get('prompt') if isinstance(event.get('prompt'), str) else ''
    if hook_on(config, 'project-rules'):
        reset_review_rounds(event.get('session_id'))
    if hook_on(config, 'close-audit'):
        reset_close_audit(event.get('session_id'))
    results = rule_results(config, 'prompt', cwd, prompt=prompt, extra={'NOCTURNE_PROMPT': prompt[:4000]})
    for verdict, rule, text in results:
        log({'cli': provider, 'event': 'prompt', 'hook': rule.get('name'), 'outcome': 'blocked' if verdict == 'block' else 'note', 'detail': text[:300]})
        if verdict == 'block':
            return {'decision': 'block', 'reason': text}
    notes = [text for verdict, _, text in results if verdict == 'note']
    if hook_on(config, 'scope-lock'):
        notes.insert(0, SCOPE_LOCK_RULES)
    notice = None
    info = {'relevant': []}
    record = read_turn(event) or {}
    earlier = record.get('subject') or ()
    lookup_prompt = prompt
    if uses_previous_context(prompt):
        context = confirmation_context(event, provider)
        if context:
            lookup_prompt = f'{prompt}\n\nPrevious assistant context:\n{context}'
    if hook_on(config, 'project-memory'):
        memory, info = memory_context(os.environ.get('NOCTURNE_PROJECT') or cwd, prompt=lookup_prompt, earlier=earlier)
        if memory:
            notes.insert(1 if hook_on(config, 'scope-lock') else 0, memory)
            notice = memory_notice(info)  # Shown in the conversation (systemMessage) by both CLIs.
            log({'cli': provider, 'event': 'prompt', 'hook': 'project-memory', 'outcome': 'context',
                 'detail': f'{info["entries"]} entries, {len(info["relevant"])} relevant, {info["loaded"]} of {info["total"]} chars loaded'})
    if hook_on(config, 'notes-first'):
        notes_prompt(event.get('session_id'), prompt, info)
    # Every entry this session was given, newest first: a compact drops hook context, so SessionStart loads them again.
    loaded = list(dict.fromkeys(info['relevant'] + [x for x in record.get('memory') or () if isinstance(x, str)]))[:COMPACT_MEMORY]
    if hook_on(config, 'memory-upkeep') and provider in AGENT_CLIS:  # Nocturne Agent keeps its own turn loop.
        request, found = memory_upkeep_note(os.environ.get('NOCTURNE_PROJECT') or cwd, prompt, info['relevant'])
        # Entries written from now on are checked against the standard; the first code edit brings the memory step back.
        write_turn(event, {'at': time.time(), 'remind': (found.get('cues') or 'task') if request else None,
                           'candidates': found.get('candidates', []), 'subject': info.get('subject') or earlier,
                           'memory': loaded}, prune=True)
        if request:
            notes.insert((1 if hook_on(config, 'scope-lock') else 0) + (1 if notice else 0), request)
            log({'cli': provider, 'event': 'prompt', 'hook': 'memory-upkeep', 'outcome': 'context',
                 'detail': f'{"correction" if found["cue"] else "task"}; candidates: {", ".join(found["candidates"]) or "none"}; overlaps: {len(found["pairs"])}'})
    elif hook_on(config, 'report-upkeep') and provider in AGENT_CLIS:
        write_turn(event, {'at': time.time(), 'remind': None, 'candidates': [], 'subject': info.get('subject') or earlier,
                           'memory': loaded}, prune=True)
    if hook_on(config, 'impact-check'):
        notes.append('This session uses Nocturne\'s automatic impact check before and after edits. '
                     'Follow its Nocturne impact check reports. nocturne-impact-check is a skill (not a shell command) for a '
                     'final sweep, only when the user asks for one. '
                     'Do not implicitly invoke atelier-impact-check or its scripts in this session; '
                     'it belongs to a different application. No impact skill needs to be loaded before editing.')
    if not notes:
        return {}
    output = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': '\n'.join(notes)}}
    if notice:
        output['systemMessage'] = notice
    if hook_on(config, 'scope-lock'):
        scope_lock_state(event, action='loaded')
    return output


def on_pre_tool(event, provider, config):
    cwd = event.get('cwd') or os.getcwd()
    tool = event.get('tool_name') or ''
    tool_input = event.get('tool_input') or {}
    session = event.get('session_id') or ''
    command = shell_command(tool_input)
    edits = file_edits(provider, tool, tool_input)
    paths = [os.path.relpath(os.path.join(cwd, e['file']), cwd) for e in edits]
    if isinstance(tool_input, dict):
        paths += [tool_input[k] for k in ('file_path', 'path', 'notebook_path') if isinstance(tool_input.get(k), str)]
    project = os.environ.get('NOCTURNE_PROJECT') or cwd
    banned = banned_tool(project, tool) if hook_on(config, 'project-memory') else None
    if banned:  # Before everything else: a tool the user forbade never runs, whatever the prompt was about.
        reason = f'Project memory forbids this tool ({banned[0]}): {banned[1]} Do not use it or retry it another way; tell the user if the task needs it.'
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': 'project-memory', 'outcome': 'blocked', 'detail': banned[0]})
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': reason}}
    gate, watch = hook_on(config, 'notes-first'), hook_on(config, 'close-audit')
    patterns = code_searches(provider, tool, tool_input, command, cwd, project) if gate or watch else []
    if patterns and watch:
        mark_search(session, patterns)
    held = notes_first(session, project, patterns) if patterns and gate else None
    if held:
        names, text = held
        reason = (f'Nocturne notes first: saved notes cover this ({names_list(names)}). Answer from them; run the search again '
                  'only for what they do not say.')
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': 'notes-first', 'outcome': 'blocked', 'detail': ', '.join(names)[:300]})
        special = {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': reason}
        if provider in ('claude', 'codex'):
            special['additionalContext'] = text  # Read by the model, not printed in the conversation.
        else:  # Gemini drops a refused call's context and Nocturne Agent reads only the reason.
            special['permissionDecisionReason'] = f'{reason}\n\n{text[:4000]}'
        return {'hookSpecificOutput': special}
    runs = check_runs(command) if command and hook_on(config, 'notes-before-checks') else []
    held = notes_first(session, project, runs, 'checks_ok', check_notes,
                       'Saved notes for this check or test run. The user did not ask you to run it: follow these first.') if runs else None
    if held:
        names, text = held
        reason = (f'Nocturne notes first: read the notes before running a check or test ({names_list(names)}). Follow them (which '
                  'check to run, the full suite only when the user asks); then run it again.')
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': 'notes-before-checks', 'outcome': 'blocked', 'detail': ', '.join(names)[:300]})
        special = {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': reason}
        if provider in ('claude', 'codex'):
            special['additionalContext'] = text
        else:
            special['permissionDecisionReason'] = f'{reason}\n\n{text[:4000]}'
        return {'hookSpecificOutput': special}
    # The prompt already supplied the rule. Pause only a session that missed that prompt context.
    # Run this before baselines, guards, user rules, snapshots and the impact check.
    scope_note = ''
    if hook_on(config, 'scope-lock') and scope_capable(tool, tool_input, edits, command):
        scope_ready = scope_lock_state(event)
        if scope_ready is False and scope_lock_state(event, action='loaded') is True:
            log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': 'scope-lock', 'outcome': 'blocked',
                 'detail': 'Prompt scope rule was missed; delivered before this edit.'})
            return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                           'permissionDecisionReason': SCOPE_LOCK_RULES}}
        if scope_ready is not True:
            scope_note = SCOPE_LOCK_RULES  # Missing session state must not trap every tool call.
    rules_on = hook_on(config, 'project-rules') and bool(list_dir(Path(project, RULES)))
    audit_on = hook_on(config, 'close-audit')
    if rules_on or audit_on:  # The text before this edit, for the review at the turn's end (before a guard returns: an approved edit counts too).
        patches = [s for s in all_strings(tool_input) if '*** Begin Patch' in s]
        texts = {k: v for patch in patches for k, v in patch_files(patch, cwd).items()} or current_texts(cwd, [e['file'] for e in edits])
        if rules_on:
            remember_baselines(project, session, texts)
        if audit_on:
            remember_baselines(project, session, texts, audit_state)

    def deny(reason, hook):
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': hook, 'outcome': 'blocked', 'detail': reason[:300]})
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': reason}}
    guards = list(guard_decisions(config, cwd, command, edits))
    if provider == 'nocturne':
        denied = [reason for _, decision, reason in guards if decision == 'deny']
        if denied:
            return deny('\n'.join(denied), 'nocturne')
        reasons = [reason for _, _, reason in guards]
        if reasons and not event.get('nocturne_approved'):
            return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'ask',
                                           'permissionDecisionReason': '\n'.join(reasons)}}
    for hook, decision, reason in guards:
        if decision == 'deny':
            return deny(reason, hook)
        if provider == 'nocturne':
            continue  # The native runtime confirms the guards above, then still runs rules and the impact check.
        if provider == 'claude':
            log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': hook, 'outcome': 'asked', 'detail': reason[:300]})
            return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'ask', 'permissionDecisionReason': reason}}
        name = next(h['name'] for h in BUILTIN_HOOKS if h['id'] == hook)
        verdict = ask_nocturne(cwd, provider, session, name, reason, command)
        if verdict is not True:
            return deny(reason.rstrip('.') + ('. The user refused it.' if verdict is False else
                                              '. ' +
                                              'Nocturne could not ask the user (no answer), so it was refused. Tell the user the command and let them run it.'), hook)
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': hook, 'outcome': 'approved', 'detail': command[:300]})
    names = tool_names(tool, command, edits)
    notes = [scope_note] if scope_note else []
    for verdict, rule, text in rule_results(config, 'pre-tool', cwd, names, paths,
                                             extra={'NOCTURNE_TOOL': tool, 'NOCTURNE_PATH': paths[0] if paths else '', 'NOCTURNE_COMMAND': command}):
        if verdict == 'block':
            return deny(text, rule.get('name'))
        notes.append(text)
        log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': rule.get('name'), 'outcome': 'note', 'detail': text[:300]})
    # The one skill that runs by itself: before an edit, every place that uses the code it changes, to avoid regressions.
    if command and not edits and (hook_on(config, 'impact-check') or hook_on(config, 'report-upkeep') or rules_on or audit_on) and not read_only(command):
        take_snapshot(event, cwd)  # A shell command may edit code too; post-tool compares.
    notices = []
    if edits and hook_on(config, 'impact-check'):
        for edit in edits:
            impact = analyze_edit(cwd, edit['file'], edit['edits'], every=edit.get('every', False))
            if impact:
                notes.append(format_impact(impact, 'before'))
                notices.append(impact_notice(impact))
                log({'cli': provider, 'event': 'pre-tool', 'tool': tool, 'hook': 'impact-check', 'outcome': 'context',
                     'detail': f'{impact["file"]}: {", ".join(s["name"] for s in impact["symbols"]) or impact.get("scope", "code")}, {len(impact["sites"])} site(s)'})
    if not notes:
        return {}
    output = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': '\n\n'.join(notes)}}
    if notices and provider in AGENT_CLIS:  # Shown in the conversation (Codex's PreToolUse schema and Gemini's BeforeTool have systemMessage too).
        output['systemMessage'] = '; '.join(notices)
    return output


def on_post_tool(event, provider, config):
    set_ask(only='permission')  # The tool ran, so its permission was given.
    cwd = event.get('cwd') or os.getcwd()
    turn = read_turn(event)
    tool = event.get('tool_name') or ''
    tool_input = event.get('tool_input') or {}
    command = shell_command(tool_input)
    edits = file_edits(provider, tool, tool_input, 'after')
    paths = [os.path.relpath(os.path.join(cwd, e['file']), cwd) for e in edits]
    if hook_on(config, 'close-audit') and event.get('session_id'):  # An edit nothing ran after is flagged when the turn ends.
        if edits and any(code_path(path) for path in paths):
            mark_audit(event.get('session_id'), 'edited_at')
        elif command and not edits and ran_something(command):
            mark_audit(event.get('session_id'), 'ran_at')
    if hook_on(config, 'report-upkeep'):  # Reports citing these files are brought up to date when the turn ends.
        record_edits(event.get('session_id'), [os.path.join(cwd, p) for p in paths])
    notes = []
    for verdict, rule, text in rule_results(config, 'post-tool', cwd, tool_names(tool, command, edits), paths,
                                             extra={'NOCTURNE_TOOL': tool, 'NOCTURNE_PATH': paths[0] if paths else '', 'NOCTURNE_COMMAND': command}):
        log({'cli': provider, 'event': 'post-tool', 'tool': tool, 'hook': rule.get('name'), 'outcome': 'flagged' if verdict == 'block' else 'note',
             'detail': text[:300]})
        if verdict == 'block':
            return {'decision': 'block', 'reason': text}
        notes.append(text)
    if edits and hook_on(config, 'project-rules'):  # Shell edits are looked at below, once their files are known.
        findings = edit_findings(os.environ.get('NOCTURNE_PROJECT') or cwd, event.get('session_id'), [os.path.join(cwd, p) for p in paths])
        if findings:
            notes.append(findings)
            log({'cli': provider, 'event': 'post-tool', 'tool': tool, 'hook': 'project-rules', 'outcome': 'context', 'detail': findings[:300]})
    if turn is not None and hook_on(config, 'memory-upkeep'):
        for note in memory_lint_notes(os.environ.get('NOCTURNE_PROJECT') or cwd, event):
            notes.append(note + ' Fix this entry now.')
            log({'cli': provider, 'event': 'post-tool', 'hook': 'memory-upkeep', 'outcome': 'flagged', 'detail': note[:300]})
        reminder = memory_reminder(turn, paths)
        if reminder is not None:
            write_turn(event, dict(read_turn(event) or turn, remind=None))  # Re-read: the lint above records what it reported.
            if reminder:
                notes.append(reminder)
                log({'cli': provider, 'event': 'post-tool', 'hook': 'memory-upkeep', 'outcome': 'context', 'detail': 'memory step reminder'})
    if edits and hook_on(config, 'impact-check'):
        for edit in edits:
            impact = analyze_edit(cwd, edit['file'], edit['edits'], every=edit.get('every', False))
            if impact:
                notes.append(format_impact(impact, 'after'))
                log({'cli': provider, 'event': 'post-tool', 'tool': tool, 'hook': 'impact-check', 'outcome': 'context',
                     'detail': f'{impact["file"]}: {", ".join(s["name"] for s in impact["symbols"]) or impact.get("scope", "code")}, {len(impact["sites"])} site(s)'})
    elif command and (hook_on(config, 'impact-check') or hook_on(config, 'report-upkeep') or hook_on(config, 'project-rules')
                      or hook_on(config, 'close-audit')):
        project = os.environ.get('NOCTURNE_PROJECT') or cwd
        rules_on = hook_on(config, 'project-rules') and bool(list_dir(Path(project, RULES)))
        audit_on = hook_on(config, 'close-audit')
        result = shell_edits(event, cwd, befores=rules_on or audit_on)
        if result and audit_on:
            remember_baselines(project, event.get('session_id'), result[2], audit_state)
            if any(code_path(f) for f in result[1]):
                mark_audit(event.get('session_id'), 'edited_at')
                if runs_after_edit(command):  # Edited and run in one command: the run came after the edit.
                    mark_audit(event.get('session_id'), 'ran_at')
        if result and rules_on:
            remember_baselines(project, event.get('session_id'), result[2])
            findings = edit_findings(project, event.get('session_id'), result[1])
            if findings:
                notes.append(findings)
                log({'cli': provider, 'event': 'post-tool', 'tool': tool, 'hook': 'project-rules', 'outcome': 'context', 'detail': findings[:300]})
        if result and hook_on(config, 'report-upkeep'):
            record_edits(event.get('session_id'), result[1])
        if result and hook_on(config, 'impact-check'):
            found, total = result[0], len([f for f in result[1] if f'/{REPORTS}/' not in Path(f).as_posix()])
            for file, rows in found:
                impact = analyze_edit(cwd, file, None, rows)
                if impact:
                    notes.append('The shell command changed this file.\n' + format_impact(impact, 'after'))
                    log({'cli': provider, 'event': 'post-tool', 'tool': tool, 'hook': 'impact-check', 'outcome': 'context',
                         'detail': f'shell edit {impact["file"]}: {", ".join(s["name"] for s in impact["symbols"])}, {len(impact["sites"])} site(s)'})
            if total > SHELL_REPORTS:
                notes.append(f'The shell command changed {total} code files; only the first {SHELL_REPORTS} were checked. '
                             'Run the nocturne-impact-check skill for the rest.')
    return {'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': '\n\n'.join(notes)}} if notes else {}


def on_stop(event, provider, config):
    cwd = event.get('cwd') or os.getcwd()
    session = event.get('session_id') or ''
    output = {}
    if hook_on(config, 'project-rules'):
        # The reviewer: it runs again on a turn it continued (stop_hook_active), counting its own rounds.
        review = rule_review(os.environ.get('NOCTURNE_PROJECT') or cwd, session)
        if review:
            outcome = 'continued' if review[0] == 'block' else 'note' if review[1].startswith('Nocturne rules review not passed') else 'passed'
            log({'cli': provider, 'event': 'stop', 'hook': 'project-rules', 'outcome': outcome, 'detail': review[1][:300]})
            if review[0] == 'block':
                return {'decision': 'block', 'reason': review[1]}
            output['systemMessage'] = review[1]
    if not event.get('stop_hook_active'):  # The user's own stop rules continue a turn once, never twice in a row.
        for verdict, rule, text in rule_results(config, 'stop', cwd, extra={'NOCTURNE_SESSION': session}):
            log({'cli': provider, 'event': 'stop', 'hook': rule.get('name'), 'outcome': 'continued' if verdict == 'block' else 'note', 'detail': text[:300]})
            if verdict == 'block':
                return dict(output, decision='block', reason=text)  # Keeps the review's report.
    if hook_on(config, 'close-audit') and session and not (provider == 'nocturne' and event.get('nocturne_conversation')):
        # Last, so the rules review and the user's stop rules keep their say: the agent must not close a turn that left gaps.
        audit = close_audit(os.environ.get('NOCTURNE_PROJECT') or cwd, session, last_reply(event), hook_on(config, 'project-memory'))
        if audit:
            log({'cli': provider, 'event': 'stop', 'hook': 'close-audit', 'outcome': 'continued' if audit[0] == 'block' else
                 'note' if 'not passed' in audit[1] else 'passed', 'detail': audit[1][:300]})
            if audit[0] == 'block':
                return dict(output, decision='block', reason=audit[1])
            output['systemMessage'] = '\n'.join(filter(None, [output.get('systemMessage'), audit[1]]))
    root, term = cli_dir(), os.environ.get('NOCTURNE_TERM_ID', '')
    if root and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', term):  # The turn really ended: nothing continues it.
        try:
            (root / 'turns').mkdir(parents=True, exist_ok=True)
            (root / 'turns' / term).write_text(json.dumps({'at': time.time(), 'cli': provider, 'session': session}))
        except OSError:
            pass
        question = ending_question(last_reply(event))
        set_ask({'kind': 'question', 'question': question} if question else None)
    if not session or (provider == 'nocturne' and event.get('nocturne_conversation')):
        return output
    if hook_on(config, 'report-upkeep') and any(s['name'] == 'nocturne-init-feature' for s in list_skills()):
        due = queue_report_upkeep(cwd, session)
        if due:
            log({'cli': provider, 'event': 'stop', 'hook': 'report-upkeep', 'outcome': 'queued',
                 'detail': ', '.join(d['id'] for d in due)})
    return output


HANDLERS = {'session-start': on_session_start, 'prompt': on_prompt, 'pre-tool': on_pre_tool, 'post-tool': on_post_tool, 'stop': on_stop,
            'permission': on_permission}


def main(argv):
    if argv[1:2] == ['--report-upkeep-worker']:
        report_upkeep_worker()
        return
    if argv[1:2] == ['--diff']:
        sys.stdout.write(diff_check(os.getcwd()))
        return
    if argv[1:2] == ['--check-rules']:  # --check-rules [project] [file...]: see check_rules_cli().
        text, broken = check_rules_cli(argv[2] if len(argv) > 2 else os.getcwd(), argv[3:])
        sys.stdout.write(text)
        sys.exit(1 if broken else 0)
    if argv[1:2] == ['--train'] and len(argv) >= 4:  # --train <project> <cases.json> [--apply]: see train_dictionary().
        cases = [(c['prompt'], c.get('must', []), c.get('may', [])) for c in json.loads(Path(argv[3]).read_text())]
        emit(train_dictionary(argv[2], cases, apply='--apply' in argv[4:]))
        return
    handler = HANDLERS.get(argv[1] if len(argv) > 1 else '')
    provider = argv[2] if len(argv) > 2 else 'claude'
    global PROJECT
    output = {}
    if handler:
        try:
            event = parse_event(read_stdin())
            if provider == 'gemini':
                event = gemini_event(event)
            PROJECT = event.get('cwd') if isinstance(event.get('cwd'), str) else os.getcwd()
            output = handler(event, provider, settings(strict=provider == 'nocturne'))
            if provider == 'gemini':
                output = gemini_output(output, argv[1], event)
            if provider == 'nocturne':
                output = dict(output, nocturne_ok=True)
        except Exception as error:
            log({'cli': provider, 'event': argv[1], 'hook': 'nocturne', 'outcome': 'error', 'detail': f'{type(error).__name__}: {error}'[:300]})
            # Native execution requires an explicit failure; vendor CLI hooks keep their existing protocol.
            output = {'nocturne_error': True} if provider == 'nocturne' else {}
    elif provider == 'nocturne':
        output = {'nocturne_error': True}
    emit(output)


if __name__ == '__main__':
    main(sys.argv)
