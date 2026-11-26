"""Publish verified artifacts. The receipt is the commit marker for the bundle."""
import json
from pathlib import Path
import shutil

from .harness import artifact, atomic_json, digest, QualityError
from .page_notes import publish, staged_file


def publish_results(source, folder, transcript, markdown, pdf, report, run):
    journal = run.folder / 'publication.json'
    inputs = {'source': artifact(source), 'transcript': artifact(transcript),
              'markdown': artifact(markdown), 'pdf': artifact(pdf), 'report': artifact(report)}
    data = json.loads(Path(report).read_text(encoding='utf-8'))
    if not data.get('rendering', {}).get('passed'):
        raise QualityError('렌더링 검증을 통과하지 않은 PDF는 완료할 수 없습니다.')
    if data.get('cumulative_base') and not data.get('preservation', {}).get('passed'):
        raise QualityError('기존 필기 보존을 확인하지 않은 합본은 완료할 수 없습니다.')
    key = digest(inputs)
    if journal.exists():
        previous = json.loads(journal.read_text(encoding='utf-8'))
        if previous.get('input_hash') == key and previous.get('committed'):
            try:
                if all(artifact(item['path']) == item for item in previous['files']):
                    return previous['result']
            except OSError:
                pass
    copied = []
    def copy(path, name):
        with staged_file(folder, name) as staged:
            shutil.copyfile(path, staged)
            out = publish(staged, folder, reuse_identical=True)
        copied.append(artifact(out))
        return out
    # Transcript is deliberately durable even when later note generation fails.
    tx = copy(transcript, source.stem + '_transcript.txt')
    md = copy(markdown, source.stem + '_lecture_notes.md')
    output = copy(pdf, source.stem + '_annotated.pdf')
    data.update(source=str(source), transcript=str(tx), annotated_pdf=str(output),
                source_sha256=inputs['source']['sha256'], pdf_sha256=artifact(output)['sha256'],
                run_manifest=str(run.path.resolve()))
    local_report = run.folder / 'publication_verification.json'
    atomic_json(local_report, data)
    verified = copy(local_report, output.stem + '_verification.json')
    receipt_data = {'schema_version': 1, 'status': 'completed', 'input_hash': key,
                    'identity': run.identity, 'files': copied.copy(),
                    'stage_manifest': str(run.path.resolve())}
    receipt_source = run.folder / 'receipt.json'
    atomic_json(receipt_source, receipt_data)
    receipt = copy(receipt_source, output.stem + '_receipt.json')
    result = {'transcript': str(tx), 'markdown': str(md), 'pdf': str(output),
              'report': str(verified), 'receipt': str(receipt)}
    atomic_json(journal, {'committed': True, 'input_hash': key, 'files': copied, 'result': result})
    return result
