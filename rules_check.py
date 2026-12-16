#!/usr/bin/env python3
"""Project rules (.nocturne/rules): session-start loading and the turn-end review, driven through the real hook script the way
Claude, Codex and Nocturne's own agent call it. No GUI; runs in seconds. check.py runs it too.

    python3 rules_check.py
"""
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = HERE / 'assets' / 'cli' / 'hooks' / 'nocturne_hook.py'
ANY_RULE = '''---
name: no-any-types
description: Avoid `any` in TypeScript types; use `unknown`, a generic or a precise type
files: *.ts, *.tsx
exclude: *.d.ts
forbid: (:\\s*any\\b|\\bas\\s+any\\b|<any\\b|\\bany\\[\\]|,\\s*any\\s*[>,)])
---

Why: `any` switches the type checker off.
'''


def load_hooks():
    import importlib.util
    spec = importlib.util.spec_from_file_location('nocturne_hook', HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Project:
    def __init__(self, root, name, git=True):
        self.path = Path(root, name)
        self.path.mkdir(parents=True)
        self.cli = Path(root, name + '-cli')
        self.tools = Path(root, name + '-tools.json')
        self.tools.write_text('{"hooks": {"scope-lock": false, "close-audit": false}}')  # Existing rule fixtures exercise their own guards.
        self.term = 0
        self.context = []  # What the agent was told after its edits (post-tool context, never printed).
        if git:
            self.git('init', '-q')

    def git(self, *args):
        return subprocess.run(['git', '-c', 'user.email=c@c', '-c', 'user.name=c', '-C', str(self.path), *args],
                              capture_output=True, text=True, check=True).stdout

    def write(self, rel, text):
        path = self.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def rule(self, name, text):
        return self.write(f'.nocturne/rules/{name}.md', text)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'base', '--allow-empty')

    def heard(self):
        """The project-rules context the agent got after its edits since the last call."""
        text, self.context = '\n'.join(self.context), []
        return text

    def post(self, provider, call):
        out = self.hook('post-tool', provider, call)
        assert 'systemMessage' not in out, ('Nothing after an edit is printed', out)
        context = (out.get('hookSpecificOutput') or {}).get('additionalContext', '')
        self.context += [part for part in context.split('\n\n') if part.startswith('Nocturne project rules')]
        return out

    def hook(self, event, provider='claude', payload=None, **env):
        data = dict(payload or {}, cwd=str(self.path))
        environment = {**os.environ, 'NOCTURNE_CLI_DIR': str(self.cli), 'NOCTURNE_TOOLS': str(self.tools),
                       'NOCTURNE_PROJECT': str(self.path), 'NOCTURNE_TERM_ID': 'term1', 'NOCTURNE_UPKEEP_AUTOSTART': '0',
                       'NOCTURNE_NODE': '/bin/false', **env}
        result = subprocess.run([sys.executable, str(HOOK), event, provider], input=json.dumps(data), capture_output=True,
                                text=True, timeout=60, env=environment)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout or '{}')

    # One tool call as each CLI makes it: pre-tool, the change itself, post-tool.
    def edit(self, rel, old, new, session='s1', provider='claude'):
        path = self.path / rel
        call = {'session_id': session, 'tool_name': 'Edit',
                'tool_input': {'file_path': str(path), 'old_string': old, 'new_string': new}}
        pre = self.hook('pre-tool', provider, call)
        assert path.read_text().count(old) == 1, (rel, old)
        path.write_text(path.read_text().replace(old, new))
        self.post(provider, call)
        return pre

    def create(self, rel, text, session='s1', provider='claude'):
        path = self.path / rel
        call = {'session_id': session, 'tool_name': 'Write', 'tool_input': {'file_path': str(path), 'content': text}}
        pre = self.hook('pre-tool', provider, call)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.post(provider, call)
        return pre

    def shell(self, command, session='s1', call_id='call1'):
        call = {'session_id': session, 'tool_name': 'shell', 'call_id': call_id,
                'tool_input': {'command': ['bash', '-lc', command]}}
        self.hook('pre-tool', 'codex', call)
        subprocess.run(['bash', '-c', command], cwd=self.path, check=True)
        self.post('codex', call)

    def patch(self, text, apply, session='c1'):
        call = {'session_id': session, 'tool_name': 'apply_patch', 'tool_input': {'input': text}}
        self.hook('pre-tool', 'codex', call)
        apply()
        self.post('codex', call)

    def stop(self, session='s1', provider='claude', again=False, reply=None, **env):
        payload = {'session_id': session, 'stop_hook_active': again}
        if reply is not None and provider == 'claude':  # Claude's hook reads the closing reply from the transcript.
            transcript = self.cli / f'{session}.jsonl'
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': reply}]}}) + '\n')
            payload['transcript_path'] = str(transcript)
        elif reply is not None:
            payload['last_assistant_message'] = reply
        return self.hook('stop', provider, payload, **env)

    def state(self, session='s1'):
        path = self.cli / 'rule-review' / f'{session}.json'
        return json.loads(path.read_text()) if path.exists() else None

    def settings(self, **values):
        values.setdefault('hooks', {}).setdefault('scope-lock', False)
        values['hooks'].setdefault('close-audit', False)
        self.tools.write_text(json.dumps(values))


def blocked(output):
    """A continued turn. Its reason is printed by both CLIs, so it must stay one short line."""
    if output.get('decision') != 'block' or not output.get('reason'):
        return False
    reason = output['reason']
    assert '\n' not in reason and len(reason) < 400, ('The printed Stop reason stays one short line', reason)
    return True


def printed(output):
    """The review's printed line at a turn's end (Stop `systemMessage`): one short line that says it ran."""
    text = output.get('systemMessage', '')
    assert text.startswith('Nocturne rules review') and '\n' not in text and len(text) <= 400, ('One short report line', output)
    assert 'decision' not in output, output
    return text


