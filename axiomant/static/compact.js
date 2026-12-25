'use strict';
// Static paths only. Model names and server-provided strings are rendered as text.
const paths = {
  plus:'M12 4v16M4 12h16', send:'M12 20V4M5 11l7-7 7 7', stop:'M6 6h12v12H6z',
  shield:'M12 2L3 6v5q0 7 9 11 9-4 9-11V6Z M8 12l3 3 5-6',
  warning:'M12 2L3 6v5q0 7 9 11 9-4 9-11V6Z M12 8v5m0 3v.1',
  down:'M6 9l6 6 6-6', mic:'M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0Z M5 11a7 7 0 0 0 14 0M12 18v4M8 22h8', star:'M12 2l3 6.5 7 1-5 5 1 7-6-3.5-6 3.5 1-7-5-5 7-1Z',
  settings:'M3 7h4m4 0h10M3 17h10m4 0h4M7 4h4v6H7zM13 14h4v6h-4z',
  attach:'M20 11 11 20a6 6 0 0 1-8-8L13 2a4 4 0 0 1 6 6L9 18a2 2 0 0 1-3-3l9-9',
  uploadPhoto:'M3 3h18v18H3z M3 17l5-5 4 4 4-5 5 6 M9 8a1 1 0 1 1-2 0 1 1 0 1 1 2 0',
  takePhoto:'M2 7h5l2-3h6l2 3h5v13H2z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0',
  references:'M3 21v-2a7 6 0 0 1 14 0v2 M14 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M18 4q6 4 0 7m0 3q4 2 4 6',
  presets:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  slash:'M15 3 9 21M6 8l-4 4 4 4m12-8 4 4-4 4', menu:'M3 6h18M3 12h18M3 18h18',
  globe:'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Z M2 12h20 M12 2a15 15 0 0 1 0 20 15 15 0 0 1 0-20Z'
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 24 24');
  svg.setAttribute('aria-hidden','true');
  svg.classList.add('glyph');
  const path = document.createElementNS(svg.namespaceURI,'path');
  path.setAttribute('d',paths[name]);
  svg.append(path);
  return svg;
}
$('plus').append(icon('plus'));
$('menu').replaceChildren(icon('menu'));
$('edit').append(icon('shield'));
picker.append(icon('down'));
const addMenu = $('addMenu'), modelsMenu = $('modelsMenu');
for (const menu of [addMenu, modelsMenu, $('chatMenu'), $('confirmBox')]) {
  menu.onclick = e => {
    if (e.target !== menu) return;
    const rect = menu.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) menu.close();
  };
}
for (const b of addMenu.querySelectorAll('button')) {
  b.prepend(icon(b.id));
  b.addEventListener('click', () => addMenu.close(), true);
}
$('plus').onclick = () => {
  if (posting || picker.disabled) return;
  const video = videoMode();
  $('attach').lastChild.textContent = video ? 'Attach MP4' : 'Attach files';
  const voice = voiceMode();
  $('uploadPhoto').hidden = video || voice;
  $('takePhoto').hidden = video || voice || !matchMedia('(pointer:coarse)').matches;
  $('references').hidden = video || voice;
  addMenu.showModal();
};
for (const [trigger, source] of [['takePhoto','camera'],['uploadPhoto','photos']]) {
  $(trigger).onclick = () => {
    $(source).accept = mediaSpec() && !videoMode() && !voiceMode() ? photoTypes : 'image/*';
    $(source).click();
  };
  $(source).onchange = $('files').onchange;
}
document.addEventListener('keydown', e => {
  if (!e.altKey || e.ctrlKey || e.metaKey || e.repeat || e.isComposing || document.querySelector('dialog[open]')) return;
  const target = {KeyM:picker, KeyA:$('plus')}[e.code];
  if (target) { e.preventDefault(); target.click(); }
});

