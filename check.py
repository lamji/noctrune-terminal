import os, tempfile, types
from pathlib import Path
import nocturne as n

temp = Path(tempfile.mkdtemp())
n.STORE = temp / 'workspace.json'
n.tools_path().write_text('{"hooks": {"scope-lock": false, "close-audit": false}}')  # The dedicated rules_check scenarios exercise the enabled gate and audit.
alpha, beta = temp / 'alpha', temp / 'beta'
alpha.mkdir(); beta.mkdir()
# PR AI fixes use a persistent detached worktree, leaving the selected checkout unchanged.
isolated_repo, review_origin = temp / 'isolated-review-repo', temp / 'review-origin.git'
isolated_repo.mkdir()
def review_git(*args):
    return n.subprocess.run(['git', '-C', str(isolated_repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                            check=True, capture_output=True, text=True).stdout.strip()
review_git('init', '-q')
(isolated_repo / 'source.py').write_text('value = 1\n')
review_git('add', '.')
review_git('commit', '-qm', 'PR head')
n.subprocess.run(['git', 'init', '-q', '--bare', str(review_origin)], check=True, capture_output=True)
review_git('remote', 'add', 'origin', str(review_origin))
review_git('push', '-q', 'origin', 'HEAD:refs/pull/17/head')
review_head = review_git('rev-parse', 'HEAD')
old_data_home = os.environ.get('XDG_DATA_HOME')
os.environ['XDG_DATA_HOME'] = str(temp / 'xdg-data')
try:
    pr_request = {'number': 17, 'head': 'feature/review-fix', 'head_sha': review_head}
    review_root_before = n.working_tree_fingerprint(str(isolated_repo))
    ai_worktree = Path(n.prepare_review_fix_worktree(str(isolated_repo), pr_request))
    assert ai_worktree != isolated_repo and ai_worktree.exists(), ai_worktree
    assert n.current_branch(str(ai_worktree)) == 'HEAD' and n.git_out(str(ai_worktree), 'rev-parse', 'HEAD').strip() == review_head
    (ai_worktree / 'fix.py').write_text('fixed = True\n')
    assert not (isolated_repo / 'fix.py').exists() and n.working_tree_fingerprint(str(isolated_repo)) == review_root_before
    assert Path(n.prepare_review_fix_worktree(str(isolated_repo), pr_request)) == ai_worktree
    assert (ai_worktree / 'fix.py').exists(), 'Reopening a PR fix must preserve its isolated changes'
finally:
    if old_data_home is None:
        os.environ.pop('XDG_DATA_HOME', None)
    else:
        os.environ['XDG_DATA_HOME'] = old_data_home
# Review-thread detail and reply/resolve mutations stay scoped to GitHub's GraphQL API.
review_repo = temp / 'review-repo'
review_repo.mkdir()
n.subprocess.run(['git', '-C', str(review_repo), 'init', '-q'], check=True)
n.subprocess.run(['git', '-C', str(review_repo), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '--allow-empty', '-qm', 'init'], check=True)
before_review = n.working_tree_fingerprint(str(review_repo))
(review_repo / 'fix.py').write_text('fixed = True\n')
assert n.working_tree_fingerprint(str(review_repo)) != before_review, 'The repair fingerprint detects new untracked tests/code'
original_request = n.github_request
graphql_calls = []
def graphql_balanced(query):
    # GitHub rejects a query whose brackets don't pair up; a resolve mutation once shipped as `{threadId: "x") {`.
    stack, quoted = [], False
    for char in query:
        if char == '"':
            quoted = not quoted
        elif not quoted and char in '({[':
            stack.append(')}]'['({['.index(char)])
        elif not quoted and char in ')}]' and (not stack or stack.pop() != char):
            return False
    return not stack and not quoted
def mock_review_graphql(host, token, method, path, body=None):
    assert graphql_balanced(body['query']), body['query']
    if 'mutation' in body['query']:
        assert '$thread' in body['query'] and body['variables']['thread'] == 'thread-id', body  # Ids travel as variables.
    graphql_calls.append(body['query'])
    if 'addPullRequestReviewThreadReply' in body['query']:
        return 200, {'data': {'addPullRequestReviewThreadReply': {'comment': {'id': 'reply-id'}}}}
    if 'resolveReviewThread' in body['query']:
        return 200, {'data': {'resolveReviewThread': {'thread': {'isResolved': True}}}}
    return 200, {'data': {'repository': {'pullRequest': {'reviewThreads': {
        'nodes': [{'id': 'thread-id', 'isResolved': False, 'path': 'src/fix.py', 'line': 12,
                   'comments': {'nodes': [{'body': 'Please fix this and add a test.', 'author': {'login': 'reviewer'}}]}}],
        'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}}
n.github_request = mock_review_graphql
try:
    fetched_threads = n.pull_request_review_threads('github.com', 'token', 'owner', 'repo', 7)
    assert len(fetched_threads) == 1 and fetched_threads[0]['comments']['nodes'][0]['body'].startswith('Please fix'), fetched_threads
    assert n.reply_and_resolve_review_thread('github.com', 'token', 'thread-id', 'Fixed and tested.')
finally:
    n.github_request = original_request
assert len(graphql_calls) == 3 and 'addPullRequestReviewThreadReply' in graphql_calls[1] and 'resolveReviewThread' in graphql_calls[2], graphql_calls
# GitHub reports GraphQL failures as 200 with `errors`: its reason reaches the user, and a retry after a posted reply only resolves.
def refuse_resolve(host, token, method, path, body=None):
    graphql_calls.append(body['query'])
    if 'resolveReviewThread' in body['query']:
        return 200, {'data': {'resolveReviewThread': None}, 'errors': [{'message': 'Resource not accessible by integration'}]}
    return 200, {'data': {'addPullRequestReviewThreadReply': {'comment': {'id': 'reply-id'}}}}
n.github_request, graphql_calls[:] = refuse_resolve, []
try:
    try:
        n.reply_and_resolve_review_thread('github.com', 'token', 'thread-id', 'Fixed.')
        raise AssertionError('A refused resolve must fail')
    except n.ReplyPosted as error:
        assert 'reply was posted' in str(error) and 'Resource not accessible by integration' in str(error), error
    assert [('Reply' in q, 'resolveReviewThread' in q) for q in graphql_calls] == [(True, False), (False, True)], graphql_calls
    n.github_request = mock_review_graphql
    graphql_calls[:] = []
    assert n.resolve_review_thread('github.com', 'token', 'thread-id') and not any('Reply' in q for q in graphql_calls), graphql_calls
finally:
    n.github_request = original_request
assert n.review_resolutions([{'author': 'a', 'state': 'CHANGES_REQUESTED'}, {'author': 'b', 'state': 'APPROVED'},
                             {'author': 'a', 'state': 'CHANGES_REQUESTED'}, {'author': 'c', 'state': 'DISMISSED'}]) == \
    ['@a posted a newer review.', 'Approved: nothing to fix.', None, 'Dismissed on GitHub.']
original_request = n.github_request
n.github_request = lambda host, token, method, path, body=None: (200, [
    {'user': {'login': 'reviewer'}, 'body': 'Task review V2: PASS\n\nI do not merge yet because the backend PR conflicts.',
     'state': 'APPROVED', 'submitted_at': '2026-10-28T00:00:00Z', 'html_url': 'https://github.com/o/r/pull/7#review-1'}])
try:
    summaries = n.pull_request_review_summaries('github.com', 'mock-token', 'o/r', 7)
finally:
    n.github_request = original_request
assert len(summaries) == 1 and summaries[0]['body'].startswith('Task review V2: PASS') and summaries[0]['state'] == 'APPROVED', summaries
original_request = n.github_request
reply_calls = []
n.github_request = lambda host, token, method, path, body=None: (reply_calls.append((method, path, body)) or
    (201, {'id': 51, 'body': body['body']}))
try:
    assert n.reply_to_pull_request('github.com', 'mock-token', 'o/r', 7, 'Fixed this review comment.')
finally:
    n.github_request = original_request
assert reply_calls == [('POST', '/repos/o/r/issues/7/comments', {'body': 'Fixed this review comment.'})], reply_calls
# Agent resume commands and Codex session discovery, against temporary agent homes.
import json, os, re, time
os.environ['NOCTURNE_APPEARANCE'] = 'light'  # The desktop's Light / Dark must not change the test or preview.png (the design is white).
os.environ['CLAUDE_CONFIG_DIR'] = str(temp / 'claude')
os.environ['CODEX_HOME'] = str(temp / 'codex')
record = {'kind': 'claude', 'name': 'feature a', 'id': None}
assert '--session-id' in n.agent_command(record) and record['id'], 'New Claude tab should get its own id'
(temp / 'claude/projects/x').mkdir(parents=True)
(temp / 'claude/projects/x' / f"{record['id']}.jsonl").write_text('{}')
assert n.agent_command(record) == f"claude --resume {record['id']} -n 'feature a'", n.agent_command(record)
assert n.agent_command({'kind': 'codex', 'name': None, 'id': 'abc'}) == 'codex resume abc'
# Renaming an agent renames its real conversation: Claude reads the last custom-title, Codex the last session_index entry.
assert 'Renamed the Claude session' in n.rename_agent_session(record, 'renamed a')
last = (temp / 'claude/projects/x' / f"{record['id']}.jsonl").read_text().splitlines()
assert last[0] == '{}' and json.loads(last[-1]) == {'type': 'custom-title', 'customTitle': 'renamed a', 'sessionId': record['id']}, last
(temp / 'codex').mkdir()
assert 'Renamed the Codex session' in n.rename_agent_session({'kind': 'codex', 'name': None, 'id': 'abc'}, 'review pass')
entry = json.loads((temp / 'codex/session_index.jsonl').read_text().splitlines()[-1])
assert entry['id'] == 'abc' and entry['thread_name'] == 'review pass' and entry['updated_at'].endswith('Z'), entry
assert 'first message' in n.rename_agent_session({'kind': 'codex', 'name': None, 'id': None}, 'later')
assert n.rename_agent_session({'kind': 'shell', 'name': None, 'id': None}, 'x') is None
assert n.agent_command({'kind': 'codex', 'name': None, 'id': None}) == 'codex'
assert n.agent_command({'kind': 'shell', 'name': None, 'id': None}) is None
assert n.clean_sessions([{'kind': 'codex', 'id': 'x'}, {'kind': 'bogus'}, 'junk']) == [{'kind': 'codex', 'name': None, 'id': 'x'}]
# Skills and hooks reach each CLI on its own command line; Codex's $ menu gets links into the app and nothing else.
import sys
launch = n.agent_launch('claude', 'claude --session-id x')
assert launch.startswith('claude --add-dir ') and ' --settings ' in launch and launch.endswith('--session-id x'), launch
settings = json.loads((n.cli_dir() / 'claude-settings.json').read_text())
assert set(settings['hooks']) == {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop', 'PermissionRequest'}, settings
launch = n.agent_launch('codex', 'codex resume abc')
assert 'PermissionRequest' not in launch, 'Codex keeps its hook list: new hook commands would ask the user to review them again'
assert launch.startswith('codex -c features.hooks=true') and 'hooks.PreToolUse=' in launch and launch.endswith(' resume abc'), launch
assert ' --no-alt-screen ' in launch, 'Codex runs inline like Claude, so the phone mirrors its whole history'
assert n.agent_launch('shell', 'git status') == 'git status'
# Idle agent tabs: typing, a running turn or the agent's own processes keep an agent awake; VTE's replies don't.
assert all(n.TERMINAL_REPLIES.fullmatch(t) for t in ['\x1b[O', '\x1b[I', '\x1b[?61;1;21;22;28c', '\x1b[1;1R',
                                                       '\x1b]11;rgb:0000/0000/0000\x07', '\x1b[<64;10;5M'])
assert not any(n.TERMINAL_REPLIES.fullmatch(t) for t in ['a', '\r', '\x1b[A', 'hi\x1b[O', '\x1b[200~text\x1b[201~'])
agent_tree = {100: (1, 'bash -i -c claude'), 101: (100, 'claude'), 102: (101, 'chrome-devtools-mcp'), 103: (102, 'chrome'),
              104: (101, 'codex-code-mode-host'), 105: (101, 'node cua-repl.mjs'), 106: (105, 'node_repl')}
assert not n.session_busy(100, agent_tree)
assert n.session_busy(100, {**agent_tree, 110: (101, 'bash -c python3 worker.py'), 111: (110, 'python3 worker.py')})
assert n.session_busy(100, {**agent_tree, 112: (1, 'python3 orphan.py')})
idle_term = types.SimpleNamespace(spawned_at=0, input_at=None, turn_end_at=None, output_at=0)
# The footer's memory report: every process by its terminal tab, else its app's systemd unit; Chrome's two scopes are one app.
fake_proc = temp / 'fake-proc'
mem_user = '/user.slice/user-1000.slice/user@1000.service/'
for pid, sid, comm, cgroup, pss in [(10, 10, 'bash', 'nocturne.slice/nocturne-a.scope', 4), (11, 10, 'claude', 'nocturne.slice/nocturne-a.scope', 300),
                                    (20, 20, 'chrome', 'app.slice/app-gnome-google\\x2dchrome-99.scope/20', 500),
                                    (21, 20, 'chrome', 'app.slice/app-com.google.Chrome-99.scope', 100),
                                    (30, 30, 'gnome-shell', 'session.slice/org.gnome.Shell@wayland.service', 400),
                                    (40, 40, 'gsd-disk', 'app.slice/app-gnome-org.gnome.SettingsDaemon.DiskUtilityNotify-5.scope', 2),
                                    (50, 50, 'python3', 'app.slice/app-gnome-io.nocturne.Terminal-50.scope', 200),
                                    (60, 1, 'systemd', None, 9)]:
    folder = fake_proc / str(pid)
    folder.mkdir(parents=True)
    (folder / 'smaps_rollup').write_text(f'Rss: {pss * 2048} kB\nPss: {pss * 1024} kB\n')
    (folder / 'stat').write_text(f'{pid} ({comm}) S 1 {sid} {sid} 0')
    (folder / 'comm').write_text(comm + '\n')
    (folder / 'cgroup').write_text('0::' + (mem_user + cgroup if cgroup else '/init.scope') + '\n')
(fake_proc / 'meminfo').write_text('MemTotal: 16000000 kB\nMemFree: 1000 kB\nMemAvailable: 9000000 kB\nSwapTotal: 8000000 kB\nSwapFree: 7000000 kB\n')
fake_report = n.memory_report(str(fake_proc), own=-1)
assert fake_report['memory']['used'] == 7000000 * 1024 and fake_report['memory']['swap_used'] == 1000000 * 1024
mem_tab = object()
mem_tabs, mem_apps, mem_desktop = n.memory_groups(fake_report, {10: mem_tab})
assert [(g['session'], g['bytes'] // 2 ** 20, sorted(g['names'])) for g in mem_tabs] == [(mem_tab, 304, ['bash', 'claude'])], mem_tabs
assert sorted(n.unit_app(g['unit']) for g in mem_apps) == ['com.google.Chrome', 'google-chrome', 'io.nocturne.Terminal']
assert [g['own'] for g in mem_apps if 'nocturne' in g['unit']] == [True], 'another Nocturne window must never be stoppable'
assert {n.unit_app(g['unit']) for g in mem_desktop} == {'org.gnome.Shell', 'org.gnome.SettingsDaemon.DiskUtilityNotify', 'system'}
assert n.cgroup_unit(mem_user + 'app.slice/app-gnome-google\\x2dchrome-99.scope/20') == ('app.slice', 'app-gnome-google\\x2dchrome-99.scope')
assert n.size_text(1536 * 2 ** 20) == '1.50 GB' and n.size_text(300 * 2 ** 20) == '300 MB' and n.size_text(15 * 2 ** 30) == '15.0 GB'
# API client: Postman exports import with folders, inherited auth and variables; {{variables}} and auth fill in at send time.
postman = {'info': {'name': 'Shop'}, 'auth': {'type': 'bearer', 'bearer': [{'key': 'token', 'value': '{{token}}'}]},
           'variable': [{'key': 'baseUrl', 'value': 'http://127.0.0.1:9'}, {'key': 'token', 'value': 's3cret'}],
           'item': [{'name': 'Users', 'item': [
               {'name': 'List users', 'request': {'method': 'GET', 'header': [{'key': 'Accept', 'value': 'application/json'}, {'key': 'X-Off', 'value': '1', 'disabled': True}],
                                                  'url': {'raw': '{{baseUrl}}/users?page=2', 'query': [{'key': 'page', 'value': '2'}]}}},
               {'name': 'Create user', 'request': {'method': 'POST', 'auth': {'type': 'basic', 'basic': [{'key': 'username', 'value': 'ann'}, {'key': 'password', 'value': 'pw'}]},
                                                   'body': {'mode': 'raw', 'raw': '{"name": "{{name}}"}', 'options': {'raw': {'language': 'json'}}}, 'url': '{{baseUrl}}/users'}}]},
               {'name': 'Login', 'request': {'method': 'POST', 'auth': {'type': 'noauth'}, 'body': {'mode': 'urlencoded', 'urlencoded': [{'key': 'user', 'value': 'x'}]}, 'url': '{{baseUrl}}/login'}},
               {'name': 'Key', 'request': {'method': 'DELETE', 'auth': {'type': 'apikey', 'apikey': [{'key': 'key', 'value': 'k'}, {'key': 'value', 'value': 'v'}, {'key': 'in', 'value': 'query'}]}, 'url': '{{baseUrl}}/key'}}]}
api_requests, api_envs = n.postman_import(postman)
assert [(r['name'], r['folder'], r['method']) for r in api_requests] == [('List users', 'Shop / Users', 'GET'), ('Create user', 'Shop / Users', 'POST'), ('Login', 'Shop', 'POST'), ('Key', 'Shop', 'DELETE')]
assert api_requests[0]['url'] == '{{baseUrl}}/users' and api_requests[0]['params'] == [['page', '2', True]] and api_requests[0]['headers'][1] == ['X-Off', '1', False]
assert api_requests[0]['auth']['type'] == 'bearer' and api_requests[2]['auth']['type'] == 'none', 'collection auth is inherited; noauth is none'
assert api_requests[1]['body']['type'] == 'json' and api_requests[2]['body']['form'] == [['user', 'x', True]] and api_requests[3]['auth']['in'] == 'query'
assert api_envs == {'Shop variables': [['baseUrl', 'http://127.0.0.1:9', True], ['token', 's3cret', True]]}
assert n.postman_import({'name': 'Prod', 'values': [{'key': 'a', 'value': '1', 'enabled': False}]}) == ([], {'Prod': [['a', '1', False]]})
try:
    n.postman_import({'something': 'else'})
    raise AssertionError('a file that is not a Postman export was imported')
except ValueError:
    pass
api_vars = {'baseUrl': 'http://h', 'token': 's3cret', 'name': 'Zoë'}
api_prepared = n.build_api_request(api_requests[0], api_vars)
assert api_prepared['url'] == 'http://h/users?page=2' and ('Authorization', 'Bearer s3cret') in api_prepared['headers'] and ('X-Off', '1') not in api_prepared['headers']
api_prepared = n.build_api_request(api_requests[1], api_vars)
assert json.loads(api_prepared['body']) == {'name': 'Zoë'} and ('Content-Type', 'application/json') in api_prepared['headers']
assert ('Authorization', 'Basic YW5uOnB3') in api_prepared['headers']
assert n.build_api_request(api_requests[2], api_vars)['body'] == b'user=x' and n.build_api_request(api_requests[3], api_vars)['url'] == 'http://h/key?k=v'
assert n.build_api_request(api_requests[0], {})['missing'] == ['baseUrl', 'token'], 'unknown variables are reported, not sent'
assert n.build_api_request(n.clean_api_request({'url': 'example.com'}), {})['url'] == 'http://example.com'
assert 'error' in n.send_api_request(n.build_api_request(n.clean_api_request({'url': 'file:///etc/passwd'}), {})), 'only http and https are sent'
assert n.format_api_body(b'{"a":[1]}', [('Content-Type', 'application/json')]) == ('{\n  "a": [\n    1\n  ]\n}', 'json')
assert n.byte_text(84) == '84 B' and n.byte_text(3500) == '3.4 KB'
api_project = {'path': str(temp / 'api-project'), 'name': 'api-project'}
assert str(n.api_dir(api_project)).startswith(str(temp)) and not str(n.api_dir(api_project)).startswith(api_project['path']), 'requests live beside STORE, never in the project'
api_path = n.new_api_path(api_project)
n.write_private_json(api_path, api_requests[0])
assert os.stat(api_path).st_mode & 0o777 == 0o600, 'requests can hold tokens: readable by the user only'
assert n.list_api_requests(n.api_dir(api_project))[0]['request']['name'] == 'List users'
n.write_api_environments(api_project, {'active': 'Shop variables', 'environments': api_envs})
assert n.api_environment_variables(api_project) == {'baseUrl': 'http://127.0.0.1:9', 'token': 's3cret'}
(n.api_dir(api_project) / 'environments.json').write_text('{damaged')
assert n.read_api_environments(api_project) == {'active': None, 'environments': {}}
# Chrome extension bridge: the panel's view of each agent's own conversation file, and the typing guard.
bridge_claude = temp / 'claude' / 'projects' / '-bridge'
bridge_claude.mkdir(parents=True, exist_ok=True)
(bridge_claude / 'bridge-claude.jsonl').write_text('\n'.join(json.dumps(r) for r in [
    {'type': 'user', 'message': {'role': 'user', 'content': '<command-name>/clear</command-name>'}},
    {'type': 'user', 'message': {'role': 'user', 'content': 'fix the navbar'}},
    {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'hmm'}, {'type': 'text', 'text': 'Looking.'}]}},
    {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'src/Nav.tsx'}}]}},
    {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ok'}]}},
    {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Caveat: meta'}},
    {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Fixed it.'}]}},
    {'type': 'attachment', 'attachment': {'content': 'hook context'}}]) + '\n')
assert n.bridge_file('claude', 'bridge-claude') == bridge_claude / 'bridge-claude.jsonl'
assert n.bridge_file('claude', '../etc') is None and n.bridge_file('codex', None) is None, 'ids never become glob patterns'
assert n.conversation_messages('claude', bridge_claude / 'bridge-claude.jsonl') == [
    {'role': 'user', 'text': 'fix the navbar'}, {'role': 'assistant', 'text': 'Looking.'},
    {'role': 'tool', 'text': 'Edit src/Nav.tsx'}, {'role': 'assistant', 'text': 'Fixed it.'}]
bridge_codex = temp / 'codex' / 'sessions' / '2026' / '12' / '04'
bridge_codex.mkdir(parents=True, exist_ok=True)
(bridge_codex / 'rollout-2026-12-04T10-00-00-abc-123.jsonl').write_text('\n'.join(json.dumps(r) for r in [
    {'type': 'session_meta', 'payload': {'id': 'abc-123', 'cwd': '/p'}},
    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '# AGENTS.md instructions'}]}},
    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': 'hook context'}]}},
    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '<image>'}, {'type': 'input_text', 'text': 'make the button pink'}]}},
    {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell', 'arguments': '{"command": ["rg", "Button"]}'}},
    {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'dup'}},
    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Done.'}]}}]) + '\n')
assert n.conversation_messages('codex', n.bridge_file('codex', 'abc-123')) == [
    {'role': 'user', 'text': 'make the button pink'}, {'role': 'tool', 'text': 'shell rg Button'}, {'role': 'assistant', 'text': 'Done.'}]
bridge_native = n.cli_dir() / 'agent-sessions' / 'bridgenative.json'
bridge_native.parent.mkdir(parents=True, exist_ok=True)
bridge_native.write_text(json.dumps({'root': '/p', 'messages': [
    {'role': 'user', 'content': 'add a footer'},
    {'role': 'assistant', 'content': None, 'tool_calls': [{'id': '1', 'function': {'name': 'write_file', 'arguments': '{"path": "Footer.tsx"}'}}]},
    {'role': 'tool', 'tool_call_id': '1', 'content': 'written'}, {'role': 'assistant', 'content': 'Footer added.'}]}))
assert n.conversation_messages('nocturne', n.bridge_file('nocturne', 'bridgenative')) == [
    {'role': 'user', 'text': 'add a footer'}, {'role': 'tool', 'text': 'write_file Footer.tsx'}, {'role': 'assistant', 'text': 'Footer added.'}]
(bridge_claude / 'bridge-long.jsonl').write_text(''.join(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': f'{i} ' + 'x' * 30000}]}}) + '\n'
                                                         + json.dumps({'type': 'user', 'message': {'content': f'q{i}'}}) + '\n' for i in range(60)))
long_messages = n.conversation_messages('claude', bridge_claude / 'bridge-long.jsonl')
assert sum(len(m['text']) for m in long_messages) <= n.BRIDGE_REPLY and long_messages[-1] == {'role': 'user', 'text': 'q59'}, \
    'a reply stays under the helper message limit and keeps the newest messages'
typing = types.SimpleNamespace()
for keys, expected in (('dra', 3), ('ft', 5), ('\x7f', 4), ('\x1b[A\x1bOB', 4), ('\x1b[200~two\nlines\x1b[201~', 13), ('\r', 0),
                       ('oops', 4), ('\x15', 0), ('x', 1), ('\x03', 0)):
    n.note_typing(typing, keys)
    assert typing.typed == expected, (keys, typing.typed, expected)
n.note_typing(typing, 'draft')
n.note_typing(typing, '\x1b')
assert typing.typed == 5, 'one Esc keeps the draft'
n.note_typing(typing, '\x1b')
assert typing.typed == 0, 'Esc twice clears the prompt'
bridge_config = temp / 'bridge-config'
(bridge_config / 'google-chrome').mkdir(parents=True)
bridge_written = n.install_bridge_manifests(temp / 'host.py', bridge_config)
assert bridge_written == [bridge_config / 'google-chrome' / 'NativeMessagingHosts' / 'io.nocturne.bridge.json'], bridge_written
assert json.loads(bridge_written[0].read_text())['allowed_origins'] == ['chrome-extension://edomjpcmipogbpmmhdhekgeglglpddii/']
assert not (bridge_config / 'chromium').exists(), 'only browsers that are installed get the helper'
bridge_ext = json.loads((n.ASSETS / 'chrome-extension' / 'manifest.json').read_text())
bridge_key = __import__('base64').b64decode(bridge_ext['key'])
assert ''.join(chr(ord('a') + int(c, 16)) for c in __import__('hashlib').sha256(bridge_key).hexdigest()[:32]) == n.BRIDGE_EXTENSION_ID, \
    "the extension's key gives the id the helper allows"
assert os.access(n.ASSETS / 'chrome-extension' / 'host' / 'nocturne_bridge_host.py', os.X_OK)
# Phone app bridge: sealed messages (encrypt, then sign; per direction), what a terminal asks for, and the pairing QR code.
phone_key = bytes(range(32))
phone_box = n.phone_seal(phone_key, {'op': 'password', 'text': 'hunter2'}, 'req')
assert 'hunter2' not in json.dumps(phone_box), 'a sealed message never carries text in clear'
assert n.phone_open(phone_key, phone_box, 'req') == {'op': 'password', 'text': 'hunter2', '_nonce': phone_box['n']}
assert n.phone_open(phone_key, phone_box, 'res') is None, 'an answer can never be replayed as a request'
assert n.phone_open(bytes(32), phone_box, 'req') is None, 'another key opens nothing'
phone_flipped = dict(phone_box, c=n.b64url(bytes([n.unb64url(phone_box['c'])[0] ^ 1]) + n.unb64url(phone_box['c'])[1:]))
assert n.phone_open(phone_key, phone_flipped, 'req') is None, 'a changed byte breaks the signature'
assert n.phone_open(phone_key, {'v': 1, 'n': 'x', 'c': '', 't': ''}, 'req') is None and n.phone_open(phone_key, 'junk', 'req') is None
claude_screen = ['⏺ Bash(rm -rf build)', '╭────────╮', '│ Bash command │', '│   rm -rf build │', '│ Do you want to proceed? │',
                 '│ ❯ 1. Yes │', "│   2. Yes, and don't ask again for rm │", '│   3. No, and tell Claude what to do differently (esc) │', '╰────────╯', '']
claude_alert = n.screen_alert(claude_screen)
assert claude_alert['type'] == 'choice' and claude_alert['question'] == 'Do you want to proceed?', claude_alert
assert [c['key'] for c in claude_alert['choices']] == ['1', '2', 'esc'] and 'rm -rf build' in claude_alert['context'], claude_alert
codex_alert = n.screen_alert(['Would you like to run the following command?', '', '  $ npm install left-pad', '',
                              '› 1. Yes, proceed (y)', "  2. Yes, and don't ask again for this command (p)",
                              '  3. No, and tell Codex what to do differently (esc)', '', '  Press enter to confirm or esc to cancel'])
assert [c['key'] for c in codex_alert['choices']] == ['y', 'p', 'esc'] and '$ npm install left-pad' in codex_alert['context'], codex_alert
question_alert = n.screen_alert(['☐ Approach', '', 'Which approach should we use?', '', '❯ 1. Sidebar', '     Hideable, like a messenger',
                                  '  2. Tabs', '     One row per session', '  3. Type something.', '', '  4. Chat about this', '',
                                  'Enter to select · ↑/↓ to navigate · Esc to cancel'])
assert question_alert and question_alert['question'] == 'Which approach should we use?', 'a question with option descriptions'
assert [(c['number'], c['label'], c['detail']) for c in question_alert['choices']] == [
    ('1', 'Sidebar', 'Hideable, like a messenger'), ('2', 'Tabs', 'One row per session'), ('3', 'Type something.', ''),
    ('4', 'Chat about this', '')], question_alert['choices']
codex_question = ['Question 1/2 (2 unanswered)', 'Pick a database for the cache', '',
                  '› 1. Valkey (Recommended)  Drop-in Redis fork,', '       keeps the same client', '  2. SQLite  One file, no server',
                  '  3. None of the above  Optionally, add details in notes (tab).', '',
                  'tab to add notes | enter to submit answer | ←/→ to navigate questions | esc to interrupt']
codex_asks = n.screen_alert(codex_question)
assert codex_asks and codex_asks['question'] == 'Pick a database for the cache', "Codex's question, no question mark needed"
assert [(c['label'], c['detail']) for c in codex_asks['choices']] == [
    ('Valkey (Recommended)', 'Drop-in Redis fork, keeps the same client'), ('SQLite', 'One file, no server'),
    ('None of the above', 'Optionally, add details in notes (tab).')], codex_asks['choices']
assert n.screen_alert(codex_question[:-1]) is None, 'without a question footer, a question needs its question mark'
resume_menu = ['Resume a conversation', '', '  Fix the sidebar header', '    2 hours ago · 14 messages', '❯ Add phone images',
               '    yesterday · 52 messages', '  Chat truncation', '', '↑/↓ to navigate · Enter to select · Esc to exit']
menu_alert = n.screen_alert(resume_menu)
assert menu_alert and menu_alert['question'] == 'Resume a conversation' and menu_alert['selected'] == 1, 'an unnumbered arrow menu'
assert [(c['label'], c['detail'], c['number']) for c in menu_alert['choices']] == [
    ('Fix the sidebar header', '2 hours ago · 14 messages', ''), ('Add phone images', 'yesterday · 52 messages', ''),
    ('Chat truncation', '', '')], menu_alert['choices']
framed = n.screen_alert(['╭──────────╮', '│ Select permission mode │', '│   Default │', '│ › Accept edits │', '│   Plan mode │',
                         '╰──────────╯', '  Press enter to confirm or esc to go back'])
assert framed and [c['label'] for c in framed['choices']] == ['Default', 'Accept edits', 'Plan mode'] and framed['selected'] == 1
assert n.screen_alert(resume_menu[:-1]) is None, 'an arrow menu needs its footer'
trust_menu = n.screen_alert(['/home/me', '', 'Quick safety check: Is this a project you created or one you trust? (Like your own code)', '',
                             "Claude Code'll be able to read, edit, and execute files here.", '', 'Security guide', '',
                             '❯ No, exit', '  Yes, I trust this folder', '', 'Enter to confirm · Esc to cancel'])
assert trust_menu['question'].startswith('Quick safety check') and 'Security guide' in trust_menu['context'], trust_menu
assert [c['label'] for c in trust_menu['choices']] == ['No, exit', 'Yes, I trust this folder'] and trust_menu['selected'] == 0
assert n.screen_alert(['Should I go ahead?', '────────', '❯ yes and', '  also this', '────────', '  ? for shortcuts']) is None, \
    'a draft in the prompt box is not a menu'
assert n.screen_alert(['› fix the bug', '  in the parser', '', '  ⏎ send   ⌃J newline   ⌃C quit']) is None
model_menu = n.screen_alert([' Select model', ' Switch between Claude models.', '', '   1. Default (recommended)  Opus 5.5',
                             ' ❯ 2. Sonnet  Sonnet 5.5', '   3. Haiku  Haiku 5.5', '', ' Enter to confirm · Esc to exit'])
assert model_menu and model_menu['question'] == 'Switch between Claude models.' and model_menu['selected'] == 1, model_menu
assert n.screen_alert(['done', '[sudo] password for me: '])['type'] == 'password'
assert n.screen_alert(["me@box's password:"])['type'] == 'password'
assert n.screen_alert(['Which one?', '1. a', '2. b']) is None, 'a numbered list without a selection mark is not a prompt'
assert n.screen_alert(['Steps?', '❯ 1. a', '3. b']) is None and n.screen_alert(['echo password: done', '$ ']) is None
assert n.screen_alert(['[sudo] password for me: ', 'Sorry, try again.', '$ ']) is None, 'only a prompt still waiting counts'
# What the hooks say an agent waits on (cli/asks/<term id>) reaches the phone as an alert.
ask_hook = n.hooklib()
ask_term = types.SimpleNamespace(term_id='askterm', output_at=0)
os.environ.update(NOCTURNE_CLI_DIR=str(n.cli_dir()), NOCTURNE_TERM_ID='askterm')
ask_hook.set_ask({'kind': 'permission', 'tool': 'Bash', 'detail': 'rm -rf build'})
ask_alert = n.hook_alert(ask_term)
assert ask_alert['question'] == 'Allow Bash?' and ask_alert['context'] == ['rm -rf build'] and \
    [(c['label'], c['shortcut']) for c in ask_alert['choices']] == [('Yes', 'enter'), ('No', 'esc')]
ask_term.output_at = time.time() + n.ASK_FRESH + 1
assert n.hook_alert(ask_term) is None, 'output long after the permission hook: answered or interrupted'
ask_hook.set_ask(only='question')
assert (n.cli_dir() / 'asks' / 'askterm').exists(), 'clearing questions leaves a permission'
ask_hook.set_ask(only='permission')
assert n.hook_alert(ask_term) is None and not (n.cli_dir() / 'asks' / 'askterm').exists()
assert ask_hook.ending_question('Done.\n\nShould I start **DF-18** from `feat/x`?') == 'Should I start DF-18 from feat/x?'
assert ask_hook.ending_question('Is it ok? Yes, all tests pass.') is None and ask_hook.ending_question('') is None
ask_hook.set_ask({'kind': 'question', 'question': 'Should I push it?'})
assert n.hook_alert(ask_term) == {'type': 'question', 'question': 'Should I push it?', 'key': n.hook_alert(ask_term)['key']}, \
    'a question stays whatever the screen does, until the next prompt'
ask_hook.set_ask()
assert n.hook_alert(ask_term) is None
for ask_var in ('NOCTURNE_CLI_DIR', 'NOCTURNE_TERM_ID'):
    os.environ.pop(ask_var)
# Phone Settings: model and effort are saved for new tabs and typed only into the CLI's own empty prompt.
assert n.session_defaults('claude') == {'model': '', 'effort': ''} and n.default_launch_args('claude', 'claude --session-id x') == []
n.save_session_defaults('claude', 'opus', 'high')
n.save_session_defaults('codex', 'gpt-6.1-terra', None)
assert n.default_launch_args('claude', 'claude --session-id x') == ['--model', 'opus', '--effort', 'high']
assert n.default_launch_args('claude', 'claude --resume x') == [] and n.default_launch_args('claude', 'claude --model sonnet --session-id x') == [], \
    'a resumed conversation or a named model keeps its own'
assert n.default_launch_args('codex', 'codex') == ['-m', 'gpt-6.1-terra'] and n.default_launch_args('codex', 'codex resume abc') == []
n.save_session_defaults('codex', None, 'xhigh')
assert n.default_launch_args('codex', 'codex') == ['-m', 'gpt-6.1-terra', '-c', 'model_reasoning_effort="xhigh"']
settings_tools = n.agent_tools(); settings_tools['session_defaults']['claude']['model'] = 'rm -rf; x'; n.save_agent_tools(settings_tools)
assert n.session_defaults('claude')['model'] == '', 'a damaged value is never put on a command line'
settings_bridge = object.__new__(n.PhoneBridge)
assert 'error' in settings_bridge.set_session({'cli': 'claude', 'model': '--dangerous x'}) and 'error' in settings_bridge.set_session({'cli': 'shell'})
assert [m['id'] for m in n.agent_settings('claude')['models']][:3] == ['', 'fable', 'opus']
# Settings show what each CLI is really using (`live`): the newest turn of the tab's own file, else a new tab's start.
live_env = {k: os.environ.get(k) for k in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'GEMINI_CLI_HOME')}
try:
    live_root = temp / 'live'
    os.environ.update(CLAUDE_CONFIG_DIR=str(live_root / 'claude'), CODEX_HOME=str(live_root / 'codex'), GEMINI_CLI_HOME=str(live_root / 'home'))
    (live_root / 'claude' / 'projects' / 'p').mkdir(parents=True)
    (live_root / 'claude' / 'settings.json').write_text(json.dumps({'model': 'sonnet', 'modelSettings': {'claude-opus-4-8': {'effortLevel': 'xhigh'}}}))
    (live_root / 'claude' / 'projects' / 'p' / 'live-c1.jsonl').write_text('\n'.join(json.dumps(r) for r in [
        {'type': 'user', 'message': {'role': 'user', 'content': 'hi'}},
        {'type': 'assistant', 'message': {'role': 'assistant', 'model': 'claude-sonnet-5-5', 'content': []}},
        {'type': 'assistant', 'message': {'role': 'assistant', 'model': 'claude-opus-4-8', 'content': []}},
        {'type': 'assistant', 'message': {'role': 'assistant', 'model': '<synthetic>', 'content': []}}]) + '\n')
    claude_live = n.live_setting('claude', types.SimpleNamespace(session={'id': 'live-c1'}))
    assert claude_live == {'model': 'claude-opus-4-8', 'label': 'Opus 4.8', 'match': 'opus', 'effort': 'xhigh'}, claude_live
    assert n.agent_settings('claude', types.SimpleNamespace(session={'id': 'live-c1'}))['live']['label'] == 'Opus 4.8'
    for saved_kind in ('claude', 'codex'):
        n.save_session_defaults(saved_kind, '', '')  # The choices saved on the phone above would win over each CLI's own default.
    assert n.live_setting('claude') == {'model': 'sonnet', 'label': 'Sonnet', 'match': 'sonnet', 'effort': ''}, 'a new tab: the CLI\'s own default'
    n.save_session_defaults('claude', model='haiku')
    assert n.live_setting('claude')['model'] == 'haiku', 'a new tab starts with the model chosen on the phone'
    n.save_session_defaults('claude', model='')
    (live_root / 'codex' / 'sessions' / '2026' / '12' / '14').mkdir(parents=True)
    (live_root / 'codex' / 'config.toml').write_text('model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n[tui]\nx = 1\n')
    (live_root / 'codex' / 'sessions' / '2026' / '12' / '14' / 'rollout-2026-12-14T00-00-00-live-x1.jsonl').write_text(
        '\n'.join(json.dumps(r) for r in [{'type': 'turn_context', 'payload': {'model': 'gpt-6-astra', 'effort': 'low'}},
                                          {'type': 'turn_context', 'payload': {'model': 'gpt-6-sol', 'effort': 'high'}}]) + '\n')
    assert n.live_setting('codex', types.SimpleNamespace(session={'id': 'live-x1'})) == \
        {'model': 'gpt-6-sol', 'label': 'gpt-6-sol', 'match': '', 'effort': 'high'}
    assert n.live_setting('codex')['model'] == 'gpt-6-astra' and n.live_setting('codex')['effort'] == 'medium'
    chats = live_root / 'home' / '.gemini' / 'tmp' / 'proj' / 'chats'
    chats.mkdir(parents=True)
    (live_root / 'home' / '.gemini' / 'settings.json').write_text(json.dumps({'model': {'name': 'gemini-2.5-pro'}}))
    (chats / 'session-2026-12-14T00-00-livegem1.jsonl').write_text('\n'.join(json.dumps(r) for r in [
        {'sessionId': 'livegem1', 'projectHash': 'x'}, {'type': 'user', 'content': 'hi'},
        {'type': 'gemini', 'model': 'gemini-2.5-flash-lite', 'content': 'ok'}]) + '\n')
    assert n.live_setting('gemini', types.SimpleNamespace(session={'id': 'livegem1'})) == \
        {'model': 'gemini-2.5-flash-lite', 'label': 'Gemini 2.5 Flash Lite', 'match': 'flash-lite', 'effort': ''}
    assert n.live_setting('gemini')['label'] == 'Gemini 2.5 Pro' and n.live_setting('gemini')['match'] == 'pro'
    assert n.live_setting('gemini', types.SimpleNamespace(session={'id': 'nofile'}))['match'] == 'pro', 'a tab with no turn yet: the default'
