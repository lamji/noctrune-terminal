"""Checks for the header's Chat / CLI switch and the chat view of an agent tab, in a window of its own.

A fake Claude CLI runs in a real terminal (VTE) and writes its conversation file as Claude does; the chat view reads that
file, a message typed in the chat reaches the CLI through ChromeBridge.send(), and an approval menu on the CLI's screen
shows as option buttons that press the option's keys. Run it on an isolated display only (check.py starts it as a
process of its own; set CHAT_SHOTS=<folder> to also save screenshots). It never touches the real conversation folders.
"""
import os, sys, time, json, tempfile, shlex
from pathlib import Path

SHOTS = os.environ.get('CHAT_SHOTS')
temp = Path(tempfile.mkdtemp())
os.environ['CLAUDE_CONFIG_DIR'] = str(temp / 'claude')
os.environ['CODEX_HOME'] = str(temp / 'codex')
os.environ['XDG_STATE_HOME'] = str(temp / 'state')
os.environ['NOCTURNE_APPEARANCE'] = 'dark'  # check.py leaves 'light' in its environment; the appearance case below removes this pin.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nocturne as n
from gi.repository import GObject

n.STORE = temp / 'workspace.json'
n.tools_path().write_text('{"hooks": {"scope-lock": false, "close-audit": false}}')
(temp / 'proj').mkdir()

SID = 'chat-real-1'
transcript = temp / 'claude' / 'projects' / 'x' / f'{SID}.jsonl'
transcript.parent.mkdir(parents=True)


def user(text):
    return {'type': 'user', 'message': {'role': 'user', 'content': text}}


def assistant(*blocks):
    return {'type': 'assistant', 'message': {'role': 'assistant', 'content': list(blocks)}}


def text(t):
    return {'type': 'text', 'text': t}


def tool(name, **args):
    return {'type': 'tool_use', 'name': name, 'input': args}


transcript.write_text(''.join(json.dumps(r) + '\n' for r in [
    user('fix the navbar'),
    assistant(text('Looking at it.'), tool('Read', file_path='src/Nav.tsx'), tool('Edit', file_path='src/Nav.tsx')),
    assistant(text('Fixed it.\n\n- sticky header\n- **bold** point')),
]))

fake = temp / 'fake_claude.py'
fake.write_text('''
import sys, json
path = sys.argv[1]
def write(*records):
    with open(path, 'a') as handle:
        handle.write(''.join(json.dumps(r) + '\\n' for r in records))
def user(t): return {'type': 'user', 'message': {'role': 'user', 'content': t}}
def say(t): return {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': t}]}}
import os, pathlib
marker = pathlib.Path(os.environ['NOCTURNE_CLI_DIR']) / 'prompts' / os.environ['NOCTURNE_TERM_ID']
marker.parent.mkdir(parents=True, exist_ok=True)
print('ready', flush=True)
while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.rstrip('\\n')
    if line:
        marker.write_text('x')  # What Claude's prompt hook does when a prompt goes in.
    if line == 'askdrop':
        write(user(line))
        menu = ' Do you want to proceed?\\n \\u276f 1. Yes\\n   2. No\\n\\n Esc to cancel'
        print(menu, flush=True)
        sys.stdin.readline()  # Claude Code drops the keys that reach a dialog it has just drawn: the first press does nothing.
        print('\\x1b[2J\\x1b[3J\\x1b[H' + menu, flush=True)  # And redraws the same dialog in place.
        reply = sys.stdin.readline()
        write(say('Took it: ' + ('down' if '[B' in reply else 'enter')))
        print('\\x1b[2J\\x1b[3J\\x1b[H' + 'back at the prompt', flush=True)
    elif line == 'ask':
        write(user(line))
        print(' Do you want to proceed?\\n \\u276f 1. Yes\\n   2. No\\n\\n Esc to cancel', flush=True)
        reply = sys.stdin.readline()
        write(say('You pressed ' + ('down' if '[B' in reply else 'enter')))
        print('\\x1b[2J\\x1b[3J\\x1b[H' + 'back at the prompt', flush=True)
    else:
        write(user(line), say('Done: ' + line))
''')

app = n.App()
app.register(None)
app.activate()
w = app.get_windows()[0]
ctx = n.GLib.MainContext.default()


def pump_until(until, seconds=8.0):
    end = time.time() + seconds
    while not until() and time.time() < end:
        while ctx.iteration(False):
            pass
        time.sleep(0.01)
    return until()


def walk(widget):
    yield widget
    if isinstance(widget, n.Gtk.Container):
        for child in widget.get_children():
            yield from walk(child)


def iter_labels(widget):
    return (w for w in walk(widget) if isinstance(w, n.Gtk.Label))


def settle(seconds=0.5):
    pump_until(lambda: False, seconds)


a = w.scratch
command = shlex.join(['python3', str(fake), str(transcript)])
assert w.chat_view_on(), 'the chat is the default view until the user picks the CLI'
w.set_chat_view(True)
term = a.new_session('claude', record={'kind': 'claude', 'name': 'chat', 'id': SID}, command=command, requires='python3')
assert pump_until(lambda: term.ready and getattr(term, 'output_at', 0) > term.spawned_at), 'fake CLI did not start'
chat = term.page.chat
assert chat is not None and chat.get_visible(), 'chat should be on'
assert not term.get_sensitive() and not term.page.scrollbar.get_visible(), 'terminal hidden under the chat'
assert w.view_buttons[True].get_active() and not w.view_buttons[False].get_active()
assert w.view_switch.get_mapped(), 'switch shown in the header'

assert pump_until(lambda: len(chat.items) == 4, 6), chat.items
kinds = [i[0] for i in chat.items]
assert kinds == ['user', 'assistant', 'steps', 'assistant'], kinds
assert [s[0] for s in chat.items[2][1]] == ['Read src/Nav.tsx', 'Edit src/Nav.tsx'], chat.items[2]
print('items', kinds, flush=True)
settle(0.6)
assert chat.pages.get_visible_child_name() == 'chat'


def shot(name):
    if SHOTS:
        window = w.get_window()
        pixbuf = n.Gdk.pixbuf_get_from_window(window, 0, 0, window.get_width(), window.get_height())
        pixbuf.savev(str(Path(SHOTS) / name), 'png', [], [])


shot('chat-1.png')

# Send from the chat box: the CLI gets the text and its file grows.
chat.buffer.set_text('add a login page')
assert chat.send_button.get_sensitive() and not chat.placeholder.get_visible()
chat.send()
assert chat.pending_rows, 'the message shows at once'
assert pump_until(lambda: ('user', 'add a login page') in chat.items and ('assistant', 'Done: add a login page') in chat.items, 10), chat.items
assert not chat.pending, 'pending message replaced by the real one'
assert chat.buffer.get_char_count() == 0
# The CLI records an attached image as a placeholder in front of the text: that is still the message just sent.
assert n.chat_same_text('we should have same fonts', '[Image #18] we should have same fonts')
assert n.chat_same_text('two  words', 'two words\n') and n.chat_same_text('2 images', '[Image #3] [Image #4]')
assert not n.chat_same_text('add a page', '[Image #1] add a login page') and not n.chat_same_text('', '')
chat.pending.append(('we should have same fonts', time.time()))
chat.items.append(('user', '[Image #18] we should have same fonts'))
chat.show_pending()
assert not chat.pending and not chat.pending_rows, 'a message the CLI recorded with an image placeholder is not drawn twice'
chat.items.pop()
print('send ok', flush=True)

# Multi-line goes in as one message.
chat.buffer.set_text('line one')
chat.send()
assert pump_until(lambda: ('assistant', 'Done: line one') in chat.items, 10)

