'use strict';
const $ = id => document.getElementById(id);
const drafts = new Map();
let project = '', projects = {}, folding = {};
// An unsent new chat keeps its draft when its project changes.
const draftKey = () => id || 'new';
const NEW_PROJECT = '+';  // Not a valid project name.
let token = '', id = '', version = '', chats = [], timer, generation = 0, posting = false;

// Browser-level failures ("Failed to fetch") and proxy error pages are not useful to people.
async function reach(url, options) {
  let response;
  try { response = await fetch(url, options); } catch (err) {
    if (err.name === 'TimeoutError') throw new Error('Axiomant did not answer in time. Check the chat before trying again.');
    if (err.name === 'AbortError') throw err;
    throw new Error('Cannot reach Axiomant. Check your connection. It may also be restarting for an update.');
  }
  if (response.ok) return response;
  if (response.status === 401) $('gate').showModal();
  const text = await response.text();
  let message = text;
  try {
    const data = JSON.parse(text);
    if (data && typeof data.error === 'string') message = data.error;
    else if (data && typeof data.detail === 'string') message = data.detail;
  } catch { /* Keep the original response text for non-JSON errors. */ }
  const error = new Error(!message || /^\s*</.test(message) || message.length > 600
    ? `Axiomant is temporarily unavailable (HTTP ${response.status}). Try again in a moment.` : message);
  error.status = response.status;
  throw error;
}
function showError(text) {
  const box = $('error');
  if (box.textContent === text) return;
  box.replaceChildren(...text.split(/(https:\/\/[^\s]+[^\s.,)])/).map((part, i) => {
    if (i % 2 === 0) return part;
    const link = element('a', part);
    link.href = part; link.target = '_blank'; link.rel = 'noopener noreferrer';
    return link;
  }));
}

async function api(path, body) {
  const preview = body?.op === 'voice_preview';
  const response = await reach('/api' + path, {
    method: body ? 'POST' : 'GET',
    headers: {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'},
    body: JSON.stringify(body), redirect: 'error', cache: 'no-store',
    signal: AbortSignal.timeout(body?.op === 'maintenance' || body?.op === 'app' && body?.action === 'ai_generate' ? 180000 : preview ? 65000 : body?.op === 'command' ? 620000 : 15000)
  });
  return preview ? response.blob() : response.json();
}

function element(tag, text, cls = '') {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}

let alerts = [];
// Rebuilding the list would drop an open rename field or a half-finished click.
let renaming = null, pressing = false, staleList = false;
const CHATS_PER_GROUP = 8;
const fullGroups = new Set();
function chatRow(c, showProject) {
  const row = element('div', '', 'chat-row' + (c.id === id ? ' selected' : ''));
  const open = button('', () => select(c.id));
  open.dataset.key = 'chat:' + c.id;
  open.title = c.title;
  if (c.id === id) open.setAttribute('aria-current', 'true');
  const label = [c.running, showProject && (c.project || 'No project')].filter(Boolean).join(' · ');
  if (label) open.append(element('span', label));
  open.append(c.title);
  const more = button('⋯', () => openChatMenu(c.id, more), 'more');
  more.dataset.key = 'more:' + c.id;
  more.setAttribute('aria-label', `Actions for ${c.title}`);
  more.setAttribute('aria-haspopup', 'dialog');
  row.append(open, more);
  return row;
}
function sidebar() {
  const filter = $('search').value.trim().toLowerCase();
  const unread = chats.filter(c => c.unread);
  $('menu').setAttribute('aria-label', unread.length ? `Show chats, ${unread.length} unread` : 'Show chats');
  $('menu').dataset.unread = unread.length || '';
  document.title = (alerts.length ? `🔔 ${alerts.length} · ` : '') + (unread.length ? `(${unread.length}) ` : '') + 'Axiomant';
  if (renaming || pressing) { staleList = true; return; }
  staleList = false;
  const matches = c => `${c.project || 'No project'} ${c.title}`.toLowerCase().includes(filter);
  const list = $('chats'), next = [];
  const waiting = unread.filter(matches);
  if (waiting.length) {
    next.push(element('small', `UNREAD · ${waiting.length}`));
    for (const c of waiting) {
      const row = chatRow(c, true);
      row.classList.add('unread');
      next.push(row);
    }
  }
  const heading = element('div', '', 'list-head');
  const add = button('+', () => $('projects').click());
  add.dataset.key = 'new-project';
  add.title = 'New project';
  add.setAttribute('aria-label', 'New project');
  heading.append(element('small', 'PROJECTS'), add);
  next.push(heading);
  // Chats arrive newest first, so groups follow recent activity. Empty projects come last.
  const groups = new Map();
  for (const name of [...chats.map(c => c.project), '', ...Object.keys(projects)]) groups.set(name, []);
  for (const c of chats) if (!c.unread && matches(c)) groups.get(c.project).push(c);
  const collapsed = modelIds('collapsed');
  for (const [name, members] of groups) {
    const label = name || 'No project';
    if (filter && !members.length && !label.toLowerCase().includes(filter)) continue;
    const open = !!filter || !collapsed.includes(name);
    const head = element('div', '', 'group' + (name === project ? ' current' : ''));
    const toggle = button(label, () => {
      const closed = modelIds('collapsed');
      saveIds('collapsed', closed.includes(name) ? closed.filter(n => n !== name) : [...closed, name]);
      sidebar();
    });
    toggle.dataset.key = 'group:' + name;
    toggle.title = projects[name] || 'Default working directory';
    toggle.disabled = !!filter;
    toggle.setAttribute('aria-expanded', open);
    const create = button('+', () => newChat(name), 'more');
    create.dataset.key = 'new:' + name;
    create.title = `New chat in ${label}`;
    create.setAttribute('aria-label', create.title);
    head.append(toggle, create);
    next.push(head);
    if (!open) continue;
    const all = filter || fullGroups.has(name) || members.length <= CHATS_PER_GROUP + 1;
    const shown = all ? members : members.filter((c, i) => i < CHATS_PER_GROUP || c.id === id);
    next.push(...shown.map(c => chatRow(c, false)));
    if (shown.length < members.length) {
      const rest = button(`Show ${members.length - shown.length} more`, () => { fullGroups.add(name); sidebar(); }, 'show-more');
      rest.dataset.key = 'rest:' + name;
      next.push(rest);
    }
  }
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : '';
  list.replaceChildren(...next);
  if (focused) listButton(focused)?.focus({preventScroll:true});
}
const listButton = key => [...$('chats').querySelectorAll('button')].find(b => b.dataset.key === key);
$('chats').addEventListener('pointerdown', () => { pressing = true; });
$('chats').addEventListener('click', () => { pressing = false; }, true);
for (const type of ['pointerup', 'pointercancel']) window.addEventListener(type, () => {
  // The click event follows pointerup.
  if (pressing) setTimeout(() => { pressing = false; if (staleList) sidebar(); }, 50);
});

function newChat(scope = project) {
  if (posting) return;
  if (id) select('', scope);
  else {
    // Already in an empty chat: keep its text, files and model choice.
    setProject(scope);
    document.body.classList.remove('drawer');
  }
  if (matchMedia('(pointer:fine)').matches) $('prompt').focus();
}
function setProject(name) {
  project = name;
  $('project').value = name;
  $('project').title = projects[name] || 'Default working directory';
  if (catalog) showModels();
  sidebar();
}

// One suggestion per project and chat, kept away for the rest of the
// session once ignored, so repeated polls never stack bars up. Suggestions
// only ever appear inside an existing chat after its first finished answer.
const dismissedSuggestions = new Set();
let suggestionBar = null;
function showProjectSuggestion(sug){
  if (!id || !$('messages').childElementCount) return;
  const key = id + ':' + sug.project;
  if (dismissedSuggestions.has(key)) return;
  if (suggestionBar && suggestionBar.isConnected) return;
  const bar = element('div','', 'project-suggest');
  const isNew = sug.new;
  bar.textContent = `${isNew ? 'Neues Projekt vorschlagen' : 'Project vorschlagen'}: ${sug.project} • ${Math.round(sug.confidence*100)}%`;
  const accept = button(isNew ? 'Projekt erstellen & zuordnen' : 'Zuordnen', ()=>{
    dismissedSuggestions.add(key);
    if (isNew) {
      // Create project then assign
      post({op:'create_project_and_assign', id:id, project:sug.project});
    } else {
      post({op:'project_assign', id:id, project:sug.project});
    }
  });
  const ignore = button('Ignorieren', ()=>{
    dismissedSuggestions.add(key);
    bar.remove();
    if (suggestionBar === bar) suggestionBar = null;
    // Remember the choice server-side so it survives reloads and restarts.
    post({op:'project_suggestion_dismiss', id:id, project:sug.project});
  });
  bar.append(accept, ignore);
  $('messages').append(bar);
  suggestionBar = bar;
  bar.scrollIntoView({block:'nearest'});
  setTimeout(()=>{ bar.remove(); if (suggestionBar === bar) suggestionBar = null; }, 60000);
}
function showTitle() {
  const chat = chats.find(c => c.id === id);
  $('title').textContent = chat?.title || (id ? 'Loading…' : 'New chat');
  $('title').disabled = !chat || !!chat.running;
}

// Enter or leaving the field saves, Escape restores the old title.
function renameInline(chat, host) {
  renaming?.();
  const box = input('text', 'Chat title', chat.title);
  box.maxLength = 200;
  box.className = 'rename';
  box.setAttribute('aria-label', 'Chat title');
  let saving = false;
  const end = () => {
    if (renaming !== end) return;
    renaming = null;
    const refocus = document.activeElement === box;
    host.hidden = false;
    box.remove();
    if (refocus) host.focus();
    if (staleList) sidebar();
  };
  const save = async () => {
    const title = box.value.trim();
    if (saving || renaming !== end) return;
    if (!title || title === chat.title) return end();
    saving = box.readOnly = true;
    try {
      await api('', {op:'rename', id:chat.id, value:title});
      const latest = chats.find(c => c.id === chat.id);
      if (latest) latest.title = title;
      staleList = true;
      end();
      showTitle();
      if (!posting) refresh();
    } catch (err) {
      saving = box.readOnly = false;
      if (renaming === end && document.activeElement === box) {
        box.setCustomValidity(err.message);
        box.reportValidity();
      } else { end(); showError(err.message); }
    }
  };
  box.oninput = () => box.setCustomValidity('');
  box.onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === 'Enter') { e.preventDefault(); save(); }
    if (e.key === 'Escape') { e.preventDefault(); end(); }
  };
  box.onblur = save;
  renaming = end;
  host.hidden = true;
  host.after(box);
  box.focus();
  box.select();
}
$('title').onclick = () => {
  const chat = chats.find(c => c.id === id);
  if (chat) renameInline(chat, $('title'));
};