finally:
    for key, value in live_env.items():
        os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
claude_idle = ['● Done.', '', '──────────────────────── geoking ─', '❯ ', '────────────────────────────────', '  ⏵⏵ auto mode on (shift+tab to cycle)']
assert n.idle_prompt(claude_idle, 'claude')
assert not n.idle_prompt(claude_idle[:2] + ['✻ Churning… (5s · esc to interrupt)'] + claude_idle[2:], 'claude'), 'a running turn'
assert not n.idle_prompt(['──────────────────────────', ' Do you want to proceed?', ' ❯ 1. Yes', '   2. No', ' Esc to cancel'], 'claude')
codex_idle = ['› Ask Codex to do anything', '  GPT-6-Luna default · ~/work', '  ← for agents · ? for shortcuts']
assert n.idle_prompt(codex_idle, 'codex')
assert not n.idle_prompt(['  Mode      Sync', '  Trust     Trusted', '  space/enter toggle · esc back'], 'codex'), \
    "Codex's hooks review took a typed /model as its own input in a real run"
codex_out = json.dumps({'text': '<skills_instructions>\n## Skills\n### Available skills\n- imagegen: Make images. (file: r2/imagegen/SKILL.md)\n'
                                '- pdf:pdf: Read PDFs. (file: r4/pdf/SKILL.md)\n</skills_instructions>\n- Pipes: not a skill'})
assert n.parse_codex_skills(codex_out) == [{'name': 'imagegen', 'description': 'Make images.', 'source': 'Codex'},
                                          {'name': 'pdf:pdf', 'description': 'Read PDFs.', 'source': 'Plugin'}]
settings_tools = n.agent_tools(); settings_tools.pop('session_defaults', None); n.save_agent_tools(settings_tools)  # Later launches stay plain.
assert [n.qr_raw_codewords(v) for v in (1, 2, 7, 10)] == [26, 44, 196, 346], 'QR capacities from the standard'
phone_qr = n.qr_matrix('nocturne://pair?v=1&h=192.168.1.22&p=47321&k=' + 'A' * 43)
assert len(phone_qr) == 41 and all(len(row) == 41 for row in phone_qr), len(phone_qr)  # Version 6: 89 bytes.
assert [phone_qr[0][x] for x in range(7)] == [True] * 7 and phone_qr[1][1:6] == [False] * 5 and phone_qr[6][8:29:2] == [True] * 11
assert len(n.qr_matrix('z' * 150)) == 49, 'longer links use a bigger version (with version info)'
assert n.phone_pairing() is None, 'nothing is paired until the user pairs a phone'
n.write_private_json(n.phone_file(), {'key': 'short', 'port': 47321})
assert n.phone_pairing() is None, 'a damaged pairing is no pairing'
n.phone_file().unlink()
# The phone's chat keeps the whole conversation, not the Chrome panel's last 80 entries, and reads only new lines later.
phone_log = temp / 'phone-long.jsonl'
def phone_turn(i):
    return ''.join(json.dumps(r) + '\n' for r in [
        {'type': 'user', 'message': {'role': 'user', 'content': f'prompt {i}'}},
        *({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {'command': f'step {i}.{j}'}}]}} for j in range(8)),
        {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': f'answer {i}'}]}}])
phone_log.write_text(''.join(phone_turn(i) for i in range(40)))
phone_entry = n.phone_conversation('claude', phone_log)
assert [m['text'] for m in phone_entry['messages'] if m['role'] == 'user'] == [f'prompt {i}' for i in range(40)], \
    'every prompt of a tool-heavy session reaches the phone'
assert sum(m['role'] == 'user' for m in n.conversation_messages('claude', phone_log)) < 40, 'the Chrome panel keeps its own cap'
phone_part = n.phone_history_part(phone_entry, None, None)
assert phone_part['reset'] and phone_part['from'] == 0 and len(phone_part['messages']) == 400
with open(phone_log, 'a') as handle:  # More of the answer, and a line still being written.
    handle.write(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'more'}]}}) + '\n')
    handle.write('{"type": "user", "message": {"role": "user", "content": "half')
phone_grown = n.phone_conversation('claude', phone_log)
assert phone_grown['gen'] == phone_entry['gen'] and phone_grown['messages'][-1] == {'role': 'assistant', 'text': 'answer 39\n\nmore'}
phone_delta = n.phone_history_part(phone_grown, phone_entry['gen'], 399)
assert not phone_delta.get('reset') and phone_delta['from'] == 399 and phone_delta['messages'] == [{'role': 'assistant', 'text': 'answer 39\n\nmore'}], \
    'only the last message, which grew, is sent again'
with open(phone_log, 'a') as handle:
    handle.write(' done"}}\n')
assert n.phone_conversation('claude', phone_log)['messages'][-1] == {'role': 'user', 'text': 'half done'}, 'a line finished later is read whole'
assert n.phone_conversation('claude', phone_log)['messages'] == n.conversation_messages('claude', phone_log, keep=None, budget=None), \
    'reading in steps gives what one read gives'
phone_log.write_text(phone_turn(0))  # Rewritten (smaller): read afresh with a new generation.
assert n.phone_history_part(n.phone_conversation('claude', phone_log), phone_entry['gen'], 399)['reset']
# Images from the phone: saved beside STORE (0600), only real images, old ones cleaned up; pasted as a path before the text.
phone_png = __import__('base64').b64encode(b'\x89PNG\r\n\x1a\n' + bytes(64)).decode()
phone_image = n.phone_save_image(phone_png)
assert phone_image.parent == n.phone_images_dir() and str(phone_image).startswith(str(n.STORE.parent)) and phone_image.suffix == '.png'
assert os.stat(phone_image).st_mode & 0o777 == 0o600 and os.stat(phone_image.parent).st_mode & 0o777 == 0o700
for phone_bad in (__import__('base64').b64encode(b'#!/bin/sh\nrm -rf ~').decode(), 'not base64!', None):
    try:
        n.phone_save_image(phone_bad)
        raise AssertionError('only images are saved')
    except (ValueError, TypeError):
        pass
os.utime(phone_image, (0, 0))
assert not phone_image.exists() or n.phone_save_image(phone_png) and not phone_image.exists(), 'week-old images are deleted'
class PhonePasteTerm:
    ready, typed, pasted = True, 3, []
    page = type('Page', (), {'get_parent': lambda self: object()})()
    def paste_text(self, text): self.pasted.append(text)
    def feed_child(self, data): self.pasted.append(data)
phone_paste = PhonePasteTerm()
n.ChromeBridge.type_prompt(None, phone_paste, 'what is this?', ['/x/a.png'])
phone_until = time.monotonic() + 3
while len(phone_paste.pasted) < 4 and time.monotonic() < phone_until:
    n.GLib.MainContext.default().iteration(False)
assert phone_paste.pasted == ['/x/a.png', ' ', 'what is this?', b'\r'] and phone_paste.typed == 0, phone_paste.pasted
# A prompt that didn't go in (Claude Code drops the Enter of what is typed while it starts) gets Enter again, once the
# prompt hook's marker (cli/prompts/<term id>) is missing; never over an approval or a draft.
import subprocess
subprocess.run([sys.executable, str(Path(__file__).resolve().parent / 'assets/cli/hooks/nocturne_hook.py'), 'prompt', 'claude'],
               input=json.dumps({'prompt': 'hi', 'cwd': str(temp), 'session_id': 'submit-check'}), text=True, capture_output=True,
               env=dict(os.environ, NOCTURNE_CLI_DIR=str(n.cli_dir()), NOCTURNE_TERM_ID='submitterm'), timeout=60)
assert (n.cli_dir() / 'prompts' / 'submitterm').exists(), 'the prompt hook marks a submitted prompt'
submit_bridge, submit_lines = object.__new__(n.ChromeBridge), n.PhoneBridge.lines
class SubmitTerm(PhonePasteTerm):
    kind, term_id, deferred, typed, screen = 'claude', 'submitterm', False, 0, ['> hi']
n.PhoneBridge.lines = staticmethod(lambda term, count: term.screen)
try:
    submit_term = SubmitTerm()
    submit_term.pasted = []
    submit_bridge.resubmit(submit_term, time.time() - 30, 1)
    assert submit_term.pasted == [], 'a prompt the hook saw is not sent again'
    submit_bridge.resubmit(submit_term, time.time() + 5, 1)
    assert submit_term.pasted == [b'\r'], 'a prompt still waiting gets Enter again'
    submit_term.pasted, submit_term.screen = [], claude_screen
    submit_bridge.resubmit(submit_term, time.time() + 5, 1)
    assert submit_term.pasted == [], 'never Enter over an approval prompt'
    submit_term.screen, submit_term.typed = ['> hi'], 2
    submit_bridge.resubmit(submit_term, time.time() + 5, 1)
    assert submit_term.pasted == [], 'never once the user types in the tab'
finally:
    n.PhoneBridge.lines = staticmethod(submit_lines)
assert n.ChromeBridge.reports_prompts(SubmitTerm()) and not n.ChromeBridge.reports_prompts(types.SimpleNamespace(kind='shell'))
# Tapping an option on the phone: arrows from the selection, then Enter; an option's own shortcut key as itself.
choose_bridge, choose_lines = object.__new__(n.PhoneBridge), n.PhoneBridge.lines
choose_term = SubmitTerm()
choose_term.pasted, choose_term.typed, choose_term.screen = [], 0, resume_menu
choose_bridge.find = lambda tab: choose_term
n.PhoneBridge.lines = staticmethod(lambda term, count: term.screen)
try:
    def chosen(**request):
        choose_term.pasted = []
        answer = choose_bridge.choose(request)
        until = time.monotonic() + 3
        while answer.get('ok') and not (choose_term.pasted and choose_term.pasted[-1] in (b'\r', b'\x1b', b'y')) and time.monotonic() < until:
            n.GLib.MainContext.default().iteration(False)
        return answer, choose_term.pasted
    assert chosen(tab='t', alert=menu_alert['key'], index=2) == ({'ok': True}, [b'\x1b[B', b'\r'])
    assert chosen(tab='t', alert=menu_alert['key'], index=0) == ({'ok': True}, [b'\x1b[A', b'\r'])
    assert chosen(tab='t', alert=menu_alert['key'], index=1) == ({'ok': True}, [b'\r'])
    assert 'no longer' in chosen(tab='t', alert='stale', index=0)[0]['error'], 'a changed prompt is never answered blind'
    assert 'error' in chosen(tab='t', alert=menu_alert['key'], index=9)[0]
    choose_term.screen = codex_question
    assert chosen(tab='t', alert=codex_asks['key'], index=2) == ({'ok': True}, [b'\x1b[B', b'\x1b[B', b'\r'])
    choose_term.screen = claude_screen
    assert chosen(tab='t', alert=claude_alert['key'], index=2) == ({'ok': True}, [b'\x1b']), 'an option names its own key'
finally:
    n.PhoneBridge.lines = staticmethod(choose_lines)
# The screen is read to its last line with text, not to the cursor: Claude keeps the cursor on the selected option.
# Like VTE 0.84 after Claude Code clears the scrollback: the dropped rows read as empty and the scroll range restarts
# at 0 (no use for finding the bottom), while the cursor's row number keeps counting.
class ScreenTerm:
    buffer = [''] * 12 + ['old output', 'Which layout?', '', '❯ 1. Claude-app style', '  2. Bubbles', '', 'Enter to select · Esc to cancel', '', '']
    def get_vadjustment(self): return types.SimpleNamespace(get_lower=lambda: 0, get_upper=lambda: 8, get_value=lambda: 0)
    def get_cursor_position(self): return (2, 15)
    def get_row_count(self): return 8
    def get_column_count(self): return 80
    def get_text_range_format(self, fmt, start, _col, end, _cols): return ('\n'.join(self.buffer[start:end + 1]) + '\n', 0)
assert n.PhoneBridge.lines(ScreenTerm(), 40)[-3:] == ['  2. Bubbles', '', 'Enter to select · Esc to cancel'], 'lines below the cursor'
assert n.screen_alert(n.PhoneBridge.lines(ScreenTerm(), 40))['question'] == 'Which layout?', 'a question with the cursor on its first option'
assert n.phone_styled([(t, None) for t in [''] * 60 + ['● Done.', '', '', '', '  next', '', '❯', '', '']])[0] \
    == ['● Done.', '', '  next', '', '❯'], 'the phone screen drops the blank rows a cleared screen leaves (the user saw a black block)'
cleared = ['old answer', ' ▐▛███▜▌   Claude Code v2.1.339', 'resumed', ' ▐▛███▛█   Claude Code v2.1.339', '❯ /clear', '❯']
assert n.phone_since_clear(cleared, list(range(6)), 'claude') == (cleared[3:], [3, 4, 5]), \
    "after /clear the phone shows only the new screen (classic mode keeps the old conversation in the scrollback)"
assert n.phone_since_clear(['say Claude Code v2.1.339', 'ok'], [None, None], 'claude') == (['say Claude Code v2.1.339', 'ok'], [None, None]), \
    'only the banner row itself starts a new screen'
codex_new = ['old chat', '  >_ OpenAI Codex (v0.174.0)', '     ~/project', '› /new', '│ >_ OpenAI Codex (v0.174.0) │', '› Ask Codex']
assert n.phone_since_clear(codex_new, [None] * 6, 'codex')[0] == codex_new[4:], 'Codex clears the phone view like Claude (the user wants them the same)'
assert n.phone_since_clear(cleared, [None] * 6, 'shell')[0] == cleared, 'a shell keeps its whole history'
assert n.html_rows('<pre>a <font color="#00C000">ok</font> <font color="#D77757"><b>&lt;b&gt;</b></font>\nnext</pre>') == \
    [[['a ', '', False], ['ok', '#00c000', False], [' ', '', False], ['<b>', '#d77757', True]], [['next', '', False]]], 'VTE HTML colors'
assert [n.styled_row(r) for r in n.html_rows('<pre><font color="#00C000">● Done</font>   \nplain</pre>')] == \
    [('● Done', [[6, '#00c000', 0]]), ('plain', None)], 'colored runs as lengths of the trimmed text; a plain row sends None'
# The phone mirrors the whole history: the newest page first, older pages put in front poll by poll, then only changes.
def phone_apply(have, part):
    return part['lines'] if part.get('full') else part['prepend'] + have[:part['keep']] + part['lines']
history = [f'line {i}' for i in range(4000)]
part, sent = n.phone_screen_part(history, [None] * 4000, None, None)
assert part['full'] and len(part['lines']) == n.PHONE_PAGE and part['head'] == 4000 - n.PHONE_PAGE
have = phone_apply([], part)
while part:
    part, sent = n.phone_screen_part(history, [None] * len(history), sent, part['version'])
    have = phone_apply(have, part) if part else have
    if part and part['head'] == 0 and not part['prepend']:
        break
assert have == history, 'paged in from the newest to the oldest'
history = history[:-1] + ['line 3999 changed', 'line 4000']
part, sent = n.phone_screen_part(history, [None] * len(history), sent, sent['version'])
assert part['keep'] == 3999 and part['lines'] == ['line 3999 changed', 'line 4000'] and phone_apply(have, part) == history, 'only what changed'
assert n.phone_screen_part(history, [None] * len(history), sent, sent['version'])[0] is None, 'nothing changed'
assert n.phone_screen_part(history, [None] * len(history), sent, 'other')[0]['full'], 'a phone holding something else starts over'
have = history
grown = [f'older {i}' for i in range(300)] + history + ['line 4001']  # Older rows read in front, one line at the bottom.
part, sent = n.phone_screen_part(grown, [None] * len(grown), sent, sent['version'])
assert part['keep'] == len(have) and part['lines'] == ['line 4001'] and len(part['prepend']) == 300 and phone_apply(have, part) == grown, \
    'rows added in front shift the copy without resending it'
assert n.agent_idle(idle_term, n.IDLE_SLEEP)
shell_term = types.SimpleNamespace(pid=10, spawned_at=0, input_at=None, output_at=0)
assert n.shell_idle(shell_term, n.IDLE_SLEEP, {10: (1, 'bash')}), 'an untouched shell at its prompt is idle'
assert not n.shell_idle(shell_term, n.IDLE_SLEEP, {10: (1, 'bash'), 11: (10, 'vim notes.md')}), 'a running program keeps a shell'
assert not n.shell_idle(types.SimpleNamespace(pid=10, spawned_at=0, input_at=n.IDLE_SLEEP - 5, output_at=0), n.IDLE_SLEEP, {10: (1, 'bash')})
assert not n.agent_idle(types.SimpleNamespace(spawned_at=0, input_at=5, turn_end_at=4, output_at=0), 10 ** 6), 'running turn'
assert n.agent_idle(types.SimpleNamespace(spawned_at=0, input_at=5, turn_end_at=6, output_at=7), 10 ** 6)
assert not n.agent_idle(types.SimpleNamespace(spawned_at=0, input_at=None, turn_end_at=None, output_at=10 ** 6 - 60), 10 ** 6)
# Browser MCP stays session-local for both CLIs, and the native agent keeps one MCP process across calls.
browser_server = temp / 'browser-mcp-fixture.py'
browser_server.write_text('''import json, sys
calls = 0
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:
        continue
    method = message['method']
    if method == 'initialize':
        result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fixture', 'version': '1'}}
    elif method == 'tools/list':
        result = {'tools': [{'name': 'ping', 'description': 'Check browser connection.', 'inputSchema': {
            'type': 'object', 'properties': {'value': {'type': 'string'}}, 'required': ['value']}}]}
    elif method == 'tools/call':
        calls += 1
        result = {'content': [{'type': 'text', 'text': 'pong' + str(calls) + ':' + message['params']['arguments']['value']}]}
    else:
        result = {'content': []}
    print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}), flush=True)
''')
browser_command = [sys.executable, str(browser_server), '--isolated']
original_browser_command = n.browser_mcp_command
n.browser_mcp_command = lambda: browser_command
try:
    claude_browser = n.shlex.split(n.agent_launch('claude', 'claude --session-id x'))
    mcp_path = Path(claude_browser[claude_browser.index('--mcp-config') + 1])
    assert json.loads(mcp_path.read_text())['mcpServers']['chrome-devtools'] == {
        'command': browser_command[0], 'args': browser_command[1:]}
    assert mcp_path.stat().st_mode & 0o777 == 0o600
    codex_browser = n.shlex.split(n.agent_launch('codex', 'codex resume abc'))
    assert 'mcp_servers.chrome-devtools.command=' + json.dumps(browser_command[0]) in codex_browser
    assert 'mcp_servers.chrome-devtools.args=' + json.dumps(browser_command[1:]) in codex_browser
    assert {'browser_tools', 'browser_call'} <= {item['function']['name'] for item in n.native_tools()}
    browser_root = temp / 'browser-agent'
    browser_root.mkdir()
    browser_agent = n.NocturneAgent(browser_root, 'browser-test', emit=lambda _: None)
    try:
        assert 'ping: Check browser connection.' in browser_agent.execute_tool('browser_tools', {})
        assert 'inputSchema' in browser_agent.execute_tool('browser_tools', {'name': 'ping'})
        assert browser_agent.execute_tool('browser_call', {'name': 'ping', 'arguments_json': '{"value":"a"}'}) == 'pong1:a'
        assert browser_agent.execute_tool('browser_call', {'name': 'ping', 'arguments_json': '{"value":"b"}'}) == 'pong2:b'
    finally:
        browser_agent.cancel()
        assert browser_agent.browser is None
finally:
    n.browser_mcp_command = original_browser_command
# Gateway routes keep multiple providers server-side and give each client only the gateway credential.
gateway = n.validate_gateway({'base_url': 'http://127.0.0.1:4000/v1/', 'token': 'sk-test-gateway', 'routes': [
    {'name': 'claude-test', 'model': 'anthropic/test-model', 'key': 'provider-secret-a', 'client': 'claude'},
    {'name': 'coding-test', 'model': 'openai/test-model', 'key': 'os.environ/TEST_PROVIDER_KEY', 'client': 'codex'}]})
assert gateway['base_url'] == 'http://127.0.0.1:4000'
n.private_json(n.STORE.with_name('gateway.json'), gateway)
assert n.STORE.with_name('gateway.json').stat().st_mode & 0o777 == 0o600
assert n.gateway_config() == gateway
server_config = n.gateway_server_config(gateway)
assert [r['litellm_params']['model'] for r in server_config['model_list']] == ['anthropic/test-model', 'openai/test-model']
assert server_config['model_list'][1]['litellm_params']['api_key'] == 'os.environ/TEST_PROVIDER_KEY'
assert server_config['general_settings']['master_key'] == 'sk-test-gateway'
assert 'fallbacks' not in server_config and 'database_url' not in server_config['general_settings']
for url in ('http://remote.example.com', 'https://user:secret@example.com', 'https://example.com/?key=secret', 'file:///tmp/key'):
    try:
        n.gateway_url(url)
        raise AssertionError('Unsafe gateway URL accepted')
    except ValueError:
        pass
try:
    n.validate_gateway(dict(gateway, routes=[gateway['routes'][0], gateway['routes'][0]]))
    raise AssertionError('Duplicate model route accepted')
except ValueError:
    pass
saved_gateway = {'kind': 'codex', 'name': None, 'id': 'abc', 'gateway': 'coding-test'}
assert n.clean_sessions([saved_gateway]) == [saved_gateway]
for kind, route in zip(('claude', 'codex'), gateway['routes']):
    connection = n.gateway_route(route['name'], kind)
    command = n.agent_launch(kind, kind + ' resume abc', connection)
    env = n.gateway_environment(kind, *connection)
    assert 'sk-test-gateway' not in command and 'provider-secret-a' not in command
    assert 'provider-secret-a' not in json.dumps(env)
    if kind == 'claude':
        args = n.shlex.split(command)
        path = Path(args[args.index('--settings') + 1])
        settings_gateway = json.loads(path.read_text())
        assert settings_gateway['hooks'] == settings['hooks']
        assert settings_gateway['env']['ANTHROPIC_MODEL'] == 'claude-test'
        assert settings_gateway['env']['ANTHROPIC_AUTH_TOKEN'] == 'sk-test-gateway'
        assert settings_gateway['env']['ANTHROPIC_API_KEY'] == ''
        assert path.stat().st_mode & 0o777 == 0o600
    else:
        assert 'hooks.PreToolUse=' in command and 'wire_api=' in command and 'responses' in command
        assert 'env_key=' in command and env == {'NOCTURNE_GATEWAY_KEY': 'sk-test-gateway'}
try:
    n.gateway_route('removed-route', 'codex')
    raise AssertionError('A missing gateway route must not fall back to a direct provider')
except ValueError:
    pass
# Context optimization: immutable transcript, Unicode budgets, pinned constraints and valid tool pairs.
def context_read(number, path='lib.py', content=None):
    output = content if content is not None else '\n'.join(f'{i}: def function_{i}(): return {i}' for i in range(1, 501)) + '\n[500 total lines]'
    return [dict(type='function_call', call_id=str(number), name='read_file',
                 arguments=json.dumps(dict(path=path, start_line=1, line_count=500))),
            dict(type='function_call_output', call_id=str(number), output=output)]
context_input = [dict(type='message', role='user', content='Fix lib.py without changing its public interface.')]
for number in range(12): context_input += context_read(number)
context_input += [dict(type='message', role='user', content='Now inspect lib.py and preserve my local changes.')]
context_input += context_read(12)
context_original = json.dumps(context_input)
prepared, measure = n.agent_context(context_input, 'RULE: never overwrite unrelated work.', n.native_tools(), 'inspect lib.py')
assert json.dumps(context_input) == context_original, 'Context assembly mutated the durable transcript'
assert measure['after_upper_bound'] < measure['before_upper_bound'] // 4, measure
assert prepared[-1] == context_input[-1], 'Recent relevant source was lost despite available budget'
assert [x for x in prepared if x.get('role') == 'user'] == [x for x in context_input if x.get('role') == 'user']
assert [x for x in prepared if x.get('type') == 'function_call'] == [x for x in context_input if x.get('type') == 'function_call']
assert {x['call_id'] for x in prepared if x.get('type') == 'function_call_output'} == {x['call_id'] for x in prepared if x.get('type') == 'function_call'}
# Later mutations invalidate earlier source, even when the read would fit the budget.
stale = context_read(1) + [dict(type='function_call', call_id='edit', name='edit_file', arguments=json.dumps({'path': 'lib.py'})),
                          dict(type='function_call_output', call_id='edit', output='Edited lib.py; verification pending.')]
assert 'invalidated' in n.agent_context(stale)[0][1]['output']
assert n.agent_context(stale)[0][-1] == stale[-1]
# Most recent duplicate remains; paths differ so equal file contents never become false duplicates.
repeat = context_read(1) + context_read(2)
assert 'duplicate' in n.agent_context(repeat)[0][1]['output']
different = context_read(1, 'a.py') + context_read(2, 'b.py')
assert n.agent_context(different)[0] == different
# Bounded excerpts retain line attribution and prefer the relevant path to unrelated source.
ranked = [dict(type='message', role='user', content='Fix lib.py')] + context_read(1, 'unrelated.py') + context_read(2)
ranked_result, ranked_metrics = n.agent_context(ranked, prompt='lib.py', limit=27000, reserve=4096)
assert 'excerpt' in ranked_result[2]['output'] and ranked_result[-1] == ranked[-1], ranked_metrics
assert ranked_metrics['after_upper_bound'] <= ranked_metrics['input_budget']
# Hook guidance, tool failures, command exits and refusals are never cleared.
protected = [dict(type='message', role='user', content='old')]
for number, content in enumerate(('Blocked: forbidden', 'The user refused', 'Tool failed: bad path',
                                  '1: code\n[1 total lines]\n\ncustom guard guidance')):
    protected += context_read(number, content=content)
protected += [dict(type='message', role='user', content='new')]
assert n.agent_context(protected)[0] == protected
unicode_items = [dict(type='message', role='user', content='代码🙂' * 20000)]
try:
    n.agent_context(unicode_items)
    raise AssertionError('Oversized pinned user request escaped the context budget')
except n.AgentRuntimeError:
    pass
print('PASS: context budgets, stale reads, relevance, deduplication, immutable transcripts and pinned safety; fixture upper estimates:', measure)

# Exercise both real HTTP protocols, authentication, provider failures and redirect credential handling.
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
requests = []
class GatewayStub(BaseHTTPRequestHandler):
    status = 200
    native_steps = []
    stream_gate = None
    header_gate = None
    headers_started = None
    scope_text = None
    incomplete = False
    usage = None
    session_headers = []
    def log_message(self, *_):
        pass
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'data': [{'id': 'coding-test'}, {'id': 'claude-test'}]}).encode())
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        requests.append((self.path, self.headers['Authorization'], payload))
        self.session_headers.append(self.headers.get('x-session-id'))
        if self.header_gate is not None:
            self.headers_started.set()
            self.header_gate.wait(10)
        if self.path.endswith('/responses') and payload.get('stream'):
            scope = any('NOCTURNE_SCOPE' in str(m.get('content', '')) for m in payload.get('input', []) if isinstance(m, dict))
            if scope:
                prompt = payload['input'][-1]['content']
                casual = prompt in ('hi', 'HI!!!', 'hello', 'hey...', 'good morning', 'thanks', 'thank you!',
                                    'can you help me code?', 'Could you help with programming?', 'What can you do?')
                message = {'role': 'assistant', 'content': self.scope_text if self.scope_text is not None else json.dumps({'needs_project': not casual, 'reply': 'What would you like to build or fix?'})}
            else:
                message = self.native_steps.pop(0) if self.native_steps else {'role': 'assistant', 'content': 'ok'}
            output = []
            if message.get('content'):
                output.append({'type': 'message', 'role': 'assistant', 'id': 'msg_test', 'status': 'completed',
                    'content': [{'type': 'output_text', 'text': message['content'], 'annotations': []}]})
            for call in message.get('tool_calls') or []:
                output.append({'type': 'function_call', 'id': 'fc_' + call['id'], 'call_id': call['id'],
                    'name': call['function']['name'], 'arguments': call['function']['arguments'], 'status': 'completed'})
            self.send_response(self.status)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            events = []
            if message.get('content'):
                events.append({'type': 'response.output_text.delta', 'delta': message['content'], 'sequence_number': 0})
            events.append({'type': 'response.incomplete' if self.incomplete else 'response.completed', 'sequence_number': 1,
                'response': {'id': 'resp_test', 'object': 'response', 'status': 'incomplete' if self.incomplete else 'completed', 'output': output, **({'usage': self.usage} if self.usage is not None else {})}})
            for event in events:
                try:
                    self.wfile.write(('data: ' + json.dumps(event) + '\n\n').encode()); self.wfile.flush()
                    if not scope and self.stream_gate is not None:
                        self.stream_gate.wait(15)
                except (BrokenPipeError, ConnectionResetError):
                    return
            return
        if self.path.endswith('chat/completions'):
            message = self.native_steps.pop(0) if self.native_steps and payload.get('tools') else {'role': 'assistant', 'content': 'ok'}
            self.send_response(self.status)
            self.send_header('Content-Type', 'text/event-stream' if payload.get('stream') else 'application/json')
            self.end_headers()
            if payload.get('stream'):
                delta = dict(message)
                if delta.get('tool_calls'):
                    delta['tool_calls'] = [dict(c, index=i) for i, c in enumerate(delta['tool_calls'])]
                for chunk in ({'choices': [{'delta': delta, 'finish_reason': None}]},
                              {'choices': [{'delta': {}, 'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop'}]}):
                    try:
                        self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
                        self.wfile.flush()
                        if self.stream_gate is not None:
                            self.stream_gate.wait(15)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                try:
                    self.wfile.write(b'data: [DONE]\n\n')
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.wfile.write(json.dumps({'choices': [{'message': message}]}).encode())
            return
        self.send_response(self.status)
        self.send_header('Content-Type', 'application/json')
        if self.status == 307:
            self.send_header('Location', '/credential-leak')
        self.end_headers()
        self.wfile.write(json.dumps({'type': 'message', 'content': []} if self.path.endswith('messages')
                                   else {'object': 'response', 'output': []}).encode())
