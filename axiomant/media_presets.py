"""Shared named media settings. Presets never include credentials or prompts."""
import json
import sqlite3
import uuid

from starlette.exceptions import HTTPException

from .media_options import controls, with_options


STARTERS = (
    ('German narrator', 'qwen/qwen-audio-3.1-tts-flash', dict(
        voice='qwen-audio-3.1-tts-flash-lerche_de', speed=0.9,
        instructions='Speak in clear, warm, conversational German.')),
    ('Audiobook', 'gpt-4o-mini-tts', dict(
        voice='marin', speed=0.9,
        instructions='Read calmly and expressively, with natural pauses between sentences.')),
    ('Desktop wallpaper', 'google/gemini-nano-banana-3', dict(aspect_ratio='16:9', resolution='4K')),
    ('Smartphone wallpaper', 'google/gemini-nano-banana-3', dict(aspect_ratio='9:16', resolution='4K')),
    ('Short video', 'bytedance/seedance-2.6-flash', dict(duration=5, resolution='720p', aspect_ratio='16:9')),
    ('Cinematic video', 'bytedance/seedance-2.6-flash', dict(duration=15, resolution='1080p', aspect_ratio='16:9')),
)


def _validate(models, model, options):
    spec = models.get(model) if isinstance(model, str) else None
    if not spec or not controls(spec):
        raise ValueError('Choose a media model with adjustable settings')
    with_options(spec, options)


def _library(db, models):
    items = []
    for row in db.read('SELECT id,name,model,options,revision FROM media_presets ORDER BY name_key'):
        item = dict(row)
        item['options'] = json.loads(row['options'])
        try:
            _validate(models, item['model'], item['options'])
        except ValueError:
            item['unavailable'] = True  # still allow removal after a catalog change
        items.append(item)
    for name, model, options in STARTERS:
        try:
            _validate(models, model, options)
        except ValueError:
            continue
        items.append(dict(name=name, model=model, options=options, starter=True))
    return dict(presets=items)


def manage(db, catalog, body):
    models = {m.id: m for m in catalog if m.enabled}
    action = body.get('action', 'list')
    if action == 'list':
        return _library(db, models)
    if action not in ('create', 'update', 'delete'):
        raise ValueError('Unknown preset operation')
    if action != 'create':
        key, revision = body.get('id'), body.get('revision')
        if not isinstance(key, str) or type(revision) is not int or not 0 < revision < 2**63:
            raise ValueError('Invalid preset reference')
    if action != 'delete':
        name = body.get('name')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 64 or not name.strip().isprintable():
            raise ValueError('Enter a preset name of 1 to 64 characters')
        model, options = body.get('model'), body.get('options')
        _validate(models, model, options)
        values = (name.strip(), name.strip().casefold(), model, json.dumps(options))
    try:
        with db.transaction() as tx:
            if action == 'create':
                tx.execute('INSERT INTO media_presets(name,name_key,model,options,id) VALUES(?,?,?,?,?)',
                           (*values, uuid.uuid4().hex))
            else:
                if action == 'delete':
                    cursor = tx.execute('DELETE FROM media_presets WHERE id=? AND revision=?', (key, revision))
                else:
                    cursor = tx.execute('UPDATE media_presets SET name=?,name_key=?,model=?,options=?, '
                                        'revision=revision+1 WHERE id=? AND revision=?', (*values, key, revision))
                if not cursor.rowcount:
                    raise HTTPException(409, 'Preset changed on another device. Reopen the library.')
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, 'You already have a preset with that name.') from exc
    return _library(db, models)
