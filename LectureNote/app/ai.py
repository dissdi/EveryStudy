from __future__ import annotations
from pathlib import Path
from typing import Callable
import os, json, re
from openai import OpenAI
from .audio import is_silent_audio, split_audio
from .page_notes import segment_text, segment_label, usable_text
from .harness import atomic_json, digest, file_hash, QualityError, NoUsableSpeech
from .asr_quality import repetition_reason


TRANSCRIPTION_DIR = 'transcription_v2'
CHUNK_SECONDS = 300


def repair_transcription(api, chunk, offset, end, folder, identity, *, skip_unusable=False):
    model = os.getenv('TRANSCRIBE_FALLBACK_MODEL', 'gpt-4o-transcribe')
    folder.mkdir(parents=True, exist_ok=True)
    pieces = split_audio(chunk, folder / 'audio', chunk_seconds=60, normalize=False)
    result = []
    for index, (piece, local_offset) in enumerate(pieces):
        start, stop = offset + local_offset, min(offset + local_offset + 60, end)
        if stop - start < .1:
            continue  # AAC padding can create a final 32 ms packet beyond the source interval.
        checkpoint = folder / f'piece_{index:03d}.json'
        key = digest({'parent': identity, 'model': model, 'start': start, 'end': stop, 'policy': 1})
        data = {}
        if checkpoint.exists():
            try:
                data = json.loads(checkpoint.read_text(encoding='utf-8'))
            except ValueError:
                pass
        if data.get('input_hash') != key:
            with piece.open('rb') as stream:
                response = api.audio.transcriptions.create(model=model, file=stream, language='ko')
            text = usable_text(response.text or '')
            data = {'start_seconds': start, 'end_seconds': stop, 'text': text,
                    'silent': not text and is_silent_audio(piece), 'input_hash': key,
                    'recognition_model': model, 'repaired': True}
        if data.get('skipped'):
            if skip_unusable:
                result.append(data)
                continue
            raise QualityError('이전에 건너뛴 음성 구간입니다 · ' + segment_label(data))
        reason = repetition_reason(data.get('text', ''))
        if not reason and not (data.get('text') or data.get('silent')):
            reason = '발언 또는 무음을 확인하지 못함'
        if (data.get('text') and stop - start >= 30
                and len(re.sub(r'\s+', '', data['text'])) < (stop - start) * .5):
            reason = reason or '인식된 발언이 너무 짧아 구간 전체를 확인하지 못했습니다.'
        if reason:
            if not skip_unusable:
                raise QualityError(f'음성 재인식 확인 보류 · {segment_label(data)} · {reason}')
            data.update(rejected_text=data.get('text', ''), text='', silent=False,
                        skipped=True, skip_reason=reason)
        atomic_json(checkpoint, data)
        result.append(data)
    return result


def client():
    if not os.getenv('OPENAI_API_KEY','').strip():
        from .codex_backend import AccountClient
        return AccountClient()
    return OpenAI(timeout=240.0,max_retries=0)  # The durable stage runner owns retries.


