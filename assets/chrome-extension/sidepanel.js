// The chat panel: lists Nocturne's agent tabs, sends the typed message to the chosen one and shows its conversation.
// Everything goes through Nocturne's native messaging helper, which relays to the running Nocturne.
'use strict';
const HOST = 'io.nocturne.bridge';
const $ = id => document.getElementById(id);
const log = $('log'), select = $('tab'), prompt = $('prompt'), send = $('send'), notice = $('notice');
let port = null, nextId = 1, pending = new Map(), tabs = [], current = null, version = null;
let problem = 'connecting', busy = false, sending = false, shown = [], waiting = null, waitingAfter = 0;
const prompts = () => shown.filter(m => m.role === 'user').length;

function connect() {
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(message => {
    if (message.event === 'offline') return setProblem('offline');
    const done = pending.get(message.id);
    if (done) { pending.delete(message.id); done(message); }
  });
  port.onDisconnect.addListener(() => {
    const error = (chrome.runtime.lastError && chrome.runtime.lastError.message) || '';
    port = null;
    for (const done of pending.values()) done({offline: true, error: "Nocturne isn't running."});
    pending.clear();
    setProblem(/not found|forbidden/i.test(error) ? 'missing' : 'offline');
    setTimeout(connect, 4000);
  });
  refreshTabs();
}

function request(op, data = {}) {
  return new Promise(resolve => {
    if (!port) return resolve({offline: true, error: "Nocturne isn't running."});
    const id = nextId++;
    pending.set(id, resolve);
    port.postMessage({id, op, ...data});
  });
}

function setProblem(kind) {
  if (problem === kind) return;
  problem = kind;
  $('status').className = 'status ' + (kind ? 'off' : 'on');
  $('status').title = kind ? 'Not connected to Nocturne' : 'Connected to Nocturne';
  if (kind) { version = null; render(); }
  updateComposer();
}

