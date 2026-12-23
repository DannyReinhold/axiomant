'use strict';
const $ = id => document.getElementById(id);
const drafts = new Map();
let project = '', projects = {}, folding = {};
const draftKey = () => id || 'new:' + project;
let token = '', id = '', version = '', chats = [], timer, generation = 0, posting = false;

async function api(path, body) {
  const response = await fetch('/api' + path, {
    method: body ? 'POST' : 'GET',
    headers: {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'},
    body: JSON.stringify(body), redirect: 'error', cache: 'no-store',
    signal: AbortSignal.timeout(15000)
  });
  if (!response.ok) {
    if (response.status === 401) $('gate').showModal();
    throw new Error(await response.text());
  }
  return response.json();
}

function element(tag, text, cls = '') {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}

function sidebar() {
  const filter = $('search').value.toLowerCase();
  $('chats').replaceChildren(...chats.filter(c => c.project === project && c.title.toLowerCase().includes(filter)).map(c => {
    const button = element('button', c.title, c.id === id ? 'selected' : '');
    button.onclick = () => select(c.id);
    return button;
  }));
}

function select(next, scope = project) {
  if (posting) return;
  drafts.set(draftKey(), $('prompt').value);
  project = chats.find(c => c.id === next)?.project ?? scope;
  $('project').value = project;
  $('edit').hidden = !next;
  id = next;
  $('prompt').value = drafts.get(draftKey()) || '';
  document.body.classList.remove('drawer');
  $('welcome').hidden = !!id;
  $('review').hidden = $('activity').hidden = $('send').disabled = true;
  $('messages').replaceChildren();
  $('title').textContent = id ? 'Loading…' : 'New chat';
  version = '';
  sidebar();
  refresh();
}

function message(item) {
  const {role, text, label, ok} = item;
  if (role === 'tool' || role === 'thinking') {
    const node = element('details', '');
    node.open = !folding[role] || ok === false;
    node.append(element('summary', label || 'Reasoning', ok === false ? 'failed' : ''), element('pre', text));
    return node;
  }
  if (role !== 'assistant') return element('article', text, role);
  const node = element('article', '');
  node.append(element('div', 'AXIOMANT', 'author'));
  if (!item.nodes) node.append(text);
  else renderMarkdown(node, item.nodes);
  return node;
}

const containers = new Set('h1 h2 h3 h4 h5 h6 blockquote p ol ul li a em strong s table thead tbody tr th td'.split(' '));
function renderMarkdown(root, nodes) {
  root.className = 'markdown';
  let parent = root;
  for (const [tag, value] of nodes) {
    if (tag === '/') {
      if (parent !== root) parent = parent.parentNode;
    } else if (tag === 'text') parent.append(value);
    else if (['hr', 'br', 'code', 'pre'].includes(tag)) parent.append(element(tag, value || ''));
    else if (containers.has(tag)) {
      const child = element(tag, '');
      if (tag === 'ol' && value) child.start = value;
      if (tag === 'a' && /^https?:\/\//i.test(value)) {
        child.href = value;
        child.target = '_blank';
        child.rel = 'noopener noreferrer';
      }
      parent.append(child);
      parent = child;
    }
  }
}

function render(data) {
  projects = data.projects;
  const refold = folding.tool !== data.foldTools || folding.thinking !== data.foldThinking;
  folding = {tool: data.foldTools, thinking: data.foldThinking};
  const current = data.chats.find(c => c.id === id);
  if (current) project = current.project;
  if ($('project').dataset.key !== JSON.stringify(projects)) {
    $('project').replaceChildren(new Option('No project', ''), ...Object.keys(projects).map(k => new Option(k, k)));
    $('project').dataset.key = JSON.stringify(projects);
  }
  $('project').value = project;
  $('project').title = projects[project] || 'Default working directory';
  $('prompt').placeholder = project ? `Message in ${project}...` : 'Message Axiomant...';
  $('model').textContent = data.model;
  if (data.chats && (JSON.stringify(chats) !== JSON.stringify(data.chats) || !version)) {
    chats = data.chats;
    sidebar();
    $('title').textContent = chats.find(c => c.id === id)?.title || 'New chat';
  }
  $('send').disabled = posting || !!data.active;
  $('error').textContent = data.error || '';
  $('activity').hidden = !data.active;
  $('activity').textContent = data.active === id ? '●  ' + data.status + '…' : '●  View running chat →';
  $('activity').onclick = () => select(data.active);
  $('review').hidden = !data.approval;
  if (data.approval) {
    $('command').textContent = data.approval.label.replace(/[\u0000-\u0009\u000b-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g,
      c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
    $('allow').onclick = () => post({id: data.approval.id, allow: true});
    $('deny').onclick = () => post({id: data.approval.id, allow: false});
  }
  if (!data.items) return;
  const scroll = $('scroll'), list = $('messages');
  const follow = !version || scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 100;
  version = data.version;
  const offset = data.offset || 0;
  while (list.childElementCount > offset + data.items.length) list.lastChild.remove();
  data.items.forEach((item, i) => {
    const old = list.children[i + offset], key = JSON.stringify(item);
    if (!refold && old?.dataset.key === key) return;
    const node = message(item);
    node.dataset.key = key;
    if (!refold && old && old.tagName === node.tagName && node.tagName === "DETAILS") node.open = old.open;
    if (old) old.replaceWith(node); else list.append(node);
  });
  if (follow) scroll.scrollTop = scroll.scrollHeight;
}

async function refresh() {
  clearTimeout(timer);
  const current = ++generation;
  try {
    const data = await api('?' + new URLSearchParams({id, version}));
    if (generation !== current) return;
    render(data);
    if ($('gate').open) {
      $('gate').close();
      $('token').value = '';
      if (data.active) return select(data.active);
    }
    timer = setTimeout(refresh, data.active ? 500 : 5000);
  } catch (err) {
    if (generation !== current) return;
    if (id && err.message === 'Chat not found') return select('');
    if ($('gate').open) $('loginError').textContent = err.message;
    else {
      $('error').textContent = err.message + ' — retrying…';
      timer = setTimeout(refresh, 4000);
    }
  }
}

async function post(body) {
  if (posting) return;
  posting = $('send').disabled = true;
  clearTimeout(timer);
  generation++;
  $('prompt').readOnly = true;
  try {
    const result = await api('', body);
    posting = false;
    if (body.prompt) {
      $('prompt').value = '';
      select(result.id);
    } else {
      $('review').hidden = true;
      refresh();
    }
  } catch (err) {
    posting = $('send').disabled = false;
    $('error').textContent = err.message;
    timer = setTimeout(refresh, 4000);
  } finally {
    $('prompt').readOnly = false;
  }
}

$('gate').showModal();
$('gate').oncancel = e => e.preventDefault();
$('login').onsubmit = e => {
  e.preventDefault();
  token = $('token').value.trim();
  refresh();
};
$('compose').onsubmit = e => {
  e.preventDefault();
  const prompt = $('prompt').value.trim();
  if (prompt && !$('send').disabled) post({id, prompt, project});
};
$('prompt').onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(pointer:fine)').matches) {
    e.preventDefault();
    $('compose').requestSubmit();
  }
};
$('new').onclick = () => select('');
$('search').oninput = sidebar;
$('menu').onclick = () => document.body.classList.add('drawer');
$('shade').onclick = () => document.body.classList.remove('drawer');
$('lock').onclick = () => { $('login').reset(); $('compose').reset(); location.reload(); };
document.onvisibilitychange = () => {
  if (!document.hidden && !$('gate').open && !posting) refresh();
};

// Management is deliberately separate from the chat composer: form input
// is sent to the authenticated API, never interpreted as a model prompt.
const panel = $('panel'), fields = $('fields');
let panelGeneration = 0;
function field(label, control) {
  const wrap = element('label', label);
  wrap.append(control);
  return wrap;
}
function input(type, hint, value = '') {
  const control = element('input', '');
  control.type = type;
  control.placeholder = hint;
  control.value = value;
  control.required = true;
  return control;
}
function button(label, action, cls = '') {
  const b = element('button', label, cls);
  b.type = 'button';
  b.onclick = action;
  return b;
}
function form(label, submit, ...children) {
  const f = element('form', '');
  f.append(...children, element('button', label, 'accent'));
  f.onsubmit = event => { event.preventDefault(); submit(); };
  fields.append(f);
}
function choose(options) {
  const box = element('select', '');
  for (const [label, value] of options) box.add(new Option(label, value));
  return box;
}
async function manage(body, done) {
  const gen = panelGeneration;
  $('feedback').textContent = 'Saving…';
  fields.inert = true;
  try {
    const result = await api('', body);
    if (gen === panelGeneration) {
      $('feedback').textContent = 'Saved';
      done(result);
    }
    if (!posting) refresh();
  } catch (err) {
    if (gen === panelGeneration) $('feedback').textContent = err.message;
  } finally { fields.inert = false; }
}
async function openPanel(title, draw) {
  const gen = ++panelGeneration;
  document.body.classList.remove('drawer');
  $('panelTitle').textContent = title;
  $('feedback').textContent = 'Loading…';
  fields.replaceChildren();
  if (!panel.open) panel.showModal();
  try {
    const info = await api('?controls');
    if (gen !== panelGeneration) return;
    $('feedback').textContent = '';
    draw(info);
  } catch (err) { $('feedback').textContent = err.message; }
}
$('closePanel').onclick = () => panel.close();
panel.onclose = () => {
  if (panel.open) return;
  panelGeneration++;
  fields.replaceChildren();
};
$('edit').onclick = () => openPanel('Manage chat', () => {
  const key = id, chat = chats.find(c => c.id === key);
  const title = input('text', 'Chat title', chat.title);
  title.maxLength = 200;
  form('Rename', () => manage({op:'rename', id:key, value:title.value}, () => panel.close()), field('Title', title));
  fields.append(button('Delete chat', () => {
    if (!confirm(`Permanently delete “${chat.title}”?`)) return;
    manage({op:'delete', id:key}, () => { panel.close(); select(''); drafts.delete(key); });
  }, 'danger'));
});
function switchProject(name) {
  select(chats.find(c => c.project === name)?.id || '', name);
}
$('project').onchange = e => switchProject(e.target.value);
$('projects').onclick = () => openPanel('Projects', info => {
  const name = input('text', 'e.g. website'), path = input('text', '/srv/website');
  form('Add and open', () => manage({op:'project', id:name.value, value:path.value}, result => {
    panel.close(); switchProject(result.project);
  }), field('Project name', name), field('Existing directory on the server', path));
  for (const [key, directory] of Object.entries(info.projects)) {
    fields.append(button(`${key}  ·  ${directory}`, () => { panel.close(); switchProject(key); }, 'row'));
  }
});
$('model').onclick = () => openPanel('Switch model', info => {
  fields.append(element('small', `Current: ${info.model}. Applies to all devices and scheduled turns.`));
  if (info.models.length) {
    const models = choose(info.models.map(m => [`${m.provider} · ${m.name || m.id} (${m.id})`, m.id]));
    if (info.models.some(m => m.id === info.model)) models.value = info.model;
    const persist = input('checkbox', ''); persist.required = false;
    form('Use catalog model', () => manage({op:'model', id:'catalog', value:models.value, persist:persist.checked}, () => panel.close()),
      field('Catalog · changes provider and endpoint', models), field('Save as default', persist));
  }
  const custom = input('text', 'Model ID', info.model);
  form('Use on current endpoint', () => manage({op:'model', id:'endpoint', value:custom.value}, () => panel.close()),
    field('Custom model ID · this server session', custom));
});
$('settings').onclick = () => openPanel('Settings', info => {
  const keys = choose(info.settings.map(s => [s.key, s.key]));
  const description = element('small', ''), editor = element('div', '');
  let control;
  keys.onchange = () => {
    const spec = info.settings[keys.selectedIndex];
    description.textContent = spec.help;
    control = spec.kind === 'bool' ? choose([['Enabled','true'],['Disabled','false']]) :
      spec.kind === 'str' ? element('textarea','') : input('number', 'Enter a number');
    if (spec.kind === 'float') control.step = 'any';
    control.value = spec.value ?? '';
    editor.replaceChildren(field('Value', control));
    $('feedback').textContent = '';
  };
  keys.onchange();
  form('Save to server config', () => {
    const entry = info.settings[keys.selectedIndex], value = control.value;
    manage({op:'setting', id:entry.key, value}, () => { entry.value = value; });
  }, field('Setting', keys), description, editor);
  fields.append(element('small', 'Applies immediately. Credentials, endpoints, tool permissions and service startup options are managed on the server.'));
});
$('reminders').onclick = () => openPanel('Reminders', info => {
  const reload = () => $('reminders').click();
  if (info.enabled) {
    const when = input('datetime-local', '');
    const later = new Date(Date.now() + 3600000);
    when.value = new Date(later - later.getTimezoneOffset()*60000).toISOString().slice(0,16);
    const repeat = input('text', 'Once, or enter 30m, 2h, 1d…'); repeat.required = false;
    const prompt = element('textarea', ''); prompt.required = true; prompt.rows = 2;
    const target = choose([['New chat (no project)', ''], ...chats.map(c => [`${c.project ? c.project + ' / ' : ''}${c.title}`, c.id])]);
    target.value = id;
    form('Schedule turn', () => manage({op:'schedule', id:target.value, value:prompt.value,
      trigger:new Date(when.value).toISOString(), repeat:repeat.value}, reload),
      field('Instruction', prompt), field(`When · ${Intl.DateTimeFormat().resolvedOptions().timeZone}`, when),
      field('Repeat interval', repeat), field('Destination', target));
  } else fields.append(element('p','Scheduler disabled on this server.'));
  fields.append(button('Refresh list', reload));
  for (const r of info.reminders) {
    const card = element('section','', 'reminder');
    const time = new Date(r.status === 'PENDING' ? r.trigger : r.last || r.trigger).toLocaleString();
    card.append(element('small', `${r.status} · ${time} ${r.recurrence ? '· every ' + r.recurrence : ''}`),
      element('div', r.prompt));
    const chat = chats.find(c => c.id === (r.result || r.target));
    if (chat) card.append(button((r.result ? 'Last run: ' : 'Target: ') + chat.title, () => { panel.close(); select(chat.id); }));
    if (r.status === 'PENDING') card.append(button('Cancel reminder', () => manage({op:'cancel', id:r.id}, reload), 'danger'));
    fields.append(card);
  }
});