def transcribe(path:Path, workdir:Path, *, duration: float,
               revision: str = '',
               skip_unusable: bool = True,
               on_ready: Callable[[], None] | None = None,
               progress: Callable[[int, int], None] | None = None):
    model=(os.getenv('TRANSCRIBE_MODEL','gpt-4o-mini-transcribe') if os.getenv('OPENAI_API_KEY','').strip()
           else 'local-whisper-' + os.getenv('LOCAL_WHISPER_MODEL', 'small'))
    identity = digest({'source': file_hash(path), 'model': model, 'duration': duration,
                       'chunk_seconds': CHUNK_SECONDS, 'preprocessing': 'dynaudnorm-v1',
                       'revision': revision})
    workdir = workdir / TRANSCRIPTION_DIR / identity[:16]
    chunks=split_audio(path,workdir/'chunks',chunk_seconds=CHUNK_SECONDS)
    api=client()
    segments=[]
    missing = []
    output=workdir/'transcript.txt'
    if on_ready:
        on_ready()
    if progress:
        progress(0, len(chunks))
    # Checkpoint, so long lecture can resume without repeat charges for completed chunks.
    for i,(chunk, offset) in enumerate(chunks):
        checkpoint=workdir/f'chunk_{i:03d}.json'
        data = {}
        if checkpoint.is_file():
            try:
                stored = json.loads(checkpoint.read_text(encoding='utf-8'))
            except (UnicodeError, json.JSONDecodeError):
                stored = None
            if (isinstance(stored, dict) and isinstance(stored.get('text'), str)
                    and stored.get('input_hash') == identity):
                data = stored
        end = min(offset + CHUNK_SECONDS, duration)
        if data.get('start_seconds') == offset and data.get('end_seconds') == end:
            children = data.get('subsegments') or [data]
            permitted = skip_unusable or not any(s.get('skipped') for s in children)
            if permitted and not repetition_reason(data.get('text', '')) and (usable_text(data.get('text', '')) or data.get('silent') is True or (skip_unusable and data.get('skipped'))):
                segments.extend(data.get('subsegments') or [data])
                if progress:
                    progress(i + 1, len(chunks))
                continue
        cached_loop = bool(repetition_reason(data.get('text', '')))
        if not cached_loop:
            with chunk.open('rb') as f:
                result = api.audio.transcriptions.create(model=model, file=f, language='ko')
            raw_text = result.text or ''
            text = usable_text(raw_text)
        else:
            text = data['text']
        data = {'start_seconds': offset, 'end_seconds': end, 'text': text,
                'input_hash': identity,
                'silent': not text and is_silent_audio(chunk)}
        if repetition_reason(text) or (not text and not data['silent']):
            atomic_json(workdir / f'chunk_{i:03d}_rejected.json', data)
            try:
                children = repair_transcription(api, chunk, offset, end,
                                                 workdir / f'repair_{i:03d}', identity,
                                                 skip_unusable=skip_unusable)
            except QualityError as error:
                if skip_unusable:
                    children = [{'start_seconds': offset, 'end_seconds': end, 'text': '',
                                 'silent': False, 'skipped': True, 'skip_reason': str(error)}]
                else:
                    if segments:
                        partial = workdir / 'partial_transcript.txt'
                        body = '\n\n'.join(f"[{segment_label(s)}]\n{segment_text(s)}" for s in segments)
                        temp = partial.with_suffix('.tmp')
                        temp.write_text('부분 전사: 전체 녹음의 전사가 완료되지 않았습니다.\n'
                                        + str(error) + '\n\n' + body, encoding='utf-8')
                        temp.replace(partial)
                        error.partial_transcript = str(partial.resolve())
                    raise
            data.update(text=' '.join(s['text'] for s in children), subsegments=children,
                        silent=all(s['silent'] for s in children),
                        skipped=all(s.get('skipped', False) for s in children), quality_checked=True)
        if data['text'] or data['silent'] or (skip_unusable and data.get('skipped')):
            atomic_json(checkpoint, data)
            segments.extend(data.get('subsegments') or [data])
            if progress:
                progress(i + 1, len(chunks))
        else:
            missing.append(segment_label(data))
    if missing:
        raise QualityError('전사 확인 실패 구간 · ' + ', '.join(missing) + '. 다시 처리하면 누락 구간을 재시도합니다.')
    rendered = '\n\n'.join(f"[{segment_label(s)}]\n{segment_text(s)}" for s in segments)
    temporary = output.with_suffix('.tmp')
    temporary.write_text(rendered, encoding='utf-8')
    temporary.replace(output)
    skipped = [{'start_seconds': s['start_seconds'], 'end_seconds': s['end_seconds'],
                'reason': s['skip_reason']} for s in segments if s.get('skipped')]
    atomic_json(workdir / 'skipped_segments.json', {'segments': skipped,
                'seconds': sum(s['end_seconds'] - s['start_seconds'] for s in skipped)})
    if not any(segment['text'] for segment in segments):
        error = NoUsableSpeech('확인 가능한 강의 발언이 없어 녹음을 건너뛰었습니다.')
        error.partial_transcript = str(output.resolve())
        raise error
    return segments,output


def response_text(resp):
    return getattr(resp,'output_text','') or ''
