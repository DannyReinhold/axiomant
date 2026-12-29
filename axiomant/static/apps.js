/* Native UI for built-in embedded applications.  Forms are driven by the
 * server-provided app registry; no plugin HTML or JavaScript is executed. */
'use strict';

const storyPanel = $('panel'), storyFields = $('fields');
let storyRequest = 0, storyProject = '', storyRegistry = null;
let storyEntities = [], storyRelations = [], storyView = {kind:'', query:''};
let storyOpenEntity = null, storyFormDirty = false, storySaving = false, storyViewName = 'overview';
let storySeenChanges = new Set();
const storyEntityLabels = {world:'Worlds', character:'Characters', location:'Locations', scene:'Scenes'};

function appButton(label, action, cls='') {
  const b = element('button', label, cls); b.type = 'button'; b.onclick = action; return b;
}
function appField(label, field, value) {
  const wrap = element('label', field.label + (field.required ? ' *' : ''));
  let control;
  if (field.type === 'choice') {
    control = element('select', '');
    for (const option of field.options) control.add(new Option(option, option));
  } else {
    control = element(field.multiline ? 'textarea' : 'input', '');
    if (!field.multiline) control.type = field.type === 'number' ? 'number' : 'text';
    else control.rows = 4;
  }
  control.value = value ?? field.default ?? '';
  control.required = !!field.required;
  control.dataset.field = field.name;
  wrap.append(control);
  return {wrap, control};
}
function appNotice(text, error=false) {
  $('feedback').textContent = text;
  $('feedback').style.color = error ? '#ffb9a3' : '';
}
function appTitle(title) {
  // Explicit user navigation always takes ownership of the shared panel.
  // Background AI updates only call the refresh helpers below.
  storyPanel.dataset.storyOwner = 'story';
  $('panelTitle').textContent = title;
  if (!storyPanel.open) storyPanel.showModal();
}
async function appApi(body) {
  return api('', {op:'app', app:'story-engineering', project:storyProject, ...body});
}
async function appRequest(body, success='Saved') {
  storyFields.inert = true;
  try {
    const result = await appApi(body);
    appNotice(success);
    return result;
  } catch (err) {
    appNotice(err.message, true);
    throw err;
  } finally { storyFields.inert = false; }
}
function appEntityName(id) {
  const entity = storyEntities.find(e => e.id === id);
  return entity ? `${entity.data.name} (${entity.entity_type})` : id;
}
function appRelationSpec(type) {
  return storyRegistry.relations.find(r => r.type === type);
}
function appEntitySpec(type) {
  return storyRegistry.entities.find(e => e.type === type);
}

async function loadStoryRegistry() {
  if (storyRegistry) return storyRegistry;
  const data = await appApi({action:'list'});
  storyRegistry = data.apps.find(a => a.id === 'story-engineering');
  if (!storyRegistry) throw new Error('Story Engineering is not available.');
  return storyRegistry;
}

function storyPanelActive() {
  return storyPanel.open && storyPanel.dataset.storyOwner === 'story' &&
    ['Story Engineering', 'Story entry', 'New story entry'].includes($('panelTitle').textContent);
}
async function storyOverview(force = false) {
  if (storyPanel.open && storyPanel.dataset.storyOwner !== 'story' && !force) return;
  storyPanel.dataset.storyOwner = 'story';
  const request = ++storyRequest;
  storyProject = project;
  storyOpenEntity = null;
  storyViewName = 'overview';
  storyFields.replaceChildren();
  appTitle('Story Engineering');
  if (!project) {
    storyFields.append(element('p', 'Open a chat with an active project to use Story Engineering.'));
    return;
  }
  appNotice('Loading…');
  try {
    await loadStoryRegistry();
    const data = await appApi({action:'overview'});
    if (request !== storyRequest || storyProject !== project || storyPanel.dataset.storyOwner !== 'story') return;
    storyEntities = data.entities;
    storyRelations = data.relations;
    appNotice('');
    drawStoryOverview(data.consistency);
  } catch (err) { if (request === storyRequest && storyPanel.dataset.storyOwner === 'story') appNotice(err.message, true); }
}

