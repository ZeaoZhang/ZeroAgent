"""One channel account's durable state. Serialized by SessionRuntime's lock."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
import uuid


@dataclass(frozen=True)
class Waiting:
    wait_id: str
    actor: str
    task_id: str
    digest: str


_ATTACHMENT = re.compile(
    r"\[(?:file|image):[^\]\r\n]+\]|\[(?:附件|用户发送文件):[^\]\r\n]+\]",
    re.IGNORECASE,
)


def _completed_history(messages: list, archived_workspace: Path | None = None) -> list:
    """Read compacted exchanges, discarding legacy unfinished tool transcripts."""
    history = []
    archived_path = None
    if archived_workspace is not None:
        prefix = re.escape(str(archived_workspace)) + r"[/\\]"
        archived_path = re.compile(
            rf"(?P<quote>[`'\"]){prefix}[^\r\n]+?(?P=quote)"
            rf"|{prefix}[^\s`'\"<>\[\]()]+(?<![,.;:!?])"
        )
    for index in range(0, len(messages) - 1, 2):
        question, answer = messages[index], messages[index + 1]
        prompt = question.get('content')
        # TextToolSession sends one synthetic prompt ending in an assistant
        # header. Its raw assistant response has no native tool_calls field.
        synthetic = (isinstance(prompt, str) and prompt.startswith('=== USER ===\n')
                     and prompt.rstrip().endswith('\n=== ASSISTANT ==='))
        if (question.get('role') != 'user' or answer.get('role') != 'assistant'
                or answer.get('tool_calls') or synthetic):
            # Older stores could contain an unfinished tool transcript after the
            # compacted conversation. That transcript belongs to the checkpoint.
            break
        for message in (question, answer):
            content = message.get('content')
            if isinstance(content, list):
                content = '\n'.join(
                    part['text'] for part in content
                    if part.get('type') == 'text' and isinstance(part.get('text'), str)
                )
            content = content or ''
            if archived_path is not None:
                content = _ATTACHMENT.sub('[archived attachment]', content)
                content = archived_path.sub(
                    lambda match: (match['quote'] or '') + '[archived attachment]' + (match['quote'] or ''),
                    content,
                )
            history.append({
                'role': message['role'],
                'content': content,
            })
    return history


class ChannelStore:
    """Keep snapshots separate from process logs and the desktop session database."""

    def __init__(self, directory: Path):
        self.root = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = db = sqlite3.connect(directory / 'sessions.sqlite3', check_same_thread=False)
        # Each account is served by a single provider process. Do not let a second
        # router take over live work by treating it as an interrupted startup.
        try:
            db.execute('PRAGMA locking_mode=EXCLUSIVE')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS routes (
                    route TEXT PRIMARY KEY, current TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, route TEXT NOT NULL,
                    backend TEXT NOT NULL, history TEXT NOT NULL DEFAULT '[]'
                );
                CREATE INDEX IF NOT EXISTS by_route ON sessions(route);
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, session TEXT NOT NULL, event TEXT UNIQUE,
                    status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_session ON requests(session, status);
                CREATE TABLE IF NOT EXISTS waits (
                    session TEXT PRIMARY KEY, wait_id TEXT UNIQUE NOT NULL,
                    actor TEXT NOT NULL, task_id TEXT NOT NULL, digest TEXT NOT NULL
                );
            ''')
            with db:
                # Never replay work that may already have produced side effects.
                # Queued SDK callbacks can't be restored without their reply handle;
                # allow the platform to redeliver only these unstarted requests.
                db.execute("UPDATE requests SET status='interrupted' WHERE status='running'")
                db.execute("UPDATE requests SET status='unstarted', event=NULL WHERE status='queued'")
        except Exception:
            db.close()
            raise

    def current(self, route: str) -> str | None:
        row = self.db.execute('SELECT current FROM routes WHERE route=?', (route,)).fetchone()
        return row[0] if row else None

    def create(self, route: str, backend: str, *, restore: str | None = None) -> str:
        sid = uuid.uuid4().hex
        with self.db as db:
            if restore is None:
                db.execute('INSERT INTO sessions(id,route,backend) VALUES(?,?,?)', (sid, route, backend))
            else:
                archived = db.execute(
                    'SELECT backend,history FROM sessions WHERE route=? AND id=?',
                    (route, restore),
                ).fetchone()
                if not archived:
                    raise ValueError('No snapshot for this conversation')
                selected, raw = archived
                history = json.dumps(
                    _completed_history(json.loads(raw), self.root / restore / 'workspace'),
                    ensure_ascii=False,
                )
                db.execute('INSERT INTO sessions VALUES(?,?,?,?)', (sid, route, selected, history))
            db.execute('INSERT OR REPLACE INTO routes VALUES(?,?)', (route, sid))
        return sid

    def archives(self, route: str) -> list[str]:
        return [row[0] for row in self.db.execute('''
            SELECT s.id FROM sessions s JOIN routes r ON s.route=r.route
            WHERE s.route=? AND s.id<>r.current ORDER BY s.rowid DESC LIMIT 20
        ''', (route,))]

    def backend(self, sid: str) -> str:
        return self.db.execute('SELECT backend FROM sessions WHERE id=?', (sid,)).fetchone()[0]

    def set_backend(self, sid: str, name: str) -> None:
        with self.db as db:
            db.execute('UPDATE sessions SET backend=? WHERE id=?', (name, sid))

    def history(self, sid: str) -> list:
        row = self.db.execute('SELECT history FROM sessions WHERE id=?', (sid,)).fetchone()
        return _completed_history(json.loads(row[0]))

    def waiting(self, sid: str) -> Waiting | None:
        row = self.db.execute('SELECT wait_id,actor,task_id,digest FROM waits WHERE session=?', (sid,)).fetchone()
        return Waiting(*row) if row else None

    def cancel_wait(self, sid: str) -> None:
        with self.db as db:
            db.execute('DELETE FROM waits WHERE session=?', (sid,))

    def interrupted(self, sid: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM requests WHERE session=? AND status IN ('interrupted','unstarted') LIMIT 1",
            (sid,),
        ).fetchone() is not None

    def accept(self, sid: str, request_id: str, event: str | None, status: str = 'queued') -> bool:
        with self.db as db:
            return bool(db.execute('INSERT OR IGNORE INTO requests VALUES(?,?,?,?)',
                                   (request_id, sid, event, status)).rowcount)

    def claim(self, request_id: str) -> None:
        with self.db as db:
            db.execute("UPDATE requests SET status='running' WHERE id=?", (request_id,))

    def consume_reply(self, sid: str, reply: Waiting) -> bool:
        with self.db as db:
            return bool(db.execute('DELETE FROM waits WHERE session=? AND wait_id=?',
                                   (sid, reply.wait_id)).rowcount)

    def finish(self, sid: str, request_id: str, status: str, *,
               history: str | None = None, waiting: Waiting | None = None) -> None:
        with self.db as db:
            db.execute('UPDATE requests SET status=? WHERE id=?', (status, request_id))
            if history is not None:
                db.execute('UPDATE sessions SET history=? WHERE id=?', (history, sid))
            if waiting:
                db.execute('INSERT INTO waits VALUES(?,?,?,?,?)', (
                    sid, waiting.wait_id, waiting.actor, waiting.task_id, waiting.digest,
                ))

    def close(self) -> None:
        self.db.close()