function openChatMenu(key, anchor) {
  const chat = chats.find(c => c.id === key), menu = $('chatMenu');
  if (!chat || posting) return;
  $('renameChat').disabled = $('deleteChat').disabled = !!chat.running;
  $('chatMenuNote').hidden = !chat.running;
  $('renameChat').onclick = () => {
    menu.close();
    const host = listButton('chat:' + key);
    if (host) renameInline(chat, host);
  };
  $('deleteChat').onclick = () => {
    menu.close();
    confirmDelete(chat.title, () => deleteChat(key));
  };
  menu.showModal();
  const at = anchor.getBoundingClientRect();
  menu.style.left = Math.min(at.left, innerWidth - menu.offsetWidth - 8) + 'px';
  menu.style.top = Math.max(8, Math.min(at.bottom + 4, innerHeight - menu.offsetHeight - 8)) + 'px';
}
// Stays open with the reason if deletion fails. Resolves once it is closed.
function confirmDelete(title, action) {
  const box = $('confirmBox');
  $('confirmText').textContent = `“${title}” will be permanently deleted.`;
  $('confirmError').textContent = '';
  $('confirmDelete').disabled = false;
  $('confirmCancel').onclick = () => box.close();
  $('confirmDelete').onclick = async () => {
    $('confirmDelete').disabled = true;
    try { await action(); box.close(); }
    catch (err) { $('confirmError').textContent = err.message; $('confirmDelete').disabled = false; }
  };
  box.showModal();
  return new Promise(resolve => box.addEventListener('close', resolve, {once:true}));
}
async function deleteChat(key) {
  const scope = chats.find(c => c.id === key)?.project;
  await api('', {op:'delete', id:key});
  chats = chats.filter(c => c.id !== key);
  if (key === id) select('', scope);
  else { sidebar(); if (!posting) refresh(); }
  drafts.delete(key);
}

function showAlerts(next) {
  if (JSON.stringify(next) === JSON.stringify(alerts)) return;
  alerts = next;
  $('alerts').replaceChildren(...alerts.map(a => {
    const toast = element('article', '', a.failed ? 'failed' : '');
    const dismiss = async () => {
      try {
        await api('', {op:'dismiss', id:a.chat_id, turn:a.turn});
        showAlerts(alerts.filter(item => item.turn !== a.turn));
      } catch (err) { showError(err.message); }
    };
    const close = button('×', dismiss);
    close.setAttribute('aria-label', 'Dismiss reminder');
    toast.append(close, element('strong', a.failed ? '⚠ Reminder failed' : '🔔 Reminder'),
      element('div', a.preview), button('Open chat →', () => {
        if (posting) return;
        select(a.chat_id);
        dismiss();
      }));
    return toast;
  }));
  sidebar();
}

const reading = new Set();
async function markVisibleRead() {
  const chat = chats.find(c => c.id === id), scroll = $('scroll');
  if (!chat?.unread || !version || reading.has(chat.unread) || !document.hasFocus() || document.hidden ||
      document.querySelector('dialog[open]') || document.body.classList.contains('drawer') ||
      scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight > 100) return;
  const turn = chat.unread;
  reading.add(turn);
  try {
    await api('', {op:'read', id:chat.id, turn});
    const latest = chats.find(c => c.id === chat.id);
    if (latest?.unread === turn) {
      latest.unread = null;
      sidebar();
    }
  } catch (err) { showError(err.message); }
  finally { reading.delete(turn); }
}
$('scroll').addEventListener('scroll', markVisibleRead);
window.addEventListener('focus', markVisibleRead);
$('panel').addEventListener('close', markVisibleRead);

const picker = $('model');
let catalog = null, pendingModel = '', defaultModel = '', chatModel = '';

const fileDrafts = new Map();
const attachments = () => fileDrafts.get(fileKey()) || [];
let defaultVision = false;
function attachmentIssue(files) {
  if (!files.length) return '';
  if (files.length > 5 || files.reduce((sum, f) => sum + f.size, 0) > 20 * 1024 * 1024)
    return 'Up to 5 files, 20 MiB total.';
  if (files.some(f => !f.size)) return 'Cannot attach empty files.';
  const model = catalog?.find(m => m.id === picker.value);
  if (mediaSpec()) return inputIssue(files);
  if (model && model.output !== 'text') return 'Choose a chat model for attachments.';
  const vision = picker.value === defaultModel ? defaultVision : model?.inputs.includes('image');
  if (files.some(f => /^image\/(png|jpeg|gif|webp|bmp)$/.test(f.type)) && !vision) return 'Choose a model with image input.';
  return '';
}
function showAttachments() {
  const files = attachments();
  showInputMode();
  const tray = $('attachments');
  tray.querySelectorAll('img').forEach(img => URL.revokeObjectURL(img.src));
  tray.replaceChildren(...files.map((file, index) => {
    const chip = button('', () => {
      if (posting) return;
      files.splice(index, 1);
      showAttachments();
    });
    chip.title = 'Remove ' + file.name;
    chip.setAttribute('aria-label', chip.title);
    if (file.type.startsWith('image/')) {
      const img = element('img', '');
      img.alt = '';
      if (file.photo) loadThumb(img, file.photo);
      else img.src = URL.createObjectURL(file);
      chip.append(img);
    }
    chip.append(element('span', inputLabel(index) + file.name), ' ×');
    return chip;
  }));
  if (inputMode() === 'frames' && files.length === 2) tray.append(button('⇄ Swap', () => {
    if (!posting) { files.reverse(); showAttachments(); }
  }));
  $('fileStatus').textContent = attachmentIssue(files) || inputHint(files);
}
function attach(files) {
  if (posting || !files.length) return;
  if (mediaSpec() && !inputMode()) inferMode(files);
  const next = [...attachments(), ...files];
  if (next.length > 5 || next.reduce((sum, f) => sum + f.size, 0) > 20 * 1024 * 1024 || files.some(f => !f.size)) {
    $('fileStatus').textContent = attachmentIssue(next);
    return;
  }
  fileDrafts.set(fileKey(), next);
  showAttachments();
  $('prompt').focus();
}
$('attach').onclick = () => { if (!posting) $('files').click(); };
$('files').onchange = e => { attach([...e.target.files]); e.target.value = ''; };

async function uploadAttachments(files, status = $('fileStatus')) {
  const names = [];
  for (const file of files) {
    status.textContent = `Uploading ${names.length + 1}/${files.length}…`;
    const response = await fetch('/upload?' + new URLSearchParams({name:file.name}), {
      method:'POST', headers:{Authorization:'Bearer ' + token}, body:file,
      redirect:'error', signal:AbortSignal.timeout(120000)
    });
    if (!response.ok) throw new Error(await response.text());
    names.push((await response.json()).name);
  }
  status.textContent = 'Sending…';
  return names;
}

function showModels() {
  picker.value = pendingModel || chatModel || defaultModel;
  picker.disabled = posting;
  const spec = catalog?.find(m => m.id === picker.value);
  const label = spec?.name || picker.value || 'Model';
  const missing = !spec && picker.value !== defaultModel;
  $('modelName').textContent = missing ? 'Unavailable · ' + label : label;
  picker.title = `Choose model (Alt+M) · ${picker.value}`;
  picker.setAttribute('aria-label', `Choose model: ${label}`);
  showAttachments();
  const kind = spec?.output || 'text';
  updateMediaButton(spec);
  const prompts = {speech:'Enter the words to speak', music:'Describe the music',
    image:'Describe an image', video:'Describe a video'};
  $('prompt').placeholder = prompts[kind] || (project ? `Message in ${project}...` : 'Message Axiomant...');
  $('mediaBar').hidden = $('inputMode').hidden && $('mediaOptions').hidden;
}

function select(next, scope = project) {
  if (posting) return;
  renaming?.();
  drafts.set(draftKey(), $('prompt').value);
  project = chats.find(c => c.id === next)?.project ?? scope;
  $('project').value = project;
  $('edit').hidden = !next;
  $('shield').hidden = true;
  id = next;
  showAttachments();
  activeTurn = null;
  stopping = false;
  updateSend();
  pendingModel = chatModel = '';
  picker.disabled = true;
  $('mediaBar').hidden = true;
  $('prompt').value = drafts.get(draftKey()) || '';
  $('suggestions').hidden = true;
  document.body.classList.remove('drawer');
  $('welcome').hidden = !!id;
  $('roundLimit').hidden = $('review').hidden = $('activity').hidden = $('send').disabled = true;
  $('messages').replaceChildren();
  $('title').textContent = id ? 'Loading…' : 'New chat';
  $('title').disabled = true;
  version = '';
  sidebar();
  refresh();
}

// Media requests need the same bearer authorization as the chat. Use local
// blob URLs for native playback/seeking; don't put credentials in URLs.
async function loadMedia(figure) {
  const name = figure.dataset.file;
  const controller = new AbortController();
  figure.controller = controller;
  try {
    const response = await fetch('/files/' + encodeURIComponent(name), {
      headers: {Authorization:'Bearer ' + token}, signal:controller.signal,
      redirect:'error', cache:'no-store'
    });
    if (!response.ok) throw new Error('File unavailable');
    const blob = await response.blob();
    if (!figure.isConnected) return;
    const tag = {'image/png':'img', 'image/jpeg':'img', 'image/webp':'img', 'audio/mpeg':'audio', 'audio/wav':'audio', 'video/mp4':'video'}[blob.type];
    if (!tag) throw new Error('Unexpected file type');
    const player = element(tag, '');
    if (tag === 'img') player.alt = 'Generated image';
    else { player.controls = true; player.playsInline = true; }
    const link = element('a', 'Download ' + name.split('.').pop().toUpperCase());
    figure.url = URL.createObjectURL(blob);
    link.href = player.src = figure.url;
    link.download = name;
    figure.replaceChildren(player, link);
  } catch (err) {
    if (figure.isConnected) figure.replaceChildren(button('File unavailable. Retry', () => loadMedia(figure)));
  }
}
const mediaObserver = new IntersectionObserver(entries => {
  for (const entry of entries) if (entry.isIntersecting) {
    mediaObserver.unobserve(entry.target);
    loadMedia(entry.target);
  }
}, {rootMargin:'250px'});
new MutationObserver(records => {
  for (const record of records) for (const node of record.removedNodes) {
    for (const figure of node.querySelectorAll?.('figure.media') || []) {
      mediaObserver.unobserve(figure);
      figure.controller?.abort();
      if (figure.url) URL.revokeObjectURL(figure.url);
    }
  }
}).observe($('messages'), {childList:true});