function drawStoryOverview(consistency) {
  storyFields.replaceChildren();
  const heading = element('div', '', 'story-heading');
  heading.append(element('h3', `Story · ${storyProject}`),
    appButton('+ New entry', storyCreateForm, 'accent'),
    appButton('Export JSON', downloadStory));
  storyFields.append(heading,
    element('p', 'Worlds, characters, locations, relationships and scenes. You can edit them here or ask Axiomant in chat.'));

  const search = appField('Search story', {name:'query', label:'Search story', type:'text'}, storyView.query);
  search.control.type = 'search';
  const kind = appField('Show', {name:'kind', label:'Show', type:'choice', options:['', ...Object.keys(storyEntityLabels)]}, storyView.kind);
  kind.control.replaceChildren();
  for (const [value, label] of [['', 'All'], ...Object.entries(storyEntityLabels)]) kind.control.add(new Option(label, value));
  const apply = () => { storyView = {kind:kind.control.value, query:search.control.value}; drawStoryList(); };
  search.control.oninput = apply; kind.control.onchange = apply;
  storyFields.append(search.wrap, kind.wrap);
  drawStoryList();

  const checks = consistency.issues || [];
  const issueBox = element('details', '', 'story-checks');
  issueBox.append(element('summary', `Consistency: ${checks.length ? checks.length + ' note(s)' : 'no notes'}`));
  if (!checks.length) issueBox.append(element('p', 'No missing links or broken references found.'));
  for (const issue of checks) {
    const row = element('div', '', `story-issue ${issue.severity}`);
    row.append(element('span', issue.severity), element('span', issue.message));
    if (issue.entity_id) row.append(appButton('Open', () => storyDetail(issue.entity_id)));
    issueBox.append(row);
  }
  storyFields.append(issueBox);
}

function drawStoryList() {
  const old = storyFields.querySelector('.story-list'); if (old) old.remove();
  const needle = storyView.query.trim().toLocaleLowerCase();
  const entities = storyEntities.filter(e => (!storyView.kind || e.entity_type === storyView.kind) &&
    (!needle || JSON.stringify(e.data).toLocaleLowerCase().includes(needle) || e.id.includes(needle)));
  const list = element('section', '', 'story-list');
  list.append(element('h3', `${storyView.kind ? storyEntityLabels[storyView.kind] : 'All entries'} · ${entities.length}`));
  if (!entities.length) list.append(element('p', needle || storyView.kind ? 'No matching entries.' : 'Nothing here yet. Create your first entry above.'));
  for (const entity of entities) {
    const card = element('article', '', 'story-card');
    const meta = element('div', '', 'story-meta');
    meta.append(element('span', `badge ${entity.entity_type}`, `badge ${entity.entity_type}`),
      element('small', `${entity.entity_type} · revision ${entity.revision}`));
    card.append(meta, element('h4', entity.data.name));
    const summary = entity.data.summary || entity.data.goal || entity.data.rules;
    if (summary) card.append(element('p', summary));
    const links = storyRelations.filter(r => r.source_id === entity.id || r.target_id === entity.id);
    if (links.length) card.append(element('small', `${links.length} relationship${links.length === 1 ? '' : 's'}`));
    card.append(appButton('Open & edit', () => storyDetail(entity.id), 'accent'));
    list.append(card);
  }
  storyFields.append(list);
}

