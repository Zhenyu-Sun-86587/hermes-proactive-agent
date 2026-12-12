"""Upgrade the V2 ledger under one writer lock, including the external inbox."""
import json
from time import time

VERSION = 3

SCHEMA = """
CREATE TABLE tracks(
 id TEXT PRIMARY KEY,display_name TEXT NOT NULL,kind TEXT NOT NULL DEFAULT 'business',
 builtin INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,paused INTEGER NOT NULL DEFAULT 0,
 worker_profile TEXT UNIQUE,worker_state TEXT NOT NULL DEFAULT 'ready',
 purpose TEXT NOT NULL DEFAULT '',guidance TEXT NOT NULL DEFAULT '',motives_json TEXT NOT NULL DEFAULT '[]',
 policy_json TEXT NOT NULL DEFAULT '{}',generation INTEGER NOT NULL DEFAULT 0,
 model TEXT,provider TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL,deleted_at REAL);
CREATE TABLE track_runtime(track_id TEXT REFERENCES tracks(id),key TEXT,value TEXT NOT NULL,
 PRIMARY KEY(track_id,key));
CREATE TABLE wake_requests(track_id TEXT PRIMARY KEY REFERENCES tracks(id),requested_at REAL,expires_at REAL);
CREATE TABLE sync_inbox(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,track_id TEXT NOT NULL REFERENCES tracks(id),
 source TEXT,event_id TEXT,status TEXT,created_at REAL,payload_json TEXT,UNIQUE(track_id,source,event_id));
CREATE INDEX inbox_pending ON sync_inbox(track_id,status,seq);
CREATE TABLE sync_keys(track_id TEXT,source TEXT,event_id TEXT,digest TEXT,inbox_id TEXT,
 PRIMARY KEY(track_id,source,event_id));
CREATE TABLE changes(seq INTEGER PRIMARY KEY AUTOINCREMENT,track_id TEXT NOT NULL REFERENCES tracks(id),
 entity_type TEXT,entity_id TEXT,operation TEXT,payload_json TEXT,created_at REAL);
CREATE INDEX change_cursor ON changes(track_id,seq);
CREATE TABLE export_cursors(consumer TEXT,scope TEXT,cursor_seq INTEGER DEFAULT 0,offered_seq INTEGER DEFAULT 0,
 updated_at REAL,PRIMARY KEY(consumer,scope));
CREATE TABLE findings(id INTEGER PRIMARY KEY AUTOINCREMENT,track_id TEXT NOT NULL REFERENCES tracks(id),
 item_id INTEGER NOT NULL REFERENCES items(id),run_id TEXT REFERENCES runs(id),kind TEXT NOT NULL,
 text TEXT NOT NULL,origin TEXT,citations_json TEXT NOT NULL DEFAULT '[]',created_at REAL NOT NULL);
CREATE INDEX finding_cursor ON findings(track_id,id);
CREATE TABLE motives_new(track_id TEXT NOT NULL DEFAULT 'general' REFERENCES tracks(id),
 name TEXT NOT NULL,tonic REAL NOT NULL DEFAULT 0,phasic REAL NOT NULL DEFAULT 0,
 backoff REAL NOT NULL DEFAULT 1,waiting INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(track_id,name));
CREATE TABLE ideas_new(id INTEGER PRIMARY KEY AUTOINCREMENT,track_id TEXT NOT NULL DEFAULT 'general' REFERENCES tracks(id),
 text TEXT NOT NULL,tags TEXT NOT NULL,created_at REAL NOT NULL,last_recalled REAL,updated_at REAL NOT NULL,
 origin TEXT,UNIQUE(track_id,text));
CREATE TABLE feeds_new(
 track_id TEXT NOT NULL DEFAULT 'general' REFERENCES tracks(id),
 name TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
 high INTEGER NOT NULL DEFAULT 0, broad INTEGER NOT NULL DEFAULT 1,
 exclude_keywords TEXT NOT NULL DEFAULT '[]',
 enabled INTEGER NOT NULL DEFAULT 1, baseline INTEGER NOT NULL DEFAULT 0,
 last_poll REAL, observed REAL, pending INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(track_id, name));
CREATE TABLE feed_entries_new(
 track_id TEXT NOT NULL DEFAULT 'general' REFERENCES tracks(id),
 source TEXT NOT NULL, entry_id TEXT NOT NULL, title TEXT NOT NULL,
 link TEXT NOT NULL, summary TEXT NOT NULL, seen_at REAL NOT NULL,
 PRIMARY KEY(track_id, source, entry_id),
 FOREIGN KEY(track_id, source) REFERENCES feeds_new(track_id, name) ON DELETE CASCADE);
"""


def statements(db, schema):
    # The baseline DDL contains no compound statements. executescript implicitly commits.
    for statement in schema.split(';'):
        if statement.strip():
            db.execute(statement)


