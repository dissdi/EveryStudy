from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

SCHEMA='''
CREATE TABLE IF NOT EXISTS recordings (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 path TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE,
 detected_at TEXT NOT NULL, recorded_at TEXT,
 duration_sec REAL DEFAULT 0, timestamp_source TEXT,
 subject_id TEXT, subject_name TEXT, state TEXT NOT NULL,
 note_path TEXT, transcript_path TEXT, annotation_path TEXT,
 selected_pdf TEXT, estimated_usd REAL DEFAULT 0,
 error TEXT DEFAULT '', updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_state ON recordings(state);
'''

def connect(path: Path):
    con=sqlite3.connect(path,timeout=15,check_same_thread=False)
    con.row_factory=sqlite3.Row
    con.executescript(SCHEMA)
    con.execute('BEGIN IMMEDIATE')
    columns = {row[1] for row in con.execute('PRAGMA table_info(recordings)')}
    for name in ('manifest_path', 'verification_path'):
        if name not in columns:
            con.execute(f'ALTER TABLE recordings ADD COLUMN {name} TEXT')
    con.commit()
    return con


def utcnow(): return datetime.now(timezone.utc).isoformat()


def fingerprint(path: Path) -> str:
    """Fast identity: path+size+mtime, avoids reprocessing unchanged recordings."""
    import hashlib
    stat=path.stat()
    value=f'{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}'
    return hashlib.sha256(value.encode()).hexdigest()


def insert_or_get(con,path:Path) -> int:
    fp=fingerprint(path)
    now=utcnow()
    with con:
        con.execute('INSERT OR IGNORE INTO recordings (path,fingerprint,detected_at,state,updated_at) VALUES (?,?,?,?,?)',(str(path),fp,now,'queued',now))
    return int(con.execute('SELECT id FROM recordings WHERE fingerprint=?',(fp,)).fetchone()['id'])


def update(con,id:int,**values):
    if not values:return
    allowed={'recorded_at','duration_sec','timestamp_source','subject_id','subject_name','state','note_path','transcript_path','annotation_path','selected_pdf','estimated_usd','error','manifest_path','verification_path'}
    if not set(values).issubset(allowed): raise ValueError('Unsafe DB fields')
    values['updated_at']=utcnow()
    sql='UPDATE recordings SET '+','.join(f'{k}=?' for k in values)+' WHERE id=?'
    with con: con.execute(sql,(*values.values(),id))


def list_recent(con, limit=100):
    return [dict(row) for row in con.execute(
        'SELECT * FROM recordings ORDER BY julianday(recorded_at) DESC, id DESC LIMIT ?', (limit,)
    )]


def monthly_total(con):
    current=datetime.now().strftime('%Y-%m')
    return float(con.execute("SELECT coalesce(sum(estimated_usd),0) FROM recordings WHERE substr(updated_at,1,7)=?",(current,)).fetchone()[0])
