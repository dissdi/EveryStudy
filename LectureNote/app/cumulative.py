"""Append to the last verified edition without reinterpreting earlier lectures."""
import json
import math
from pathlib import Path
import pymupdf as fitz

from .export import comparable_text, verify_rendered_pdf
from .harness import QualityError, artifact, atomic_json, file_hash


def recording_ids(report):
    ids = set(report.get('recording_sha256s', []))
    if report.get('recording_sha256'):
        ids.add(report['recording_sha256'])
    # Published receipts remain durable even if the run cache was removed.
    if report.get('annotated_pdf'):
        output = Path(report['annotated_pdf'])
        receipt = output.with_name(output.stem + '_receipt.json')
        if receipt.is_file():
            data = json.loads(receipt.read_text(encoding='utf-8'))
            value = data.get('identity', {}).get('recording', {}).get('sha256')
            if value:
                ids.add(value)
    manifest = report.get('run_manifest')
    if manifest and Path(manifest).is_file():
        data = json.loads(Path(manifest).read_text(encoding='utf-8'))
        value = data.get('identity', {}).get('recording', {}).get('sha256')
        if value:
            ids.add(value)
    return sorted(ids)


def prior_editions(source, recording_hash):
    candidates = []
    for path in source.parent.glob(source.stem + '_annotated*_verification*.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        if Path(data.get('source', '')).resolve() != source.resolve():
            continue
        ids = recording_ids(data)
        # A retry must rebuild from its parent, never append its own output.
        if recording_hash in ids:
            if len(ids) > 1 and data.get('recording_sha256') != recording_hash:
                raise QualityError('이 녹음이 더 최신 합본에 이미 포함되어 있어 이전 판으로 되돌릴 수 없습니다.')
            continue
        candidates.append((path.stat().st_mtime_ns, path, data, ids))
    return sorted(candidates, key=lambda item: (item[0], item[1].name), reverse=True)


def select_base(source, recording_hash, run_folder):
    """Pin parent identity across resume, including a first run with no parent."""
    source = Path(source)
    source_hash = file_hash(source)
    checkpoint = run_folder / 'cumulative_base.json'
    if checkpoint.exists():
        stored = json.loads(checkpoint.read_text(encoding='utf-8'))
        if stored['original_sha256'] == source_hash and stored['current_recording'] == recording_hash:
            validate_base(stored)
            return stored
    editions = prior_editions(source, recording_hash)
    selected = {'original_sha256': source_hash, 'current_recording': recording_hash,
                'pdf': artifact(source), 'report': None, 'recording_sha256s': [],
                'prior_notes': 0, 'prior_panels': []}
    if editions:
        _, report_path, data, ids = editions[0]
        parent = Path(data['annotated_pdf'])
        if parent.parent.resolve() != source.parent.resolve() or parent.resolve() == source.resolve():
            raise QualityError('이전 편집본 경로가 원본 주차 폴더와 다릅니다.')
        if data.get('source_sha256') != source_hash or not data.get('pdf_sha256'):
            raise QualityError('최신 편집본의 원본/출력 해시를 확인할 수 없어 필기 보존을 중단했습니다.')
        if not ids:
            raise QualityError('최신 편집본의 녹음 식별자가 없어 중복 필기를 방지할 수 없습니다.')
        actual = artifact(parent)
        if actual['sha256'] != data['pdf_sha256']:
            # An edited edition is not necessarily corrupt. Adopt its CURRENT
            # bytes only after reopening and checking all recorded text / marks.
            try:
                check = verify_rendered_pdf(source, parent, data)
            except (ValueError, RuntimeError) as error:
                raise QualityError('최신 편집본 재검증 실패: ' + str(error)) from error
            selected['revalidated_after_edit'] = {'previous_sha256': data['pdf_sha256'],
                                                   'current_sha256': actual['sha256'], 'rendering': check}
        selected.update(pdf=actual, report=artifact(report_path),
                        recording_sha256s=ids, prior_notes=data['notes'],
                        prior_panels=data.get('preserved_panels', []) + [
                            {'page': int(n), **entry} for n, entry in data['expected'].items()])
        if not data.get('rendering', {}).get('passed'):
            raise QualityError('최신 편집본이 출력 검증을 통과하지 않았습니다.')
    validate_base(selected)
    atomic_json(checkpoint, selected)
    return selected


def validate_base(base):
    if artifact(base['pdf']['path']) != base['pdf']:
        raise QualityError('이전 편집본이 선택 후 변경되었습니다. 필기 보존을 중단했습니다.')
    if base['report'] and artifact(base['report']['path']) != base['report']:
        raise QualityError('이전 편집본 검증 기록이 변경되었습니다.')
    with fitz.open(base['pdf']['path']) as doc:
        for item in base['prior_panels']:
            page = doc[item['page'] - 1]
            box = fitz.Rect(item['box'])
            text = comparable_text(page.get_text(clip=box))
            if not page.rect.contains(box) or any(comparable_text(s) not in text for s in item['text']):
                raise QualityError('이전 편집본의 필기 본문을 확인할 수 없습니다.')


def verify_preservation(base, destination, modifications=None):
    """Previous note panels retain both their text and exact rendered pixels."""
    validate_base(base)
    checks = []
    with fitz.open(base['pdf']['path']) as old, fitz.open(destination) as new:
        if len(old) != len(new):
            raise QualityError('누적 저장 중 기존 편집본의 페이지 수가 바뀌었습니다.')
        for item in base['prior_panels']:
            number, box = item['page'], fitz.Rect(item['box'])
            page = new[number - 1]
            text = comparable_text(page.get_text(clip=box))
            if any(comparable_text(s) not in text for s in item['text']):
                raise QualityError(f'{number}쪽 기존 필기가 누락되었습니다.')
            scale = min(1., (4_000_000 / max(box.width * box.height, 1)) ** .5)
            before = old[number - 1].get_pixmap(clip=box, matrix=fitz.Matrix(scale, scale), alpha=False)
            after = page.get_pixmap(clip=box, matrix=fitz.Matrix(scale, scale), alpha=False)
            if (before.width, before.height, before.samples) != (after.width, after.height, after.samples):
                raise QualityError(f'{number}쪽 기존 필기의 화면 표시가 변경되었습니다.')
            checks.append({'page': number, 'box': list(box), 'text_and_pixels_unchanged': True})
        # Protect the entire old canvas, including manual marks not mentioned in
        # our report. Only the explicitly recorded new slide marks may differ.
        for number in range(len(old)):
            box = old[number].rect
            scale = min(1., (4_000_000 / max(box.width * box.height, 1)) ** .5)
            before = old[number].get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False)
            after = new[number].get_pixmap(clip=box, matrix=fitz.Matrix(scale, scale),
                                          colorspace=fitz.csGRAY, alpha=False)
            if (before.width, before.height) != (after.width, after.height):
                raise QualityError(f'{number + 1}쪽 기존 페이지의 크기가 변경되었습니다.')
            prior_pixels, saved_pixels = bytearray(before.samples), bytearray(after.samples)
            for mark in (modifications or {}).get('locations', []):
                if mark['page'] != number + 1:
                    continue
                region = fitz.Rect(mark['rect']) + (-3, -3, 3, 4)
                region = region * fitz.Matrix(scale, scale)
                x0, x1 = max(0, math.floor(region.x0) - before.x), min(before.width, math.ceil(region.x1) - before.x)
                y0, y1 = max(0, math.floor(region.y0) - before.y), min(before.height, math.ceil(region.y1) - before.y)
                if x1 <= x0:
                    continue
                for y in range(y0, y1):
                    start, end = y * before.stride + x0, y * before.stride + x1
                    prior_pixels[start:end] = saved_pixels[start:end] = b'\0' * (end - start)
            if prior_pixels != saved_pixels:
                raise QualityError(f'{number + 1}쪽 기존 페이지가 변경되었습니다.')
    return {'passed': True, 'panels': checks, 'prior_notes': base['prior_notes']}


def check_latest_parent(source, base):
    editions = prior_editions(Path(source), base['current_recording'])
    latest = editions[0][1] if editions else None
    pinned = Path(base['report']['path']) if base['report'] else None
    if latest != pinned:
        raise QualityError('처리 중 더 최신 편집본이 저장되어 덮어쓰기 방지를 위해 완료를 보류했습니다.')
