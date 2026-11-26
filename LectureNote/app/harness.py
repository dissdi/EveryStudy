"""Durable stage execution. A file existing is never sufficient proof of success."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import time

log = logging.getLogger(__name__)
VERSION = 1


class QualityError(ValueError):
    """A deterministic quality failure: keep evidence and require correction."""


class NoUsableSpeech(QualityError):
    """A recording was accounted for but contained no usable lecture speech."""


def error_message(error):
    body = getattr(error, 'body', None)
    if isinstance(body, dict) and isinstance(body.get('message'), str):
        import re
        return type(error).__name__ + ': ' + re.sub(r'sk-[A-Za-z0-9_-]+', '[API key removed]', body['message'][:500])
    if isinstance(error, (QualityError, ValueError, FileNotFoundError)):
        message = str(error)[:600]
        import re
        message = re.sub(r'sk-[A-Za-z0-9_-]+', '[API key removed]', message)
        return message or type(error).__name__
    return type(error).__name__


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     default=str).encode('utf-8')).hexdigest()


def file_hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def artifact(path):
    path = Path(path).resolve(strict=True)
    return {'path': str(path), 'sha256': file_hash(path), 'bytes': path.stat().st_size}


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def retryable(error):
    # Never retry authentication, schema, evidence, or rendering failures.
    return (type(error).__name__ in {'APIConnectionError', 'APITimeoutError', 'RateLimitError'}
            or getattr(error, 'status_code', 0) in {408, 409, 429, 500, 502, 503, 504})


class Run:
    def __init__(self, folder: Path, identity: dict, *, attempts=3, delay=1):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / 'manifest.json'
        self.attempts = max(1, min(int(attempts), 5))
        self.delay = max(0, min(float(delay), 10))
        self.identity = identity
        self.manifest = {'schema_version': VERSION, 'identity': identity, 'stages': {}}
        if self.path.exists():
            stored = json.loads(self.path.read_text(encoding='utf-8'))
            if stored.get('identity') == identity and stored.get('schema_version') == VERSION:
                self.manifest = stored
        self.manifest['status'] = 'running'
        self.save()

    def save(self):
        self.manifest['updated_at'] = datetime.now(timezone.utc).isoformat()
        atomic_json(self.path, self.manifest)

    def event(self, stage, event, **details):
        entry = {'at': datetime.now(timezone.utc).isoformat(), 'stage': stage,
                 'event': event, **details}
        with (self.folder / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
        log.info('stage=%s event=%s %s', stage, event, details)

    def stage(self, name, inputs, action, *, files=lambda result: (), gate=lambda result: None):
        key = digest({'version': VERSION, 'identity': self.identity, 'inputs': inputs})
        prior = self.manifest['stages'].get(name, {})
        if prior.get('status') == 'succeeded' and prior.get('input_hash') == key:
            try:
                intact = all(artifact(item['path']) == item for item in prior['artifacts'])
                if intact:
                    gate(prior['result'])
                    self.event(name, 'reused')
                    return prior['result']
            except (OSError, ValueError, KeyError):
                pass
        state = {'status': 'running', 'input_hash': key, 'attempts': 0}
        self.manifest['stages'][name] = state
        self.manifest['status'] = 'running'
        for attempt in range(1, self.attempts + 1):
            state.update(status='running', attempts=attempt)
            self.save()
            self.event(name, 'started', attempt=attempt)
            try:
                result = action()
                gate(result)
                state.update(status='succeeded', result=result,
                             artifacts=[artifact(p) for p in files(result)])
                state.pop('error', None)
                self.save()
                self.event(name, 'succeeded')
                return result
            except Exception as error:
                # Exceptions from external services can contain request bodies or secrets.
                # Persistent logs retain the type and a local quality message only.
                reason = error_message(error)
                again = retryable(error) and attempt < self.attempts
                state.update(status='retrying' if again else 'failed', error=reason)
                partial = getattr(error, 'partial_transcript', None)
                if partial and Path(partial).is_file():
                    state['diagnostics'] = {'partial_transcript': artifact(partial)}
                self.manifest['status'] = state['status']
                self.save()
                self.event(name, state['status'], error=reason, attempt=attempt)
                if not again:
                    raise
                time.sleep(min(self.delay * 2 ** (attempt - 1), 10))

    def complete(self, required=()):
        if set(required) - self.manifest['stages'].keys():
            raise QualityError('필수 처리 단계가 실행되지 않았습니다.')
        if not self.manifest['stages'] or any(
                value['status'] != 'succeeded' for value in self.manifest['stages'].values()):
            raise QualityError('실패하거나 미완료된 단계가 남아 있습니다.')
        self.manifest['status'] = 'completed'
        self.manifest.pop('error', None)
        self.save()


@contextmanager
def recording_lock(folder):
    """OS-owned lock; automatically released on process crash (no stale PID files)."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'run.lock').open('a+b') as stream:
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            if stream.read(1) == b'':
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