stub = ThreadingHTTPServer(('127.0.0.1', 0), GatewayStub)
thread = threading.Thread(target=stub.serve_forever, daemon=True)
thread.start()
try:
    connection = dict(gateway, base_url=f'http://127.0.0.1:{stub.server_port}')
    for route, endpoint in zip(gateway['routes'], ('/v1/messages', '/v1/responses')):
        assert n.probe_gateway(connection, route).startswith('Connected:')
        assert requests[-1][0:2] == (endpoint, 'Bearer sk-test-gateway')
        assert requests[-1][2]['model'] == route['name']
    GatewayStub.status = 401
    assert 'HTTP 401' in n.probe_gateway(connection, route)
    GatewayStub.status = 307
    count = len(requests)
    assert 'HTTP 307' in n.probe_gateway(connection, route) and len(requests) == count + 1
    GatewayStub.status = 200
    assert n.gateway_models(connection) == ['claude-test', 'coding-test']
    assert n.probe_gateway(connection, {'client': 'nocturne', 'name': 'coding-test'}).startswith('Connected:')
    assert requests[-1][0] == '/v1/responses', 'The native connection test must verify the SDK protocol'
    # A complete native agent turn reads, reviews impact, edits and tests through its own streamed tool loop.
    native_root = temp / 'native-project'
    native_root.mkdir()
    (native_root / 'lib.py').write_text('def double(value):\n    return value * 2\n')
    (native_root / 'use.py').write_text('from lib import double\nprint(double(3))\n')
    scope_settings = n.tools_path()
    scope_settings.write_text('{"hooks": {"scope-lock": true, "impact-check": false}}')
    scope_agent = n.NocturneAgent(native_root, 'scope-native', emit=lambda _: None)
    scope_write = {'path': 'scope-proof.py', 'content': 'value = 1\n'}
    scope_agent.hook('prompt', {'prompt': 'Create scope-proof.py.'})
    assert scope_agent.execute_tool('write_file', scope_write).startswith('Created scope-proof.py'), \
        'A normal prompted edit must run on the first call'
    missed = n.NocturneAgent(native_root, 'scope-missed', emit=lambda _: None)
    missed_write = {'path': 'scope-missed.py', 'content': 'value = 2\n'}
    assert missed.execute_tool('write_file', missed_write).startswith('Blocked: Nocturne scope rule')
    assert not (native_root / 'scope-missed.py').exists()
    assert missed.execute_tool('write_file', missed_write).startswith('Created scope-missed.py')
    scope_settings.write_text('{"hooks": {"scope-lock": false, "close-audit": false}}')
    outputs, approvals = [], []
    native = n.NocturneAgent(native_root, 'native-test', emit=outputs.append,
                            approve=lambda text: approvals.append(text) or True)
    native.model = 'coding-test'
    def native_call(name, args, number):
        return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': f'call_{number}', 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args)}}]}
    edit_args = {'path': 'lib.py', 'old_string': 'return value * 2', 'new_string': 'return value * 3'}
    GatewayStub.native_steps = [native_call('read_file', {'path': 'lib.py'}, 1),
        native_call('edit_file', edit_args, 2), native_call('edit_file', edit_args, 3),
        native_call('run_shell', {'command': 'python3 use.py'}, 4),
        {'role': 'assistant', 'content': 'Changed the multiplier and checked the caller.'}]
    native.turn('Change the multiplier to three and test its caller.', connection)
    assert 'return value * 3' in (native_root / 'lib.py').read_text()
    results = [m['content'] for m in native.messages if m['role'] == 'tool']
    assert results[1].startswith('NOT EXECUTED') and 'use.py' in results[1], results
    assert results[2].startswith('Edited') and 'after editing' in results[2], results
    assert 'Exit 0\n9' in results[3] and len(approvals) == 1, results
    native.approve = lambda _: False
    assert 'refused' in native.execute_tool('run_shell', {'command': 'touch denied.txt'})
    assert not (native_root / 'denied.txt').exists()
    assert 'refused' in native.execute_tool('run_shell', {'command': 'git commit -m refused'})
    assert not list((n.cli_dir() / 'snapshots').glob('*.json')), 'A refused shell command leaked its impact snapshot'
    assert native.path.stat().st_mode & 0o777 == 0o600
    resumed = n.NocturneAgent(native_root, 'native-test', emit=outputs.append)
    assert resumed.model == native.model and resumed.messages == native.messages
    resumed.messages.append(native_call('write_file', {'path': 'must-not-run.txt', 'content': 'x'}, 99))
    resumed.save()
    interrupted = n.NocturneAgent(native_root, 'native-test', emit=outputs.append)
    assert interrupted.messages[-1]['role'] == 'tool' and 'Interrupted' in interrupted.messages[-1]['content']
    assert not (native_root / 'must-not-run.txt').exists(), 'Restoring a session executed a pending tool call'
    try:
        native.project_path('../outside-project')
        raise AssertionError('Native file tools escaped their project')
    except ValueError:
        pass
    try:
        native.execute_tool('write_file', {'path': 'lib.py', 'content': 'discard user work'})
        raise AssertionError('Whole-file tool overwrote an existing file')
    except ValueError:
        pass
    # Layer 1: real transport/hook cancellation, serialized state and crash recovery.
    def runtime_agent(name):
        agent = n.NocturneAgent(native_root, name, emit=lambda _: None, approve=lambda _: True)
        agent.model = 'coding-test'
        return agent
    def run_thread(action):
        errors = []
        def run():
            try:
                action()
            except BaseException as error:
                errors.append(error)
        worker = threading.Thread(target=run)
        worker.start()
        return worker, errors
    def wait_for(predicate, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(.01)
        return False
    # Standalone greetings cannot inspect the repository, even with stale coding context or provider tool calls.
    for greeting in ('hi', 'HI!!!', 'hello', 'hey...', 'good morning', 'thanks', 'thank you!',
                     'can you help me code?', 'Could you help with programming?', 'What can you do?'):
        agent = runtime_agent('greeting-' + str(len(requests)))
        agent.append_message({'role': 'user', 'content': 'OLD_TASK_SHOULD_NOT_CONTINUE'})
        agent.append_message({'role': 'system', 'content': 'OLD_CONTEXT_SHOULD_NOT_BE_SENT'})
        count = len(requests)
        agent.turn(greeting, connection)
        assert len(requests) == count + 1 and agent.task['status'] == 'completed'
        sent = requests[-1][2]
        assert sent.get('tools') == [] and sent['max_output_tokens'] == 512
        assert sent['input'][1:] == [{'role': 'user', 'content': greeting}]
        assert agent.task['engine'] == 'openrouter-agent-sdk'
        assert not any(m.get('role') == 'tool' for m in agent.messages)
        for tool, args in (('list_files', {'path': '.'}), ('read_file', {'path': 'lib.py'}),
                           ('write_file', {'path': 'greeting-wrote.txt', 'content': 'bad'}),
                           ('run_shell', {'command': 'touch greeting-shell.txt'})):
            try:
                agent.execute_tool(tool, args)
                raise AssertionError('A conversational turn executed a tool')
            except n.AgentRuntimeError:
                pass
        assert not (native_root / 'greeting-wrote.txt').exists() and not (native_root / 'greeting-shell.txt').exists()
    # A new coding request after a greeting regains tools.
    GatewayStub.native_steps = [native_call('read_file', {'path': 'lib.py'}, 620),
                               {'role': 'assistant', 'content': 'Read the requested file.'}]
    agent.turn('Read lib.py.', connection)
    assert agent.task['status'] == 'completed' and requests[-1][2].get('tools')
    assert any(m.get('role') == 'tool' for m in agent.messages)
    try:
        GatewayStub.scope_text = 'invalid scope result'
        agent = runtime_agent('invalid-scope')
        count = len(requests)
        agent.turn('Read lib.py.', connection)
        assert len(requests) == count + 1 and agent.task['conversational']
        assert not any(m.get('role') == 'tool' for m in agent.messages)
    finally:
        GatewayStub.scope_text = None
    try:
        GatewayStub.incomplete = True
        agent = runtime_agent('sdk-incomplete')
        try:
            agent.turn('Read lib.py.', connection)
            raise AssertionError('An incomplete SDK response was accepted')
        except n.AgentRuntimeError:
            pass
        assert agent.task['status'] == 'failed' and not any(m.get('role') == 'tool' for m in agent.messages)
    finally:
        GatewayStub.incomplete = False
    agent = runtime_agent('context-roundtrip')
    (native_root / 'large.py').write_text('def helper(): return 1\n' * 500)
    GatewayStub.usage = {'input_tokens': 100, 'output_tokens': 10, 'total_tokens': 110,
                         'input_tokens_details': {'cached_tokens': 40}, 'cost': 0.001}
    GatewayStub.native_steps = [native_call('read_file', {'path': 'large.py', 'line_count': 500}, 710),
        native_call('read_file', {'path': 'large.py', 'line_count': 500}, 711),
        {'role': 'assistant', 'content': 'Inspected large.py.'}]
    count = len(requests)
    try:
        agent.turn('Read large.py twice to check this fixture.', connection)
    finally:
        GatewayStub.usage = None
    assert len(requests) == count + 4, 'Context optimization made additional inference requests'
    assert agent.task['context']['requests'] == 4 and agent.task['context']['compacted_results'] == 1, agent.task['context']
    assert agent.task['context']['saved_upper_bound_total'] > 8000
    assert agent.task['usage'] == dict(input_tokens=400, output_tokens=40, cached_tokens=160, reported_requests=4,
                                      cost_usd=0.004, cost_reported_requests=4), agent.task
    assert GatewayStub.session_headers[-4:] == [agent.session_id] * 4
    assert 'duplicate observation' in json.dumps(requests[-1][2]['input'])
    assert '[500 total lines]' in agent.messages[-2]['content'], 'Inference compaction destroyed the saved full read'
    assert json.loads(agent.path.read_text())['task']['usage'] == agent.task['usage']
    # Missing provider metrics remain unknown, rather than estimates being presented as real tokens.
    agent.turn('hi', connection)
    assert agent.task['usage'] == {} and 'context' in agent.task
    # A Stop-hook continuation reuses this turn's scope decision, saving one classification call.
    agent = runtime_agent('context-continuation')
    original_hook = agent.hook
    def continuation_hook(event, payload=None, **kwargs):
        result = original_hook(event, payload, **kwargs)
        if event == 'stop' and not payload.get('stop_hook_active'):
            result = dict(result, decision='block', reason='Explain the completed verification.')
        return result
    agent.hook = continuation_hook
    GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Task complete.'},
                               {'role': 'assistant', 'content': 'Verification complete.'}]
    count = len(requests)
    agent.turn('Inspect lib.py.', connection)
    assert len(requests) == count + 3 and agent.task['model_steps'] == 3
    # The rule review's report at the end of a turn is shown in the transcript, as Claude and Codex print it.
    agent = runtime_agent('rules-report')
    shown = []
    agent.notify = lambda kind, value: shown.append((kind, value))
    original_hook = agent.hook
    def report_hook(event, payload=None, **kwargs):
        result = original_hook(event, payload, **kwargs)
        return dict(result, systemMessage='Nocturne rules review passed: 1 changed file') if event == 'stop' else result
    agent.hook = report_hook
    GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Task complete.'}]
    agent.turn('Inspect lib.py.', connection)
    assert ('impact', 'Nocturne rules review passed: 1 changed file') in shown and agent.task['status'] == 'completed', shown
    # Oversized project instructions stop before the coding request; no silent instruction truncation.
    rules = native_root / 'AGENTS.md'
    rules.write_text('REQUIRED RULE ' * 6000)
    try:
        agent = runtime_agent('context-too-large')
        count = len(requests)
        try:
            agent.turn('Read lib.py.', connection)
            raise AssertionError('Oversized required instructions were silently truncated')
        except n.AgentRuntimeError as error:
            assert 'context budget' in str(error)
        assert len(requests) == count + 1 and agent.task['model_steps'] == 1
    finally:
        rules.unlink()
    print('PASS: official OpenRouter Agent SDK scope gate, streaming, guarded tools, invalid scope and incomplete responses')
    cancellation_times = {}
    for mode in ('cancel', 'deadline'):
        agent = runtime_agent('headers-' + mode)
        agent.request_timeout = .3 if mode == 'deadline' else 120
        GatewayStub.header_gate, GatewayStub.headers_started = threading.Event(), threading.Event()
        gate = GatewayStub.header_gate
        worker, errors = run_thread(lambda: agent.turn('Check the project.', connection))
        try:
            assert GatewayStub.headers_started.wait(5), 'The HTTP request never started'
            start = time.monotonic()
            if mode == 'cancel':
                agent.cancel()
            worker.join(1.5)
            cancellation_times[mode] = round(time.monotonic() - start, 3)
            assert not worker.is_alive(), 'A request remained blocked before response headers'
            assert errors and isinstance(errors[0], KeyboardInterrupt if mode == 'cancel' else n.AgentRuntimeError), errors
            saved = json.loads(agent.path.read_text())
            assert saved['task']['status'] == ('interrupted' if mode == 'cancel' else 'failed'), saved['task']
        finally:
            gate.set()
            GatewayStub.header_gate = None
            agent.cancel()
            worker.join(5)
    # A hook handler exception must stop a native edit, while vendor hook output stays compatible.
    actual_hook = n.HOOK_SCRIPT
    crash_hook = temp / 'crash-hook.py'
    crash_hook.write_text('import runpy, sys\nns = runpy.run_path(' + repr(str(actual_hook)) + ')\n'
        'def crash(*args): raise RuntimeError("injected check failure")\n'
        'ns["HANDLERS"]["pre-tool"] = crash\nns["main"](sys.argv)\n')
    try:
        n.HOOK_SCRIPT = crash_hook
        agent = runtime_agent('failed-check')
        GatewayStub.native_steps = [native_call('write_file', {'path': 'must-stay-missing.txt', 'content': 'unsafe'}, 601)]
        try:
            agent.turn('Create a file.', connection)
            raise AssertionError('A failed mandatory hook was accepted')
        except n.AgentRuntimeError:
            pass
        assert not (native_root / 'must-stay-missing.txt').exists()
        assert json.loads(agent.path.read_text())['task']['status'] == 'failed'
        assert agent.messages[-1]['role'] == 'tool' and 'Interrupted' in agent.messages[-1]['content']
        try:
            agent.hook('unknown-event')
            raise AssertionError('An unknown mandatory hook event was accepted')
        except n.AgentRuntimeError:
            pass
        for provider in ('claude', 'codex'):
            output = n.subprocess.run([sys.executable, str(crash_hook), 'pre-tool', provider],
                input=json.dumps({'cwd': str(native_root)}), text=True, capture_output=True, check=True)
            assert json.loads(output.stdout) == {}, 'The vendor hook failure protocol changed'
        invalid_hook = temp / 'invalid-hook.py'
        for text in ('print("{}")', 'print("[]")', 'print("not json")', 'raise SystemExit(2)'):
            invalid_hook.write_text(text)
            n.HOOK_SCRIPT = invalid_hook
            try:
                agent.execute_tool('write_file', {'path': 'invalid-check.txt', 'content': 'unsafe'})
                raise AssertionError('An invalid mandatory hook was accepted')
            except n.AgentRuntimeError:
                pass
            assert not (native_root / 'invalid-check.txt').exists()
        slow_hook = temp / 'slow-hook.py'
        marker = temp / 'hook-started'
        slow_hook.write_text('import time\nfrom pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\ntime.sleep(30)\nprint("{}")\n')
        n.HOOK_SCRIPT = slow_hook
        agent = runtime_agent('hook-cancel')
        worker, errors = run_thread(lambda: agent.turn('Wait for the check.', connection))
        try:
            assert wait_for(marker.exists), 'The slow hook never started'
            writers = [threading.Thread(target=lambda k=i: [agent.queue_prompt(f'follow-up-{k}-{j}') for j in range(5)]) for i in range(4)]
            for writer in writers:
                writer.start()
            for writer in writers:
                writer.join()
            start = time.monotonic()
            agent.cancel()
            worker.join(1.5)
            cancellation_times['hook'] = round(time.monotonic() - start, 3)
            assert not worker.is_alive() and errors and isinstance(errors[0], KeyboardInterrupt), errors
            assert not agent.processes, 'A cancelled hook process was not reaped'
            saved = json.loads(agent.path.read_text())
            assert len(set(saved['pending_prompts'])) == 20 and saved['task']['status'] == 'interrupted'
        finally:
            agent.cancel()
            worker.join(5)
        agent = runtime_agent('hook-deadline')
        agent.hook_timeout = .15
        try:
            agent.turn('Wait for the check.', connection)
            raise AssertionError('A hook exceeded its runtime deadline')
        except n.AgentRuntimeError:
            pass
        assert agent.task['status'] == 'failed' and not agent.processes
    finally:
        n.HOOK_SCRIPT = actual_hook
    # Invalid persisted guard settings cannot silently disable native policy checks.
    settings_path = n.tools_path()
    settings_bytes = settings_path.read_bytes() if settings_path.exists() else None
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text('{broken')
        try:
            agent.hook('pre-tool', {'tool_name': 'Write', 'tool_input': {'file_path': str(native_root / 'lib.py')}})
            raise AssertionError('Corrupt policy settings were treated as an empty policy')
        except n.AgentRuntimeError:
            pass
    finally:
        if settings_bytes is None:
            settings_path.unlink()
        else:
            settings_path.write_bytes(settings_bytes)
    # Queue consumption and user-message persistence happen in the same saved state transition.
    agent = runtime_agent('hook-cancel')
    prompt = agent.pending_prompts[0]
    GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Queue recovered.'}]
    agent.turn(prompt, connection, queued=True)
    saved = json.loads(agent.path.read_text())
    assert saved['task']['status'] == 'completed' and len(saved['pending_prompts']) == 19
    assert sum(m.get('role') == 'user' and m.get('content') == prompt for m in saved['messages']) == 1
    agent.set_phase('executing', status='running', tool_call_id='crash-call')
    agent.append_message(native_call('write_file', {'path': 'crash-replayed.txt', 'content': 'unsafe'}, 602))
    resumed = runtime_agent('hook-cancel')
    assert resumed.task['status'] == 'interrupted' and resumed.pending_prompts == agent.pending_prompts
    assert resumed.messages[-1]['role'] == 'tool' and not (native_root / 'crash-replayed.txt').exists()
    assert json.loads(resumed.path.read_text())['task']['status'] == 'interrupted'
    # Concurrent turns are rejected before changing conversation/queue state.
    agent.turn_lock.acquire()
    before = agent.path.read_bytes()
    try:
        try:
            agent.turn('A concurrent turn.', connection)
            raise AssertionError('A concurrent turn was accepted')
        except n.AgentRuntimeError:
            pass
        assert agent.path.read_bytes() == before
    finally:
        agent.turn_lock.release()
    # A failed after-edit check remains durable and must recover before any next model request.
    post_crash = temp / 'post-crash.py'
    post_crash.write_text('import runpy, sys\nns = runpy.run_path(' + repr(str(actual_hook)) + ')\n'
        'def crash(*args): raise RuntimeError("injected post failure")\n'
        'ns["HANDLERS"]["post-tool"] = crash\nns["main"](sys.argv)\n')
    agent = runtime_agent('pending-after-check')
    GatewayStub.native_steps = [native_call('write_file', {'path': 'checked-after-resume.py', 'content': 'x = 1\n'}, 603)]
    try:
        n.HOOK_SCRIPT = post_crash
        try:
            agent.turn('Create a module.', connection)
            raise AssertionError('A post-edit check failure did not stop the turn')
        except n.AgentRuntimeError:
            pass
        assert (native_root / 'checked-after-resume.py').exists()
        assert json.loads(agent.path.read_text())['pending_check']['tool_name'] == 'Write'
    finally:
        n.HOOK_SCRIPT = actual_hook
    agent = runtime_agent('pending-after-check')
    GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Recovered the pending check.'}]
    agent.turn('Inspect current state.', connection)
    assert json.loads(agent.path.read_text())['pending_check'] is None and agent.task['status'] == 'completed'
    # Invalid tool calls remain recoverable; runtime failures and exhausted deadlines stop the turn.
    agent = runtime_agent('invalid-tool-recovery')
    bad_call = native_call('read_file', {'path': 'lib.py'}, 604)
    bad_call['tool_calls'][0]['function']['arguments'] = '{invalid'
    GatewayStub.native_steps = [bad_call, {'role': 'assistant', 'content': 'Recovered.'}]
    agent.turn('Inspect the file.', connection)
    assert agent.task['status'] == 'completed' and agent.task['tool_failures'] == 1
    agent = runtime_agent('provider-failure')
    try:
        GatewayStub.status = 503
        try:
            agent.turn('Inspect the file.', connection)
            raise AssertionError('A provider failure was accepted')
        except RuntimeError as error:
            assert '503' in str(error)
        assert agent.task['status'] == 'failed'
    finally:
        GatewayStub.status = 200
    agent = runtime_agent('turn-deadline')
    agent.turn_timeout = 0
    try:
        agent.turn('Inspect the file.', connection)
        raise AssertionError('The turn deadline was not enforced')
    except n.AgentRuntimeError:
        pass
    assert agent.task['status'] == 'failed'
    # An approval modal must respect the turn deadline too.
    terminal = n.AgentTerminal('approval-deadline')
    terminal.agent.deadline = time.monotonic() - 1
    try:
        terminal.request_approval('Wait for approval.')
        raise AssertionError('An approval waited past the turn deadline')
    except n.AgentRuntimeError:
        pass
    # Prompts rejected by policy must not leak into subsequent model context.
    rejecting_hook = temp / 'rejecting-hook.py'
    rejecting_hook.write_text('import json, sys\n'
        'data = json.load(sys.stdin)\n'
        'print(json.dumps(dict(nocturne_ok=True, **({"decision":"block","reason":"Denied"} '
        'if sys.argv[1] == "prompt" else {}))))\n')
    agent = runtime_agent('blocked-prompt')
    try:
        n.HOOK_SCRIPT = rejecting_hook
        agent.turn('DO_NOT_SEND_THIS_BLOCKED_PROMPT', connection)
        assert agent.task['status'] == 'blocked'
    finally:
        n.HOOK_SCRIPT = actual_hook
    GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Allowed turn.'}]
    agent.turn('Allowed request.', connection)
    assert all(m.get('content') != 'DO_NOT_SEND_THIS_BLOCKED_PROMPT' for m in requests[-1][2]['input'])
    assert not any(any(k.startswith('nocturne_') for k in m) for m in requests[-1][2]['input'])
    print('PASS: native runtime state, queued prompt recovery, mandatory hook failures, provider failures, deadlines; cancellation seconds:', cancellation_times)
    # The native CLI discovers its models and switches them without launching either vendor CLI.
    n.private_json(n.STORE.with_name('gateway.json'), connection)
    # SIGTERM during a piped request must persist interruption and reap transport resources.
    stopped_record = {'kind': 'nocturne', 'name': None, 'id': None}
    stopped_command = n.agent_command(stopped_record)
    GatewayStub.header_gate, GatewayStub.headers_started = threading.Event(), threading.Event()
    gate = GatewayStub.header_gate
    stopped = n.subprocess.Popen(n.shlex.split(stopped_command), stdin=n.subprocess.PIPE,
        stdout=n.subprocess.DEVNULL, stderr=n.subprocess.DEVNULL, cwd=native_root, text=True)
    try:
        stopped.stdin.write('Wait for the provider.\n')
        stopped.stdin.flush()
        assert GatewayStub.headers_started.wait(5)
        competing = n.subprocess.run(n.shlex.split(stopped_command), input='/exit\n', cwd=native_root,
            capture_output=True, text=True, timeout=5)
        assert competing.returncode == 1 and 'already open' in competing.stdout, competing.stdout
        stopped.terminate()
        stopped.wait(timeout=3)
        state = json.loads((n.cli_dir() / 'agent-sessions' / f'{stopped_record["id"]}.json').read_text())
        assert state['task']['status'] == 'interrupted'
    finally:
        gate.set()
        GatewayStub.header_gate = None
        if stopped.poll() is None:
            stopped.kill()
            stopped.wait()
        stopped.stdin.close()
    record_native = {'kind': 'nocturne', 'name': None, 'id': None}
    command_native = n.agent_command(record_native)
    assert '--agent-run' in command_native and record_native['id']
    assert n.agent_launch('nocturne', command_native) == command_native
    assert n.clean_sessions([record_native]) == [record_native]
    cli = n.subprocess.run(n.shlex.split(command_native), input='/exit\n', cwd=native_root,
                           capture_output=True, text=True, timeout=30)
    assert cli.returncode == 0 and 'Model: claude-test' in cli.stdout and 'Ready.' in cli.stdout, cli.stdout + cli.stderr
    assert 'AVAILABLE MODELS' not in cli.stdout and 'Choose model' not in cli.stdout, 'Startup blocked on a model picker'
    cli = n.subprocess.run(n.shlex.split(command_native), input='/model\n2\n/exit\n', cwd=native_root,
                           capture_output=True, text=True, timeout=30)
    assert cli.returncode == 0 and 'NOCTURNE AGENT' in cli.stdout and 'AVAILABLE MODELS' in cli.stdout, cli.stdout + cli.stderr
    assert 'Model: claude-test' in cli.stdout and 'Model: coding-test' in cli.stdout
    fresh_command = n.agent_command({'kind': 'nocturne', 'name': None, 'id': None})
    fresh = n.subprocess.run(n.shlex.split(fresh_command), input='/exit\n', cwd=native_root,
                            capture_output=True, text=True, timeout=30)
    assert fresh.returncode == 0 and 'Model: coding-test' in fresh.stdout and 'Choose model' not in fresh.stdout
    # A real PTY exercises the interactive CLI (the pipe mode above is only for scripts).
    import pty, fcntl, termios, struct, select
    master, slave = pty.openpty()
    original_tty = termios.tcgetattr(slave)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 110, 0, 0))
    interactive_record = {'kind': 'nocturne', 'name': None, 'id': None}
    interactive_command = n.agent_command(interactive_record)
    interactive = n.subprocess.Popen(n.shlex.split(interactive_command), stdin=slave, stdout=slave, stderr=slave,
                                     cwd=native_root, env=dict(os.environ, TERM='xterm-256color'), start_new_session=True)
    screen = bytearray()
    def tty_wait(predicate, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return
            if interactive.poll() is not None:
                raise AssertionError('Interactive CLI exited: ' + screen.decode('utf-8', 'replace')[-2000:])
            if select.select([master], [], [], .05)[0]:
                screen.extend(os.read(master, 65536))
        raise AssertionError('Interactive CLI timed out: ' + screen.decode('utf-8', 'replace')[-2000:])
    def tty_send(data):
        os.write(master, data)
    try:
        tty_wait(lambda: b'enter send' in screen)
        assert b'\x1b[?1049h' in screen and b'Choose model number' not in screen
        tty_send(b'/')
        tty_wait(lambda: b'Commands' in screen)
        tty_send(b'model\r')
        tty_wait(lambda: b'Select model' in screen and b'claude-test' in screen)
        tty_send(b'\x1b[A\r')
        preferences = n.STORE.with_name('agent-preferences.json')
        tty_wait(lambda: json.loads(preferences.read_text())['model'] == 'claude-test')
        assert interactive.poll() is None
        tty_send(b'\x1b[200~explain\nthis project\x1b[201~\r')
        transcript_path = n.cli_dir() / 'agent-sessions' / f"{interactive_record['id']}.json"
        def saved_answer():
            messages = json.loads(transcript_path.read_text())['messages']
            return messages and messages[-1].get('role') == 'assistant' and messages[-1].get('content') == 'ok'
        tty_wait(saved_answer)
        transcript_native = json.loads(transcript_path.read_text())
        assert [m['content'] for m in transcript_native['messages'] if m['role'] == 'user'] == ['explain\nthis project']
        GatewayStub.native_steps = [native_call('run_shell', {'command': 'touch declined-by-ui.txt'}, 501),
                                   {'role': 'assistant', 'content': 'The command was declined.'}]
        at = len(screen)
        tty_send(b'run the check\r')
        tty_wait(lambda: b'Approval required' in screen[at:])
        tty_send(b'n')
        tty_wait(lambda: any(m.get('content') == 'The command was declined.' for m in json.loads(transcript_path.read_text())['messages']))
        assert not (native_root / 'declined-by-ui.txt').exists()
        command = "python3 -c \"import time;from pathlib import Path;Path('running-ui.txt').write_text('yes');time.sleep(30);Path('after-stop-ui.txt').write_text('bad')\""
        GatewayStub.native_steps = [native_call('run_shell', {'command': command}, 502)]
        at = len(screen)
        tty_send(b'run the slow check\r')
        tty_wait(lambda: b'Approval required' in screen[at:])
        tty_send(b'y')
        tty_wait(lambda: (native_root / 'running-ui.txt').exists())
        tty_send(b'\x1b')
        tty_wait(lambda: b'Interrupted' in screen[at:])
        assert not (native_root / 'after-stop-ui.txt').exists(), 'Esc failed to stop the running shell process'
        GatewayStub.stream_gate = threading.Event()
        GatewayStub.native_steps = [{'role': 'assistant', 'content': 'Streaming test in progress'}]
        at = len(screen)
        tty_send(b'check streaming\r')
        tty_wait(lambda: b'Streaming test in progress' in screen[at:])
        at = len(screen)
        tty_send(b'\x1b')
        tty_wait(lambda: b'Interrupted' in screen[at:], seconds=5)
        GatewayStub.stream_gate.set()
        GatewayStub.stream_gate = None
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
        tty_send(b'/status\r')
        tty_wait(lambda: b'Session:' in screen[at:])
        tty_send(b'/exit\r')
        interactive.wait(timeout=5)
        assert interactive.returncode == 0
        assert termios.tcgetattr(slave) == original_tty, 'The CLI did not restore terminal input settings'
    finally:
        if GatewayStub.stream_gate is not None:
            GatewayStub.stream_gate.set()
            GatewayStub.stream_gate = None
        if interactive.poll() is None:
            interactive.kill()
            interactive.wait()
        os.close(master)
        os.close(slave)
    n.private_json(n.STORE.with_name('gateway.json'), gateway)
finally:
    stub.shutdown()
    stub.server_close()
    thread.join()
skills = sorted(p.name for p in n.APP_SKILLS.iterdir())
links = temp / 'codex/skills'
assert sorted(p.name for p in links.iterdir()) == skills and all((links / name).is_symlink() for name in skills), list(links.iterdir())
# Another app's copy of a Nocturne skill (Atelier's atelier-impact-check) is switched off by name in Nocturne's Codex sessions.
(links / 'other-impact-check').mkdir()
(links / 'other-impact-check' / 'SKILL.md').write_text('---\nname: other-impact-check\n---\n')
assert n.shadowing_skills() == ['other-impact-check'] and 'skills.config=[{name="other-impact-check",enabled=false}]' in n.agent_launch('codex', 'codex')
n.shutil.rmtree(links / 'other-impact-check')
(links / 'mine').mkdir()
n.save_agent_tools(dict(n.agent_tools(), skills={'nocturne-debugging': False}))
n.agent_launch('claude', 'claude')
assert not (links / 'nocturne-debugging').exists() and (links / 'mine').is_dir(), 'A disabled skill keeps its link, or a user skill was touched'
assert not (n.cli_dir() / 'skills/.claude/skills/nocturne-debugging').exists()
native_disabled = n.NocturneAgent(native_root, 'skills-disabled')
assert 'nocturne-debugging' not in {s['name'] for s in n.hooklib().list_skills(native_disabled.skill_root)}
# The hook script: guards ask (Claude) or refuse when Nocturne cannot ask (Codex), rules block, edits get an impact list.
work = temp / 'hooks'
work.mkdir()
(work / 'lib.py').write_text('def price(value):\n    return value * 2  # price\n')
(work / 'use.py').write_text('from lib import price\nprint(price(3), "price")\n')

def hook(event, provider, payload, **env):
    result = n.subprocess.run([sys.executable, str(n.HOOK_SCRIPT), event, provider], input=json.dumps(dict(payload, cwd=str(work))),
                              capture_output=True, text=True, timeout=30, env={**os.environ, **n.agent_env('check'), 'NOCTURNE_PROJECT': str(work), **env})
    return json.loads(result.stdout or '{}')
out = hook('pre-tool', 'claude', {'tool_name': 'Bash', 'tool_input': {'command': 'git add -A && git commit -m x'}})['hookSpecificOutput']
assert out['permissionDecision'] == 'ask' and 'commit' in out['permissionDecisionReason'], out
out = hook('pre-tool', 'codex', {'tool_name': 'shell', 'tool_input': {'command': ['bash', '-lc', 'npm install left-pad']}})['hookSpecificOutput']
assert out['permissionDecision'] == 'deny' and 'npm install' in out['permissionDecisionReason'], out
assert hook('pre-tool', 'claude', {'tool_name': 'Bash', 'tool_input': {'command': 'git status'}}) == {}
# The user keeps one branch active in the folder they chose: switching it, or adding and removing worktrees, asks first.
for command in ('git switch main', 'git checkout -b fix', 'git -C api checkout dev', 'git worktree add ../w ocr', 'git worktree remove ../w', 'gh pr checkout 7'):
    out = hook('pre-tool', 'claude', {'tool_name': 'Bash', 'tool_input': {'command': command}})['hookSpecificOutput']
    assert out['permissionDecision'] == 'ask' and 'permission' in out['permissionDecisionReason'], (command, out)
out = hook('pre-tool', 'codex', {'tool_name': 'shell', 'tool_input': {'command': ['bash', '-lc', 'git switch main']}})['hookSpecificOutput']
assert out['permissionDecision'] == 'deny' and 'git switch' in out['permissionDecisionReason'], out
for command in ('git checkout -- lib.py', 'git checkout lib.py', 'git worktree list', 'git branch -a'):
    out = hook('pre-tool', 'claude', {'tool_name': 'Bash', 'tool_input': {'command': command}}).get('hookSpecificOutput', {})
    assert 'permissionDecision' not in out, (command, out)  # Restoring a file writes, so it may carry the scope note, but never asks.
# The Git panel opens on a main checkout, never a linked worktree whose folder name merely sorts first.
picked = [{'root': '/w/rbt-03-04-frontend', 'common': '/w/spndx-frontend/.git'}, {'root': '/w/spndx-backend', 'common': '/w/spndx-backend/.git'},
          {'root': '/w/spndx-frontend', 'common': '/w/spndx-frontend/.git'}]
assert n.default_checkout('/w', picked) == '/w/spndx-backend' and n.default_checkout('/w/spndx-frontend/src', picked) == '/w/spndx-frontend'
# Only commands that change dependencies need approval; project scripts (tests, typecheck, builds) run without asking.
for command in ('npm run typecheck', 'npm test -- --runTestsByPath src/a.test.ts', 'cd backend && pnpm build', 'yarn lint', 'npx tsc --noEmit'):
    assert hook('pre-tool', 'codex', {'tool_name': 'shell', 'tool_input': {'command': ['bash', '-lc', command]}}) == {}, command
hooks = n.hooklib()
assert [hooks.package_intent(c) for c in ('pnpm add zod', 'npm --prefix api ci', 'yarn', 'git status && npm i', 'pnpm dlx x')] == \
    ['pnpm add', 'npm ci', 'yarn install', 'npm i', 'pnpm dlx']
# A refusal is remembered for two minutes only, so one "no" can't block a command for the rest of the session.
real_cli = os.environ.get('NOCTURNE_CLI_DIR')
os.environ['NOCTURNE_CLI_DIR'] = str(n.cli_dir())  # Never the running Nocturne's approvals.
approvals = n.cli_dir() / 'approvals'
approvals.mkdir(parents=True, exist_ok=True)
(n.cli_dir() / 'alive').touch()
(approvals / 'refused.json').write_text(json.dumps({'s9:npm install x': time.time(), 's8:npm install x': time.time() - 600}))
assert hooks.ask_nocturne(str(work), 'codex', 's9', 'Packages', 'r', 'npm install x') is False
hooks.APPROVAL_WAIT = 0.5
assert hooks.ask_nocturne(str(work), 'codex', 's8', 'Packages', 'r', 'npm install x') is None, 'An old refusal must ask again'
(approvals / 'refused.json').write_text(json.dumps(['s9:npm install x']))  # The old, permanent list is ignored.
assert hooks.ask_nocturne(str(work), 'codex', 's9', 'Packages', 'r', 'npm install x') is None
for leftover in approvals.iterdir():
    leftover.unlink()
hooks.APPROVAL_WAIT = 120
os.environ.pop('NOCTURNE_CLI_DIR') if real_cli is None else os.environ.__setitem__('NOCTURNE_CLI_DIR', real_cli)
# The impact check runs by itself before an edit: every place that uses the code it changes.
out = hook('pre-tool', 'claude', {'tool_name': 'Edit', 'tool_input': {'file_path': str(work / 'lib.py'), 'old_string': 'return value * 2', 'new_string': 'return value'}})
context = out['hookSpecificOutput']['additionalContext']
assert 'Changing: price (function' in context and 'use.py:1 import' in context and 'use.py:2 call' in context and 'lib.py:2' not in context, context
edit = {'tool_name': 'Edit', 'tool_input': {'file_path': str(work / 'lib.py'), 'old_string': 'return value * 2', 'new_string': 'return value'}}
assert hook('pre-tool', 'claude', edit, NOCTURNE_NODE='/bin/false')['hookSpecificOutput']['additionalContext'] == context, 'Without Node the built-in parsers must give the same answer'
# Tree-sitter (through Node) also reads Go, Rust and Java, and only matches uses in the same language.
if n.shutil.which('node'):
    (work / 'cart.go').write_text('package shop\nfunc (c *Cart) Checkout() int { return price(1) } // price\nfunc price(v int) int { return v * 2 }\n')
    (work / 'report.go').write_text('package shop\nfunc Report() int { return price(4) + len("price") }\n')
    out = hook('pre-tool', 'claude', {'tool_name': 'Edit', 'tool_input': {'file_path': str(work / 'cart.go'), 'old_string': 'return v * 2', 'new_string': 'return v'}})
    context = out['hookSpecificOutput']['additionalContext']
    assert 'cart.go:2 call in Checkout' in context and 'report.go:2 call in Report' in context and 'use.py' not in context and context.count('report.go') == 1, context
    for name in ('cart.go', 'report.go'):
        (work / name).unlink()
# Codex edits through apply_patch: the removed lines before the edit, the added lines after it.
patch = '*** Begin Patch\n*** Update File: lib.py\n@@\n-    return value * 2  # price\n+    return value * 3  # price\n*** End Patch\n'
context = hook('pre-tool', 'codex', {'tool_name': 'apply_patch', 'tool_input': {'input': patch}})['hookSpecificOutput']['additionalContext']
assert 'Changing: price (function' in context and 'use.py:2 call' in context, context
original = (work / 'lib.py').read_text()
(work / 'lib.py').write_text(original.replace('* 2', '* 3'))
context = hook('post-tool', 'codex', {'tool_name': 'apply_patch', 'tool_input': {'input': patch}})['hookSpecificOutput']['additionalContext']
assert 'after editing lib.py' in context and 'use.py:2 call' in context, context
impact_events = [json.loads(line) for line in (n.cli_dir() / 'activity.jsonl').read_text().splitlines() if line.strip()]
assert {r['event'] for r in impact_events if r.get('hook') == 'impact-check' and r.get('tool') == 'apply_patch'
        and r.get('detail', '').startswith('lib.py:')} >= {'pre-tool', 'post-tool'}, 'Direct edits need auditable before and after records'
(work / 'lib.py').write_text(original)
# The impact radius follows imports: a file counts when it imports the name from the edited module (directly, under a
# module alias, or through a package that re-exports it); one that only shares the name is listed apart.
radius = temp / 'radius'
for name, text in {
    'shop/__init__.py': 'from .pricing import load\n',
    'shop/pricing.py': 'RATE = 2\n\n\ndef load(x):\n    def done(v):\n        return v + RATE\n    return done(x)\n\n\n'
                       'class Cart:\n    def __init__(self):\n        self.items = []\n\n    def total(self):\n        return len(self.items)\n',
    'shop/orders.py': 'from shop.pricing import load, Cart\n\n\ndef order(cart):\n    return load(1) + cart.total()\n\n\ndef fresh():\n    return Cart()\n',
    'shop/api.py': 'import shop.pricing as pricing\n\n\ndef handle(load):\n    return pricing.load(load)\n',
    'shop/views.py': 'from shop import load\nprint(load(2))\n',
    'other/store.py': 'def load(path):\n    return path\n\n\nprint(load("a"), "load")\n\n\nclass Box:\n    def total(self):\n        return 0\n',
    'shop/billing.py': 'from shop.pricing import Cart\nfrom other.store import Box\n\n\ndef bill(c: Cart):\n    b = Box()\n    x = c.total()\n'
                       '    y = b.total()\n    return x + y\n\n\nclass Big(Cart):\n    def more(self):\n        return self.total()\n',
    'shop/alias.py': 'from shop.pricing import load as fetch\nprint(fetch(1))\n',
    'shop/plugin.py': "import importlib.util\n\n\ndef pricing_module():\n    spec = importlib.util.spec_from_file_location('pricing', 'shop/pricing.py')\n"
                      "    module = importlib.util.module_from_spec(spec)\n    spec.loader.exec_module(module)\n    return module\n",
    'shop/runner.py': 'import shop.plugin as plugin\nimport other.store as store\n\n\ndef go():\n    return plugin.pricing_module().load(1) + store.load(2)\n',
    'golang/go.mod': 'module example.com/app\n',
    'golang/calc/calc.go': 'package calc\n\ntype Calc struct{ F int }\n\nfunc Add(a, b int) int {\n\treturn a + b\n}\n\nfunc (c *Calc) Total() int {\n\treturn c.F\n}\n',
    'golang/other/other.go': 'package other\n\ntype Box struct{}\n\nfunc (b Box) Total() int { return 0 }\n\nfunc Add(x int) int { return x }\n',
    'golang/main.go': 'package main\n\nimport (\n\tm "example.com/app/calc"\n\t"example.com/app/other"\n)\n\nfunc main() {\n\tc := m.Calc{}\n'
                      '\to := other.Box{}\n\tprintln(m.Add(1, 2))\n\tprintln(other.Add(3))\n\tprintln(c.Total())\n\tprintln(o.Total())\n}\n',
    'rs/Cargo.toml': '[package]\nname = "app"\n',
    'rs/src/lib.rs': 'pub mod shop;\npub mod other;\n',
    'rs/src/shop.rs': 'pub const RATE: i64 = 2;\n\npub fn price(v: i64) -> i64 {\n    v * RATE\n}\n',
    'rs/src/other.rs': 'pub fn price(v: i64) -> i64 {\n    v\n}\n',
    'rs/src/main.rs': 'use app::shop::price;\n\nfn main() {\n    let a = price(1);\n    let b = app::other::price(2);\n    println!("{} {}", a, b);\n}\n',
    'jv/com/app/Util.java': 'package com.app;\n\npublic class Util {\n    public static int clamp(int v) {\n        return v;\n    }\n}\n',
    'jv/com/web/Page.java': 'package com.web;\n\nimport com.app.Util;\n\npublic class Page {\n    int show() {\n        return Util.clamp(1);\n    }\n}\n',
    'jv/com/web/Other.java': 'package com.web;\n\npublic class Other {\n    static int clamp(int v) { return v; }\n\n    int show() {\n        return clamp(2);\n    }\n}\n',
    'other/report.py': 'from other.store import load\n\n\ndef total(x):\n    return load(x)\n',
    'web/money.ts': 'export function load(x: number) {\n  const y = x * 2;\n  return y;\n}\n',
    'web/index.ts': "export * from './money';\n",
    'web/use.ts': "import { load } from './index';\nimport * as m from './money';\nload(1); m.load(2);\n",
    'web/other.ts': "const load = (s: string) => s;\nload('x');\n",
}.items():
    (radius / name).parent.mkdir(parents=True, exist_ok=True)
    (radius / name).write_text(text)
n.subprocess.run(['git', '-C', str(radius), 'init', '-q'], check=True)
n.subprocess.run(['git', '-C', str(radius), 'add', '.'], check=True)

def radius_hook(payload, **env):
    result = n.subprocess.run([sys.executable, str(n.HOOK_SCRIPT), 'pre-tool', 'claude'], input=json.dumps(dict(payload, cwd=str(radius))),
                              capture_output=True, text=True, timeout=30,
                              env={**os.environ, **n.agent_env('check'), 'NOCTURNE_PROJECT': str(radius), **env})
    return json.loads(result.stdout or '{}')

def radius_check(old, path='shop/pricing.py', **extra):
    payload = {'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / path), 'old_string': old, 'new_string': old + ' ', **extra}}
    with_ts = radius_hook(payload)
    assert radius_hook(payload, NOCTURNE_NODE='/bin/false') == with_ts, f'Tree-sitter and the built-in parsers disagree on {old!r}'
    return with_ts
out = radius_check('    def done(v):')
context = out['hookSpecificOutput']['additionalContext']
assert 'Changing: load (function' in context and 'done (function' in context, 'A nested helper reaches its callers through its parent'
for site in ('shop/orders.py:1 import', 'shop/orders.py:5 call in order', 'shop/api.py:5 call in handle', 'shop/views.py:1 import',
             'shop/views.py:2 call', 'shop/__init__.py:1 import', 'shop/pricing.py:7 call in load', 'shop/alias.py:2 call',
             'shop/runner.py:6 call in go'):
    assert site in context, (site, context)
assert 'other/' not in context.split('Also named')[0] and 'shop/api.py:4' not in context, 'Another module\'s load or a parameter is not a use'
assert 'Also named in 2 file(s)' in context and 'other/report.py' in context, context
assert out['systemMessage'].startswith('Nocturne impact check: shop/pricing.py — load, done, '), 'The user sees that the check ran'
context = radius_check('RATE = 2')['hookSpecificOutput']['additionalContext']
assert 'Changing: RATE (variable' in context and 'shop/pricing.py:6 reference in done' in context, context
context = radius_check('        self.items = []')['hookSpecificOutput']['additionalContext']
assert 'Cart (class' in context and 'shop/orders.py:9 call in fresh' in context, 'A constructor change reaches every place that creates the class'
context = radius_check('        return len(self.items)')['hookSpecificOutput']['additionalContext']
assert 'Changing: total (method' in context and 'shop/orders.py:5 call in order' in context \
    and 'other/report.py' not in context.split('Also named')[0], context
# A method call counts on a receiver of the edited class or a subclass, never on another class's same-named method.
assert 'shop/billing.py:7 call in bill' in context and 'shop/billing.py:14 call in more' in context and 'shop/billing.py:8' not in context, context
context = radius_check('RATE', replace_all=True)['hookSpecificOutput']['additionalContext']
assert 'RATE (variable' in context and 'done (function' in context, 'replace_all changes every occurrence'
assert radius_check('def lod(x):') == {}, 'Text that is not in the file is an edit that cannot apply'
context = radius_check('  const y = x * 2;', 'web/money.ts')['hookSpecificOutput']['additionalContext']
assert 'Changing: load (function' in context and 'web/use.ts:1 import' in context and 'web/use.ts:3 call' in context, context
assert 'web/other.ts' not in context.split('Also named')[0] and 'Also named in 1 file(s)' in context, context
# Go packages, Rust modules and Java packages: a use counts through the import path, `crate::module`, or the package.
if n.shutil.which('node'):
    context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / 'golang/calc/calc.go'), 'old_string': '\treturn a + b',
                                                             'new_string': '\treturn b + a'}})['hookSpecificOutput']['additionalContext']
    assert 'golang/main.go:11 call in main' in context and 'golang/main.go:12' not in context, context
    context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / 'golang/calc/calc.go'), 'old_string': '\treturn c.F',
                                                             'new_string': '\treturn c.F + 1'}})['hookSpecificOutput']['additionalContext']
    assert 'golang/main.go:13 call in main' in context and 'golang/main.go:14' not in context, context
    context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / 'rs/src/shop.rs'), 'old_string': '    v * RATE',
                                                             'new_string': '    v * RATE * 2'}})['hookSpecificOutput']['additionalContext']
    assert 'rs/src/main.rs:1 import' in context and 'rs/src/main.rs:4 call in main' in context and 'rs/src/main.rs:5' not in context, context
    context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / 'rs/src/shop.rs'), 'old_string': 'pub const RATE: i64 = 2;',
                                                             'new_string': 'pub const RATE: i64 = 3;'}})['hookSpecificOutput']['additionalContext']
    assert 'Changing: RATE (variable' in context and 'rs/src/shop.rs:4 reference in price' in context, context
    context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(radius / 'jv/com/app/Util.java'), 'old_string': '        return v;',
                                                             'new_string': '        return v + 1;'}})['hookSpecificOutput']['additionalContext']
    assert 'jv/com/web/Page.java:7 call in show' in context and 'jv/com/web/Other.java' not in context.split('Also named')[0], context