# A question from the CLI shows as buttons; picking one presses its keys.
chat.buffer.set_text('ask')
chat.send()
assert pump_until(lambda: chat.ask_key is not None, 10), 'the approval prompt did not show as buttons'
options = [b for b in chat.ask.get_children() if isinstance(b, n.Gtk.Button)]
assert len(options) == 2, options
settle(0.5)
assert chat.at_end(), 'the last message stays in view when the question appears'
assert chat.status.get_text() == '', chat.status.get_text()
shot('chat-ask.png')
presses = []
real_answer = n.PhoneBridge.answer_choice
n.PhoneBridge.answer_choice = staticmethod(lambda *args: (presses.append(args), real_answer(*args))[1])
options[1].clicked()
# One click is final (user, 2026-12-17: the card looked unanswered and needed a second click): the options are off, a spinner says
# the answer is being applied, and a second click does nothing.
assert chat.answering == chat.ask_key and chat.wait_row.get_visible() and chat.wait_spinner.get_property('active'), 'a spinner shows while the answer is applied'
assert chat.wait_spinner.get_mapped() and all(part.get_mapped() for part in chat.wait_row.get_children()), 'with its text, drawn and not an empty strip'
assert not any(b.get_sensitive() for b in options), 'the options are off meanwhile'
settle(0.3)
shot('chat-answering.png')
options[1].clicked()
assert len(presses) == 1, 'a second click while it is applied sends nothing'
assert pump_until(lambda: ('assistant', 'You pressed down') in chat.items, 10), chat.items
assert pump_until(lambda: chat.ask_key is None, 5), 'buttons go away once answered'
assert chat.answering is None and not chat.wait_row.get_visible() and not chat.wait_spinner.get_property('active'), 'and the spinner goes with them'
n.PhoneBridge.answer_choice = staticmethod(real_answer)
print('ask ok', flush=True)
# No wait here on purpose: the next dialog has the same question and options, and the answer's own re-press (due 1.4 s on) must not press it.

# The CLI ignores the first press on a dialog it has just drawn: one click still answers it (the user clicked twice).
chat.buffer.set_text('askdrop')
chat.send()
assert pump_until(lambda: chat.ask_key is not None, 10), 'the second approval prompt did not show as buttons'
settle(0.5)
# The terminal echoes the keys of the step before (^[[B) a little late, which changes the screen the buttons' key is hashed from:
# click once the buttons and the screen agree, as a person does.
screen_key = lambda: (n.screen_alert(n.PhoneBridge.lines(term, 40)) or {}).get('key')
assert pump_until(lambda: screen_key() == chat.ask_key, 5)
[b for b in chat.ask.get_children() if isinstance(b, n.Gtk.Button)][1].clicked()
assert pump_until(lambda: ('assistant', 'Took it: down') in chat.items, 12), 'one click must be pressed again when the CLI dropped it'
assert pump_until(lambda: chat.ask_key is None, 5)
assert pump_until(lambda: chat.recheck_handler is None, 3), 'once the prompt has gone its re-press is cancelled for good'
print('dropped press ok', flush=True)

# What the CLI files for a long paste and for a message typed while a turn runs still reads as the user's own message.
pasted = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '\n\n<pasted_content id="586d">\nTypeError: x\nakrizu$ \n fix this\n</pasted_content id="586d">\n'}})
queued = json.dumps({'type': 'attachment', 'attachment': {'type': 'queued_command', 'commandMode': 'prompt', 'origin': {'kind': 'human'},
                     'prompt': [{'type': 'text', 'text': '[Image #3] also this'}, {'type': 'image', 'source': {}}]}})
machine = json.dumps({'type': 'attachment', 'attachment': {'type': 'queued_command', 'commandMode': 'prompt', 'origin': {'kind': 'task-notification'},
                      'prompt': '<task-notification>done</task-notification>'}})
read = n.conversation_messages('claude', None, lines=[pasted, queued, machine])
assert [(m['role'], m['text']) for m in read] == [('user', 'TypeError: x\nakrizu$ \n fix this'), ('user', '[Image #3] also this')], read
assert n.chat_same_text('TypeError: x\nakrizu$\nfix this', read[0]['text']) and n.chat_same_text('also this', read[1]['text'])
print('reader ok', flush=True)

# A follow-up stays drawn while a turn runs, even past the pending limit, until the CLI's file holds it.
chat.pending.append(('waiting follow-up', time.time() - n.CHAT_PENDING - 5))
chat.running = False
chat.show_pending()
assert not chat.pending, 'an old message the CLI never recorded goes away when nothing runs'
chat.pending.append(('waiting follow-up', time.time() - n.CHAT_PENDING - 5))
chat.running = True
chat.show_pending()
assert chat.pending and chat.pending_rows, 'a follow-up waits in the chat while the turn runs'
chat.pending, chat.running = [], False
chat.show_pending()
print('pending ok', flush=True)

# The CLI's own commands never reach the prompt hook, so a missing marker is not a lost Enter: no retry for them.
assert n.local_command('/clear') and n.local_command('  /resume ') and n.local_command('/model opus')
assert not n.local_command('/nocturne-init now') and not n.local_command('fix /clear') and not n.local_command('/clear\nand more')
checked = []
real_resubmit = n.ChromeBridge.resubmit
n.ChromeBridge.resubmit = lambda self, term, sent, tries: checked.append(tries) or False
try:
    term.turn_end_at = time.time() + 5  # No turn running: the send is checked for a lost Enter unless it is a local command.
    chat.buffer.set_text('/clear')
    chat.send()
    pump_until(lambda: False, n.SUBMIT_CHECK / 1000 + 1.5)
    assert not checked, 'a local command is never checked for a lost Enter'
    term.turn_end_at = time.time() + 5
    chat.buffer.set_text('hello again')
    chat.send()
    assert pump_until(lambda: bool(checked), 6), 'an ordinary message still is'
finally:
    n.ChromeBridge.resubmit = real_resubmit
print('local command ok', flush=True)

# The visible Clear context chip sends each CLI's own command without discarding a chat draft.
assert chat.clear_chip.text.get_text() == 'Clear context' and chat.clear_chip.get_visible()
before_clear = transcript.read_text().count('Done: /clear')
before_new = transcript.read_text().count('Done: /new')
try:
    chat.buffer.set_text('keep this draft')
    chat.clear_chip.clicked()
    assert pump_until(lambda: transcript.read_text().count('Done: /clear') > before_clear, 8), 'Claude did not receive /clear'
    term.kind = 'codex'
    chat.clear_chip.clicked()
    assert pump_until(lambda: transcript.read_text().count('Done: /new') > before_new, 8), 'Codex did not receive /new'
    assert chat.buffer.get_text(chat.buffer.get_start_iter(), chat.buffer.get_end_iter(), False) == 'keep this draft'
finally:
    term.kind = 'claude'
    chat.buffer.set_text('')
print('clear context ok', flush=True)

# "Working" follows the prompt hook's markers, never mere typing: a resumed tab with a keystroke in it stays idle.
marker_path = n.cli_dir() / 'prompts' / term.term_id
marker_path.parent.mkdir(parents=True, exist_ok=True)
saved = {k: getattr(term, k, None) for k in ('bridge_sent_at', 'input_at', 'turn_end_at', 'output_at')}
now = time.time()
term.bridge_sent_at, term.turn_end_at, term.output_at = None, None, now
term.input_at = now - 100
marker_path.unlink(missing_ok=True)
assert not chat.working(), 'typing without a prompt marker is not a turn'
term.input_at = now - 100
os.utime(marker_path, None) if marker_path.exists() else marker_path.write_text('')
os.utime(marker_path, (now - 20, now - 20))
assert chat.working(), 'a prompt marker newer than the turn end is a turn'
term.turn_end_at = now - 10
assert not chat.working(), 'the Stop marker ends the turn'
term.turn_end_at, term.output_at = None, now - 60
assert not chat.working(), 'a turn with no output for a while is not shown as working'
term.kind = 'codex'
reports_prompts = n.ChromeBridge.reports_prompts
n.ChromeBridge.reports_prompts = staticmethod(lambda _term: True)
try:
    assert chat.working(), 'Codex stays working while its prompt has no Stop marker, even when the terminal is quiet'
    term.turn_end_at = now - 10
    assert not chat.working(), 'Codex Stop marker ends the spinner'
