'use strict';
// Media drafts never follow a model switch into a different provider or text chat.
const inputModes = new Map();
const modeNames = {references:'Reference photos', start:'Start frame', frames:'Start + end frames',
  edit:'Edit video', extend:'Extend video', voice_reference:'Own voice (MP3/WAV/OGG)'};
const photoTypes = 'image/jpeg,image/png,image/webp';
const voiceTypes = 'audio/mpeg,audio/wav,audio/ogg';
const voiceMode = () => inputMode() === 'voice_reference';
function mediaSpec() {
  return catalog?.find(m => m.id === picker.value && Object.keys(m.mediaInputs || {}).length);
}
const fileKey = () => mediaSpec() ? JSON.stringify([draftKey(), picker.value]) : draftKey();
const inputMode = () => inputModes.get(fileKey()) || '';
const videoMode = () => ['edit','extend'].includes(inputMode());
function showInputMode() {
  const spec = mediaSpec();
  $('inputMode').hidden = !spec;
  $('files').accept = !spec ? '' : videoMode() ? 'video/mp4' : voiceMode() ? voiceTypes : photoTypes;
  if (!spec) return;
  const mode = $('inputMode');
  mode.replaceChildren(new Option('Text only', ''), ...Object.entries(spec.mediaInputs).map(([k,n]) =>
    new Option(modeNames[k] + (k === 'references' ? ` · up to ${n}` : ''), k)));
  mode.value = inputMode();
}
$('inputMode').onchange = e => {
  const mode = e.target.value;
  if (!mode && attachments().length) {
    if (!confirm('Remove all inputs from this draft?')) return showInputMode();
    fileDrafts.delete(fileKey());
  }
  inputModes.set(fileKey(), mode);
  showAttachments();
};
function inferMode(files) {
  const modes = mediaSpec().mediaInputs;
  const mode = modes.voice_reference ? 'voice_reference' : modes.references ? 'references' : files.length === 2 && modes.frames ? 'frames' : 'start';
  inputModes.set(fileKey(), mode);
  showInputMode();
}
function inputIssue(files) {
  const mode = inputMode(), limit = mediaSpec().mediaInputs[mode];
  if (videoMode() && files.some(f => f.type !== 'video/mp4')) return 'Select one MP4 video.';
  if (voiceMode() && files.some(f => !voiceTypes.split(',').includes(f.type))) return 'Select one MP3, WAV or OGG voice reference.';
  if (!videoMode() && !voiceMode() && files.some(f => !photoTypes.split(',').includes(f.type))) return 'Use JPEG, PNG or WebP photos.';
  if (mode === 'frames' && files.length === 1) return 'Add the end frame or choose Start frame.';
  if (!limit || files.length > limit) return `Remove extra inputs · ${limit || 0} allowed in this mode.`;
  return '';
}
function inputLabel(i) {
  if (inputMode() === 'references') return `#${i+1} · `;
  if (['start','frames'].includes(inputMode())) return i ? 'End · ' : 'Start · ';
  return '';
}
function inputHint(files) {
  if (!mediaSpec()) return files.length ? 'Temporary upload · 24 h' : '';
  if (!files.length) return inputMode() ? (videoMode() ? 'Add one MP4 · 20 MiB max' : voiceMode() ? 'Add one MP3, WAV or OGG · up to 30 seconds' : 'Drop, paste or choose photos · 20 MiB total') : '';
  const names = inputMode() === 'references' && files.some(f => f.photo);
  return `${files.length} selected${names ? ' + profile names' : ''} → ${mediaSpec().provider} on Send · Click to remove`;
}
async function mediaPayload() {
  const files = [...attachments()], mode = inputMode();
  const names = await uploadAttachments(files.filter(f => !f.photo));
  return {mode, items:files.map(f => f.photo ? {photo:f.photo, revision:f.revision} : {upload:names.shift()})};
}
function dropFiles(node, receive) {
  node.ondragover = e => { e.preventDefault(); node.classList.add('dropping'); };
  node.ondragleave = () => node.classList.remove('dropping');
  node.ondrop = e => {
    e.preventDefault(); node.classList.remove('dropping');
    if (e.dataTransfer.files.length) receive([...e.dataTransfer.files]);
  };
}
dropFiles(document.querySelector('footer'), attach);
async function loadThumb(img, key) {
  try {
    const res = await fetch('/references/' + encodeURIComponent(key), {
      headers:{Authorization:'Bearer ' + token}, redirect:'error', cache:'no-store'});
    if (!res.ok) throw new Error();
    const blob = await res.blob();
    if (!img.isConnected) return;
    localPreview(img, blob);
  } catch { img.alt = 'Unavailable'; }
}
function localPreview(img, blob) {
  const url = URL.createObjectURL(blob);
  img.onload = img.onerror = () => URL.revokeObjectURL(url);
  img.src = url;
}
$('references').onclick = async () => {
  if (posting || picker.disabled) return;
  const gen = ++panelGeneration;
  $('panelTitle').textContent = 'Reference library';
  $('feedback').textContent = 'Loading…';
  fields.replaceChildren();
  panel.showModal();
  try {
    const data = await api('', {op:'references'});
    if (gen !== panelGeneration || !panel.open) return;
    $('feedback').textContent = '';
    drawReferences(data);
  } catch (err) { if (gen === panelGeneration) $('feedback').textContent = err.message; }
};
function photoButton(photo, title, click) {
  const tile = button('', click, 'photo-tile');
  tile.title = title;
  tile.setAttribute('aria-label', title);
  const img = element('img', '');
  img.alt = '';
  tile.append(img);
  if (photo.id) loadThumb(img, photo.id);
  else localPreview(img, photo);
  return tile;
}
function drawReferences(data, chosen = [...attachments()]) {
  const spec = mediaSpec(), enabled = spec && !videoMode() && !voiceMode();
  const tiles = new Map();
  const search = input('search', 'Find a person, object or place');
  const list = element('div','');
  const bar = element('div','','preset-controls ref-bar');
  const add = button('+ New profile', () => editReference(data,chosen));
  const use = button('Apply', () => {
    if (chosen.length && !inputMode()) inferMode(chosen);
    fileDrafts.set(fileKey(), chosen);
    showAttachments(); panel.close(); composer.focus();
  }, 'accent');
  bar.append(add);
  if (enabled) bar.append(use);
  const hint = enabled ? 'Select photos in order, across multiple profiles. Apply stages them without sending.' :
    'Manage profiles here. Choose an image or video model with photo input to use them.';
  fields.replaceChildren(element('small', hint), bar, search, list,
    element('small','Shared with this workspace. Only use photos you have permission to share.'));
  function update() {
    for (const [key,tile] of tiles) {
      const index = chosen.findIndex(f => f.photo === key);
      tile.setAttribute('aria-pressed', String(index >= 0));
      tile.dataset.order = index >= 0 ? index+1 : '';
    }
    use.textContent = `Apply · ${chosen.length} selected`;
  }
  function toggle(p, photo) {
    $('feedback').textContent = '';
    const i = chosen.findIndex(f => f.photo === photo.id);
    if (i >= 0) chosen.splice(i,1);
    else {
      const modes = spec.mediaInputs;
      const max = modes[inputMode()] || modes.references || modes.frames || modes.start;
      if (chosen.length >= max) { $('feedback').textContent = `Limit: ${max}. Deselect a photo first.`; return; }
      if (chosen.reduce((s,f) => s+f.size, photo.size) > 20*1024*1024) {
        $('feedback').textContent = 'Selection exceeds 20 MiB.'; return;
      }
      chosen.push({photo:photo.id, revision:p.revision, type:'image/jpeg', name:p.name, size:photo.size});
    }
    update();
  }
  for (const p of data.profiles) {
    const card = element('section','','ref-card');
    const row = element('div','','preset-controls');
    row.append(element('strong',p.name), element('small',`${p.kind} · ${p.photos.length}`),
      button('Edit', () => editReference(data,chosen,p)));
    const grid = element('div','','photo-grid');
    p.photos.forEach((photo,i) => {
      const tile = photoButton(photo, `${p.name} · ${i+1}`, () => toggle(p,photo));
      tile.disabled = !enabled;
      tiles.set(photo.id,tile); grid.append(tile);
    });
    card.append(row,grid); list.append(card);
  }
  if (!data.profiles.length) list.append(element('p','Create one profile per person. For a couple, choose at least one clear photo of each person, then use their profile names in your prompt.'));
  search.hidden = data.profiles.length < 4;
  search.oninput = () => [...list.children].forEach(c => {c.hidden = !c.textContent.toLowerCase().includes(search.value.toLowerCase());});
  update(); panel.scrollTop = 0;
}
function editReference(data,chosen,p) {
  $('feedback').textContent = '';
  const name = input('text','Name used in your prompt',p?.name);
  name.maxLength = 48;
  const kind = choose(['Person','Object','Place'].map(t => [t,t]));
  kind.value = p?.kind || 'Person';
  const files = input('file','');
  files.multiple = true; files.hidden = true; files.required = false; files.accept = photoTypes;
  const grid = element('div','','photo-grid');
  const drop = button('+ Add photos · drop or paste here', () => files.click(), 'ref-drop');
  const added = [], remove = new Set();
  function redraw() {
    grid.replaceChildren();
    for (const photo of p?.photos || []) {
      const tile = photoButton(photo, 'Remove / restore photo', () => {
        if (remove.has(photo.id)) remove.delete(photo.id); else remove.add(photo.id);
        redraw();
      });
      tile.classList.toggle('removed',remove.has(photo.id)); grid.append(tile);
    }
    added.forEach((f,i) => grid.append(photoButton(f, 'Remove '+f.name, () => {added.splice(i,1); redraw();})));
  }
  function append(next) {
    const all = added.concat(next);
    if (all.length > 5 || all.reduce((s,f) => s+f.size,0) > 20*1024*1024 || all.some(f => !photoTypes.split(',').includes(f.type))) {
      $('feedback').textContent = 'Add up to 5 JPEG, PNG or WebP photos per save · 20 MiB total.'; return;
    }
    $('feedback').textContent = ''; added.push(...next); redraw();
  }
  files.onchange = () => { append([...files.files]); files.value = ''; };
  dropFiles(drop,append);
  const paste = e => {
    if (!e.clipboardData.files.length) return;
    e.preventDefault(); append([...e.clipboardData.files]);
  };
  const back = button('← Library', () => drawReferences(data,chosen));
  fields.replaceChildren(back);
  const gen = panelGeneration;
  async function save(action) {
    const body = {op:'references', action, name:name.value, kind:kind.value, remove:[...remove], id:p?.id, revision:p?.revision};
    fields.inert = true;
    try {
      if (action !== 'delete') body.uploads = await uploadAttachments(added, $('feedback'));
      if (gen !== panelGeneration || !panel.open) return;
      await manage(body, result => {
        const ids = new Set(p?.photos.map(i => i.id));
        for (const [key,items] of fileDrafts) fileDrafts.set(key,items.filter(i => !ids.has(i.photo)));
        showAttachments(); drawReferences(result,chosen.filter(i => !ids.has(i.photo)));
      });
    } catch (err) { if (gen === panelGeneration) $('feedback').textContent = err.message; }
    finally { fields.inert = false; }
  }
  form(p ? 'Save changes' : 'Create profile', () => save(p ? 'update' : 'create'),
    field('Profile name',name),field('Type',kind),grid,drop,files,
    element('small','1–12 photos · click to remove. Add up to 5 per save, 20 MiB total. Shared on this server; uploads expire after 24 h. In reference mode the selected photos and profile names go to the provider on Send.'));
  fields.querySelector('form').onpaste = paste;
  if (p) fields.append(button('Delete profile', () => {
    if (confirm(`Delete “${p.name}” and all its photos from the workspace library?`)) save('delete');
  },'danger'));
  redraw(); panel.scrollTop = 0; name.focus();
}