outside = temp / 'outside-repo'
outside.mkdir()
(outside / 'tool.py').write_text('def main():\n    return 1\n')
context = radius_hook({'tool_name': 'Edit', 'tool_input': {'file_path': str(outside / 'tool.py'), 'old_string': '    return 1',
                                                             'new_string': '    return 2'}})['hookSpecificOutput']['additionalContext']
assert 'Changing: main (function' in context and 'shop/' not in context, 'A file outside the project must not be checked against it'
# Edits a shell command makes (sed -i, cat > file) get the check after the command, for both CLIs, with and without git.

def hook_at(cwd, event, provider, payload):
    result = n.subprocess.run([sys.executable, str(n.HOOK_SCRIPT), event, provider], input=json.dumps(dict(payload, cwd=str(cwd))),
                              capture_output=True, text=True, timeout=30, env={**os.environ, **n.agent_env('check'), 'NOCTURNE_PROJECT': str(cwd)})
    return json.loads(result.stdout or '{}')
# Nocturne's impact hook must report module-level edits too, and identify the required GUI check
# when static call-site matching cannot see an indirect behavior test.
coverage_root = temp / 'hook-coverage'
coverage_root.mkdir()
(coverage_root / 'nocturne.py').write_text('FLAG = True\n\ndef select_session():\n    return FLAG\n')
(coverage_root / 'check.py').write_text('assert True\n')
module_patch = '*** Begin Patch\n*** Update File: nocturne.py\n@@\n-FLAG = True\n+FLAG = False\n*** End Patch\n'
module_context = hook_at(coverage_root, 'pre-tool', 'codex',
                         {'tool_name': 'apply_patch', 'tool_input': {'input': module_patch}})['hookSpecificOutput']['additionalContext']
assert 'Changing: FLAG (variable' in module_context and 'nocturne.py:4 reference in select_session' in module_context \
    and 'python3 check.py' in module_context, module_context
(coverage_root / 'nocturne.py').write_text((coverage_root / 'nocturne.py').read_text().replace('FLAG = True', 'FLAG = False'))
module_after = hook_at(coverage_root, 'post-tool', 'codex',
                       {'tool_name': 'apply_patch', 'tool_input': {'input': module_patch}})['hookSpecificOutput']['additionalContext']
assert 'after editing nocturne.py' in module_after and 'Changed: FLAG (variable' in module_after, module_after
indirect = hooks.analyze_edit(str(coverage_root), 'nocturne.py', ['    return FLAG'])
indirect_context = hooks.format_impact(indirect)
assert indirect['tests'] == [] and 'No direct test reference' in indirect_context and 'python3 check.py' in indirect_context, indirect_context
(coverage_root / 'use.py').write_text('from nocturne import select_session\nprint(select_session())\n')
generated = coverage_root / 'dist' / 'bundle'
generated.mkdir(parents=True)
(generated / 'use.py').write_text((coverage_root / 'use.py').read_text())
for args in (['init', '-q'], ['add', '.']):
    n.subprocess.run(['git', '-C', str(coverage_root), *args], check=True, capture_output=True)
indirect = hooks.analyze_edit(str(coverage_root), 'nocturne.py', ['    return FLAG'])
assert {site['file'] for site in indirect['sites']} == {'use.py'}, 'Generated dist code polluted the impact call sites'
assert 'dist/bundle/use.py' not in hooks.code_files(str(coverage_root), True), 'Generated dist code polluted shell snapshots'
snaps = n.cli_dir() / 'snapshots'
bash = {'tool_name': 'Bash', 'tool_use_id': 'toolu_check1', 'tool_input': {'command': "sed -i 's/value \\* 2/value * 4/' lib.py"}}
assert hook('pre-tool', 'claude', bash) == {} and (snaps / 'toolu_check1.json').is_file()
(work / 'lib.py').write_text(original.replace('* 2', '* 4'))
context = hook('post-tool', 'claude', bash)['hookSpecificOutput']['additionalContext']
assert 'The shell command changed this file' in context and 'price (function' in context and 'use.py:2 call' in context, context
assert not (snaps / 'toolu_check1.json').exists(), 'The snapshot must go once the command is done'
(work / 'lib.py').write_text(original)
assert hook('pre-tool', 'claude', {'tool_name': 'Bash', 'tool_use_id': 'toolu_ro', 'tool_input': {'command': 'git status && rg price | head 2>&1'}}) == {}
assert not (snaps / 'toolu_ro.json').exists(), 'Read-only commands need no snapshot'
assert hook('post-tool', 'claude', {'tool_name': 'Bash', 'tool_use_id': 'toolu_ro', 'tool_input': {'command': 'git status'}}) == {}
grepo = temp / 'shell-git'
grepo.mkdir()
(grepo / 'lib.py').write_text('def price(value):\n    return value * 2\n\n\ndef tax(value):\n    return value / 10\n')
(grepo / 'use.py').write_text('from lib import price, tax\nprint(price(3), tax(4))\n')
for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init']):
    n.subprocess.run(['git', '-C', str(grepo), *args], check=True, capture_output=True)
shell = {'tool_name': 'shell', 'session_id': 'codex-s', 'tool_input': {'command': ['bash', '-lc', "sed -i 's/value \\/ 10/value \\/ 20/' lib.py"]}}
assert hook_at(grepo, 'pre-tool', 'codex', shell) == {}
(grepo / 'lib.py').write_text((grepo / 'lib.py').read_text().replace('/ 10', '/ 20'))
context = hook_at(grepo, 'post-tool', 'codex', shell)['hookSpecificOutput']['additionalContext']
assert 'Changed: tax (function' in context and 'price (' not in context and 'use.py:2 call' in context, context
# Codex skips hooks it has not trusted; Nocturne must not launch an unguarded session.
assert n.codex_hooks_trusted() is False
assert n.codex_hook_launch_error()
blocked = []
fake_workspace = type('GuardWorkspace', (), {'project': {'path': str(grepo)}, 'plain': False,
                                            'window': type('GuardWindow', (), {'message': lambda self, text: blocked.append(text)})()})()
assert n.Workspace.new_session(fake_workspace, 'codex') is None and len(blocked) == 1
fake_term = type('GuardTerm', (), {'kind': 'codex', 'deferred': True, 'launch': ('codex', None, None),
                                  'feed': lambda self, text: blocked.append(text)})()
n.Workspace.start_term(fake_workspace, fake_term)
assert fake_term.deferred and len(blocked) == 2, 'A saved Codex tab must stay deferred without hooks'
codex_config = n.codex_home() / 'config.toml'
trusted_hooks = ''.join(f'[hooks.state."/<session-flags>/config.toml:{e}:0:0"]\ntrusted_hash = "sha256:x"\n'
                        for e in ('session_start', 'user_prompt_submit', 'pre_tool_use', 'post_tool_use', 'stop'))
codex_config.write_text(trusted_hooks)
assert n.codex_hooks_trusted() is True
assert n.codex_hook_launch_error() is None
codex_config.write_text('[hooks.state."/<session-flags>/config.toml:stop:0:0"]\ntrusted_hash = "sha256:x"\n')
assert n.codex_hooks_trusted() is False
assert n.codex_hook_launch_error()
codex_config.write_text(trusted_hooks)
for skill in n.APP_SKILLS.iterdir():
    head = (skill / 'SKILL.md').read_text().split('\n---\n', 1)[0]
    assert 'disable-model-invocation: true' in head, f'{skill.name} may be loaded by Claude itself'
    assert 'allow_implicit_invocation: false' in (skill / 'agents/openai.yaml').read_text(), f'{skill.name} may be picked by Codex itself'
n.save_agent_tools(dict(n.agent_tools(), rules=[{'id': 'r', 'name': 'Protect env', 'enabled': True, 'event': 'pre-tool', 'matcher': 'Edit|Write',
                                                 'path': '**/*.env', 'action': 'block', 'argument': 'Never edit .env files.'}]))
out = hook('pre-tool', 'claude', {'tool_name': 'Write', 'tool_input': {'file_path': str(work / 'app.env'), 'content': ''}})['hookSpecificOutput']
assert out['permissionDecision'] == 'deny' and out['permissionDecisionReason'] == 'Never edit .env files.', out
for source in ('startup', 'resume', 'clear'):
    assert hook('session-start', 'codex', {'session_id': 's1', 'source': source}) == {}, f'A {source} session must start with nothing loaded'
# Global user rules are the explicit exception: both CLIs receive them in any folder and again after compaction.
n.save_agent_tools(dict(n.agent_tools(), agent_rules=['Always use MVVM for UI code.']))
other_project = temp / 'another-project'
other_project.mkdir()
for provider in ('claude', 'codex'):
    for folder in (work, other_project):
        for source in ('startup', 'resume', 'clear', 'compact'):
            added = hook_at(folder, 'session-start', provider, {'session_id': 'other', 'source': source})
            assert 'Always use MVVM for UI code.' in added['hookSpecificOutput']['additionalContext'], (provider, folder, source, added)
assert 'Always use MVVM' in n.hooklib().global_rule_context(n.agent_tools())
n.save_agent_tools(dict(n.agent_tools(), agent_rules=[]))
# Route overlapping global impact skills on prompts, without loading skills at startup.
(temp / 'impact-off.json').write_text(json.dumps({'hooks': {'impact-check': False, 'scope-lock': False, 'close-audit': False}}))
for provider in ('claude', 'codex'):
    context = hook('prompt', provider, {'prompt': 'Fix this defect'})['hookSpecificOutput']['additionalContext']
    assert 'Nocturne' in context and 'Do not implicitly invoke atelier-impact-check' in context, context
    assert hook('prompt', provider, {'prompt': 'Fix this defect'},
                NOCTURNE_TOOLS=str(temp / 'impact-off.json')) == {}, 'Disabled impact checks must add no routing context'
# Project memory is fresh on every prompt, scoped to the imported project, and absent at startup.
memory = work / '.nocturne/memory'
memory.mkdir(parents=True)
entry = memory / 'local-db.md'
entry.write_text('---\ntype: correction\n---\nLocal PostgreSQL runs natively, never in Docker.\n')
for provider in ('claude', 'codex'):
    context = hook('prompt', provider, {'prompt': 'Investigate the database'},
                   NOCTURNE_PROJECT=str(work))['hookSpecificOutput']['additionalContext']
    assert 'Local PostgreSQL runs natively' in context and 'before investigating' in context, context
    assert context.startswith('Project memory') and 'do not search the web' in context, context
    answer = hook('prompt', provider, {'prompt': 'Why is PostgreSQL slow here?'}, NOCTURNE_PROJECT=str(work))
    asked = answer['hookSpecificOutput']['additionalContext']
    assert 'local-db.md  (relevant to this request)' in asked, asked
    # The user sees that memory was read: both CLIs show a hook's systemMessage in the conversation.
    assert answer['systemMessage'].startswith('Nocturne checked the memory index: 1 entry, 1 matched (local-db.md); loaded'), answer
    quiet = hook('prompt', provider, {'prompt': 'Rename the button'}, NOCTURNE_PROJECT=str(work))
    assert quiet['systemMessage'].endswith('1 entry, none matched this prompt, nothing loaded'), quiet
    assert 'runs natively' not in quiet['hookSpecificOutput']['additionalContext'], 'An unmatched entry must not be loaded'
    # Relevance is whole words: "per" inside "impersonation" or a shared "local" must not flag an unrelated entry.
    (memory / 'perf-notes.md').write_text('---\ntype: fact\n---\nSet per-page limits locally.\n')
    asked = hook('prompt', provider, {'prompt': 'how does impersonation work locally?'}, NOCTURNE_PROJECT=str(work))['hookSpecificOutput']['additionalContext']
    assert 'perf-notes' not in asked, 'An entry that only shares a common word must not be loaded or listed'
    (memory / 'perf-notes.md').unlink()
    assert hook('session-start', provider, {'source': 'startup'}) == {}
entry.write_text('---\ntype: correction\n---\nUpdated database fact.\n')
context = hook('prompt', 'codex', {'prompt': 'Check the db'}, NOCTURNE_PROJECT=str(work))['hookSpecificOutput']['additionalContext']
assert 'Updated database fact' in context and 'runs natively' not in context, 'The index must refresh when an entry changes (db = database)'
(temp / 'memory-off.json').write_text(json.dumps({'hooks': {'project-memory': False}}))
off = hook('prompt', 'codex', {'prompt': 'Continue'}, NOCTURNE_TOOLS=str(temp / 'memory-off.json'), NOCTURNE_PROJECT=str(work))
assert 'Updated database fact' not in off['hookSpecificOutput']['additionalContext'] and 'systemMessage' not in off, off
# A large memory: the hook checks its table of contents and index first, and loads only what the prompt is about.
for i in range(40):
    (memory / f'topic-{i}.md').write_text(f'---\nname: topic-{i}\ndescription: Notes on subsystem{i}\ntype: fact\n---\n' + ('filler text ' * 400))
(memory / 'redis-cache.md').write_text('---\nname: redis-cache\ndescription: Redis is not used locally\ntype: environment\nkeywords: cache, valkey\n---\n'
                                       '# Local\nNo Redis locally.\n\n# Staging\nValkey on port 6380.\n')
answer = hook('prompt', 'codex', {'prompt': 'Why is the valkey cache slow?'}, NOCTURNE_PROJECT=str(work))
context = answer['hookSpecificOutput']['additionalContext']
assert 'Valkey on port 6380' in context and 'filler text' not in context and len(context.split('When this task is done')[0]) < 4000, context
assert 'is generated by Nocturne from memory: never edit it' in context, 'Agents must not hand-edit the index (seen in a real run)'
# Words every coding request uses (repo, app, file, project) never make an entry relevant (seen in a real run).
(memory / 'naming.md').write_text('---\nname: naming\ndescription: Tiger means the invoicing API\ntype: naming\n---\nTiger is the invoicing API (repo invoice-api, app_rw user).\n')
generic = hook('prompt', 'codex', {'prompt': 'Add a docstring in app.py and count the files in the repo project'}, NOCTURNE_PROJECT=str(work))
assert 'none matched' in generic['systemMessage'], generic['systemMessage']
(memory / 'naming.md').unlink()
assert '(redis-cache.md)' in answer['systemMessage'] and '42 entries, 1 matched' in answer['systemMessage'], answer['systemMessage']
contents = (work / '.nocturne/index/CONTENTS.md').read_text()
assert '## Table of contents' in contents and '## Index' in contents and 'Staging — line' in contents and '**valkey** — in redis-cache (memory)' in contents, contents[:2000]
# Words count in their context, like a book's index: a keyword another entry or report is about ("alert" in an API-testing
# habit, while the Alert Center report is about alerts) never pulls that entry for a request about budget alerts.
qualified = temp / 'qualified'
(qualified / '.nocturne/memory').mkdir(parents=True)
(qualified / '.nocturne/reports').mkdir(parents=True)
(qualified / '.nocturne/memory/api-validation-workflow.md').write_text(
    '---\nname: api-validation-workflow\ndescription: Validate API changes with an authenticated local tenant run\ntype: preference\n'
    'keywords: api, postman, manual, test, validation, tenant, alert\n---\n\nFor alert producers, check budget distribution lists and '
    'email recipients after create and edit.\n')
(qualified / '.nocturne/memory/google-login.md').write_text(
    '---\nname: google-login\ndescription: Google login needs the OAuth client from the backend env\ntype: environment\n'
    'keywords: google, login, oauth\n---\n\nLogin alerts show when the OAuth client is missing.\n')
(qualified / '.nocturne/reports/20261019-000001-alert-center.md').write_text(
    '---\nid: 20261019-000001-alert-center\ntitle: Alert Center end-to-end\n---\n# Alert Center end-to-end\n\n## Bell\nThe alert bell counts '
    'unread alerts. Budget alerts email the recipients.\n')
(qualified / '.nocturne/reports/20261019-000002-budgets.md').write_text(
    '---\nid: 20261019-000002-budgets\ntitle: Budgets CRUD\n---\n# Budgets CRUD\n\n## Create\nA budget sends alerts to its distribution '
    'list. Alerts alerts alerts email the list.\n')
lookup = lambda prompt: n.hooklib().memory_context(str(qualified), prompt=prompt)[1]
found = lookup('if a user creates a budget they can add a distributiong list so alert 1 emails 1 and 2, alert 2 only email 1')
assert found['relevant'] == [] and set(found['reports']) == {'20261019-000001-alert-center.md', '20261019-000002-budgets.md'}, found
assert lookup('how do I test the alert api with postman?')['relevant'] == ['api-validation-workflow.md']
assert lookup('the login alert does not show')['relevant'] == ['google-login.md'], 'Its own subject (login) qualifies the shared word'
assert lookup('the alert bell count is off')['relevant'] == [], 'A shared word alone pulls no memory entry'
assert n.hooklib().known_terms({'d': {'weight': {'distribut': 1}}}, {'distributiong'}) == {'distribut'}, 'A misspelt word still finds its index entry'
index = (qualified / '.nocturne/index/CONTENTS.md').read_text()
assert '- **alert / alerts**\n  - in Alert Center end-to-end (`20261019-000001-alert-center.md`): § Alert Center end-to-end' in index, index
assert '  - in api-validation-workflow (memory)' in index and '  - in Budgets CRUD (`20261019-000002-budgets.md`): § Budgets CRUD' in index, index
# Everyday requests load nothing, misspelt ones still find their entry (found by QA prompts against real projects).
sweep = temp / 'sweep'
(sweep / '.nocturne/memory').mkdir(parents=True)
(sweep / '.nocturne/reports').mkdir(parents=True)
for name, description, keywords in [
        ('screenshot-tool', 'Lightshot is the built-in screenshot tool; it grabs all monitors', 'lightshot, screenshot, camera, monitor'),
        ('notes-feature', 'Notes are a Notion-style Agent view group saved as Markdown outside the project', 'notes, notion, markdown'),
        ('pr-comment-review', 'Review pull request comments before merging and run the tests', 'pull request, review, comments, test'),
        ('local-gcp-impersonation', 'Local GCP access uses service account impersonation', 'gcp, impersonate, service account')]:
    (sweep / f'.nocturne/memory/{name}.md').write_text(f'---\nname: {name}\ndescription: {description}\ntype: fact\nkeywords: {keywords}\n---\n\n{description}.\n')
for rel, title in [('20261019-000001-alert-center', 'Alert Center cache and tests'), ('20261019-000002-budgets', 'Budgets cache refresh'),
                   ('20261019-000003-notes-feature', 'Notes feature')]:
    (sweep / f'.nocturne/reports/{rel}.md').write_text(f'---\nid: {rel}\ntitle: {title}\n---\n# {title}\n\n## Flow\nTraced.\n')
pick = lambda prompt: sorted(n.hooklib().memory_context(str(sweep), prompt=prompt)[1]['relevant'])
for prompt in ['the test is flaky', 'center the div', 'cache the response', 'commit the changes', 'the request is slow',
               '[Image #3] the page is blank', 'so this prompts can still retrieve right and correct memris',
               'also check if there are tools in python that coorects grammar and worong speelings, but the correctioness '
               'should based on grmmar. just like waht i type her',
               '↳ Nocturne checked the memory index: 4 entries, 1 matched (screenshot-tool.md)\ncenter the div',
               # One word of a description ("Agent" in the notes entry) is not what the entry is about (seen in a real run).
               'in top right, add another icon for agent rules not isolated each workspace. if user add rule like always usse '
               'MVVM approach it should apply in all projects in every session start via hooks']:
    assert pick(prompt) == [], (prompt, pick(prompt))
for prompt, wanted in [('scrnshot broken', 'screenshot-tool.md'), ('screenshot broken', 'screenshot-tool.md'),
                       ('ntoes broken', 'notes-feature.md'), ('notse broken', 'notes-feature.md'),
                       ('screenshot of the notes page is blank', 'notes-feature.md'),
                       ('impersonaton broken', 'local-gcp-impersonation.md'), ('reveiw pull reqest comments', 'pr-comment-review.md'),
                       ('open a pull request', 'pr-comment-review.md'), ('where are the GCP credentials', 'local-gcp-impersonation.md')]:
    assert pick(prompt) == [wanted], (prompt, pick(prompt))
notes_found = n.hooklib().memory_context(str(sweep), prompt='notion style notes')[1]
assert notes_found['relevant'] == ['notes-feature.md'] and notes_found['reports'] == ['20261019-000003-notes-feature.md'], \
    'A report pointer is judged against the other reports, not against the memory entry'
# The full memory QA (211 prompts, life cycle, scale, race, damaged files, upkeep notes, the 115-entry memory, the
# dictionary and its training) lives in memory_check.py; memory_stress.py writes 20,000+ developer requests, sampled here.
import memory_check
import memory_stress
memory_failures = memory_check.run(temp / 'memory-qa')
assert not memory_failures, '\n'.join(memory_failures[:20])
# Project rules (.nocturne/rules): loading at session start and the turn-end review, every way of editing, in rules_check.py.
import rules_check
rules_check.main()
# The nocturne-review skill's helper (PR intake, separate clone, locations, publishing) against a fake gh, in review_check.py.
import review_check
review_check.main()
# The header's Chat / CLI switch and the chat view of an agent tab (a fake Claude CLI in a real terminal), in a window of its own.
chat_run = n.subprocess.run([n.sys.executable, str(Path(__file__).with_name('chat_check.py'))], capture_output=True, text=True, timeout=240)
assert chat_run.returncode == 0 and 'chat checks passed' in chat_run.stdout, chat_run.stdout[-1500:] + chat_run.stderr[-1500:]
for stress_round in range(len(memory_stress.TEMPLATES)):
    stress_failures, stress_report = memory_stress.run(temp / f'memory-stress-{stress_round}', 1000, seed=stress_round, rounds=(stress_round,))
    assert not stress_failures, '\n'.join(stress_report[:30])
stress_terms = n.hooklib().prompt_terms('A11Y and 2FA on PostgreSQL, not app.tsx; logged in, logging in prod')
assert {'accessibility', '2fa', 'postgresql', 'login', 'log'} <= stress_terms and 'typescript' not in stress_terms, stress_terms
hooks_lib = n.hooklib()
assert hooks_lib.one_slip('ntoes', 'notes') and hooks_lib.one_slip('budgt', 'budget') and not hooks_lib.one_slip('code', 'codex')
assert hooks_lib.word_stem('impersonate') == hooks_lib.word_stem('impersonation') == hooks_lib.word_stem('impersonated')
# A same-size edit whose mtime was put back is still seen (the cache also keys on ctime).
shot = sweep / '.nocturne/memory/screenshot-tool.md'
before = shot.stat()
shot.write_text(shot.read_text().replace('Lightshot', 'Flameshot').replace('lightshot', 'flameshot'))  # Same size.
os.utime(shot, (before.st_atime, before.st_mtime))
assert pick('flameshot') == ['screenshot-tool.md'], 'A stale cached record hid the edit'
assert 'topic-7.md' not in hook('prompt', 'codex', {'prompt': 'Continue'}, NOCTURNE_PROJECT=str(work))['hookSpecificOutput']['additionalContext'].split('This session')[0]
for path in memory.iterdir():
    path.unlink()
# Turn records of sessions idle for two weeks are dropped when a new prompt arrives.
stale_turn = n.cli_dir() / 'memory-turns' / 'gone.json'
stale_turn.parent.mkdir(parents=True, exist_ok=True)
stale_turn.write_text('{}')
os.utime(stale_turn, (time.time() - 20 * 86400, time.time() - 20 * 86400))
hook('prompt', 'codex', {'session_id': 'fresh', 'prompt': 'hello'}, NOCTURNE_PROJECT=str(work))
assert not stale_turn.exists() and (n.cli_dir() / 'memory-turns' / 'fresh.json').exists()
(work / '.nocturne/reports').mkdir(parents=True)
os.environ['NOCTURNE_UPKEEP_AUTOSTART'] = '0'  # The GUI suite must not start a real background Codex process.
upkeep_jobs = n.cli_dir() / 'report-upkeep'
queued = lambda: {json.loads(path.read_text())['session']: json.loads(path.read_text())
                  for path in upkeep_jobs.glob('*.json')}
report = work / '.nocturne/reports/20261016-000000-price.md'
report.write_text('---\nid: 20261016-000000-price\nsession: s1\ntitle: Price\n---\n- price (`lib.py:1`)\n')
os.utime(report, (time.time() - 60, time.time() - 60))
os.utime(work / 'lib.py')  # Changed after the report (the memory checks above take minutes).
assert hook('stop', 'claude', {'session_id': 's1'}) == {}, 'Report upkeep must never block the visible turn'
assert queued()['s1']['reports'][0]['id'] == '20261016-000000-price'
assert queued()['s1']['reports'][0]['changed'] == ['lib.py']
assert hook('stop', 'claude', {'session_id': 's1'}) == {} and len(list(upkeep_jobs.glob('*.json'))) == 1, 'Repeat stops reuse the queued job'
# A report is also due for the session that changed a file it cites, whoever wrote it (Codex writes `session: unknown`).
(work / 'other.py').write_text('x = 1\n')
foreign = work / '.nocturne/reports/20261016-000001-other.md'
foreign.write_text('---\nid: 20261016-000001-other\nsession: unknown\ntitle: Other\n---\n- x (`other.py:1`)\n')
os.utime(foreign, (time.time() - 60, time.time() - 60))
(work / 'other.py').write_text('x = 2\n')
other_patch = '*** Begin Patch\n*** Update File: other.py\n@@\n-x = 1\n+x = 2\n*** End Patch\n'
hook('post-tool', 'codex', {'session_id': 'c1', 'tool_name': 'apply_patch', 'tool_input': {'input': other_patch}})
assert hook('stop', 'codex', {'session_id': 'c2'}) == {}, "A session that changed none of a report's files leaves it alone"
assert hook('stop', 'codex', {'session_id': 'c1'}) == {} and queued()['c1']['reports'][0]['id'] == '20261016-000001-other'
assert hook('stop', 'codex', {'session_id': 'c1'}) == {}, 'An unfinished background job stays queued'
hook('prompt', 'codex', {'session_id': 'c1', 'prompt': 'Continue the change'})
assert hook('stop', 'codex', {'session_id': 'c1'}) == {} and queued()['c1']['reports'][0]['id'] == '20261016-000001-other', \
    'An unfinished update remains queued on a later turn'
# A snapshot must not claim old reports that only appear in its later view of the project. That false ownership
# previously made unrelated reports due in batches after a read-only investigation.
snapshot = {'session_id': 'snapshot', 'tool_use_id': 'old-reports', 'tool_input': {'command': 'true'}}
os.environ['NOCTURNE_CLI_DIR'] = str(n.cli_dir())
hooks_lib = n.hooklib()
hooks_lib.take_snapshot(snapshot, str(work))
old_report = work / '.nocturne/reports/20261016-000003-old.md'
old_report.write_text('---\nid: 20261016-000003-old\nsession: unknown\ntitle: Old\n---\n- x (`other.py:1`)\n')
os.utime(old_report, (time.time() - 3600, time.time() - 3600))
assert str(old_report) not in hooks_lib.shell_edits(snapshot, str(work))[1], 'An old report was attributed to this shell call'
hooks_lib.record_edits('polluted', [str(old_report)])  # A record left by an older Nocturne version.
assert hooks_lib.stale_reports(str(work), 'polluted') == [], 'An old report cannot be owned by a later edit record'
old_report.unlink()
os.environ.pop('NOCTURNE_CLI_DIR') if real_cli is None else os.environ.__setitem__('NOCTURNE_CLI_DIR', real_cli)
# A session that wrote the report itself (by a shell command too) and then changed a cited file gets it updated.
shell_call = {'session_id': 'c3', 'tool_name': 'shell', 'tool_use_id': 'write-report',
              'tool_input': {'command': ['bash', '-lc', 'cat > .nocturne/reports/20261016-000002-init.md']}}
hook('pre-tool', 'codex', shell_call)
init_report = work / '.nocturne/reports/20261016-000002-init.md'
init_report.write_text('---\nid: 20261016-000002-init\nsession: unknown\ntitle: Init\n---\n- y (`fixed.py:1`)\n')
(work / 'fixed.py').write_text('y = 1\n')
hook('post-tool', 'codex', shell_call)
os.utime(work / 'fixed.py', (time.time() + 5, time.time() + 5))  # Changed after the report: still this session's own.
assert hook('stop', 'codex', {'session_id': 'c3'}) == {} and queued()['c3']['reports'][0]['id'] == '20261016-000002-init'
assert hook('stop', 'codex', {'session_id': 'c1'}) == {}, "Another session's report stays its own"
foreign.unlink()
init_report.unlink()
# The detached worker uses an ephemeral CLI, keeps its output off the terminal, and clears a completed job.
worker_project = temp / 'upkeep-worker-project'
(worker_project / '.nocturne/reports').mkdir(parents=True)
worker_source = worker_project / 'source.py'
worker_source.write_text('value = 1\n')
worker_report = worker_project / '.nocturne/reports/20261021-000000-worker.md'
worker_report.write_text('---\nid: 20261021-000000-worker\nsession: worker\ntitle: Worker\n---\n- value (`source.py:1`)\n')
os.utime(worker_report, (time.time() - 60, time.time() - 60))
worker_source.write_text('value = 2\n')
fake_bin = temp / 'fake-bin'
fake_bin.mkdir()
fake_codex = fake_bin / 'codex'
fake_codex.write_text('#!/usr/bin/env python3\nimport pathlib, re, sys, time\n'
                      'args = sys.argv\nroot = pathlib.Path(args[args.index("--cd") + 1])\n'
                      'prompt = sys.stdin.read()\n'
                      'assert "--ephemeral" in args and "--disable" in args and "hooks" in args\n'
                      'assert "Do not change source code" in prompt\n'
                      'if (root / ".fail-upkeep").exists(): sys.exit(2)\n'
                      'for name in re.findall(r"^- ([a-zA-Z0-9_-]+): changed", prompt, re.M):\n'
                      '    path = root / ".nocturne/reports" / (name + ".md")\n'
                      '    path.write_text(path.read_text() + "\\n## Revisions\\n- checked\\n")\n'
                      '    time.sleep(0.01)\n')
fake_codex.chmod(0o755)
old_cli, old_path = os.environ.get('NOCTURNE_CLI_DIR'), os.environ.get('PATH', '')
os.environ['NOCTURNE_CLI_DIR'] = str(n.cli_dir())
os.environ['PATH'] = str(fake_bin) + os.pathsep + old_path
try:
    (worker_project / '.fail-upkeep').write_text('fail once')
    assert hooks_lib.queue_report_upkeep(str(worker_project), 'worker')[0]['id'] == '20261021-000000-worker'
    worker_job = next(path for path in upkeep_jobs.glob('*.json') if json.loads(path.read_text())['session'] == 'worker')
    hooks_lib.report_upkeep_worker()
    assert worker_job.exists() and worker_job.with_suffix('.status').read_text().startswith('failed')
    (worker_project / '.fail-upkeep').unlink()
    hooks_lib.report_upkeep_worker()
    assert not worker_job.exists(), 'Completed background job is removed'
    assert 'checked' in worker_report.read_text()
    assert worker_job.with_suffix('.status').read_text() == 'done'
finally:
    os.environ['PATH'] = old_path
    os.environ.pop('NOCTURNE_CLI_DIR') if old_cli is None else os.environ.__setitem__('NOCTURNE_CLI_DIR', old_cli)
# Memory upkeep: a prompt that corrects the agent or states a rule asks it to save that, inside the prompt's context, which
# neither CLI prints. Report upkeep also stays out of the conversation by using its background queue.
(memory / 'cache.md').write_text('---\nname: cache\ndescription: Valkey cache on staging\ntype: environment\nkeywords: valkey, cache, staging\n---\n'
                                 'Valkey runs on port 6380 on staging.\n')
