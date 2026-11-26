"""Export saved page notes using an existing LectureNote run."""

from argparse import ArgumentParser
from contextlib import closing
import json
from pathlib import Path

from .config import load_settings
from .db import connect, update
from .materials import course_week, pdf_text
from .harness import Run, artifact, recording_lock
from .quality import mapping_gate, transcript_gate
from .page_notes import (
    append_page_notes, publish, read_transcript, save_annotated, save_transcript,
    staged_file,
)


def recover(record_id: int, page_notes: Path, *, include_markdown=False):
    settings = load_settings()
    with recording_lock(settings.output_dir / 'runs' / f'{record_id:06d}'), closing(connect(settings.db_path)) as con:
        row = con.execute('SELECT * FROM recordings WHERE id=?', (record_id,)).fetchone()
        if not row or not row['selected_pdf'] or not row['transcript_path']:
            raise ValueError('이 녹음에 저장된 전사본과 선택된 원본 PDF가 필요합니다.')
        if row['state'] not in ('completed', 'error'):
            raise ValueError('처리가 끝난 녹음의 ID를 지정하세요.')
        subject = next((item for item in settings.subjects if item['id'] == row['subject_id']), None)
        source = Path(row['selected_pdf'])
        folder = course_week(source, settings.source_dir('materials_dir'), subject) if subject else None
        if not folder:
            raise ValueError('저장된 원본 경로에서 해당 과목의 주차 폴더를 확인할 수 없습니다.')
        raw_transcript = Path(row['transcript_path'])
        segments = read_transcript(raw_transcript, row['duration_sec'])
        transcript_gate({'path': str(raw_transcript), 'segments': segments}, row['duration_sec'])
        pages, _ = pdf_text(source)
        run = Run(settings.output_dir / 'recoveries' / f'{record_id:06d}',
                  {'source': artifact(source), 'transcript': artifact(raw_transcript),
                   'page_notes': artifact(page_notes)})
        mapped = run.stage('mapping_notes', {}, lambda: mapping_gate(
            json.loads(page_notes.read_text(encoding='utf-8-sig')), segments, pages,
            min_coverage=float(settings.raw.get('harness', {}).get('min_mapped_speech_ratio', .5))))
        notes, warnings = mapped['notes'], mapped['warnings']
        if include_markdown:
            if not row['note_path']:
                raise ValueError('이 녹음에 저장된 상세 필기 MD가 필요합니다.')
            original_note = Path(row['note_path'])
            original_text = original_note.read_text(encoding='utf-8-sig')
            base = original_text.partition('\n## 페이지별 녹음 필기\n')[0]
            text = append_page_notes(base, notes)
        transcript = save_transcript(raw_transcript, source, folder)
        result = run.stage('annotating_pdf', {},
                           lambda: dict(zip(('pdf', 'report'), map(str, save_annotated(
                               source, folder, notes, warnings, transcript)))),
                           files=lambda r: [r['pdf'], r['report']])
        pdf, report = Path(result['pdf']), Path(result['report'])
        note_path = row['note_path']
        if include_markdown:
            with staged_file(original_note.parent, 'lecture_notes_recovered.md') as staged:
                staged.write_text(text, encoding='utf-8')
                note_path = str(publish(staged, original_note.parent, reuse_identical=True))
        run.complete(required=('mapping_notes', 'annotating_pdf'))
        update(con, record_id, state='completed', transcript_path=str(transcript),
               annotation_path=str(pdf), note_path=note_path, error='',
               manifest_path=str(run.path), verification_path=str(report))
        return transcript, pdf, report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('record_id', type=int)
    parser.add_argument('page_notes', type=Path)
    parser.add_argument('--include-markdown', action='store_true')
    args = parser.parse_args()
    try:
        for result in recover(args.record_id, args.page_notes, include_markdown=args.include_markdown):
            print(result)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