def migrate(store, baseline):
    db = store.db
    if db.execute('PRAGMA user_version').fetchone()[0] == VERSION:
        return
    from .engine import MOTIVES, _SCHEMA
    with store.transaction():
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == VERSION:
            return
        if version > VERSION:
            raise ValueError('Newer proactive ledger; refusing downgrade')
        statements(db, baseline)
        statements(db, _SCHEMA)
        statements(db, SCHEMA)
        now = time()
        policy_row = db.execute("SELECT value FROM state WHERE key='policy'").fetchone()
        policy_json = policy_row[0] if policy_row else '{}'
        db.execute(
            "INSERT INTO tracks(id,display_name,builtin,worker_profile,motives_json,policy_json,created_at,updated_at) "
            "VALUES('general','日常探索',1,'proactive',?,?,?,?)",
            (json.dumps(list(MOTIVES)), policy_json, now, now),
        )
        db.execute(
            "INSERT INTO tracks(id,display_name,builtin,kind,created_at,updated_at) "
            "VALUES('housekeeping','内务维护',1,'maintenance',?,?)",
            (now, now),
        )
        # Preserve V2 general runtime keys inside track_runtime.
        for key in sorted(store._local_keys):
            row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            if row is not None:
                db.execute(
                    "INSERT OR IGNORE INTO track_runtime(track_id,key,value) VALUES('general',?,?)",
                    (key, row[0]),
                )
        if 'stagnant_runs' not in {r[1] for r in db.execute('PRAGMA table_info(items)')}:
            db.execute('ALTER TABLE items ADD COLUMN stagnant_runs INTEGER NOT NULL DEFAULT 0')
        for table in ('items', 'events', 'runs', 'deliveries', 'pressure_history', 'outbox'):
            cols = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
            if 'track_id' not in cols:
                db.execute(f"ALTER TABLE {table} ADD COLUMN track_id TEXT NOT NULL DEFAULT 'general'")
        # Ensure legacy feeds has metadata columns before copying into feeds_new.
        feed_cols = {r[1] for r in db.execute('PRAGMA table_info(feeds)')}
        for col, spec in (
            ('url', "TEXT NOT NULL DEFAULT ''"),
            ('high', 'INTEGER NOT NULL DEFAULT 0'),
            ('broad', 'INTEGER NOT NULL DEFAULT 1'),
            ('exclude_keywords', "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col not in feed_cols:
                db.execute(f'ALTER TABLE feeds ADD COLUMN {col} {spec}')
        statements(db, """
            ALTER TABLE items ADD COLUMN origin TEXT;
            ALTER TABLE runs ADD COLUMN track_epoch INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE runs ADD COLUMN worker_profile TEXT NOT NULL DEFAULT 'proactive';
            ALTER TABLE runs ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'live';
            ALTER TABLE runs ADD COLUMN reasons_json TEXT NOT NULL DEFAULT '[]';
            ALTER TABLE deliveries ADD COLUMN run_id TEXT;
            CREATE INDEX track_attention ON items(track_id,goal,attention);
            CREATE INDEX track_events ON events(track_id,at,id);
            CREATE INDEX track_pressure ON pressure_history(track_id,at,id);
            CREATE INDEX track_cycle ON runs(track_id,cycle);
            CREATE INDEX track_started ON runs(track_id,started);
            INSERT INTO motives_new(name,tonic,phasic,backoff,waiting)
                SELECT name,tonic,phasic,backoff,waiting FROM motives;
            DROP TABLE motives;
            ALTER TABLE motives_new RENAME TO motives;
            INSERT INTO feeds_new(track_id,name,url,high,broad,exclude_keywords,enabled,baseline,last_poll,observed,pending)
                SELECT 'general',name,url,high,broad,exclude_keywords,enabled,baseline,last_poll,observed,pending FROM feeds;
            INSERT INTO feed_entries_new(track_id,source,entry_id,title,link,summary,seen_at)
                SELECT 'general',source,entry_id,title,link,summary,seen_at FROM feed_entries;
            DROP TABLE feed_entries;
            DROP TABLE feeds;
            ALTER TABLE feeds_new RENAME TO feeds;
            ALTER TABLE feed_entries_new RENAME TO feed_entries;
        """)
        high = db.execute("SELECT seq FROM sqlite_sequence WHERE name='ideas'").fetchone()
        statements(db, """
            INSERT INTO ideas_new(id,text,tags,created_at,last_recalled,updated_at)
                SELECT id,text,tags,created_at,last_recalled,created_at FROM ideas;
            DROP TABLE ideas;
            ALTER TABLE ideas_new RENAME TO ideas;
            CREATE INDEX track_ideas ON ideas(track_id,created_at,id);
        """)
        if high:
            db.execute("DELETE FROM sqlite_sequence WHERE name='ideas'")
            db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('ideas',?)", (high[0],))
        path = store.data_dir / 'sync_inbox.json'
        if path.is_file():
            raw = path.read_text(encoding='utf-8').strip()
            if raw:
                for row in json.loads(raw):
                    db.execute(
                        "INSERT OR IGNORE INTO sync_inbox(id,track_id,source,status,created_at,payload_json) "
                        "VALUES(?,'general',?,?,?,?)",
                        (
                            row['id'],
                            row.get('source', 'default'),
                            row.get('status', 'pending'),
                            row.get('created_at', now),
                            json.dumps(row, ensure_ascii=False),
                        ),
                    )
        for item in db.execute('SELECT id,updated_at FROM items ORDER BY id').fetchall():
            store.item_change(item['id'], item['updated_at'])
        for idea in store.ideas():
            store.change('idea', idea['id'], 'upsert', idea, idea['created_at'])
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Migration failed foreign key validation')
        db.execute(f'PRAGMA user_version={VERSION}')