finally:
    n.ChromeBridge.reports_prompts = staticmethod(reports_prompts)
    term.kind, term.turn_end_at = 'claude', None
term.output_at = now
chat.running = False
chat.update_footer()
assert chat.status_row.get_visible() and chat.status.get_text().startswith('Working'), chat.status.get_text()
chat.update_footer()
assert chat.stop_icon.get_visible() and chat.send_button.get_sensitive(), 'with nothing typed the button stops the turn'
chat.on_send_button(None)
assert not chat.working(), 'Stop ends the turn even though an interrupted turn writes no Stop marker'
term.turn_end_at = now - 100  # The marker poll rewrites it from the file; Stop must still hold.
assert not chat.working()
time.sleep(0.05)  # File times come from a coarser clock than time.time(): the marker must be clearly newer than Stop.
os.utime(marker_path, None)
term.bridge_sent_at = None
assert chat.working(), 'the next prompt marker starts a new turn after a Stop'
# A turn that fails (Codex's usage limit, Claude's limit message) runs no Stop hook: the file says it ended, and the chat shows the error.
term.stopped_at, chat.ended = None, None
limit = 'You’ve hit your usage limit. Try again at 4:19 AM.'
failed_codex = n.conversation_messages('codex', None, writes=True, lines=[
    json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'run it'}]}}),
    json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': None,
                                                 'error': {'message': limit, 'codex_error_info': 'usage_limit_exceeded'}}}),
    json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'done'}})])
assert [m['role'] for m in failed_codex] == ['user', 'error'] and failed_codex[1]['text'] == limit, failed_codex
assert [m['role'] for m in n.conversation_messages('codex', None, lines=[json.dumps({'type': 'event_msg', 'payload': {
    'type': 'task_complete', 'error': {'message': limit}}})])] == [], 'the phone and Chrome readers are unchanged'
failed_claude = n.conversation_messages('claude', None, writes=True, lines=[json.dumps({'type': 'assistant', 'isApiErrorMessage': True, 'message': {
    'role': 'assistant', 'content': [{'type': 'text', 'text': 'You\'ve hit your limit'}]}})])
assert [m['role'] for m in failed_claude] == ['error'], failed_claude
interrupted = n.conversation_messages('codex', None, writes=True, lines=[
    json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'go'}]}}),
    json.dumps({'type': 'event_msg', 'payload': {'type': 'turn_aborted', 'reason': 'interrupted'}})])
assert [m['role'] for m in interrupted] == ['user', 'error'], 'Esc in the Codex CLI ends the turn with no Stop hook, like a failure'
# Codex wraps apply_patch in an exec script, with the patch quoted in the call or held in a variable: its edits show as diffs like Claude's.
patch_text = '*** Begin Patch\n*** Update File: /w/a.py\n@@\n-old\n+new\n*** End Patch'
quoted = 'text(await tools.apply_patch(' + json.dumps(patch_text) + '));'
named = 'const patch = ' + json.dumps(patch_text) + ';\ntext(await tools.apply_patch(patch));'
for script in (quoted, named):
    code = n.write_code('exec', script)
    assert code and code['path'] == '/w/a.py' and (code['added'], code['removed']) == (1, 1) and code['diff'].splitlines() == ['@@', '-old', '+new'], code
assert n.write_code('exec', named + '\nawait tools.exec_command({cmd: "ls"});') is None, 'a script that also runs commands stays a command'
assert n.write_code('exec', 'const patch = `*** Begin Patch\n*** Update File: /w/${file}\n*** End Patch`; await tools.apply_patch(patch);') is None
exec_item = n.conversation_messages('codex', None, writes=True, lines=[json.dumps({'type': 'response_item', 'payload': {
    'type': 'custom_tool_call', 'name': 'exec', 'call_id': 'c1', 'input': quoted}})])
assert n.chat_items(exec_item)[0][0] == 'write', 'a Codex patch is a write item, so the files-changed bar lists it too'
assert chat.working(), 'a turn is running before its error is read'
chat.render(n.chat_items(failed_codex))
assert not chat.working(), 'the failed turn is over: the chat stops saying Working'
assert chat.items[-1] == ('error', limit) and isinstance(chat.rows[-1], n.Gtk.Label) and chat.rows[-1].get_text() == limit
chat.render(n.chat_items(failed_codex))
assert chat.ended == 2, 'one failure is noticed once'
time.sleep(0.05)
os.utime(marker_path, None)
assert chat.working(), 'the next prompt starts a turn again after the error'
chat.render([('user', 'x'), ('assistant', 'y')])
term.stopped_at = None
chat.buffer.set_text('next')
assert chat.send_icon.get_visible() and not chat.stop_icon.get_visible(), 'a typed message makes it Send again'
chat.buffer.set_text('')
marker_path.unlink(missing_ok=True)
for key, value in saved.items():
    setattr(term, key, value)
term.bridge_sent_at = None  # A message sent seconds ago would still count as a turn about to start.
chat.update_footer()
assert not chat.status_row.get_visible() and not chat.status.get_text(), 'idle shows no status'
print('working ok', flush=True)

# An answer carries a copy button; the empty page offers suggestions that fill the box without sending.
answers = [r for r in chat.rows if isinstance(r, n.Gtk.EventBox)]
assert answers, 'answers are rows with hover actions'
copy = answers[0].get_child().get_children()[1]
copy.clicked()
assert chat.suggest and chat.empty.get_children(), 'empty page built'
chat.suggest(None, 'Summarize this project')
assert chat.buffer.get_text(chat.buffer.get_start_iter(), chat.buffer.get_end_iter(), False) == 'Summarize this project'
chat.buffer.set_text('')
# Fenced code and tables are real widgets, not raw text.
sample = '## Result\n\nHere is `x`:\n\n```python\nprint("hi")\n```\n\n| Name | Count |\n| --- | ---: |\n| alpha | 1 |\n| beta | 22 |\n\nDone.'
parts = n.md_parts(sample)
assert [p[0] for p in parts] == ['text', 'code', 'table', 'text'], parts
assert parts[1][1:] == ('python', 'print("hi")') and parts[2][1] == [['Name', 'Count'], ['alpha', '1'], ['beta', '22']] and parts[2][2] == ['', 'right'], parts
rich_row = chat.answer_row(sample)
box = rich_row.get_child().get_child().get_children()[0]  # event box > overlay > answer box > Markdown
classes = [[c for c in child.get_style_context().list_classes()] for child in box.get_children()]
assert 'chat-code' in classes[1] and 'chat-table' in classes[2], classes
chat.column.pack_start(rich_row, False, False, 0)
rich_row.show_all()
chat.scroll_end()
settle(0.6)
shot('chat-rich.png')
rich_row.destroy()
# A long multi-select question is a modal whose options scroll and whose Next / Cancel buttons stay in reach.
assert n.ChatView.question_steps('Ask Direction ✓ Pain points ✓ Submit') == [('Direction', True), ('Pain points', True), ('Submit', False)]
assert n.ChatView.question_steps('← ☒ Direction  ☐ Pain points  ✔ Submit →')[:2] == [('Direction', True), ('Pain points', False)]
assert n.ChatView.question_steps('Do you want to proceed?') is None
assert n.ChatView.question_steps('Ask  Direction   Pain points   Submit') == [('Direction', False), ('Pain points', False), ('Submit', False)]
assert n.PHONE_KEYS['right'] == b'\x1b[C'
labels = ['[✔] Tool steps / activity', '[✔] Message and answer typography', '[ ] Composer / input', '[✔] Overall layout / empty state', '[ ] Type something else']
many = {'type': 'choice', 'question': "Which parts bother you most? I'll fix these first.", 'selected': 0, 'key': 'multi-1',
        'context': ['Audit: no open gaps', 'Stop says: Nocturne audit passed', 'Ask Direction ✓ Pain points ✓ Submit'],
        'choices': [{'number': str(i + 1), 'label': text, 'detail': 'A description of this option that is long enough to wrap onto a second line in the card.', 'shortcut': None, 'key': str(i + 1)} for i, text in enumerate(labels)]}
