"""Checks for Gemini CLI as the third agent kind (next to Claude and Codex), offline and without a window.

Covers the conversation files (history, titles, rename, resume, the message reader and the phone's chat), the launch
command, the extension Nocturne links into Gemini's own folder (hooks, one command and one skill per app skill, a
foreign extension left alone), the hook script's Gemini translation (tool names, deny, BeforeTool context kept for
AfterTool), the screens (banner, the ● approval list, the idle prompt) and the model settings. Everything runs against
a temporary GEMINI_CLI_HOME; the real ~/.gemini is never touched.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = HERE / 'assets/cli/hooks/nocturne_hook.py'


def line(**record):
    return json.dumps(record, separators=(',', ':'))


def session_file(home, project, ident, records, name=None):
    folder = Path(home, '.gemini', 'tmp', Path(project).name, 'chats')
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'session-2026-12-09T12-00-{ident[:8]}.jsonl'
    head = dict(sessionId=ident, projectHash=hashlib.sha256(project.encode()).hexdigest(), startTime='2026-12-09T12:00:00.000Z', kind='main')
    path.write_text('\n'.join([line(**head), *records]) + '\n')
    return path


def main(n=None):
    if n is None:
        import nocturne as n
    temp = Path(tempfile.mkdtemp(prefix='gemini-check-'))
    saved = {k: os.environ.get(k) for k in ('GEMINI_CLI_HOME', 'NOCTURNE_CLI_DIR')}
    old_store = n.STORE
    try:
        home = temp / 'home'
        os.environ['GEMINI_CLI_HOME'] = str(home)
        n.STORE = temp / 'workspace.json'
        project = str(temp / 'proj')
        Path(project).mkdir()

        # --- the kind ---------------------------------------------------------------------------------------------
        assert 'gemini' in n.AGENTS and n.AGENTS['gemini']['command'] == 'gemini' and n.AGENT_KEYS['gemini'] == 'M'
        assert 'gemini' in n.BRIDGE_KINDS and 'gemini' in n.PHONE_KINDS and 'gemini' in n.SLEEP_KINDS
        assert n.clean_sessions([{'kind': 'gemini', 'id': 'x'}]) == [{'kind': 'gemini', 'name': None, 'id': 'x'}]

        # --- conversation files -------------------------------------------------------------------------------------
        ident = 'aaaaaaaa-1111-2222-3333-444444444444'
        context = line(id='c1', type='user', content=[{'text': "<session_context>\nThis is the Gemini CLI.</session_context>"}])
        listing = line(id='c2', type='user', content=[{'text': '- **Workspace Directories:**\n  - /x'}])
        hook = line(id='c3', type='user', content=[{'text': '<hook_context>NOCTURNE</hook_context>'}])
        prompt = line(id='u1', type='user', content=[{'text': 'fix the parser'}, {'text': '<hook_context>memory</hook_context>'}],
                      displayContent=[{'text': 'fix the parser'}])
        working = line(id='g1', type='gemini', content='Looking.')
        done = line(id='g1', type='gemini', content='Looking.', toolCalls=[
            {'id': 't1', 'name': 'run_shell_command', 'args': {'command': 'ls'}, 'displayName': 'Shell'}])
        result = line(id='r1', type='user', content=[{'functionResponse': {'name': 'run_shell_command', 'response': {'output': 'a'}}}])
        answer = line(id='g2', type='gemini', content='Fixed it.')
        info = line(id='i1', type='info', content='Nocturne checked: test')
        update = '{"$set":{"lastUpdated":"2026-12-09T12:00:01.000Z"}}'
        path = session_file(home, project, ident, [context, update, hook, listing, info, prompt, update, working, update, done, result, answer])
        assert n.gemini_session(path) == (ident, hashlib.sha256(project.encode()).hexdigest(), 'fix the parser'), n.gemini_session(path)
        assert n.gemini_file(ident) == path and n.gemini_file('bbbbbbbb-0000') is None
        assert n.bridge_file('gemini', ident) == path and n.bridge_file('gemini', '../x') is None
        assert n.gemini_resumable(ident) and not n.gemini_resumable('zzzzzzzz-nothing')
        assert n.conversation_messages('gemini', path) == [
            {'role': 'user', 'text': 'fix the parser'}, {'role': 'assistant', 'text': 'Looking.'},
            {'role': 'tool', 'text': n.tool_summary('Shell', {'command': 'ls'})}, {'role': 'assistant', 'text': 'Fixed it.'}], \
            n.conversation_messages('gemini', path)
        history = n.agent_history(project)
        assert [(h['kind'], h['id'], h['title']) for h in history if h['kind'] == 'gemini'] == [('gemini', ident, 'fix the parser')]
        assert not [h for h in n.agent_history(project + '2') if h['kind'] == 'gemini'], 'only this folder\'s conversations'

        # A session that never got a message starts again under its id, and resumes after the first one.
        empty = 'cccccccc-1111-2222-3333-444444444444'
        record = {'kind': 'gemini', 'name': None, 'id': empty}
        assert n.agent_command(record) == f'gemini --session-id {empty}'
        session_file(home, project, empty, [context, hook])
        assert n.agent_command(record) == f'gemini --session-id {empty}', 'context alone is not a conversation'
        assert n.agent_command({'kind': 'gemini', 'name': None, 'id': ident}) == f'gemini --resume {ident}'
        fresh = {'kind': 'gemini', 'name': None, 'id': None}
        assert n.agent_command(fresh).startswith('gemini --session-id ') and fresh['id']

        # Rename: Gemini's own `$set summary` record, which then names the conversation everywhere.
        assert 'Renamed the Gemini session' in n.rename_agent_session({'kind': 'gemini', 'name': None, 'id': ident}, 'parser work')
        assert n.gemini_session(path)[2] == 'parser work', n.gemini_session(path)
        assert 'first message' in n.rename_agent_session({'kind': 'gemini', 'name': None, 'id': None}, 'later')
        assert 'starts after the first message' in n.rename_agent_session({'kind': 'gemini', 'name': None, 'id': 'dddddddd-0000'}, 'later')

        # The phone's chat reads the same file and sees a message change in place.
        entry = n.phone_conversation('gemini', path)
        assert [m['role'] for m in entry['messages']] == ['user', 'assistant', 'tool', 'assistant'], entry
        with path.open('a') as handle:
            handle.write(line(id='u2', type='user', content=[{'text': 'thanks'}], displayContent=[{'text': 'thanks'}]) + '\n')
        entry = n.phone_conversation('gemini', path)
        assert entry['messages'][-1] == {'role': 'user', 'text': 'thanks'}, entry['messages'][-2:]

        # --- screens --------------------------------------------------------------------------------------------------
        assert n.AGENT_BANNERS['gemini'].match(' ▝▜▄     Gemini CLI v0.43.0')
        approval = ['Action Required', '', '? Shell touch made.txt', '  touch made.txt', '', 'Allow execution of: \'touch\'?',
                    '● 1. Allow once', '  2. Allow for this session', '  3. No, suggest changes (esc)', '', 'ctrl+o to expand']
        alert = n.screen_alert(approval)
        assert alert and alert['type'] == 'choice' and [o['label'] for o in alert['choices']] == ['Allow once', 'Allow for this session', 'No, suggest changes (esc)'] \
        and alert['selected'] == 0 and alert['choices'][2]['key'] == 'esc', alert
        assert n.screen_alert(['Which one?', '  1. a', '  2. b']) is None
        idle = ['', '▀▀▀▀▀▀▀▀▀▀', ' >   Type your message or @path/to/file', '▄▄▄▄▄▄▄▄▄▄', ' workspace (/directory)   branch   sandbox   /model',
                ' ~/proj   main   no sandbox   gemini-3.8-flash']
        assert n.idle_prompt(idle, 'gemini') and not n.idle_prompt(['working…', '> Type your message'], 'gemini')
        assert not n.idle_prompt(idle[:2] + [' > fix the parser'] + idle[3:], 'gemini'), 'a draft is not an idle prompt'

        # --- the extension ---------------------------------------------------------------------------------------------
        n.STORE = temp / 'workspace.json'
        names = {p.name for p in n.APP_SKILLS.iterdir()}
        assert n.prepare_gemini_extension(names) is True
        root = n.gemini_extension_dir()
        manifest = json.loads((root / 'gemini-extension.json').read_text())
        assert manifest['name'] == 'nocturne'
        hooks = json.loads((root / 'hooks/hooks.json').read_text())['hooks']
        assert set(hooks) == {'SessionStart', 'BeforeAgent', 'BeforeTool', 'AfterTool', 'AfterAgent'}, set(hooks)
        command = hooks['BeforeTool'][0]['hooks'][0]['command']
        assert 'NOCTURNE_HOOK' in command and command.endswith('fi') and 'pre-tool gemini' in command
        for skill in names:
            assert (root / 'skills' / skill / 'SKILL.md').is_file() and (root / 'commands' / f'{skill}.toml').is_file(), skill
        toml = (root / 'commands/nocturne-review.toml').read_text()
        assert 'activate_skill' in toml and '{{args}}' in toml and 'description = "' in toml
        assert n.gemini_extension_linked() and n.prepare_gemini_extension(names) is True
        before = (root / 'hooks/hooks.json').stat().st_mtime_ns
        n.prepare_gemini_extension(names)
        assert (root / 'hooks/hooks.json').stat().st_mtime_ns == before, 'unchanged files are not rewritten'
        n.prepare_gemini_extension(names - {'nocturne-review'})
        assert not (root / 'commands/nocturne-review.toml').exists() and not (root / 'skills/nocturne-review').exists(), 'a switched-off skill leaves'
        # Outside Nocturne the hook answers {} and starts nothing.
        for env, expect in (({}, '{}'), ({'NOCTURNE_HOOK': '/bin/false'}, None)):
            out = subprocess.run(['sh', '-c', command], capture_output=True, text=True, input='{}',
                                 env={'PATH': os.environ['PATH'], **env})
            if expect is not None:
                assert out.stdout.strip() == expect and out.returncode == 0, out
        # Someone else's extension named nocturne stays untouched.
        link = home / '.gemini/extensions/nocturne/.gemini-extension-install.json'
        link.write_text('{"source": "/somewhere/else", "type": "link"}')
        assert n.prepare_gemini_extension(names) is False and json.loads(link.read_text())['source'] == '/somewhere/else'
        assert not n.gemini_extension_linked()
        link.unlink()
        n.prepare_gemini_extension(names)

        # --- launch and settings -----------------------------------------------------------------------------------------
        assert n.default_launch_args('gemini', 'gemini --resume x') == []
        assert n.default_launch_args('gemini', 'gemini --session-id x') == [], 'no saved model: Gemini\'s own default'
        n.save_session_defaults('gemini', model='flash')
        settings = n.agent_settings('gemini')
        assert [m['id'] for m in settings['models']] == ['', 'auto', 'pro', 'flash', 'flash-lite'] and settings['efforts'] == []
        assert settings['model'] == 'flash'
        assert n.default_launch_args('gemini', 'gemini --session-id x') == ['-m', 'flash']
        assert n.default_launch_args('gemini', 'gemini -m pro --session-id x') == []
        assert n.gemini_skills(project) and all(s['name'] for s in n.gemini_skills(project))

        # --- the hook script, as Gemini calls it --------------------------------------------------------------------------
        import rules_check
        work = Path(temp, 'hookroot')
        work.mkdir()
        p = rules_check.Project(work, 'p', git=False)
        p.settings(hooks={'scope-lock': False})
        out = p.hook('prompt', 'gemini', {'session_id': 'g1', 'prompt': 'add a button to the settings page please'})
        assert 'hookSpecificOutput' in out and out['hookSpecificOutput']['hookEventName'] == 'BeforeAgent', out
        assert 'decision' not in out
        # BeforeTool's context waits for AfterTool, which Gemini does read.
        call = {'session_id': 'g1', 'tool_name': 'write_file', 'tool_input': {'file_path': str(p.path / 'a.txt'), 'content': 'x'}}
        pre = p.hook('pre-tool', 'gemini', call)
        assert 'additionalContext' not in json.dumps(pre.get('hookSpecificOutput', {})), pre
        post = p.hook('post-tool', 'gemini', {**call, 'tool_response': {'llmContent': 'ok'}})
        assert post.get('decision') is None, post
        # A banned tool is refused with Gemini's `deny`.
        p.write('.nocturne/memory/no-browser.md', '---\nname: no-browser\ndescription: Never use the Chrome DevTools browser tools in this project\n'
                'type: preference\nkeywords: chrome, devtools, browser\n---\n\nNever use `mcp__chrome-devtools__*` in this project.\n')
        denied = p.hook('pre-tool', 'gemini', {'session_id': 'g1', 'tool_name': 'mcp_chrome-devtools_take_snapshot', 'tool_input': {}})
        assert denied.get('decision') == 'deny' and 'no-browser' in denied.get('reason', ''), denied
        done = p.hook('stop', 'gemini', {'session_id': 'g1', 'prompt_response': 'Done.', 'stop_hook_active': False})
        assert done.get('decision') in (None, 'deny'), done
        # The audit before closing, through Gemini's AfterAgent: a leftover is refused with `deny`, then the request is re-checked once.
        p.settings(hooks={'scope-lock': False, 'close-audit': True})
        p.hook('prompt', 'gemini', {'session_id': 'g2', 'prompt': 'write the helper please'})
        audit_call = {'session_id': 'g2', 'tool_name': 'write_file', 'tool_input': {'file_path': str(p.path / 'helper.py'), 'content': 'x = 1  # TODO\n'}}
        p.hook('pre-tool', 'gemini', audit_call)
        (p.path / 'helper.py').write_text('x = 1  # TODO\n')
        p.hook('post-tool', 'gemini', {**audit_call, 'tool_response': {'llmContent': 'ok'}})
        p.hook('post-tool', 'gemini', {'session_id': 'g2', 'tool_name': 'run_shell_command', 'tool_input': {'command': 'python3 helper.py'},
                                       'tool_response': {'llmContent': 'ok'}})
        held = p.hook('stop', 'gemini', {'session_id': 'g2', 'prompt_response': 'Done.', 'stop_hook_active': False})
        assert held.get('decision') == 'deny' and 'helper.py:1: x = 1 # TODO' in held.get('reason', ''), held
        (p.path / 'helper.py').write_text('x = 1\n')
        p.hook('post-tool', 'gemini', {'session_id': 'g2', 'tool_name': 'run_shell_command', 'tool_input': {'command': 'python3 helper.py'},
                                       'tool_response': {'llmContent': 'ok'}})
        asked = p.hook('stop', 'gemini', {'session_id': 'g2', 'prompt_response': 'Fixed.', 'stop_hook_active': True})
        assert asked.get('decision') == 'deny' and 'Audit' in asked.get('reason', ''), ('The audit asks once', asked)
        listed = p.hook('stop', 'gemini', {'session_id': 'g2', 'prompt_response': 'Fixed.\n\nAudit: menu unviewed', 'stop_hook_active': True})
        assert listed.get('decision') == 'deny' and 'lists open items' in listed.get('reason', ''), ('Open items are sent back', listed)
        again = p.hook('stop', 'gemini', {'session_id': 'g2', 'prompt_response': 'It runs.\n\nAudit: no open gaps', 'stop_hook_active': True})
        assert again.get('decision') is None and 'Nocturne audit passed' in json.dumps(again), again
    finally:
        n.STORE = old_store
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print('gemini checks passed')


if __name__ == '__main__':
    main()