ask = lambda session, text, provider='codex', **env: hook('prompt', provider, {'session_id': session, 'prompt': text}, NOCTURNE_PROJECT=str(work), **env)
stop = lambda session, provider='codex', **extra: hook('stop', provider, dict({'session_id': session}, **extra), NOCTURNE_PROJECT=str(work))
tool = lambda session: hook('post-tool', 'codex', {'session_id': session, 'tool_name': 'shell', 'tool_input': {'command': ['bash', '-lc', 'ls']}})
context_of = lambda out: out.get('hookSpecificOutput', {}).get('additionalContext', '')
# Any task is asked to save what it settles at its end (features and fixes created no memory when only corrections were
# asked); a short reply gets nothing, and the reply names an entry's path, never its text.
task_note = context_of(ask('m1', 'Speed up the valkey cache lookups'))
assert 'Memory' not in context_of(ask('m0', 'Why is the valkey cache slow?')), 'A question gets no memory note'
assert 'When this task is done' in task_note and '(cache.md)' in task_note and 'The user said' not in task_note, task_note
assert 'otherwise say nothing about memory' in task_note and "Never print an entry's text in the reply, only its path." in task_note, task_note
assert 'Memory:' not in context_of(ask('m0', 'installed?')) and 'Memory:' not in context_of(ask('m0', 'ok thanks')), 'A short reply gets no memory note'
tool('m1')
assert stop('m1') == {}, 'Memory never continues a turn'
out = ask('m1', 'Actually the valkey cache is on port 6390 now. Fix the slow lookups.')
request = next(x for x in context_of(out).split('\n') if x.startswith('The user said:'))
assert '"Actually the valkey cache is on port 6390 now."' in request and '(cache.md)' in request and 'Memory: no change' in request, request
assert len(request) < 900 and 'Memory standard' not in request and 'checked the memory index' in out['systemMessage'], (request, out)
tool('m1')
assert stop('m1') == {} and stop('m1', 'claude') == {}, 'Memory never continues a turn'
assert 'Memory:' not in context_of(ask('m2', 'actually we use valkey 8 now', 'nocturne')), 'Nocturne Agent keeps its own turn loop'
# Two entries on one subject are merged, once per change of either.
(memory / 'cache-notes.md').write_text('---\nname: cache-notes\ndescription: Valkey cache on staging\ntype: environment\nkeywords: valkey, cache, staging\n---\n'
                                       'Valkey runs on port 6380 on staging; restart it after deploys.\n')
assert 'Merge cache-notes.md into cache.md' in context_of(ask('m3', 'Remember to restart the valkey cache after deploys'))
assert 'Merge' not in context_of(ask('m3', 'Remember to restart the valkey cache after deploys, always')), 'An overlap is raised once until one of the entries changes'
# Flow report upkeep queues at turn end without interrupting the visible answer.
os.utime(work / 'lib.py', (time.time() + 5, time.time() + 5))
ask('s1', 'Change the price rounding; we always round half up')
tool('s1')
due = stop('s1', 'claude')
assert due == {} and queued()['s1']['reports'][0]['id'] == '20261016-000000-price', due
(temp / 'memory-upkeep-off.json').write_text(json.dumps({'hooks': {'memory-upkeep': False}}))
assert 'Memory:' not in context_of(ask('m4', 'actually it is valkey 8', NOCTURNE_TOOLS=str(temp / 'memory-upkeep-off.json')))
# The user's own correction and rule sentences are quoted back, so none is overlooked.
request = context_of(ask('m5', 'Fix the cache warmup. Actually we use valkey 8, not redis. From now on run it with make warm.\nThanks!'))
assert '"Actually we use valkey 8, not redis." / "From now on run it with make warm."' in request and 'Thanks' not in request, request
# Every entry is checked against the standard when it is written: a good entry passes, a bad one gets each problem named.
hooks = n.hooklib()
good = memory / 'local-postgres.md'
good.write_text('---\nname: local-postgres\ndescription: Local PostgreSQL runs natively on port 5544, never in Docker\ntype: environment\n'
                'keywords: postgres, database, db, port, docker\n---\n\nLocally, PostgreSQL runs natively on port `5544`, not in Docker.\n'
                'Its password is in `backend/.env` (`DB_PASSWORD`).\nCheck: `systemctl status postgresql`\n')
assert hooks.lint_memory_entry(good) == [], hooks.lint_memory_entry(good)
bad = memory / 'Notes.md'
bad.write_text('---\nname: notes\ndescription: DB stuff\ntype: misc\n---\nToday I found the db is probably on 5544, password: hunter2xyz\nUpdate: TODO\n')
problems = ' | '.join(hooks.lint_memory_entry(bad))
for expected in ('lowercase words', '`name` must equal', '`description`', '`type` must be', '`keywords`', 'secret', 'relative time ("Today")',
                 'hedges ("probably")', 'task progress', 'appends an "Update" line'):
    assert expected in problems, (expected, problems)
assert hooks.lint_memory_entry(memory / 'cache.md') == [] and 'no frontmatter' in hooks.lint_memory_entry(work / 'lib.py')[0]
bad.unlink()
good.unlink()
# A bad entry written during a task is reported right after the tool that wrote it (Claude Edit/Write), once per version.
ask('m6', 'Remember that local postgres is on 5544', 'claude')
entry = memory / 'pg.md'
entry.write_text('---\nname: pg\ndescription: Postgres\ntype: environment\nkeywords: postgres\n---\nPostgres is probably on 5544.\n')
write = {'session_id': 'm6', 'tool_name': 'Write', 'tool_input': {'file_path': str(entry), 'content': entry.read_text()}}
note = hook('post-tool', 'claude', write)['hookSpecificOutput']['additionalContext']
assert '.nocturne/memory/pg.md breaks the memory standard' in note and 'hedges ("probably")' in note and 'Fix this entry now' in note, note
assert 'breaks the memory standard' not in json.dumps(hook('post-tool', 'claude', write)), 'Each version of an entry is reported once'
assert stop('m6', 'claude') == {}
# Entries written by a shell command (Codex) are checked too, and a fixed entry is not reported again.
ask('m7', 'Note that postgres is on 5544')
entry.write_text(entry.read_text().replace('probably ', ''))
note = tool('m7')['hookSpecificOutput']['additionalContext']
assert 'pg.md breaks the memory standard' in note and 'hedges' not in note and '`keywords`' in note, note
entry.write_text('---\nname: pg\ndescription: Local PostgreSQL listens on port 5544\ntype: environment\nkeywords: postgres, database, port\n---\n'
                 'PostgreSQL listens on port `5544` locally.\n')
assert 'memory standard' not in json.dumps(tool('m7')), 'A fixed entry raises nothing'
# A compact drops hook context (Codex keeps none of it): the entries this session's prompts loaded come back at SessionStart.
for provider in ('claude', 'codex'):
    session = {'session_id': f'mc-{provider}'}
    hook('prompt', provider, dict(session, prompt='which port does postgres listen on?'), NOCTURNE_PROJECT=str(work))
    back = hook('session-start', provider, dict(session, source='compact'), NOCTURNE_PROJECT=str(work))
    assert 'listens on port `5544`' in back['hookSpecificOutput']['additionalContext'], back
    assert '1 memory entry loaded again after the compact (pg.md)' in back['systemMessage'], back
    assert hook('session-start', provider, dict(session, source='resume'), NOCTURNE_PROJECT=str(work)) == {}, 'Only a compact reloads memory'
assert hook('session-start', 'codex', {'session_id': 'never-asked', 'source': 'compact'}, NOCTURNE_PROJECT=str(work)) == {}
for path in memory.iterdir():
    path.unlink()
assert hook('session-start', 'codex', {'session_id': 'mc-codex', 'source': 'compact'}, NOCTURNE_PROJECT=str(work)) == {}, 'A deleted entry stays gone'
out = hook('session-start', 'claude', {'session_id': 's1', 'source': 'compact'})['hookSpecificOutput']['additionalContext']
assert 'just compacted' in out and '20261016-000000-price.md' in out and 'nocturne-debugging' not in out and 'Project memory' not in out, out
assert hook('session-start', 'claude', {'session_id': 'other', 'source': 'compact'}) == {}, "Only the session's own reports come back"
n.save_agent_tools({})
day = temp / 'codex/sessions/2026/10/16'
day.mkdir(parents=True)

def rollout(session_id, cwd, started):
    stamp = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(started))
    (day / f'rollout-{session_id}.jsonl').write_text(json.dumps({'type': 'session_meta', 'payload': {'id': session_id, 'cwd': cwd, 'timestamp': stamp}}) + '\n')

app = n.App()
app.register(None)
app.activate()
w = app.get_windows()[0]
errors = []

def text_of(t):
    return t.get_text_range_format(n.Vte.Format.TEXT, 0, 0, 200, 200)[0] if hasattr(t, 'get_text_range_format') else t.get_text(None, None)[0]

def font_audit(windows):
    """Every text widget's rendered font, in every open window: (family problems, too-small text, how many were checked)."""
    ui, mono, base = n.UI_FONT.get_family(), n.MONO_FONT.get_family(), n.font_points(n.UI_FONT)
    allowed, wrong, small, seen = {ui, mono}, [], [], [0]
    glyphs = {'step-done', 'step-now', 'step-todo'}  # Design sizes under 9px: progress dots, not text.

    def where(widget):
        names = []
        while widget is not None and len(names) < 4:
            names.append(type(widget).__name__ + ''.join('.' + c for c in widget.get_style_context().list_classes()))
            widget = widget.get_parent()
        return ' < '.join(names)

    def walk(widget):
        if isinstance(widget, (n.Gtk.Label, n.Gtk.Entry, n.Gtk.TextView, n.Gtk.TreeView)):
            text = widget.get_text() if isinstance(widget, (n.Gtk.Label, n.Gtk.Entry)) else 'x'
            context = widget.get_style_context()
            font = context.get_property('font', context.get_state())
            family = (font.get_family() or '').split(',')[0].strip().strip('"')
            points = font.get_size() / n.Pango.SCALE * (0.75 if font.get_size_is_absolute() else 1)
            if text.strip():
                seen[0] += 1
                if family not in allowed:
                    wrong.append((family, where(widget)))
                if points < base * n.SMALLEST_TEXT - 0.3 and not glyphs & set(context.list_classes()):
                    small.append((round(points, 2), text[:30], where(widget)))
            if isinstance(widget, n.Gtk.Label) and widget.get_use_markup():
                wrong.extend((f, 'markup in ' + where(widget)) for f in re.findall(r'font_family="([^"]+)"', widget.get_label())
                             if f not in allowed)
            if isinstance(widget, n.Gtk.TextView):
                widget.get_buffer().get_tag_table().foreach(
                    lambda tag: tag.props.family_set and tag.props.family not in allowed and
                    wrong.append((tag.props.family, f'text tag {tag.props.name} in ' + where(widget))))
        if isinstance(widget, n.Gtk.Container):
            widget.forall(walk)
    for window in windows:
        walk(window)
    return wrong, small, seen[0]


def iter_widgets(widget):
    yield widget
    if isinstance(widget, n.Gtk.Container):
        for child in widget.get_children():
            yield from iter_widgets(child)


def iter_labels(widget):
    if isinstance(widget, n.Gtk.Label):
        yield widget
    if isinstance(widget, n.Gtk.Container):
        for child in widget.get_children():
            yield from iter_labels(child)


def verify():
    try:
        # Home is the sole default workspace, rooted in ~, with no separate Terminal view.
        assert not hasattr(w, 'terminal_view') and hasattr(w, 'view_switch')
        # Overlay scrollbars' fade timer crashed Nocturne after a list was freed (maybe_hide_indicator); they stay off.
        assert not n.Gtk.Settings.get_default().get_property('gtk-overlay-scrolling')
        assert w.explorer_button.get_visible() and w.home_button.get_visible()
        assert w.current_workspace() is w.scratch and w.stack.get_visible_child_name() == 'scratch', 'Home not shown without projects'
        assert w.scratch.project['path'] == str(Path.home()), 'Home should use the home directory'
        assert [t.kind for t in w.scratch.terminals()] == list(n.SCRATCH_SESSIONS), 'Home shell not started'
        w.scratch_claude = w.scratch.new_session('claude')
        assert len(w.scratch.terminals()) == 2, f'Home sessions: {[t.kind for t in w.scratch.terminals()]}'
        a = w.open_project(str(alpha))
        assert a.terminals() == [] and a.view_name() == 'empty', 'Project should open without sessions'
        a.new_session('claude')
        b = w.open_project(str(beta))
        b.new_session('codex')
        assert w.current_workspace() is b and len(w.project_list.get_children()) == 3
        w.home_button.clicked()
        assert w.current_workspace() is w.scratch, 'Home button did not select the home workspace'
        # The rail holds Home, the groups and the screens; the title sits in the channel header above the tabs.
        header_tools = [w.capture_button, *w.header_screens.values()]
        rail_tools = [w.home_button, *w.group_buttons.values(), w.screen_buttons['agent-rules'], w.screen_buttons['gateway']]
        assert all(t.is_ancestor(w.rail) for t in rail_tools) and not any(t.is_ancestor(w.header) for t in rail_tools)
        assert all(t.is_ancestor(w.header) and not t.is_ancestor(w.rail) for t in header_tools), 'Screenshot, Phone, Skills and Git Flow are in the top bar only'
        assert set(w.screen_buttons) == {'changes', 'agent-tools', 'phone', 'agent-rules', 'gateway'}
        # Rail buttons are icons only (the user removed the text under them); the tooltip names each one.
        assert all(l.get_style_context().has_class('tool-count') for t in rail_tools for l in iter_labels(t)), 'a rail button shows text'
        assert all(w.group_buttons[g].get_tooltip_text() is None for g in w.group_buttons) and w.home_button.get_tooltip_text() is None, 'tooltips only live in the sidebar'
        assert w.header_name.get_text() == 'Home' and w.header_name.is_ancestor(w.channel_header)
        # The selected workspace lists its open sessions in the sidebar; clicking one shows it and highlights it.
        while n.Gtk.events_pending():
            n.Gtk.main_iteration()
        home_pages = [t.page for t in w.scratch.terminals()]
        assert list(w.scratch.row.session_buttons) == home_pages and w.scratch.row.sessions.get_visible()
        assert not b.row.session_buttons and not b.row.sessions.get_visible(), 'Only the selected workspace lists its sessions'
        w.scratch.row.session_buttons[home_pages[0]].clicked()
        while n.Gtk.events_pending():
            n.Gtk.main_iteration()
        assert w.scratch.terminal() is home_pages[0].term
        assert [i.get_style_context().has_class('current') for i in w.scratch.row.session_buttons.values()] == [True, False]
        # The filter finds a project by name; folding Projects keeps only the selected one.
        w.project_filter.set_text('beta')
        assert b.row.get_child_visible() and not a.row.get_child_visible() and w.scratch.row.get_child_visible()
        w.project_filter.set_text('')
        w.toggle_projects()
        assert not a.row.get_child_visible() and not b.row.get_child_visible()
        w.project_list.select_row(b.row)
        assert b.row.get_child_visible() and not a.row.get_child_visible(), 'A folded section keeps the selected project'
        w.toggle_projects()
        assert a.row.get_child_visible()
        w.project_list.select_row(b.row)
        home_key = n.Gdk.Event.new(n.Gdk.EventType.KEY_PRESS)
        home_key.key.keyval = n.Gdk.KEY_A
        home_key.key.state = n.Gdk.ModifierType.CONTROL_MASK | n.Gdk.ModifierType.SHIFT_MASK
        assert w.on_key(w, home_key.key) and w.current_workspace() is w.scratch, 'Ctrl+Shift+A did not select Home'
        w.project_list.select_row(b.row)
        assert w.open_project(str(alpha)) is a and len(w.project_list.get_children()) == 3, 'Duplicate import'
        w.shell_a = a.new_session('shell')
        w.shell_b = b.new_session('shell')
        assert len(a.terminals()) == 2 and len(b.terminals()) == 2 and len(w.scratch.terminals()) == 2, 'Sessions leaked between projects'
        remove_session_check(w, b)
        deleted_folder_check(w)
        assert [p['path'] for p in w.load_state()['projects']] == [str(alpha), str(beta)]
    except Exception as e:
        errors.append(repr(e) + "\n" + __import__("traceback").format_exc(limit=-2))
    n.GLib.timeout_add(1500, run_commands)
    return False

def remove_session_check(w, project):
    """Right-click a session in the sidebar, Remove from list: that session closes and its project stays."""
    w.project_list.select_row(project.row)
    extra = project.new_session('shell')
    while n.Gtk.events_pending():
        n.Gtk.main_iteration()
    item = project.row.session_buttons[extra.page]
    event = n.Gdk.Event.new(n.Gdk.EventType.BUTTON_PRESS)
    event.button.window = item.get_event_window()
    event.button.button = n.Gdk.BUTTON_SECONDARY
    event.set_device(n.Gdk.Display.get_default().get_default_seat().get_pointer())
    n.Gtk.main_do_event(event)
    menu = n.Gtk.Menu.get_for_attach_widget(w.project_list)[-1]
    entry = next(i for i in menu.get_children() if i.get_label() == 'Remove from list')
    confirm, w.confirm = w.confirm, lambda *a, **k: True
    try:
        entry.activate()
    finally:
        w.confirm = confirm
        menu.popdown()
        menu.destroy()
    assert w.workspaces.get(project.project['path']) is project and project.row in w.project_list.get_children(), 'the project was removed'
    assert extra not in project.terminals() and len(project.terminals()) == 2, 'the clicked session was not removed'
    assert len(project.session_records()) == 2


def deleted_folder_check(w):
    """A project whose folder is deleted leaves the sidebar, keeps its saved sessions, and returns with the folder."""
    folder = n.STORE.parent / 'deleted-later'
    folder.mkdir()
    before = w.current_workspace()
    project = w.open_project(str(folder))
    session = project.new_session('shell')
    while not getattr(session, 'pid', None):
        n.Gtk.main_iteration()
    folder.rmdir()
    w.check_project_folders()
    assert not project.row.gone and project.row.get_child_visible(), 'a running session keeps its project listed'
    project.saved, project.started = project.session_records(), False  # As after a restart: saved, nothing running.
    project.remove_session(session)
    w.check_project_folders()
    assert project.row.gone and not project.row.get_child_visible(), 'a deleted folder is still listed'
    assert w.current_workspace() is w.scratch, 'the hidden project stayed selected'
    saved = {p['path']: p['sessions'] for p in w.load_state()['projects']}
    assert [s['kind'] for s in saved[str(folder)]] == ['shell'], 'its saved sessions were lost'
    folder.mkdir()
    w.check_project_folders()
    assert not project.row.gone and project.row.get_child_visible(), 'a folder that is back is not listed'
    w.confirm, confirm = (lambda *a, **k: True), w.confirm
    try:
        w.remove_project(project)
    finally:
        w.confirm = confirm
    folder.rmdir()
    w.project_list.select_row(before.row)


def run_commands():
    try:
        shells = (w.shell_a, w.shell_b, w.scratch.terminals()[0])
        if not all(shell.ready for shell in shells) and run_commands.attempts < 10:
            run_commands.attempts += 1
            return True  # VTE spawns asynchronously; wait before sending input to its PTY.
        w.shell_a.feed_child(b'printf "\\nCWD=%s\\n" "$PWD"\n')
        w.shell_b.feed_child(b'printf "\\nCWD=%s\\n" "$PWD"\n')
        w.scratch.terminals()[0].feed_child(b'printf "\\nCWD=%s\\n" "$PWD"\n')
    except Exception as e:
        errors.append(repr(e) + "\n" + __import__("traceback").format_exc(limit=-2))
    finish.output_deadline = time.monotonic() + 10
    n.GLib.timeout_add(100, finish)
    return False

run_commands.attempts = 0

def grab_checks():
    """A menu button destroyed while its popover is open left the popover's grab on an unrealized widget: GTK then failed
    WIDGET_REALIZED_FOR_EVENT on every event and Nocturne ignored all input. g_clear() prevents it, the GTK message repairs it."""
    Gtk, GLib = n.Gtk, n.GLib
    ctx = GLib.MainContext.default()

    def pump(until, seconds=3.0):
        end = time.time() + seconds
        while not until() and time.time() < end:
            ctx.iteration(False)
            time.sleep(0.005)
        return until()

    def opened_menu(box):
        button, popover = Gtk.MenuButton(label='+'), Gtk.Popover()
        popover.add(Gtk.Label(label='menu'))
        button.set_popover(popover)
        box.add(button)
        box.show_all()
        pump(lambda: button.get_mapped())
        button.set_active(True)
        assert pump(lambda: Gtk.grab_get_current() is popover), 'test popover did not take the grab'
        return button, popover

    window = Gtk.Window(default_width=200, default_height=120)
    box = Gtk.Box()
    window.add(box)
    window.show_all()
    try:
        opened_menu(box)
        n.g_clear(box)
        assert Gtk.grab_get_current() is None, 'g_clear left an open popover grabbing input'
        button, popover = opened_menu(box)
        button.destroy()  # Not through g_clear: the grab goes stale.
        assert Gtk.grab_get_current() is popover and not popover.get_realized(), 'expected the GTK stale grab'
        n.gtk_message('Gtk', GLib.LogLevelFlags.LEVEL_CRITICAL, "_gtk_widget_captured_event: assertion 'WIDGET_REALIZED_FOR_EVENT (widget, event)' failed")
        assert pump(lambda: Gtk.grab_get_current() is None), 'stale grab not released after the GTK critical'
        assert n.release_stale_grabs() == [] and not n.GRAB_REPAIR['pending']
        # One stuck event path repeats a critical per event; the log takes it once per 5s with a count.
        n.GTK_REPEATS.clear()
        for _ in range(50):
            n.gtk_message('Gtk', GLib.LogLevelFlags.LEVEL_WARNING, 'grab check repeat')
        assert n.GTK_REPEATS['Gtk: grab check repeat'][1] == 49, n.GTK_REPEATS
    finally:
        window.destroy()


def style_checks(w, workspace):
    """Sidebar counts are circles whatever their digits, and a group with nothing open has no empty tab strip."""
    badge = workspace.row.badge
    before = badge.get_text(), badge.get_visible()
    for text in ('1', '53', '128'):
        badge.set_text(text)
        badge.set_visible(True)
        width, height = badge.get_preferred_width()[1], badge.get_preferred_height()[1]
        assert width == height, ('a count badge is a circle', text, width, height)
    badge.set_text(before[0])
    badge.set_visible(before[1])
    group = workspace.strip_group
    for name in ('notes', 'api', 'agents'):
        if not [p for p in workspace.pages() if workspace.page_group(p) == name]:
            workspace.show_group(name)
            workspace.refresh_strip()
            assert not workspace.sub_row.get_visible(), ('no empty tab strip', name)
    workspace.show_group(group)
    workspace.refresh_strip()