many['choices'][0]['detail'] = 'Steps: install the CLI on the computer, run it once to sign in, then switch back here. ' * 4  # Long: cut after two lines.
chat.ask_key = None
chat.alert = lambda: many  # The footer's own refresh keeps showing it.
chat.update_footer()
assert chat.modal.get_visible() and chat.ask_key == 'multi-1'
settle(0.4)
# The question is a modal over the whole chat (user, 2026-12-17: "make this a modal, dont close by clicking outside"): a shade over
# the messages and the composer, the card centered on it, and nothing that closes it from the outside.
details = [c for c in chat.ask.get_children() if isinstance(c, n.Gtk.Box) and c.get_style_context().has_class('chat-option-detail')]
assert len(details) == 5 and details[0].note.get_layout().is_ellipsized() and details[0].more.get_visible(), 'a long description is cut with See more'
assert not details[1].more.get_visible(), 'a short one shows no toggle'
details[0].more.clicked()
settle(0.3)
assert details[0].more.get_label() == 'See less' and not details[0].note.get_layout().is_ellipsized(), 'See more shows all of it'
assert chat.modal.get_allocated_height() <= chat.layer.get_allocated_height() - 40, 'an opened card stays inside the window'
details[0].more.clicked()
settle(0.2)
assert details[0].more.get_label() == 'See more' and details[0].note.get_layout().is_ellipsized(), 'and See less folds it again'
assert chat.modal_shade.get_visible() and chat.modal.get_parent() is chat.modal_holder and chat.modal_holder.get_parent() is chat.layer
assert chat.modal not in chat.stream.get_children(), 'not a row of the conversation'
assert chat.modal_shade.get_allocated_height() == chat.layer.get_allocated_height() > chat.footer.get_allocated_height() + 100, 'the shade covers the chat and the composer'
assert chat.modal_shade.get_allocated_width() == chat.layer.get_allocated_width()
card_x, card_y = chat.modal.translate_coordinates(chat.layer, 0, 0)
card_w, card_h = chat.modal.get_allocated_width(), chat.modal.get_allocated_height()
assert abs((card_x + card_w / 2) - chat.layer.get_allocated_width() / 2) <= 2 and card_w <= n.MODAL_WIDTH + 2, ('the card is centered', card_x, card_y, card_w, card_h, chat.layer.get_allocated_width(), chat.layer.get_allocated_height())
assert abs((card_y + card_h / 2) - chat.layer.get_allocated_height() / 2) <= 2, 'in both directions'
assert not GObject.signal_has_handler_pending(chat.modal_shade, GObject.signal_lookup('button-press-event', n.Gtk.EventBox), 0, False), \
    'a click on the shade is taken and does nothing'
chat.buffer.set_text('typed over the question')
chat.send()
assert chat.note and 'Answer the question first' in chat.note[0] and chat.buffer.get_char_count(), 'a message cannot be sent over an open question'
chat.buffer.set_text('')
chat.note = None
buttons = [b for b in chat.ask.get_children() if isinstance(b, n.Gtk.Button)]
assert len(buttons) == 5, buttons
assert [c for c in chat.modal_context.get_children()] == [], 'the terminal output above a question screen is dropped'
assert len(chat.modal_steps.get_children()) == 3
foot = [b.get_label() for b in chat.modal_foot.get_children() if isinstance(b, n.Gtk.Button)]
assert foot == ['Cancel', 'Next'], foot
settle(0.4)
shot('chat-modal.png')
del chat.alert
chat.update_footer()
assert not chat.modal.get_visible() and chat.ask_key is None
assert not chat.modal_shade.get_visible() and not chat.modal_holder.get_visible(), 'answered: the shade goes with the card'
print('rows ok', flush=True)
# An image on the clipboard pastes as an attachment (async, never blocking), then goes to the CLI as its path.
pixbuf = n.GdkPixbuf.Pixbuf.new(n.GdkPixbuf.Colorspace.RGB, False, 8, 40, 30)
pixbuf.fill(0x3366ccff)
n.Gtk.Clipboard.get(n.Gdk.SELECTION_CLIPBOARD).set_image(pixbuf)
chat.paste()
assert pump_until(lambda: len(chat.images) == 1, 6), 'the clipboard image did not attach'
image_path = chat.images[0]
assert image_path.is_file() and image_path.read_bytes()[:8] == b'\x89PNG\r\n\x1a\n' and image_path.parent == n.phone_images_dir(), image_path
assert chat.attachments.get_visible() and len(chat.attachments.get_children()) == 1 and chat.send_button.get_sensitive()
chat.buffer.set_text('what is this')
chat.send()
assert not chat.images and not chat.attachments.get_visible(), 'the attachment clears once sent'
assert pump_until(lambda: any(role == 'user' and str(image_path) in text for role, text in chat.items), 12), chat.items[-3:]
n.Gtk.Clipboard.get(n.Gdk.SELECTION_CLIPBOARD).set_text('plain text', -1)
chat.paste()
assert pump_until(lambda: chat.buffer.get_text(chat.buffer.get_start_iter(), chat.buffer.get_end_iter(), False) == 'plain text', 4), 'text still pastes'
chat.buffer.set_text('')

# Code the agent wrote (a file, Markdown) shows as a block of at most 10 lines with Read more for the rest.
body = '\n'.join(f'line {i}' for i in range(1, 26))
records = [json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
    {'type': 'tool_use', 'name': 'Write', 'input': {'file_path': 'docs/NOTES.md', 'content': body}},
    {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'src/a.py', 'old_string': 'x', 'new_string': 'y = 1'}},
    {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': 'src/a.py'}}]}})]
plain = n.conversation_messages('claude', None, lines=records)
assert all('code' not in m for m in plain), plain
rich = n.conversation_messages('claude', None, lines=records, writes=True)
assert [m.get('code', {}).get('verb') for m in rich] == ['Wrote', 'Edited', None], rich
assert [i[0] for i in n.chat_items(rich)] == ['write', 'write', 'steps'], n.chat_items(rich)
codex_patch = json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'name': 'apply_patch', 'input': '*** Begin Patch\n*** Update File: lib/x.py\n@@\n+new\n*** End Patch'}})
patched = n.conversation_messages('codex', None, lines=[codex_patch], writes=True)
assert patched[0]['code']['path'] == 'lib/x.py' and patched[0]['code']['verb'] == 'Patched', patched
row = chat.make_row(0, ('write', {'path': 'docs/NOTES.md', 'text': body, 'verb': 'Wrote'}))
code_label = next(l for l in iter_labels(row) if 'chat-code-text' in l.get_style_context().list_classes())
more_button = next(b for b in walk(row) if isinstance(b, n.Gtk.Button))
assert len(code_label.get_text().split('\n')) == 10 and more_button.get_label() == 'Read more · 15 more lines', (code_label.get_text(), more_button.get_label())
assert any('Wrote docs/NOTES.md' in l.get_text() for l in iter_labels(row))
more_button.clicked()
assert len(code_label.get_text().split('\n')) == 25 and more_button.get_label() == 'Show less'
more_button.clicked()
assert len(code_label.get_text().split('\n')) == 10
chat.column.pack_start(row, False, False, 0)
row.show_all()
chat.scroll_end()
settle(0.6)
shot('chat-write.png')
row.destroy()
short_row = chat.make_row(0, ('write', {'path': 'a.py', 'text': 'one\ntwo', 'verb': 'Edited'}))
assert not any(isinstance(b, n.Gtk.Button) for b in walk(short_row)), 'ten lines or fewer have no Read more'
fenced = chat.answer_row('```js\n' + body + '\n```')
assert any(isinstance(b, n.Gtk.Button) and b.get_label().startswith('Read more') for b in walk(fenced)), 'a long fenced block in an answer is cut too'
copy_button = [b for b in walk(fenced) if 'chat-copy' in b.get_style_context().list_classes()][0]
assert isinstance(copy_button.get_parent(), n.Gtk.Overlay), 'the hover copy icon floats over the answer: it adds no empty row under it'
text_height = [b for b in walk(fenced) if 'chat-answer' in b.get_style_context().list_classes()][0].get_preferred_height()[0]
assert fenced.get_preferred_height()[0] <= text_height + 2, ('an answer row is taller than its text', fenced.get_preferred_height()[0], text_height)
print('image ok', flush=True)