def main():
    started = time.time()
    hooks = load_hooks()
    root = Path(tempfile.mkdtemp(prefix='nocturne-rules-'))
    count = 0

    def case(name, git=True):
        nonlocal count
        count += 1
        return Project(root, f'{count:02d}-{name}', git)

    # The prompt delivers scope before impact and rule review; normal edits need no retry.
    locked = case('scope-lock')
    locked.settings(hooks={'scope-lock': True, 'impact-check': False})
    locked.write('screen.tsx', 'export const Screen = () => <Table />;\n')
    locked.commit()
    first = {'session_id': 'scope1', 'tool_name': 'Edit', 'tool_input': {
        'file_path': str(locked.path / 'screen.tsx'), 'old_string': '<Table />', 'new_string': '<Table badge="new" />'}}
    prompt = locked.hook('prompt', 'claude', {'session_id': 'scope1', 'prompt': 'Restore the missing rows.'})
    assert prompt['hookSpecificOutput']['additionalContext'].startswith(hooks.SCOPE_LOCK_RULES)
    assert locked.hook('pre-tool', 'claude', first) == {}, 'A prompted edit must not be blocked'
    changed = dict(first, tool_input=dict(first['tool_input'], new_string='<Table description="new" />'))
    assert locked.hook('pre-tool', 'claude', changed) == {}, 'Another edit in the same turn is allowed'
    locked.hook('post-tool', 'claude', first)
    assert locked.hook('pre-tool', 'claude', first) == {}, 'A post-tool check does not consume the prompt scope'
    locked.hook('prompt', 'claude', {'session_id': 'scope1', 'prompt': 'A different task.'})
    assert locked.hook('pre-tool', 'claude', first) == {}, 'A new prompt delivers the scope without an edit retry'
    patch = {'session_id': 'scope2', 'tool_name': 'apply_patch', 'tool_input': {
        'input': '*** Begin Patch\n*** Add File: extra.tsx\n+export const Extra = true\n*** End Patch'}}
    assert locked.hook('pre-tool', 'codex', patch)['hookSpecificOutput']['permissionDecision'] == 'deny', \
        'A patch in a session without a prompt must pause once'
    assert locked.hook('pre-tool', 'codex', patch) == {}
    shell = {'session_id': 'scope3', 'tool_name': 'shell', 'tool_input': {'command': ['bash', '-lc', 'printf x > extra.tsx']}}
    locked.hook('prompt', 'codex', {'session_id': 'scope3', 'prompt': 'Create extra.tsx.'})
    assert locked.hook('pre-tool', 'codex', shell) == {}
    assert locked.hook('pre-tool', 'codex', {'session_id': 'scope3', 'tool_name': 'shell',
        'tool_input': {'command': ['bash', '-lc', 'git status']}}) == {}, 'Read-only tools need no gate'
    assert hooks.read_only('cmp source.py installed.py') and hooks.read_only('diff -rq assets installed/assets')
    assert not hooks.read_only('diff -u old new > result.patch'), 'A redirected diff may write a file'
    missing = locked.hook('pre-tool', 'nocturne', dict(first, session_id=''))['hookSpecificOutput']
    assert 'permissionDecision' not in missing and 'Nocturne scope rule' in missing['additionalContext'], \
        'Missing session state must not trap every edit'

    # Notes before code search (asked for by the user: an agent searched instead of using the saved note). The search is
    # refused once and the note given again; a prompt asking to search the code is not stopped.
    p = case('notes-first')
    p.write('.nocturne/memory/local-pages-local-runtime.md', '---\nname: local-pages-local-runtime\ndescription: Run the Local Pages '
            'site and backend together\ntype: environment\nkeywords: local pages, runtime, startup\n---\n\nStart GBP first on 8082, then Main on 8080.\n')
    p.write('.nocturne/memory/short-direct-answers.md', '---\nname: short-direct-answers\ndescription: The user wants short answers\n'
            'type: preference\nkeywords: answer style, concise\n---\n\nAnswer in a few lines.\n')
    p.write('src/app.py', 'def main():\n    return 1\n')
    p.commit()

    def ask(prompt, session, provider='claude'):
        return p.hook('prompt', provider, {'session_id': session, 'prompt': prompt})

    def search(command, session, provider='claude', tool='Bash', tool_input=None):
        out = p.hook('pre-tool', provider, {'session_id': session, 'tool_name': tool, 'tool_input': tool_input or {'command': command}})
        special = out.get('hookSpecificOutput') or {}
        return special if special.get('permissionDecision') == 'deny' or out.get('decision') == 'deny' else None, out

    def later(session):
        """As if the agent took a while to read the notes before trying again."""
        path = p.cli / 'notes-first' / f'{session}.json'
        state = json.loads(path.read_text())
        state['fed'] = {rel: at - 10 for rel, at in state['fed'].items()}
        path.write_text(json.dumps(state))

    out = ask('now how ti run this backend in the furetre without encountering same issue?', 'n1', 'codex')
    assert 'local-pages-local-runtime.md' in out['hookSpecificOutput']['additionalContext'], 'A run question loads the run note'
    assert 'local-pages-local-runtime' in out.get('systemMessage', ''), out.get('systemMessage')
    for provider, session in (('claude', 'n2'), ('codex', 'n3')):
        ask('how do I run this backend?', session, provider)
        held, out = search('rg -n "listen" src', session, provider)
        reason = held['permissionDecisionReason']
        assert 'local-pages-local-runtime.md' in reason and len(reason) < 400, ('Both CLIs print the reason', reason)
        assert 'Start GBP first on 8082' in held['additionalContext'] and '8082' not in reason, 'The note goes to the model, unprinted'
        assert search('grep -rn listen .', session, provider)[0], 'A search started at the same moment waits too'
        later(session)
        assert not search('rg -n "listen" src', session, provider)[0], 'After the notes were given, the search runs'
    ask('how do I run this backend?', 'n4', 'nocturne')
    held, _ = search('rg listen', 'n4', 'nocturne')
    assert 'Start GBP first on 8082' in held['permissionDecisionReason'], 'Nocturne Agent reads only the reason'
    ask('how do I run this backend?', 'n5', 'gemini')
    _, out = search('', 'n5', 'gemini', 'grep_search', {'pattern': 'listen'})
    assert out.get('decision') == 'deny' and 'Start GBP first on 8082' in out['reason'], out
    ask('how do I run this backend?', 'n6')
    assert search('', 'n6', 'claude', 'Grep', {'pattern': 'listen'})[0], 'The Grep tool is a code search'
    # Everything that is not a code search runs.
    ask('how do I run this backend?', 'n7')
    for command in ('rg -n runtime .nocturne/index/CONTENTS.md', 'cat .nocturne/memory/local-pages-local-runtime.md',
                    'grep -rn run .nocturne/memory/*.md', 'git diff | grep FAIL', 'cat src/app.py', 'ls src',
                    'git status --short', 'grep -n x /etc/hosts', 'cd .nocturne && grep -rn run memory', 'git log --grep=fix'):
        assert not search(command, 'n7')[0], command
    for command in ('rg main', 'find . -name "*.py"', 'cd src && grep -rn main .', 'bash -lc "rg main src"', 'git grep main',
                    'git -C . ls-files', 'FOO=1 timeout 5 rg main src/app.py 2>/dev/null', 'ls -R src', 'find src -type f | xargs cat'):
        ask('how do I run this backend?', 'n8')
        assert search(command, 'n8')[0], command
    # The user asked for the code: no gate. Saying not to is not asking.
    for prompt in ('search the code for how the backend starts', 'check the codebase, how do I run this backend?',
                   'where is the backend port defined?', '/nocturne-init-feature how to run the backend'):
        ask(prompt, 'n9')
        assert not search('rg listen src', 'n9')[0], prompt
    for prompt in ("how do I run this backend? don't search the code", 'how do I run this backend without searching, not the code'):
        ask(prompt, 'n10')
        assert search('rg listen src', 'n10')[0], prompt
    # A note the search itself names is given even when the prompt matched nothing.
    ask('fix the thing please', 'n11')
    held, _ = search('rg -n "local pages runtime" src', 'n11')
    assert held and 'local-pages-local-runtime.md' in held['permissionDecisionReason'], held
    ask('rename the variable', 'n12')
    assert not search('rg -n "zebra_count" src', 'n12')[0], 'No saved note covers it: search away'
    p.settings(hooks={'notes-first': False})
    ask('how do I run this backend?', 'n13')
    assert not search('rg listen src', 'n13')[0], 'Switched off'
    p = case('notes-first-empty')
    p.write('src/app.py', 'x = 1\n')
    p.commit()
    p.hook('prompt', 'claude', {'session_id': 'e1', 'prompt': 'how do I run this backend?'})
    out = p.hook('pre-tool', 'claude', {'session_id': 'e1', 'tool_name': 'Grep', 'tool_input': {'pattern': 'x'}})
    assert (out.get('hookSpecificOutput') or {}).get('permissionDecision') != 'deny', ('No memory, no gate', out)

    # Notes before checks and tests (asked for by the user: an agent ran the full suite without reading the note that says not to).
    # The first test or check run after a message is refused and the notes are given; the run after that goes through.
    p = case('checks-first')
    p.write('.nocturne/memory/focused-checks-only.md', '---\nname: focused-checks-only\ndescription: Run only the checks of what changed; '
            'the full suite only when the user asks\ntype: preference\nkeywords: checks, tests, full suite, check.py\n---\n\n'
            'Never start the full check.py unless the user asks.\n')
    p.write('.nocturne/memory/short-direct-answers.md', '---\nname: short-direct-answers\ndescription: The user wants short answers\n'
            'type: preference\nkeywords: answer style, concise\n---\n\nAnswer in a few lines.\n')
    p.write('check.py', 'print("ok")\n')
    p.commit()

    def check_run(command, session, provider='claude', tool='Bash'):
        out = p.hook('pre-tool', provider, {'session_id': session, 'tool_name': tool, 'tool_input': {'command': command}})
        special = out.get('hookSpecificOutput') or {}
        return special if special.get('permissionDecision') == 'deny' or out.get('decision') == 'deny' else None, out

    for provider, session in (('claude', 'k1'), ('codex', 'k2')):
        p.hook('prompt', provider, {'session_id': session, 'prompt': 'fix the theme switch'})
        held, _ = check_run('python3 check.py', session, provider)
        assert held and 'focused-checks-only.md' in held['permissionDecisionReason'] and len(held['permissionDecisionReason']) < 400, held
        assert 'Never start the full check.py' in held['additionalContext'] and 'Never start' not in held['permissionDecisionReason'], \
            'The note goes to the model, unprinted'
        assert check_run('python3 -m pytest', session, provider)[0], 'A run started at the same moment waits too'
        path = p.cli / 'notes-first' / f'{session}.json'
        state = json.loads(path.read_text())
        state['fed'] = {rel: at - 10 for rel, at in state['fed'].items()}
        path.write_text(json.dumps(state))
        assert not check_run('python3 check.py', session, provider)[0], 'After the notes were given, the run goes through'
    p.hook('prompt', 'nocturne', {'session_id': 'k3', 'prompt': 'fix the theme switch'})
    held, _ = check_run('npm test', 'k3', 'nocturne')
    assert held and 'Never start the full check.py' in held['permissionDecisionReason'], 'Nocturne Agent reads only the reason'
    p.hook('prompt', 'gemini', {'session_id': 'k4', 'prompt': 'fix the theme switch'})
    _, out = check_run('go test ./...', 'k4', 'gemini', 'run_shell_command')
    assert out.get('decision') == 'deny' and 'Never start the full check.py' in out['reason'], out
    # Only a check or a test run is held; building, compiling, listing and searching run.
    p.hook('prompt', 'claude', {'session_id': 'k5', 'prompt': 'fix the theme switch'})
    for command in ('python3 -m py_compile check.py', 'python3 build.py --install', 'ls tests', 'cat check.py', 'git status', 'echo pytest',
                    'python3 - <<EOF\nprint("pytest")\nEOF', 'npm install', 'go build ./...', 'grep -rn pytest .nocturne'):
        assert not check_run(command, 'k5')[0], command
    for command in ('pytest -q', 'cd src && python3 -I check.py', 'GDK_BACKEND=broadway timeout 300 python3 chat_check.py 2>&1 | tail -5',
                    'bash -lc "python3 rules_check.py"', 'pnpm run check', 'yarn typecheck', 'make test'):
        p.hook('prompt', 'claude', {'session_id': 'k6', 'prompt': 'fix the theme switch'})
        assert check_run(command, 'k6')[0], command
    # The user asked for the run: no gate. Saying not to is not asking.
    for prompt in ('run the full check', 'can you run the tests', 'fix it, then run check.py'):
        p.hook('prompt', 'claude', {'session_id': 'k7', 'prompt': prompt})
        assert not check_run('python3 check.py', 'k7')[0], prompt
    for prompt in ("fix it, don't run the tests", 'did you run the full test again?'):
        p.hook('prompt', 'claude', {'session_id': 'k8', 'prompt': prompt})
        assert check_run('python3 check.py', 'k8')[0], prompt
    # A note the request matched is given too, even if it says nothing about checks.
    p.write('.nocturne/memory/theme-switch.md', '---\nname: theme-switch\ndescription: The theme switch is a sun and moon button in the top bar\n'
            'type: fact\nkeywords: theme switch, appearance, sun moon button\n---\n\nSaved in workspace.json.\n')
    p.commit()
    p.hook('prompt', 'claude', {'session_id': 'k9', 'prompt': 'the theme switch button looks wrong'})
    held, _ = check_run('python3 check.py', 'k9')
    assert held and 'theme-switch.md' in held['permissionDecisionReason'] and 'focused-checks-only.md' in held['permissionDecisionReason'], held
    p.settings(hooks={'notes-before-checks': False})
    p.hook('prompt', 'claude', {'session_id': 'k10', 'prompt': 'fix the theme switch'})
    assert not check_run('python3 check.py', 'k10')[0], 'Switched off'
    p = case('checks-first-empty')
    p.write('check.py', 'print(1)\n')
    p.commit()
    p.hook('prompt', 'claude', {'session_id': 'k11', 'prompt': 'fix it'})
    assert not (p.hook('pre-tool', 'claude', {'session_id': 'k11', 'tool_name': 'Bash', 'tool_input': {'command': 'python3 check.py'}}).get('hookSpecificOutput') or {}).get('permissionDecision'), \
        'No notes, no gate'

    # --- Loading at session start -----------------------------------------------------------------------------------
    # Memory that forbids a tool holds at tool time: the prompt lookup only loads entries the request names, so a task about
    # a Settings page never loaded "no Chrome DevTools" and the agent opened the browser (DF, 2026-11-18).
    p = case('memory-tool-ban')
    p.write('.nocturne/memory/no-chrome-devtools.md', '---\nname: no-chrome-devtools\ndescription: Do not use the Chrome DevTools '
            'browser tools (mcp__chrome-devtools__*) on this project\ntype: preference\nkeywords: chrome, devtools, browser, mcp\n---\n\n'
            'Never use the Chrome DevTools MCP tools (`mcp__chrome-devtools__*`) in this workspace.\n')
    p.write('.nocturne/memory/generated.md', '---\nname: generated\ndescription: Generated files are rebuilt\ntype: fact\n'
            'keywords: generated, build, files\n---\n\nDo not use Edit or Bash on files in gen/; run the generator. Never use WebSearch.\n')
    p.write('.nocturne/memory/browser-ok.md', '---\nname: browser-ok\ndescription: The browser check uses Playwright\ntype: fact\n'
            'keywords: playwright, browser\n---\n\nUse the Easel charts for reports, never call the old chart server.\n')
    for provider, tool in (('claude', 'mcp__chrome-devtools__navigate_page'), ('codex', 'mcp__chrome-devtools__take_screenshot'),
                           ('nocturne', 'browser_call')):
        out = p.hook('pre-tool', provider, {'session_id': 'm1', 'tool_name': tool, 'tool_input': {'url': 'http://localhost:8080'}})
        decision = out.get('hookSpecificOutput') or {}
        assert decision.get('permissionDecision') == 'deny' and 'no-chrome-devtools.md' in decision['permissionDecisionReason'], (provider, out)
        assert len(decision['permissionDecisionReason']) < 400, 'Both CLIs print the reason'
    for tool, tool_input in (('Bash', {'command': 'ls gen'}), ('Edit', {'file_path': str(p.path / 'x.py'), 'old_string': 'a', 'new_string': 'b'}),
                             ('mcp__easel__chart', {}), ('Read', {'file_path': str(p.path / 'x.py')})):
        out = p.hook('pre-tool', 'claude', {'session_id': 'm1', 'tool_name': tool, 'tool_input': tool_input})
        assert (out.get('hookSpecificOutput') or {}).get('permissionDecision') != 'deny', ('Only a whole named tool is banned', tool, out)
    out = p.hook('pre-tool', 'claude', {'session_id': 'm1', 'tool_name': 'WebSearch', 'tool_input': {'query': 'x'}})
    assert out['hookSpecificOutput']['permissionDecision'] == 'deny' and 'generated.md' in out['hookSpecificOutput']['permissionDecisionReason']
    p.settings(hooks={'project-memory': False})
    assert p.hook('pre-tool', 'claude', {'session_id': 'm1', 'tool_name': 'mcp__chrome-devtools__navigate_page', 'tool_input': {}}) == {}, \
        'Switching project memory off lets the tool run'

    p = case('no-rules')
    for source in ('startup', 'resume', 'clear', 'compact'):
        assert p.hook('session-start', 'claude', {'session_id': 's1', 'source': source}) == {}, 'Nothing loads without rules'
    p.rule('no-any-types', ANY_RULE)
    p.rule('plain', 'Prefer early returns over nested if blocks.\n')
    p.rule('broken', '---\nname: broken\ndescription: Never use eval\nforbid: eval(\n---\n')
    p.write('.nocturne/rules/notes.txt', 'not a rule')
    p.write('.nocturne/rules/empty.md', '')
    p.write('.nocturne/rules/.hidden.md', 'Hidden rule')
    for provider in ('claude', 'codex', 'nocturne'):
        for source in ('startup', 'resume', 'clear', 'compact'):
            out = p.hook('session-start', provider, {'session_id': 's1', 'source': source})
            context = out['hookSpecificOutput']['additionalContext']
            assert 'THESE ARE YOUR RULES' in context and 'strictly for the entire session' in context, context
            assert 'no-any-types: Avoid `any`' in context and '[files: *.ts, *.tsx]' in context
            assert 'plain: Prefer early returns' in context, 'A rule file without frontmatter is a rule written in its first line'
            assert 'broken: Never use eval' in context and 'not a valid regular expression' in context
            assert 'notes.txt' not in context and 'Hidden rule' not in context and context.count('\n') == 3, context
            assert '3 project rule(s)' in out['systemMessage'], out
    p.settings(hooks={'project-rules': False})
    assert p.hook('session-start', 'claude', {'session_id': 's1', 'source': 'startup'}) == {}, 'Switched off: nothing loads'
    p.settings(agent_rules=['Always use MVVM.'])
    context = p.hook('session-start', 'codex', {'session_id': 's1', 'source': 'startup'})['hookSpecificOutput']['additionalContext']
    assert 'Always use MVVM.' in context and 'no-any-types' in context, 'Global and project rules load together'

    # --- The review of an edit ----------------------------------------------------------------------------------------
    p = case('edit')
    p.rule('no-any-types', ANY_RULE)
    p.write('src/api.ts', 'export function load(x: number) {\n  const old: any = x  // existing\n  return old\n}\n')
    p.write('src/types.d.ts', 'declare const lib: any\n')
    p.write('tool.py', 'value: int = 1\n')
    p.commit()
    p.edit('src/api.ts', 'load(x: number)', 'load(x: any)')
    told = p.heard()
    assert 'src/api.ts:1: export function load(x: any) {' in told and 'Fix these lines now' in told, told
    assert 'const old' not in told, 'A line the session did not touch is not reviewed'
    assert 'internal context the user does not see' in told
    out = p.stop()
    assert blocked(out), out
    assert out['reason'] == 'Nocturne rules 1/3, fix before finishing: no-any-types (src/api.ts:1) (rules in .nocturne/rules).', out
    assert not (p.cli / 'turns' / 'term1').exists(), 'A continued turn has not ended'
    p.edit('src/api.ts', 'load(x: any)', 'load(x: unknown)')
    assert p.heard() == '', 'A fixed line says nothing more'
    out = p.stop(again=True)
    assert printed(out) == 'Nocturne rules review passed after 1 fix round: 1 changed file, 1 of 1 rule(s) applied (pattern: no-any-types).', out
    assert p.state() is None and (p.cli / 'turns' / 'term1').exists(), 'A clean review ends the cycle and the turn'
    assert p.stop() == {}, 'Nothing changed since the last review: no message'
    # Excluded and unrelated files, comments, and the comments switch.
    p.edit('src/types.d.ts', 'const lib: any', 'const lib: any; declare const two: any')
    p.edit('tool.py', 'value: int = 1', 'value: any = 1')
    p.edit('src/api.ts', 'return old', 'return old  // the input: any value')
    p.edit('src/api.ts', 'export function', '/* takes x: any */ export function')
    out = p.stop()
    assert printed(out) == 'Nocturne rules review passed: 3 changed files, 1 of 1 rule(s) applied (pattern: no-any-types).', out
    assert p.heard() == ''
    p.rule('no-any-types', ANY_RULE.replace('exclude: *.d.ts\n', 'exclude: *.d.ts\ncomments: include\n'))
    p.edit('src/api.ts', 'return old  //', 'return old ///')
    assert 'the input: any value' in p.heard()
    out = p.stop()
    assert blocked(out) and 'src/api.ts:3' in out['reason'], out
    p.edit('src/api.ts', '/// the input: any value', '')
    assert not blocked(p.stop(again=True))

    # --- New files, every way of writing ------------------------------------------------------------------------------
    p = case('writes')
    p.rule('no-any-types', ANY_RULE)
    p.commit()
    p.create('src/new.ts', 'export const a = (x: any) => x\nexport const b: Array<any> = []\nexport const c = {} as any\n'
             'export const d: Record<string, any> = {}\nexport const e: any[] = []\nexport const ok: unknown = 1\n'
             'export const company = "many"\n')
    told = p.heard()
    for row in (1, 2, 3, 4, 5):
        assert f'src/new.ts:{row}:' in told, (row, told)
    assert 'src/new.ts:6' not in told and 'src/new.ts:7' not in told, told
    reason = p.stop()['reason']
    assert '(src/new.ts:1, src/new.ts:2, src/new.ts:3 +2)' in reason, reason
    p.create('src/new.ts', 'export const ok: unknown = 1\n')
    assert not blocked(p.stop(again=True))
    # MultiEdit and NotebookEdit go through the same baseline.
    p.write('src/m.ts', 'let a = 1\nlet b = 2\n')
    call = {'session_id': 's1', 'tool_name': 'MultiEdit', 'tool_input': {'file_path': str(p.path / 'src/m.ts'), 'edits': [
        {'old_string': 'let a = 1', 'new_string': 'let a: any = 1'}, {'old_string': 'let b = 2', 'new_string': 'let b = 3'}]}}
    p.hook('pre-tool', 'claude', call)
    p.write('src/m.ts', 'let a: any = 1\nlet b = 3\n')
    p.post('claude', call)
    told = p.heard()
    assert 'src/m.ts:1:' in told and 'src/m.ts:2' not in told, told
    assert '(src/m.ts:1)' in p.stop()['reason']
    p.write('src/m.ts', 'let a = 1\nlet b = 3\n')
    assert not blocked(p.stop(again=True))

    # --- Codex: apply_patch (update, add, move) and shell commands --------------------------------------------------
    p = case('codex')
    p.rule('no-any-types', ANY_RULE)
    p.write('a.ts', 'export const a = 1\nexport const old: any = 0\n')
    p.write('b.ts', 'export const b = 2\nexport const legacy: any = 0\n')
    p.commit()
    patch = ('*** Begin Patch\n*** Update File: a.ts\n@@\n-export const a = 1\n+export const a: any = 1\n'
             '*** Add File: c.ts\n+export const c = (v: any) => v\n*** End Patch\n')
    p.patch(patch, lambda: (p.write('a.ts', 'export const a: any = 1\nexport const old: any = 0\n'),
                            p.write('c.ts', 'export const c = (v: any) => v\n')))
    told = p.heard()
    assert 'a.ts:1:' in told and 'c.ts:1:' in told and 'a.ts:2' not in told, told
    reason = p.stop('c1', 'codex')['reason']
    assert '(a.ts:1, c.ts:1)' in reason, reason
    p.write('a.ts', 'export const a = 1\nexport const old: any = 0\n')
    p.write('c.ts', 'export const c = (v: unknown) => v\n')
    assert not blocked(p.stop('c1', 'codex', again=True))
    moved = '*** Begin Patch\n*** Update File: b.ts\n*** Move to: lib/b.ts\n@@\n-export const b = 2\n+export const b = 3\n*** End Patch\n'
    p.patch(moved, lambda: ((p.path / 'b.ts').unlink(), p.write('lib/b.ts', 'export const b = 3\nexport const legacy: any = 0\n')))
    out = p.stop('c1', 'codex')
    assert not blocked(out), ('A moved file is compared with its old text', out)
    p.git('add', '-A')
    p.git('commit', '-qm', 'moved')
    p.shell("sed -i 's/export const b = 3/export const b: any = 3/' lib/b.ts", 'c2', 'sed1')
    p.shell("printf 'export const z = <any>1\\n' > z.ts", 'c2', 'cat1')
    told = p.heard()
    assert 'lib/b.ts:1:' in told and 'z.ts:1:' in told and 'lib/b.ts:2' not in told, ('A shell edit is checked right after it', told)
    reason = p.stop('c2', 'codex')['reason']
    assert 'lib/b.ts:1' in reason and 'z.ts:1' in reason, reason
    p.shell("sed -i 's/b: any/b/' lib/b.ts && rm z.ts", 'c2', 'fix1')
    out = p.stop('c2', 'codex', again=True)
    assert set(out) == {'systemMessage'} and printed(out) == 'Nocturne rules review passed after 1 fix round: no added lines to check.', out
    # A shell edit of a file the session already edited keeps the first baseline.
    p.edit('a.ts', 'export const a = 1', 'export const a = 2', 'c3', 'codex')
    p.shell("sed -i 's/export const a = 2/export const a: any = 2/' a.ts", 'c3', 'sed2')
    assert '(a.ts:1)' in p.stop('c3', 'codex')['reason']
    p.write('a.ts', 'export const a = 1\nexport const old: any = 0\n')
    assert not blocked(p.stop('c3', 'codex', again=True))

    # --- Rounds: at most REVIEW_ROUNDS continuations, none when nothing changed, and a new prompt starts over --------
    p = case('rounds')
    p.rule('no-any-types', ANY_RULE)
    p.write('a.ts', 'export const a = 1\n')
    p.commit()
    p.edit('a.ts', 'export const a = 1', 'export const a: any = 1')
    for round_number in range(1, hooks.REVIEW_ROUNDS + 1):
        out = p.stop(again=round_number > 1)
        assert blocked(out) and f'rules {round_number}/{hooks.REVIEW_ROUNDS},' in out['reason'], (round_number, out)
        p.write('a.ts', p.path.joinpath('a.ts').read_text() + f'// try {round_number}\n')  # Changes something, never the hit.
    out = p.stop(again=True)
    assert printed(out) == (f'Nocturne rules review not passed (after {hooks.REVIEW_ROUNDS} reviews): 1 changed file, 1 of 1 rule(s) '
                            'applied (unmet: no-any-types (a.ts)).'), out
    assert p.state() is None and 'decision' not in out
    p.edit('a.ts', 'export const a: any = 1', 'export const a: any = 2')
    assert blocked(p.stop())
    out = p.stop(again=True)
    assert 'not passed (no change after the last review)' in printed(out), ('No progress: stop forcing', out)
    p.edit('a.ts', 'export const a: any = 2', 'export const a: any = 3')
    assert blocked(p.stop())
    p.hook('prompt', 'claude', {'session_id': 's1', 'prompt': 'leave it, do the other thing first'})
    assert p.state()['rounds'] == 0, 'A new prompt starts the rounds over'
    p.write('a.ts', 'export const a: any = 4\n')
    assert 'rules 1/3,' in p.stop()['reason']
    p.write('a.ts', 'export const a = 1\n')
    assert not blocked(p.stop(again=True))

    # --- A rule the agent reviews itself, once per cycle -------------------------------------------------------------
    p = case('guide')
    p.rule('early-return', '---\nname: early-return\ndescription: Prefer early returns over nested if blocks\nfiles: *.py\n---\n')
    p.write('a.py', 'def f():\n    return 1\n')
    p.write('b.ts', 'export const x = 1\n')
    p.commit()
    p.edit('b.ts', 'x = 1', 'x = 2')
    out = p.stop()
    assert printed(out) == 'Nocturne rules review passed: 1 changed file, none of the 1 project rule(s) apply to them.', \
        ('A rule for other files asks nothing', out)
    assert p.heard() == '', 'A rule for other files is not mentioned'
    p.edit('a.py', 'return 1', 'return 2')
    told = p.heard()
    assert 'Check what you changed against these rules yourself' in told and 'early-return: Prefer early returns' in told, told
    p.edit('a.py', 'return 2', 'return 3')
    assert p.heard() == '', 'A rule the agent reviews itself is named once per review'
    out = p.stop()
    assert printed(out) == 'Nocturne rules review passed: 1 changed file, 1 of 1 rule(s) applied (self-checked by the agent: early-return).', \
        ('The agent was told after its edit: the turn ends with the report, without a printed reminder', out)
    # Edits whose post-tool call never came (an interrupted call) still get the reminder at the end, once.
    call = {'session_id': 's2', 'tool_name': 'Edit', 'tool_input': {'file_path': str(p.path / 'a.py'), 'old_string': 'return 3', 'new_string': 'return 4'}}
    p.hook('pre-tool', 'claude', call)
    p.write('a.py', 'def f():\n    return 4\n')
    out = p.stop('s2')
    assert blocked(out) and out['reason'].endswith('check your changes against early-return (rules in .nocturne/rules).'), out
    assert 'passed after 1 fix round' in printed(p.stop('s2', again=True))
    # Many rules over many files (as in a real project): the printed line stays short.
    for i in range(8):
        p.rule(f'guide-{i}', f'---\nname: guide-{i}\ndescription: Guidance number {i} for every file in this project\n---\n')
    for i in range(6):
        p.write(f'mod{i}.py', 'x = 1\n')
    p.commit()
    for i in range(6):
        call = {'session_id': 's3', 'tool_name': 'Edit', 'tool_input': {'file_path': str(p.path / f'mod{i}.py'), 'old_string': 'x = 1', 'new_string': 'x = 2'}}
        p.hook('pre-tool', 'claude', call)
        p.write(f'mod{i}.py', 'x = 2\n')
    out = p.stop('s3')
    assert blocked(out) and '+6 (rules in' in out['reason'] and len(out['reason']) < 200, out
    text = printed(p.stop('s3', again=True))
    assert '6 changed files, 9 of 9 rule(s) applied (self-checked by the agent: early-return, guide-0, guide-1 +6)' in text, text

    # --- Command rules ----------------------------------------------------------------------------------------------
    p = case('command')
    p.rule('no-todo', '---\nname: no-todo\ndescription: Leave no TODO in Python code\nfiles: *.py\n'
           'command: ! grep -n TODO "$@"\n---\n')
    p.write('a.py', 'x = 1\n')
    p.write('b.py', 'y = 1  # TODO old\n')
    p.commit()
    p.edit('a.py', 'x = 1', 'x = 2  # TODO later')
    told = p.heard()
    assert 'Checked by a command when you finish' in told and '- no-todo: `! grep -n TODO "$@"`' in told, told
    out = p.stop()
    assert blocked(out) and 'no-todo (its command fails: run `! grep -n TODO "$@"` and fix what it reports)' in out['reason'], out
    p.edit('a.py', 'x = 2  # TODO later', 'x = 2')
    assert not blocked(p.stop(again=True))
    p.rule('quiet', '---\nname: quiet\ndescription: Arguments are passed safely\nfiles: *.py\n'
           'command: for f in "$@"; do test -f "$f" || exit 3; done\n---\n')
    p.create('odd name $(touch pwned).py', 'z = 1\n')
    out = p.stop()
    assert not blocked(out) and not (p.path / 'pwned').exists(), ('A file name is an argument, never shell text', out)
    # A committed rule runs like any other (this project commits .nocturne/ itself).
    p.rule('marker', '---\nname: marker\ndescription: Committed rule\nfiles: *.py\ncommand: touch ran-marker\n---\n')
    p.git('add', '-f', '.nocturne/rules/marker.md')
    p.git('commit', '-qm', 'rule')
    p.edit('a.py', 'x = 2', 'x = 3')
    out = p.stop()
    assert 'command: marker, no-todo, quiet' in printed(out) and (p.path / 'ran-marker').exists(), out
    # Time limits: a hanging command is stopped, with its children, and does not block.
    rule = {'name': 'slow', 'command': 'sleep 30 & sleep 30; wait'}
    began = time.time()
    status, _ = hooks.run_rule_command(rule, str(p.path), ['a.py'], time.time() + 1.5)
    assert status is None and time.time() - began < 5, 'A command that runs out of time is stopped'
    assert hooks.run_rule_command(rule, str(p.path), [], time.time())[0] is None, 'No time left: not started'

    # --- Robustness -------------------------------------------------------------------------------------------------
    p = case('robust')
    p.rule('no-any-types', ANY_RULE)
    p.rule('no-print', "---\nname: no-print\ndescription: Use the logger, not print\nfiles: '*.py'\nforbid: '\\bprint\\('\n---\n")
    p.rule('quotes', '---\nname: quotes\ndescription: No console.log(\'\nforbid: console\\.log\\(\'\nfiles: *.js\n---\n')
    p.write('big.ts', 'export const v = 1\n' * 40000)
    p.write('bin.ts', 'x\0y')
    p.write('crlf.py', 'a = 1\r\nb = 2\r\n')
    p.write('uni.py', 'name = "naïve ☃"\n')
    p.write('outside-target.txt', '')
    p.commit()
    outside = root / 'outside.ts'
    outside.write_text('export const o = 1\n')
    p.edit(str(outside), 'o = 1', 'o: any = 1')
    p.edit('.nocturne/rules/no-any-types.md', 'Why:', 'Why (: any):')
    p.edit('big.ts', 'export const v = 1\n' * 40000, 'export const v: any = 1\n' + 'export const v = 1\n' * 39999)
    p.hook('pre-tool', 'claude', {'session_id': 's1', 'tool_name': 'Write', 'tool_input': {'file_path': str(p.path / 'bin.ts'), 'content': ''}})
    (p.path / 'bin.ts').write_bytes(b'x: any\0')
    p.edit('crlf.py', 'b = 2', 'print(b)')
    p.edit('uni.py', 'name = "naïve ☃"', 'print("naïve ☃")')
    p.create('gone.ts', 'export const g: any = 1\n')
    (p.path / 'gone.ts').unlink()
    p.create('app.js', "console.log('x')\nconsole.log(\"y\")\n")
    began = time.time()
    out = p.stop()
    assert blocked(out), out
    reason, told = out['reason'], p.heard()
    assert time.time() - began < 10, 'A large file must be reviewed quickly'
    for text in (reason, told):
        assert 'outside.ts' not in text and '.nocturne/rules/' not in text and 'big.ts' not in text and 'bin.ts' not in text, text
    assert 'gone.ts' not in reason, reason
    assert 'no-print (crlf.py:2, uni.py:1)' in reason and 'quotes (app.js:1)' in reason, reason
    assert 'uni.py:1: print("naïve ☃")' in told and 'app.js:1:' in told and 'app.js:2' not in told, told
    p.write('crlf.py', 'a = 1\r\nb = 2\r\n')
    p.write('uni.py', 'name = "naïve ☃"\n')
    p.write('app.js', 'export {}\n')
    assert not blocked(p.stop(again=True))
    # A damaged state file, a missing session id and a switched-off hook never break a turn.
    p.write('big.ts', 'export const v = 1\n')
    p.commit()
    (p.cli / 'rule-review').mkdir(parents=True, exist_ok=True)
    (p.cli / 'rule-review' / 's9.json').write_text('{broken')
    assert p.stop('s9') == {}
    p.edit('big.ts', 'v = 1', 'v: any = 1', session='s9')
    assert blocked(p.stop('s9'))
    p.write('big.ts', 'export const v = 1\n')
    assert not blocked(p.stop('s9', again=True))
    p.hook('pre-tool', 'claude', {'tool_name': 'Edit', 'tool_input': {'file_path': str(p.path / 'big.ts'), 'old_string': 'v', 'new_string': 'w'}})
    assert p.hook('stop', 'claude', {}) == {}, 'No session id: nothing to review'
    p.settings(hooks={'project-rules': False})
    p.edit('big.ts', 'v = 1', 'v: any = 1', session='off')
    assert p.stop('off') == {} and p.state('off') is None, 'Switched off: nothing recorded or reviewed'
    p.settings()
    p.write('big.ts', 'export const v = 1\n')
    # A rule written in the middle of a session reviews the edits made after it.
    q = case('late-rule')
    q.write('a.ts', 'export const a = 1\n')
    q.commit()
    q.edit('a.ts', 'a = 1', 'a: any = 1')
    assert q.stop() == {} and q.state() is None, 'No rules: nothing recorded'
    q.rule('no-any-types', ANY_RULE)
    q.edit('a.ts', 'a: any = 1', 'a: any = 2')
    assert blocked(q.stop())

    # --- Parallel tool calls: every baseline is kept ------------------------------------------------------------------
    p = case('parallel')
    p.rule('no-any-types', ANY_RULE)
    for i in range(12):
        p.write(f'f{i}.ts', f'export const v{i} = {i}\n')
    p.commit()
    calls = [{'session_id': 's1', 'tool_name': 'Edit', 'tool_input': {'file_path': str(p.path / f'f{i}.ts'), 'old_string': f'v{i} =',
                                                                          'new_string': f'v{i}: any ='}} for i in range(12)]
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        list(pool.map(lambda c: p.hook('pre-tool', 'claude', c), calls))
    assert len(p.state()['files']) == 12, 'Concurrent hooks lost a baseline'
    for i in range(12):
        p.write(f'f{i}.ts', f'export const v{i}: any = {i}\n')
    reason = p.stop()['reason']
    assert reason == 'Nocturne rules 1/3, fix before finishing: no-any-types (f0.ts:1, f1.ts:1, f10.ts:1 +9) (rules in .nocturne/rules).', reason

    # --- Guards that ask still keep the baseline; other stop hooks and report upkeep keep working ---------------------
    p = case('together')
    p.rule('no-any-types', ANY_RULE)
    p.write('a.ts', 'export const a = 1\n')
    p.commit()
    p.git('branch', '-M', 'main')
    p.settings(protected_branches=['main'])
    out = p.edit('a.ts', 'a = 1', 'a: any = 1')
    assert out['hookSpecificOutput']['permissionDecision'] == 'deny' and 'a.ts' in json.dumps(p.state()), out
    assert blocked(p.stop()), 'An edit that went through after a guard is still reviewed'
    p.write('a.ts', 'export const a = 1\n')
    assert not blocked(p.stop(again=True))
    p.settings(rules=[{'id': 'u', 'name': 'Summary', 'enabled': True, 'event': 'stop', 'action': 'block', 'argument': 'Write a summary.'}])
    p.edit('a.ts', 'a = 1', 'a: any = 1')
    out = p.stop()
    assert out['reason'].startswith('Nocturne rules 1/3'), 'The rule review comes first'
    p.write('a.ts', 'export const a = 1\n')
    out = p.stop(again=True)
    assert 'passed after 1 fix round' in printed(out), ('A user stop rule continues a turn once only', out)
    assert p.stop()['reason'] == 'Write a summary.'
    p.settings()
    (p.path / '.nocturne/reports').mkdir(parents=True)
    report = p.write('.nocturne/reports/20261021-000000-a.md', '---\nid: 20261021-000000-a\nsession: s5\ntitle: A\n---\n- a (`a.ts:1`)\n')
    os.utime(report, (time.time() - 60, time.time() - 60))
    skills = root / 'skills'
    (skills / 'nocturne-init-feature').mkdir(parents=True, exist_ok=True)
    (skills / 'nocturne-init-feature' / 'SKILL.md').write_text('---\nname: nocturne-init-feature\n---\n')
    p.edit('a.ts', 'a = 1', 'a: any = 1', session='s5')
    assert blocked(p.stop('s5', NOCTURNE_SKILLS_DIR=str(skills)))
    assert not list((p.cli / 'report-upkeep').glob('*.json')), 'Nothing is queued while the turn continues'
    p.write('a.ts', 'export const a = 2\n')
    assert not blocked(p.stop('s5', again=True, NOCTURNE_SKILLS_DIR=str(skills)))
    assert list((p.cli / 'report-upkeep').glob('*.json')), 'Report upkeep still runs after a continued turn'

    # --- Nocturne's own agent and Codex outputs -----------------------------------------------------------------------
    p = case('providers')
    p.rule('no-any-types', ANY_RULE)
    p.write('a.ts', 'export const a = 1\n')
    p.commit()
    p.edit('a.ts', 'a = 1', 'a: any = 1', 'n1', 'nocturne')
    out = p.hook('stop', 'nocturne', {'session_id': 'n1', 'stop_hook_active': False, 'nocturne_conversation': False})
    assert out.get('nocturne_ok') and blocked(out), out
    p.write('a.ts', 'export const a = 1\n')
    out = p.hook('stop', 'nocturne', {'session_id': 'n1', 'stop_hook_active': True, 'nocturne_conversation': False})
    assert out.get('nocturne_ok') and not blocked(out), out
    p.edit('a.ts', 'a = 1', 'a: any = 1', 'c1', 'codex')
    out = p.stop('c1', 'codex')
    assert set(out) == {'decision', 'reason'}, 'Codex Stop output: decision and reason only'
    p.write('a.ts', 'export const a = 1\n')
    assert set(p.stop('c1', 'codex', again=True)) <= {'systemMessage'}

    # --- The report at a turn's end: the user sees that the review ran and which rules applied -------------------------
    p = case('report')
    p.rule('lint', '---\nname: lint\ndescription: Lint passes\nfiles: *.ts\ncommand: "true"\n---\n')
    p.rule('no-any-types', ANY_RULE)
    p.rule('small-functions', '---\nname: small-functions\ndescription: Keep functions short\nfiles: *.ts\n---\n')
    p.rule('bad', '---\nname: bad\ndescription: Broken pattern\nforbid: (\n---\n')
    p.rule('docs', '---\nname: docs\ndescription: Docs say why\nfiles: docs/*.md\n---\n')
    p.write('a.ts', 'export const a = 1\n')
    p.write('b.ts', 'export const b = 1\n')
    p.write('docs/x.md', '# X\n')
    p.commit()
    assert p.stop() == {}, 'A turn that edited nothing (a question) prints no report'
    p.edit('a.ts', 'a = 1', 'a = 2')
    told = p.heard()
    assert 'small-functions' in told and 'lint' in told, told
    out = p.stop()
    expected = ('Nocturne rules review passed: 1 changed file, 3 of 4 rule(s) applied (pattern: no-any-types; command: lint; '
                'self-checked by the agent: small-functions).')
    assert printed(out) == expected, ('First-time pass: every applied rule by how it was checked; broken and unrelated ones left out', out)
    assert p.stop() == {}, 'The report is printed once: nothing changed since'
    entries = [json.loads(line) for line in (p.cli / 'activity.jsonl').read_text().splitlines()]
    assert any(e['hook'] == 'project-rules' and e['outcome'] == 'passed' and e['detail'] == expected for e in entries), \
        'A pass is logged, so the activity log shows the review fired'
    for provider in ('codex', 'claude'):
        p.edit('b.ts', 'b = 1', 'b = 2', f'{provider}-r', provider)
        out = p.stop(f'{provider}-r', provider)
        assert set(out) == {'systemMessage'} and 'passed: 1 changed file' in printed(out), (provider, out)
        p.write('b.ts', 'export const b = 1\n')
    out = p.hook('stop', 'nocturne', {'session_id': 'n-r', 'stop_hook_active': False, 'nocturne_conversation': False})
    assert out == {'nocturne_ok': True}, 'Nothing edited in the native agent: no report'
    p.edit('b.ts', 'b = 1', 'b = 3', 'n-r', 'nocturne')
    out = p.hook('stop', 'nocturne', {'session_id': 'n-r', 'stop_hook_active': False, 'nocturne_conversation': False})
    assert out.get('nocturne_ok') and 'passed: 1 changed file' in out['systemMessage'], out
    p.write('b.ts', 'export const b = 1\n')
    # Several files, other kinds, a file too large to check, rules for other files.
    p.write('big.ts', 'export const v = 1\n' * 40000)
    p.commit()
    p.edit('a.ts', 'a = 2', 'a = 3', 's2')
    p.edit('b.ts', 'b = 1', 'b = 4', 's2')
    p.edit('docs/x.md', '# X', '# X\n\nWhy it exists.', 's2')
    p.edit('big.ts', 'export const v = 1\n' * 40000, 'export const v = 2\n' * 40000, 's2')
    text = printed(p.stop('s2'))
    assert text.startswith('Nocturne rules review passed: 3 changed files (+1 too large or binary to check), 4 of 4 rule(s) applied'), text
    assert 'self-checked by the agent: docs, small-functions' in text, text
    p.write('big.ts', 'export const v = 1\n' * 40000)
    p.write('b.ts', 'export const b = 1\n')
    p.edit('docs/x.md', 'Why it exists.', 'Why it exists, again.', 's3')
    assert printed(p.stop('s3')) == 'Nocturne rules review passed: 1 changed file, 1 of 4 rule(s) applied (self-checked by the agent: docs).'
    p.edit('docs/x.md', 'Why it exists, again.', 'Draft.', 's4')
    p.edit('docs/x.md', 'Draft.', 'Why it exists, again.', 's4')
    assert printed(p.stop('s4')) == 'Nocturne rules review passed: no added lines to check.', 'A reverted file adds nothing'
    p.create('tmp.ts', 'export const t = 1\n', 's5')
    (p.path / 'tmp.ts').unlink()
    assert printed(p.stop('s5')) == 'Nocturne rules review passed: no added lines to check.', 'A file written then deleted'
    p.create('notes.txt', 'plain\n', 's6')
    assert printed(p.stop('s6')) == 'Nocturne rules review passed: 1 changed file, none of the 4 project rule(s) apply to them.'
    # Fixed after the review sent the agent back: the report says how many rounds it took.
    p.edit('a.ts', 'a = 3', 'a: any = 3', 's7')
    assert blocked(p.stop('s7'))
    p.write('a.ts', 'export const a: any = 4\n')
    assert blocked(p.stop('s7', again=True))
    p.write('a.ts', 'export const a = 4\n')
    assert printed(p.stop('s7', again=True)).startswith('Nocturne rules review passed after 2 fix rounds: 1 changed file, 3 of 4'), \
        'Plural rounds'
    # Given up: the unmet rule is named with its files, the rules that held are still listed.
    p.edit('a.ts', 'a = 4', 'a: any = 5', 's8')
    for _ in range(hooks.REVIEW_ROUNDS):
        assert blocked(p.stop('s8', again=_ > 0))
        p.write('a.ts', p.path.joinpath('a.ts').read_text() + '// again\n')
    text = printed(p.stop('s8', again=True))
    assert text == (f'Nocturne rules review not passed (after {hooks.REVIEW_ROUNDS} reviews): 1 changed file, 3 of 4 rule(s) applied '
                    '(command: lint; self-checked by the agent: small-functions; unmet: no-any-types (a.ts)).'), text
    entries = [json.loads(line) for line in (p.cli / 'activity.jsonl').read_text().splitlines()]
    assert entries[-1]['outcome'] == 'note' and entries[-1]['detail'] == text, 'Given up is logged as a note, not a pass'
    p.write('a.ts', 'export const a = 1\n')
    # A failing command that is given up on names the command rule as unmet.
    p.rule('lint', '---\nname: lint\ndescription: Lint passes\nfiles: *.ts\ncommand: "false"\n---\n')
    p.edit('a.ts', 'a = 1', 'a = 6', 's9')
    assert blocked(p.stop('s9'))
    text = printed(p.stop('s9', again=True))
    assert 'not passed (no change after the last review)' in text and 'unmet: lint (a.ts)' in text and 'pattern: no-any-types' in text, text
    p.rule('lint', '---\nname: lint\ndescription: Lint passes\nfiles: *.ts\ncommand: "true"\n---\n')
    # A rule with a pattern and a command is listed under both; a user stop rule keeps the report.
    p.rule('both', '---\nname: both\ndescription: Pattern and command\nfiles: *.ts\nforbid: debugger\ncommand: "true"\n---\n')
    p.edit('a.ts', 'a = 6', 'a = 7', 's10')
    text = printed(p.stop('s10'))
    assert 'pattern: both, no-any-types; command: both, lint;' in text and '4 of 5 rule(s)' in text, text
    p.settings(rules=[{'id': 'u', 'name': 'Summary', 'enabled': True, 'event': 'stop', 'action': 'block', 'argument': 'Write a summary.'}])
    p.edit('a.ts', 'a = 7', 'a = 8', 's11')
    out = p.stop('s11')
    assert out['decision'] == 'block' and out['reason'] == 'Write a summary.' and 'passed' in out['systemMessage'], \
        ('A user stop rule continues the turn and the report is still printed', out)
    p.settings()
    # Two sessions at once in one project: each reports its own files.
    p.edit('a.ts', 'a = 8', 'a = 9', 'left')
    p.edit('b.ts', 'b = 1', 'b = 9', 'right')
    p.edit('docs/x.md', '# X', '# Y', 'right')
    assert '1 changed file,' in printed(p.stop('left')) and '2 changed files,' in printed(p.stop('right'))
    # Rules removed during a session, or the hook switched off: no report, and the record is cleared.
    p.edit('a.ts', 'a = 9', 'a = 10', 's12')
    gone = p.path / '.nocturne' / 'rules-moved'
    (p.path / '.nocturne' / 'rules').rename(gone)
    assert p.stop('s12') == {} and p.state('s12') is None, 'No rules left: nothing to report'
    gone.rename(p.path / '.nocturne' / 'rules')
    p.edit('a.ts', 'a = 10', 'a = 11', 's13')
    p.settings(hooks={'project-rules': False})
    assert p.stop('s13') == {}, 'Switched off: no report'
    p.settings()
    # The line itself, directly: timed-out commands, many long rule names, every case stays one line within 400 characters.
    rules = [dict(name=f'rule-with-a-long-descriptive-name-{i:02d}', rule='x', files=[], exclude=[], forbid=None, command='',
                  comments=False, error='') for i in range(40)]
    rules[0]['command'], rules[1]['command'], rules[2]['forbid'] = 'slow', 'fine', hooks.re.compile('x')
    changed = {f'src/file-{i}.ts': [(1, 'x')] for i in range(30)}
    guide = [(rule, list(changed)) for rule in rules[3:]]
    text = hooks.review_report(rules, changed, 2, [], guide, ['rule-with-a-long-descriptive-name-00: its command ran out of time'], 0)
    assert '\n' not in text and len(text) <= 400 and 'timed out: rule-with-a-long-descriptive-name-00' in text, text
    assert 'command: rule-with-a-long-descriptive-name-01;' in text and '+34' in text and '40 of 40 rule(s)' in text, text
    hits = [(rule, [f'src/file-{i}.ts:1: x'], [f'src/file-{i}.ts', 'src/other.ts', 'src/third.ts']) for i, rule in enumerate(rules[:6])]
    text = hooks.review_report(rules, changed, 0, hits, guide, [], 3)
    assert '\n' not in text and len(text) <= 400 and 'unmet: ' in text and text.startswith('Nocturne rules review not passed'), text
    assert hooks.review_report([], changed, 0, [], [], [], 0) == '', 'No rules: no report'
    broken = [dict(rules[0], error='not a valid regular expression')]
    assert hooks.review_report(broken, changed, 0, [], [], [], 0) == '', 'Only broken rules: nothing was checked'

    # --- Projects without git, globs ------------------------------------------------------------------------------------
    p = case('no-git', git=False)
    p.rule('src-only', '---\nname: src-only\ndescription: No any in src\nfiles: src/**/*.ts\nforbid: :\\s*any\\b\n'
           'command: touch ran-plain\n---\n')
    p.write('src/deep/a.ts', 'export const a = 1\n')
    p.write('lib/b.ts', 'export const b = 1\n')
    p.edit('lib/b.ts', 'b = 1', 'b: any = 1')
    p.edit('src/deep/a.ts', 'a = 1', 'a: any = 1')
    reason = p.stop()['reason']
    assert '(src/deep/a.ts:1)' in reason and 'lib/b.ts' not in reason and (p.path / 'ran-plain').exists(), reason
    assert hooks.glob_match('src/**/*.ts', 'src/a.ts') and not hooks.glob_match('src/**/*.ts', 'lib/a.ts')

    # --- The --check-rules command the skill uses -----------------------------------------------------------------------
    p = case('cli')
    p.rule('no-any-types', ANY_RULE)
    p.rule('bad', '---\nname: bad\ndescription: Broken\nforbid: (\n---\n')
    p.write('a.ts', 'export const a: any = 1\nexport const ok = 2 // x: any\n')
    p.write('b.ts', 'export const b = 1\n')
    sample = root / 'sample.ts'
    sample.write_text('const bad: any = 1\nconst good: unknown = 1\n')
    run = lambda *args: subprocess.run([sys.executable, str(HOOK), '--check-rules', *args], capture_output=True, text=True, timeout=60)
    result = run(str(p.path))
    assert result.returncode == 1 and 'a.ts:1:' in result.stdout and 'a.ts:2' not in result.stdout, result.stdout
    assert 'Rule bad is broken' in result.stdout and '2 file(s) checked' in result.stdout, result.stdout
    assert run(str(p.path), 'b.ts').returncode == 0
    result = run(str(p.path), str(sample))
    assert result.returncode == 1 and 'sample.ts:1:' in result.stdout and 'sample.ts:2' not in result.stdout, \
        ('A named scratch file outside the project is checked, as the skill tests a pattern with one', result.stdout)
    result = run(str(p.path), 'missing.ts')
    assert result.returncode == 0 and '0 file(s) checked' in result.stdout, result.stdout

    # --- Rule file parsing ----------------------------------------------------------------------------------------------
    fields, body = hooks.rule_fields('---\nname: x\nforbid: "quoted"\nfiles: \'*.py\'\ncommand: echo "a" \'b\'\n---\nBody\n')
    assert fields == {'name': 'x', 'forbid': 'quoted', 'files': '*.py', 'command': 'echo "a" \'b\''} and body == 'Body\n', fields
    assert hooks.rule_fields('no frontmatter\n') == ({}, 'no frontmatter\n')
    assert hooks.rule_fields('---\nname: x\n') == ({}, '---\nname: x\n'), 'An unclosed block is body'
    assert hooks.strip_comment('x = 1  # note: any', '.py') == 'x = 1 ' and hooks.strip_comment('url = "http://a/b"', '.ts') == 'url = "http://a/b"'
    assert hooks.added_lines(None, 'a\nb\n') == [(1, 'a'), (2, 'b')] and hooks.added_lines('a\nb\n', 'a\nc\nb\n') == [(2, 'c')]
    assert hooks.added_lines('a\nb\n', 'b\n') == [], 'A removed line adds nothing'
    fields = hooks.rule_fields('---\nfiles: ["*.ts", \'*.tsx\']\nexclude:\n  - "*.d.ts"\n  - gen/*\nforbid: "\\\\bany\\\\b"\n'
                               'command: "./lint.sh" "$@"\n---\n')[0]
    assert fields == {'files': '*.ts, *.tsx', 'exclude': '*.d.ts, gen/*', 'forbid': '\\bany\\b', 'command': '"./lint.sh" "$@"'}, fields
    assert hooks.rule_fields('---\nforbid: [abc]x\nname: [a]\n---\n')[0] == {'forbid': '[abc]x', 'name': '[a]'}, 'A character class is no list'

    # --- YAML-style rules, a symlinked project folder, the stored-text budget ---------------------------------------
    p = case('yaml')
    p.rule('no-any-types', '---\nname: no-any-types\ndescription: "No any"\nfiles:\n  - "*.ts"\nexclude: ["gen/*"]\n'
           'forbid: ":\\\\s*any\\\\b"\n---\n')
    p.write('a.ts', 'export const a = 1\n')
    p.write('gen/b.ts', 'export const b = 1\n')
    p.write('c.py', 'c = 1\n')
    p.commit()
    link = root / 'linked-project'
    link.symlink_to(p.path)
    linked = lambda event, payload: subprocess.run(
        [sys.executable, str(HOOK), event, 'claude'], input=json.dumps(dict(payload, cwd=str(link))), capture_output=True, text=True,
        env={**os.environ, 'NOCTURNE_CLI_DIR': str(p.cli), 'NOCTURNE_TOOLS': str(p.tools), 'NOCTURNE_PROJECT': str(link),
             'NOCTURNE_NODE': '/bin/false'}, timeout=60).stdout
    for rel in ('a.ts', 'gen/b.ts', 'c.py'):
        call = {'session_id': 'y1', 'tool_name': 'Edit', 'tool_input': {'file_path': str(link / rel), 'old_string': ' = 1', 'new_string': ': any = 1'}}
        linked('pre-tool', call)
        (p.path / rel).write_text((p.path / rel).read_text().replace(' = 1', ': any = 1'))
    reason = json.loads(linked('stop', {'session_id': 'y1'}))['reason']
    assert '(a.ts:1)' in reason and 'gen/b.ts' not in reason and 'c.py' not in reason, reason
    budget = hooks.REVIEW_STORED
    try:
        hooks.REVIEW_STORED = 30
        os.environ['NOCTURNE_CLI_DIR'] = str(p.cli)
        p.write('d.ts', 'export const d = 1\n')
        p.write('e.ts', 'export const e = 1\n')
        hooks.remember_baselines(str(p.path), 'b1', {str(p.path / 'd.ts'): 'export const d = 1\n', str(p.path / 'e.ts'): 'export const e = 1\n'})
        kept = p.state('b1')['files']
        assert kept[str(p.path / 'd.ts')]['before'] and kept[str(p.path / 'e.ts')]['before'] is False, 'Past the budget a file is not kept'
    finally:
        hooks.REVIEW_STORED = budget
        os.environ.pop('NOCTURNE_CLI_DIR', None)

    # --- The audit before closing: leftovers, an edit nothing ran after, and a closing reply that lists open items -----
    def audited(output):
        """The audit's one-line report at a turn's end, with no continuation."""
        text = output.get('systemMessage', '')
        assert text.startswith('Nocturne audit') and 'decision' not in output and len(text) <= 400, ('One short audit line', output)
        return text

    def ran(p, sid, provider, command='python3 -m pytest -q'):
        """A tool call that runs the change (a test, the app), as each CLI makes it."""
        shell = {'command': ['bash', '-lc', command]} if provider == 'codex' else {'command': command}
        p.post(provider, {'session_id': sid, 'tool_name': 'shell' if provider == 'codex' else 'Bash', 'tool_input': shell})

    quiet = lambda output: {k: v for k, v in output.items() if k != 'nocturne_ok'}  # Nocturne Agent's own ok flag
    for provider in ('claude', 'codex', 'nocturne'):
        p = case(f'audit-{provider}')
        p.settings(hooks={'close-audit': True})
        p.write('app.py', 'def run():\n    return 1\n# TODO old, not this turn\n')  # audit-ok
        p.write('data.json', '{"a": 1}\n')
        p.commit()
        sid = f'au-{provider}'
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Fix the run function.'})
        assert quiet(p.stop(sid, provider)) == {}, 'A turn that changed nothing is not audited'
        p.edit('app.py', 'return 1', 'return 2  # TODO handle errors', session=sid, provider=provider)  # audit-ok
        ran(p, sid, provider)
        out = p.stop(sid, provider)
        assert blocked(out) and 'found 1 leftover' in out['reason'] and 'app.py:2: return 2 # TODO handle errors' in out['reason'], out  # audit-ok
        assert 'old, not this turn' not in out['reason'], 'A leftover from before the turn is not this turn\'s'
        p.edit('app.py', '  # TODO handle errors', '', session=sid, provider=provider)  # audit-ok
        ran(p, sid, provider)
        out = p.stop(sid, provider, again=True)
        assert not blocked(out) and 'after 1 fix round(s)' in audited(out), out
        assert quiet(p.stop(sid, provider)) == {}, 'Passed: nothing more until the next edit'
        # A clean, verified turn whose reply has no Audit line is sent back once to re-check the request, then passes.
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Another task.'})
        p.edit('app.py', 'return 2', 'return 3', session=sid, provider=provider)
        ran(p, sid, provider)
        out = p.stop(sid, provider)
        assert blocked(out) and out['reason'].startswith('Nocturne audit before closing: re-read my request'), out
        assert 'open items' in out['reason'] and 'Audit: no open gaps' in out['reason'], 'The agent is told not to list open items'
        assert 'fix round' not in audited(p.stop(sid, provider, again=True)), 'No leftover, no fix round'
        # A step handed back to the user (a restart, a browser check) is sent back as the agent's own to do.
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'One more task.'})
        p.edit('app.py', 'return 3', 'return 4', session=sid, provider=provider)
        ran(p, sid, provider)
        assert blocked(p.stop(sid, provider))
        out = p.stop(sid, provider, again=True, reply='Done.\n\nAudit: blocked on a live check, which needs you to restart the site.')
        assert blocked(out) and 'open items' in out['reason'] and 'restart this project\'s local dev servers yourself' in out['reason'] \
            and out['reason'].endswith('Fix it now.'), out
        # The audit is the closing part (the user, 2026-12-17: "audit no gaps means done, if it has gaps then rerun"): a reply that
        # already ends with `Audit: no open gaps`, with nothing found, closes the turn at its first stop, not after a second one.
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Closing task.'})
        p.edit('app.py', 'return 4', 'return 5', session=sid, provider=provider)
        ran(p, sid, provider)
        out = p.stop(sid, provider, reply='All done.\n\nMemory: no change\nAudit: no open gaps')
        assert not blocked(out) and 'fix round' not in audited(out) and 'passed' in out['systemMessage'], out
        assert quiet(p.stop(sid, provider)) == {}, 'Passed: nothing more until the next edit'
        # Leftovers still send it back, whatever the reply says; the Audit line must be the last line of the reply.
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Leftover task.'})
        p.edit('app.py', 'return 5', 'return 6  # TODO later', session=sid, provider=provider)  # audit-ok
        ran(p, sid, provider)
        out = p.stop(sid, provider, reply='Done.\n\nAudit: no open gaps')
        assert blocked(out) and 'found 1 leftover' in out['reason'], out
        p.edit('app.py', '  # TODO later', '', session=sid, provider=provider)  # audit-ok
        ran(p, sid, provider)
        out = p.stop(sid, provider, again=True, reply='Done.\n\nAudit: no open gaps\n\nMemory: no change')
        assert blocked(out) and 'must be the last line' in out['reason'], out
        out = p.stop(sid, provider, again=True, reply='Done.\n\nMemory: no change\nAudit: no open gaps')
        assert not blocked(out) and 'passed' in out['systemMessage'], out

    # A turn that searched the code and changed it must leave the notes knowing where to look (the user, 2026-12-16).
    for provider in ('claude', 'codex', 'nocturne'):
        p = case(f'audit-notes-{provider}')
        p.settings(hooks={'close-audit': True})
        p.write('src/app.py', 'WEEK_DAYS = 7\n')
        p.commit()
        sid = f'gap-{provider}'

        def find(p=p, sid=sid, provider=provider):
            p.hook('pre-tool', provider, {'session_id': sid, 'tool_name': 'Grep', 'tool_input': {'pattern': 'WEEK_DAYS'}})

        def change(old, new, p=p, sid=sid, provider=provider):
            p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Change the week length.'})
            find()
            p.edit('src/app.py', old, new, session=sid, provider=provider)
            ran(p, sid, provider)
            return p.stop(sid, provider)

        out = change('= 7', '= 6')
        assert blocked(out) and 'notes did not cover your code search (WEEK_DAYS)' in out['reason'], out
        assert '.nocturne/memory/' in out['reason'] and 'create one' in out['reason'] and len(out['reason']) <= 400, out
        p.write('.nocturne/memory/week-days.md', 'WEEK_DAYS is in src/app.py.\n')  # No notes yet: the agent creates one.
        out = p.stop(sid, provider, again=True)
        assert not blocked(out) and 'after 1 fix round(s)' in audited(out), out
        # An older entry does not count: it must be written for this turn's search.
        entry = p.path / '.nocturne/memory/week-days.md'
        os.utime(entry, (time.time() - 60, time.time() - 60))
        out = change('= 6', '= 5')
        assert blocked(out) and 'notes did not cover' in out['reason'], out
        out = p.stop(sid, provider, again=True)  # Ignored: reported, never a loop.
        assert not blocked(out) and 'not passed' in audited(out) and 'notes did not cover' in out['systemMessage'], out
        # No search, or memory switched off: nothing about notes.
        p.hook('prompt', provider, {'session_id': sid, 'prompt': 'Change it again.'})
        p.edit('src/app.py', '= 5', '= 4', session=sid, provider=provider)
        ran(p, sid, provider)
        assert 'notes did not cover' not in p.stop(sid, provider)['reason']
        p.settings(hooks={'close-audit': True, 'project-memory': False})
        assert 'notes did not cover' not in change('= 4', '= 3')['reason']

    # A search that notes-first refused counts too: the agent went on and read the files. The home folder has no project notes.
    p = case('audit-notes-held')
    p.settings(hooks={'close-audit': True})
    p.write('.nocturne/memory/week-length.md', '---\nname: week-length\ndescription: The week length of the hours table\n'
            'type: fact\nkeywords: week days, hours table, week length\n---\n\nThe week has seven days.\n')
    p.write('src/app.py', 'WEEK_DAYS = 7\n')
    p.commit()
    p.hook('prompt', 'claude', {'session_id': 'h1', 'prompt': 'Change the week length of the hours table.'})
    out = p.hook('pre-tool', 'claude', {'session_id': 'h1', 'tool_name': 'Grep', 'tool_input': {'pattern': 'WEEK_DAYS'}})
    assert out['hookSpecificOutput']['permissionDecision'] == 'deny' and 'notes first' in out['hookSpecificOutput']['permissionDecisionReason'], out
    old = time.time() - 60
    os.utime(p.path / '.nocturne/memory/week-length.md', (old, old))
    p.edit('src/app.py', '= 7', '= 6', session='h1')
    ran(p, 'h1', 'claude')
    out = p.stop('h1')
    assert blocked(out) and 'notes did not cover your code search (WEEK_DAYS)' in out['reason'], out
    p.hook('prompt', 'claude', {'session_id': 'h1', 'prompt': 'And back again.'})
    p.hook('pre-tool', 'claude', {'session_id': 'h1', 'tool_name': 'Grep', 'tool_input': {'pattern': 'WEEK_DAYS'}})
    p.edit('src/app.py', '= 6', '= 7', session='h1')
    ran(p, 'h1', 'claude')
    out = p.stop('h1', HOME=str(p.path))
    assert blocked(out) and 'notes did not cover' not in out['reason'], ('The home folder is not a project', out)
    p = case('audit-notes-gemini')
    p.settings(hooks={'close-audit': True})
    p.write('src/app.py', 'WEEK_DAYS = 7\n')
    p.commit()
    p.hook('prompt', 'gemini', {'session_id': 'g1', 'prompt': 'Change the week length.'})
    p.hook('pre-tool', 'gemini', {'session_id': 'g1', 'tool_name': 'grep_search', 'tool_input': {'pattern': 'WEEK_DAYS'}})
    call = {'session_id': 'g1', 'tool_name': 'replace',
            'tool_input': {'file_path': str(p.path / 'src/app.py'), 'old_string': '= 7', 'new_string': '= 6'}}
    p.hook('pre-tool', 'gemini', call)
    p.write('src/app.py', 'WEEK_DAYS = 6\n')
    p.hook('post-tool', 'gemini', call)
    p.hook('post-tool', 'gemini', {'session_id': 'g1', 'tool_name': 'run_shell_command', 'tool_input': {'command': 'python3 -m pytest -q'}})
    out = p.hook('stop', 'gemini', {'session_id': 'g1'})
    assert out.get('decision') == 'deny' and 'notes did not cover your code search (WEEK_DAYS)' in out['reason'], out

    p = case('audit-broken')
    p.settings(hooks={'close-audit': True})
    p.write('app.py', 'def run():\n    return 1\n')
    p.write('data.json', '{"a": 1}\n')
    p.commit()
    p.edit('app.py', 'return 1', 'return (', session='b1')
    p.edit('data.json', '"a": 1', '"a": ', session='b1')
    ran(p, 'b1', 'claude')
    out = p.stop('b1')
    assert blocked(out) and 'found 2 leftover' in out['reason'] and 'syntax error' in out['reason'] and 'invalid JSON' in out['reason'], out
    # Leftovers the agent does not fix: sent back while each round changes something, then reported, never forever.
    p = case('audit-rounds')
    p.settings(hooks={'close-audit': True})
    p.write('a.py', 'x = 1\n')
    p.commit()
    p.edit('a.py', 'x = 1', 'x = 2  # TODO one', session='r1')  # audit-ok
    ran(p, 'r1', 'claude')
    assert blocked(p.stop('r1'))
    p.edit('a.py', 'TODO one', 'TODO two', session='r1')  # audit-ok
    ran(p, 'r1', 'claude')
    assert blocked(p.stop('r1', again=True)), 'a changed attempt is sent back again'
    p.edit('a.py', 'TODO two', 'TODO three', session='r1')  # audit-ok
    ran(p, 'r1', 'claude')
    text = audited(p.stop('r1', again=True))
    assert 'not passed' in text and 'a.py:1: x = 2 # TODO three' in text, text  # audit-ok
    p.edit('a.py', 'x = 2', 'x = 3', session='r2')
    ran(p, 'r2', 'claude')
    assert blocked(p.stop('r2'))
    assert 'not passed' in audited(p.stop('r2', again=True)), 'No change since the last round: reported, not repeated'

    p = case('audit-shell')
    p.settings(hooks={'close-audit': True})
    p.write('a.py', 'x = 1\n')
    p.commit()
    p.shell('printf "y = 2  # FIXME later\\n" >> a.py', session='sh1')  # audit-ok
    ran(p, 'sh1', 'codex')
    out = p.stop('sh1', 'codex')
    assert blocked(out) and 'a.py:2: y = 2 # FIXME later' in out['reason'], out  # audit-ok
    p.shell('printf "z = 3\\n" >> a.py', session='sh2')
    assert 'nothing was run' in p.stop('sh2', 'codex')['reason'], 'A shell command that edits code is not a run'
    p.shell('python3 - <<EOF\nopen("a.py", "a").write("w = 4\\n")\nEOF\npython3 -m py_compile a.py', session='sh3')
    assert 'nothing was run' not in (p.stop('sh3', 'codex').get('reason') or ''), 'An edit followed by a run in one command was run'

    p = case('audit-with-rules')
    p.settings(hooks={'close-audit': True})
    p.rule('no-any-types', ANY_RULE)
    p.write('src/a.ts', 'export const a = 1\n')
    p.commit()
    p.edit('src/a.ts', 'a = 1', 'a: any = 1', session='w1')
    ran(p, 'w1', 'claude')
    out = p.stop('w1')
    assert blocked(out) and 'no-any-types' in out['reason'], 'The rules review speaks first'
    p.edit('src/a.ts', 'a: any = 1', 'a = 1', session='w1')
    ran(p, 'w1', 'claude')
    out = p.stop('w1', again=True)
    assert blocked(out) and out['reason'].startswith('Nocturne audit before closing') and out['systemMessage'].startswith('Nocturne rules review'), out
    assert 'Nocturne audit passed' in audited(p.stop('w1', again=True)), 'The audit passes after its one look'

    p = case('audit-off')
    p.write('a.py', 'x = 1\n')
    p.commit()
    p.edit('a.py', 'x = 1', 'x = 2  # TODO', session='o1')  # audit-ok
    assert p.stop('o1') == {}, 'Switched off: nothing audits'
    p.settings(hooks={'close-audit': True})
    p.edit('a.py', 'x = 2', 'x = 3', session='o2')
    assert blocked(p.stop('o2')), 'Switched on again'

    # Strict rule: an edit to code that nothing ran after is sent back; reading or listing is not running; docs need no run.
    p = case('audit-unrun')
    p.settings(hooks={'close-audit': True})
    p.write('a.py', 'x = 1\n')
    p.write('README.md', 'notes\n')
    p.commit()
    p.edit('a.py', 'x = 1', 'x = 2', session='u1')
    ran(p, 'u1', 'claude', 'ls -la && git status && cat a.py')
    out = p.stop('u1')
    assert blocked(out) and 'nothing was run after the last code edit' in out['reason'], out
    text = audited(p.stop('u1', again=True))
    assert 'not passed' in text and 'nothing was run' in text, ('Nothing changed and nothing ran: reported, not repeated', text)
    p.edit('a.py', 'x = 2', 'x = 4', session='u2')
    assert 'nothing was run' in p.stop('u2')['reason']
    ran(p, 'u2', 'claude', 'cd . && python3 a.py')
    text = audited(p.stop('u2', again=True))
    assert 'passed' in text and 'not passed' not in text, text
    p.edit('README.md', 'notes', 'more notes', session='u3')
    out = p.stop('u3')
    assert blocked(out) and 'nothing was run' not in out['reason'] and out['reason'].startswith('Nocturne audit before closing'), 'Docs need no run'

    # Strict rule: debug leftovers, skipped tests, suppressed errors and swallowed exceptions in added lines; `audit-ok` opts a line out.
    p = case('audit-strict')
    p.settings(hooks={'close-audit': True})
    p.write('a.py', 'x = 1\n')
    p.write('b.js', 'const a = 1\n')
    p.commit()
    for index, (rel, old, new, shown) in enumerate((
            ('b.js', 'const a = 1', 'const a = 1; debugger', 'debugger'),  # audit-ok
            ('b.js', 'const a = 1', "it.only('works', () => 1)", 'it.only'),  # audit-ok
            ('b.js', 'const a = 1', '// @ts-ignore\nconst a = 1', '@ts-ignore'),  # audit-ok
            ('a.py', 'x = 1', 'x = 1  # noqa', 'noqa'),  # audit-ok
            ('a.py', 'x = 1', 'try:\n    x = 1\nexcept Exception: pass', 'except Exception: pass'),  # audit-ok
            ('a.py', 'x = 1', 'breakpoint()', 'breakpoint()'))):  # audit-ok
        sid = f'st{index}'
        p.edit(rel, old, new, session=sid)
        ran(p, sid, 'claude')
        out = p.stop(sid)
        assert blocked(out) and 'found 1 leftover' in out['reason'] and shown.split()[0] in out['reason'], (shown, out)
        (p.path / rel).write_text('x = 1\n' if rel == 'a.py' else 'const a = 1\n')
    p.edit('a.py', 'x = 1', 'x = 1  # noqa  # audit-ok', session='ok1')
    ran(p, 'ok1', 'claude')
    out = p.stop('ok1')
    assert blocked(out) and out['reason'].startswith('Nocturne audit before closing'), 'A line marked audit-ok is not a finding'

    # Strict rule: the closing reply. It must end with "Audit: no open gaps"; listing open items, or saying something is open or
    # unverified while claiming none, sends the agent back (twice at most), and the report then says not passed.
    for provider in ('claude', 'codex'):
        p = case(f'audit-reply-{provider}')
        p.settings(hooks={'close-audit': True})
        p.write('a.py', 'x = 1\n')
        p.commit()
        sid = f'rp-{provider}'
        p.edit('a.py', 'x = 1', 'x = 2', session=sid, provider=provider)
        ran(p, sid, provider)
        assert blocked(p.stop(sid, provider, reply='Done, it works.')), 'The first stop asks for the audit whatever was said'
        out = p.stop(sid, provider, again=True, reply='Done, it works.')
        assert blocked(out) and 'no final "Audit: no open gaps" line' in out['reason'], out
        out = p.stop(sid, provider, again=True, reply='Fixed the thing.\n\nAudit: Phone screen not viewed, full check unrun')
        assert blocked(out) and 'lists open items' in out['reason'], out
        text = audited(p.stop(sid, provider, again=True, reply='Still open: the Phone screen.\nAudit: no open gaps'))
        assert 'not passed' in text and 'claims no open gaps' in text, text  # Two complaints are the limit: the third is reported.
        p = case(f'audit-reply-ok-{provider}')
        p.settings(hooks={'close-audit': True})
        p.write('a.py', 'x = 1\n')
        p.commit()
        p.edit('a.py', 'x = 1', 'x = 2', session=sid, provider=provider)
        ran(p, sid, provider)
        p.stop(sid, provider, reply='working')
        good = 'I ran it and it works. There are no open items.\n\nAudit: no open gaps'
        assert 'Nocturne audit passed' in audited(p.stop(sid, provider, again=True, reply=good))
    p = case('audit-reply-gemini-style')
    p.settings(hooks={'close-audit': True})
    p.write('a.py', 'x = 1\n')
    p.commit()
    p.edit('a.py', 'x = 1', 'x = 2', session='g9', provider='codex')
    ran(p, 'g9', 'codex')
    p.stop('g9', 'codex')
    out = p.hook('stop', 'gemini', {'session_id': 'g9', 'prompt_response': 'All done.', 'stop_hook_active': True})
    assert out.get('decision') == 'deny' and 'Audit' in out.get('reason', ''), ('Gemini hands the reply over as prompt_response', out)

    shutil.rmtree(root, ignore_errors=True)
    print(f'rules_check: {count} projects, all scenarios passed in {time.time() - started:.1f}s')


if __name__ == '__main__':
    main()