// Browser preferences contain only catalog IDs and collapsed project names, never prompts or credentials.
function modelIds(key) {
  try {
    const ids = JSON.parse(localStorage.getItem('axiomant.' + key));
    if (Array.isArray(ids)) return ids.filter(v => typeof v === 'string');
  } catch { /* storage disabled */ }
  return [];
}
function saveIds(key, ids) {
  try { localStorage.setItem('axiomant.' + key, JSON.stringify(ids)); } catch { /* session only */ }
}
const favorites = new Set(modelIds('favorites'));
let recent = modelIds('recent');
function rememberModel(key) {
  if (!catalog?.some(m => m.id === key)) return;
  recent = [key,...recent.filter(k => k !== key)].slice(0,4);
  saveIds('recent',recent);
}
const modelSearch = $('modelSearch'), modelList = $('modelList');
let savingDefault = false;
function updateDefaultButtons() {
  const busy = savingDefault || posting || picker.disabled || activeTurn || chats.some(c => c.running);
  for (const b of modelList.querySelectorAll('.model-default')) b.disabled = !!busy;
}
async function setDefault(m) {
  if (savingDefault || posting || picker.disabled || activeTurn || chats.some(c => c.running)) return;
  savingDefault = true;
  updateDefaultButtons();
  const status = $('defaultStatus');
  status.textContent = 'Saving global default…';
  try {
    await api('', {op:'model', id:'catalog', value:m.id, persist:true});
    // Refresh both model and vision support together. Never clear a staged choice.
    await refresh();
    status.textContent = `Default for new chats: ${m.name || m.id}`;
    if (modelsMenu.open) drawModels();
  } catch (err) { status.textContent = err.message; }
  finally { savingDefault = false; updateDefaultButtons(); }
}
function modelRow(m) {
  const row = element('div','','model-choice');
  const active = m.id === picker.value;
  const chooseModel = button('', () => {
    if (posting || picker.disabled) return;
    pendingModel = m.id;
    showModels(); modelsMenu.close(); composer.focus();
  });
  chooseModel.setAttribute('aria-pressed',String(active));
  const title = (active ? '✓ ' : '') + (m.name || m.id);
  const info = [m.provider, m.output, m.id === defaultModel ? 'Default' : ''].filter(Boolean);
  chooseModel.append(element('strong',title), element('small',info.join(' · ')));
  const detail = [m.id,m.capabilities];
  if (m.context) detail.push(`${m.context.toLocaleString()} context`);
  if (m.costIn != null && m.costOut != null) detail.push(`$${m.costIn} in / $${m.costOut} out per 1M tokens`);
  chooseModel.title = detail.filter(Boolean).join(' · ');
  const description = element('small',chooseModel.title,'model-detail');
  const more = button('i', () => {
    description.hidden = !description.hidden;
    more.setAttribute('aria-expanded',String(!description.hidden));
  },'model-info');
  more.title = `Details: ${m.name || m.id}`;
  more.setAttribute('aria-label',more.title);
  more.setAttribute('aria-expanded','false');
  description.hidden = true;
  row.append(chooseModel,more);
  if (!m.custom) {
    const star = button('', () => {
      if (favorites.has(m.id)) favorites.delete(m.id); else favorites.add(m.id);
      saveIds('favorites',[...favorites]);
      drawModels();
      [...modelList.querySelectorAll('.star')].find(b => b.value === m.id)?.focus({preventScroll:true});
    },'star');
    star.append(icon('star'));
    star.value = m.id;
    star.title = `Favorite: ${m.name || m.id}`;
    star.setAttribute('aria-label',star.title);
    star.setAttribute('aria-pressed',String(favorites.has(m.id)));
    row.append(star);
    const makeDefault = button('', () => setDefault(m), 'model-default');
    makeDefault.append(icon('globe'));
    makeDefault.title = `Set global default: ${m.name || m.id} · new chats use this model`;
    makeDefault.setAttribute('aria-label',makeDefault.title);
    makeDefault.setAttribute('aria-pressed',String(m.id === defaultModel));
    row.append(makeDefault);
  }
  row.append(description);
  return row;
}
function drawModels() {
  const q = modelSearch.value.toLowerCase().trim();
  const models = [...(catalog || [])];
  if (defaultModel && !models.some(m => m.id === defaultModel)) models.unshift({id:defaultModel,output:'text',custom:true});
  const byId = key => models.find(m => m.id === key);
  const groups = [['Favorites',[...favorites].map(byId).filter(Boolean)],
    ['Recently used',recent.map(byId).filter(m => m && !favorites.has(m.id))]];
  modelList.replaceChildren();
  if (q) {
    const hits = models.filter(m => [m.id,m.name,m.provider,m.output].join(' ').toLowerCase().includes(q));
    modelList.append(...hits.map(modelRow));
    if (!hits.length) modelList.append(element('p','No matching models.'));
  } else {
    const current = byId(picker.value);
    if (current && !groups.some(([,items]) => items.includes(current))) groups.unshift(['Current',[current]]);
    for (const [name,items] of groups) {
      if (items.length) modelList.append(element('h3',name),...items.map(modelRow));
    }
    for (const type of new Set(models.map(m => m.output))) {
      const group = models.filter(m => m.output === type);
      const box = element('details','');
      box.append(element('summary',`${type} · ${group.length}`),...group.map(modelRow));
      modelList.append(box);
    }
  }
  updateDefaultButtons();
}
picker.onclick = () => {
  if (posting) return;
  if (!savingDefault) $('defaultStatus').textContent = 'Use the globe to save the default for new chats and restarts.';
  modelSearch.value = '';
  drawModels(); modelsMenu.showModal(); modelList.scrollTop = 0;
  if (matchMedia('(pointer:fine)').matches) modelSearch.focus();
};
modelSearch.oninput = () => { drawModels(); modelList.scrollTop = 0; };
modelSearch.onkeydown = e => {
  if (e.isComposing) return;
  const first = [...modelList.querySelectorAll('.model-choice > button:first-child')].find(b => b.offsetHeight);
  if (e.key === 'ArrowDown') { e.preventDefault(); first?.focus(); }
  if (e.key === 'Enter' && modelSearch.value.trim()) { e.preventDefault(); first?.click(); }
};
$('closeModels').onclick = () => modelsMenu.close();

