/* Story Engineering / Novel Workshop native UI.  All data stays on the server. */
'use strict';

const storyPanel = $('panel'), storyFields = $('fields');
let storyRequest = 0, storyProject = '', storyRegistry = null;
let storyEntities = [], storyRelations = [], storyChapters = [], storyNovels = [];
let storyNovel = null, storyView = {kind:'', query:'', tab:'outline'};
let storyOpenEntity = null, storyFormDirty = false, storySaving = false, storyViewName = 'overview';
let storySeenChanges = new Set(), storyAiBusy = false;
const storyEntityLabels = {world:'Welten', character:'Figuren', location:'Orte', scene:'Szenen'};

function appButton(label, action, cls='') {
  const b = element('button', label, cls); b.type = 'button'; b.onclick = action; return b;
}
function appField(label, field, value) {
  const wrap = element('label', field.label + (field.required ? ' *' : ''));
  let control;
  if (field.type === 'choice') {
    control = element('select', '');
    for (const option of field.options) control.add(new Option(option || '—', option));
  } else {
    control = element(field.multiline ? 'textarea' : 'input', '');
    if (!field.multiline) control.type = field.type === 'number' ? 'number' : 'text';
    else control.rows = field.name === 'text' ? 18 : 4;
    if (field.max_chars) control.maxLength = field.max_chars;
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
  storyPanel.dataset.storyOwner = 'story';
  $('panelTitle').textContent = title;
  if (!storyPanel.open) storyPanel.showModal();
}
async function appApi(body) {
  return api('', {op:'app', app:'story-engineering', project:storyProject, ...(storyNovel && !body.novel_id ? {novel_id:storyNovel.id} : {}), ...body});
}
async function appRequest(body, success='Gespeichert', timeout = false) {
  if (storyNovel && !body.novel_id && !['novel_create','restore','novel_restore','restore_version','ai_apply','ai_discard','import'].includes(body.action)) body.novel_id = storyNovel.id;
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
function appRelationSpec(type) { return storyRegistry.relations.find(r => r.type === type); }
function appEntitySpec(type) { return storyRegistry.entities.find(e => e.type === type); }
function appDownload(data) {
  const binary = atob(data.content), bytes = new Uint8Array(binary.length);
  for (let i=0; i<binary.length; i++) bytes[i] = binary.charCodeAt(i);
  const blob = new Blob([bytes], {type:data.media_type}), url = URL.createObjectURL(blob);
  const a = element('a', ''); a.href=url; a.download=data.filename; document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function loadStoryRegistry() {
  if (storyRegistry) return storyRegistry;
  const data = await appApi({action:'list'});
  storyRegistry = data.apps.find(a => a.id === 'story-engineering');
  if (!storyRegistry) throw new Error('Story Engineering ist nicht verfügbar.');
  return storyRegistry;
}
function storyPanelActive() {
  return storyPanel.open && storyPanel.dataset.storyOwner === 'story' &&
    ['Story Engineering', 'Roman', 'Story entry', 'New story entry'].includes($('panelTitle').textContent);
}
async function storyOverview(force = false) {
  if (storyPanel.open && storyPanel.dataset.storyOwner !== 'story' && !force) return;
  storyPanel.dataset.storyOwner = 'story';
  const request = ++storyRequest;
  if (storyProject && storyProject !== project) storyNovel = null;
  storyProject = project;
  storyOpenEntity = null;
  storyViewName = 'overview';
  storyFields.replaceChildren();
  appTitle('Story Engineering');
  if (!project) {
    storyFields.append(element('p', 'Öffne einen Chat mit aktivem Projekt, um Romane zu verwalten.'));
    return;
  }
  appNotice('Lade…');
  try {
    await loadStoryRegistry();
    const data = await appApi({action:'overview', novel_id:storyNovel?.id || ''});
    if (request !== storyRequest || storyProject !== project || storyPanel.dataset.storyOwner !== 'story') return;
    storyEntities = data.entities; storyRelations = data.relations;
    storyChapters = data.chapters; storyNovels = data.novels; storyNovel = data.novel;
    appNotice('');
    drawStoryOverview(data);
  } catch (err) { if (request === storyRequest && storyPanel.dataset.storyOwner === 'story') appNotice(err.message, true); }
}

function drawStoryOverview(data) {
  storyFields.replaceChildren();
  const heading = element('div', '', 'story-heading');
  const title = element('div', '', 'story-title');
  title.append(element('h3', storyNovel ? storyNovel.title : 'Romanwerkstatt'),
    element('small', storyNovel ? `${storyNovel.data.status} · Revision ${storyNovel.revision}` : 'Kein Roman'));
  heading.append(title,
    appButton('+ Roman', () => storyNovelForm(), 'accent'),
    appButton('Manuskript', () => storyManuscript(), 'accent'),
    appButton('Export', storyExport));
  storyFields.append(heading);
  if (!storyNovel) {
    storyFields.append(element('p', 'Lege einen Roman an oder wähle einen vorhandenen Roman aus.'));
    drawNovelPicker();
    return;
  }
  const picker = element('label', 'Roman');
  const select = element('select', '');
  for (const novel of storyNovels) select.add(new Option(`${novel.title} (${novel.data.status})`, novel.id));
  select.value = storyNovel.id;
  select.onchange = () => { storyNovel = storyNovels.find(n => n.id === select.value); storyOverview(true); };
  picker.append(select); storyFields.append(picker);
  storyFields.append(appButton('Roman bearbeiten', () => storyNovelForm(storyNovel), ''), appButton('Roman in Papierkorb…', async () => { if (!confirm(`Roman „${storyNovel.title}“ und alle Inhalte in den Papierkorb verschieben?`)) return; try { await appRequest({action:'novel_delete',novel_id:storyNovel.id,confirm:true}, 'Roman in den Papierkorb'); storyNovel=null; await storyOverview(); } catch {} }, 'danger'));
  const tabs = element('div', '', 'story-tabs');
  for (const [key,label] of [['outline','Outline'],['entities','Welt & Figuren'],['versions','Versionen'],['trash','Papierkorb'],['ai','KI-Entwürfe']]) {
    const b = appButton(label, () => { storyView.tab=key; drawStoryOverview(data); }, storyView.tab===key?'accent':'');
    tabs.append(b);
  }
  storyFields.append(tabs);
  if (storyView.tab === 'outline') drawOutline(data);
  else if (storyView.tab === 'entities') drawEntityBrowser(data);
  else if (storyView.tab === 'versions') drawVersions(data.versions);
  else if (storyView.tab === 'trash') drawTrash(data);
  else drawAiDrafts(data.ai_drafts || []);
}
function drawNovelPicker() {
  const list = element('div', 'story-novel-list');
  for (const novel of storyNovels) {
    const card = element('article', '', 'story-card');
    card.append(element('h4', novel.title), element('p', novel.data.synopsis || novel.data.status));
    card.append(appButton('Öffnen', () => { storyNovel=novel; storyOverview(true); }, 'accent'));
    list.append(card);
  }
  storyFields.append(list);
}
function drawOutline(data) {
  const heading = element('div', 'story-section-heading');
  heading.append(element('h3', `Kapitel & Szenen · ${storyChapters.length}`),
    appButton('+ Kapitel', () => storyChapterForm(), 'accent'),
    appButton('+ Szene', () => storyCreateForm('scene')));
  storyFields.append(heading);
  if (!storyChapters.length) storyFields.append(element('p', 'Noch keine Kapitel. Lege das erste Kapitel an.'));
  for (const chapter of storyChapters) {
    const card = element('section', '', 'story-chapter');
    const head = element('div', 'story-chapter-head');
    head.append(element('h4', `Kapitel ${chapter.data.order}: ${chapter.title}`),
      appButton('Bearbeiten', () => storyChapterForm(chapter)), appButton('↑', async () => { const ids=storyChapters.map(c=>c.id),i=ids.indexOf(chapter.id); if(i>0){[ids[i-1],ids[i]]=[ids[i],ids[i-1]];await appRequest({action:'chapters_reorder',ordered_ids:ids},'Reihenfolge gespeichert');await storyOverview();} }), appButton('↓', async () => { const ids=storyChapters.map(c=>c.id),i=ids.indexOf(chapter.id); if(i<ids.length-1){[ids[i],ids[i+1]]=[ids[i+1],ids[i]];await appRequest({action:'chapters_reorder',ordered_ids:ids},'Reihenfolge gespeichert');await storyOverview();} }),
      appButton('Löschen', () => { if (confirm(`Kapitel „${chapter.title}“ und seine Szenen in den Papierkorb verschieben?`)) appRequest({action:'chapter_delete',chapter_id:chapter.id,confirm:true}, 'In den Papierkorb').then(() => storyOverview()); }, 'danger'));
    card.append(head);
    if (chapter.data.summary) card.append(element('p', chapter.data.summary));
    const scenes = storyEntities.filter(e => e.entity_type === 'scene' && e.chapter_id === chapter.id)
      .sort((a,b) => a.data.order-b.data.order || a.data.name.localeCompare(b.data.name));
    if (!scenes.length) card.append(element('p', 'Keine Szenen in diesem Kapitel.'));
    for (const scene of scenes) {
      const row = element('div', 'story-scene-row');
      const words = (scene.data.text || '').trim() ? (scene.data.text.trim().split(/\s+/).length) : 0;
      row.append(element('button', `${scene.data.name} · ${scene.data.status} · ${words} Wörter`, 'story-scene-open'));
      row.lastChild.onclick = () => storyDetail(scene.id);
      row.append(appButton('Text', () => storyDetail(scene.id, true)), appButton('↑', async () => { const scenes=storyEntities.filter(e=>e.entity_type==='scene'&&e.chapter_id===chapter.id).sort((a,b)=>a.data.order-b.data.order),ids=scenes.map(e=>e.id),i=ids.indexOf(scene.id);if(i>0){[ids[i-1],ids[i]]=[ids[i],ids[i-1]];await appRequest({action:'scenes_reorder',chapter_id:chapter.id,ordered_ids:ids},'Reihenfolge gespeichert');await storyOverview();} }), appButton('↓', async () => { const scenes=storyEntities.filter(e=>e.entity_type==='scene'&&e.chapter_id===chapter.id).sort((a,b)=>a.data.order-b.data.order),ids=scenes.map(e=>e.id),i=ids.indexOf(scene.id);if(i<scenes.length-1){[ids[i],ids[i+1]]=[ids[i+1],ids[i]];await appRequest({action:'scenes_reorder',chapter_id:chapter.id,ordered_ids:ids},'Reihenfolge gespeichert');await storyOverview();} }));
      card.append(row);
    }
    storyFields.append(card);
  }
  drawConsistency(data.consistency);
}
function drawEntityBrowser(data) {
  const heading = element('div', 'story-section-heading');
  heading.append(element('h3', 'Welt, Figuren, Orte und Szenen'), appButton('+ Eintrag', () => storyCreateForm()));
  storyFields.append(heading);
  const search = appField('Suche', {name:'query',label:'Suche',type:'text'}, storyView.query);
  search.control.type='search'; search.control.id='storySearch';
  const kind = appField('Zeigen', {name:'kind',label:'Zeigen',type:'choice',options:['',...Object.keys(storyEntityLabels)]}, storyView.kind);
  kind.control.replaceChildren(); for (const [v,l] of [['','Alle'],...Object.entries(storyEntityLabels)]) kind.control.add(new Option(l,v));
  const apply=()=>{const refocus=document.activeElement===search.control,caret=search.control.selectionStart;storyView={...storyView,query:search.control.value,kind:kind.control.value};drawStoryOverview(data);if(refocus){const next=storyFields.querySelector('#storySearch');if(next){next.focus();next.setSelectionRange(caret,caret);}}};
  search.control.oninput=apply; kind.control.onchange=apply;
  storyFields.append(search.wrap,kind.wrap);
  const needle=storyView.query.trim().toLocaleLowerCase();
  const entities=storyEntities.filter(e=>(!storyView.kind||e.entity_type===storyView.kind)&&(!needle||JSON.stringify(e.data).toLocaleLowerCase().includes(needle)||e.id.includes(needle)));
  const list=element('section','','story-list'); list.append(element('h3',`${entities.length} Einträge`));
  if(!entities.length) list.append(element('p','Keine passenden Einträge.'));
  for(const entity of entities){
    const card=element('article','','story-card');
    card.append(element('div','',`badge ${entity.entity_type}`),element('h4',entity.data.name));
    const summary=entity.data.summary||entity.data.goal||entity.data.rules;
    if(summary) card.append(element('p',summary));
    card.append(appButton('Öffnen & bearbeiten',()=>storyDetail(entity.id),'accent'));
    list.append(card);
  }
  storyFields.append(list);
}
function drawConsistency(consistency) {
  const issues=consistency.issues||[];
  const box=element('details','','story-checks');
  box.append(element('summary',`Kontrolle: ${issues.length?issues.length+' Hinweis/Hinweise':'keine strukturellen Hinweise'}`));
  if(!issues.length) box.append(element('p','Keine fehlenden Verknüpfungen oder ungültigen Referenzen gefunden.'));
  for(const issue of issues){
    const row=element('div','',`story-issue ${issue.severity}`);
    row.append(element('span',issue.severity),element('span',issue.message));
    if(issue.entity_id) row.append(appButton('Öffnen',()=>storyDetail(issue.entity_id)));
    box.append(row);
  }
  storyFields.append(box);
}

function storyNovelForm(novel=null) {
  storyViewName='novel-form'; storyFields.replaceChildren(); appTitle('Roman');
  storyFields.append(appButton('← Zurück',()=>storyOverview()));
  storyFields.append(element('h3',novel?'Roman bearbeiten':'Neuen Roman anlegen'));
  const form=element('form','','story-form'), controls={};
  const specs=[
    {name:'title',label:'Titel',type:'text',required:true},
    ...['author','genre','theme','tone','pov','tense'].map(name=>({name,label:name,type:'text'})),
    {name:'synopsis',label:'Synopsis',type:'text',multiline:true},
    {name:'target_words',label:'Ziel-Wortzahl',type:'number'},
    {name:'status',label:'Status',type:'choice',options:['idea','outline','writing','revision','complete']},
  ];
  for(const field of specs){const item=appField(field.label,field,novel?(field.name==='title'?novel.title:novel.data[field.name]):field.default);controls[field.name]=item.control;form.append(item.wrap);}
  form.append(appButton(novel?'Änderungen speichern':'Roman anlegen',async()=>{
    if(!form.reportValidity())return;
    const data={};for(const [name,control] of Object.entries(controls))data[name]=control.value;
    try{
      const result=await appRequest(novel?{action:'novel_update',novel_id:novel.id,data,expected_revision:novel.revision}:{action:'novel_create',data},'Roman gespeichert');
      storyNovel=result.novel;storyFormDirty=false;await storyOverview();
    }catch{/* Values remain visible after errors. */}
  },'accent'));
  form.onsubmit=e=>e.preventDefault();storyFields.append(form);
}
function storyChapterForm(chapter=null) {
  storyViewName='chapter-form';storyFields.replaceChildren();appTitle('Kapitel');
  storyFields.append(appButton('← Zurück',()=>storyOverview()));storyFields.append(element('h3',chapter?'Kapitel bearbeiten':'Neues Kapitel'));
  const form=element('form','','story-form'),controls={};
  const specs=[{name:'title',label:'Titel',type:'text',required:true},{name:'order',label:'Reihenfolge',type:'number'},
    {name:'act',label:'Akt',type:'text'},{name:'summary',label:'Zusammenfassung',type:'text',multiline:true},
    {name:'status',label:'Status',type:'choice',options:['outline','draft','revised','published']}];
  for(const field of specs){const item=appField(field.label,field,chapter?(field.name==='title'?chapter.title:chapter.data[field.name]):field.default);controls[field.name]=item.control;form.append(item.wrap);}
  form.append(appButton(chapter?'Speichern':'Kapitel anlegen',async()=>{
    if(!form.reportValidity())return;const data={};for(const [n,c] of Object.entries(controls))data[n]=c.value;
    try{await appRequest(chapter?{action:'chapter_update',chapter_id:chapter.id,data,expected_revision:chapter.revision}:{action:'chapter_create',novel_id:storyNovel.id,data},'Kapitel gespeichert');await storyOverview();}catch{}
  },'accent'));
  form.onsubmit=e=>e.preventDefault();storyFields.append(form);
}

async function storyDetail(entityId, manuscript=false) {
  if(storyPanel.open&&storyPanel.dataset.storyOwner!=='story')return;
  storyPanel.dataset.storyOwner='story';storyFormDirty=false;
  const request=++storyRequest;storyOpenEntity=entityId;storyViewName=`entity:${entityId}`;
  appTitle('Story entry');storyFields.replaceChildren();appNotice('Lade…');
  try{
    await loadStoryRegistry();const data=await appApi({action:'entity',entity_id:entityId,novel_id:storyNovel.id});
    if(request!==storyRequest||storyPanel.dataset.storyOwner!=='story')return;
    appNotice('');drawStoryDetail(data.entity,data.relations,manuscript);
  }catch(err){if(request===storyRequest)appNotice(err.message,true);}
}
function drawStoryDetail(entity,relations,manuscript=false) {
  storyFields.replaceChildren();storyFields.append(appButton('← Zurück zum Roman',()=>storyOverview()));
  storyFields.append(element('h3',`${storyEntityLabels[entity.entity_type]} · ${entity.data.name}`));
  const spec=appEntitySpec(entity.entity_type),form=element('form','','story-form'),controls={};
  const fields=manuscript&&entity.entity_type==='scene'?spec.fields.filter(f=>['name','status','order','text'].includes(f.name)):spec.fields;
  for(const field of fields){const item=appField(field.label,field,entity.data[field.name]);controls[field.name]=item.control;form.append(item.wrap);}
  for(const control of Object.values(controls))control.oninput=()=>{storyFormDirty=true;};
  const save=appButton('Änderungen speichern',saveStoryDetail,'accent');save.type='submit';form.append(save);
  form.onsubmit=e=>{e.preventDefault();saveStoryDetail();};
  async function saveStoryDetail(){
    if(storySaving||!form.reportValidity())return;storySaving=true;save.disabled=true;
    const data={};for(const [name,control] of Object.entries(controls))data[name]=control.value;
    try{await appRequest({action:'update',entity_id:entity.id,expected_revision:entity.revision,data},'Gespeichert');storyFormDirty=false;await storyDetail(entity.id,manuscript);}catch{}
    finally{storySaving=false;save.disabled=false;}
  }
  storyFields.append(form);
  if(entity.entity_type==='scene'){
    const chapter=appField('Kapitel',{name:'chapter',label:'Kapitel',type:'choice',options:storyChapters.map(c=>c.id)},entity.chapter_id);
    chapter.control.replaceChildren();for(const c of storyChapters)chapter.control.add(new Option(`Kapitel ${c.data.order}: ${c.title}`,c.id));
    storyFields.append(chapter.wrap,appButton('Kapitelzuordnung speichern',async()=>{
      try{await appRequest({action:'update',entity_id:entity.id,expected_revision:entity.revision,chapter_id:chapter.control.value,data:{}},'Kapitel zugeordnet');await storyDetail(entity.id,manuscript);}catch{}
    }));
  }
  const related=element('section','','story-related');related.append(element('h3','Beziehungen'));
  if(!relations.length)related.append(element('p','Noch keine Beziehungen.'));
  for(const relation of relations){
    const otherId=relation.source_id===entity.id?relation.target_id:relation.source_id;
    const direction=relation.source_id===entity.id?'→':'←',spec=appRelationSpec(relation.relation_type);
    const row=element('div','','story-relation');row.append(element('span',`${direction} ${spec?.label||relation.relation_type}: ${appEntityName(otherId)}`));
    const details=Object.entries(relation.data||{}).filter(([,v])=>v!=='');if(details.length)row.append(element('small',details.map(([k,v])=>`${k}: ${v}`).join(' · ')));
    row.append(appButton('Entfernen',async()=>{if(!confirm('Diese Beziehung entfernen?'))return;try{await appRequest({action:'unlink',relation_id:relation.id,confirm:true},'Beziehung entfernt');await storyDetail(entity.id);}catch{}} ,'danger'));
    related.append(row);
  }
  storyFields.append(related,appButton('Beziehung hinzufügen…',()=>storyLinkForm(entity)));
  storyFields.append(appButton(`${entity.entity_type} in Papierkorb…`,async()=>{
    if(!confirm(`„${entity.data.name}“ in den Papierkorb verschieben?`))return;
    try{await appRequest({action:'delete',entity_id:entity.id,confirm:true},'In den Papierkorb');await storyOverview();}catch{}
  },'danger'));
}
function storyLinkForm(entity) {
  storyViewName=`link:${entity.id}`;storyFields.replaceChildren();appTitle('Beziehung');
  storyFields.append(appButton('← Zurück zum Eintrag',()=>storyDetail(entity.id)),element('h3',`Beziehung zu ${entity.data.name}`));
  const relation=appField('Beziehung',{name:'type',label:'Beziehung',type:'choice',options:storyRegistry.relations.map(r=>r.type)},storyRegistry.relations[0].type);
  relation.control.replaceChildren();for(const spec of storyRegistry.relations)relation.control.add(new Option(`${spec.label} (${spec.source} → ${spec.target})`,spec.type));
  const target=appField('Anderer Eintrag',{name:'target',label:'Anderer Eintrag',type:'choice',options:[]},''),details=element('div','');
  function updateTargets(){const spec=appRelationSpec(relation.control.value);target.control.replaceChildren();for(const candidate of storyEntities){if(candidate.id===entity.id)continue;const forward=entity.entity_type===spec.source&&candidate.entity_type===spec.target;const reverse=candidate.entity_type===spec.source&&entity.entity_type===spec.target;if(forward||reverse)target.control.add(new Option(`${candidate.data.name} (${candidate.entity_type})`,candidate.id));}details.replaceChildren();for(const field of spec.fields)details.append(appField(field.label,field,field.default).wrap);}
  relation.control.onchange=updateTargets;updateTargets();storyFields.append(relation.wrap,target.wrap,details);
  storyFields.append(appButton('Beziehung erstellen',async()=>{const spec=appRelationSpec(relation.control.value),other=storyEntities.find(e=>e.id===target.control.value);if(!other){appNotice('Bitte einen Eintrag wählen.',true);return;}let source=entity.id,destination=other.id;if(entity.entity_type!==spec.source)[source,destination]=[destination,source];const data={};for(const field of spec.fields)data[field.name]=details.querySelector(`[data-field="${field.name}"]`)?.value??field.default;try{await appRequest({action:'link',type:spec.type,source_id:source,target_id:destination,data},'Beziehung erstellt');await storyDetail(entity.id);}catch{}},'accent'));
}
async function storyCreateForm(preselected='') {
  storyOpenEntity=null;storyViewName='create';storyFields.replaceChildren();appTitle('New story entry');
  storyFields.append(appButton('← Zurück',()=>storyOverview()),element('h3','Story-Eintrag anlegen'));
  const kind=appField('Typ',{name:'type',label:'Typ',type:'choice',options:storyRegistry.entities.map(e=>e.type)},preselected||'character');
  kind.control.replaceChildren();for(const spec of storyRegistry.entities)kind.control.add(new Option(spec.label,spec.type));
  const container=element('div','');storyFields.append(kind.wrap,container);
  let chapter=storyChapters[0]?.id||'';
  if(preselected==='scene'&&storyChapters.length){const select=appField('Kapitel',{name:'chapter',label:'Kapitel',type:'choice',options:storyChapters.map(c=>c.id)},chapter);chapter=select.control.value;storyFields.insertBefore(select.wrap,container);select.control.onchange=()=>chapter=select.control.value;}
  function draw(){container.replaceChildren();const spec=appEntitySpec(kind.control.value),controls={};for(const field of spec.fields){const item=appField(field.label,field,field.default);controls[field.name]=item.control;container.append(item.wrap);}container.append(appButton(`Eintrag anlegen`,async()=>{const data={};for(const [n,c]of Object.entries(controls))data[n]=c.value;try{await appRequest({action:'create',entity_type:spec.type,data,chapter_id:chapter},'Eintrag angelegt');await storyOverview();}catch{}} ,'accent'));}kind.control.onchange=draw;draw();
}

function drawVersions(versions) {
  storyFields.append(element('h3',`Versionen · ${versions.length}`));
  if(!versions.length)storyFields.append(element('p','Noch keine Versionen. Beim Speichern wird der vorherige Stand gesichert.'));
  for(const version of versions){const row=element('div','story-version');row.append(element('div','',`${version.owner_type} ${version.owner_id} · Revision ${version.revision}`),element('small',version.created_at),appButton('Wiederherstellen',async()=>{if(!confirm('Diese Version wiederherstellen? Der aktuelle Stand wird ebenfalls gesichert.'))return;try{await appRequest({action:'restore_version',version_id:version.id,confirm:true},'Version wiederhergestellt');await storyOverview();}catch{}},'accent'));storyFields.append(row);}
}
function drawTrash(data) {
  storyFields.append(element('h3','Papierkorb'));
  const deletedNovels=(data.trash.novels||[]).filter(n=>n.deleted_at),deletedEntities=(data.trash.entities||[]).filter(e=>e.deleted_at);
  if(!deletedNovels.length&&!deletedEntities.length)storyFields.append(element('p','Der Papierkorb ist leer.'));
  for(const novel of deletedNovels){const row=element('div','story-trash-row');row.append(element('span',`Roman: ${novel.title}`),appButton('Wiederherstellen',async()=>{await appRequest({action:'novel_restore',novel_id:novel.id,confirm:true},'Roman wiederhergestellt');await storyOverview();}));storyFields.append(row);}
  for(const chapter of (data.trash.chapters||[]).filter(c=>c.deleted_at)){const row=element('div','story-trash-row');row.append(element('span',`Kapitel: ${chapter.title}`),appButton('Wiederherstellen',async()=>{await appRequest({action:'chapter_restore',chapter_id:chapter.id,confirm:true},'Kapitel wiederhergestellt');await storyOverview();}));storyFields.append(row);}
  for(const entity of deletedEntities){const row=element('div','story-trash-row');row.append(element('span',`${entity.entity_type}: ${entity.data.name}`),appButton('Wiederherstellen',async()=>{await appRequest({action:'restore',entity_id:entity.id,confirm:true},'Eintrag wiederhergestellt');await storyOverview();}));storyFields.append(row);}
}

async function storyManuscript() {
  if(!storyNovel)return;storyViewName='manuscript';storyFields.replaceChildren();appTitle('Manuskript');appNotice('Lade Manuskript…');
  try{const data=await appApi({action:'manuscript',novel_id:storyNovel.id});storyFields.replaceChildren();appNotice('');
    const head=element('div','story-heading');head.append(element('h3',`${data.novel.title} · ${data.word_count.toLocaleString()} Wörter`),appButton('← Outline',()=>storyOverview()),appButton('Export',storyExport));storyFields.append(head);
    storyFields.append(element('p',`${data.chapters.length} Kapitel · Text wird beim Speichern der jeweiligen Szene übernommen.`));
    const preview=element('article','story-manuscript');preview.textContent=data.text||'Noch kein Manuskripttext. Öffne eine Szene im Outline, um Text zu schreiben.';storyFields.append(preview);
  }catch(err){appNotice(err.message,true);}
}
async function storyExport() {
  if(!storyNovel)return;
  const box=element('div','story-export');box.append(element('h3','Roman exportieren'));
  for(const [format,label]of [['json','Vollständiges JSON-Backup'],['markdown','Manuskript Markdown'],['docx','Manuskript DOCX'],['epub','Manuskript EPUB'],['pdf','Manuskript PDF (lateinische Schrift)']])box.append(appButton(label,async()=>{try{const result=await appRequest({action:'export',format},'Export erstellt');if(result.download)appDownload(result.download);else{const blob=new Blob([JSON.stringify(result.export,null,2)],{type:'application/json'}),url=URL.createObjectURL(blob),a=element('a','');a.href=url;a.download=`${storyNovel.title}.json`;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}}catch{}}));
  storyFields.replaceChildren(appButton('← Zurück',()=>storyOverview()),box, element('h3','Backup importieren'), storyImportForm());
}

function storyImportForm() {
  const form=element('form','','story-form');
  const file=element('input',''); file.type='file'; file.accept='.json,application/json'; file.required=true;
  const label=element('label','JSON-Backup auswählen'); label.append(file); form.append(label);
  form.append(appButton('Backup importieren',async()=>{
    if(!file.files.length){appNotice('Bitte eine JSON-Datei wählen.',true);return;}
    if(!confirm('Dieses Backup in das aktive Projekt importieren? Vorhandene Romane mit gleichem Titel werden abgelehnt.'))return;
    try{const text=await file.files[0].text(),backup=JSON.parse(text);await appRequest({action:'import',backup,confirm:true},'Backup importiert');await storyOverview();}catch(err){appNotice(err.message,true);}
  },'accent'));
  form.onsubmit=e=>e.preventDefault();return form;
}

function drawAiDrafts(drafts) {
  storyFields.append(element('h3','KI-Entwürfe – nichts wird automatisch übernommen'));
  const controls=element('div','story-ai-controls');
  const kind=appField('Aufgabe',{name:'kind',label:'Aufgabe',type:'choice',options:['briefing','worldbuilding','outline','scene','revise','continuity']},'scene');
  const instruction=appField('Anweisung',{name:'instruction',label:'Anweisung',type:'text',multiline:true},'Schreibe eine zusammenhängende Szene auf Basis der Outline.');
  controls.append(kind.wrap,instruction.wrap,appButton('Entwurf erzeugen',async()=>{
    if(storyAiBusy)return;storyAiBusy=true;appNotice('KI-Entwurf wird erzeugt; das kann einen Moment dauern…');
    try{await appRequest({action:'ai_generate',kind:kind.control.value,instruction:instruction.control.value},'Entwurf gespeichert – bitte prüfen',true);storyView.tab='ai';await storyOverview();}catch{}finally{storyAiBusy=false;}
  },'accent'));
  storyFields.append(controls);
  storyFields.append(element('p','Die KI erstellt nur einen prüfbaren Entwurf. Übernehmen oder Verwerfen erfolgt ausdrücklich durch dich.'));
  for(const draft of drafts){const card=element('article','','story-card');card.append(element('h4',`${draft.kind} · ${draft.status}`),element('pre',JSON.stringify(draft.payload,null,2)));
    if(draft.status==='pending'){const actions=element('div','');actions.append(appButton('Entwurf übernehmen',async()=>{if(!confirm('Diesen KI-Entwurf jetzt in den Roman übernehmen?'))return;try{await appRequest({action:'ai_apply',novel_id:storyNovel.id,draft_id:draft.id,confirm:true},'Entwurf übernommen');await storyOverview();}catch{}},'accent'),appButton('Verwerfen',async()=>{await appRequest({action:'ai_discard',novel_id:storyNovel.id,draft_id:draft.id},'Entwurf verworfen');await storyOverview();},'danger'));card.append(actions);}
    storyFields.append(card);
  }
}

// Keep native app state in sync with the active project and AI tool changes.
function syncStoryPanel() {
  if(!storyPanelActive()||storyFields.inert)return;
  if(storyProject!==project)storyOverview();
}
function noteStoryChange(item,index) {
  if(!item.appChanged||!storyPanelActive()||storyFields.inert||['create','novel-form','chapter-form','manuscript'].includes(storyViewName)||storyViewName.startsWith('link:'))return;
  const key=`${id}:${storyProject}:${storyViewName}:${index}`;if(storySeenChanges.has(key))return;storySeenChanges.add(key);
  if(storyFormDirty&&storyViewName.startsWith('entity:'))return;
  if(storyOpenEntity)storyDetail(storyOpenEntity);else storyOverview();
}
$('storyApps').onclick=()=>{storyNovel=null;storyOverview(true);};
storyPanel.addEventListener('close',()=>{delete storyPanel.dataset.storyOwner;storyRequest++;storyOpenEntity=null;storyViewName='overview';storyFormDirty=false;storySeenChanges.clear();});
