from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pymupdf as fitz

from app.config import Settings, load_settings
from app.db import connect, update
from app.export import verify_rendered_pdf
from app.harness import Run, QualityError, NoUsableSpeech, artifact, atomic_json
from app.materials import candidates, choose_pdf
from app.page_notes import segment_label, segment_text
from app.pipeline import Processor
from app.quality import mapping_gate, transcript_gate


class TemporaryServiceFailure(Exception):
    status_code = 503


class TestStages(unittest.TestCase):
    def test_retry_cache_corruption_and_changed_input(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            out = root / 'result.txt'
            def action():
                out.write_text('verified', encoding='utf-8')
                return {'path': str(out)}
            work = Mock(side_effect=[TemporaryServiceFailure(), action()])
            run = Run(root, {'recording': 'a'}, delay=0)
            result = run.stage('transcribe', {'model': 'a'}, work, files=lambda r: [r['path']])
            self.assertEqual(work.call_count, 2)
            again = Run(root, {'recording': 'a'}, delay=0)
            again.stage('transcribe', {'model': 'a'}, work, files=lambda r: [r['path']])
            self.assertEqual(work.call_count, 2)
            out.write_text('corrupt', encoding='utf-8')
            repaired = Mock(side_effect=action)
            again.stage('transcribe', {'model': 'a'}, repaired, files=lambda r: [r['path']])
            again.stage('transcribe', {'model': 'b'}, repaired, files=lambda r: [r['path']])
            self.assertEqual(repaired.call_count, 2)

    def test_quality_failure_is_never_retried_or_completed(self):
        with TemporaryDirectory() as temp:
            run = Run(Path(temp), {}, delay=0)
            action = Mock(side_effect=QualityError('근거 없음'))
            with self.assertRaises(QualityError):
                run.stage('map', {}, action)
            self.assertEqual(action.call_count, 1)
            with self.assertRaises(QualityError):
                run.complete()
            self.assertEqual(json.loads(run.path.read_text(encoding='utf-8'))['status'], 'failed')

    def test_missing_required_stage_cannot_complete(self):
        with TemporaryDirectory() as temp:
            run = Run(Path(temp), {})
            run.stage('metadata', {}, lambda: {})
            with self.assertRaises(QualityError):
                run.complete(required=('metadata', 'verification'))


class TestOrchestrator(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.week = self.root / 'materials' / 'DataScience' / 'week12'
        self.week.mkdir(parents=True)
        self.source = self.week / 'DS_W12.pdf'
        self.slide = 'greedy choice property optimal solution global algorithm selection'
        with fitz.open() as doc:
            doc.new_page(width=800, height=400).insert_text((30, 60), self.slide)
            doc.save(self.source)
        self.original = self.source.read_bytes()
        self.started = datetime(2026, 11, 17, 10, 2, 57, tzinfo=ZoneInfo('Asia/Seoul'))
        atomic_json(self.root / 'materials' / 'download_times.json',
                    {'DataScience/week12/DS_W12.pdf': '2026-11-16T12:00:00+09:00'})
        raw = {**load_settings().raw, 'materials_dir': str(self.root / 'materials'),
               'stable_seconds': 0,
               'recordings_dir': str(self.root), 'output_dir': str(self.root / 'outputs'),
               'harness': {'retry_delay_seconds': 0}}
        settings = Settings(raw, self.root / 'config.yaml')
        settings.output_dir.mkdir()
        self.processor = Processor(settings)
        self.recording = self.root / 'recording.m4a'
        self.recording.write_bytes(b'fake-recording')
        self.id = self.processor.enqueue(self.recording)
        self.segments = [
            {'start_seconds': 0, 'end_seconds': 900,
             'text': self.slide + '. 탐욕 선택의 성질을 설명하는 실제 발언입니다.'},
            {'start_seconds': 900, 'end_seconds': 1800,
             'text': '최적 부분 구조를 이용하면 남은 문제에서도 최적해를 구할 수 있습니다.'},
        ]
        self.suggestions = [{'page': 1, 'segment': i, 'evidence': s['text'],
            'comment': f'{i}번째 설명: 탐욕 선택 이후 남은 문제에서 최적해를 구합니다.',
            'exact_quote': 'greedy choice property', 'supplement': ''}
            for i, s in enumerate(self.segments, 1)]
        def transcription(path, folder, **kwargs):
            tx = folder / 'transcript.txt'
            tx.write_text('\n\n'.join(f'[{segment_label(s)}]\n{segment_text(s)}' for s in self.segments), encoding='utf-8')
            return self.segments, tx
        self.tx = self.enterContext(patch('app.orchestrator.transcribe', side_effect=transcription))
        self.rewrite = self.enterContext(patch('app.orchestrator.rewrite_lecture',
            return_value=('# 강의 필기\n\n교수님 실제 설명입니다.', self.suggestions, [])))
        self.metadata = self.enterContext(patch('app.orchestrator.audio_info',
            return_value={'start': self.started, 'duration_seconds': 1800, 'time_source': 'metadata'}))
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only', 'MONTHLY_BUDGET_USD': '1000'}))

    def row(self):
        with closing(connect(self.processor.settings.db_path)) as con:
            return dict(con.execute('SELECT * FROM recordings WHERE id=?', (self.id,)).fetchone())

    def second_recording(self):
        recording = self.root / 'day_two.m4a'
        recording.write_bytes(b'different-recording-day-two')
        self.id = self.processor.enqueue(recording)
        self.metadata.return_value = {**self.metadata.return_value,
            'start': self.started + timedelta(days=1, minutes=10)}

    def test_two_days_append_to_latest_edition_preserving_front_pages_and_retry_idempotence(self):
        with fitz.open() as doc:
            for i in range(2):
                doc.new_page(width=800, height=400).insert_text((30, 60), self.slide)
            doc.save(self.source)
        self.original = self.source.read_bytes()
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        first = self.row()
        first_pdf = Path(first['annotation_path'])
        first_bytes = first_pdf.read_bytes()
        front_notes = [n['comment'] for n in self.suggestions]
        self.second_recording()
        back_notes = [{**n, 'page': 2, 'comment': '두 번째 날 뒷부분의 설명입니다.'} for n in self.suggestions]
        self.rewrite.return_value = ('# 두 번째 날', back_notes, [])
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        second = self.row()
        self.assertNotEqual(second['annotation_path'], str(first_pdf))
        report = json.loads(Path(second['verification_path']).read_text(encoding='utf-8'))
        self.assertEqual(report['cumulative_base']['pdf']['path'], str(first_pdf))
        self.assertEqual(report['notes'], 4)
        self.assertEqual(report['added_notes'], 2)
        self.assertEqual(len(report['recording_sha256s']), 2)
        self.assertTrue(report['preservation']['passed'])
        with fitz.open(first_pdf) as old, fitz.open(second['annotation_path']) as new:
            self.assertEqual(old[0].get_pixmap().samples, new[0].get_pixmap().samples)
            for text in front_notes:
                self.assertIn(text.replace(' ', ''), ''.join(new[0].get_text().split()))
            self.assertIn('뒷부분의 설명', new[1].get_text())
        before = sorted(p.name for p in self.week.iterdir())
        self.processor.retry(self.id)
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(self.rewrite.call_count, 2)
        self.assertEqual(sorted(p.name for p in self.week.iterdir()), before)
        self.assertEqual(first_pdf.read_bytes(), first_bytes)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_two_recordings_on_same_page_preserve_existing_note_panel_pixels(self):
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        first_pdf = self.row()['annotation_path']
        self.second_recording()
        self.rewrite.return_value = ('# 다음 설명', [
            {**n, 'comment': '다음 날 같은 슬라이드의 추가 설명입니다.'} for n in self.suggestions], [])
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        report = json.loads(Path(self.row()['verification_path']).read_text(encoding='utf-8'))
        self.assertTrue(all(p['text_and_pixels_unchanged'] for p in report['preservation']['panels']))
        with fitz.open(first_pdf) as old, fitz.open(self.row()['annotation_path']) as new:
            self.assertGreater(new[0].rect.width, old[0].rect.width)
            self.assertIn('같은 슬라이드의 추가 설명', new[0].get_text())

    def test_changed_latest_edition_fails_closed_instead_of_losing_earlier_notes(self):
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        parent = Path(self.row()['annotation_path'])
        parent.write_bytes(b'not a readable PDF')
        self.second_recording()
        self.assertFalse(self.processor.process_one(self.id))
        self.assertIn('편집본', self.row()['error'])
        self.assertEqual(self.rewrite.call_count, 1)
        self.assertEqual(len(list(self.week.glob('*annotated*.pdf'))), 1)

    def test_benign_edit_of_parent_is_revalidated_and_preserved(self):
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        parent = Path(self.row()['annotation_path'])
        # Metadata changes the hash without removing the lecture notes.
        with fitz.open(parent) as doc:
            doc.set_metadata({**doc.metadata, 'subject': '사용자 편집본'})
            doc.saveIncr()
        changed_bytes = parent.read_bytes()
        self.second_recording()
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        report = json.loads(Path(self.row()['verification_path']).read_text(encoding='utf-8'))
        self.assertTrue(report['cumulative_base']['revalidated_after_edit']['rendering']['passed'])
        self.assertTrue(report['preservation']['passed'])
        self.assertEqual(parent.read_bytes(), changed_bytes)

    def test_preservation_gate_rejects_deletion_of_prior_note_pixels(self):
        from app.cumulative import select_base, verify_preservation
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        base = select_base(self.source, 'next-recording-hash', self.root / 'next-run')
        damaged = self.root / 'damaged.pdf'
        with fitz.open(base['pdf']['path']) as doc:
            box = fitz.Rect(base['prior_panels'][0]['box'])
            # Text still extracts, but the white rectangle hides it visually.
            doc[0].draw_rect(box, color=None, fill=(1, 1, 1))
            doc.save(damaged)
        with self.assertRaisesRegex(QualityError, '화면 표시'):
            verify_preservation(base, damaged, {'locations': []})

    def test_missing_registry_restores_verified_history_without_api_or_pdf_writes(self):
        from app.registry_recovery import restore_empty_registry
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        published = Path(self.row()['annotation_path'])
        before = published.read_bytes()
        settings = Settings({**self.processor.settings.raw,
            'output_dir': str(self.root / 'restored_outputs')}, self.root / 'recovered.yaml')
        settings.output_dir.mkdir()
        with patch('app.registry_recovery.audio_info', return_value=self.metadata.return_value):
            restored = restore_empty_registry(settings)
        self.assertEqual(len(restored), 1)
        with closing(connect(settings.db_path)) as con:
            row = con.execute('SELECT * FROM recordings').fetchone()
            self.assertEqual(row['state'], 'completed')
            self.assertEqual(row['annotation_path'], str(published))
        self.assertEqual(restore_empty_registry(settings), [])
        self.assertEqual(published.read_bytes(), before)
        self.assertEqual(self.rewrite.call_count, 1)

    def test_account_backend_reuses_published_transcript_without_api_key_or_retranscription(self):
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.processor.retry(self.id)
        with patch.dict(os.environ, {'OPENAI_API_KEY': '', 'MONTHLY_BUDGET_USD': '0'}), \
                patch('app.codex_backend.account_ready', return_value=True):
            self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(self.tx.call_count, 1)
        self.assertEqual(self.row()['estimated_usd'], 0)
        events = Path(self.row()['manifest_path']).with_name('events.jsonl').read_text(encoding='utf-8')
        self.assertIn('published_transcript_reused', events)

    def test_gpt_format_repair_is_invoked_automatically_after_local_failure(self):
        from types import SimpleNamespace
        for note in self.suggestions:
            note['comment'] += ' 😀'
        api = Mock()
        api.responses.create.return_value = SimpleNamespace(output_text=json.dumps({'topics': [
            {'id': i, 'comment': n['comment'].replace(' 😀', ''), 'supplement': ''}
            for i, n in enumerate(self.suggestions)]}))
        from app.export import _annotate_pdf, PdfRenderError
        calls = {'count': 0}
        def fail_first_local_attempts(*args, **kwargs):
            calls['count'] += 1
            if calls['count'] <= 2:
                raise PdfRenderError('simulated unsupported glyph')
            return _annotate_pdf(*args, **kwargs)
        with patch('app.export._annotate_pdf', side_effect=fail_first_local_attempts), \
                patch('app.output_recovery.client', return_value=api):
            self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(api.responses.create.call_count, 1)
        report = json.loads(Path(self.row()['verification_path']).read_text(encoding='utf-8'))
        self.assertTrue(report['gpt_format_repair']['applied'])
        self.assertTrue(report['rendering']['passed'])
        self.assertEqual([r['status'] for r in report['render_attempts']], ['failed', 'failed', 'passed'])
        self.assertEqual(report['mapping']['provenance'][0]['evidence'], self.suggestions[0]['evidence'])

    def test_exhausted_gpt_repair_does_not_publish_invalid_pdf(self):
        from app.export import PdfRenderError
        with patch('app.orchestrator.annotate_pdf', side_effect=PdfRenderError('1쪽 출력 실패')), \
                patch('app.orchestrator.repair_suggestions', return_value=self.suggestions) as repair:
            self.assertFalse(self.processor.process_one(self.id))
        self.assertEqual(repair.call_count, 1)
        self.assertTrue(Path(self.row()['transcript_path']).is_file())
        self.assertFalse(list(self.week.glob('*annotated*.pdf')))

    def test_bad_interval_skipped_and_reported_while_pdf_completes(self):
        self.segments[1].update(text='', silent=False, skipped=True, skip_reason='음성 인식 확인 불가')
        self.rewrite.return_value = ('# 강의 필기', self.suggestions[:1], [])
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        row = self.row()
        self.assertEqual(row['state'], 'completed')
        report = json.loads(Path(row['verification_path']).read_text(encoding='utf-8'))
        self.assertEqual(report['skipped_audio_seconds'], 900)
        self.assertEqual(report['skipped_audio'][0]['start_seconds'], 900)
        self.assertEqual(report['mapping']['mapped_speech_ratio'], 1)

    def test_recording_with_no_usable_speech_is_skipped(self):
        self.tx.side_effect = NoUsableSpeech('확인 가능한 강의 발언이 없어 녹음을 건너뛰었습니다.')
        self.assertTrue(self.processor.process_one(self.id))
        self.assertEqual(self.row()['state'], 'skipped')
        self.rewrite.assert_not_called()

    def test_real_pdf_publication_transcript_and_idempotent_resume(self):
        self.assertTrue(self.processor.process_one(self.id))
        row = self.row()
        self.assertEqual(row['state'], 'completed', row['error'])
        for name in ('transcript_path', 'annotation_path', 'note_path', 'verification_path'):
            self.assertEqual(Path(row[name]).parent, self.week)
        self.assertEqual(self.source.read_bytes(), self.original)
        report = json.loads(Path(row['verification_path']).read_text(encoding='utf-8'))
        self.assertTrue(report['rendering']['passed'])
        self.assertGreater(report['underlines'], 0)
        self.assertEqual(report['mapping']['mapped_speech_ratio'], 1)
        self.assertTrue(report['locations'])
        with fitz.open(row['annotation_path']) as doc:
            self.assertIn('교수님 설명', doc[0].get_text())
            self.assertEqual(len(list(doc[0].annots())), 0)
        manifest = json.loads(Path(row['manifest_path']).read_text(encoding='utf-8'))
        self.assertEqual(manifest['status'], 'completed')
        self.assertEqual(len(manifest['stages']), 12)
        before = sorted(p.name for p in self.week.iterdir())
        self.processor.retry(self.id)
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(self.tx.call_count, 1)
        self.assertEqual(self.rewrite.call_count, 1)
        self.assertEqual(sorted(p.name for p in self.week.iterdir()), before)

    def test_no_mapped_notes_keeps_transcript_and_fails_closed(self):
        self.rewrite.return_value = ('# 상세 필기', [], [])
        self.assertFalse(self.processor.process_one(self.id))
        row = self.row()
        self.assertEqual(row['state'], 'error')
        self.assertTrue(Path(row['transcript_path']).is_file())
        self.assertEqual(Path(row['transcript_path']).parent, self.week)
        self.assertIsNone(row['annotation_path'])
        self.assertFalse(list(self.week.glob('*annotated*.pdf')))
        manifest = json.loads(Path(row['manifest_path']).read_text(encoding='utf-8'))
        self.assertEqual(manifest['stages']['mapping_notes']['status'], 'failed')

    def test_low_mapping_coverage_and_invented_evidence_fail(self):
        self.rewrite.return_value = ('# 상세 필기', self.suggestions[:1], [])
        self.processor.settings.raw['harness']['min_mapped_speech_ratio'] = .75
        self.assertFalse(self.processor.process_one(self.id))
        self.assertIn('50.0%', self.row()['error'])
        with self.assertRaises(QualityError):
            mapping_gate([{**self.suggestions[0], 'evidence': '전사에 없는 인용입니다.'}],
                         self.segments, [{'page': 1, 'text': self.slide}])

    def test_missing_embedded_time_stops_before_any_api(self):
        self.metadata.return_value['time_source'] = 'windows_file_created'
        self.assertFalse(self.processor.process_one(self.id))
        self.assertEqual(self.row()['state'], 'error')
        self.tx.assert_not_called()

    def test_transcription_hole_rejected(self):
        tx = self.root / 'incomplete.txt'
        tx.write_text('[00:00:00 ~ 00:10:00]\n설명은 있지만 뒷부분이 누락되었습니다.', encoding='utf-8')
        with self.assertRaises(QualityError):
            transcript_gate({'path': str(tx), 'segments': self.segments}, 1800)

    def test_download_time_controls_selection_independent_of_mtime(self):
        catalog = self.root / 'materials' / 'download_times.json'
        other = self.week.parent / 'week11'
        other.mkdir()
        older = other / 'DS_W11.pdf'
        older.write_bytes(self.source.read_bytes())
        atomic_json(catalog, {'DataScience/week12/DS_W12.pdf': '2026-11-16T12:00:00+09:00',
                              'DataScience/week11/DS_W11.pdf': '2026-11-01T12:00:00+09:00'})
        os.utime(self.source, (1, 1))
        subject = {'folder_hints': ['DataScience', 'DS']}
        selected, ranks, _ = choose_pdf(self.root / 'materials', subject, self.started, self.slide)
        self.assertEqual(selected, self.source)
        self.assertEqual(ranks[0]['download_time_source'], 'download_catalog')
        atomic_json(catalog, {'DataScience/week12/DS_W12.pdf': '2026-11-18T12:00:00+09:00',
                              'DataScience/week11/DS_W11.pdf': '2026-11-01T12:00:00+09:00'})
        self.assertEqual([r['path'] for r in candidates(self.root / 'materials', subject, self.started)], [older])

    def test_invisible_pdf_text_fails_raster_gate(self):
        invisible = self.root / 'invisible.pdf'
        with fitz.open() as doc:
            page = doc.new_page(width=800, height=400)
            page.insert_text((510, 60), 'invisible note', color=(1, 1, 1))
            doc.save(invisible)
        report = {'notes': 1, 'expected': {'1': {'box': [500, 0, 800, 400], 'text': ['invisible note']}}}
        with self.assertRaisesRegex(QualityError, '보이지 않는'):
            verify_rendered_pdf(self.source, invisible, report)

    def test_failed_render_does_not_publish_pdf(self):
        with patch('app.orchestrator.annotate_pdf', side_effect=QualityError('렌더 실패')):
            self.assertFalse(self.processor.process_one(self.id))
        self.assertTrue(Path(self.row()['transcript_path']).is_file())
        self.assertFalse(list(self.week.glob('*annotated*.pdf')))
        self.processor.retry(self.id)
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(self.tx.call_count, 1)
        self.assertEqual(self.rewrite.call_count, 1)

    def test_restart_requeues_interrupted_work(self):
        with closing(connect(self.processor.settings.db_path)) as con:
            update(con, self.id, state='transcribing')
        self.processor.resume_interrupted()
        self.assertEqual(self.row()['state'], 'queued')
        self.assertTrue(self.processor.process_one(self.id))

    def test_planned_topic_omission_fails_even_when_segment_coverage_passes(self):
        with self.assertRaisesRegex(QualityError, '주제'):
            mapping_gate(self.suggestions, self.segments, [{'page': 1, 'text': self.slide}],
                         topics=[{'id': 1, 'first_page': 1}])

    def test_short_recording_matches_class_and_in_class_download_is_eligible(self):
        from app.timetable import match_recording
        match = match_recording(self.started, 820, self.processor.settings.raw)
        self.assertEqual(match.subject_id, 'ds')
        atomic_json(self.root / 'materials' / 'download_times.json',
                    {'DataScience/week12/DS_W12.pdf': (self.started + timedelta(seconds=47)).isoformat()})
        docs = candidates(self.root / 'materials', {'folder_hints': ['DataScience']}, self.started)
        self.assertEqual(docs[0]['path'], self.source)
        self.assertTrue(docs[0]['downloaded_after_recording_start'])

    def test_saving_results_failure_reuses_earlier_stages_on_resume(self):
        with patch('app.orchestrator.publish_results', side_effect=PermissionError('test')):
            self.assertFalse(self.processor.process_one(self.id))
        self.assertEqual(self.row()['state'], 'error')
        self.assertIsNone(self.row()['annotation_path'])
        self.processor.retry(self.id)
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(self.tx.call_count, 1)
        self.assertEqual(self.rewrite.call_count, 1)

    def test_partial_publication_never_commits_and_resumes_without_pdf_duplicates(self):
        from app.page_notes import publish
        def partial(staged, folder, **kwargs):
            if staged.suffix == '.json':
                raise PermissionError('report publication failed')
            return publish(staged, folder, **kwargs)
        with patch('app.publication.publish', side_effect=partial):
            self.assertFalse(self.processor.process_one(self.id))
        self.assertEqual(self.row()['state'], 'error')
        self.assertFalse(list(self.week.glob('*receipt.json')))
        self.assertEqual(len(list(self.week.glob('*annotated*.pdf'))), 1)
        self.processor.retry(self.id)
        self.assertTrue(self.processor.process_one(self.id), self.row()['error'])
        self.assertEqual(len(list(self.week.glob('*annotated*.pdf'))), 1)
        self.assertEqual(len(list(self.week.glob('*receipt.json'))), 1)

    def test_external_owner_prevents_retry_and_duplicate_execution(self):
        from app.harness import recording_lock
        with recording_lock(self.processor.settings.output_dir / 'runs' / f'{self.id:06d}'):
            with self.assertRaises(RuntimeError):
                self.processor.retry(self.id)
            self.assertFalse(self.processor.process_one(self.id))
        self.assertEqual(self.row()['state'], 'queued')

    def test_manual_recovery_uses_grounding_and_visible_pdf_gates(self):
        from app.recover import recover
        self.assertTrue(self.processor.process_one(self.id))
        proposals = self.root / 'manual_notes.json'
        atomic_json(proposals, self.suggestions)
        with patch('app.recover.load_settings', return_value=self.processor.settings):
            tx, pdf, report = recover(self.id, proposals, include_markdown=True)
        self.assertEqual(pdf.parent, self.week)
        self.assertTrue(tx.is_file())
        self.assertTrue(json.loads(report.read_text(encoding='utf-8'))['rendering']['passed'])
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.row()['state'], 'completed')
        self.assertIn('recoveries', self.row()['manifest_path'])


if __name__ == '__main__':
    unittest.main()