function showPolicy(data) {
  const shield = $('shield');
  const auto = [data.shell.automatic && 'Shell',data.mcpPolicy.automatic && 'MCP'].filter(Boolean);
  shield.hidden = false;
  const minor = Object.keys(otherPolicies).filter(k => data.policies[k].automatic).map(k => otherPolicies[k]);
  const title = (auto.length ? `Auto-approval: ${auto.join(' + ')}. ` : 'Shell and MCP ask first. ') +
    (minor.length ? `Always allowed: ${minor.join(', ')}. ` : '') + 'Manage permissions';
  if (shield.title === title) return;
  shield.title = title;
  shield.setAttribute('aria-label',title);
  shield.dataset.auto = auto.length;
  shield.replaceChildren(icon(auto.length ? 'warning' : 'shield'));
  if (auto.length) shield.append(element('span','AUTO'));
}
$('shield').onclick = () => openPanel('Permissions', info => {
  const scope = choose(id ? [['This chat','chat'],['Global defaults','global']] : [['Global defaults','global']]);
  function renderScope() {
    const key = scope.value === 'chat' ? id : '';
    fields.replaceChildren(field('Scope',scope));
    approvalSettings(info,key);
    const kinds = Object.keys(info.policies).filter(k => !info.policies[k].locked);
    if (kinds.length) fields.append(button('Require approval for all', async () => {
      fields.inert = true;
      try {
        const target = key ? {scope:'chat',id:key} : {scope:'global'};
        for (const kind of kinds) await api('',{op:'tool_policy',kind,...target,mode:'ask'});
        panel.close();
      } catch (err) { $('feedback').textContent = err.message; }
      finally { fields.inert = false; refresh(); }
    },'row'));
  }
  scope.onchange = renderScope; renderScope();
});
let observedTurn, observedSince;
function showActivity(data) {
  if (observedTurn !== activeTurn) { observedTurn = activeTurn; observedSince = Date.now(); }
  const seconds = Math.floor((Date.now() - observedSince) / 1000);
  const clock = [Math.floor(seconds / 60),seconds % 60].map(n => String(n).padStart(2,'0')).join(':');
  $('activity').textContent = activeTurn ? `●  ${data.status}…  ${clock}` : '●  View running chat →';
}
