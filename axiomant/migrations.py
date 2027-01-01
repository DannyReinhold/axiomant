"""Versioned SQLite upgrades. Each caller serializes setup for its own file."""
from contextlib import closing
from pathlib import Path
import sqlite3
import uuid

from . import __version__


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=15)


def check(db):
    if [r[0] for r in db.execute('PRAGMA integrity_check')] != ['ok'] or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Database integrity check failed')


def snapshot(source, dest):
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest.touch(mode=0o600, exist_ok=False)
    try:
        with closing(readonly(source)) as src, closing(sqlite3.connect(dest)) as dst:
            src.backup(dst, pages=256)
            dst.execute('PRAGMA journal_mode=DELETE')
            check(dst)
    except Exception:
        dest.unlink(missing_ok=True)
        raise


def initial(db):
    from .database import SCHEMA
    # executescript implicitly commits. Run the original simple DDL separately.
    for statement in SCHEMA.split(';'):
        if statement.strip():
            db.execute(statement)


def projects(db):
    for table in ('chats', 'memory'):
        if 'project' not in {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN project TEXT NOT NULL DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS idx_chat_project ON chats(project,updated_at)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_memory_project ON memory(project,key,active)')


def project_ignores(db):
    """Remember ignored project suggestions so they never come back."""
    if 'project_ignored' not in {r[1] for r in db.execute('PRAGMA table_info(chats)')}:
        db.execute("ALTER TABLE chats ADD COLUMN project_ignored TEXT NOT NULL DEFAULT ''")


def chat_titles(db):
    """Track turns and the title source so generated titles never overwrite manual ones."""
    columns = {r[1] for r in db.execute('PRAGMA table_info(chats)')}
    if 'turns' not in columns:
        db.execute('ALTER TABLE chats ADD COLUMN turns INTEGER NOT NULL DEFAULT 0')
    if 'title_auto' not in columns:
        db.execute("ALTER TABLE chats ADD COLUMN title_auto TEXT NOT NULL DEFAULT ''")
    # Existing named chats came from a rename or an old prompt excerpt. Keep
    # their turns too, including chats whose fallback title is "untitled".
    db.execute("UPDATE chats SET turns=(SELECT count(*) FROM json_each(messages)"
               " WHERE json_extract(value,'$.role')='user'),"
               "title_auto=CASE WHEN TRIM(title)='' OR LOWER(TRIM(title))='untitled'"
               " THEN '' ELSE title_auto END")



def tickets(db):
    db.execute('''
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft',
  priority INTEGER NOT NULL DEFAULT 0,
  model_hint TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT 'model',
  assignee TEXT,
  blocked_reason TEXT,
  CHECK(status IN ('draft','ready','running','review','done','needs-human','blocked'))
)
''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_tickets_project_status ON tickets(project,status,updated_at)')


def embedded_apps(db):
    """Generic storage for built-in, project-scoped applications."""
    db.execute("""CREATE TABLE IF NOT EXISTS app_entities (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, app_id TEXT NOT NULL,
  entity_type TEXT NOT NULL, data TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)""")
    db.execute("""CREATE TABLE IF NOT EXISTS app_relations (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, app_id TEXT NOT NULL,
  relation_type TEXT NOT NULL, source_id TEXT NOT NULL, target_id TEXT NOT NULL,
  relation_data TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_entities_scope ON app_entities(project,app_id,entity_type,updated_at)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_relations_scope ON app_relations(project,app_id,relation_type,source_id,target_id)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_relations_target ON app_relations(project,app_id,target_id)')
    # One outgoing world/location/sequence relation per source entity.  The
    # partial indexes leave many-to-many scene_character and character links
    # unrestricted while enforcing cardinality at the database level too.
    for relation_type in ('character_in_world', 'location_in_world', 'scene_in_world',
                          'scene_at_location', 'scene_follows'):
        db.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_app_relation_unique_{relation_type}
                       ON app_relations(project,app_id,relation_type,source_id)
                       WHERE relation_type='{relation_type}'""")


def novel_workshop(db):
    """Add multi-novel workspaces without discarding legacy story entities."""
    db.execute("""CREATE TABLE IF NOT EXISTS novels (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL,
  data TEXT NOT NULL DEFAULT '{}', revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT NOT NULL DEFAULT ''
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_novels_project ON novels(project,deleted_at,updated_at)')
    db.execute("""CREATE TABLE IF NOT EXISTS chapters (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, novel_id TEXT NOT NULL,
  title TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT NOT NULL DEFAULT ''
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_chapters_novel ON chapters(project,novel_id,deleted_at,updated_at)')
    entity_columns = {r[1] for r in db.execute('PRAGMA table_info(app_entities)')}
    if 'novel_id' not in entity_columns:
        db.execute("ALTER TABLE app_entities ADD COLUMN novel_id TEXT NOT NULL DEFAULT ''")
    if 'chapter_id' not in entity_columns:
        db.execute("ALTER TABLE app_entities ADD COLUMN chapter_id TEXT NOT NULL DEFAULT ''")
    if 'deleted_at' not in entity_columns:
        db.execute("ALTER TABLE app_entities ADD COLUMN deleted_at TEXT NOT NULL DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_entities_novel ON app_entities(project,novel_id,deleted_at,entity_type)')
    db.execute("""CREATE TABLE IF NOT EXISTS app_versions (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, novel_id TEXT NOT NULL,
  owner_type TEXT NOT NULL, owner_id TEXT NOT NULL, entity_type TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL, data TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}',
  note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_versions_owner ON app_versions(project,novel_id,owner_type,owner_id,revision)')
    db.execute("""CREATE TABLE IF NOT EXISTS app_ai_drafts (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, novel_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT ''
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_ai_drafts_scope ON app_ai_drafts(project,novel_id,status,created_at)')
    db.execute("""CREATE TABLE IF NOT EXISTS app_trash (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, novel_id TEXT NOT NULL DEFAULT '',
  owner_type TEXT NOT NULL, owner_id TEXT NOT NULL, deleted_at TEXT NOT NULL,
  restored_at TEXT NOT NULL DEFAULT ''
)""")
    db.execute('CREATE INDEX IF NOT EXISTS idx_app_trash_scope ON app_trash(project,novel_id,deleted_at,restored_at)')
    # A deterministic id and INSERT OR IGNORE keep this step idempotent.
    now = db.execute('SELECT CURRENT_TIMESTAMP').fetchone()[0]
    for row in db.execute('SELECT name AS project FROM projects').fetchall():
        project = row[0]
        existing = db.execute("SELECT id FROM novels WHERE project=? AND deleted_at='' LIMIT 1", (project,)).fetchone()
        legacy_entities = db.execute("SELECT id FROM app_entities WHERE project=? AND app_id='story-engineering' AND novel_id='' LIMIT 1", (project,)).fetchone()
        if existing:
            novel_id = existing[0]
        elif legacy_entities:
            novel_id = 'legacy-' + project
            db.execute('''INSERT OR IGNORE INTO novels
              (id,project,title,data,revision,created_at,updated_at,deleted_at)
              VALUES (?,?,?,?,1,?,?,?)''',
              (novel_id, project, 'Standardroman', '{}', now, now, ''))
        else:
            continue
        db.execute("UPDATE app_entities SET novel_id=? WHERE project=? AND app_id='story-engineering' AND novel_id=''",
                   (novel_id, project))
        chapter_id = 'legacy-chapter-' + project
        db.execute('''INSERT OR IGNORE INTO chapters
          (id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
          VALUES (?,?,?,?, '{}',1,?,?,?)''',
          (chapter_id, project, novel_id, 'Bestandsszenen', now, now, ''))
        db.execute("UPDATE app_entities SET chapter_id=? WHERE project=? AND app_id='story-engineering' AND entity_type='scene' AND chapter_id=''",
                   (chapter_id, project))


def profiles(db):
    db.execute('CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY, name TEXT, kind TEXT, revision INTEGER)')
    db.execute('''CREATE TABLE IF NOT EXISTS photos (id TEXT PRIMARY KEY,
               profile TEXT REFERENCES profiles(id) ON DELETE CASCADE, image BLOB, thumb BLOB)''')


STEPS = {'workspace': (initial, projects, chat_titles, project_ignores, tickets, embedded_apps, novel_workshop), 'references': (profiles,)}


def paths(cfg):
    return {'workspace': cfg.chat_dir / 'axiomant.sqlite3',
            'references': cfg.files_dir / '.references' / 'library.sqlite3'}


def version(db, kind):
    current = db.execute('PRAGMA user_version').fetchone()[0]
    if current < 0 or current > len(STEPS[kind]):
        raise ValueError('Unsupported database version; refusing downgrade')
    if current:
        history = list(db.execute('SELECT version,kind FROM ax_migrations ORDER BY version'))
        if [(v, k) for v, k in history] != [(i, kind) for i in range(1, current + 1)]:
            raise ValueError('Database migration history mismatch')
    return current


def upgrade(db, path: Path, kind):
    current = version(db, kind)
    if current == len(STEPS[kind]):
        return
    db.execute('BEGIN IMMEDIATE')
    try:
        current = version(db, kind)
        if current < len(STEPS[kind]) and db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            snapshot(path, path.parent / '.pre-migration' / f'{kind}-{current}-{uuid.uuid4().hex}.sqlite3')
        db.execute('''CREATE TABLE IF NOT EXISTS ax_migrations(version INTEGER PRIMARY KEY, kind TEXT,
                   step TEXT, software TEXT, applied TEXT DEFAULT CURRENT_TIMESTAMP)''')
        for number, step in enumerate(STEPS[kind][current:], current + 1):
            step(db)
            db.execute('INSERT INTO ax_migrations(version,kind,step,software) VALUES (?,?,?,?)',
                       (number, kind, step.__name__, __version__))
            db.execute(f'PRAGMA user_version={number}')
        check(db)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def status(cfg, verify=False):
    result = {}
    for kind, path in paths(cfg).items():
        item = result[kind] = dict(current=0, target=len(STEPS[kind]), exists=path.exists(), history=[])
        if path.exists():
            with closing(readonly(path)) as db:
                db.row_factory = sqlite3.Row
                item['current'] = version(db, kind)
                if verify:
                    check(db)
                if item['current']:
                    item['history'] = [dict(row) for row in db.execute('SELECT * FROM ax_migrations ORDER BY version')]
        item['pending'] = [f.__name__ for f in STEPS[kind][item['current']:]]
    return result