# An edit shows as a diff, like the CLI's: changed lines colored, +N -N in the header, context kept.
edit = n.conversation_messages('claude', None, lines=[json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
    {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'src/b.py', 'old_string': 'one\ntwo\nthree', 'new_string': 'one\nTWO\nthree\nfour'}}]}})], writes=True)
diff = edit[0]['code']
assert diff['diff'].split('\n') == [' one', '-two', '+TWO', ' three', '+four'] and (diff['added'], diff['removed']) == (2, 1), diff
assert n.conversation_messages('claude', None, lines=[json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
    {'type': 'tool_use', 'name': 'Write', 'input': {'file_path': 'n.txt', 'content': 'a\nb'}}]}})], writes=True)[0]['code']['diff'] == '+a\n+b'
assert n.patch_diff('*** Begin Patch\n*** Update File: x\n@@\n keep\n-old\n+new\n*** End Patch') == ['@@', ' keep', '-old', '+new']
diff_row = chat.make_row(0, ('write', diff))
assert any(l.get_text() == '+2 \u22121' for l in iter_labels(diff_row)), [l.get_text() for l in iter_labels(diff_row)]
diff_label = next(l for l in iter_labels(diff_row) if 'chat-code-text' in l.get_style_context().list_classes())
assert n.tone('#a6d8a0') in diff_label.get_label() and n.tone('#ef8195') in diff_label.get_label(), diff_label.get_label()
assert diff_label.get_text().split('\n')[:3] == [' one', '-two', '+TWO'], diff_label.get_text()

# A tool's output (and its error) shows under its call when the steps open, for Claude and Codex.
claude_ids = [json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
    {'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': 'ls'}}, {'type': 'tool_use', 'id': 'tu2', 'name': 'Bash', 'input': {'command': 'nope'}}]}}),
    json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'tu1', 'content': 'a.py\nb.py'},
                                                                         {'type': 'tool_result', 'tool_use_id': 'tu2', 'content': [{'type': 'text', 'text': 'boom'}], 'is_error': True}]}})]
ran = n.conversation_messages('claude', None, lines=claude_ids, writes=True)
assert [(m['result'], m['error']) for m in ran] == [('a.py\nb.py', False), ('boom', True)], ran
assert 'result' not in n.conversation_messages('claude', None, lines=claude_ids)[0], 'only the chat asks for results'
step_items = n.chat_items(ran)
assert step_items[0][0] == 'steps' and step_items[0][1][1][1:3] == ('boom', True), step_items
steps_box = chat.steps_row(0, step_items[0][1])
outs = [l for l in iter_labels(steps_box) if 'chat-step-out' in l.get_style_context().list_classes()]
assert [o.get_text() for o in outs] == ['a.py\nb.py', 'boom'] and 'del' in outs[1].get_style_context().list_classes()
# The opened steps are Claude's card: "Ran 2 commands" folds a bordered `chat-steps-body`; each call is a row that opens
# into its command in a `chat-step-cmd` box and, below it, what it printed (this window loads no CSS, so the rules
# themselves are checked; font_audit() in check.py measures the rendered fonts).
assert n.steps_title(step_items[0][1]) == 'Ran 2 commands', n.steps_title(step_items[0][1])
mixed = [('Bash ls', '', False, {'name': 'Bash', 'title': '', 'detail': 'ls'}), ('Read a.py', '', False, {'name': 'Read', 'title': '', 'detail': 'a.py'}),
         ('Read b.py', '', False, {'name': 'Read', 'title': '', 'detail': 'b.py'}), ('mcp__x__y', '', False, None)]
assert n.steps_title(mixed) == 'Ran a command, read 2 files, used a tool' and n.steps_title(mixed[:1]) == 'Ran a command'
described = n.tool_call('Bash', {'command': 'cd /x && ls', 'description': 'Checked repo state'})
assert described == {'name': 'Bash', 'title': 'Checked repo state', 'detail': 'cd /x && ls'}, described
assert n.tool_call('shell', '{"command": ["bash", "-lc", "git status"]}')['detail'] == 'git status'
exec_call = n.tool_call('exec', 'const r = await Promise.allSettled([tools.exec_command({cmd:"git status"}), tools.exec_command({cmd:"rg settings ."})]);')
assert exec_call['title'] == 'Ran 2 commands' and exec_call['detail'] == 'git status\nrg settings .', exec_call
assert n.steps_title([('exec', '', False, exec_call)]) == 'Ran 2 commands'
assert n.step_title(('exec', '', False, exec_call)) == 'Ran 2 commands'
web_call = n.tool_call('exec', 'const r = await tools.web__run({search_query:[{q:"Codex docs"}]});')
assert web_call['title'] == 'Searched the web' and web_call['detail'] == 'Codex docs', web_call
assert n.steps_title([('exec', '', False, web_call)]) == 'Searched the web'
assert n.step_title(('Bash x', '', False, described)) == 'Checked repo state'
assert n.step_title(('Bash ls', '', False, {'name': 'Bash', 'title': '', 'detail': 'ls'})) == 'ls'
marked = n.shell_markup('cd /x && echo "a<b" | grep a')
assert marked.count(n.tone('#a6d8a0')) == 3 and n.tone('#e7ca8b') in marked and '&lt;' in marked, marked
n.Pango.parse_markup(marked, -1, '\0')  # The markup is valid Pango.
body = [w for w in walk(steps_box) if 'chat-steps-body' in w.get_style_context().list_classes()][0]
inside = [l for l in iter_labels(body)]
assert all(o in inside for o in outs), 'tool output is inside the card'
items = [w for w in walk(steps_box) if 'chat-step-item' in w.get_style_context().list_classes()]
assert len(items) == 2
cmds = [l for l in iter_labels(steps_box) if 'chat-step-cmd' in l.get_style_context().list_classes()]
assert [c.get_text() for c in cmds] == ['$ ls', '$ nope'], [c.get_text() for c in cmds]
assert steps_box.get_children()[1].get_children()[0].get_children()[1].get_visible() and not items[1].get_children()[1].get_visible(), 'only the first call starts open'
items[1].get_children()[0].clicked()
assert items[1].get_children()[1].get_visible() and chat.open_steps[(0, 1)]
css = n.CSS.decode()
for selector in ('.chat-view .chat-steps-body', '.chat-view .chat-step-cmd', '.chat-view .chat-step-out'):
    rule = next(line for line in css.split('\n') if line.startswith(selector + ' {'))
    assert ('border: 1px solid' in rule) == (selector.endswith('steps-body')), rule
    assert ('font-family: monospace' in rule) == (not selector.endswith('steps-body')), rule