async function downloadStory() {
  try {
    const {export: data} = await appRequest({action:'export'}, 'Export created');
    const blob = new Blob([JSON.stringify(data, null, 2)], {type:'application/json'});
    const url = URL.createObjectURL(blob), a = element('a', 'Download story JSON');
    a.href = url; a.download = `story-${storyProject}.json`; document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch { /* The error is visible in the panel. */ }
}

async function storyDetail(entityId) {
  if (storyPanel.open && storyPanel.dataset.storyOwner !== 'story') return;
  storyPanel.dataset.storyOwner = 'story';
  storyFormDirty = false;
  const request = ++storyRequest;
  storyOpenEntity = entityId;
  storyViewName = `entity:${entityId}`;
  appTitle('Story entry');
  storyFields.replaceChildren(); appNotice('Loading…');
  try {
    await loadStoryRegistry();
    const data = await appApi({action:'entity', entity_id:entityId});
    if (request !== storyRequest || storyPanel.dataset.storyOwner !== 'story') return;
    appNotice('');
    drawStoryDetail(data.entity, data.relations);
  } catch (err) { if (request === storyRequest && storyPanel.dataset.storyOwner === 'story') appNotice(err.message, true); }
}

function drawStoryDetail(entity, relations) {
  storyFields.replaceChildren();
  storyFields.append(appButton('← Back to overview', () => storyOverview()));
  storyFields.append(element('h3', `${storyEntityLabels[entity.entity_type]} · ${entity.data.name}`));
  const spec = appEntitySpec(entity.entity_type);
  const form = element('form', '', 'story-form');
  const controls = {};
  for (const field of spec.fields) {
    const item = appField(field.label, field, entity.data[field.name]);
    controls[field.name] = item.control; form.append(item.wrap);
  }
  for (const control of Object.values(controls)) control.oninput = () => { storyFormDirty = true; };
  const save = appButton('Save changes', saveStoryDetail, 'accent');
  save.type = 'submit'; form.append(save);
  form.onsubmit = event => { event.preventDefault(); saveStoryDetail(); };
  async function saveStoryDetail() {
    if (storySaving || !form.reportValidity()) return;
    storySaving = true;
    save.disabled = true;
    const data = {};
    for (const [name, control] of Object.entries(controls)) data[name] = control.value;
    try {
      await appRequest({action:'update', entity_id:entity.id, expected_revision:entity.revision, data});
      storyFormDirty = false;
      await storyDetail(entity.id);
    } catch { /* Keep all form values after a validation/concurrency error. */ }
    finally { storySaving = false; save.disabled = false; }
  }
  storyFields.append(form);

  const related = element('section', '', 'story-related');
  related.append(element('h3', 'Relationships'));
  if (!relations.length) related.append(element('p', 'No relationships yet.'));
  for (const relation of relations) {
    const otherId = relation.source_id === entity.id ? relation.target_id : relation.source_id;
    const direction = relation.source_id === entity.id ? '→' : '←';
    const spec = appRelationSpec(relation.relation_type);
    const row = element('div', '', 'story-relation');
    row.append(element('span', `${direction} ${spec?.label || relation.relation_type}: ${appEntityName(otherId)}`));
    const details = Object.entries(relation.data || {}).filter(([, value]) => value !== '');
    if (details.length) row.append(element('small', details.map(([key, value]) => `${key}: ${value}`).join(' · ')));
    row.append(appButton('Remove', async () => {
      if (!window.confirm('Remove this relationship?')) return;
      try { await appRequest({action:'unlink', relation_id:relation.id, confirm:true}, 'Relationship removed'); await storyDetail(entity.id); }
      catch { /* Error is shown in the panel. */ }
    }, 'danger'));
    related.append(row);
  }
  storyFields.append(related);
  storyFields.append(appButton('Add relationship…', () => storyLinkForm(entity)));
  storyFields.append(appButton(`Delete ${entity.entity_type}…`, async () => {
    if (!window.confirm(`Permanently delete “${entity.data.name}” and all its relationships?`)) return;
    try { await appRequest({action:'delete', entity_id:entity.id, confirm:true}, 'Entry deleted'); await storyOverview(); }
    catch { /* Error is shown in the panel. */ }
  }, 'danger'));
}

function storyLinkForm(entity) {
  storyOpenEntity = entity.id;
  storyViewName = `link:${entity.id}`;
  storyFields.replaceChildren();
  storyFields.append(appButton('← Back to entry', () => storyDetail(entity.id)));
  storyFields.append(element('h3', `Add relationship to ${entity.data.name}`));
  const relation = appField('Relationship', {name:'type', label:'Relationship', type:'choice',
    options:storyRegistry.relations.map(r => r.type)}, storyRegistry.relations[0].type);
  relation.control.replaceChildren();
  for (const spec of storyRegistry.relations) relation.control.add(new Option(`${spec.label} (${spec.source} → ${spec.target})`, spec.type));
  const target = appField('Other entry', {name:'target', label:'Other entry', type:'choice', options:[]}, '');
  const detailFields = element('div', '');
  relation.control.onchange = () => updateTargets();
  function updateTargets() {
    const spec = appRelationSpec(relation.control.value);
    target.control.replaceChildren();
    for (const candidate of storyEntities) {
      if (candidate.id === entity.id) continue;
      const forward = entity.entity_type === spec.source && candidate.entity_type === spec.target;
      const reverse = candidate.entity_type === spec.source && entity.entity_type === spec.target;
      if (forward || reverse) target.control.add(new Option(`${candidate.data.name} (${candidate.entity_type})`, candidate.id));
    }
    detailFields.replaceChildren();
    for (const field of spec.fields) {
      const item = appField(field.label, field, field.default);
      detailFields.append(item.wrap);
    }
  }
  updateTargets();
  storyFields.append(relation.wrap, target.wrap, detailFields);
  storyFields.append(appButton('Create relationship', async () => {
    const spec = appRelationSpec(relation.control.value);
    const other = storyEntities.find(e => e.id === target.control.value);
    if (!other) { appNotice('Choose another entry.', true); return; }
    let source = entity.id, destination = other.id;
    if (entity.entity_type !== spec.source) [source, destination] = [destination, source];
    const data = {};
    for (const field of spec.fields) {
      const control = detailFields.querySelector(`[data-field="${field.name}"]`);
      data[field.name] = control?.value ?? field.default;
    }
    try {
      await appRequest({action:'link', type:spec.type, source_id:source, target_id:destination, data}, 'Relationship created');
      await storyDetail(entity.id);
    } catch { /* Error is shown in the panel. */ }
  }, 'accent'));
}

async function storyCreateForm() {
  storyOpenEntity = null;
  storyViewName = 'create';
  storyFields.replaceChildren();
  appTitle('New story entry');
  storyFields.append(appButton('← Back to overview', () => storyOverview()));
  storyFields.append(element('h3', 'Create a story entry'));
  const kind = appField('Type', {name:'type', label:'Type', type:'choice',
    options:storyRegistry.entities.map(e => e.type)}, 'character');
  kind.control.replaceChildren();
  for (const spec of storyRegistry.entities) kind.control.add(new Option(spec.label, spec.type));
  const container = element('div', '');
  storyFields.append(kind.wrap, container);
  kind.control.onchange = () => drawCreateFields();
  function drawCreateFields() {
    container.replaceChildren();
    const spec = appEntitySpec(kind.control.value), controls = {};
    for (const field of spec.fields) {
      const item = appField(field.label, field, field.default);
      controls[field.name] = item.control; container.append(item.wrap);
    }
    container.append(appButton(`Create ${spec.singular}`, async () => {
      const data = {};
      for (const [name, control] of Object.entries(controls)) data[name] = control.value;
      try { await appRequest({action:'create', entity_type:spec.type, data}, 'Entry created'); await storyOverview(); }
      catch { /* Keep values visible after validation errors. */ }
    }, 'accent'));
  }
  drawCreateFields();
}

// Keep native app state in sync with the active project and AI tool changes.
function syncStoryPanel() {
  if (!storyPanelActive() || storyFields.inert) return;
  if (storyViewName.startsWith('entity:') || storyViewName === 'overview' || storyViewName === 'create' || storyViewName.startsWith('link:')) {
    if (storyProject !== project) storyOverview();
  }
}
function noteStoryChange(item, index) {
  if (!item.appChanged || !storyPanelActive() || storyFields.inert || storyViewName === 'create' || storyViewName.startsWith('link:')) return;
  // Saved history is replayed on every full reload.  Only refresh when the
  // current view has not already consumed this change.  Live turns carry the
  // same item once, which is sufficient for the native panel.
  const key = `${id}:${storyProject}:${storyViewName}:${index}`;
  if (storySeenChanges.has(key)) return;
  storySeenChanges.add(key);
  // Do not overwrite a half-filled form.  The overview and detail views are
  // safe to refresh; the user can explicitly reload a dirty form.
  if (storyFormDirty && storyViewName.startsWith('entity:')) return;
  if (storyOpenEntity) storyDetail(storyOpenEntity); else storyOverview();
}

$('storyApps').onclick = () => storyOverview(true);
storyPanel.addEventListener('close', () => { delete storyPanel.dataset.storyOwner; storyRequest++; storyOpenEntity = null; storyViewName = 'overview'; storyFormDirty = false; storySeenChanges.clear(); });