function empty(title, text) {
  const box = document.createElement('div');
  box.className = 'empty';
  const strong = document.createElement('strong');
  strong.textContent = title;
  box.append(strong);
  for (const part of text.split(/(`[^`]+`)/)) {
    if (part.startsWith('`')) { const code = document.createElement('code'); code.textContent = part.slice(1, -1); box.append(code); }
    else box.append(part);
  }
  log.replaceChildren(box);
}

async function refreshTabs() {
  const answer = await request('tabs');
  if (answer.offline) return setProblem('offline');
  if (answer.error) return;
  setProblem(null);
  tabs = answer.tabs || [];
  const saved = (await chrome.storage.local.get('tab')).tab;
  if (!tabs.some(tab => tab.id === current)) {
    if (current) showNotice('The tab you were chatting with was closed in Nocturne. Check which tab is picked before sending.', true);
    current = tabs.some(tab => tab.id === saved) ? saved : (tabs[0] || {}).id || null;
    version = null; shown = []; waiting = null;
  }
  const options = tabs.map(tab => {
    const option = document.createElement('option');
    option.value = tab.id;
    option.textContent = `${tab.name} · ${tab.project}${tab.paused ? ' (paused)' : ''}`;
    return option;
  });
  const signature = JSON.stringify(tabs.map(tab => [tab.id, tab.name, tab.project, tab.paused]));
  if (select.dataset.signature !== signature) { select.replaceChildren(...options); select.dataset.signature = signature; }
  select.value = current || '';
  const tab = tabs.find(item => item.id === current);
  $('dot').className = 'dot ' + (tab ? tab.kind : '');
  if (!tab) { version = null; shown = []; render(); }
  updateComposer();
  if (tab && version === null) refreshHistory();
}

async function refreshHistory() {
  if (!current || problem) return;
  const asked = current;
  const answer = await request('history', {tab: asked, version});
  if (asked !== current || answer.offline) return;
  if (answer.closed) return refreshTabs();
  if (answer.error) return showNotice(answer.error, true);
  busy = !!answer.busy;
  if (!answer.unchanged) { version = answer.version; shown = answer.messages || []; }
  // The agent's file now holds the message (the list keeps the last 80 messages, so a count alone can stay put).
  if (waiting && (prompts() > waitingAfter || shown.slice(-8).some(m => m.role === 'user' && m.text === waiting))) waiting = null;
  render();
}

function render() {
  if (problem === 'missing') return empty("Nocturne's helper isn't installed for this browser",
    'Run `python3 build.py --install` in the Nocturne folder, then close and reopen this panel.');
  if (problem === 'offline') return empty("Nocturne isn't running", 'Open Nocturne; this panel connects by itself.');
  if (problem) return empty('Connecting to Nocturne…', '');
  if (!tabs.length) return empty('No agent tabs open', 'Open a Nocturne Agent, Claude, Codex or Gemini tab in Nocturne, and it shows up here.');
  const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  const nodes = shown.map(message);
  if (waiting) { const node = message({role: 'user', text: waiting}); node.classList.add('pending'); nodes.push(node); }
  if (busy || waiting) { const node = document.createElement('div'); node.className = 'working'; node.textContent = 'Working'; nodes.push(node); }
  if (!nodes.length) return empty('Nothing here yet', 'Your messages go to this tab in Nocturne, as if you typed them there.');
  log.replaceChildren(...nodes);
  if (stick) log.scrollTop = log.scrollHeight;
}

function message(item) {
  const node = document.createElement('div');
  node.className = 'msg ' + item.role;
  if (item.role !== 'assistant') { node.textContent = item.text; return node; }
  // Fenced code as blocks, `inline code`, the rest as text. Never innerHTML: the text comes from the agent.
  item.text.split(/```[^\n]*\n?([\s\S]*?)(?:```|$)/).forEach((part, index) => {
    if (index % 2) {
      const pre = document.createElement('pre'), code = document.createElement('code');
      code.textContent = part.replace(/\n$/, '');
      pre.append(code);
      node.append(pre);
      return;
    }
    for (const paragraph of part.split(/\n{2,}/)) {
      if (!paragraph.trim()) continue;
      const p = document.createElement('p');
      for (const bit of paragraph.split(/(`[^`\n]+`)/)) {
        if (bit.startsWith('`') && bit.endsWith('`') && bit.length > 1) { const code = document.createElement('code'); code.textContent = bit.slice(1, -1); p.append(code); }
        else p.append(bit);
      }
      node.append(p);
    }
  });
  return node;
}

function showNotice(text, error) {
  notice.hidden = !text;
  notice.textContent = text || '';
  notice.className = 'notice' + (error ? ' error' : '');
}

function updateComposer() {
  const ready = !problem && !!current;
  prompt.disabled = !ready;
  send.disabled = !ready || sending || !prompt.value.trim();
}

async function submit() {
  const text = prompt.value.trim();
  if (!text || !current || sending) return;
  sending = true;
  updateComposer();
  const answer = await request('send', {tab: current, text});
  sending = false;
  if (answer.error) {
    showNotice(answer.error, true);
    if (answer.closed) refreshTabs();
  } else {
    prompt.value = '';
    waiting = text;
    waitingAfter = prompts();
    showNotice(answer.starting ? 'Starting the tab in Nocturne; your message goes in once it is ready.' : '', false);
    render();
    log.scrollTop = log.scrollHeight;
    refreshHistory();
  }
  updateComposer();
}

select.addEventListener('change', () => {
  current = select.value;
  chrome.storage.local.set({tab: current});
  version = null; shown = []; waiting = null; busy = false;
  showNotice('');
  refreshTabs();
});
prompt.addEventListener('input', updateComposer);
prompt.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); submit(); }
});
$('composer').addEventListener('submit', event => { event.preventDefault(); submit(); });

render();
connect();
setInterval(refreshTabs, 4000);
setInterval(refreshHistory, 1500);