// Live stats of the current round, most interesting first: generation
// rate, prefill, tool time, then the whole-turn clock when there is room.
function statsSegments(s) {
  const parts = [];
  if (s.tok_s) parts.push(`⚡ ${Number(s.tok_s).toFixed(1)} tok/s${s.tok_est ? ' ~' : ''}`);
  if (s.ttft) parts.push(`⏳ ${Number(s.ttft).toFixed(2)}s prefill`);
  if (s.tool_s) parts.push(`🔧 ${Number(s.tool_s).toFixed(1)}s tools`);
  if (s.turn_s) parts.push(`⏱ ${Number(s.turn_s).toFixed(1)}s turn`);
  return parts;
}

// The saved summary under a finished answer: chat-wide averages and totals.
// tok/s is the average over all generation time, every other value the
// accumulated total across all turns of the conversation.
function summarySegments(item) {
  const s = item.totals || item.stats || {};
  const parts = [];
  if (s.tok_s) parts.push(`⚡ ${Number(s.tok_s).toFixed(1)} tok/s avg${s.tok_est ? ' ~' : ''}`);
  if (s.ttft) parts.push(`⏳ ${Number(s.ttft).toFixed(2)}s prefill ges.`);
  if (s.tool_s) parts.push(`🔧 ${Number(s.tool_s).toFixed(1)}s tools ges.`);
  if (item.stats && item.stats.turn_s) parts.push(`⏱ ${Number(item.stats.turn_s).toFixed(1)}s turn`);
  if (s.prompt_tokens) parts.push(`↑ ${s.prompt_tokens} prompt ges.`);
  if (s.completion_tokens) parts.push(`↓ ${s.completion_tokens} gen ges.`);
  return parts;
}

function formatSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ['KiB', 'MiB', 'GiB'];
  let value = n / 1024, i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[i]}`;
}

// A shared file becomes a proper download card instead of a bare link. The
// token is opaque; the browser fetches with the chat's bearer authorization.
function downloadCard(share) {
  const card = element('div', '', 'download-card');
  const icon = element('div', '⬇', 'dl-icon');
  const body = element('div', '', 'dl-body');
  // Display the friendly title when there is one; the download itself always
  // keeps the original file name with its extension.
  body.append(element('div', String(share.title || share.name), 'dl-name'));
  body.append(element('small', `Bereit zum Download · ${formatSize(share.size)}`, 'dl-meta'));
  const btn = button('Download', async () => {
    btn.disabled = true;
    const original = btn.textContent;
    try {
      const response = await fetch('/download/' + encodeURIComponent(share.token), {
        headers: {Authorization: 'Bearer ' + token}, redirect: 'error', cache: 'no-store'});
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = element('a', '');
      link.href = url;
      link.download = String(share.name);
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch {
      btn.textContent = 'Fehlgeschlagen — erneut versuchen';
      btn.disabled = false;
      return;
    }
    btn.textContent = 'Gespeichert ✓';
    setTimeout(() => { btn.textContent = original; }, 4000);
  }, 'accent dl-button');
  card.append(icon, body, btn);
  return card;
}

// Keep streaming collapsible output in place. Replacing its <pre> resets
// the reader's scroll position on every poll, even when they are inspecting
// earlier reasoning instead of following the newest tokens.
function updateMessage(old, item) {
  const {text, label, ok} = item;
  const [summary, body] = old.children;
  const position = body.scrollTop;
  const follow = body.scrollHeight - position - body.clientHeight <= 4;
  summary.textContent = label || 'Reasoning';
  summary.classList.toggle('failed', ok === false);
  if (body.textContent !== text) body.textContent = text;
  if (follow) body.scrollTop = body.scrollHeight;
  else body.scrollTop = position;
}

function message(item) {
  const {role, text, label, ok} = item;
  if (role === 'tool' || role === 'thinking') {
    if (item.share && typeof item.share.token === 'string') {
      const wrapper = element('div', '', 'share-wrap');
      wrapper.append(downloadCard(item.share));
      const details = element('details', '');
      details.open = false;
      details.append(element('summary', label || 'share_file', ok === false ? 'failed' : ''), element('pre', text));
      wrapper.append(details);
      return wrapper;
    }
    const node = element('details', '');
    node.open = !folding[role] || ok === false;
    node.append(element('summary', label || 'Reasoning', ok === false ? 'failed' : ''), element('pre', text));
    return node;
  }
  if (role !== 'assistant') {
    const wrap = element('div', '');
    const article = element('article', text, role);
    if (item.mediaLabels) article.append(element('small', item.mediaLabels.join('  /  '), 'ref-history'));
    wrap.append(article);
    if (item.ts) wrap.append(element('time', timeLabel(item.ts), 'msgtime'));
    return wrap;
  }
  const node = element('article', '');
  const author = element('div', '', 'author');
  author.append(element('strong', 'Axiomant', 'author-brand'));
  if (item.model) author.append(document.createTextNode(` / ${item.model}`));
  node.append(author);
  if (item.media) {
    const figure = element('figure', 'Loading generated media...', 'media');
    node.append(figure);
    figure.dataset.file = item.media;
    mediaObserver.observe(figure);
  } else if (!item.nodes) node.append(text);
  else renderMarkdown(node, item.nodes);
  // A finished turn keeps its summary under the answer: chat-wide tok/s
  // average, every other value as its total. The live strip is hidden as
  // soon as the turn ends.
  if (item.stats || item.totals || item.ts) {
    const parts = summarySegments(item);
    if (item.ts) parts.unshift(timeLabel(item.ts));
    if (parts.length) {
      const summary = element('div', '');
      summary.className = 'turnstats';
      parts.forEach(p => summary.append(element('span', p, 'seg')));
      node.append(summary);
    }
  }
  return node;
}

// Compact chat timestamps: today shows the clock, older messages the date.
function timeLabel(ts) {
  const d = new Date(ts * 1000);
  if (isNaN(d)) return '';
  const sameYear = d.getFullYear() === new Date().getFullYear();
  const date = d.toLocaleDateString(undefined, sameYear
    ? {day: '2-digit', month: '2-digit'}
    : {day: '2-digit', month: '2-digit', year: '2-digit'});
  const clock = d.toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'});
  return `${date} ${clock}`;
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
  const projectsChanged = JSON.stringify(projects) !== JSON.stringify(data.projects);
  projects = data.projects;
  const refold = folding.tool !== data.foldTools || folding.thinking !== data.foldThinking;
  folding = {tool: data.foldTools, thinking: data.foldThinking};
  const current = data.chats.find(c => c.id === id);
  if (current) project = current.project;
  if ($('project').dataset.key !== JSON.stringify(projects)) {
    $('project').replaceChildren(new Option('No project', ''), ...Object.keys(projects).map(k => new Option(k, k)),
      new Option('+ New project…', NEW_PROJECT));
    $('project').dataset.key = JSON.stringify(projects);
  }
  $('project').value = project;
  $('project').title = projects[project] || 'Default working directory';
  // Project auto suggestion handling
  if (data.projectSuggestion && data.projectSuggestion.project) {
    const sug = data.projectSuggestion;
    if (sug.auto) {
      // auto assigned, just update UI
      project = sug.project;
      $('project').value = project;
    } else {
      // show toast suggestion
      showProjectSuggestion(sug);
    }
  }

  defaultVision = data.vision;
  if (data.models || defaultModel !== data.model || chatModel !== data.chatModel || picker.disabled) {
    if (data.models) catalog = data.models;
    defaultModel = data.model;
    chatModel = data.chatModel;
    showModels();
  }
  if (data.chats && (projectsChanged || JSON.stringify(chats) !== JSON.stringify(data.chats) || !version)) {
    chats = data.chats;
    sidebar();
    showTitle();
  }
  // Keep the tickets panel in sync with the active project.
  if (panel.open && $('panelTitle').textContent === 'Tickets & queue' && !fields.inert) {
    const shown = project;
    if (shown !== ticketsPanelProject) { ticketsPanelProject = shown; ticketsPanel(); }
  }
  activeTurn = data.turn || null;
  stopping = !!data.stopping;
  updateSend();
  showError(data.error || '');
  $('activity').hidden = !data.active;
  // stats
  const statsEl = $('stats');
  if (data.stats && data.active) {
    const s = data.stats;
    const parts = statsSegments(s);
    if (s.prompt_tokens) parts.push(`↑ ${s.prompt_tokens} prompt`);
    if (s.completion_tokens) parts.push(`↓ ${s.completion_tokens} gen`);
    statsEl.hidden = parts.length === 0;
    statsEl.innerHTML = parts.map(p => `<span class="seg">${p}</span>`).join(' · ');
    // mobile toggle via tap
    if (!statsEl.dataset.bound) {
      statsEl.addEventListener('click', () => { statsEl.hidden = !statsEl.hidden; });
      statsEl.dataset.bound = '1';
    }
  } else {
    statsEl.hidden = true;
  }

  showActivity(data);
  if ($('modelsMenu').open) updateDefaultButtons();
  $('activity').onclick = () => { if (!activeTurn) select(data.active); };
  showPolicy(data);
  // Unchanged polls omit the transcript and its associated decision.
  if (data.items || activeTurn || !id) {
    $('roundLimit').hidden = !data.roundLimit;
    if (data.roundLimit) {
      const {limit, revision, decision} = data.roundLimit;
      $('roundQuestion').textContent = `Tool round limit reached (${limit}). Continue working?`;
      $('finishRounds').onclick = () => post({op:'finish_rounds', id, revision, decision});
      $('continueRounds').onclick = () => post({op:'continue_rounds', id, revision, decision});
    }
  }
  if (!$('roundLimit').hidden) $('continueRounds').textContent = `Continue · up to ${data.nextRounds} more`;
  $('review').hidden = !data.approval;
  if (data.approval) {
    $('command').textContent = data.approval.label.replace(/[\u0000-\u0009\u000b-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g,
      c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
    $('allowChat').hidden = !data.approval.canTrustChat;
    $('allowChat').onclick = () => {
      if (confirmAuto(data.approval.kind, 'this chat')) post({id:data.approval.id, allow:true, scope:'chat'});
    };
    const always = $('allowAlways');
    always.hidden = !data.approval.canTrustChat;
    always.textContent = 'Always allow: ' + ({shell:'all shell commands', mcp:'all MCP tools'}[data.approval.kind] || otherPolicies[data.approval.kind] || '');
    always.onclick = () => {
      if (confirmAuto(data.approval.kind, 'all web chats')) post({id:data.approval.id, allow:true, scope:'global'});
    };
    $('allow').onclick = () => post({id: data.approval.id, allow: true});
    $('deny').onclick = () => post({id: data.approval.id, allow: false});
  }
  if (typeof noteStoryChange === 'function') for (const [index, item] of (data.items || []).entries()) noteStoryChange(item, index);
  if (typeof syncStoryPanel === 'function') syncStoryPanel();
  if (!data.items) return;
  const scroll = $('scroll'), list = $('messages');
  const follow = !version || scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 100;
  version = data.version;
  const offset = data.offset || 0;
  while (list.childElementCount > offset + data.items.length) list.lastChild.remove();
  data.items.forEach((item, i) => {
    const old = list.children[i + offset], key = JSON.stringify(item);
    if (!refold && old?.dataset.key === key) return;
    const collapsible = ['tool', 'thinking'].includes(item.role) &&
      !(item.share && typeof item.share.token === 'string');
    if (!refold && collapsible && old?.tagName === 'DETAILS' && old.children.length === 2) {
      old.dataset.key = key;
      updateMessage(old, item);
    } else {
      const node = message(item);
      node.dataset.key = key;
      if (old) old.replaceWith(node); else list.append(node);
    }
  });
  if (follow) scroll.scrollTop = scroll.scrollHeight;
}

async function refresh() {
  clearTimeout(timer);
  const current = ++generation;
  try {
    const query = new URLSearchParams({id, version});
    if (!catalog || !chatModel) query.set('models', '1');
    const data = await api('?' + query);
    if (generation !== current) return;
    render(data);
    showAlerts(data.alerts);
    if ($('gate').open) {
      $('gate').close();
      $('token').value = '';
      if (data.active) return select(data.active);
    }
    markVisibleRead();
    timer = setTimeout(refresh, data.active ? 500 : 5000);
  } catch (err) {
    if (generation !== current) return;
    if (id && err.message === 'Chat not found') return select('');
    if ($('gate').open) $('loginError').textContent = err.message;
    else {
      showError(err.message + ' — retrying…');
      timer = setTimeout(refresh, 4000);
    }
  }
}

async function post(body) {
  if (posting) return;
  posting = $('send').disabled = true;
  $('inputMode').disabled = true;
  clearTimeout(timer);
  generation++;
  $('prompt').readOnly = picker.disabled = $('mediaOptions').disabled = true;
  try {
    if (body.prompt && attachments().length) {
      if (mediaSpec()) body.mediaInput = await mediaPayload();
      else body.attachments = await uploadAttachments(attachments());
    }
    const result = await api('', body);
    posting = false;
    if (body.prompt) {
      rememberModel(body.model);
      fileDrafts.delete(fileKey());
      inputModes.delete(fileKey());
      if (!id) {
        if (body.options) settingsByChat.set(settingsKey(body.model, result.id), body.options);
        settingsByChat.delete(settingsKey(body.model));
      }
      $('prompt').value = '';
      select(result.id);
    } else {
      $('review').hidden = true;
      refresh();
    }
  } catch (err) {
    posting = picker.disabled = $('send').disabled = false;
    showAttachments();
    showError(err.message);
    if (err.message === 'This decision is no longer available' || err.message === 'This turn has ended') {
      // The server has newer state. Reload it instead of leaving a stale
      // decision or Stop button blocking the composer.
      version = '';
      showError('The chat changed. Reloading the latest state…');
    }
    timer = setTimeout(refresh, 1000);
  } finally {
    $('inputMode').disabled = false;
    $('prompt').readOnly = $('mediaOptions').disabled = false;
    updateSend();
  }
}

// Keep the Markdown source as the only value used by drafts, commands and send.
// Code fences and block quotes are styled in place and stay editable.
const composerSource = $('prompt');
const composerNativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
const composerTouch = matchMedia('(pointer: coarse)').matches;
const composerEditor = composerTouch ? null : CodeMirror.fromTextArea(composerSource, {
  mode: 'null', lineWrapping: true, lineNumbers: false, viewportMargin: Infinity,
  extraKeys: {'Shift-Enter': 'newlineAndIndent'},
  placeholder: composerSource.placeholder, screenReaderLabel: 'Message'
});
if (composerEditor) {
  composerEditor.setSize(null, 'auto');
  composerEditor.getWrapperElement().classList.add('composer-editor');
  composerEditor.getInputField().addEventListener('paste', e => {
    const files = [...(e.clipboardData?.files || [])];
    if (!files.length) return;
    e.preventDefault();
    attach(files);
  });
  composerSource.addEventListener('input', () => {
    if (composerSyncing) return;
    if (composerSource.value !== composerEditor.getValue()) {
      composerSyncing = true;
      composerEditor.setValue(composerSource.value);
      composerSyncing = false;
    }
  });
  composerSource.addEventListener('change', () => composerEditor.refresh());
  composerSource.addEventListener('invalid', () => composerEditor.focus());
  Object.defineProperty(composerSource, 'readOnly', {
    get() { return composerEditor.getOption('readOnly'); },
    set(value) { composerEditor.setOption('readOnly', value); }
  });
  Object.defineProperty(composerSource, 'placeholder', {
    get() { return composerEditor.getOption('placeholder'); },
    set(value) { composerEditor.setOption('placeholder', value); }
  });
  Object.defineProperty(composerSource, 'value', {
    get() { return composerEditor.getValue(); },
    set(value) {
      composerSyncing = true;
      composerEditor.setValue(String(value ?? ''));
      composerNativeValue.set.call(composerSource, composerEditor.getValue());
      composerSyncing = false;
      composerSource.dispatchEvent(new Event('input', {bubbles:true}));
    }
  });
}
const composer = composerSource;
const composerDecorations = new WeakMap();

// One entry per styled line. Markers stay in the text: they are only hidden
// while the cursor is outside their block, so every line remains editable.
function composerLineStyles(lines, isActive) {
  const styles = new Map();
  if (lines[0].startsWith('/')) return styles;
  const add = (kind, from, to, marker) => {
    const active = isActive(from, to);
    for (let i = from; i <= to; i++) {
      const classes = [`composer-${kind}`];
      if (i === from) classes.push('composer-first');
      if (i === to) classes.push('composer-last');
      styles.set(i, {classes, ...marker(i, active)});
    }
  };
  for (let i = 0; i < lines.length; i++) {
    const opening = lines[i].match(/^( {0,3})(`{3,}|~{3,})(.*)$/);
    if (opening && !(opening[2][0] === '`' && opening[3].includes('`'))) {
      const start = i, fence = opening[2];
      const closes = line => {
        const match = line.match(/^ {0,3}(`{3,}|~{3,})\s*$/);
        return match && match[1][0] === fence[0] && match[1].length >= fence.length;
      };
      let end = start + 1;
      while (end < lines.length && !closes(lines[end])) end++;
      const closed = end < lines.length;
      i = closed ? end : lines.length - 1;
      add('code', start, i, (line, active) => {
        if (line !== start && !(closed && line === end)) return {};
        const label = line === start && opening[3].trim();
        return {fence:true, to:label ? opening[1].length + fence.length : lines[line].length,
                mark:active ? 'dim' : label ? 'collapse' : 'hide'};
      });
    } else if (/^ {0,3}>/.test(lines[i])) {
      const start = i;
      while (i + 1 < lines.length && /^ {0,3}>/.test(lines[i + 1])) i++;
      add('quote', start, i, (line, active) => ({
        to:lines[line].match(/^ {0,3}> ?/)[0].length, mark:active ? 'dim' : 'hide', quote:true
      }));
    }
  }
  return styles;
}

function updateComposerPreview() {
  const selections = composerEditor.hasFocus() ? composerEditor.listSelections() : [];
  const styles = composerLineStyles(composerEditor.getValue().split('\n'), (from, to) =>
    selections.some(range => range.from().line <= to && range.to().line >= from));
  composerEditor.operation(() => composerEditor.eachLine(handle => {
    const line = composerEditor.getLineNumber(handle), style = styles.get(line);
    const old = composerDecorations.get(handle), key = JSON.stringify(style);
    if (!style && !old) return;
    // Leave unchanged lines alone; redrawing them can interrupt mobile input.
    const range = old?.mark?.find();
    if (old?.key === key && (!old.mark || range && range.from.ch === 0 && range.to.ch === style.to)) return;
    if (old) {
      old.mark?.clear();
      for (const [where, name] of old.classes) composerEditor.removeLineClass(handle, where, name);
      composerDecorations.delete(handle);
    }
    if (!style) return;
    const classes = style.classes.flatMap(name => [['background', name], ['wrap', name]]);
    if (style.fence) classes.push(['wrap', 'composer-fence']);
    for (const [where, name] of classes) composerEditor.addLineClass(handle, where, name);
    const mark = style.mark && composerEditor.markText({line, ch:0}, {line, ch:style.to},
      style.mark === 'collapse' ? {collapsed:true}
        : {className:`composer-marker-${style.mark}${style.quote ? ' composer-quote-marker' : ''}`});
    composerDecorations.set(handle, {key, classes, mark});
  }));
}
let composerSyncing = false;
composerEditor?.on('change', () => {
  if (composerSyncing) return;
  composerSyncing = true;
  composerNativeValue.set.call(composerSource, composerEditor.getValue());
  composerSource.dispatchEvent(new Event('input', {bubbles:true}));
  composerSyncing = false;
  composer.oninput?.();
});
if (composerEditor) {
  for (const event of ['changes', 'cursorActivity', 'focus', 'blur'])
    composerEditor.on(event, updateComposerPreview);
  updateComposerPreview();
}

$('gate').showModal();
$('gate').oncancel = e => e.preventDefault();
// Show when the running version was deployed, so a restart during an update
// is visible before any token is entered.
fetch('/release').then(r => r.ok ? r.json() : {}).then(info => {
  if (!info || !info.deployed) return;
  const d = new Date(info.deployed * 1000);
  const when = d.toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'});
  $('deployInfo').textContent = `Running version deployed ${when}` + (info.sha ? ` (${info.sha})` : '');
}).catch(() => {});
$('login').onsubmit = e => {
  e.preventDefault();
  token = $('token').value.trim();
  refresh();
};
$('compose').onsubmit = e => {
  e.preventDefault();
  const prompt = $('prompt').value.trim() || (attachments().length ? 'Please examine the attachments.' : '');
  if (!prompt || posting) return;
  if (prompt.startsWith('/') && !prompt.startsWith('//')) return runCommand(prompt);
  if (!activeTurn && !$('send').disabled && !picker.disabled) {
    const issue = attachmentIssue(attachments()) || (inputMode() && !attachments().length ? 'Add a file or choose text only.' : '');
    if (issue) { $('fileStatus').textContent = issue; return; }
    post({id, prompt:prompt.startsWith('//') ? prompt.slice(1) : prompt, project, model:picker.value,
          options:settingsByChat.get(settingsKey(picker.value))});
  }
};
composerEditor?.on('keydown', (editor, e) => {
  if (commandKey(e)) return;
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(pointer:fine)').matches) {
    e.preventDefault();
    $('compose').requestSubmit();
  }
});
composerSource.addEventListener('keydown', e => {
  if (composerEditor || commandKey(e)) return;
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(pointer:fine)').matches) {
    e.preventDefault();
    $('compose').requestSubmit();
  }
});
composerSource.addEventListener('paste', e => {
  if (composerEditor) return;
  const files = [...(e.clipboardData?.files || [])];
  if (!files.length) return;
  e.preventDefault();
  attach(files);
});
$('new').onclick = () => newChat();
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
  delete panel.dataset.storyOwner;
  const gen = ++panelGeneration;
  document.body.classList.remove('drawer');
  $('panelTitle').textContent = title;
  $('feedback').textContent = 'Loading…';
  fields.replaceChildren();
  if (!panel.open) panel.showModal();
  try {
    const info = await api('?' + new URLSearchParams({controls:'1', id}));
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
const otherPolicies = {test_screenshot:'test screenshots', schedule_reminder:'creating reminders', list_reminders:'listing reminders',
  cancel_reminder:'cancelling reminders', remember:'saving memories', forget_memory:'forgetting memories',
  share_file:'sharing files for download', create_project:'creating projects',
  move_chat:'moving chats between projects'};
function confirmAuto(kind, scope) {
  if (otherPolicies[kind]) return true;  // Narrow, clearly labelled actions.
  const warning = kind === 'mcp'
    ? 'ALL MCP tools on current and future connectors can run without asking, including tools that modify data or send information to other services.'
    : 'The model can run arbitrary shell commands as the server account, including deleting files or reading secrets.';
  return confirm(`Enable auto-approval for ${scope} across devices and restarts? ${warning} Only enable this for trusted work.`);
}
function approvalSettings(info, chatId) {
  for (const [kind, label, policy] of [['shell','Shell commands',info.shell], ['mcp','MCP tools',info.mcpPolicy]]) {
    if (policy.locked) {
      fields.append(element('small', `${label}: ${policy.enabled ? 'approval required' : 'disabled'} by server.`));
      continue;
    }
    const choices = [['Ask every time','ask'], ['Auto-approve','auto']];
    if (chatId) choices.unshift([`Use global default (${policy.default === 'auto' ? 'auto-approve' : 'ask'})`, 'inherit']);
    const mode = choose(choices);
    mode.value = chatId ? policy.override : policy.default;
    form(`Save ${kind === 'mcp' ? 'MCP' : 'shell'} policy`, () => {
      if ((mode.value === 'auto' || (mode.value === 'inherit' && policy.default === 'auto')) &&
          !confirmAuto(kind, chatId ? 'this chat' : 'all web chats using the global default')) return;
      const target = chatId ? {scope:'chat', id:chatId} : {scope:'global'};
      manage({op:kind + '_policy', ...target, mode:mode.value}, () => panel.close());
    }, field(label + (chatId ? ' in this chat' : ' - global web default'), mode));
  }
  fields.append(element('h3', 'Other actions'));
  for (const [kind, label] of Object.entries(otherPolicies)) {
    const policy = info.policies[kind];
    if (policy.locked) continue;
    const choices = [['Ask every time','ask'], ['Always allow','auto']];
    if (chatId) choices.unshift([`Use global default (${policy.default === 'auto' ? 'always allow' : 'ask'})`, 'inherit']);
    const mode = choose(choices);
    mode.value = chatId ? policy.override : policy.default;
    mode.onchange = () => manage({op:'tool_policy', kind, mode:mode.value,
      ...(chatId ? {scope:'chat', id:chatId} : {scope:'global'})}, result => Object.assign(policy, result));
    fields.append(field(label[0].toUpperCase() + label.slice(1), mode));
  }
  fields.append(element('small','Test screenshots: only images directly in ~/axiomant/test-screenshots. Applies to interactive web chats. Pending requests still need an answer.'));
}
$('edit').onclick = () => $('shield').click();
$('project').onchange = e => {
  if (e.target.value !== NEW_PROJECT) return setProject(e.target.value);
  e.target.value = project;
  $('projects').click();
};
$('projects').onclick = () => openPanel('Projects', info => {
  const name = input('text', 'e.g. website'), path = input('text', '/srv/website');
  const existing = element('details', ''), preview = element('small', '');
  existing.append(element('summary', 'Use an existing directory'), field('Directory on the server', path));
  name.maxLength = 64;
  name.autocapitalize = 'none';
  form('Create project', () => {
    const body = existing.open ? {op:'project', id:name.value, value:path.value} : {op:'create_project', id:name.value, value:''};
    manage(body, result => { panel.close(); newChat(result.project); });
  }, field('Name', name), preview, existing);
  const update = () => {
    path.disabled = !existing.open;
    preview.hidden = existing.open;
    const sep = info.projectBase.includes('\\') ? '\\' : '/';
    const base = info.projectBase.endsWith(sep) ? info.projectBase : info.projectBase + sep;
    preview.textContent = `New directory on server: ${base}${name.value.trim().toLowerCase() || '<name>'}`;
    name.form.querySelector('button').textContent = existing.open ? 'Link project' : 'Create project';
  };
  existing.ontoggle = name.oninput = update;
  update();
  const entries = Object.entries(info.projects);
  if (entries.length) fields.append(element('h3', 'New chat in…'));
  for (const [key, directory] of entries) {
    fields.append(button(`${key}  ·  ${directory}`, () => { panel.close(); newChat(key); }, 'row'));
  }
  name.focus();
});
async function maintenancePanel(action = 'status') {
  const gen = ++panelGeneration;
  $('panelTitle').textContent = 'System & maintenance';
  fields.replaceChildren();
  $('feedback').textContent = 'Checking storage…';
  try {
    const report = await api('', {op:'maintenance', action});
    if (gen !== panelGeneration) return;
    $('feedback').textContent = action === 'backup' ? 'Backup created and verified' : '';
    fields.append(element('strong', `Axiomant ${report.version} · ${report.build.slice(0,10)}`),
      element('p', `${report.healthy ? 'Ready' : 'Check installation'} · Python ${report.python} · ${(report.freeBytes/2**30).toFixed(1)} GiB free`));
    if (report.macos) fields.append(element('h3','macOS advisory'),element('small',report.macos.summary));
    for (const [kind, db] of Object.entries(report.databases)) {
      fields.append(element('h3', `${kind} · ${(report.sizes[kind]/2**20).toFixed(1)} MiB`),
        element('small', db.exists ? `Schema ${db.current}/${db.target}` : 'Not initialized'));
      for (const entry of db.history) fields.append(element('div',`${entry.applied} UTC · ${entry.step}`));
    }
    fields.append(element('h3','Connectors'));
    for (const server of report.mcp.servers) fields.append(element('div', `${server.name} · ${server.status} · ${server.tools.length} tools`));
    fields.append(element('h3','Local snapshots'), element('small','Includes configuration, chats, reminders and reference photos. No generated media or project files.'),
      button('Create backup', () => maintenancePanel('backup'), 'row'));
    for (const name of report.backups) fields.append(element('div', name));
  } catch (err) { if (gen === panelGeneration) $('feedback').textContent = err.message; }
}
// Title model and cadence are saved together as one validated server operation.
function titleSettings(info) {
  if (!catalog) return;
  fields.append(element('h3', 'Chat titles'));
  const spec = key => info.settings.find(s => s.key === key);
  const models = choose([['Each chat’s own model', ''], ...catalog.map(m => [m.name || m.id, m.id])]);
  models.value = spec('titles.model').value ?? '';
  const when = choose([
    ['After the first message', 'first'],
    ['Every N messages', 'every'],
    ['Never', 'never'],
  ]);
  const mode = spec('titles.mode').value ?? 'first';
  when.value = ['never', 'first'].includes(mode) ? mode : 'every';
  const every = input('number', '5', /^\d+$/.test(mode) ? mode : '');
  every.min = 2;
  every.max = 999;
  fields.append(field('Model that writes titles', models), field('Titles change', when),
    field('Messages between title updates (when “Every N messages”)', every),
    element('small', 'Only user and assistant text is sent to it. Manual names always stay.'));
  form('Save title settings', () => {
    const modeValue = when.value === 'every' ? every.value.trim() : when.value;
    if (when.value === 'every' && (!/^\d+$/.test(modeValue) || Number(modeValue) < 2 || Number(modeValue) > 999)) {
      $('feedback').textContent = 'Choose a whole number from 2 to 999.';
      return;
    }
    manage({op:'setting', id:'titles', value:{model:models.value, mode:modeValue}}, () => panel.close());
  });
}

$('settings').onclick = () => openPanel('Settings', info => {
  fields.append(button('System & maintenance', () => maintenancePanel(), 'row'));
  approvalSettings(info);
  const rounds = info.settings.find(s => s.key === 'llm.max_tool_rounds');
  const limit = input('number', '200', rounds.value);
  limit.min = 1;
  form('Save tool round limit', () => {
    manage({op:'setting', id:rounds.key, value:limit.value}, () => {});
  }, field('Tool rounds per message', limit),
    element('small', 'Default: 200. At the limit, Axiomant reports progress and asks before continuing.'));
  titleSettings(info);
  fields.append(element('h3', 'Other settings'));
  const settings = info.settings.filter(s => s !== rounds && !s.key.startsWith('titles.'));
  const keys = choose(settings.map(s => [s.key, s.key]));
  const description = element('small', ''), editor = element('div', '');
  let control;
  keys.onchange = () => {
    const spec = settings[keys.selectedIndex];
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
    const entry = settings[keys.selectedIndex], value = control.value;
    manage({op:'setting', id:entry.key, value}, () => { entry.value = value; });
  }, field('Setting', keys), description, editor);
  fields.append(element('small', 'Applies immediately. Credentials, endpoints, tool permissions and service startup options are managed on the server.'));
});
$('shares').onclick = () => openPanel('Shared files', info => {
  const reload = () => $('shares').click();
  if (!(info.shares || []).length) {
    fields.append(element('p', 'No shared files yet. Ask me to share a file and it will appear here with a download button.'));
  }
  for (const share of info.shares || []) {
    const card = element('section', '', 'share-wrap');
    card.append(downloadCard(share));
    const when = new Date(share.created * 1000).toLocaleString();
    card.append(element('small', 'Expires ' + when + ' (+7 days)'));
    fields.append(card);
  }
  fields.append(button('Refresh list', reload));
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
    const source = choose([['No inherited chat permissions', ''], ...chats.map(c => [c.title, c.id])]);
    source.value = id;
    const futureChoices = info.futurePermissions.map(k => {
      const row = element('label', '');
      const check = element('input', ''); check.type = 'checkbox'; check.value = k;
      row.append(check, document.createTextNode(' ' + k));
      return [row, check];
    });
    form('Schedule turn', () => {
      let requested = [];
      try {
        const parsed = JSON.parse(prompt.value);
        if (parsed && Array.isArray(parsed.future_permissions)) requested = parsed.future_permissions;
      } catch { /* Ordinary reminder text. */ }
      const approved = futureChoices.filter(([, check]) => check.checked).map(([, check]) => check.value)
        .filter(k => requested.includes(k));
      if (approved.length && !confirm(`Approve future permissions for this reminder only: ${approved.join(', ')}?`)) return;
      manage({op:'schedule', id:target.value, source:source.value, value:prompt.value,
        trigger:new Date(when.value).toISOString(), repeat:repeat.value,
        requested, approved}, reload);
    },
      field('Instruction', prompt), field(`When · ${Intl.DateTimeFormat().resolvedOptions().timeZone}`, when),
      field('Repeat interval', repeat), field('Destination', target),
      field('Permissions inherited from', source),
      element('fieldset', '', [...futureChoices.map(([row]) => row),
        element('small', 'Only categories requested by the model can be approved here. This grants them for this reminder only; server locks still apply.')]));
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

// -- Tickets & processing queue ------------------------------------------------
// Status machine mirrored from Database._TICKET_TRANSITIONS. 'running' is
// owned by the queue worker, so manual transitions never target it.
const TICKET_FLOW = {
  draft: ['ready', 'needs-human'],
  ready: ['needs-human', 'blocked'],
  running: ['review', 'needs-human', 'blocked'],
  review: ['done'],
  'needs-human': ['ready', 'draft'],
  blocked: ['ready', 'needs-human'],
  done: [],
};
const STATUS_LABEL = {draft: 'Draft', ready: 'Ready', running: 'Running', review: 'In review',
  done: 'Done', 'needs-human': 'Needs human', blocked: 'Blocked'};
function ticketActions(t) {
  // Buttons offered per status; all map to the same validated API call.
  const out = [];
  for (const target of TICKET_FLOW[t.status] || []) out.push([target, `Move to ${STATUS_LABEL[target]}`]);
  return out;
}
let ticketsPanelProject = null;
async function ticketsPanel() {
  ticketsPanelProject = project;
  const gen = ++panelGeneration;
  $('panelTitle').textContent = 'Tickets & queue';
  $('feedback').textContent = 'Loading…';
  fields.replaceChildren();
  if (!panel.open) panel.showModal();
  try {
    const [status, list] = await Promise.all([
      api('', {op: 'ticket', action: 'queue_status'}),
      api('', {op: 'ticket', action: 'list', project})]);
    if (gen !== panelGeneration) return;
    $('feedback').textContent = '';
    renderQueue(status);
    renderTickets(list.tickets);
  } catch (err) { $('feedback').textContent = err.message; }
}
function renderQueue(status) {
  const reload = () => ticketsPanel();
  fields.append(element('h3', 'Processing queue'));
  const line = element('div', '', 'queue-status');
  const dot = element('span', '', 'queue-dot' + (status.running ? ' on' : ''));
  const window_note = status.window_open ? 'window open now' : 'outside the work window';
  line.append(dot, element('span', status.running ? `Queue running · ${window_note}` : `Queue stopped · ${window_note}`));
  if (status.current) line.append(element('small', `working on ${status.current}`));
  fields.append(line);
  const buttons = element('div', '');
  if (status.running) {
    buttons.append(button('Stop after current', () => manage({op:'ticket', action:'queue_stop'}, reload)));
    buttons.append(button('Stop & release now', () => manage({op:'ticket', action:'queue_stop', cancel_current:true}, reload), 'danger'));
  } else {
    buttons.append(button('Start queue', () => manage({op:'ticket', action:'queue_start'}, reload), 'accent'));
  }
  fields.append(buttons);
  const cfg = status.config;
  const enabled = element('input'); enabled.type = 'checkbox'; enabled.checked = !!cfg.enabled;
  const start = input('number', '17', String(cfg.start_hour)); start.min = 0; start.max = 23;
  const end = input('number', '9', String(cfg.end_hour)); end.min = 0; end.max = 23;
  const poll = input('number', '60', String(cfg.poll_interval)); poll.min = 1; poll.step = '1';
  const timeout = input('number', '3600', String(cfg.claim_timeout)); timeout.min = 0; timeout.step = '1';
  form('Save queue settings', () => manage({op:'ticket', action:'queue_config_set',
    enabled: enabled.checked, start_hour: start.value, end_hour: end.value,
    poll_interval: poll.value, claim_timeout: timeout.value}, reload),
    field('Automatic processing (enabled on server start)', enabled),
    field('Window start hour (server time)', start),
    field('Window end hour (exclusive; start > end wraps midnight)', end),
    field('Poll interval (seconds)', poll),
    field('Stuck-claim recovery (seconds, 0 = off)', timeout),
    element('small', 'Default window 17:00–09:00 = outside work hours. A manual start runs outside the window until stopped. Stuck “running” tickets return to “ready” after the recovery timeout.'));
}
function renderTickets(tickets) {
  const reload = () => ticketsPanel();
  fields.append(element('h3', `Tickets · ${project || 'No project'}`));
  if (!project) { fields.append(element('p', 'Open a chat with a project to see its tickets.')); return; }
  const title = input('text', 'What needs to be done?');
  const desc = element('textarea', ''); desc.rows = 2;
  const prio = input('number', '0', '0'); prio.min = -99; prio.max = 99;
  const hint = input('text', 'optional model id'); hint.required = false;
  form('Create ticket', () => manage({op:'ticket', action:'create', project,
    title: title.value, description: desc.value, priority: prio.value, model_hint: hint.value}, reload),
    field('Title', title), field('Description', desc), field('Priority', prio), field('Model hint', hint));
  if (!tickets.length) fields.append(element('p', 'No tickets in this project yet.'));
  for (const t of tickets) {
    const card = element('section', '', 'ticket');
    const meta = element('div', '', 'meta');
    meta.append(element('span', `badge ${t.status}`, 'badge ' + t.status),
      element('small', `${STATUS_LABEL[t.status] || t.status} · priority ${t.priority}`));
    if (t.model_hint) meta.append(element('small', `model ${t.model_hint}`));
    card.append(meta);
    const titleBox = element('div', t.title, 'title');
    card.append(titleBox);
    if (t.description) card.append(element('div', t.description, 'desc'));
    if (t.blocked_reason) card.append(element('small', `Reason: ${t.blocked_reason}`));
    const actions = element('div', '');
    const reason = input('text', 'optional reason');
    reason.required = false;
    reason.hidden = true;
    for (const [target, label] of ticketActions(t)) {
      const needsReason = target === 'blocked' || target === 'needs-human';
      const b = button(label, () => {
        if (needsReason && reason.hidden) { reason.hidden = false; return; }
        manage({op:'ticket', action:'update_status', project, tid: t.id, status: target,
          ...(needsReason && reason.value.trim() ? {blocked_reason: reason.value.trim()} : {})}, reload);
      });
      actions.append(b);
    }
    card.append(reason);
    if (t.status === 'review') actions.append(button('Approve (done)', () => manage({op:'ticket', action:'update_status', project, tid: t.id, status:'done'}, reload), 'accent'));
    const descEdit = input('text', 'Edit description'); descEdit.value = t.description;
    const save = button('Save description', () => manage({op:'ticket', action:'update_description',
      project, tid: t.id, description: descEdit.value}, reload));
    actions.append(save);
    card.append(actions, field('Description', descEdit));
    fields.append(card);
  }
}
$('tickets').onclick = () => ticketsPanel();

// Composer commands are routed before chat submission. Never send an
// unrecognized slash command (possibly containing credentials) to the LLM.
const commands = {
  help:'Show command guide', new:'[title] · New chat', chats:'Browse all chats', use:'<id or title> · Resume chat',
  rename:'<title> · Rename chat', delete:'[id] · Confirm deletion', history:'[full] [count] · Show messages',
  export:'[json|md] · Download chat', compact:'Summarize older messages with the model',
  model:'[selector] · Select next reply', models:'Browse catalog', tools:'List tools available to the model',
  presets:'Browse shared media presets', mcp:'Manage MCP servers', config:'[get|set|mcp] · Server settings', reminders:'[cancel id] · Scheduled tasks',
  tickets:'Manage project tickets and the processing queue',
  story:'List Story Engineering entries', apps:'List embedded app entries',
  projects:'Manage projects', project:'[name|off|add name [path]] · Project scope',
  memory:'[list|add key text|show key|remove id|restore id]', topic:'[list|add name description|set name|clear|remove name]',
  context:'[text] · Global context', system:'[text] · Server session prompt', thinking:'[on|off|fold] · Reasoning',
  clear:'Clear view without deleting history', quit:'Lock this browser tab'
};
const suggestions = $('suggestions');
let activeTurn = null, stopping = false, highlighted = -1;
function updateSend() {
  const send = $('send');
  send.type = activeTurn ? 'button' : 'submit';
  send.disabled = posting || stopping;
  const symbol = activeTurn ? 'stop' : 'send';
  if (send.dataset.symbol !== symbol) {
    send.dataset.symbol = symbol;
    send.replaceChildren(icon(symbol));
  }
  send.title = stopping ? 'Stopping…' : activeTurn ? 'Stop response' : 'Send message';
  send.setAttribute('aria-label', send.title);
}
$('send').onclick = event => {
  if (!activeTurn) return;
  event.preventDefault();
  post({op:'stop', id, turn:activeTurn});
};
function fillCommand(name) {
  composer.value = '/' + name + ' ';
  suggestions.hidden = true;
  updateSend();
  composer.focus();
}
function commandRows(root, prefix = '') {
  root.replaceChildren();
  for (const [name, description] of Object.entries(commands)) {
    if (!name.startsWith(prefix)) continue;
    const b = button('', () => { if (panel.open) panel.close(); fillCommand(name); }, 'cmd');
    b.append(element('strong', '/' + name), element('small', description));
    root.append(b);
  }
}
function showCommands() {
  document.body.classList.remove('drawer');
  suggestions.hidden = true;
  $('panelTitle').textContent = 'Commands';
  $('feedback').textContent = 'Choose a command, add arguments and send. Use // for a literal slash.';
  commandRows(fields);
  panel.showModal();
}
$('commands').onclick = showCommands;
$('slash').onclick = () => {
  showCommands();
};
composer.oninput = () => {
  updateSend();
  highlighted = -1;
  const match = composer.value.match(/^\/([a-z]*)$/i);
  if (match) commandRows(suggestions, match[1].toLowerCase());
  suggestions.hidden = !match || !suggestions.childElementCount;
};
function commandKey(event) {
  if (suggestions.hidden || event.isComposing) return false;
  const rows = suggestions.children;
  if (event.key === 'Escape') suggestions.hidden = true;
  else if (event.key === 'Tab' || (event.key === 'Enter' && highlighted >= 0)) {
    rows[Math.max(0, highlighted)].click();
  } else if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
    rows[highlighted]?.classList.remove('selected');
    highlighted = (Math.max(highlighted, event.key === 'ArrowUp' ? 0 : -1) +
      (event.key === 'ArrowUp' ? -1 : 1) + rows.length) % rows.length;
    rows[highlighted].classList.add('selected');
    rows[highlighted].scrollIntoView({block:'nearest'});
  } else return false;
  event.preventDefault();
  return true;
}
async function runCommand(line) {
  const cmd = line.toLowerCase().replace(/\s+/g, ' ');
  const shortcuts = {'/presets':'presets', '/models':'model', '/projects':'projects', '/project list':'projects',
    '/reminders':'reminders', '/tickets':'tickets', '/ticket':'tickets',
    '/config':'settings', '/config show':'settings', '/config list':'settings',
    '/mcp':'mcp', '/mcp list':'mcp', '/mcp add':'mcp', '/config mcp':'mcp', '/config mcp list':'mcp', '/config mcp add':'mcp',
    '/quit':'lock', '/q':'lock', '/exit':'lock', '/help':'commands', '/':'commands'};
  suggestions.hidden = true;
  if (cmd === '/model') {
    composer.value = ''; updateSend(); picker.click();
    return;
  }
  if (shortcuts[cmd] || cmd === '/clear' || cmd === '/new') {
    composer.value = ''; updateSend();
    if (cmd === '/new') return newChat();
    if (cmd === '/clear') return $('messages').replaceChildren();
    return $(shortcuts[cmd]).click();
  }
  const connector = line.match(/^\/(?:config\s+)?mcp\s+(on|off|enable|disable|remove|reconnect)\s+(.+)$/i);
  if (connector && !confirm(`Apply connector change?\n${line}`)) return;
  if (cmd === '/compact' && !confirm('Summarize older chat messages using the current model?')) return;
  posting = composer.readOnly = true;
  clearTimeout(timer); generation++;
  updateSend();
  $('error').textContent = 'Running command…';
  try {
    if (connector) {
      const verb = connector[1].toLowerCase();
      await api('', {op:'mcp', action:({on:'enable', off:'disable'})[verb] || verb, id:connector[2].trim()});
      composer.value = '';
      $('mcp').click(); refresh(); return;
    }
    const result = await api('', {op:'command', id, project, value:line});
    composer.value = '';
    $('error').textContent = '';
    if (result.promptModel) {
      pendingModel = result.promptModel;
      showModels();
      composer.focus();
    } else if (result.delete) {
      posting = false;
      await confirmDelete(result.title, () => deleteChat(result.select));
    } else if ('select' in result) {
      posting = false; select(result.select, result.project);
    } else if (result.filename) {
      const link = element('a','');
      link.href = URL.createObjectURL(new Blob([result.text], {type:'text/plain;charset=utf-8'}));
      link.download = result.filename; link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    } else {
      $('panelTitle').textContent = line.split(/\s/)[0];
      $('feedback').textContent = '';
      fields.replaceChildren();
      if (result.chats) {
        for (const c of result.chats) fields.append(button(`${c.project || 'Global'} · ${c.title} · ${c.id}`,
          () => { panel.close(); select(c.id, c.project); }, 'row'));
        if (!result.chats.length) fields.append('No chats yet');
      } else fields.append(element('pre', result.text, 'output'));
      if (!panel.open) panel.showModal();
    }
    refresh();
  } catch (err) {
    showError(err.message);
    timer = setTimeout(refresh, 6000);
  } finally {
    posting = composer.readOnly = false; updateSend();
  }
}

$('mcp').onclick = () => openPanel('MCP servers', info => {
  const gen = panelGeneration;
  if (info.mcp.disabled) {
    fields.append(element('p', 'MCP is disabled. Restart Axiomant without --no-mcp to connect servers.'));
    return;
  }
  const cards = element('div', '');
  const choices = [['Streamable HTTP', 'http']];
  if (info.mcp.stdio) choices.push(['Local program (stdio)', 'stdio']);
  const transport = choose(choices), name = input('text','e.g. docs'), target = input('url','');
  name.pattern = '[A-Za-z0-9][A-Za-z0-9_\\-]{0,47}';
  const apiKey = input('password', 'Paste token or ${AXIOMANT_MCP_TOKEN}');
  apiKey.required = false;
  apiKey.autocomplete = 'off';
  const keyField = field('API key (optional, sent as Bearer)', apiKey);
  const args = element('textarea',''), pairs = element('textarea','');
  args.placeholder = 'One argument per line, without quotes';
  const argField = field('Arguments', args), targetField = field('Endpoint', target), pairField = field('Headers', pairs);
  const hint = element('small','');
  transport.onchange = () => {
    const http = transport.value === 'http';
    argField.hidden = http;
    keyField.hidden = apiKey.disabled = !http;
    targetField.firstChild.textContent = http ? 'Endpoint URL' : 'Executable on this server';
    target.type = http ? 'url' : 'text';
    target.placeholder = http ? 'https://example.org/mcp' : '/usr/local/bin/my-mcp';
    pairField.firstChild.textContent = http ? 'Custom HTTP headers (optional, one NAME=value per line)' : 'Environment · one NAME=value per line';
    pairs.placeholder = http ? 'X-Api-Key=${AXIOMANT_MCP_TOKEN}' : 'API_KEY=${AXIOMANT_MCP_TOKEN}';
    target.value = apiKey.value = pairs.value = args.value = '';
    hint.textContent = (http ? 'Only connect trusted servers. ' : 'This starts a program on the server immediately. ') +
      'Literal values are saved in config.toml. Prefer ${AXIOMANT_MCP_…} environment variables.';
  };
  transport.onchange();
  form('Save and connect', () => {
    if (!confirm(transport.value === 'stdio' ? `Start this local program now and on future startups?\n${target.value}\n${args.value}` :
      `Connect to ${target.value} and make its tools available to the model?`)) return;
    manage({op:'mcp', action:'add', transport:transport.value, id:name.value.trim(), value:target.value,
            token:apiKey.value, args:args.value, pairs:pairs.value}, data => {
      name.value = target.value = apiKey.value = pairs.value = args.value = '';
      draw(data);
    });
  }, field('Transport', transport), field('Server name', name), targetField, keyField, argField, pairField, hint);
  if (!info.mcp.stdio) fields.append(element('small', 'To add local programs, start web mode with --allow-stdio-mcp.'));
  fields.append(element('h3','Connectors'), cards);
  let last = '';
  function draw(data) {
    const key = JSON.stringify(data.servers);
    if (key === last) return;
    last = key; cards.replaceChildren();
    if (!data.servers.length) cards.append(element('small','No MCP servers registered.'));
    for (const s of data.servers) {
      const card = element('section','', 'reminder');
      card.append(element('strong',s.name), element('div',`${s.transport} · ${s.status} · ${s.tools.length} tools`));
      if (s.tools.length) {
        const tools = element('details','');
        tools.append(element('summary','Available tools'), element('pre',s.tools.join('\n')));
        card.append(tools);
      }
      const change = action => {
        if ((action === 'remove' || (s.transport === 'stdio' && action !== 'disable')) &&
            !confirm(`${action} ${s.name}?`)) return;
        manage({op:'mcp', id:s.name, action}, draw);
      };
      const canStart = s.transport === 'http' || data.stdio;
      if (s.enabled) card.append(button('Disable', () => change('disable')));
      if (canStart) card.append(button(s.enabled ? 'Reconnect' : 'Enable', () => change(s.enabled ? 'reconnect' : 'enable')));
      card.append(button('Remove', () => change('remove'), 'danger'));
      cards.append(card);
    }
  }
  draw(info.mcp);
  async function pollServers() {
    if (gen !== panelGeneration || !panel.open) return;
    try {
      const data = await api('', {op:'mcp_status'});
      if (gen === panelGeneration && !fields.inert) draw(data);
    } catch (err) { if (gen === panelGeneration) $('feedback').textContent = err.message; }
    setTimeout(pollServers, 2500);
  }
  setTimeout(pollServers, 1500);
});

// Media settings stay in this tab, scoped to the chat and model.
const settingsByChat = new Map(), previewCache = new Map();
const settingsKey = (model, chat = draftKey()) => JSON.stringify([chat, model]);
function displaySetting(key, value) {
  if (key === 'voice') return value.replace(/^qwen-audio-3\.1-tts-flash-/, '').replace(/_v3\.1$/, '');
  if (key === 'speed') return `${value}×`;
  if (key === 'music_length_ms') return `${value / 1000}s`;
  if (key === 'duration') return `${value}s`;
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  return String(value);
}
function updateMediaButton(spec) {
  const b = $('mediaOptions');
  b.hidden = !Object.keys(spec?.options || {}).length;
  if (b.hidden) return;
  const values = settingsByChat.get(settingsKey(spec.id)) || {};
  const summary = Object.entries(spec.options).flatMap(([key, field]) => {
    const value = values[key] ?? field.default;
    return value == null || key === 'instructions' ? [] : [displaySetting(key, value)];
  });
  const title = {speech:'Voice & preview', image:'Image settings', video:'Video settings', music:'Music settings'};
  b.title = [title[spec.output], ...summary].join(' · ');
  b.setAttribute('aria-label', b.title);
  b.replaceChildren(icon('settings'), element('span', summary.join(' · ') || title[spec.output]));
  b.onclick = () => mediaDialog(spec);
}
function mediaDialog(spec, preset = null) {
  const saved = preset?.options ?? settingsByChat.get(settingsKey(spec.id)) ?? {};
  const controls = {}, children = [];
  let stopPreview = () => {};
  const gen = ++panelGeneration;
  $('panelTitle').textContent = spec.name || spec.id;
  panel.scrollTop = 0;
  $('feedback').textContent = '';
  fields.replaceChildren();
  function values() {
    const result = {};
    for (const [name, control] of Object.entries(controls)) {
      if (!control.value) continue;
      result[name] = spec.options[name].values ? JSON.parse(control.value) : control.value.trim();
    }
    return result;
  }
  for (const [name, fieldSpec] of Object.entries(spec.options)) {
    const value = saved[name] ?? fieldSpec.default;
    let control;
    if (fieldSpec.values) {
      const choices = fieldSpec.values.map(v => [displaySetting(name, v), JSON.stringify(v)]);
      if (fieldSpec.default === null) choices.unshift(['Provider default', '']);
      control = choose(choices);
      control.value = value === null ? '' : JSON.stringify(value);
      if (name === 'voice') {
        const search = input('search', `Search ${choices.length} voices`);
        search.required = false;
        search.setAttribute('aria-label','Search voices');
        search.oninput = () => {
          const matches = choices.filter(([label]) => label.toLowerCase().includes(search.value.trim().toLowerCase()));
          const previous = control.value;
          control.replaceChildren(...matches.map(([text, v]) => new Option(text, v)));
          if (matches.some(([, v]) => v === previous)) control.value = previous;
          if (!matches.length) control.add(new Option('No matching voices', ''));
          control.dispatchEvent(new Event('change', {bubbles:true}));
        };
        control.required = true;
        children.push(search);
      }
    } else if (fieldSpec.input === 'text') {
      control = input('text', fieldSpec.label, value || '');
      control.maxLength = fieldSpec.maxLength;
      control.required = false;
    } else {
      control = element('textarea', '');
      control.rows = 2; control.maxLength = fieldSpec.maxLength;
      control.placeholder = 'e.g. Warm and conversational, with a short pause after each sentence.';
      control.value = value;
    }
    control.name = name;
    controls[name] = control;
    children.push(field(fieldSpec.label, control));
  }
  const voiceSelected = () => !!(controls.voice?.value || controls.voice_id?.value || controls.custom_voice_id?.value || spec.id === 'voxtral-mini-tts-3-1');
  if (controls.voice || controls.voice_id || controls.custom_voice_id) {
    const sample = element('textarea', 'Hello! Here is a short example of how this voice sounds.');
    sample.maxLength = 160; sample.rows = 2;
    const player = element('audio', ''); player.controls = true;
    const listen = button('Preview voice', preview);
    const note = element('small', 'Each new sample uses the provider API and may incur a charge. Replays are free.');
    const status = element('small', ''); status.setAttribute('role','status');
    let url, busy = false;
    function clearPlayer() {
      player.pause(); player.hidden = true;
      if (url) { URL.revokeObjectURL(url); url = null; }
      status.textContent = '';
    }
    function request() {
      return {op:'voice_preview', model:spec.id, options:values(), text:sample.value.trim()};
    }
    function changed() {
      clearPlayer();
      listen.disabled = busy || !voiceSelected() || !sample.value.trim();
      listen.textContent = busy ? 'Generating sample…' : previewCache.has(JSON.stringify(request())) ? 'Replay sample' : 'Preview voice';
    }
    async function preview() {
      const body = request(), cacheKey = JSON.stringify(body);
      busy = true; changed();
      try {
        let blob = previewCache.get(cacheKey);
        if (!blob) {
          blob = await api('', body);
          if (previewCache.size >= 12) previewCache.delete(previewCache.keys().next().value);
          previewCache.set(cacheKey, blob);
        }
        if (!panel.open || gen !== panelGeneration || cacheKey !== JSON.stringify(request())) return;
        url = URL.createObjectURL(blob);
        player.src = url; player.hidden = false;
        await player.play().catch(() => { status.textContent = 'Press play to hear the sample.'; });
      } catch (err) { status.textContent = err.message; }
      finally {
        busy = false;
        listen.disabled = !voiceSelected() || !sample.value.trim();
        listen.textContent = previewCache.has(JSON.stringify(request())) ? 'Replay sample' : 'Preview voice';
      }
    }
    sample.oninput = changed;
    for (const control of Object.values(controls)) {
      control.addEventListener(control.tagName === 'SELECT' ? 'change' : 'input', changed);
    }
    stopPreview = clearPlayer;
    panel.addEventListener('close', clearPlayer, {once:true});
    changed();
    children.push(field('Preview text · up to 160 characters', sample), note, listen, player, status);
  } else children.push(element('small', 'Higher quality, resolution or duration may cost more.'));
  children.push(button('Reset to defaults', () => {
    for (const [name, control] of Object.entries(controls)) {
      const fieldSpec = spec.options[name];
      if (name === 'voice') {
        const search = fields.querySelector('input[type=search]');
        search.value = ''; search.oninput();
      }
      control.value = fieldSpec.values ? (fieldSpec.default === null ? '' : JSON.stringify(fieldSpec.default)) : (fieldSpec.default || '');
    }
    (controls.voice || controls.voice_id || controls.custom_voice_id)?.dispatchEvent(new Event('change'));
  }));
  const presetName = input('text', 'e.g. Evening narration', preset?.name || '');
  presetName.required = false;
  presetName.maxLength = 64;
  function save(action) {
    if (!presetName.value.trim()) return presetName.focus();
    if (!fields.querySelector('form').reportValidity()) return;
    const body = {op:'presets', action, name:presetName.value.trim(), model:spec.id, options:values()};
    if (action === 'update') Object.assign(body, {id:preset.id, revision:preset.revision});
    manage(body, data => {
      stopPreview();
      panelGeneration++;
      $('panelTitle').textContent = 'Media presets';
      drawLibrary(data);
    });
  }
  const saveRow = element('div', '', 'preset-controls');
  if (preset?.id) saveRow.append(button('Update preset', () => save('update')));
  saveRow.append(button(preset?.id ? 'Save as copy' : 'Save preset', () => save('create')));
  children.push(field('Preset name', presetName), saveRow,
    element('small','Saved presets are shared across devices. Saving does not send or apply a prompt.'));
  form('Apply to chat', () => applyPreset(spec.id, values()), ...children);
  if (!panel.open) panel.showModal();
}

function applyPreset(model, options) {
  if (posting) return;
  settingsByChat.set(settingsKey(model), options);
  pendingModel = model;
  showModels();
  panel.close();
  composer.focus();
}
$('presets').onclick = async () => {
  if (posting) return;
  const gen = ++panelGeneration;
  $('panelTitle').textContent = 'Media presets';
  $('feedback').textContent = 'Loading…';
  fields.replaceChildren();
  if (!panel.open) panel.showModal();
  try {
    const data = await api('', {op:'presets'});
    if (gen !== panelGeneration || !panel.open) return;
    $('feedback').textContent = '';
    drawLibrary(data);
  } catch (err) {
    if (gen === panelGeneration) $('feedback').textContent = err.message;
  }
};
function drawLibrary({presets}) {
  fields.replaceChildren(element('small','Use a preset to set the model and options for this chat. Nothing is sent until you press Send.'));
  const models = (catalog || []).filter(m => Object.keys(m.options).length);
  if (models.length) {
    const model = choose(models.map(m => [`${m.output} / ${m.provider} / ${m.name || m.id}`, m.id]));
    if (models.some(m => m.id === picker.value)) model.value = picker.value;
    form('Create preset', () => mediaDialog(models.find(m => m.id === model.value)), field('Model', model));
  }
  for (const starter of [false, true]) {
    const group = presets.filter(p => !!p.starter === starter);
    if (!group.length) continue;
    fields.append(element('h3', starter ? 'Starter presets' : 'Your presets'));
    for (const p of group) {
      const spec = models.find(m => m.id === p.model);
      const card = element('section', '', 'reminder');
      const details = Object.entries(p.options).map(([key, value]) =>
        `${spec?.options[key]?.label || key}: ${displaySetting(key, value)}`);
      card.append(element('strong', p.name), element('div', `${spec?.provider || ''} / ${p.model}`),
        element('small', details.join(' · ') || 'Model defaults'));
      const controls = element('div', '', 'preset-controls');
      if (!spec || p.unavailable) card.append(element('p', 'Model or settings no longer available.'));
      else controls.append(button('Use', () => applyPreset(p.model, p.options), 'accent'),
        button(starter ? 'Customize' : 'Edit', () => mediaDialog(spec, p)));
      if (!starter) controls.append(button('Delete', () => {
        if (confirm(`Delete “${p.name}” from all devices?`)) {
          manage({op:'presets', action:'delete', id:p.id, revision:p.revision}, drawLibrary);
        }
      }, 'danger'));
      card.append(controls);
      fields.append(card);
    }
  }
  panel.scrollTop = 0;
}
