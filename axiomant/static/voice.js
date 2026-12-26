'use strict';
// Half-duplex conversation: listen, detect a pause, transcribe, answer, speak, listen again.
// Audio is only sent after speech was detected and is never stored by Axiomant.
const voiceBox = $('voiceBox');
let talk = null;
const SILENCE = 1300, IDLE = 45000, MAX_TALK = 120000;
const voiceNames = {marin:'Marin · warm', cedar:'Cedar · calm', coral:'Coral · bright', verse:'Verse · expressive'};
$('voicePick').append(...Object.entries(voiceNames).map(([k,v]) => new Option(v,k)));
$('voicePick').value = voiceNames[modelIds('voice')[0]] ? modelIds('voice')[0] : 'marin';
$('voicePick').onchange = e => saveIds('voice', [e.target.value]);
$('mic').append(icon('mic'));

const phases = {
  listening:['Listening…','Send now'], transcribing:['Understanding…',''], thinking:['Thinking…','Stop'],
  speaking:['Speaking…','Interrupt'], paused:['Paused','Continue'], starting:['Starting microphone…',''],
  approving:['Waiting for your approval…','']
};
function phase(session, name, note = '') {
  if (talk !== session) return;
  session.phase = name;
  voiceBox.dataset.phase = name;
  $('voiceState').textContent = phases[name][0];
  $('voiceAction').textContent = phases[name][1] || '…';
  $('voiceAction').disabled = !phases[name][1];
  $('voiceNote').textContent = note;
}
function micProblem(err) {
  return {NotAllowedError:'Microphone access is blocked. Allow it in the browser’s site settings, then tap Continue.',
    NotFoundError:'No microphone found. Connect one, then tap Continue.',
    NotReadableError:'The microphone is in use by another app. Close it, then tap Continue.'}[err.name] || err.message;
}
async function audioCall(session, action, body, type) {
  const response = await reach('/voice/' + action, {
    method:'POST', headers:{Authorization:'Bearer ' + token, 'Content-Type':type}, body, redirect:'error', cache:'no-store',
    signal:AbortSignal.any([session.abort.signal, AbortSignal.timeout(75000)])
  });
  return action === 'speech' ? response.arrayBuffer() : (await response.json()).text;
}
async function openMic(session) {
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder)
    throw new Error('Voice chat needs HTTPS (or localhost) and a current browser.');
  const stream = await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, autoGainControl:true}});
  if (talk !== session) { stream.getTracks().forEach(t => t.stop()); return; }
  session.stream = stream;
  session.meter = session.audio.createAnalyser();
  session.meter.fftSize = 1024;
  session.audio.createMediaStreamSource(stream).connect(session.meter);
}
// Resolves with a recording, or null when nothing was said.
function record(session) {
  return new Promise((resolve, reject) => {
    const type = ['audio/webm;codecs=opus','audio/mp4','audio/webm'].find(t => MediaRecorder.isTypeSupported(t));
    const recorder = new MediaRecorder(session.stream, {mimeType:type, audioBitsPerSecond:32000});
    const parts = [], samples = new Float32Array(session.meter.fftSize), begun = performance.now();
    let floor = 0.01, loud = 0, spoke = false, last = begun;
    const finish = () => { clearInterval(tick); if (recorder.state !== 'inactive') recorder.stop(); };
    const tick = setInterval(() => {
      session.meter.getFloatTimeDomainData(samples);
      const level = Math.sqrt(samples.reduce((s,v) => s + v*v, 0) / samples.length), now = performance.now();
      voiceBox.style.setProperty('--level', Math.min(1, level * 8).toFixed(2));
      if (level > Math.max(0.015, floor * 2.5)) {
        if (++loud >= 3) { spoke = true; last = now; }
      } else { loud = 0; if (!spoke) floor = floor * 0.95 + level * 0.05; }
      if (spoke ? now - last > SILENCE || now - begun > MAX_TALK : now - begun > IDLE) finish();
    }, 50);
    session.finish = finish;
    recorder.ondataavailable = e => { if (e.data.size) parts.push(e.data); };
    recorder.onerror = () => { clearInterval(tick); reject(new Error('Recording failed. Tap Continue to try again.')); };
    recorder.onstop = () => { session.finish = null; resolve(spoke && talk === session ? new Blob(parts, {type}) : null); };
    recorder.start(250);
  });
}
// A voice turn may request tools like any normal chat. Show its approval in
// the overlay and answer it without leaving the conversation.
async function decide(session, approval, allow) {
  $('voiceReview').hidden = true;
  phase(session, 'thinking', '“' + session.question + '”');
  try { await api('', {id:approval.id, allow}); } catch { /* the poll reports the outcome */ }
}
function showApproval(session, approval) {
  phase(session, 'approving');
  $('voiceCommand').textContent = String(approval.label || '').replace(/[\u0000-\u0009\u000b-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g,
    c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
  $('voiceAllow').onclick = () => decide(session, approval, true);
  $('voiceDeny').onclick = () => decide(session, approval, false);
  $('voiceReview').hidden = false;
}
async function answer(session, text) {
  const result = await api('', {id, prompt:text, project, model:picker.value, spoken:true});
  rememberModel(picker.value);
  session.turn = {op:'stop', id:result.id, turn:result.voiceTurn};
  if (id === result.id) refresh(); else select(result.id);
  let known = '', asked = '';
  while (talk === session) {
    await new Promise(r => setTimeout(r, 500));
    const data = await api('?' + new URLSearchParams({id:result.id, version:known}));
    known = data.version;
    if (data.approval) {
      // One decision per request; re-polls must not stack dialogs.
      if (asked !== data.approval.id) { asked = data.approval.id; session.question = text; showApproval(session, data.approval); }
    } else if (!asked) continue;
    else { asked = ''; $('voiceReview').hidden = true; phase(session, 'thinking', '“' + text + '”'); }
    if (data.turn === result.voiceTurn) continue;
    session.turn = null;
    const item = (data.items || []).findLast(i => i.voiceTurn === result.voiceTurn);
    if (item) return item.text;
    if (session.stopped) { session.stopped = false; return ''; }
    throw new Error(data.error || 'No answer received. Tap Continue to try again.');
  }
  return '';
}
function speechParts(text) {
  const plain = text.replace(/```[\s\S]*?(```|$)/g, ' ').replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/https?:\/\/\S+/g, ' ').replace(/^\s*(#+|[-*]|>)\s+/gm, '').replace(/[*_`|]/g, '').replace(/\s+/g, ' ').trim();
  // A short first part starts speaking sooner.
  const parts = [];
  for (const sentence of plain.match(/.{1,600}?(?:[.!?…]+(?=\s|$)|$)|.{1,600}/g) || []) {
    const limit = parts.length > 1 ? 500 : 160;
    if (parts.length && (parts.at(-1) + sentence).length <= limit) parts[parts.length - 1] += sentence;
    else if (sentence.trim()) parts.push(sentence);
  }
  return parts.slice(0, 12);
}
async function say(session, text) {
  const parts = speechParts(text), pick = $('voicePick').value;
  const load = i => i < parts.length ? audioCall(session, 'speech', JSON.stringify({text:parts[i].trim(), voice:pick}), 'application/json') : null;
  session.quiet = false;
  let next = load(0);
  for (let i = 0; i < parts.length && talk === session && !session.quiet; i++) {
    const sound = await session.audio.decodeAudioData(await next);
    next = load(i + 1);
    next?.catch(() => {});  // Reported when awaited; ignored after an interruption.
    if (talk !== session || session.quiet) return;
    phase(session, 'speaking', text);
    await new Promise(done => {
      const source = session.audio.createBufferSource();
      source.buffer = sound; source.connect(session.audio.destination);
      source.onended = done; session.source = source; source.start();
    });
    session.source = null;
  }
}
async function converse(session) {
  try {
    if (!session.stream) { phase(session, 'starting'); await openMic(session); }
    await session.audio.resume();
    while (talk === session) {
      phase(session, 'listening', 'Speak normally. A short pause sends your message.');
      const clip = await record(session);
      if (talk !== session) return;
      if (!clip) return phase(session, 'paused', 'I did not hear anything. Nothing was sent.');
      phase(session, 'transcribing');
      const text = await audioCall(session, 'transcribe', clip, clip.type);
      if (talk !== session) return;
      phase(session, 'thinking', '“' + text + '”');
      const reply = await answer(session, text);
      if (reply && talk === session) await say(session, reply);
    }
  } catch (err) {
    phase(session, 'paused', micProblem(err));
  }
}
$('voiceAction').onclick = () => {
  const session = talk;
  if (!session) return;
  if (session.phase === 'listening') session.finish?.();
  else if (session.phase === 'speaking') { session.quiet = true; session.source?.stop(); }
  else if (session.phase === 'thinking' && session.turn) { session.stopped = true; api('', session.turn).catch(() => {}); }
  else if (session.phase === 'paused') converse(session);
};
$('mic').onclick = () => {
  if (posting || picker.disabled || talk) return;
  if (activeTurn) return showError('Wait for the current reply or stop it, then start the voice chat.');
  const spec = catalog?.find(m => m.id === picker.value);
  if (spec && spec.output !== 'text') return showError('Voice chat needs a text model. Choose one at the top, for example the default model.');
  talk = {abort:new AbortController(), audio:new AudioContext()};  // Created by a tap, so playback is allowed.
  voiceBox.showModal();
  converse(talk);
};
$('voiceClose').onclick = () => voiceBox.close();
voiceBox.onclose = () => {
  const session = talk;
  talk = null;
  if (!session) return;
  session.finish?.();
  session.source?.stop();
  session.abort.abort();
  session.stream?.getTracks().forEach(t => t.stop());
  session.audio.close();
  refresh();
};