def screenshot_checks(w):
    """The screenshot tool, end to end, without ever grabbing the real screen: a fake desktop, a fake portal bus,
    a fake clipboard, and capture windows that are never shown."""
    Gdk, GLib, GdkPixbuf, Gtk = n.Gdk, n.GLib, n.GdkPixbuf, n.Gtk
    ctx = GLib.MainContext.default()

    def pump(until, seconds=3.0):
        end = time.time() + seconds
        while not until() and time.time() < end:
            ctx.iteration(False)
            time.sleep(0.005)
        return until()

    def rect(x, y, width, height):
        r = Gdk.Rectangle()
        r.x, r.y, r.width, r.height = x, y, width, height
        return r

    def desktop(width, height, left=0x336699ff, right=0x996633ff):
        """A fake desktop image: its left half one color, its right half another."""
        shot = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, width, height)
        shot.fill(left)
        shot.new_subpixbuf(width // 2, 0, width - width // 2, height).fill(right)
        return shot

    def px(picture, x, y):
        data, offset = picture.get_pixels(), y * picture.get_rowstride() + x * picture.get_n_channels()
        return tuple(data[offset:offset + 3])

    def near(a, b, slack=4):
        return all(abs(i - j) <= slack for i, j in zip(a, b))

    A, B = (0x33, 0x66, 0x99), (0x99, 0x66, 0x33)
    two = [rect(0, 0, 200, 150), rect(200, 0, 200, 150)]  # Two monitors side by side, at scale 2.
    shot = desktop(800, 300)

    def capture(monitors=two, picture=shot):
        return n.ScreenCapture(w, picture, monitors, show=False)

    def drag(cap, x0, y0, x1, y1):
        cap.press(x0, y0)
        cap.motion(x1, y1)
        cap.release()

    alive = []  # A struct view (.key, .button) points into its Gdk.Event, which must outlive it.

    def key(keyval, state=0):
        alive.append(Gdk.Event.new(Gdk.EventType.KEY_PRESS))
        event = alive[-1].key
        event.keyval, event.state = keyval, state
        return event

    def click(button, x, y):
        alive.append(Gdk.Event.new(Gdk.EventType.BUTTON_PRESS))
        event = alive[-1].button
        event.button, event.x, event.y = button, x, y
        return event

    CTRL = Gdk.ModifierType.CONTROL_MASK
    messages, notes = [], []
    w.message = messages.append
    real_notify = w.notify
    w.notify = lambda text, seconds=6: notes.append(text)

    class FakeClipboard:
        def __init__(self):
            self.image, self.stored, self.text = None, False, 'pasted\nacross  lines'
        def set_image(self, image):
            self.image = image
        def store(self):
            self.stored = True
        def request_text(self, callback):
            callback(self, self.text)
    clipboard = FakeClipboard()
    real_clipboard_get = Gtk.Clipboard.get
    Gtk.Clipboard.get = lambda selection: clipboard
    real_dir, real_timeout, real_grab, real_root = n.screenshot_dir, n.CAPTURE_TIMEOUT, n.grab_screen, n.grab_root_window
    shots_dir = temp / 'Screenshots'
    n.screenshot_dir = lambda: shots_dir
    try:
        # --- The header: the camera replaced GitKraken and stays visible across workspaces.
        assert 'gitkraken' not in w.screen_buttons and not (n.ASSETS / 'icons' / 'gitkraken.svg').exists()
        assert w.capture_button.get_visible() and w.capture_button.get_tooltip_text() is None
        for name in ['camera'] + [f'capture-{t}' for t, _ in n.CAPTURE_TOOLS] + ['capture-undo', 'capture-copy', 'capture-save', 'capture-close']:
            assert (n.ASSETS / 'icons' / f'{name}.svg').is_file(), name
        selected = w.current_workspace()
        w.home_button.clicked()
        assert w.capture_button.get_visible(), 'The camera stays visible in Home'
        w.project_list.select_row(selected.row)

        # --- fit_monitors: which monitors the grabbed image covers.
        assert [(m.x, m.width) for m in n.fit_monitors(800, 300, two)] == [(0, 200), (200, 200)], 'HiDPI image of the whole layout'
        stacked = [rect(0, 0, 1920, 1080), rect(0, 1080, 1920, 1080)]
        assert len(n.fit_monitors(1920, 2160, stacked)) == 2
        only = n.fit_monitors(1920, 1080, stacked)
        assert len(only) == 1 and only[0].y == 0, 'An image of one monitor maps to the primary (listed first)'
        mixed = [rect(0, 0, 1920, 1080), rect(1920, 0, 1080, 1920)]
        assert [m.x for m in n.fit_monitors(1080, 1920, mixed)] == [1920], 'Only the portrait monitor fits a portrait image'
        assert len(n.fit_monitors(1000, 1000, stacked)) == 2, 'Nothing fits: the whole layout, so the capture still opens'
        lone = n.fit_monitors(640, 480, [])
        assert len(lone) == 1 and (lone[0].width, lone[0].height) == (640, 480), 'No monitors reported'
        assert n.monitor_index(rect(-99999, -99999, 1, 1)) is None
        real = n.monitor_geometries()
        assert real and n.monitor_index(real[0]) is not None

        # --- portal_screenshot: every answer the portal can give.
        portal_dir = temp / 'portal'
        portal_dir.mkdir()
        started = time.time()
        assert n.portal_screenshot(1, {}, started) == (None, 'cancelled')
        assert n.portal_screenshot(2, {}, started) == (None, n.CAPTURE_REFUSED), 'Code 2: refused, maybe not allowed yet'
        assert n.portal_screenshot(0, {}, started)[1] == 'The desktop did not return a screenshot.'
        assert n.portal_screenshot(0, {'uri': 42}, started)[0] is None, 'A non-string uri'
        assert 'cannot open' in n.portal_screenshot(0, {'uri': 'https://example.com/a.png'}, started)[1]
        assert n.portal_screenshot(0, {'uri': (portal_dir / 'missing.png').as_uri()}, started)[0] is None
        fresh = portal_dir / 'Screenshot.png'
        shot.savev(str(fresh), 'png', [], [])
        picture, reason = n.portal_screenshot(0, {'uri': fresh.as_uri()}, started)
        assert reason is None and picture.get_width() == 800 and not fresh.exists(), 'Loaded, then the portal file is removed'
        old = portal_dir / 'mine.png'
        shot.savev(str(old), 'png', [], [])
        os.utime(old, (1, 1))
        picture, reason = n.portal_screenshot(0, {'uri': old.as_uri()}, started)
        assert picture and old.exists(), 'A file older than the request is never deleted'
        broken = portal_dir / 'broken.png'
        broken.write_bytes(b'not a png')
        picture, reason = n.portal_screenshot(0, {'uri': broken.as_uri()}, started)
        assert picture is None and reason and not broken.exists(), 'An unreadable portal file is still cleaned up'

        # --- grab_screen against a fake session bus.
        class FakeBus:
            def __init__(self, fail=False, explode=False):
                self.subs, self.next, self.calls, self.fail, self.explode = {}, 1, [], fail, explode
            def get_unique_name(self):
                return ':1.42'
            def signal_subscribe(self, sender, interface, member, path, arg0, flags, callback):
                assert (sender, interface, member) == ('org.freedesktop.portal.Desktop', 'org.freedesktop.portal.Request', 'Response')
                self.next += 1
                self.subs[self.next] = (path, callback)
                return self.next
            def signal_unsubscribe(self, sid):
                del self.subs[sid]
            def call(self, name, path, interface, method, params, reply_type, flags, timeout, cancellable, callback):
                if self.explode:
                    raise RuntimeError('bus broke')
                self.calls.append((interface, method, params.unpack()))
                self.reply = callback
            def call_finish(self, handle):
                if self.fail:
                    raise GLib.Error('org.freedesktop.DBus.Error.ServiceUnknown')
                return GLib.Variant('(o)', (handle,))
            def request(self):
                return f'/org/freedesktop/portal/desktop/request/1_42/{self.calls[0][2][1]["handle_token"]}'
            def emit(self, path, code, results):
                for sub_path, callback in list(self.subs.values()):
                    if sub_path == path:
                        callback(self, ':1.5', path, 'org.freedesktop.portal.Request', 'Response', GLib.Variant('(ua{sv})', (code, results)))
            def emit_raw(self, path, value):
                for sub_path, callback in list(self.subs.values()):
                    if sub_path == path:
                        callback(self, ':1.5', path, 'org.freedesktop.portal.Request', 'Response', value)

        def grab(bus):
            answers = []
            n.grab_screen(lambda picture, reason: answers.append((picture, reason)), bus=bus)
            return answers

        def portal_file(name):
            path = portal_dir / name
            shot.savev(str(path), 'png', [], [])
            return GLib.Variant('s', path.as_uri()), path

        bus = FakeBus()
        answers = grab(bus)
        interface, method, (parent, options) = bus.calls[0]
        assert (interface, method, parent) == ('org.freedesktop.portal.Screenshot', 'Screenshot', '')
        assert options['interactive'] is False and options['handle_token'].startswith('nocturne')
        assert [p for p, _ in bus.subs.values()] == [bus.request()], 'Listening before the call, on the predicted path'
        bus.reply(bus, bus.request())
        uri, path = portal_file('a.png')
        bus.emit(bus.request(), 0, {'uri': uri})
        assert len(answers) == 1 and answers[0][0].get_width() == 800 and not bus.subs and not path.exists()

        bus = FakeBus()  # An older portal ignores handle_token and answers on its own path.
        answers = grab(bus)
        bus.reply(bus, '/org/freedesktop/portal/desktop/request/other/7')
        assert [p for p, _ in bus.subs.values()] == ['/org/freedesktop/portal/desktop/request/other/7']
        uri, _ = portal_file('b.png')
        bus.emit('/org/freedesktop/portal/desktop/request/other/7', 0, {'uri': uri})
        assert len(answers) == 1 and answers[0][0] is not None and not bus.subs

        bus = FakeBus()
        answers = grab(bus)
        bus.emit(bus.request(), 1, {})
        assert answers == [(None, 'cancelled')] and not bus.subs

        bus = FakeBus()
        answers = grab(bus)
        bus.emit_raw(bus.request(), GLib.Variant('(s)', ('nonsense',)))
        assert len(answers) == 1 and answers[0][0] is None and 'unexpected' in answers[0][1], 'A malformed answer still answers'

        for root, expect in ((lambda: shot, shot), (lambda: None, None), (lambda: 1 / 0, None)):
            n.grab_root_window = root
            bus = FakeBus(fail=True)
            answers = grab(bus)
            bus.reply(bus, bus.request())
            assert len(answers) == 1 and answers[0][0] is expect and not bus.subs, 'No portal: the X11 fallback answers once'
            assert expect or 'portal' in answers[0][1]
            answers = grab(FakeBus(explode=True))
            assert len(answers) == 1 and answers[0][0] is expect, 'A bus that throws falls back too'
        n.grab_root_window = lambda: None
        real_bus = n.Gio.bus_get_sync
        try:
            def no_bus(kind):
                raise GLib.Error('no session bus')
            n.Gio.bus_get_sync = no_bus
            answers = []
            n.grab_screen(lambda picture, reason: answers.append((picture, reason)))
            assert answers == [(None, 'no session bus')]
        finally:
            n.Gio.bus_get_sync = real_bus
        n.grab_root_window = real_root

        n.CAPTURE_TIMEOUT = 0.05
        bus = FakeBus()
        answers = grab(bus)
        bus.reply(bus, bus.request())
        assert pump(lambda: answers) and answers[0][0] is None and 'did not answer' in answers[0][1], 'A silent portal times out'
        uri, late = portal_file('late.png')
        bus.emit(bus.request(), 0, {'uri': uri})
        assert len(answers) == 1 and not late.exists(), 'A late answer only removes its file'
        bus = FakeBus()
        answers = grab(bus)
        bus.reply(bus, bus.request())
        uri, _ = portal_file('quick.png')
        bus.emit(bus.request(), 0, {'uri': uri})
        pump(lambda: False, 0.2)
        assert len(answers) == 1 and answers[0][0] is not None, 'An answer cancels the timeout'
        n.CAPTURE_TIMEOUT = real_timeout

        # --- The window: grab with Nocturne exactly where it is, capture, end, whatever the grab says.
        real_capture = n.ScreenCapture
        grabs = []
        n.grab_screen = lambda done: grabs.append(done)
        n.ScreenCapture = lambda window, picture: real_capture(window, picture, two, show=False)
        # Nocturne is part of the screenshot: it is never minimized, hidden or remapped (on Wayland a remapped window
        # can land on another monitor), only presented to give the focus back.
        calls, moved = [], []
        w.present = lambda: calls.append('present')
        for name in ('iconify', 'deiconify', 'hide', 'show', 'unmap', 'move'):
            setattr(w, name, lambda *args, name=name: moved.append(name))
        focus = [0]  # Focus checks still to fail: the focus arrives a little later.
        w.is_active = lambda: not focus[0] or focus.__setitem__(0, focus[0] - 1)
        log_file = temp / 'nocturne.log'
        n.LOG_PATH = log_file  # A temporary log, never the user's.
        try:
            w.capture_screen()
            assert w.capture is True and not calls, 'Grabbing, Nocturne left as it is'
            w.capture_screen()
            assert pump(lambda: grabs) and len(grabs) == 1, 'One grab at a time'
            grabs.pop()(None, 'cancelled')
            assert w.capture is None and not messages and not calls, 'Cancelled: nothing to say, nothing to move'
            w.capture_ready(shot, None)
            assert w.capture is None, 'A stray answer is ignored'
            w.capture_screen()
            pump(lambda: grabs)
            grabs.pop()(None, 'boom')
            assert w.capture is None and 'boom' in messages.pop()
            w.capture_screen()
            pump(lambda: grabs)
            grabs.pop()(shot, None)
            cap = w.capture
            assert isinstance(cap, real_capture) and not calls
            screens = list(cap.screens)
            for screen in screens:
                screen.destroy = lambda real=screen.destroy: (calls.append('drop overlay'), real())
            cap.close()
            assert w.capture is None and not notes, 'Closing without saving says nothing'
            assert calls == ['drop overlay', 'drop overlay', 'present'], 'The overlay closes and Nocturne gets the focus back'
            # The first screenshot: GNOME may refuse when Nocturne isn't focused (it asks only the focused app),
            # so Nocturne asks once more when it has the focus, and that grab is the screenshot.
            calls.clear()
            w.capture_screen()
            pump(lambda: grabs)
            focus[0] = 3
            grabs.pop()(None, n.CAPTURE_REFUSED)
            assert calls == ['present'] and w.capture is True and not messages, 'Focused to ask, still capturing'
            assert not grabs and pump(lambda: grabs) and focus[0] == 0, 'Asked only once Nocturne had the focus'
            grabs.pop()(shot, None)
            assert isinstance(w.capture, real_capture), 'Allowed: that screenshot opens the capture'
            w.capture.close()
            logged = log_file.read_text()
            for line in ('[screenshot] start · ', 'refused: asking again', 'overlay open on 2 monitor(s), scale 2',
                         'closed without copying or saving'):
                assert line in logged, line
            w.capture_screen()
            pump(lambda: grabs)
            grabs.pop()(None, n.CAPTURE_REFUSED)
            assert pump(lambda: grabs)
            grabs.pop()(None, n.CAPTURE_REFUSED)
            assert w.capture is None and 'SetPermission screenshot true screenshot io.nocturne.Terminal' in messages.pop(), 'Denied: how to allow it'
            assert 'refused even with Nocturne focused' in log_file.read_text()
            w.capture_screen()
            pump(lambda: grabs)
            grabs.pop()(None, n.CAPTURE_REFUSED)
            assert pump(lambda: grabs)
            grabs.pop()(None, 'cancelled')
            assert w.capture is None and not messages, 'Cancelled at the permission step: quietly'
            assert log_file.read_text().rstrip().endswith('[screenshot] cancelled')

            def broken_grab(done):
                raise RuntimeError('grab exploded')
            n.grab_screen = broken_grab
            w.capture_screen()
            assert pump(lambda: w.capture is None) and 'grab exploded' in messages.pop()
            n.grab_screen = lambda done: done(shot, None)
            def broken_capture(window, picture):
                raise RuntimeError('overlay exploded')
            n.ScreenCapture = broken_capture
            w.capture_screen()
            assert pump(lambda: w.capture is None) and 'overlay exploded' in messages.pop()
            assert not moved, f'Nocturne was moved or hidden: {moved}'
            starts = []
            real_start = w.capture_screen
            w.capture_screen = lambda: starts.append(1)
            for workspace in (w.scratch, selected):
                w.project_list.select_row(workspace.row)
                w.on_key(w, key(Gdk.KEY_S, CTRL | Gdk.ModifierType.SHIFT_MASK))
            assert starts == [1, 1], 'Ctrl+Shift+S in Home and a project'
            w.project_list.select_row(selected.row)
            w.capture_screen = real_start
            del w.capture_screen
        finally:
            n.ScreenCapture, n.grab_screen = real_capture, real_grab
            del w.present, w.is_active, w.iconify, w.deiconify, w.hide, w.show, w.unmap, w.move
            n.LOG_PATH = None

        # --- Selecting.
        cap = capture()
        assert cap.scale == 2 and cap.bounds == (0, 0, 400, 150) and cap.sel is None and cap.host is None
        assert all(s.hint.get_visible() and not s.tools.get_visible() for s in cap.screens)
        drag(cap, 150, 50, 250, 100)
        assert cap.sel == (150, 50, 100, 50) and cap.host is cap.screens[1]
        assert cap.screens[1].tools.get_visible() and cap.screens[1].actions.get_visible() and not cap.screens[0].tools.get_visible()
        assert cap.screens[0].size_label.get_text() == '200 × 100' and cap.screens[0].size_label.get_visible()
        assert not any(s.hint.get_visible() for s in cap.screens)
        drag(cap, 250, 100, 150, 50)
        assert cap.sel == (150, 50, 100, 50), 'Dragging up-left selects the same area'
        drag(cap, 380, 140, 900, 900)
        assert cap.sel == (380, 140, 20, 10), 'A selection stops at the desktop edge'
        drag(cap, 150, 50, 250, 100)
        cap.press(20, 20); cap.release()
        assert cap.sel == (150, 50, 100, 50), 'A stray click keeps the selection'
        drag(cap, 20, 20, 21, 21)
        assert cap.sel == (150, 50, 100, 50), 'So does a tiny drag'
        empty = capture()
        empty.press(30, 30); empty.release()
        assert empty.sel is None, 'A click with nothing selected selects nothing'
        for (x, y), part in {(150, 50): 'nw', (200, 50): 'n', (250, 50): 'ne', (250, 75): 'e', (250, 100): 'se',
                             (200, 100): 's', (150, 100): 'sw', (150, 75): 'w', (200, 75): 'inside', (10, 10): None,
                             (144, 44): 'nw', (142, 75): None}.items():
            assert cap.hit(x, y) == part, ((x, y), cap.hit(x, y), part)
        assert cap.cursor(200, 75) == 'move' and cap.cursor(150, 50) == 'nw-resize' and cap.cursor(10, 10) == 'crosshair'
        drag(cap, 250, 100, 150, 50)
        assert cap.sel == (150, 50, 100, 50), 'A resize down to nothing keeps the selection'
        drag(cap, 250, 75, 100, 75)
        assert cap.sel == (100, 50, 50, 50), 'Dragging an edge past the opposite one flips the selection'
        drag(cap, 125, 75, 900, -900)
        assert cap.sel == (350, 0, 50, 50), 'Moving stops at the desktop edge'
        cap.press(375, 25)
        cap.motion(370, 25)
        assert not cap.screens[1].tools.get_visible(), 'The bars hide while the selection moves'
        cap.release()
        assert cap.screens[1].tools.get_visible()
        cap.select_all(two[0])
        assert cap.sel == (0, 0, 200, 150) and cap.host is cap.screens[0]

        # --- Tools.
        cap = capture()
        drag(cap, 150, 20, 250, 70)
        cap.set_tool('arrow')
        assert cap.hit(200, 45) == 'inside' and cap.hit(155, 45) == 'inside' and cap.hit(152, 45) == 'w', 'With a tool, only the frame resizes'
        assert cap.cursor(200, 45) == 'crosshair'
        cap.set_tool('text')
        assert cap.cursor(200, 45) == 'text'
        for name, _ in n.CAPTURE_TOOLS:
            cap.set_tool(name)
            assert all(s.tool_buttons[name].get_active() and sum(b.get_active() for b in s.tool_buttons.values()) == 1 for s in cap.screens)
        cap.screens[0].tool_buttons['pen'].set_active(True)
        assert cap.tool == 'pen' and cap.screens[1].tool_buttons['pen'].get_active(), 'Tool buttons stay in step on every monitor'
        cap.screens[1].tool_buttons['pen'].set_active(False)
        assert cap.tool is None and not cap.screens[0].tool_buttons['pen'].get_active()
        cap.set_tool('pen')
        cap.press(160, 30); cap.motion(170, 35); cap.motion(180, 30); cap.release()
        assert cap.items[-1]['kind'] == 'pen' and len(cap.items[-1]['points']) == 3
        cap.press(200, 60); cap.release()
        assert len(cap.items) == 2 and cap.items[-1]['points'] == [(200, 60)], 'A pen click leaves a dot'
        for shape in ('line', 'arrow', 'rect'):
            cap.set_tool(shape)
            cap.press(200, 60); cap.release()
            assert len(cap.items) == 2, f'A click with the {shape} tool draws nothing'
        cap.set_tool('line')
        cap.press(160, 30)
        cap.motion(200, 50)
        assert cap.screens[1].tools.get_visible(), 'The bars stay while drawing'
        cap.undo()  # Ctrl+Z in the middle of a drag.
        cap.motion(210, 55)
        cap.release()
        assert len(cap.items) == 2, 'Undo during a drag does not crash or resurrect the line'
        lone = capture()
        drag(lone, 150, 20, 250, 70)
        lone.set_tool('arrow')
        lone.press(160, 30)
        lone.undo()  # The only annotation, undone mid-drag.
        lone.release()
        assert lone.items == [] and lone.drag is None
        cap.undo(); cap.undo()
        assert cap.items == [] and not cap.screens[1].undo_button.get_sensitive()
        cap.set_tool(None)
        cap.press(10, 10)  # A press outside with the tool off starts a new selection; release restores it.
        cap.release()
        assert cap.sel == (150, 20, 100, 50)

        # --- Text.
        cap.set_tool('text')
        cap.press(170, 40)
        assert cap.editing and cap.editing['y'] == 28
        for keyval, state in ((Gdk.KEY_H, Gdk.ModifierType.SHIFT_MASK), (Gdk.KEY_i, 0), (Gdk.KEY_space, 0), (Gdk.KEY_exclam, 0)):
            assert cap.type_key(key(keyval, state))
        assert cap.editing['text'] == 'Hi !'
        assert cap.type_key(key(Gdk.KEY_BackSpace)) and cap.type_key(key(Gdk.KEY_BackSpace)) and cap.editing['text'] == 'Hi'
        assert not cap.type_key(key(Gdk.KEY_z, CTRL)), 'Ctrl shortcuts are not typed'
        assert not cap.type_key(key(Gdk.KEY_Tab)) and not cap.type_key(key(Gdk.KEY_Shift_L)), 'Keys without a character are not typed'
        cap.paste_text('  more\ntext  ')
        assert cap.editing['text'] == 'Himore text'
        cap.set_color(n.CAPTURE_COLORS[2])
        assert cap.editing['color'] == n.CAPTURE_COLORS[2], 'The color applies to the text being typed'
        assert cap.type_key(key(Gdk.KEY_Escape)) and cap.editing is None and not cap.closed, 'Esc finishes the text, it does not cancel'
        cap.press(180, 60)
        cap.type_key(key(Gdk.KEY_a))
        cap.press(200, 60)  # Pressing elsewhere finishes the first text and starts another.
        assert [i['text'] for i in cap.items] == ['Himore text', 'a', ''] and cap.editing is cap.items[-1]
        cap.set_tool('pen')
        assert cap.editing is None and len(cap.items) == 2, 'An empty text is dropped'
        cap.set_tool('text')
        cap.press(200, 60)
        cap.type_key(key(Gdk.KEY_b))
        assert cap.type_key(key(Gdk.KEY_Return)) and cap.editing is None and len(cap.items) == 3
        cap.press(200, 60)
        cap.type_key(key(Gdk.KEY_c))
        cap.select_all(two[0])
        assert cap.editing is None and len(cap.items) == 4, 'Ctrl+A finishes the text first'
        cap.paste_text('ignored')
        assert len(cap.items) == 4

        # --- Drawing and rendering, pixel by pixel.
        def rendered(*items, sel=(150, 20, 100, 50), monitors=two, picture=shot):
            cap = capture(monitors, picture)
            cap.sel = sel
            cap.items = [dict(item) for item in items]
            return cap.render()

        red, yellow = n.capture_rgb('#ef8195'), n.capture_rgb('#e7ca8b')
        to255 = lambda rgb: tuple(round(c * 255) for c in rgb)
        plain = rendered()
        assert (plain.get_width(), plain.get_height()) == (200, 100), 'Full screenshot resolution'
        assert px(plain, 10, 10) == A and px(plain, 190, 90) == B, 'A selection across monitors shows both'
        line = {'kind': 'arrow', 'color': '#ef8195', 'points': [(160, 60), (240, 60)]}
        picture = rendered(line)
        assert near(px(picture, 100, 80), to255(red)) and near(px(picture, 174, 80), to255(red)), 'Arrow shaft and head'
        assert near(px(picture, 160, 72), to255(red)) and px(picture, 100, 72) == B, 'The head is wider than the shaft'
        plain_line = rendered({**line, 'kind': 'line'})
        assert not near(px(plain_line, 160, 72), to255(red)), 'A line has no head'
        box = rendered({'kind': 'rect', 'color': '#ef8195', 'points': [(235, 55), (165, 25)]})
        assert near(px(box, 30, 60), to255(red)) and px(box, 100, 40) in (A, B), 'A rectangle is an outline, drawn either way'
        mark = rendered({'kind': 'marker', 'color': '#e7ca8b', 'points': [(160, 40), (190, 40)]})
        blend = tuple(round(0.4 * y * 255 + 0.6 * a) for y, a in zip(yellow, A))
        assert near(px(mark, 50, 40), blend, 6), (px(mark, 50, 40), blend)
        dot = rendered({'kind': 'pen', 'color': '#ef8195', 'points': [(200, 60)]})
        assert near(px(dot, 100, 80), to255(red)), 'A pen dot shows'
        words = rendered({'kind': 'text', 'color': '#ffffff', 'x': 160, 'y': 25, 'text': 'WWW'})
        assert any(px(words, x, y) == (255, 255, 255) for x in range(20, 120) for y in range(10, 60)), 'Text is drawn'
        outside = rendered({'kind': 'rect', 'color': '#ef8195', 'points': [(0, 0), (100, 140)]})
        assert outside.get_width() == 200 and px(outside, 100, 50) in (A, B), 'Annotations outside the selection are cut off'
        left = [rect(-200, 0, 200, 150), rect(0, 0, 200, 150)]
        negative = rendered(sel=(-50, 10, 100, 20), monitors=left, picture=desktop(400, 150))
        assert (negative.get_width(), negative.get_height()) == (100, 20) and px(negative, 10, 5) == A and px(negative, 90, 5) == B, 'Monitors left of 0'
        one = rendered(sel=(0, 0, 200, 150), monitors=[rect(0, 0, 200, 150)], picture=desktop(200, 150))
        assert (one.get_width(), one.get_height()) == (200, 150), 'Scale 1'
        surface = n.cairo.ImageSurface(n.cairo.FORMAT_ARGB32, 400, 150)
        cap = capture()
        cap.draw(n.cairo.Context(surface))  # Nothing selected yet.
        drag(cap, 150, 20, 250, 70)
        cap.set_tool('text'); cap.press(170, 40); cap.type_key(key(Gdk.KEY_x))
        cap.draw(n.cairo.Context(surface))  # Selected, with a caret.
        assert cap.screens[0].place(None, cap.screens[0].size_label, rect(0, 0, 0, 0))
        hidden = Gtk.Label(label='x')
        assert not cap.screens[0].place(None, hidden, rect(0, 0, 0, 0)), 'Widgets without a place use the default'
        placed = rect(0, 0, 0, 0)
        cap.screens[1].place(None, cap.screens[1].tools, placed)
        assert (placed.x, placed.y) == cap.screens[1].tools.at and placed.width > 0 and placed.height > 0
        assert 0 <= placed.x and placed.x + placed.width <= 200 and placed.y >= 0, 'The side bar stays on its monitor, from the top'
        bar = rect(0, 0, 0, 0)
        cap.screens[1].place(None, cap.screens[1].actions, bar)
        assert 0 <= bar.x and bar.x + bar.width <= 200 and 0 <= bar.y and bar.y + bar.height <= 150, 'So does the bottom bar'

        # --- The bars find a monitor even when the corner is between monitors.
        uneven = [rect(0, 0, 200, 150), rect(200, 0, 200, 100)]
        cap = capture(uneven, desktop(400, 150))
        drag(cap, 150, 50, 300, 130)
        assert cap.host is cap.screens[1] and cap.screens[1].tools.get_visible(), 'Most of the selection is on the right monitor'
        drag(cap, 50, 50, 230, 130)
        assert cap.host is cap.screens[0]

        # --- Mouse and keys on a monitor.
        cap = capture()
        screen = cap.screens[0]
        screen.on_press(None, click(1, 150, 20))
        screen.on_motion(None, click(1, 250, 70))  # Motion events share x and y with button events.
        cap.release()
        assert cap.sel == (150, 20, 100, 50)
        cap.screens[1].on_press(None, click(1, 10, 10))  # Monitor coordinates: desktop (210, 10).
        assert cap.drag[1] == (210, 10)
        cap.release()
        screen.on_press(None, click(3, 50, 50))
        assert not cap.closed, 'A right-click after selecting does not throw the work away'
        cap.set_tool('pen')
        screen.on_press(None, click(1, 160, 30)); cap.motion(170, 40); cap.release()
        screen.on_key(screen, key(Gdk.KEY_z, CTRL))
        assert cap.items == [], 'Ctrl+Z'
        screen.on_key(screen, key(Gdk.KEY_a, CTRL))
        assert cap.sel == (0, 0, 200, 150), 'Ctrl+A takes this monitor'
        cap.set_tool('text'); cap.press(20, 40)
        screen.on_key(screen, key(Gdk.KEY_v, CTRL))
        assert cap.editing['text'] == 'pasted across lines', 'Ctrl+V pastes into the text'
        assert screen.on_key(screen, key(Gdk.KEY_Escape)) and not cap.closed and cap.editing is None
        assert not screen.on_key(screen, key(Gdk.KEY_q)), 'Other keys pass through'
        swatches = screen.swatch.get_popover().get_child().get_children()
        assert len(swatches) == len(n.CAPTURE_COLORS)
        swatches[3].clicked()
        assert cap.color == n.CAPTURE_COLORS[3]
        assert screen.on_key(screen, key(Gdk.KEY_Escape)) and cap.closed, 'Esc closes'
        cap.update(); cap.press(10, 10); cap.copy()
        assert cap.save() is None and clipboard.image is None, 'Nothing happens after closing'
        cap = capture()
        cap.screens[0].on_press(None, click(3, 50, 50))
        assert cap.closed, 'Right-click cancels before anything is selected'
        cap = capture()
        cap.screens[0].on_key(cap.screens[0], key(Gdk.KEY_Return))
        cap.screens[0].on_key(cap.screens[0], key(Gdk.KEY_s, CTRL))
        assert not cap.closed and clipboard.image is None and not shots_dir.exists(), 'Copy and save need a selection'
        for button in (cap.screens[1].actions.get_children()[2],):
            button.clicked()
        assert cap.closed, 'The × button closes'

        # --- Copy and save.
        cap = w.capture = capture()
        drag(cap, 150, 20, 250, 70)
        cap.set_tool('text'); cap.press(170, 40); cap.type_key(key(Gdk.KEY_W))
        cap.screens[1].on_key(cap.screens[1], key(Gdk.KEY_Return))  # Enter finishes the text first.
        assert not cap.closed and cap.items[-1]['text'] == 'W'
        cap.screens[1].on_key(cap.screens[1], key(Gdk.KEY_Return))
        assert cap.closed and w.capture is None and clipboard.stored and notes.pop() == 'Screenshot copied to the clipboard'
        assert (clipboard.image.get_width(), clipboard.image.get_height()) == (200, 100)
        clipboard.image = None
        cap = w.capture = capture()
        drag(cap, 150, 20, 250, 70)
        cap.screens[1].actions.get_children()[0].clicked()
        assert cap.closed and clipboard.image is not None, 'The copy button'
        cap = w.capture = capture()
        drag(cap, 150, 20, 250, 70)
        cap.set_tool('text'); cap.press(170, 40); cap.type_key(key(Gdk.KEY_W))
        first = cap.save()
        assert first and first.parent == shots_dir and first.name.startswith('Screenshot ') and first.suffix == '.png'
        assert cap.closed and w.capture is None and notes.pop().startswith('Screenshot saved to ')
        saved = GdkPixbuf.Pixbuf.new_from_file(str(first))
        assert (saved.get_width(), saved.get_height()) == (200, 100), 'Saved at full resolution'
        assert any(px(saved, x, y) != px(plain, x, y) for x in range(20, 80) for y in range(10, 60)), 'The text being typed is saved too'
        names = set()
        for _ in range(3):
            cap = capture()
            cap.sel = (0, 0, 10, 10)
            names.add(cap.screens[0].actions.get_children()[1].clicked() or sorted(shots_dir.iterdir())[-1].name)
        assert len(list(shots_dir.iterdir())) == 4, 'Saving never overwrites'
        n.screenshot_dir = lambda: first  # A file where the folder should be.
        cap = w.capture = capture()
        cap.sel = (0, 0, 10, 10)
        assert cap.save() is None and cap.closed and w.capture is None and 'Could not save' in messages.pop()
        assert n.screenshot_dir is not real_dir and real_dir().name == 'Screenshots'
        # GTK's callbacks keep a closed capture alive, so it must let go of its full-screen images itself.
        cap = capture()
        cap.close()
        assert cap.shot is None and cap.surface is None and cap.screens == [] and cap.host is None, 'A closed capture keeps no image'
        cap.update()  # Harmless once closed.
        # Terminals share one memory limit, set after they join the slice; a desktop without systemd only logs that.
        meminfo = temp / 'meminfo'
        meminfo.write_text('MemTotal:       1000 kB\nMemFree:           5 kB\nSwapTotal:       400 kB\n')
        assert n.session_memory_limits(str(meminfo)) == (int(1000 * 1024 * n.SESSION_RAM_SHARE), int(400 * 1024 * n.SESSION_SWAP_SHARE))
        bus = FakeBus()
        n.contain_session(1234, bus)
        assert [call[1] for call in bus.calls] == ['StartTransientUnit']
        unit, mode, scope, aux = bus.calls[0][2]
        assert unit.startswith('nocturne-') and unit.endswith('.scope') and mode == 'fail' and aux == []
        assert dict(scope)['PIDs'] == [1234] and dict(scope)['Slice'] == n.SESSION_SLICE
        bus.reply(bus, '/unit')
        assert [call[1] for call in bus.calls] == ['StartTransientUnit', 'SetUnitProperties']
        ram, swap = n.session_memory_limits()
        assert bus.calls[1][2][:2] == (n.SESSION_SLICE, True) and dict(bus.calls[1][2][2]) == {'MemoryHigh': ram, 'MemorySwapMax': swap}
        bus = FakeBus(fail=True)
        n.contain_session(1234, bus)
        bus.reply(bus, '/unit')
        assert len(bus.calls) == 1, 'No limits for a slice that was not created, and no error for the terminal'
    finally:
        Gtk.Clipboard.get = real_clipboard_get
        n.screenshot_dir, n.CAPTURE_TIMEOUT, n.grab_screen, n.grab_root_window = real_dir, real_timeout, real_grab, real_root
        del w.message
        w.notify = real_notify
        del w.notify
        w.capture = None
    print('PASS: screenshot tool (monitors, portal answers, timeout and fallbacks, window recovery, selection, tools, text, '
          'rendering, keys and mouse, copy and save)')


def finish():
    try:
        expected_shells = ((w.shell_a, alpha), (w.shell_b, beta), (w.scratch.terminals()[0], Path.home()))
        if time.monotonic() < finish.output_deadline and not all(f'CWD={folder}' in text_of(shell) for shell, folder in expected_shells):
            return True  # Wait for the shell output rather than racing the fixed one-second timer.
        assert f'CWD={alpha}' in text_of(w.shell_a), 'alpha shell not in alpha'
        assert f'CWD={beta}' in text_of(w.shell_b), 'beta shell not in beta'
        assert f'CWD={Path.home()}' in text_of(w.scratch.terminals()[0]), 'Home shell not in ~'
        w.project_list.select_row(w.scratch.row)
        assert w.load_state()['active'] is None and len(w.load_state()['projects']) == 2, 'Home leaked into saved projects'
        # Two Codex tabs in one project each adopt the rollout that began after they started.
        a = w.workspaces[str(alpha)]
        first, second = a.new_session('codex'), a.new_session('codex')
        first.spawned_at, second.spawned_at = time.time() - 30, time.time() - 10
        rollout('codex-first', str(alpha), time.time() - 25)
        rollout('codex-second', str(alpha), time.time() - 5)
        rollout('codex-elsewhere', str(beta), time.time() - 5)
        w.match_codex()
        assert (first.session['id'], second.session['id']) == ('codex-first', 'codex-second'), (first.session, second.session)
        scratch = w.scratch
        del w.scratch
        assert w.match_codex() is True, 'Session matching must wait for Home initialization'
        w.scratch = scratch
        claude = a.terminals()[0]
        claude.session['name'] = 'feature a'
        w.persist()
        saved = {p['path']: p['sessions'] for p in json.loads(n.STORE.read_text())['projects']}[str(alpha)]
        assert [(r['kind'], r['name']) for r in saved] == [('claude', 'feature a'), ('shell', None), ('codex', None), ('codex', None)], saved
        assert all(isinstance(r.get('active_at'), (int, float)) and r['active_at'] > 0 for r in saved), saved
        assert saved[0]['id'] == claude.session['id'] and saved[2]['id'] == 'codex-first'
        # A fresh window restores the tabs lazily, with names and ids.
        restored = n.Workspace(w, dict(a.project, sessions=saved))
        assert restored.session_records() == saved and restored.terminals() == []
        # Startup must preserve the saved order, even when a CLI transcript gets a newer file time during resume.
        older = dict(saved[0], name='older session', active_at=time.time() - 120)
        newer = dict(saved[2], name='newer session', active_at=time.time() - 60)
        legacy = dict(saved[3], name='legacy session', active_at=0)
        ordered = n.Workspace(w, dict(a.project, sessions=[older, newer, legacy]))
        ordered.start()
        assert [t.active_at for t in ordered.terminals()] == [older['active_at'], newer['active_at'], 0]
        assert ordered.terminal().session['name'] == 'newer session', 'Restoration selected an older tab'
        assert [t.deferred for t in ordered.terminals()] == [True, False, True], \
            'Restoring the workspace launched every saved agent instead of only the selected one'
        # GTK can switch notebook pages while rebuilding tabs; that is not a user opening either session.
        old_term, new_term = ordered.terminals()[:2]
        old_at = old_term.active_at
        ordered.tabs.set_current_page(ordered.tabs.page_num(old_term.page))
        switched_without_open = old_term.active_at != old_at
        ordered.tabs.set_current_page(ordered.tabs.page_num(new_term.page))
        current_at = new_term.active_at
        new_term.turn_done = True
        ordered.select_page(new_term.page)  # Clicking the already current row is still an explicit open.
        same_page_open_ignored = new_term.active_at <= current_at
        assert not new_term.turn_done, 'Opening the current row did not clear its unread turn marker'
        assert not (switched_without_open or same_page_open_ignored), (
            f'programmatic switch stamped a session: {switched_without_open}; '
            f'opening the current session did not stamp it: {same_page_open_ignored}')
        def by_open(workspace):
            return [t.session['name'] for t in sorted(workspace.terminals(), key=lambda t: t.active_at, reverse=True)]
        assert by_open(ordered)[:3] == ['newer session', 'older session', 'legacy session'], by_open(ordered)
        ordered.select_page(old_term.page)  # What a click on the session in the sidebar does.
        assert not old_term.deferred and ordered.terminals()[2].deferred, 'Opening one saved tab resumed another agent too'
        assert by_open(ordered)[0] == 'older session', 'Opening a session did not make it the last opened'
        # Round-trip the exact persisted records through JSON and the real lazy restore path.
        snapshot = json.loads(json.dumps(ordered.session_records()))
        reopened = n.Workspace(w, dict(a.project, sessions=snapshot))
        reopened.start()
        assert [t.active_at for t in reopened.terminals()] == [r['active_at'] for r in snapshot]
        assert reopened.terminal().session['name'] == 'older session', 'Restart did not reopen the last selected session'
        assert [t.deferred for t in reopened.terminals()] == [False, True, True], \
            'A second restore launched agents that were not selected'
        reopened.tabs.set_current_page(reopened.tabs.page_num(reopened.terminals()[2].page))
        assert [t.active_at for t in reopened.terminals()] == [r['active_at'] for r in snapshot], 'GTK switch changed saved order after restart'
        assert reopened.last_page.get('agents') is reopened.terminals()[0].page, 'GTK switch replaced the last opened Agents tab'
        reopened.show_group('agents')
        assert reopened.terminal().session['name'] == 'older session', 'Returning to Agents opened the wrong session'
        assert by_open(reopened)[:3] == ['older session', 'newer session', 'legacy session'], by_open(reopened)
        reopened.destroy()
        ordered.destroy()
        # An idle agent tab stops its CLI to free memory and keeps its tab; opening it resumes the same conversation.
        def pump_until(until, seconds=5.0):
            end = time.time() + seconds
            while not until() and time.time() < end:
                n.GLib.MainContext.default().iteration(False)
                time.sleep(0.005)
            return until()
        original_launch = n.agent_launch
        n.agent_launch = lambda kind, command, gateway=None: 'sleep 600'
        try:
            idle_ws = n.Workspace(w, dict(a.project, sessions=[]))
            idle = idle_ws.new_session('claude', focus=False, record={'kind': 'claude', 'name': 'idle one', 'id': 'idle-1'},
                                       command='sleep 600', requires='sleep')
            assert pump_until(lambda: idle.ready), 'the test agent did not start'
            first_pid, first_id = idle.pid, idle.term_id
            assert pump_until(lambda: any('sleep 600' in args for args in n.session_processes(first_pid).values()))
            assert not n.session_busy(first_pid), n.session_processes(first_pid)
            idle.spawned_at = idle.output_at = 0
            assert n.agent_idle(idle, time.time())
            idle_ws.sleep_session(idle)
            assert pump_until(lambda: idle.deferred), 'the paused agent did not become a saved tab'
            assert idle in idle_ws.terminals() and idle.term_id != first_id and idle.pid is None
            assert pump_until(lambda: not n.session_processes(first_pid)), 'pausing left the agent running'
            assert idle_ws.session_records()[0]['id'] == 'idle-1', 'pausing lost the conversation id'
            idle_ws.select_page(idle.page)
            assert not idle.deferred and pump_until(lambda: idle.ready), 'opening a paused tab did not resume it'
            assert idle.pid != first_pid and idle.session['id'] == 'idle-1'
            n.note_input(idle, '\x1b[O')
            assert getattr(idle, 'input_at', None) is None, 'a focus report counted as typing'
            n.note_input(idle, 'draft')
            idle.turn_end_at = idle.input_at - 1
            assert not n.agent_idle(idle, time.time() + n.IDLE_SLEEP * 2), 'a typed draft was treated as idle'
            idle_ws.remove_session(idle)
            idle_ws.destroy()
            # Saved shells start only when opened too, so a restore doesn't leave unused shells running.
            shells = n.Workspace(w, dict(a.project, sessions=[{'kind': 'shell', 'name': 'one', 'id': None, 'active_at': 2},
                                                              {'kind': 'shell', 'name': 'two', 'id': None, 'active_at': 1}]))
            shells.start()
            assert [t.deferred for t in shells.terminals()] == [False, True], [t.deferred for t in shells.terminals()]
            shells.select_page(shells.terminals()[1].page)
            assert not shells.terminals()[1].deferred and pump_until(lambda: shells.terminals()[1].ready)
            shells.destroy()
        finally:
            n.agent_launch = original_launch
        # The Chrome extension's chat panel: its helper relays requests to this socket (the user's only, beside STORE),
        # and a prompt goes into the chosen agent tab as if typed there, never into a draft the user left in it.
        import struct, subprocess
        assert w.bridge.server is not None and n.bridge_socket().parent == n.STORE.parent
        assert os.stat(n.bridge_socket()).st_mode & 0o777 == 0o600, 'only the user may talk to the bridge'

        def bridge_command(out):
            script = f'printf "ready\\n"; IFS= read -r line; printf "%s" "$line" > {n.shlex.quote(str(out))}; sleep 600'
            return n.shlex.join(['sh', '-c', script])

        def bridge_call(request, seconds=10):
            got = []
            w.bridge.handle(request, got.append)
            assert pump_until(lambda: got, seconds), f'no bridge reply to {request}'
            return got[0]
        bridge_live_out, bridge_paused_out = temp / 'bridge-live.txt', temp / 'bridge-paused.txt'
        original_launch = n.agent_launch
        n.agent_launch = lambda kind, command, gateway=None: bridge_command(bridge_paused_out)
        try:
            live = a.new_session('claude', focus=False, record={'kind': 'claude', 'name': 'bridge live', 'id': 'bridge-claude'},
                                 command=bridge_command(bridge_live_out), requires='sh')
            assert pump_until(lambda: live.ready and getattr(live, 'output_at', 0) > live.spawned_at), 'the test agent did not start'
            listed = {tab['name']: tab for tab in bridge_call({'op': 'tabs'})['tabs']}
            assert listed['bridge live']['kind'] == 'claude' and listed['bridge live']['project'] == a.project['name'], listed
            assert not listed['bridge live']['paused'] and not any(t['kind'] == 'shell' for t in listed.values()), 'shells are not chat targets'
            live_id = listed['bridge live']['id']
            n.note_input(live, 'half a thought')
            refused = bridge_call({'op': 'send', 'tab': live_id, 'text': 'make the header sticky'})
            assert 'unsent' in refused.get('error', ''), refused
            n.note_input(live, '\x15')
            assert bridge_call({'op': 'send', 'tab': live_id, 'text': '  make the header sticky\r\n'}) == {'ok': True}
            assert pump_until(lambda: bridge_live_out.exists() and bridge_live_out.read_text()), 'the prompt never reached the agent'
            assert bridge_live_out.read_text() == 'make the header sticky' and live.typed == 0
            old_answer = time.time() - 600  # The last answer predates the send: the CLI hasn't written the new prompt yet.
            os.utime(n.bridge_file('claude', 'bridge-claude'), (old_answer, old_answer))
            history = bridge_call({'op': 'history', 'tab': live_id, 'version': None})
            assert [m['text'] for m in history['messages']] == ['fix the navbar', 'Looking.', 'Edit src/Nav.tsx', 'Fixed it.'], history
            assert history['busy'], 'a prompt sent from Chrome shows as working until its turn ends'
            assert bridge_call({'op': 'history', 'tab': live_id, 'version': history['version']}).get('unchanged'), 'an unchanged file is not sent again'
            live.turn_end_at = time.time() + 1
            assert not bridge_call({'op': 'history', 'tab': live_id, 'version': history['version']})['busy'], 'the turn ended'
            # A paused or restored tab starts first, and gets the message once its CLI is up and quiet.
            dormant = a.new_session('claude', focus=False, record={'kind': 'claude', 'name': 'bridge paused', 'id': 'bridge-paused'}, deferred=True)
            dormant_id = next(t['id'] for t in bridge_call({'op': 'tabs'})['tabs'] if t['name'] == 'bridge paused')
            assert next(t for t in bridge_call({'op': 'tabs'})['tabs'] if t['id'] == dormant_id)['paused']
            assert bridge_call({'op': 'send', 'tab': dormant_id, 'text': 'resume and fix'}) == {'ok': True, 'starting': True}
            assert not dormant.deferred, 'sending to a paused tab resumes it'
            assert 'still waiting' in bridge_call({'op': 'send', 'tab': dormant_id, 'text': 'again'}).get('error', '')
            assert pump_until(lambda: bridge_paused_out.exists() and bridge_paused_out.read_text(), 15), 'the paused tab never got the prompt'
            assert bridge_paused_out.read_text() == 'resume and fix'
            # The helper Chrome starts: native messaging frames in, socket lines out, and a clear answer when Nocturne is closed.
            helper = n.ASSETS / 'chrome-extension' / 'host' / 'nocturne_bridge_host.py'

            def helper_ask(socket_path, message):
                process = subprocess.Popen([sys.executable, str(helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           env=dict(os.environ, NOCTURNE_BRIDGE_SOCKET=str(socket_path)))
                data = json.dumps(message).encode()
                process.stdin.write(struct.pack('=I', len(data)) + data)
                process.stdin.flush()
                answers = []

                def reader():
                    size = struct.unpack('=I', process.stdout.read(4))[0]
                    answers.append(json.loads(process.stdout.read(size)))
                threading.Thread(target=reader, daemon=True).start()
                pump_until(lambda: answers, 10)
                process.stdin.close()
                process.wait(5)
                process.stdout.close()
                return answers[0] if answers else None
            relayed = helper_ask(n.bridge_socket(), {'id': 7, 'op': 'tabs'})
            assert relayed['id'] == 7 and {'bridge live', 'bridge paused'} <= {t['name'] for t in relayed['tabs']}, relayed
            assert helper_ask(temp / 'no-nocturne.sock', {'id': 8, 'op': 'tabs'}) == {'id': 8, 'offline': True, 'error': "Nocturne isn't running."}
            a.remove_session(live)
            assert bridge_call({'op': 'send', 'tab': live_id, 'text': 'hello'}).get('closed'), 'a closed tab says so'
            a.remove_session(dormant)
        finally:
            n.agent_launch = original_launch
        # The phone app: paired from the Phone screen, then sealed HTTP requests on this machine's network addresses. It mirrors
        # the tabs as text, types prompts and passwords only where asked, and answers Nocturne's approval dialog.
        import urllib.request as phone_http
        assert w.phone.server is None, 'nothing listens before a phone is paired'
        a.show_screen('phone')
        a.screens['phone'].pair()
        phone = n.phone_pairing()
        assert phone and w.phone.server is not None and os.stat(n.phone_file()).st_mode & 0o777 == 0o600, 'the key is the user\'s only'

        def phone_widgets(widget):
            yield widget
            for child in widget.get_children() if isinstance(widget, n.Gtk.Container) else ():
                yield from phone_widgets(child)
        assert any(hasattr(x, 'qr') for x in phone_widgets(a.screens['phone'])), 'pairing shows the QR code'
        a.screens['phone'].toggle_code()
        assert not any(hasattr(x, 'qr') for x in phone_widgets(a.screens['phone'])), 'the code hides again'

        def phone_post(body):
            got = []

            def go():
                request = phone_http.Request(f'http://127.0.0.1:{phone["port"]}/v1', data=body, headers={'Content-Type': 'application/json'})
                try:
                    with phone_http.urlopen(request, timeout=20) as answer:
                        got.append((answer.status, answer.read()))
                except n.urllib.error.HTTPError as error:
                    got.append((error.code, error.read()))
            threading.Thread(target=go, daemon=True).start()
            assert pump_until(lambda: got, 25), 'the phone bridge did not answer'
            return got[0]

        def phone_call(request, sent=None):
            body = json.dumps(n.phone_seal(phone['key'], dict(request, ts=sent or time.time() * 1000), 'req')).encode()
            status, raw = phone_post(body)
            assert status == 200, (status, request)
            answer = n.phone_open(phone['key'], json.loads(raw), 'res')
            assert answer and answer.pop('re') == json.loads(body)['n'], 'every answer is sealed and names its request'
            answer.pop('now'), answer.pop('_nonce')
            phone_call.body = body
            return answer
        assert phone_call({'op': 'hello'}) == {'app': 'nocturne', 'version': 1}
        assert phone_post(phone_call.body) == (403, b''), 'a replayed request gets nothing'
        assert phone_post(json.dumps(n.phone_seal(bytes(32), {'op': 'hello', 'ts': time.time() * 1000}, 'req')).encode()) == (403, b'')
        assert phone_post(b'not json')[0] == 400
        assert phone_call({'op': 'hello'}, sent=(time.time() - 3600) * 1000)['error'] == 'clock', 'an old request is not acted on'
        phone_out = [temp / f'phone-{i}.txt' for i in range(3)]
        phone_script = ('printf "[sudo] password for me: "; IFS= read -rs pw; printf "%s" "$pw" > {0}; '
                        'printf "\\nDo you want to proceed?\\n\\xe2\\x9d\\xaf 1. Yes\\n  2. No (esc)\\n"; IFS= read -rsn1 ch; printf "%s" "$ch" > {1}; '
                        'printf "\\n$ "; IFS= read -r line; printf "%s" "$line" > {2}; sleep 600').format(*(n.shlex.quote(str(p)) for p in phone_out))
        phone_shell = a.new_session('shell', focus=False, record={'kind': 'shell', 'name': 'phone shell', 'id': None},
                                    command=n.shlex.join(['bash', '-c', phone_script]), requires='bash')
        assert pump_until(lambda: phone_shell.ready and getattr(phone_shell, 'output_at', 0) > phone_shell.spawned_at), 'the test shell did not start'
        phone_id = n.ChromeBridge.tab_id(phone_shell)

        def phone_tab(state):
            assert 'tabs' in state, state
            return next(t for t in state['tabs'] if t['id'] == phone_id)
        state = phone_call({'op': 'state', 'tab': phone_id})
        assert phone_tab(state)['kind'] == 'shell' and phone_tab(state)['alert']['type'] == 'password', state
        assert '[sudo] password for me:' in state['screen']['lines'][-1], state['screen']
        assert phone_call({'op': 'state', 'tab': phone_id, 'version': state['screen']['version']})['screen'].get('unchanged')
        assert phone_call({'op': 'state', 'tab': phone_id, 'screen': False})['screen'] == {'tab': phone_id, 'version': None, 'skipped': True}, \
            'the chat view gets no terminal text'
        assert phone_call({'op': 'history', 'tab': phone_id}).get('shell'), 'a shell has no conversation: the app shows its terminal'
        assert phone_call({'op': 'history', 'tab': 'gone'}).get('closed')
        # Notifications: the phone's Expo token, and what Nocturne sends through Expo's push service (a fake one here).
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        expo_got, expo_reply = [], [{'data': {'status': 'ok', 'id': 'x'}}]

        class FakeExpo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                expo_got.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                reply = json.dumps(expo_reply[0]).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)
        expo = ThreadingHTTPServer(('127.0.0.1', 0), FakeExpo)
        n.threading.Thread(target=expo.serve_forever, daemon=True).start()
        n.PUSH_URL, n.PUSH_DELAY = f'http://127.0.0.1:{expo.server_port}/push', 0
        push_token = 'ExponentPushToken[abcdEFGH1234-_xyz]'
        assert 'not an Expo' in phone_call({'op': 'push', 'token': 'junk'})['error'] and w.phone.push_token is None
        assert phone_call({'op': 'push', 'token': push_token}) == {'ok': True} and w.phone.push_token == push_token
        assert n.phone_push_token() == push_token and n.phone_pairing(), 'the token is kept beside the key'
        assert w.phone.push('a', 'b') is False and not expo_got, 'a phone with its app open shows prompts itself'
        w.phone.last_seen -= 60
        w.shown_on_desktop = lambda *_: False  # The window is not the one in front in this run.
        phone_pushes = lambda tab: [item for item in expo_got if item.get('data') == {'tab': tab}]
        w.phone.watch()  # The sudo prompt in the phone shell has waited long enough (PUSH_DELAY is 0 here).
        assert pump_until(lambda: phone_pushes(phone_id)), 'no notification for a password prompt'
        sent = phone_pushes(phone_id)[0]
        assert sent['to'] == push_token and sent['title'] == 'Shell needs a password' and sent['data'] == {'tab': phone_id}, sent
        assert sent['body'].startswith('alpha · '), sent
        assert 'hunter2' not in json.dumps(sent) and '[sudo]' not in json.dumps(sent), 'no prompt text leaves the computer'
        w.phone.watch()
        pump_until(lambda: False, 0.5)
        assert len(phone_pushes(phone_id)) == 1, phone_pushes(phone_id)
        w.phone.last_seen -= 60
        claude_term = w.scratch_claude
        w.turn_ended(claude_term.term_id)
        finished = lambda: [item for item in phone_pushes(n.ChromeBridge.tab_id(claude_term)) if item['title'] == 'Claude finished']
        assert pump_until(lambda: finished()), 'no notification when a turn ended'
        assert finished()[0]['body'].startswith('Home · '), finished()[0]
        expo_reply[0] = {'data': {'status': 'error', 'message': 'gone', 'details': {'error': 'DeviceNotRegistered'}}}
        assert w.phone.push('a', 'b') is True
        assert pump_until(lambda: w.phone.push_token is None) and n.phone_push_token() is None, 'a token Expo refuses is forgotten'
        expo_reply[0] = {'data': {'status': 'ok', 'id': 'x'}}
        assert phone_call({'op': 'push', 'token': push_token}) == {'ok': True}
        del w.shown_on_desktop
        expo.shutdown()
        assert phone_call({'op': 'password', 'tab': phone_id, 'text': 'hunter2'}) == {'ok': True}
        assert pump_until(lambda: phone_out[0].exists()) and phone_out[0].read_text() == 'hunter2'
        assert pump_until(lambda: (phone_tab(phone_call({'op': 'state'})).get('alert') or {}).get('type') == 'choice', 10), 'the choice was not seen'
        choice = phone_tab(phone_call({'op': 'state'}))['alert']
        assert choice['question'] == 'Do you want to proceed?' and [c['key'] for c in choice['choices']] == ['1', 'esc'], choice
        assert 'no longer asking' in phone_call({'op': 'password', 'tab': phone_id, 'text': 'again'})['error'], 'a password goes only to a password prompt'
        assert 'does not send' in phone_call({'op': 'key', 'tab': phone_id, 'key': 'rm -rf'})['error']
        assert phone_call({'op': 'key', 'tab': phone_id, 'key': '1'}) == {'ok': True}
        assert pump_until(lambda: phone_out[1].exists()) and phone_out[1].read_text() == '1'
        assert phone_call({'op': 'send', 'tab': phone_id, 'text': 'make it so'}) == {'ok': True}
        assert pump_until(lambda: phone_out[2].exists() and phone_out[2].read_text()) and phone_out[2].read_text() == 'make it so'
        # The sidebar's projects with their sessions: one not opened yet lists its saved sessions, and the phone can restore
        # them as tabs without showing that project in Nocturne or starting any of them.
        w.project_list.select_row(a.row)
        phone_later = temp / 'phone-later'
        phone_later.mkdir(exist_ok=True)
        w.add_project({'name': 'phone later', 'path': str(phone_later), 'sessions': [{'kind': 'claude', 'name': 'saved chat', 'id': 'phone-saved'}]})
        later = w.workspaces[str(phone_later)]
        projects = {p['id']: p for p in phone_call({'op': 'state'})['projects']}
        assert projects['home']['home'] and projects[str(alpha)]['current'] and projects[str(alpha)]['opened'], projects
        assert projects[str(phone_later)] == {'id': str(phone_later), 'name': 'phone later', 'home': False, 'current': False,
                                              'opened': False, 'saved': [{'kind': 'claude', 'name': 'saved chat'}]}, projects
        assert phone_tab(state)['project_id'] == str(alpha)
        assert phone_call({'op': 'open_project', 'project': str(phone_later)}) == {'ok': True}
        restored = [t for t in phone_call({'op': 'state'})['tabs'] if t['project_id'] == str(phone_later)]
        assert [(t['name'], t['paused']) for t in restored] == [('saved chat', True)], restored
        assert w.current_workspace() is a and later.terminals()[0].deferred, 'opening from the phone neither switches nor starts'
        assert 'removed' in phone_call({'op': 'open_project', 'project': '/nowhere'})['error']
        # New session from the phone's sheet: a shell starts in the project without switching Nocturne to it.
        alpha_workspace = w.workspaces[str(alpha)]
        shells = len([t for t in alpha_workspace.terminals() if t.kind == 'shell'])
        assert phone_call({'op': 'new_session', 'project': str(alpha), 'kind': 'shell'}) == {'ok': True}
        assert len([t for t in alpha_workspace.terminals() if t.kind == 'shell']) == shells + 1, 'the phone started a shell'
        assert w.current_workspace() is a, 'starting from the phone does not switch Nocturne'
        assert 'removed' in phone_call({'op': 'new_session', 'project': '/nowhere', 'kind': 'shell'})['error']
        assert 'not start' in phone_call({'op': 'new_session', 'project': str(alpha), 'kind': 'vim'})['error']
        w.confirm = lambda *_, **__: True
        w.remove_project(later)
        del w.confirm
        # Nocturne's own approval dialog: the phone sees it and answers it, as clicking OK does.
        phone_approval = n.cli_dir() / 'approvals' / 'phone.json'
        phone_approval.parent.mkdir(parents=True, exist_ok=True)
        phone_approval.write_text(json.dumps({'id': 'phone', 'cli': 'codex', 'project': str(alpha), 'command': 'npm install left-pad',
                                              'title': 'Packages', 'reason': 'r', 'expires': time.time() + 120}))
        phone_seen = []

        def answer_from_phone():
            phone_seen.append(w.phone.handle({'op': 'state'})['approval'])
            phone_seen.append(w.phone.handle({'op': 'approve', 'id': 'phone', 'allow': True}))
            return False
        n.GLib.timeout_add(300, answer_from_phone)
        w.poll_agent_tools()
        assert phone_seen[0]['command'] == 'npm install left-pad' and phone_seen[1] == {'ok': True}, phone_seen
        assert phone_approval.with_suffix('.answer').read_text() == 'yes' and w.phone_approval() is None
        assert 'already answered' in w.phone.handle({'op': 'approve', 'id': 'phone', 'allow': False})['error']
        phone_approval.unlink()
        phone_approval.with_suffix('.answer').unlink()
        a.remove_session(phone_shell)
        assert phone_call({'op': 'key', 'tab': phone_id, 'key': '1'}).get('closed'), 'a closed tab says so'
        original_confirm = w.confirm
        w.confirm = lambda *_, **__: True
        a.screens['phone'].unpair()
        w.confirm = original_confirm
        assert w.phone.server is None and not n.phone_file().exists() and w.phone.push_token is None, 'unpairing stops listening and forgets the key and the token'
        a.show_screen(None)
        # The footer's memory button opens the report; Stop asks first, then stops every unit of the app through systemd.
        assert w.memory_button.get_parent() is w.status_bar and w.memory_button.get_label().startswith('Memory '), \
            w.memory_button.get_label()
        w.show_memory_report()
        w.memory_timer = None  # No live refresh: render the fake desktop only.
        w.render_memory_report(fake_report)
        # The report refreshes every 5 s by rebuilding its list; where the user scrolled must stay put (it jumped to the top).
        chrome_process = next(p for p in fake_report['processes'] if p['unit'].startswith('app-gnome-google'))
        tall_report = dict(fake_report, processes=fake_report['processes'] + [
            dict(chrome_process, pid=9000 + i, sid=9000 + i, unit=f'app-gnome-tool{i}-{i}.scope', name=f'tool{i}') for i in range(30)])

        def settle_report():
            end = time.time() + 2
            while time.time() < end:
                n.GLib.MainContext.default().iteration(False)
                adjustment = w.memory_scroll.get_vadjustment()
                if adjustment.get_upper() - adjustment.get_page_size() > 200:
                    break
            for _ in range(20):
                n.GLib.MainContext.default().iteration(False)
            return w.memory_scroll.get_vadjustment()
        w.render_memory_report(tall_report)
        scrolled = settle_report()
        assert scrolled.get_upper() - scrolled.get_page_size() > 200, (scrolled.get_upper(), scrolled.get_page_size())
        scrolled.set_value(150)
        w.render_memory_report(tall_report)
        assert abs(settle_report().get_value() - 150) < 1, 'a refresh scrolled the memory report back to the top'
        w.render_memory_report(fake_report)
        def report_rows(box):
            for child in box.get_children():
                if hasattr(child, 'stop'):
                    yield child
                if isinstance(child, n.Gtk.Container):
                    yield from report_rows(child)
        def row_text(row):
            return ' '.join(c.get_text() for c in row.get_children()[0].get_children())
        stoppable = {row_text(row) for row in report_rows(w.memory_body)}
        assert any('chrome' in t for t in stoppable) and not any('io.nocturne' in t or 'python3' in t for t in stoppable), stoppable
        assert not any('gnome-shell' in t or 'gsd-disk' in t for t in stoppable), 'desktop services must not be stoppable'
        stopped, asked = [], []
        original_stop, original_confirm = n.stop_unit, w.confirm
        n.stop_unit = lambda unit, done, bus=None: stopped.append(unit)
        try:
            chrome = next(row for row in report_rows(w.memory_body) if 'chrome' in row_text(row))
            w.confirm = lambda text: asked.append(text) or False
            chrome.stop.clicked()
            assert asked and not stopped, 'Stop must ask first and do nothing when declined'
            w.confirm = lambda text: True
            chrome.stop.clicked()
            assert sorted(stopped) == ['app-com.google.Chrome-99.scope', 'app-gnome-google\\x2dchrome-99.scope'], stopped
        finally:
            n.stop_unit, w.confirm = original_stop, original_confirm
        w.memory_popover.popdown()
        # API group: import a Postman collection, send a request to a local server with the collection's variables and auth,
        # edits save themselves, and open requests and environments are saved with the project.
        class ApiServer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                out = json.dumps({'path': self.path, 'auth': self.headers.get('Authorization')}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)
        api_server = ThreadingHTTPServer(('127.0.0.1', 0), ApiServer)
        threading.Thread(target=api_server.serve_forever, daemon=True).start()

        def api_wait(done, seconds=6):
            end = time.time() + seconds
            while not done() and time.time() < end:
                n.GLib.MainContext.default().iteration(False)
                time.sleep(0.01)
            return done()
        hidden_groups, n.HIDDEN_GROUPS = n.HIDDEN_GROUPS, ()  # The API client has no rail button now; its code is still checked.
        try:
            w.project_list.select_row(a.row)
            a.show_group('api')
            api_wait(lambda: a.api_panel is not None and a.api_panel.get_visible(), 3)
            assert a.strip_group == 'api' and a.side.get_visible_child_name() == 'api' and a.api_panel.get_visible()
            api_export = temp / 'shop.postman_collection.json'
            api_export.write_text(json.dumps(dict(postman, variable=[{'key': 'baseUrl', 'value': f'http://127.0.0.1:{api_server.server_port}'},
                                                                     {'key': 'token', 'value': 's3cret'}])))
            imported = a.import_postman(str(api_export))
            assert imported and len(imported[0]) == 4 and n.read_api_environments(a.project)['active'] == 'Shop variables'
            listed = {r.name_label.get_text(): r for r in a.api_panel.list.get_children() if isinstance(r, n.Gtk.Button)}
            assert {'List users', 'Create user', 'Login', 'Key', 'Shop variables'} <= set(listed), listed
            listed['List users'].clicked()
            api_page = a.api_page()
            assert isinstance(api_page, n.ApiRequest) and a.page_group(api_page) == 'api' and api_page.title.get_text() == 'List users'
            assert api_page.request_stack.get_visible_child_name() == 'params' and api_page.auth_stack.get_visible_child_name() == 'bearer'
            api_page.send()
            assert api_wait(lambda: api_page.sending is None and api_page.status_label.get_visible()), 'no response'
            body = api_page.response_buffer.get_text(api_page.response_buffer.get_start_iter(), api_page.response_buffer.get_end_iter(), True)
            assert api_page.status_label.get_text() == '200 OK' and '"auth": "Bearer s3cret"' in body and '/users?page=2' in body, body
            assert api_page.response_switcher.get_visible()
            api_page.name_entry.set_text('All users')
            api_page.set_method('PUT')
            api_page.changed()
            assert api_wait(lambda: not api_page.dirty, 3)
            assert json.loads(Path(api_page.path).read_text())[('name')] == 'All users' and 'method-put' in api_page.tab_dot_label.get_style_context().list_classes()
            a.set_api_environment(None)
            api_page.send()
            assert api_page.sending is None and '{{baseUrl}}' in api_page.message_label.get_text(), 'sent with a variable that has no value'
            a.set_api_environment('Shop variables')
            fresh = a.new_api_request()
            assert a.api_page() is fresh and not os.path.exists(fresh.path), 'an untouched new request is not written'
            env_page = a.open_api_environment('Shop variables')
            assert [row[0] for row in env_page.values.get()] == ['baseUrl', 'token']
            assert a.view_state()['api'] == [api_page.path, fresh.path, 'env:Shop variables']
            w.persist()
            saved_project = next(p for p in json.loads(n.STORE.read_text())['projects'] if p['path'] == a.project['path'])
            assert saved_project['api'] == [api_page.path, fresh.path, 'env:Shop variables']
            restored = n.Workspace(w, dict(saved_project, sessions=[]))
            restored.start()
            assert [p.path for p in restored.api_pages()] == [api_page.path, 'env:Shop variables'], 'restore keeps saved requests and environments'
            for page in restored.api_pages():
                page.close()
            restored.destroy()
            original_confirm = w.confirm
            w.confirm = lambda text: True
            try:
                a.trash_api_request(api_page.path)
                assert not os.path.exists(api_page.path) and api_page not in a.pages()
            finally:
                w.confirm = original_confirm
            for page in a.api_pages():
                a.close_api_page(page)
        finally:
            n.HIDDEN_GROUPS = hidden_groups
            api_server.shutdown()
            api_server.server_close()
        # Hidden again: saved API tabs are not reopened, and the saved list is kept for when the group comes back.
        hidden = n.Workspace(w, dict(saved_project, sessions=[]))
        hidden.start(focus=False)
        assert not hidden.api_pages() and hidden.view_state()['api'] == saved_project['api'], hidden.view_state()
        hidden.destroy()
        blocked_record = {'kind': 'codex', 'name': 'preserve me', 'id': 'existing-conversation', 'gateway': 'missing-route'}
        blocked = n.Workspace(w, dict(a.project, sessions=[blocked_record]))
        blocked.start()
        assert blocked.terminals() == [] and blocked.session_records() == [blocked_record]
        assert blocked.pending_gateway_sessions == [blocked_record], 'A failed gateway restore lost the saved conversation'
        blocked.destroy()
        # Git tabs run once and are not saved.
        git_tab = a.new_session('shell', record={'kind': 'shell', 'name': 'git · diff', 'id': None}, command='true', transient=True)
        assert git_tab.transient and git_tab not in [t for t in a.terminals() if t.session in a.session_records()], 'Git tab was saved'
        assert n.git_state(str(alpha))['repo'] is False
        # The Changes dock (Atelier's git panel) is a screen.
        a.show_screen('changes')
        assert a.view_name() == 'changes' and isinstance(a.screens['changes'], n.ChangesScreen)
        a.show_screen(None)
        a.remove_session(git_tab)
        # Git screens replace the terminals until closed, and the header buttons follow the workspace.
        w.project_list.select_row(a.row)
        a.show_screen('changes')
        assert a.view_name() == 'changes' and w.screen_buttons['changes'].get_active()
        assert not any(tool.get_active() for tool in w.group_buttons.values()), 'A screen and tab group were both selected'
        w.group_buttons['terminals'].set_active(True)
        assert a.screen is None and a.strip_group == 'terminals' and w.group_buttons['terminals'].get_active()
        assert not any(tool.get_active() for tool in w.screen_buttons.values()), 'Terminals did not close Git Flow'
        a.show_screen('changes')
        a.show_screen(None)
        assert a.view_name() == 'tabs' and not w.screen_buttons['changes'].get_active()
        screenshot_checks(w)
        grab_checks()
        style_checks(w, w.current_workspace())
        a.show_screen('gateway')
        assert isinstance(a.screens['gateway'], n.GatewayScreen) and w.screen_buttons['gateway'].get_active()
        gateway_screen = a.screens['gateway']
        assert len(gateway_screen.rows) == 2 and not gateway_screen.token.get_visibility()
        assert all(not r['fields']['key'].get_visibility() for r in gateway_screen.rows)
        assert gateway_screen.save() == gateway
        captured = []
        original_new_session = a.new_session
        a.new_session = lambda kind, **kwargs: captured.append((kind, kwargs))
        # The new session is opened from +, while gateway setup has no vendor-client picker.
        rows = a.menu.get_child().get_children()
        assert [r.get_child().get_children()[1].get_text() for r in rows[1:]] == [agent['label'] for agent in n.AGENTS.values()]
        rows[1].clicked()
        a.new_session = original_new_session
        assert captured[0][0] == 'nocturne' and 'client' not in gateway_screen.rows[0]
        a.show_screen(None)
        # Skills & Hooks is a screen too; what it switches is what the hooks read.
        a.show_screen('agent-tools')
        assert a.view_name() == 'agent-tools' and w.screen_buttons['agent-tools'].get_active()
        screen = a.screens['agent-tools']
        # Only Nocturne's own skills, each example once, written for the chosen CLI.
        names = [r.skill['name'] for r in screen.listing.get_children()]
        assert names == [s['name'] for s in n.hooklib().list_skills(n.APP_SKILLS)] and all(x.startswith('nocturne-') for x in names), names
        screen.listing.select_row(screen.listing.get_children()[names.index('nocturne-init-feature')])
        page = screen.detail.get_child().get_child()
        commands = [w.get_text() for w in iter_labels(page) if w.get_text().startswith(('/nocturne-init-feature ', '$nocturne-init-feature '))]
        assert commands == ['/nocturne-init-feature ' + x for x in n.SKILL_SAMPLES['nocturne-init-feature']], commands
        screen.config['hooks']['packages'] = False
        screen.save()
        assert n.agent_tools()['hooks'] == {'packages': False}
        a.show_screen(None)
        a.show_screen('agent-rules')
        rules_screen = a.screens['agent-rules']
        assert isinstance(rules_screen, n.AgentRulesScreen) and w.screen_buttons['agent-rules'].get_active()
        w.ask_text = lambda *args: 'Always use MVVM for UI code.'
        rules_screen.add_rule()
        del w.ask_text
        assert n.agent_tools()['agent_rules'] == ['Always use MVVM for UI code.']
        w.project_list.select_row(w.scratch.row)
        w.scratch.show_screen('agent-rules')
        assert 'Always use MVVM for UI code.' in [item.get_text() for item in iter_labels(w.scratch.screens['agent-rules'])]
        w.scratch.show_screen(None)
        w.project_list.select_row(a.row)
        w.confirm = lambda *_: True
        rules_screen.remove_rule(0)
        del w.confirm
        assert n.agent_tools()['agent_rules'] == []
        # The project's own rules (.nocturne/rules) are on the same screen: added as a sentence, edited without losing the
        # pattern, opened in the editor, removed. Home has none.
        texts = lambda: [item.get_text() for item in iter_labels(rules_screen)]
        assert 'RULES FOR THIS PROJECT' in texts() and 'No rules for this project yet.' in texts()
        w.ask_text = lambda *args: 'Avoid using any in types'
        rules_screen.add_project_rule()
        rule_file = alpha / '.nocturne/rules/avoid-using-any-types.md'
        assert rule_file.read_text() == '---\nname: avoid-using-any-types\ndescription: Avoid using any in types\n---\n'
        assert 'Avoid using any in types' in texts() and 'avoid-using-any-types' in texts() and 'Applies to every file' in texts() and 'agent review' in texts(), texts()
        rules_screen.add_project_rule()
        assert (alpha / '.nocturne/rules/avoid-using-any-types-2.md').is_file(), 'A second rule with the same words gets its own file'
        (alpha / '.nocturne/rules/avoid-using-any-types-2.md').unlink()
        rule_file.write_text('---\nname: avoid-using-any-types\ndescription: Avoid using any in types\nfiles: *.ts\nforbid: :\\s*any\\b\n---\n')
        w.ask_text = lambda *args: 'Avoid any in TypeScript types; use unknown'
        rules_screen.edit_project_rule(n.hooklib().list_rules(str(alpha))[0])
        del w.ask_text
        assert rule_file.read_text() == ('---\nname: avoid-using-any-types\ndescription: Avoid any in TypeScript types; use unknown\n'
                                         'files: *.ts\nforbid: :\\s*any\\b\n---\n'), rule_file.read_text()
        assert 'avoid-using-any-types' in texts() and 'Applies to *.ts' in texts() and 'pattern' in texts(), texts()
        (alpha / '.nocturne/rules/broken.md').write_text('---\nname: broken\ndescription: Broken\nforbid: (\n---\n')
        rules_screen.refresh()
        assert any(t.startswith('Not checked: its forbid pattern') for t in texts()), texts()
        (alpha / '.nocturne/rules/broken.md').unlink()
        rules_screen.open_project_rule(n.hooklib().list_rules(str(alpha))[0])
        assert a.screen is None and a.editor() and a.editor().path == str(rule_file), 'Open shows the rule file in the editor'
        a.close_editor(a.editor())
        a.show_screen('agent-rules')
        w.confirm = lambda *_: True
        rules_screen.remove_project_rule(n.hooklib().list_rules(str(alpha))[0])
        del w.confirm
        assert not rule_file.exists() and 'No rules for this project yet.' in texts()
        w.project_list.select_row(w.scratch.row)
        w.scratch.show_screen('agent-rules')
        assert 'Open a project to set its rules.' in [item.get_text() for item in iter_labels(w.scratch.screens['agent-rules'])]
        w.scratch.show_screen(None)
        w.project_list.select_row(a.row)
        a.show_screen(None)
        # A Codex hook waiting for approval is answered from a Nocturne dialog.
        stale = n.cli_dir() / 'approvals' / 'stale.json'
        stale.write_text(json.dumps({'id': 'stale', 'cli': 'codex', 'project': str(alpha),
                                     'command': 'old database command', 'expires': time.time() - 1}))
        stale.with_suffix('.answer').write_text('yes')
        orphaned = n.cli_dir() / 'approvals' / 'orphaned.json'
        orphaned.write_text(json.dumps({'id': 'orphaned', 'cli': 'codex', 'project': str(alpha),
                                        'command': 'old session command', 'term': 'previous-window',
                                        'expires': time.time() + 120}))
        prompted = []
        w.confirm = lambda text, **_: prompted.append(text) or False
        w.poll_agent_tools()
        del w.confirm
        assert not stale.exists() and not stale.with_suffix('.answer').exists(), 'Expired approvals must be removed'
        assert not prompted and orphaned.exists(), 'A previous window must not show its approval dialog'
        orphaned.unlink()
        request = n.cli_dir() / 'approvals' / 'check.json'
        request.write_text(json.dumps({'id': 'check', 'cli': 'codex', 'project': str(alpha), 'command': 'npm install', 'title': 'Packages', 'reason': 'r'}))
        w.confirm = lambda text, **_: 'npm install' in text and 'alpha' in text
        w.poll_agent_tools()
        del w.confirm
        assert request.with_suffix('.answer').read_text() == 'yes'
        # A turn that ends in a tab the user is not looking at marks it until it is opened.
        a.select_page(claude.page)
        (n.cli_dir() / 'turns').mkdir(exist_ok=True)
        (n.cli_dir() / 'turns' / first.term_id).write_text('{}')
        (n.cli_dir() / 'turns' / 'closed-session').write_text('{}')
        w.poll_agent_tools()
        assert set(w.turn_marks) == {first.term_id}, 'Turn polling scanned retained markers for closed sessions'
        a.refresh_strip()
        w.sync_group_buttons(a)
        assert first.turn_done and w.group_buttons['agents'].count.get_style_context().has_class('attention'), 'Finished turn not marked'
        assert not any(tool.count.get_visible() for tool in w.group_buttons.values()), 'The rail shows counts; the user asked to hide them'
        assert first.page.tab_dot_label.get_style_context().has_class('attention'), "The finished tab's dot should turn pink"
        a.select_page(first.page)
        assert not first.turn_done
        # Explorer and editor: open, lint (built-in Python check), format JSON, save, reload from disk, unsaved tracking.
        (alpha / 'bad.py').write_text('def f(:\n')
        (alpha / 'data.json').write_text('{"b":1}')
        a.toggle_explorer(True)
        assert a.explorer.find(str(alpha / 'bad.py')) and a.explorer.get_visible() and w.explorer_button is w.group_buttons['files']
        py = a.open_file(str(alpha / 'bad.py'))
        py.lint()
        assert py.problems and py.problems[0]['severity'] == 'error', py.problems
        doc = a.open_file(str(alpha / 'data.json'))
        assert a.open_file(str(alpha / 'data.json')) is doc and doc.term is None and doc not in a.terminals()
        # Read aloud uses the visible selection, falls back to the document, and stops on demand or tab close.
        class FakeSpeech:
            def __init__(self, argv, **options):
                assert argv == ['/test/speech/python', '-m', 'piper', '--model', '/test/voice.onnx'], argv
                assert options['stdin'] == n.subprocess.PIPE and options['start_new_session']
                self.pid = 10000 + len(speech_calls)
                self.input = None
                self.returncode = None
                self.started = n.threading.Event()
                self.finished = n.threading.Event()
                speech_calls.append(self)

            def communicate(self, input):
                self.input = input
                self.started.set()
                self.finished.wait(2)
                if self.returncode is None:
                    self.returncode = 0
                return b'', b''

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15
                self.finished.set()

        speech_calls = []
        original_popen = n.subprocess.Popen
        original_command = n.speech_command
        original_killpg = n.os.killpg
        try:
            n.subprocess.Popen = FakeSpeech
            n.speech_command = lambda: ['/test/speech/python', '-m', 'piper', '--model', '/test/voice.onnx']
            n.os.killpg = lambda pid, sig: next(p for p in speech_calls if p.pid == pid).terminate()
            doc.buffer.select_range(doc.buffer.get_start_iter(), doc.buffer.get_iter_at_offset(4))
            doc.speech_button.clicked()
            assert speech_calls[0].started.wait(1), 'Speech worker did not receive the selection'
            assert doc.speech_button.get_label() == 'Stop reading' and w.speech_editor is doc
            doc.speech_button.clicked()
            assert speech_calls[0].input == b'{"b"' and speech_calls[0].returncode == -15
            assert doc.speech_button.get_label() == 'Read aloud' and w.speech_editor is None
            doc.buffer.place_cursor(doc.buffer.get_start_iter())
            doc.speech_button.clicked()
            assert speech_calls[1].started.wait(1), 'Speech worker did not receive the file'
            assert doc.speech_button.get_label() == 'Stop reading'
            a.close_file_page(doc)
            assert speech_calls[1].input == b'{"b":1}' and speech_calls[1].returncode == -15
            assert w.speech_editor is None
            doc = a.open_file(str(alpha / 'data.json'))
        finally:
            n.subprocess.Popen = original_popen
            n.speech_command = original_command
            n.os.killpg = original_killpg
        doc.replace_text('{"b":1,  "c":[1]}')
        assert a.unsaved() == [doc]
        doc.write()
        assert not a.unsaved() and (alpha / 'data.json').read_text().startswith('{')
        (alpha / 'data.json').write_text('{"from": "disk"}\n')
        doc.check_disk()
        assert doc.text() == '{"from": "disk"}\n', doc.text()
        markdown_path = alpha / 'README.md'
        markdown_path.write_text('# Project guide\n\nRead **this** first.\n\n- One item\n> A note\n\n`code` and [a link](https://example.test).\n')
        markdown = a.open_file(str(markdown_path))
        assert markdown.is_markdown and markdown.preview_button.get_label() == 'Preview'
        markdown.preview_button.set_active(True)
        rendered = markdown.preview_buffer.get_text(markdown.preview_buffer.get_start_iter(), markdown.preview_buffer.get_end_iter(), True)
        assert markdown.preview_mode and markdown.editor_stack.get_visible_child_name() == 'preview'
        assert 'Project guide' in rendered and 'this' in rendered and '• One item' in rendered and 'a link' in rendered, rendered
        assert 'Project guide\n\nRead this first.\n\n• One item' in rendered, repr(rendered)  # One blank line between blocks.
        # Soft-wrapped lines join into one paragraph, and a GFM table becomes a grid of wrapped cells sized to the view.
        markdown.replace_text('Paths are under\nthe site folder.\n\n| # | Step | File |\n| --- | :---: | ---: |\n'
                              '| 1 | Uses `a \\| b` and **bold** | `app.ts` |\n| 2 | Short |\n\nAfter.\n')
        rendered = markdown.preview_buffer.get_text(markdown.preview_buffer.get_start_iter(), markdown.preview_buffer.get_end_iter(), True)
        assert rendered.startswith('Paths are under the site folder.\n') and 'After.' in rendered and '|' not in rendered, repr(rendered)
        assert len(markdown.preview_tables) == 1, markdown.preview_tables
        table = markdown.preview_tables[0]
        assert [[label.get_text() for label in column] for column in table['columns']] == \
            [['#', '1', '2'], ['Step', 'Uses a | b and bold', 'Short'], ['File', 'app.ts', '']], table['columns']
        assert [column[0].get_xalign() for column in table['columns']] == [0.0, 0.5, 1.0]
        assert table['anchor'].get_widgets() and table['anchor'].get_widgets()[0].get_style_context().has_class('md-table')
        while n.Gtk.events_pending():  # Let GTK allocate the preview first, as it has in the app before tables are sized.
            n.Gtk.main_iteration()
        markdown.size_tables()
        assert all(label.get_size_request()[0] > 0 for column in table['columns'] for label in column)
        # Resizing a table re-measures its line, so no stale gap is left above it.
        anchor_at = markdown.preview_buffer.get_iter_at_child_anchor(table['anchor'])
        assert anchor_at.has_tag(markdown.preview_buffer.get_tag_table().lookup('table-line'))
        spoken = markdown.preview_text(*markdown.preview_buffer.get_bounds())
        assert '1, Uses `a | b` and **bold**, `app.ts`' in spoken and 'After.' in spoken, spoken
        original_popen = n.subprocess.Popen
        original_command = n.speech_command
        original_killpg = n.os.killpg
        try:
            n.subprocess.Popen = FakeSpeech
            n.speech_command = lambda: ['/test/speech/python', '-m', 'piper', '--model', '/test/voice.onnx']
            n.os.killpg = lambda pid, sig: next(p for p in speech_calls if p.pid == pid).terminate()
            markdown.speech_button.clicked()
            assert speech_calls[-1].started.wait(1), 'Markdown speech worker did not receive the preview'
            assert b'Project guide' in speech_calls[-1].input and b'**' not in speech_calls[-1].input
            markdown.speech_button.clicked()
        finally:
            n.subprocess.Popen = original_popen
            n.speech_command = original_command
            n.os.killpg = original_killpg
        # The preview reads as prose in the interface font at the system size; its code is in the system monospace font.
        preview_style = markdown.preview_view.get_style_context()
        preview_font = preview_style.get_property('font', preview_style.get_state())
        assert preview_font.get_family().split(',')[0].strip('"') == n.UI_FONT.get_family(), preview_font.to_string()
        assert abs(preview_font.get_size() / n.Pango.SCALE - n.font_points(n.UI_FONT)) < 0.3, preview_font.to_string()
        wrong, _, _ = font_audit([markdown])
        assert not wrong, wrong
        markdown.preview_button.set_active(False)
        assert not markdown.preview_mode
        a.close_file_page(markdown)
        # Drawn initials (git graph and avatars) use the interface font through Pango; no code names a font family itself.
        n.draw_initials(n.cairo.Context(n.cairo.ImageSurface(n.cairo.FORMAT_ARGB32, 24, 24)), 'AK', 12, 12, 9)
        source = Path(n.__file__).read_text()
        assert not re.search(r"select_font_face|family=['\"](?:monospace|sans|serif)|font=['\"](?:Monospace|Sans) \d", source, re.I), \
            'Fonts come from UI_FONT / MONO_FONT, never a family named in code'
        image_path = alpha / 'preview.png'
        sample_image = n.GdkPixbuf.Pixbuf.new(n.GdkPixbuf.Colorspace.RGB, True, 8, 3, 2)
        sample_image.fill(0xd18fb9ff)
        sample_image.savev(str(image_path), 'png', [], [])
        picture = a.open_file(str(image_path))
        assert isinstance(picture, n.ImageViewer) and picture.pixbuf.get_width() == 3 and picture.pixbuf.get_height() == 2
        assert a.open_file(str(image_path)) is picture and a.page_group(picture) == 'files'
        assert str(image_path) in a.view_state()['files']
        a.close_file_page(picture)
        # PDFs open in a read-only viewer: every page, fitted to the width, rendered when it scrolls into view.
        pdf_path = alpha / 'guide.pdf'
        pdf = n.cairo.PDFSurface(str(pdf_path), 200, 300)
        pdf_cr = n.cairo.Context(pdf)
        for shade in (0, 0.5):
            pdf_cr.set_source_rgb(shade, 0, 0)
            pdf_cr.rectangle(20, 20, 160, 100)
            pdf_cr.fill()
            pdf_cr.show_page()
        pdf.finish()
        viewer = a.open_file(str(pdf_path))
        assert isinstance(viewer, n.PdfViewer) and not viewer.error and len(viewer.sizes) == 2, viewer
        assert a.open_file(str(pdf_path)) is viewer and a.page_group(viewer) == 'files' and str(pdf_path) in a.view_state()['files']
        while n.Gtk.events_pending():
            n.Gtk.main_iteration()
        assert viewer.scale > 0 and len(viewer.tops) == 2 and viewer.page_label.get_text() == 'Page 1 of 2', viewer.page_label.get_text()
        page = viewer.page_surface(0)
        pixel = page.get_data()[(int(50 * viewer.scale * viewer.area.get_scale_factor()) * page.get_stride()) +
                                int(50 * viewer.scale * viewer.area.get_scale_factor()) * 4:][:3]
        assert page.get_width() > 1 and bytes(pixel) == b'\x00\x00\x00', bytes(pixel)  # The drawn black box, on white paper.
        fitted = viewer.scale
        viewer.step_zoom(1)
        assert viewer.zoom == 1.25 and abs(viewer.scale - fitted * 1.25) < 0.01 and viewer.zoom_button.get_label() == '125%'
        viewer.set_zoom(1.0)
        assert viewer.zoom_button.get_label() == 'Fit width'
        assert not font_audit([viewer])[0]
        viewer.set_zoom(1.5)  # Queues a relayout, then closes before it runs: the late idle calls must do nothing.
        a.close_file_page(viewer)
        while n.Gtk.events_pending():
            n.Gtk.main_iteration()
        assert viewer not in a.file_pages() and viewer.tops == [] and viewer.restore((1, 0.0)) is False
        broken = alpha / 'broken.pdf'
        broken.write_bytes(b'%PDF-1.4 not really')
        pdf_messages, real_message = [], w.message
        w.message = pdf_messages.append
        try:
            assert a.open_file(str(broken)) is None and pdf_messages and 'Cannot view' in pdf_messages[0], pdf_messages
        finally:
            w.message = real_message
        assert n.is_pdf(str(broken)) and not n.is_pdf(str(image_path))
        # Agent view: header icons pick Explorer (open files), Agents or Terminals, and the tab row shows only that group.
        a.refresh_strip()
        assert list(w.group_buttons) == ['files', 'agents', 'terminals', 'notes'] and a.sub_row.get_parent() is a.tabs_area
        handles = a.strip.get_children()
        assert a.strip_group == 'files' and handles == [py.handle, doc.handle] and w.group_buttons['files'].get_active(), handles
        assert doc.handle.get_child().get_style_context().has_class('active')
        # Title notifications must not rebuild the tab widgets (that would break double-click and inline rename).
        doc.tab_title.set_text('renamed.json')
        a.refresh_strip()
        assert a.strip.get_children() == handles
        doc.tab_title.set_text('data.json')
        for name in ('terminals', 'agents'):
            w.group_buttons[name].set_active(True)
            shown = [p for p in a.pages() if p.handle in a.strip.get_children()]
            assert a.strip_group == name and shown and all(a.page_group(p) == name for p in shown), (name, shown)
            assert [g for g, b in w.group_buttons.items() if b.get_active()] == [name]
        # The Agents group has no side panel (the user removed it: the sidebar already lists the sessions); every agent tab shows.
        assert not a.side.get_visible(), 'The Agents group shows a side panel'
        claude_dir = temp / 'claude' / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(alpha))
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / 'old-one.jsonl').write_text(json.dumps({'type': 'user', 'message': {'content': '<command>x</command>'}}) + '\n'
                                                  + json.dumps({'type': 'user', 'message': {'content': [{'type': 'text', 'text': 'Fix the  login\nbug'}]}}) + '\n')
        (claude_dir / 'named.jsonl').write_text(json.dumps({'type': 'user', 'message': {'content': 'hello'}}) + '\n'
                                                + json.dumps({'type': 'ai-title', 'aiTitle': 'Auto'}) + '\n' + json.dumps({'type': 'custom-title', 'customTitle': 'Payments'}) + '\n')
        rollouts = temp / 'codex' / 'sessions' / '2026' / '01' / '02'
        rollouts.mkdir(parents=True, exist_ok=True)
        (rollouts / 'rollout-a.jsonl').write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'cx1', 'cwd': str(alpha)}}) + '\n' + json.dumps(
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '# AGENTS.md rules'}]}}, separators=(',', ':')) + '\n' + json.dumps(
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Write docs'}]}}, separators=(',', ':')) + '\n')
        (rollouts / 'rollout-b.jsonl').write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'cx2', 'cwd': '/elsewhere'}}) + '\n')
        # A prompt with an attached screenshot starts with image markup in Codex's content array.
        # The actual prompt is a later text block, after injected instructions and environment context.
        image_rollout = rollouts / 'rollout-image.jsonl'
        image_rollout.write_text('\n'.join(json.dumps(item) for item in (
            {'type': 'session_meta', 'payload': {'id': 'cx-image', 'cwd': str(alpha)}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': '# AGENTS.md instructions for project'}]}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': '<environment_context>context</environment_context>'}]}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': '<image name=[Image #1] path="shot.png">'},
                {'type': 'input_image', 'image_url': 'data:image/png;base64,AAAA'},
                {'type': 'input_text', 'text': '</image>'},
                {'type': 'input_text', 'text': 'Explain the alert center flow [Image #1]'}]}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': '<skill>loaded skill</skill>'}]}},
        )) + '\n')
        titles = {h['id']: h['title'] for h in n.agent_history(str(alpha))}
        assert titles.get('old-one') == 'Fix the login bug' and titles.get('named') == 'Payments' and titles.get('cx1') == 'Write docs' and 'cx2' not in titles, titles
        assert titles.get('cx-image') == 'Explain the alert center flow [Image #1]', 'Image-prefixed Codex prompt was lost'
        n.append_jsonl(temp / 'codex/session_index.jsonl', {'id': 'cx-image', 'thread_name': 'Concise CLI title'})
        assert next(h['title'] for h in n.agent_history(str(alpha)) if h['id'] == 'cx-image') == 'Concise CLI title', (
            'Codex conversation name did not take priority over the first prompt')
        first.retitle()
        assert first.page.tab_title.get_text() == 'Codex', first.page.tab_title.get_text()
        a.apply_titles([{'kind': 'codex', 'id': first.session['id'], 'title': 'Explain alert center flow', 'at': time.time()}])
        assert first.page.tab_title.get_text() == 'Explain alert center flow', 'Open tab ignored its recovered conversation title'
        first.retitle()
        assert first.page.tab_title.get_text() == 'Explain alert center flow', 'A later terminal refresh discarded the recovered title'
        a.set_session_name(first, 'Manual title')
        a.apply_titles([{'kind': 'codex', 'id': first.session['id'], 'title': 'Different automatic title', 'at': time.time()}])
        assert first.page.tab_title.get_text() == 'Manual title', 'Automatic title overwrote a manual rename'
        (rollouts / 'rollout-open.jsonl').write_text('\n'.join(json.dumps(item) for item in (
            {'type': 'session_meta', 'payload': {'id': second.session['id'], 'cwd': str(alpha)}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': 'Review the loading flow'}]}},
        )) + '\n')
        background = n.in_background
        try:
            n.in_background = lambda task, done: done(task(), None)
            a.load_titles(force=True)
        finally:
            n.in_background = background
        assert second.page.tab_title.get_text() == 'Review the loading flow', 'Background history load did not rename the open tab'
        assert n.ago(time.time() - 7200) == '2h' and n.ago(time.time()) == 'now'
        agent_tabs = [p for p in a.pages() if a.page_group(p) == 'agents']
        assert len(agent_tabs) > 1 and a.strip.get_children() == [p.handle for p in agent_tabs], 'Every agent tab shows in the strip'
        a.select_page(agent_tabs[-1])
        a.refresh_strip()
        assert a.terminal() is agent_tabs[-1].term and a.strip.get_children() == [p.handle for p in agent_tabs]
        # Agents and Terminals have no tab row (the sidebar lists their sessions); the header's New session pill is the only new-session control.
        assert not a.sub_row.get_visible() and w.header_pill.get_visible() and not a.actions.get_visible()
        w.new_session_menu()
        assert a.header_menu.get_relative_to() is w.header_pill and a.header_menu.get_visible()
        a.header_menu.popdown()
        assert not hasattr(w, 'header_new') and not hasattr(w, 'import_row'), 'one control per job: no second + and no second Import'
        stored_project = next(p for p in w.load_state()['projects'] if p['path'] == str(alpha))
        stored_session = next(r for r in stored_project['sessions'] if r['id'] == agent_tabs[-1].term.session['id'])
        assert stored_session['active_at'] == agent_tabs[-1].term.active_at, 'Opening an agent was not saved to workspace.json'
        # Open sessions are listed by the last explicit open; a background turn marks attention without changing order.
        names = [t.tab_title.get_text() for t in agent_tabs]
        for i, t in enumerate(agent_tabs):
            t.tab_title.set_text(f'agent {i}')

        def open_order():
            return [p.tab_title.get_text() for p in sorted(agent_tabs, key=lambda p: p.term.active_at, reverse=True)]
        assert open_order()[0] == f'agent {len(agent_tabs) - 1}', open_order()
        first_open_at = agent_tabs[0].term.active_at
        w.turn_ended(agent_tabs[0].term.term_id)
        assert agent_tabs[0].term.active_at == first_open_at, 'Background turn changed the last opened time'
        assert open_order()[0] == f'agent {len(agent_tabs) - 1}', open_order()
        assert agent_tabs[0].term.turn_done, 'Background turn did not mark the unread session'
        for t, name in zip(agent_tabs, names):
            t.tab_title.set_text(name)
        w.group_buttons['agents'].set_active(False)
        assert w.group_buttons['agents'].get_active() and not a.side.get_visible(), 'Clicking Agents again opened a panel'
        assert a.strip.get_children() == [p.handle for p in agent_tabs], 'Clicking Agents again hid agent tabs'
        w.group_buttons['terminals'].set_active(True)
        assert not a.side.get_visible(), 'Terminals have no side panel'
        w.group_buttons['agents'].set_active(True)
        # Appearance follows the desktop: Light tones every palette color and restyles what is open; fonts come from the system.
        term = a.terminals()[0]
        assert term.get_font().to_string() == n.MONO_FONT.to_string(), 'Terminals use the system monospace font'
        os.environ['NOCTURNE_APPEARANCE'] = 'light'
        app.apply_appearance()
        assert n.LIGHT and n.tone('#09090b') == '#ffffff' and n.tone('#ef819533') == '#dc262633' and n.tone('#3fb6e8') == '#3fb6e8'
        css = n.themed_css().decode()
        assert not any(key in css for key in ('#09090b', '#0c0c0e', '#0e0e10', '#18181c')), 'The white CSS keeps dark colors'
        assert all(e.buffer.get_style_scheme().get_id() == 'nocturne-light' for e in a.editors()) and a.editors()
        assert n.icon_pixbuf('home', 16).get_width() == 16
        # Text symbols that stood in for icons are drawn icons (Lucide style, like shadcn/ui); a label keeps working as a label.
        assert n.glyph_split('✦ Draft') == ('✦', 'Draft') and n.glyph_split('↑3') == ('↑', '3') and n.glyph_split('a ✦') == (None, 'a ✦')
        glyph_label = n.g_label('✓ Done', 'ok')
        assert isinstance(glyph_label, n.GlyphLabel) and glyph_label.get_text() == 'Done' and glyph_label.glyph_image is not None
        glyph_label.set_text('Plain')
        assert glyph_label.glyph_image is None and glyph_label.get_text() == 'Plain'
        assert all((n.ASSETS / 'icons' / f'{name}.svg').exists() for name in n.GLYPH_ICONS.values()), 'Every symbol has its icon'
        os.environ['NOCTURNE_APPEARANCE'] = 'dark'  # The dark variant is only reachable through this override.
        app.apply_appearance()
        assert not n.LIGHT and n.tone('#09090b') == '#1e1e1e' and n.tone('#3fb6e8') == '#3fb6e8' and all(e.buffer.get_style_scheme().get_id() == 'nocturne-dark' for e in a.editors())
        os.environ['NOCTURNE_APPEARANCE'] = 'light'
        app.apply_appearance()
        assert n.LIGHT
        saved_fonts = n.UI_FONT, n.MONO_FONT
        n.UI_FONT, n.MONO_FONT = n.Pango.FontDescription.from_string('Cantarell 22'), n.Pango.FontDescription.from_string('Fira Code 14')
        css = n.themed_css().decode()
        assert 'font-size: 22pt' in css and 'font-family: "Fira Code", monospace' in css and 'font-size: 14pt' in css, 'CSS should follow the system fonts'
        # Every size is relative to the system font: no fixed pixels, 13px body = the system size, captions at least 80% of it.
        assert not re.search(r'font-size:\s*[\d.]+px', css), 'No font size stays in fixed pixels'
        sizes = [float(v) for v in re.findall(r'font-size:\s*([\d.]+)pt', css)]
        assert min(v for v in sizes if v >= 22 * 9 / 13 - 0.5) >= 22 * n.SMALLEST_TEXT - 0.25, sorted(set(sizes))
        n.UI_FONT, n.MONO_FONT = saved_fonts
        w.group_buttons['files'].set_active(True)
        assert a.strip_group == 'files' and a.explorer.get_visible()
        w.group_buttons['files'].set_active(False)  # Clicking Explorer again hides the tree but keeps the files shown.
        assert not a.explorer_open and a.strip_group == 'files' and w.group_buttons['files'].get_active()
        a.toggle_explorer(True)
        a.select_page(doc)
        assert a.editor() is doc
        a.show_group('terminals')
        assert a.editor() is None and a.active_group == 'terminals'
        a.show_group('files')
        assert a.editor() is doc, 'Explorer group should return to the last file used'
        a.select_page(py)
        a.show_group('agents')
        assert a.terminal().kind in ('claude', 'codex') and a.active_group == 'agents'
        a.show_group('files')
        assert a.editor() is py and a.content.get_visible_child_name() == 'pages'
        # Notes: a group after Terminals with a list like the sessions panel; text saves itself, outside the project.
        assert n.split_note('# Plan\n\nship it') == ('Plan', 'ship it') and n.split_note('just text') == ('', 'just text')
        assert n.join_note(' Plan ', 'ship it') == '# Plan\n\nship it' and n.note_name('', '\n  first line\nsecond') == 'first line'
        w.group_buttons['notes'].set_active(True)
        assert a.strip_group == 'notes' and a.side.get_visible() and a.side.get_visible_child() is a.notes_panel
        assert a.content.get_visible_child_name() == 'none' and not a.actions.get_visible(), 'Notes open from their list, not the + menu'
        note = a.new_note('line one\nline two')
        assert a.note() is note and a.page_group(note) == 'notes' and note.term is None and note.title.get_text() == 'line one'
        note.title_entry.set_text('Snippets')
        note.save()
        saved_note = Path(note.path)
        assert saved_note.read_text() == '# Snippets\n\nline one\nline two' and saved_note.parent == n.notes_dir(a.project)
        assert not saved_note.is_relative_to(alpha), 'Notes never go inside the project'
        a.refresh_strip()
        assert a.strip.get_children() == [note.handle] and note.title.get_text() == 'Snippets' and a.view_state()['notes'] == [note.path]
        texts = [l.get_text() for l in iter_labels(a.notes_panel.list)]
        assert 'Snippets' in texts and 'OPEN  ·  1' in texts, texts
        saved_note.write_text('# Snippets\n\nedited elsewhere')
        note.check_disk()
        assert note.body() == 'edited elsewhere' and not note.dirty, 'A clean note follows its file'
        a.close_note(note)
        a.notes_panel.render()
        texts = [l.get_text() for l in iter_labels(a.notes_panel.list)]
        assert 'Snippets' in texts and 'NOTES  ·  1' in texts and 'OPEN  ·  0' in texts, texts
        a.notes_panel.search.set_text('ELSEWHERE')
        assert 'Snippets' in [l.get_text() for l in iter_labels(a.notes_panel.list)], 'Search looks inside notes'
        a.notes_panel.search.set_text('nothing like it')
        assert 'Snippets' not in [l.get_text() for l in iter_labels(a.notes_panel.list)]
        a.notes_panel.search.set_text('')
        reopened = a.open_note(str(saved_note))
        assert reopened.title_entry.get_text() == 'Snippets' and reopened.body() == 'edited elsewhere'
        empty = a.new_note()
        assert empty.path != reopened.path
        a.close_note(empty)
        assert not os.path.exists(empty.path), 'An empty note leaves no file'
        w.group_buttons['notes'].set_active(False)
        assert w.group_buttons['notes'].get_active() and not a.side.get_visible(), 'Clicking Notes again hides the list'
        w.group_buttons['notes'].set_active(False)
        assert a.side.get_visible_child() is a.notes_panel and a.side.get_visible()
        a.close_note(reopened)
        # Renaming an agent from its ▾ asks for the name; cancelling keeps the old one.
        a.show_group('agents')
        agent = a.terminal()
        ask = w.ask_text
        w.ask_text = lambda *_: '  login flow  '
        rename_mapped = agent.page.handle.get_mapped
        agent.page.handle.get_mapped = lambda: False  # Off screen, rename asks for the name.
        a.rename_session(agent)
        agent.page.handle.get_mapped = rename_mapped
        assert agent.session['name'] == 'login flow' and agent.page.tab_title.get_text() == 'login flow'
        w.ask_text = lambda *_: None
        a.rename_session(agent)
        assert agent.session['name'] == 'login flow', 'Cancel should keep the old name'
        w.ask_text = ask
        assert {r['name'] for r in json.loads(n.STORE.read_text())['projects'][0]['sessions']} >= {'login flow'}
        b = w.workspaces[str(beta)]
        b.show_group('files')
        assert b.content.get_visible_child_name() == 'none' and b.active_group == 'files', 'An empty group should show its empty page'
        b.show_group('terminals')
        assert b.content.get_visible_child_name() == 'pages' and b.terminal().kind == 'shell'
        a.close_editor(py)
        assert [e.path for e in a.editors()] == [str(alpha / 'data.json')] and a.view_state()['files'] == [str(alpha / 'data.json')]
        a.close_editor(doc)
        a.toggle_explorer(False)
        # Per-file change counts against HEAD, including untracked files and names with spaces.
        repo = temp / 'repo'
        repo.mkdir()
        git = lambda *args: n.subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True, capture_output=True)
        git('init', '-q')
        (repo / 'a b.txt').write_text('1\n2\n3\n')
        git('add', '.')
        git('commit', '-qm', 'init')
        (repo / 'a b.txt').write_text('1\nx\n')
        (repo / 'new.txt').write_text('n\nm\n')
        changes = {c['path']: (c['status'], c['added'], c['deleted']) for c in n.git_changes(str(repo))}
        assert changes == {'a b.txt': ('M', 1, 2), 'new.txt': ('?', 2, 0)}, changes
        assert '+x' in n.git_file_diff(str(repo), {'path': 'a b.txt', 'old': None, 'status': 'M'})
        # A branch that was never pushed counts its commits that aren't on any remote, so the dock offers Publish.
        origin = temp / 'origin.git'
        n.subprocess.run(['git', 'init', '-q', '--bare', str(origin)], check=True, capture_output=True)
        git('checkout', '-q', '.')
        (repo / 'new.txt').unlink()
        git('remote', 'add', 'origin', str(origin))
        git('push', '-q', 'origin', 'HEAD')
        git('fetch', '-q', 'origin')
        git('checkout', '-qb', 'unpushed')
        (repo / 'a b.txt').write_text('1\n2\n3\n4\n')
        git('commit', '-qam', 'work')
        status = n.repo_status(str(repo))
        assert status['unpublished'] and status['ahead'] == 1, status
        # A protected-branch explanation must wrap inside the same narrow Git rail.
        dock = n.ChangesScreen(a, 'changes')
        dock.status, dock.branch = status, n.branch_state(str(repo))
        original_tools = n.agent_tools()
        n.save_agent_tools(dict(original_tools, protected_branches=['unpushed']))
        protected_box = dock.commit_box([], [])
        warning = next(item for item in iter_labels(protected_box) if 'Commit and push are blocked here' in item.get_text())
        assert warning.get_max_width_chars() == 34 and protected_box.get_preferred_width()[1] <= 360, protected_box.get_preferred_width()
        protected_box.destroy()
        n.save_agent_tools(original_tools)
        # Linked worktrees are one repository. The picker shows only its selected checkout,
        # and the checkout form does not offer a branch already open in the other worktree.
        second = temp / 'repo-feature'
        git('worktree', 'add', '-q', '-b', 'feature/open', str(second))
        other_repo = temp / 'other-repo'
        other_repo.mkdir()
        n.subprocess.run(['git', '-C', str(other_repo), 'init', '-q'], check=True, capture_output=True)
        summaries = [n.repo_summary(str(path)) for path in (repo, second, other_repo)]
        assert summaries[0]['common'] == summaries[1]['common'] != summaries[2]['common'], summaries
        assert summaries[0]['name'] == 'repo' and summaries[1]['name'] == 'repo-feature' \
            and summaries[1]['branch'] == 'feature/open', summaries
        dock.repos, dock.root = summaries, str(second)
        chooser = dock.repo_switcher()
        assert [(option[0], option[1]) for option in chooser.options] == [
            (summaries[0]['common'], 'repo-feature'), (summaries[2]['common'], 'other-repo')], chooser.options
        selected_roots = []
        dock.refresh = lambda rescan=False: selected_roots.append((dock.root, rescan))
        dock.checkout_by_repo[summaries[0]['common']] = str(second)
        dock.root = str(other_repo)
        chooser = dock.repo_switcher()
        assert chooser.options[0][1] == 'repo-feature', 'The picker forgot the selected worktree after switching repositories'
        dock.select_repo(summaries[0]['common'])
        assert dock.root == str(second), 'Returning to a repository must restore its selected checkout'
        assert selected_roots == [(str(second), False)], selected_roots
        dock.checkout_by_repo.clear()
        dock.root = str(repo)
        chooser = dock.repo_switcher()
        assert [(option[0], option[1]) for option in chooser.options] == [
            (summaries[0]['common'], 'repo'), (summaries[2]['common'], 'other-repo')], chooser.options
        selected_roots.clear()
        dock.root = str(other_repo)
        dock.select_repo(summaries[0]['common'])
        assert selected_roots == [(str(repo), False)], 'Selecting a repository should open its main checkout'
        refs = n.git_refs(str(repo))
        assert refs['worktrees']['feature/open'] == str(second) and refs['worktrees']['unpushed'] == str(repo), refs
        blocked = []
        dock.window.message = blocked.append
        dock.stream_sync = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('A branch already active in another worktree must not be checked out'))
        dock.checkout('feature/open')
        assert blocked and 'already open' in blocked[0] and str(second) in blocked[0], blocked
        dock.root = str(repo)
        form = n.g_box(True, 0)
        dock.checkout_form(form, refs)
        def buttons(widget):
            if isinstance(widget, n.Gtk.Button):
                yield widget
            if isinstance(widget, n.Gtk.Container):
                for child in widget.get_children():
                    yield from buttons(child)
        branch_names = [label.get_text() for item in buttons(form) if item.get_style_context().has_class('branch-row')
                        for label in iter_labels(item)]
        assert 'unpushed' in branch_names and 'feature/open' not in branch_names, branch_names
        thread_card = dock.request_row({'number': 42, 'title': 'Review me', 'author': 'reviewer', 'head': 'topic', 'base': 'main',
                                        'draft': False, 'updated': '', 'url': 'https://github.com/o/r/pull/42',
                                        'unresolved_threads': 2, 'mergeability': 'CONFLICTING'}, False, False)
        assert any(label.get_text() == '2 unresolved' for label in iter_labels(thread_card)), 'PR rows must show unresolved thread counts'
        assert any(label.get_text() == 'merge conflict' for label in iter_labels(thread_card)), 'PR rows must expose GitHub merge conflicts'
        thread_card.destroy()
        dock.prs['expanded'] = 42
        dock.prs['thread_data'][42] = {'reviews': [{'author': 'manar246', 'body': 'Task review V2: PASS\n\nI do not merge yet because backend has conflicts.',
                                                   'state': 'CHANGES_REQUESTED', 'submitted_at': ''}],
                                        'threads': [{'id': 'thread-id', 'path': 'src/fix.py', 'line': 12,
                                                     'comments': {'nodes': [{'author': {'login': 'reviewer'},
                                                                             'body': 'Please fix and add a test.', 'createdAt': ''}]}}]}
        thread_card = dock.request_row({'number': 42, 'title': 'Review me', 'author': 'reviewer', 'head': 'topic', 'base': 'main',
                                        'draft': False, 'updated': '', 'url': 'https://github.com/o/r/pull/42',
                                        'unresolved_threads': 2, 'mergeability': 'CONFLICTING'}, False, False)
        expanded_text = [label.get_text() for label in iter_labels(thread_card)]
        assert ('Task review V2: PASS' in expanded_text and 'REVIEWS' in expanded_text and 'UNRESOLVED THREADS' in expanded_text and
                'Please fix and add a test.' in expanded_text and 'Fix with AI' in expanded_text and
                'Fix this comment with AI' in expanded_text and 'Fix whole thread with AI' in expanded_text and
                'merge conflict' in expanded_text), expanded_text
        # Reviews and threads are an accordion: the newest review starts open, a header click folds it in place.
        heads = [b for b in buttons(thread_card) if b.get_style_context().has_class('accordion-head')]
        panels = [w for w in iter_widgets(thread_card) if w.get_style_context().has_class('accordion-body')]
        assert len(heads) == 2 and len(panels) == 2, (heads, panels)
        assert [panel.get_visible() for panel in panels] == [True, False], 'Only the newest review starts open'
        heads[1].clicked()
        heads[0].clicked()
        assert [panel.get_visible() for panel in panels] == [False, True], 'A header click folds its item in place'
        assert dock.prs['open_items'][42] == {'thread:0'}, dock.prs['open_items']
        thread_card.destroy()
        dock.prs['open_items'].pop(42)
        # Review bodies are GitHub Markdown: rendered, never shown as raw syntax, and a markup slip keeps the text.
        review_md = ('<!-- task-review V2 -->\n## Task review V2: BLOCK\n\nHead: `68e65af9`. **Fixed** since [V1](https://x.test/1)\n\n'
                     '1. `precompute.ts`: no raw SQL <here> & there\n- item\n\n```\ncode < 1\n```')
        markup = n.md_markup(review_md)
        n.Pango.parse_markup(re.sub(r'</?a\b[^>]*>', '', markup), -1, '\0')
        assert '<a href="https://x.test/1">V1</a>' in markup, markup
        assert 'task-review' not in markup and '##' not in markup and '**' not in markup and '`' not in markup, markup
        assert '&lt;here&gt; &amp; there' in markup and 'code &lt; 1' in markup and '<b>Fixed</b>' in markup, markup
        assert n.md_summary(review_md) == 'Task review V2: BLOCK', n.md_summary(review_md)
        assert n.md_summary('<!-- only -->') == '(empty comment)'
        body_label = n.md_label(review_md)
        assert body_label.get_use_markup() and body_label.get_text().startswith('Task review V2: BLOCK') and 'precompute.ts' in body_label.get_text(), body_label.get_text()
        body_label.destroy()
        # Fonts follow the desktop: its interface font for every surface, and review text at the desktop's own size.
        themed = n.themed_css().decode()
        assert f'window, popover, menu, tooltip {{ font-family: "{n.UI_FONT.get_family()}", sans-serif; }}' in themed, themed[:200]
        assert not re.search(r'label\.review-(body|summary|author) \{[^}]*font-size', themed), 'Review text keeps the system size'
        # A PR fix can start from a different selected branch; the picker explains its isolated workspace.
        saved_models, saved_model = n.draft_models, dock.draft_model
        old_message = dock.window.message
        fix_messages = []
        n.draft_models = lambda: [('codex:', 'Codex · default model', '')]
        dock.draft_model = lambda: 'codex:'
        dock.window.message = fix_messages.append
        try:
            review_request = {'number': 42, 'head': 'topic', 'head_sha': 'a' * 40}
            dock.ask_ai_review_fix(review_request,
                                   {'kind': 'review', 'comment': 'Please add coverage.', 'author': 'reviewer'})
            modal_text = [label.get_text() for label in iter_labels(dock.modal[1])]
            assert not fix_messages and any('persistent, isolated worktree' in text for text in modal_text), (fix_messages, modal_text)
            assert any('selected checkout stays untouched' in text for text in modal_text), modal_text
            dock.close_modal()
            saved_background, saved_prepare, saved_launch = n.in_background, n.prepare_review_fix_worktree, dock.launch_ai_review_cli
            def immediate_background(work, done):
                try:
                    result, error = work(), None
                except Exception as exc:
                    result, error = None, exc
                done(result, error)
            n.in_background = immediate_background
            n.prepare_review_fix_worktree = lambda *_: str(repo)
            dock.launch_ai_review_cli = lambda *_: None
            dock.start_ai_review_fix(review_request, {'kind': 'review', 'comment': 'Please add coverage.', 'author': 'reviewer'},
                                    'codex:', 'topic')
            ai_modal_text = [label.get_text() for label in iter_labels(dock.modal[1])]
            # A dialog's sentences (status, explanations) are the system font at the system size; only paths are monospace.
            while n.Gtk.events_pending():
                n.Gtk.main_iteration()
            base = n.font_points(n.UI_FONT)
            for label in iter_labels(dock.modal[1]):
                context = label.get_style_context()
                font = context.get_property('font', context.get_state())
                if ' ' in label.get_text() and not {'mono', 'branch-chip'} & set(context.list_classes()):
                    assert font.get_family() == n.UI_FONT.get_family() and font.get_size() / n.Pango.SCALE >= base - 0.01, \
                        (label.get_text(), font.to_string())
            assert not font_audit([dock.modal[1]])[0]
            assert '×' in ai_modal_text and 'Cancel' not in ai_modal_text and 'Close' not in ai_modal_text, ai_modal_text
            assert len(dock.modal_head_tail.get_children()) == 1, dock.modal_head_tail.get_children()
            # A fix applied directly to the PR description leaves no local file change, but still needs confirmation to reply.
            state = dock.prs['ai']
            state['request']['head_sha'] = (n.git_out(str(repo), 'rev-parse', 'HEAD') or '').strip()
            state['marker'] = temp / 'review-turn-finished'
            state['marker'].write_text('done')
            state['marker_at'] = 0
            dock.prs['expanded'] = 42
            refreshes = []
            saved_retry, saved_force = dock.retry_threads, dock.force_requests
            dock.retry_threads = lambda number: refreshes.append(('threads', number))
            dock.force_requests = lambda: refreshes.append(('requests',))
            try:
                assert dock.poll_ai_review(state) is True
                os.utime(state['marker'], (state['marker_at'] + 2, state['marker_at'] + 2))
                assert dock.poll_ai_review(state) is True, 'A follow-up turn must still be watched'
                no_file_change_text = [label.get_text() for label in iter_labels(dock.modal[1])]
                assert any('No worktree files changed' in text for text in no_file_change_text), no_file_change_text
                assert sum('I applied the fix · reply on PR' in text for text in no_file_change_text) == 1, no_file_change_text
                (repo / 'a b.txt').write_text('1\n2\n3\n4 \n')  # A tracked change that fails git diff --check.
                try:
                    os.utime(state['marker'], (state['marker_at'] + 2, state['marker_at'] + 2))
                    assert dock.poll_ai_review(state) is True
                    failed_diff_text = [label.get_text() for label in iter_labels(dock.modal[1])]
                    assert any('did not pass git diff --check' in text for text in failed_diff_text), failed_diff_text
                    assert sum('I applied the fix · reply on PR' in text for text in failed_diff_text) == 1, failed_diff_text
                finally:
                    git('checkout', '-q', '--', 'a b.txt')
            finally:
                dock.retry_threads, dock.force_requests = saved_retry, saved_force
            assert refreshes == [('threads', 42), ('requests',)] * 3, refreshes
            dock.prs['ai'] = None
            assert dock.poll_ai_review(state) is False, 'Closing the modal must stop watching the terminal'
            dock.close_modal()
            n.in_background, n.prepare_review_fix_worktree, dock.launch_ai_review_cli = saved_background, saved_prepare, saved_launch
        finally:
            dock.close_modal()
            n.draft_models, dock.draft_model = saved_models, saved_model
            dock.window.message = old_message
        dock.prs['thread_data'][44] = {'reviews': [{'author': 'reviewer', 'body': 'No conflict in this approval.',
                                                    'state': 'APPROVED', 'submitted_at': ''}], 'threads': []}
        dock.prs['expanded'] = 44
        review_only = dock.review_thread_list({'number': 44})
        review_text = [label.get_text() for label in iter_labels(review_only)]
        assert 'No conflict in this approval.' in review_text and 'No unresolved inline review threads.' in review_text, review_text
        assert 'Fix with AI' not in review_text and 'Approved: nothing to fix.' in review_text, 'A resolved review offers no AI fix'
        review_only.destroy()
        dock.prs['expanded'] = None
        thread_card = dock.request_row({'number': 43, 'title': 'Resolved', 'author': 'reviewer', 'head': 'topic', 'base': 'main',
                                        'draft': False, 'updated': '', 'url': 'https://github.com/o/r/pull/43',
                                        'unresolved_threads': 0}, False, False)
        assert any(label.get_text() == 'threads clear' for label in iter_labels(thread_card)), 'PR rows must show resolved thread status'
        thread_card.destroy()
        form.destroy()
        dock.destroy()
        # After a push the flow links the forge's own "new pull request" page; a local remote has none to offer.
        alias_repo = temp / 'repo-alias'
        alias_repo.mkdir()
        n.subprocess.run(['git', '-C', str(alias_repo), 'init', '-q'], check=True, capture_output=True)
        n.subprocess.run(['git', '-C', str(alias_repo), 'remote', 'add', 'origin',
                          'git@github-work:dftech-dev/spndx-frontend.git'], check=True, capture_output=True)
        original_ssh_hostname = n.ssh_hostname
        n.ssh_hostname = lambda root, host: 'github.com' if host == 'github-work' else host
        try:
            alias_remote = n.origin_repo(str(alias_repo))
        finally:
            n.ssh_hostname = original_ssh_hostname
        assert alias_remote['host'] == 'github.com' and alias_remote['ssh_host'] == 'github-work', alias_remote
        assert n.github_api_root(alias_remote['host']) == 'https://api.github.com'
        original_forge_credentials, original_github_request = n.forge_credentials, n.github_request
        original_ssh_hostname = n.ssh_hostname
        seen_hosts, graphql_pages = [], 0
        n.ssh_hostname = lambda root, host: 'github.com' if host == 'github-work' else host
        n.forge_credentials = lambda root, host: [{'id': 'cli:test', 'login': 'test', 'source': 'cli', 'token': 'test-token'}]
        def mock_github_request(host, token, method, path, body=None):
            nonlocal graphql_pages
            seen_hosts.append(host)
            if path.startswith('/repos/'):
                return 200, [
                    {'number': 7, 'title': 'Needs work', 'user': {'login': 'reviewer'}, 'head': {'ref': 'topic'},
                     'base': {'ref': 'main'}, 'html_url': 'https://github.com/o/r/pull/7', 'draft': False, 'updated_at': ''},
                    {'number': 8, 'title': 'Looks good', 'user': {'login': 'reviewer'}, 'head': {'ref': 'topic'},
                     'base': {'ref': 'main'}, 'html_url': 'https://github.com/o/r/pull/8', 'draft': False, 'updated_at': ''}]
            assert path == '/graphql' and method == 'POST' and token == 'test-token'
            graphql_pages += 1
            if graphql_pages == 1:
                return 200, {'data': {'repository': {
                    'pr_7': {'mergeable': 'CONFLICTING', 'reviewThreads': {'nodes': [{'isResolved': False}], 'pageInfo': {'hasNextPage': True, 'endCursor': 'next'}}},
                    'pr_8': {'mergeable': 'MERGEABLE', 'reviewThreads': {'nodes': [{'isResolved': True}], 'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}}
            return 200, {'data': {'repository': {
                'pr_7': {'mergeable': 'CONFLICTING', 'reviewThreads': {'nodes': [{'isResolved': True}], 'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}}
        n.github_request = mock_github_request
        try:
            thread_result = n.pull_requests(str(alias_repo))
        finally:
            n.ssh_hostname = original_ssh_hostname
            n.forge_credentials, n.github_request = original_forge_credentials, original_github_request
        assert thread_result['status'] == 'ok' and thread_result['requests'][0]['unresolved_threads'] == 1, thread_result
        assert thread_result['requests'][0]['mergeability'] == 'CONFLICTING', thread_result
        assert thread_result['requests'][1]['unresolved_threads'] == 0 and thread_result['requests'][1]['mergeability'] == 'MERGEABLE' and graphql_pages == 2, thread_result
        assert set(seen_hosts) == {'github.com'}, seen_hosts
        printed = "remote: Create a pull request for 'unpushed' on GitHub by visiting:\nremote:      https://github.com/o/r/pull/new/unpushed\n"
        assert n.pull_link(str(repo), 'unpushed', printed) == 'https://github.com/o/r/pull/new/unpushed'
        assert n.pull_link(str(repo), 'unpushed', '') is None
        assert n.LOG_PATH is None  # Tests never write to the user's app log.
        # Terminal view tab names and branch pills.
        assert n.shell_title('akrizu@host:~/Documents/site', '/') == 'site' and n.shell_title('akrizu@host:~', '/') == '~'
        assert n.shell_title('vim notes.md', '/') == 'vim notes.md' and n.shell_title('', str(Path.home())) == '~'
        assert n.git_head(str(repo / 'a b.txt')) == 'unpushed' and n.git_head('/') is None
        # Every font in the app is the desktop's: open every screen and group, then measure what each text widget renders with.
        for name in ('changes', 'agent-tools', 'agent-rules', 'gateway', None):
            a.show_screen(name)
        for group, _ in n.TAB_GROUPS:
            a.show_group(group)
        a.toggle_explorer(True)
        while n.Gtk.events_pending():
            n.Gtk.main_iteration()
        wrong, small, checked = font_audit(n.Gtk.Window.list_toplevels())
        assert checked > 200 and not wrong and not small, (checked, sorted(set(wrong))[:20], sorted(set(small))[:20])
        b = w.workspaces[str(beta)]
        b.remove_session(w.shell_b)
        assert len(b.terminals()) == 1
        window = w.get_window()
        pixbuf = n.Gdk.pixbuf_get_from_window(window, 0, 0, w.get_allocated_width(), w.get_allocated_height())
        if pixbuf:
            pixbuf.savev(str(Path(__file__).with_name('preview.png')), 'png', [], [])
    except Exception as e:
        errors.append(repr(e) + "\n" + __import__("traceback").format_exc(limit=-2))
    w.closing = True
    w.destroy()
    n.Gtk.main_quit()
    return False

n.GLib.timeout_add(500, verify)
n.Gtk.main()
if errors:
    raise SystemExit('; '.join(errors))
print('PASS: Session start loads nothing; impact check before edits (tree-sitter, built-in fallback), reports after a compact and at turn end, Skills screen (only Nocturne skills, examples once), launch flags, Codex skill links, hook guards and rules, impact check, report upkeep, Codex approvals, turn-end marks), group tabs and stable session-list rows, renaming agents renames their Claude / Codex sessions, groups (Agents, Terminals, Notes, Explorer), Home by default and Home shortcut, Explorer and editor (lint, format, save, reload), Git screens, per-file change counts and diffs, project import, projects open empty, named sessions saved and resumed (Claude ids, Codex rollout matching), per-project terminal isolation, real PTY output, persistence')
