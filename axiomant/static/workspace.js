/* Browser-local workspace preferences. No prompts, tokens or chat contents are
 * stored here. The server API remains unchanged. */
'use strict';
// Loaded after app.js; reuse its DOM helper and initialization order.
const workspaceElement = $;
const WORKSPACE_THEMES = [
  ['obsidian', 'Obsidian'],
  ['mint', 'Mint'],
  ['paper', 'Paper'],
  ['midnight', 'Midnight'],
  ['solarized', 'Solarized'],
  ['telekolleg', 'Telekolleg Retro'],
];
const workspaceRoot = document.documentElement;
const workspaceStore = {
  get(key, fallback) {
    try { return localStorage.getItem('axiomant.ui.' + key) || fallback; }
    catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem('axiomant.ui.' + key, value); } catch { /* session only */ }
  },
};
function workspaceTheme(name) {
  return WORKSPACE_THEMES.some(([id]) => id === name) ? name : 'obsidian';
}
function applyWorkspaceTheme(name) {
  const theme = workspaceTheme(name);
  workspaceRoot.dataset.theme = theme;
  workspaceStore.set('theme', theme);
  workspaceElement('theme').value = theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  const colors = {obsidian:'#101719', mint:'#0d1916', paper:'#edf0e9', midnight:'#10121e', solarized:'#eee8d5', telekolleg:'#d8c49a'};
  if (meta) meta.content = colors[theme];
}
function workspaceLayout() {
  const compact = workspaceRoot.dataset.layout === 'compact';
  document.body.classList.toggle('layout-compact', compact);
  workspaceElement('layoutToggle').setAttribute('aria-pressed', String(compact));
}
function workspaceChatsVisible(visible) {
  // On mobile the drawer is opened by #menu; a hidden desktop preference must
  // not make the chat list unreachable there.
  const mobile = matchMedia('(max-width: 740px)').matches;
  document.body.classList.toggle('chats-hidden', !visible && !mobile);
  workspaceElement('toggleChats').setAttribute('aria-pressed', String(visible));
  if (!mobile) workspaceStore.set('chats', visible ? 'visible' : 'hidden');
}
function workspaceCommandsVisible(visible) {
  if (visible && matchMedia('(max-width: 740px)').matches) {
    document.body.classList.remove('drawer');
  }
  const panel = workspaceElement('commandSidebar');
  panel.hidden = !visible;
  document.body.classList.toggle('commands-hidden', !visible);
  workspaceElement('toggleCommands').setAttribute('aria-pressed', String(visible));
  workspaceStore.set('commands', visible ? 'visible' : 'hidden');
  if (visible) workspaceCommandGuide();
}
function workspaceCommandGuide() {
  const host = workspaceElement('commandHelp');
  if (host.childElementCount) return;
  const entries = [
    ['/help', 'Show the command guide'],
    ['/new', 'Start a new chat'],
    ['/chats', 'Browse all chats'],
    ['/history', 'Show messages'],
    ['/model', 'Select the next reply model'],
    ['/tools', 'List available tools'],
    ['/projects', 'Manage projects'],
    ['/memory', 'Read or manage durable facts'],
    ['/settings', 'Server settings'],
  ];
  for (const [name, description] of entries) {
    const row = document.createElement('button');
    row.type = 'button';
    row.append(Object.assign(document.createElement('strong'), {textContent:name}),
      Object.assign(document.createElement('small'), {textContent:description}));
    row.onclick = () => {
      workspaceCommandsVisible(false);
      if (typeof fillCommand === 'function') fillCommand(name.slice(1));
      else { workspaceElement('prompt').value = name + ' '; workspaceElement('prompt').focus(); }
    };
    host.append(row);
  }
}
function workspaceCommandActions() {
  // The command dock contains the command guide. The original action grid stays
  // in the chat sidebar; duplicating it made the desktop workspace noisy.
  workspaceElement('commandActions').hidden = true;
}
function initWorkspace() {
  const themeSelect = workspaceElement('theme');
  themeSelect.replaceChildren(...WORKSPACE_THEMES.map(([id, label]) => new Option(label, id)));
  applyWorkspaceTheme(workspaceRoot.dataset.theme || workspaceStore.get('theme', 'obsidian'));
  workspaceLayout();
  workspaceChatsVisible(workspaceStore.get('chats', 'visible') !== 'hidden');
  workspaceCommandsVisible(workspaceStore.get('commands', 'hidden') === 'visible');
  workspaceCommandActions();
  themeSelect.onchange = () => applyWorkspaceTheme(themeSelect.value);
  workspaceElement('toggleChats').onclick = () => {
    if (matchMedia('(max-width: 740px)').matches) {
      workspaceCommandsVisible(false);
      document.body.classList.toggle('drawer');
    } else workspaceChatsVisible(document.body.classList.contains('chats-hidden'));
  };
  workspaceElement('toggleCommands').onclick = () => {
    const opening = workspaceElement('commandSidebar').hidden;
    if (opening && matchMedia('(max-width: 740px)').matches) document.body.classList.remove('drawer');
    workspaceCommandsVisible(opening);
  };
  workspaceElement('closeCommands').onclick = () => workspaceCommandsVisible(false);
  workspaceElement('closeChats').onclick = () => document.body.classList.remove('drawer');
  workspaceElement('layoutToggle').onclick = () => {
    workspaceRoot.dataset.layout = workspaceRoot.dataset.layout === 'compact' ? 'docked' : 'compact';
    workspaceStore.set('layout', workspaceRoot.dataset.layout);
    workspaceLayout();
  };
  // The mobile drawer and the desktop dock are separate states. Closing a
  // mobile drawer must not hide the user's desktop preference.
  workspaceElement('menu').addEventListener('click', () => {
    if (matchMedia('(max-width: 740px)').matches) {
      workspaceCommandsVisible(false);
      document.body.classList.remove('chats-hidden');
      workspaceStore.set('chats', 'visible');
    }
  });
  workspaceElement('shade').addEventListener('click', () => {
    if (matchMedia('(max-width: 740px)').matches) {
      document.body.classList.remove('drawer');
      workspaceCommandsVisible(false);
    }
  });
  window.addEventListener('resize', () => {
    if (!matchMedia('(max-width: 740px)').matches) document.body.classList.remove('drawer');
  });
}
initWorkspace();