codex_out = n.conversation_messages('codex', None, lines=[
    json.dumps({'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell', 'arguments': '{"cmd": "ls"}', 'call_id': 'c1'}}),
    json.dumps({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': '{"output": "x.py", "metadata": {}}'}})], writes=True)
assert codex_out[0]['result'] == 'x.py', codex_out

# The composer's wrapped text never sets the column's width (it used to when the second line began).
chat.buffer.set_text('f' * 900)
settle(0.3)
assert chat.view.get_parent().get_preferred_width()[0] < 120, chat.view.get_parent().get_preferred_width()
chat.buffer.set_text('')
print('diff and output ok', flush=True)

# Every icon the code asks for by name exists in assets/icons (a missing one draws as a blank square), and the
# "Jump to latest" pill shows its icon and words whenever it is shown (it was an empty circle).
import re
requested = set(re.findall(r"(?:icon_image|icon_button|icon_pixbuf|tool_chip)\(\s*(?:[^,'\")]+,\s*)?'([a-z0-9-]+)'", Path(n.__file__).read_text(encoding='utf-8')))
missing = sorted(name for name in requested if not (n.ASSETS / 'icons' / f'{name}.svg').exists())
assert not missing, ('icons asked for but missing from assets/icons', missing)
chat.jump.set_visible(True)
assert all(w.get_visible() for w in walk(chat.jump)), 'the jump pill shows its icon and label'
chat.jump.set_visible(False)
# Tool calls unfold.
steps = chat.rows[2]
steps.get_children()[0].clicked()
settle(0.3)
assert steps.get_children()[1].get_visible() and 2 in chat.opened
scroller = steps.get_ancestor(n.Gtk.ScrolledWindow)  # The picture shows the opened row, not the end of the stream.
scroller.get_vadjustment().set_value(steps.translate_coordinates(scroller.get_child(), 0, 0)[1] - 60)
settle(0.3)
shot('chat-steps.png')
steps.get_children()[0].clicked()
assert not steps.get_children()[1].get_visible()

# A send refused by the draft guard says why and keeps the text.
n.note_input(term, 'half typed')
chat.buffer.set_text('second thought')
chat.send()
assert chat.note and 'unsent' in chat.note[0] and chat.buffer.get_char_count() > 0, chat.note
n.note_input(term, '\x15')
chat.buffer.set_text('')

# Switching to CLI shows the terminal and survives a restart of the state.
w.set_chat_view(False)
assert not chat.get_visible() and term.get_sensitive() and term.page.scrollbar.get_visible()
assert w.view_buttons[False].get_active() and not w.view_buttons[True].get_active()
assert json.loads(n.STORE.read_text())['settings']['chat_view'] is False
# The shown side clicked again stays shown.
w.view_buttons[False].set_active(False)
assert w.view_buttons[False].get_active() and not w.chat_view_on()
# Back to chat from the header.
w.view_buttons[True].set_active(True)
assert chat.get_visible() and json.loads(n.STORE.read_text())['settings']['chat_view'] is True

# A shell never gets a chat.
shell = a.new_session('shell')
assert shell.page.chat is None and shell.get_sensitive()
# New agent tabs follow the switch.
other = a.new_session('claude', focus=False, record={'kind': 'claude', 'name': 'other', 'id': 'other-1'}, command='sleep 30', requires='sleep')
assert other.page.chat.get_visible() and not other.get_sensitive()
w.set_chat_view(False)
assert not other.page.chat.get_visible() and other.get_sensitive()
# Paused (deferred) tab shows the paused note in chat mode.
w.set_chat_view(True)
dormant = a.new_session('claude', focus=False, record={'kind': 'claude', 'name': 'dormant', 'id': 'dormant-1'}, deferred=True)
dormant.page.chat.update_footer()
assert 'paused' in dormant.page.chat.status.get_text(), dormant.page.chat.status.get_text()
# An empty agent tab shows its welcome; CLI mode shows the terminal.
a.select_page(other.page)
w.set_chat_view(True)
settle(0.5)
assert other.page.chat.pages.get_visible_child_name() == 'empty'
shot('chat-empty.png')
shot('chat-empty.png')
w.set_chat_view(False)
settle(0.5)
shot('cli-mode.png')
w.set_chat_view(True)
# Ctrl+Shift+V goes to the chat's box, not the hidden terminal.
a.select_page(term.page)
settle(0.3)
paste = chat.paste
paste_calls = []
chat.paste = lambda: paste_calls.append(True)
ev = n.Gdk.Event.new(n.Gdk.EventType.KEY_PRESS)
ev.keyval = n.Gdk.keyval_from_name('v')
ev.state = n.Gdk.ModifierType.CONTROL_MASK | n.Gdk.ModifierType.SHIFT_MASK
ev.window = w.get_window()
assert w.on_key(w, ev)
assert paste_calls == [True], paste_calls
chat.paste = paste
# The composer's toolbar (Copilot-style): Attach, Skills and the model, plus the files-changed bar.
chat.buffer.set_text('')
assert [c.text.get_text() for c in (chat.attach_chip, chat.skills_chip, chat.nocturne_chip)] == ['Attach', 'Skills', 'Nocturne'] and chat.model_chip.get_visible()


def pop_rows(popover):
    return [b for b in walk(popover.get_child()) if isinstance(b, n.Gtk.Button) and b.get_style_context().has_class('chat-pop-row')]


def row_name(row):
    return row.get_child().get_children()[0].get_children()[0].get_text()


# The Nocturne chip lists only the app's own skills, without the `nocturne-` prefix, and types the real command.
chat.show_skills(chat.nocturne_chip, True)
assert pump_until(lambda: pop_rows(chat.nocturne_pop), 10), 'the Nocturne skill list did not load'
rows = pop_rows(chat.nocturne_pop)
names = [row_name(r) for r in rows]
assert all(x.startswith('/') and not x.startswith('/nocturne-') for x in names) and '/init-feature' in names, names
rows[names.index('/init-feature')].clicked()
assert chat.buffer.get_text(chat.buffer.get_start_iter(), chat.buffer.get_end_iter(), False).startswith('/nocturne-init-feature '), 'picking one types the real command'
chat.buffer.set_text('')
# The Skills chip lists everything else.
chat.show_skills(chat.skills_chip)
settle(2)
assert not [r for r in pop_rows(chat.skills_pop) if row_name(r).startswith('/nocturne-') or row_name(r) == '/init-feature'], 'Nocturne skills are not in the Skills list'
chat.buffer.set_text('')
chat.show_models(chat.model_chip)
model_rows = [b for b in walk(chat.model_pop.get_child()) if isinstance(b, n.Gtk.Button)]
assert len(model_rows) == len(n.agent_choices('claude')['models']), len(model_rows)
model_rows[-1].clicked()  # The fake CLI is no idle prompt: the switch is refused with a note, never typed blindly.
assert chat.note and 'not switched' in chat.note[0] or chat.model_chip.text.get_text() == 'Haiku', (chat.note, chat.model_chip.text.get_text())
assert not chat.changes.get_visible(), 'no changed files before a write'
chat.render(n.chat_items(rich) + [('assistant', 'done')])
assert chat.changes.get_visible() and len(chat.changed) == 2, chat.changed
changes_head = next(b for b in walk(chat.changes) if isinstance(b, n.Gtk.Button))
assert any('2 files changed' in l.get_text() for l in iter_labels(chat.changes))
settle(0.4)
assert all(w.get_visible() for w in walk(chat.changes) if w is not chat.changes), 'the files-changed bar shows its contents, not an empty strip'
assert chat.changes.get_allocated_height() >= 24, chat.changes.get_allocated_height()
changes_head.clicked()
names = [l.get_text() for l in iter_labels(chat.changes) if 'chat-file' in l.get_style_context().list_classes()]
assert names == ['NOTES.md', 'a.py'], names
chat.render([('user', 'next'), ('assistant', 'ok')])
assert not chat.changes.get_visible(), 'a new message starts a new list of changed files'
chat.add_image(Path(__file__), 'chat_check.py')
chat.add_image(Path(__file__).with_name('README.md'))
labels_now = [c.name.get_text() for c in chat.attachments.get_children()]
assert labels_now == ['chat_check.py', 'Image 2'] or labels_now == ['chat_check.py', 'Image 1'], labels_now
for path in list(chat.images):
    chat.remove_image(path)
assert not chat.images and not chat.attachments.get_visible()
shot('chat-toolbar.png')
# /clear and /new: the CLI moves to a new conversation file under a new id; the hook writes it, the tab follows, the chat starts empty.
NEW = 'chat-real-2'
assert n.followed_session(term, n.cli_dir()) is None
(n.cli_dir() / 'sessions').mkdir(parents=True, exist_ok=True)
marker = n.cli_dir() / 'sessions' / term.term_id
marker.write_text(json.dumps({'id': 'other-cli', 'cli': 'codex', 'at': time.time()}))
assert n.followed_session(term, n.cli_dir()) is None, 'another CLI\'s marker is not ours'
(transcript.parent / f'{NEW}.jsonl').write_text(json.dumps(user('after the clear')) + '\n' + json.dumps(assistant(text('fresh start'))) + '\n')
marker.write_text(json.dumps({'id': NEW, 'cli': 'claude', 'at': time.time(), 'source': 'clear'}))
assert n.followed_session(term, n.cli_dir()) == NEW
w.poll_agent_tools()
assert term.session['id'] == NEW, term.session
assert pump_until(lambda: chat.ident == NEW and [i[0] for i in chat.items] == ['user', 'assistant'], 6), (chat.ident, chat.items)
assert chat.items[0][1] == 'after the clear' and not any('Fixed it.' in l.get_text() for l in iter_labels(chat.column)), 'the old conversation is gone from the chat'
# The chat keeps the whole conversation (the CLI does until /clear or /new): chat_history() reads the file once and then
# only from the last prompt on, and gives what one full read gives, even when a tool's result lands in a later read.
long_file = temp / 'long.jsonl'


def turn(number, result=True):
    rows = [user(f'question {number}'),
            assistant(text(f'looking {number}'), {'type': 'tool_use', 'id': f't{number}', 'name': 'Bash', 'input': {'command': f'echo {number}', 'description': f'Echo {number}'}})]
    if result:
        rows += [{'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': f't{number}', 'content': f'out {number}'}]}},
                 assistant(text(f'answer {number}'))]
    return ''.join(json.dumps(r) + '\n' for r in rows)


