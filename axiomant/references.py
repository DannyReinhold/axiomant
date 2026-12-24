"""Private workspace profiles and explicit, single-turn media inputs."""
from contextlib import contextmanager, closing
from dataclasses import dataclass
from io import BytesIO
import sqlite3
import uuid

from PIL import Image, ImageOps

from . import audio_tools, uploads
from .migrations import upgrade


@contextmanager
def library(cfg):
    folder = cfg.files_dir / '.references'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / 'library.sqlite3'
    if folder.is_symlink() or path.is_symlink():
        raise ValueError('Invalid library location')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('PRAGMA secure_delete=ON')
        db.execute('PRAGMA foreign_keys=ON')
        upgrade(db, path, 'references')
        db.row_factory = sqlite3.Row
        yield db


def picture(data):
    # Decode actual pixels, apply EXIF rotation, discard location and other metadata.
    try:
        with Image.open(BytesIO(data), formats=['JPEG', 'PNG', 'WEBP']) as src:
            if src.width * src.height > 24000000 or getattr(src, 'is_animated', False):
                raise ValueError
            image = ImageOps.exif_transpose(src).convert('RGBA' if src.has_transparency_data else 'RGB')
            image.info.clear()
            output, thumb = BytesIO(), BytesIO()
            if image.mode == 'RGBA':
                image.save(output, 'PNG')
            else:
                image.save(output, 'JPEG', quality=94)
            image.thumbnail((224, 224))
            image.convert('RGB').save(thumb, 'JPEG', quality=83)
            return output.getvalue(), thumb.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, OverflowError):
        raise ValueError('Choose a valid still JPEG, PNG or WebP up to 24 megapixels.') from None


def thumbnail(cfg, key):
    with library(cfg) as db:
        row = db.execute('SELECT thumb FROM photos WHERE id=?', (key,)).fetchone()
        return row[0] if row else None


def manage(cfg, body):
    action = body.get('action', 'list')
    if action not in ('list', 'create', 'update', 'delete'):
        raise ValueError('Unknown reference action')
    key = body.get('id', '')
    added = []
    if action in ('create', 'update'):
        name, kind = body.get('name'), body.get('kind')
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 48 or not name.isprintable()
                or kind not in ('Person', 'Object', 'Place')):
            raise ValueError('Choose a type and enter a name (1–48 characters).')
        names = body.get('uploads', [])
        if names != []:
            files, images = uploads.resolve(cfg.uploads_dir, names, True)
            if files:
                raise ValueError('Choose photos only.')
            added = [picture(path.read_bytes()) for path in images]
            if sum(len(i) for i, _ in added) > uploads.MAX_BYTES:
                raise ValueError('Processed photos exceed 20 MiB.')
    with library(cfg) as db:
        if action == 'create':
            key = uuid.uuid4().hex
            db.execute('INSERT INTO profiles VALUES (?,?,?,1)', (key, name.strip(), kind))
        elif action in ('update', 'delete'):
            revision = body.get('revision')
            if type(revision) is not int or not db.execute(
                    'UPDATE profiles SET revision=revision+1 WHERE id=? AND revision=?', (key, revision)).rowcount:
                raise ValueError('Profile changed. Reopen the library.')
            if action == 'delete':
                db.execute('DELETE FROM profiles WHERE id=?', (key,))
            else:
                db.execute('UPDATE profiles SET name=?,kind=? WHERE id=?', (name.strip(), kind, key))
                remove = body.get('remove', [])
                if not isinstance(remove, list) or len(remove) > 12 or not all(isinstance(i, str) for i in remove):
                    raise ValueError('Invalid photo selection')
                db.executemany('DELETE FROM photos WHERE profile=? AND id=?', [(key, i) for i in remove])
        if action in ('create', 'update'):
            db.executemany('INSERT INTO photos VALUES (?,?,?,?)',
                           [(uuid.uuid4().hex, key, image, thumb) for image, thumb in added])
            count = db.execute('SELECT count(*) FROM photos WHERE profile=?', (key,)).fetchone()[0]
            if not 1 <= count <= 12:
                raise ValueError('Keep 1–12 photos per profile.')
        profiles = [dict(row) for row in db.execute('SELECT * FROM profiles ORDER BY name COLLATE NOCASE')]
        for p in profiles:
            p['photos'] = [dict(r) for r in db.execute(
                'SELECT id,length(image) size FROM photos WHERE profile=? ORDER BY rowid', (p['id'],))]
    return {'profiles': profiles}


@dataclass
class Inputs:
    mode: str
    assets: list
    labels: list
    bindings: list

    def prompt(self, text):
        if self.bindings:
            return text + '\n\nReference images in order: ' + '; '.join(self.bindings)
        return text


def prepare(cfg, spec, request):
    if not spec or not isinstance(request, dict):
        raise ValueError('Choose a compatible media model.')
    mode, items = request.get('mode'), request.get('items')
    limit = spec.media_inputs.get(mode, 0) if isinstance(mode, str) else 0
    if (not limit or not isinstance(items, list) or not 1 <= len(items) <= min(limit, uploads.MAX_FILES)
            or (mode != 'references' and len(items) != limit)):
        raise ValueError('Unsupported input mode or number of files for this model.')
    result = Inputs(mode, [], [], [])
    total = 0
    video = mode in ('edit', 'extend')
    voice_reference = mode == 'voice_reference'
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError('Invalid media input')
        if 'upload' in item:
            files, images = uploads.resolve(cfg.uploads_dir, [item['upload']], True)
            path = (files + images)[0]
            data = path.read_bytes()
            label = path.name[36:]
            if video:
                if data[4:8] != b'ftyp' or data[8:12] not in (b'isom', b'iso2', b'mp41', b'mp42', b'avc1'):
                    raise ValueError('Choose an MP4 video.')
            elif voice_reference:
                if not (data.startswith(b'OggS') or data.startswith(b'ID3')
                        or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)
                        or (len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WAVE')):
                    raise ValueError('Choose an MP3, WAV or OGG voice reference.')
            else:
                data, _ = picture(data)
        elif not video and not voice_reference and isinstance(item.get('photo'), str):
            with library(cfg) as db:
                row = db.execute('''SELECT name,revision,image FROM photos JOIN profiles
                                 ON profiles.id=profile WHERE photos.id=?''', (item['photo'],)).fetchone()
            if not row or row['revision'] != item.get('revision'):
                raise ValueError('Profile changed. Remove the photo and select it again.')
            data, label = row['image'], row['name']
            if mode == 'references':
                result.bindings.append(f'#{index}: {label}')
        else:
            raise ValueError('Invalid media input')
        total += len(data)
        if total > uploads.MAX_BYTES:
            raise ValueError('Processed inputs exceed 20 MiB.')
        if voice_reference:
            mime = ('audio/ogg' if data.startswith(b'OggS') else
                    'audio/wav' if data[:4] == b'RIFF' else 'audio/mpeg')
        else:
            mime = 'video/mp4' if video else ('image/png' if data.startswith(b'\x89PNG') else 'image/jpeg')
        result.assets.append((mime, data))
        role = {'start': 'Start', 'frames': 'Start' if index == 1 else 'End',
                'edit': 'Edit', 'extend': 'Extend'}.get(mode, f'#{index}')
        result.labels.append(f'{role} · {label}')
    return result