long_file.write_text(''.join(turn(i) for i in range(1200)))
everything = lambda: n.conversation_messages('claude', long_file, keep=None, budget=None, writes=True)
got, state = n.chat_history('claude', long_file)
assert got == everything() and len(got) > 4000, len(got)  # Far past the old 600 messages / 1.5 MB tail.
assert state['turn'] > 0 and len(state['head']) < len(got)
with open(long_file, 'a') as handle:
    handle.write(turn(1200, result=False))  # A call whose result is not filed yet...
    handle.write('{"type": "user", "mess')  # ...and a line still being written.
got, state = n.chat_history('claude', long_file, state)
assert got[-1]['text'] == 'Bash Echo 1200' and not got[-1].get('result'), got[-1]
with open(long_file, 'a') as handle:
    handle.write('age": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1200", "content": "out 1200"}]}}\n')
    handle.write(json.dumps(assistant(text('answer 1200'))) + '\n' + turn(1201))
got, state = n.chat_history('claude', long_file, state)
assert got == everything() and next(m for m in got if m['text'] == 'Bash Echo 1200')['result'] == 'out 1200', 'a result filed in a later read still reaches its call'
long_file.write_text(turn(0))  # The file shrank (a different conversation): read afresh.
assert n.chat_history('claude', long_file, state)[0] == everything()
print('history ok', flush=True)

# Drawing a long conversation: the newest CHAT_ITEMS first, CHAT_EARLIER more each time the scroll reaches the top.
many = [(role, f'{role} {i}') for i in range(400) for role in ('user', 'assistant')]
chat.first = None  # As on the first drawing of a conversation.
chat.render(many)
assert chat.first == len(many) - n.CHAT_ITEMS and len(chat.rows) == n.CHAT_ITEMS, (chat.first, len(chat.rows))
settle(0.3)
bar = chat.scroll.get_vadjustment()
bar.set_value(0)
assert pump_until(lambda: chat.first == len(many) - n.CHAT_ITEMS - n.CHAT_EARLIER, 4), chat.first
assert len(chat.rows) == n.CHAT_ITEMS + n.CHAT_EARLIER and chat.column.get_children()[0] is chat.rows[0]
settle(0.4)
assert bar.get_value() > 80, 'the view stays where it was instead of jumping to the top'
chat.render(many + [('assistant', 'one more')])
assert chat.first == len(many) - n.CHAT_ITEMS - n.CHAT_EARLIER and len(chat.rows) == n.CHAT_ITEMS + n.CHAT_EARLIER + 1, 'a new message joins the end'
print('earlier ok', flush=True)

# The top bar's Light / Dark switch: dark is the default, the round button shows the style it switches to, a click restyles
# everything open (the chat's rows are drawn again) and the choice is kept in workspace.json.
os.environ.pop('NOCTURNE_APPEARANCE', None)
# A long conversation full of tool calls must not freeze the window when the style changes (the log showed 5-7 s freezes in
# retone_icons, which draws every live icon again from its SVG; GNOME then offers to force-quit, which looked like a crash).
busy = [('steps', [('Bash x', 'out\nmore', False, {'name': 'Bash', 'title': f'Step {i}', 'detail': 'ls -la'}),
                   ('Read y', '', False, {'name': 'Read', 'title': '', 'detail': 'a.py'})]) if i % 2 else ('assistant', f'answer {i}') for i in range(600)]
chat.first = None
chat.render(busy)
settle(0.5)
icon_of = lambda: [w.appearance_button.icon_name]
assert not n.LIGHT and n.saved_appearance() == 'dark' and icon_of() == ['sun'], (n.LIGHT, icon_of())
rows_before = len(chat.rows)


def marked(root):
    found, stack = [], [root]
    while stack:
        widget = stack.pop()
        if isinstance(widget, n.Gtk.Label) and widget.get_use_markup():
            found.append(widget.get_label())
        if isinstance(widget, n.Gtk.Container):
            stack.extend(widget.get_children())
    return found


chat.open_steps[(1, 0)] = True  # An open tool call: its shell box and result carry colors in their markup.
chat.render(busy + [('steps', [('Bash x', 'out', False, {'name': 'Bash', 'title': 'Run it', 'detail': 'echo "hi" && ls'})]),
                    ('assistant', '## Heading\n> quote\n- item\n```\nprint(1)\n```\n`code` and **bold**')])
settle(0.5)
rows_before, row_ids, dark_marks = len(chat.rows), [id(r) for r in chat.rows], marked(chat)
assert any('foreground="#' in text for text in dark_marks), 'the chat has colors in its markup to switch'
spent = {'redraw': 0}
real_redraw = n.ChatView.redraw
n.ChatView.redraw = lambda self: spent.__setitem__('redraw', spent['redraw'] + 1) or real_redraw(self)
switch_started = time.time()
w.appearance_button.clicked()
switch_seconds = time.time() - switch_started
print('theme switch took %.2fs with %d icons alive' % (switch_seconds, len(n.ICON_IMAGES)), flush=True)
assert switch_seconds < 1.5, ('the theme switch froze the window', switch_seconds)

assert w.veil.get_visible() and w.veil_picture is not None and w.veil_alpha == 1.0, 'a picture of the old look covers the restyle'
assert pump_until(lambda: not w.veil.get_visible(), 3) and w.veil_picture is None, 'and fades out completely'


def icon_brightness(root):
    """Mean brightness of the opaque pixels of the first icon under `root` (what the user sees)."""
    stack = [root]
    while stack:
        widget = stack.pop()
        if isinstance(widget, n.Gtk.Image) and widget.get_storage_type() == n.Gtk.ImageType.SURFACE:
            surface = widget.get_property('surface')
            surface.flush()
            data = bytes(surface.get_data())
            lit = [sum(data[i:i + 3]) / 3 for i in range(0, len(data), 4) if data[i + 3] > 200]
            return sum(lit) / len(lit)
        if isinstance(widget, n.Gtk.Container):
            stack.extend(widget.get_children())


# Icons held only by their container (the rail, the menu, the top bar's tools, the New session button) lose their Python
# wrapper, so the switch once skipped them and they stayed pale on the white page.
for held_name, held in (('rail Home', w.home_button), ('menu', w.sidebar_toggle), ('phone tool', w.header_screens['phone']),
                        ('New session', w.header_pill)):
    shade = icon_brightness(held)
    expect_dark = n.LIGHT if held_name != 'New session' else not n.LIGHT  # The button's plus sits on a fill of the other tone.
    assert (shade < 128) == expect_dark, ('an icon kept the old theme color after the switch', held_name, shade, n.LIGHT)

# Stock dialogs take Nocturne's colors through .nocturne-dialog, or a dark-only desktop theme (MacTahoe-Dark) paints them dark in Light.
probe = n.nocturne_dialog(n.Gtk.MessageDialog(transient_for=w, modal=True, text='x'))
probe.show_all()
pump_until(lambda: False, 0.3)
dialog_bg = probe.get_style_context().get_background_color(n.Gtk.StateFlags.NORMAL)
probe.destroy()
dialog_shade = (dialog_bg.red + dialog_bg.green + dialog_bg.blue) / 3
assert (dialog_shade > 0.5) == n.LIGHT, ('a dialog kept the other theme', n.LIGHT, dialog_shade)
veil_started = time.time()
assert w.take_veil()
print('picture of the window took %.3fs' % (time.time() - veil_started), flush=True)
w.veil.hide()
w.veil_picture = None
assert spent['redraw'] == 0 and [id(r) for r in chat.rows] == row_ids, 'the switch changes colors in place, no row is built again'
assert marked(chat) != dark_marks and not any(old in ' '.join(marked(chat)) for old in ('#a6d8a0', '#e7ca8b') if n.tone(old) != old)
in_place = marked(chat)
n.ChatView.redraw = real_redraw
chat.redraw()  # The slow way, as ground truth: every row drawn again in the new style.
assert marked(chat) == in_place, 'recoloring in place gives exactly what drawing the rows again gives'
assert n.LIGHT and w.settings['appearance'] == 'light' and n.saved_appearance() == 'light' and icon_of() == ['moon'], (n.LIGHT, icon_of())
assert len(chat.rows) == rows_before and n.themed_css().decode().count('#09090b') == 0, 'the open chat is drawn again in white'
assert json.loads(n.STORE.read_text())['settings']['appearance'] == 'light'
w.appearance_button.clicked()
assert not n.LIGHT and n.saved_appearance() == 'dark' and icon_of() == ['sun'] and len(chat.rows) == rows_before
assert marked(chat) == dark_marks, 'switching back restores every color exactly'
dark_css = n.themed_css().decode()  # The dark colors are the reference picture's neutral grays, not the zinc keys.
assert '#1e1e1e' in dark_css and '#3c3c3c' in dark_css and '#282828' in dark_css, 'the dark palette is used'
assert not any(key in dark_css for key in ('#09090b', '#0c0c0e', '#18181b', '#27272a', '#a1a1aa')), 'no zinc key is left in the dark CSS'
assert n.tone('#09090b') == '#1e1e1e' and n.tone('#ef8195') == '#ef8195' and n.editor_scheme().get_id() == 'nocturne-dark'
print('appearance ok', flush=True)

# Chats of tabs that are not shown stay out of GTK's style pass (74 open tabs made a switch take 3.4 s: the notebook keeps every page
# styled), and the stock theme's 200 ms transitions are off for the restyle only.
idle = []
for k in range(6):
    tab = a.new_session('claude', record={'kind': 'claude', 'name': f'idle{k}', 'id': f'idle-{k}'}, command='true', requires='python3')
    tab.page.chat.first = None
    tab.page.chat.render(busy)
    idle.append(tab.page.chat)
a.select_page(term.page)
settle(0.5)
assert all(c.slept is not None and not any(child.get_visible() for child in c.get_children()) for c in idle), 'idle chats are out of the style pass'
assert chat.slept is None and chat.get_mapped() and all(child.get_visible() for child in chat.get_children()), 'the chat on screen is awake'
animations = n.Gtk.Settings.get_default().get_property('gtk-enable-animations')
started = time.time()
w.appearance_button.clicked()
spent_switch = time.time() - started
assert n.Gtk.Settings.get_default().get_property('gtk-enable-animations') is False, 'transitions are off while the restyle runs'
settle(0.4)
assert n.Gtk.Settings.get_default().get_property('gtk-enable-animations') == animations, 'and the desktop setting comes back'
assert not n.ICON_PENDING, 'icons of hidden chats are drawn again in the background'
print('switch with 6 idle chats took %.2fs' % spent_switch, flush=True)
assert spent_switch < 0.5, spent_switch
a.select_page(idle[0].term.page)
settle(0.6)
assert idle[0].slept is None and idle[0].get_mapped() and all(child.get_visible() for child in idle[0].get_children()), 'a chat comes back when its tab is shown'
shown_marks = marked(idle[0])
idle[0].redraw()
assert marked(idle[0]) == shown_marks and n.LIGHT, 'a chat shown after the switch has the new colors'
a.select_page(term.page)
settle(0.3)
assert idle[0].slept is not None, 'and leaves the style pass again when its tab is left'
w.appearance_button.clicked()
settle(0.4)
assert not n.LIGHT
print('idle chats ok', flush=True)

# The shell card as Claude draws it: a described command opens into its box and output; a second call stays folded.
cmd = {'name': 'Bash', 'title': 'Checked local repo state in fresh container', 'detail': 'cd /home/user/agentv3 2>/dev/null && pwd && ls -la && echo "---STATUS---" && git status && git remote -v'}
meta = {'name': 'Bash', 'title': 'Checked GitHub repo metadata via gh api', 'detail': 'gh api repos/lamji/agentv3 --jq .size'}
chat.render([('user', 'status here and what is this project?'),
             ('steps', [('Bash x', '/home/user/agentv3\ntotal 12\ndrwxr-xr-x 3 root root 4096 Dec 17 09:46 .\n---STATUS---\nOn branch main\nnothing to commit', False, cmd),
                        ('Bash y', '0', False, meta)]),
             ('assistant', 'The repo is confirmed empty.')])
chat.opened.add(1)
chat.rows[1].get_children()[0].clicked() if not chat.rows[1].get_children()[1].get_visible() else None
settle(0.4)
shot('chat-steps-shell.png')
print('chat checks passed', flush=True)
os._exit(0)
