from __future__ import annotations
from pathlib import Path
from datetime import datetime, timedelta
import re
import unicodedata
import json
import os
import pymupdf as fitz


WEEK = re.compile(r'(?:week|w)[ _-]*0*(\d{1,2})|0*(\d{1,2})\s*주차', re.I)
GENERATED = re.compile(r'(?:^|[ _.-])(?:annotated|lecture[ _-]notes|주석|필기)(?=$|[ _.(\d-])', re.I)


def course_folder(name, hints):
    def normalized_name(text):
        return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())

    aliases = {normalized_name(hint) for hint in hints}
    # Older timetable files used a shortened alias for this course's folder.
    if 'reinforcement' in aliases:
        aliases.add('reinforcementlearning')
    return normalized_name(name) in aliases - {''}


def course_week(source: Path, root: Path, subject: dict) -> Path | None:
    """Return the source's week folder only when both path components agree."""
    try:
        source = source.resolve(strict=True)
        parent_parts = source.parent.relative_to(root.resolve()).parts
    except (OSError, ValueError):
        return None
    if not source.is_file() or source.suffix.lower() != '.pdf' or GENERATED.search(source.stem):
        return None
    course_seen = False
    weeks = []
    for index, name in enumerate(parent_parts):
        if course_seen and (match := WEEK.fullmatch(unicodedata.normalize('NFKC', name))):
            if 1 <= int(match.group(1) or match.group(2)) <= 53:
                weeks.append(root.resolve().joinpath(*parent_parts[:index + 1]))
        if course_folder(name, subject.get('folder_hints', [])):
            course_seen = True
    return weeks[0] if len(weeks) == 1 else None


def words(s: str):
    return set(re.findall(r'[가-힣]{2,}|[a-zA-Z]{3,}',s.lower()))


def corroborated_text(earlier, current):
    """Keep earlier technical spellings only where both passes contain matching speech."""
    retained = []
    for segment in earlier:
        prior = words(segment['text'])
        overlap = ' '.join(item['text'] for item in current
                           if item['start_seconds'] < segment['end_seconds']
                           and item['end_seconds'] > segment['start_seconds'])
        common = len(prior & words(overlap))
        if common >= 12 and common / len(prior) >= .4:
            retained.append(segment['text'])
    return '\n'.join(retained)


def phrases(text):
    # Multiword English terminology remains useful for Korean speech over English slides.
    return {match.group(1) for match in re.finditer(
        r'(?=\b([a-z]{3,}\s+[a-z]{3,})\b)', ' '.join(text.casefold().split())
    )}


def pdf_text(path: Path, pages_limit=None, char_limit=65000, *, include_anchors=False) -> tuple[list[dict],str]:
    pages=[]
    with fitz.open(path) as doc:
        for i,page in enumerate(doc):
            if pages_limit is not None and i >= pages_limit:break
            content=page.get_text('text')
            item = {'page':i+1,'text':content[:4000]}
            if include_anchors:
                item['anchors'] = list(dict.fromkeys(span['text'].strip()
                    for block in page.get_text('dict')['blocks'] for line in block.get('lines', [])
                    for span in line['spans'] if span['bbox'][2] - span['bbox'][0] > .5
                    and 5 <= len(span['text'].strip()) <= 140))
            pages.append(item)
    return pages, '\n'.join(p['text'] for p in pages)[:char_limit]


def candidates(folder:Path, subject:dict, recorded:datetime, limit=60) -> list[dict]:
    if not folder.exists():return []
    hints = [h.casefold() for h in subject.get('folder_hints', []) if h.strip()]
    max_age=timedelta(days=120)
    # Optional exact download times; NTFS creation time is only a download-time proxy.
    catalog_path = folder / 'download_times.json'
    catalog = json.loads(catalog_path.read_text(encoding='utf-8-sig')) if catalog_path.exists() else {}
    result=[]
    for path in folder.rglob('*.pdf'):
        if course_week(path, folder, subject) is None:
            continue
        try:
            st=path.stat()
        except OSError:continue
        relative = path.relative_to(folder).as_posix()
        if relative in catalog:
            local_dt = datetime.fromisoformat(catalog[relative].replace('Z', '+00:00'))
            if local_dt.tzinfo is None:
                raise ValueError(f'download_times.json 시각에 시간대가 없습니다: {relative}')
            local_dt = local_dt.astimezone(recorded.tzinfo)
            time_source = 'download_catalog'
        else:
            created = getattr(st, 'st_birthtime', st.st_ctime if os.name == 'nt' else st.st_mtime)
            local_dt = datetime.fromtimestamp(created, tz=recorded.tzinfo)
            time_source = 'windows_creation_proxy' if os.name == 'nt' else 'filesystem_time_proxy'
        offset=(recorded-local_dt).total_seconds()/86400
        # Students often download slides after pressing Record. Keep that lecture day,
        # while excluding materials first obtained on a later date.
        if offset > max_age.days or local_dt.date() > recorded.date():continue
        name = path.stem.casefold()
        name_hit = any(
            h in name if len(h) >= 4 else re.search(rf'(?<![\w]){re.escape(h)}(?=[^a-z]|$)', name)
            for h in hints
        )
        recency=1/(1+max(offset,0)/14)
        result.append({'path':path,'name_hit':name_hit,'recency':recency,
                       'downloaded_at':local_dt.isoformat(),'download_time_source':time_source,
                       'downloaded_after_recording_start': offset < 0, 'future_modified':False})
    result.sort(key=lambda x:x['downloaded_at'],reverse=True)
    return result[:limit]


def choose_pdf(folder:Path, subject:dict, recorded:datetime, transcript:str):
    """Select with transcript lexical overlap. Refuse ambiguous matches instead of annotating wrong PDF."""
    docs=candidates(folder,subject,recorded)
    if not docs:return None,[], 'no_candidates'
    w=words(transcript)
    spoken_phrases = phrases(transcript)
    results=[]
    for doc in docs[:25]:
        try:
            _,text=pdf_text(doc['path'])
        except Exception:continue
        tw=words(text)
        common=len(w & tw)
        lexical=common/max(12,min(len(w),len(tw)))
        shared_phrases = len(spoken_phrases & phrases(text))
        # Download recency is the prior; speech overlap is still mandatory corroboration.
        score=(lexical*.35)+(doc['recency']*.60)+(int(doc['name_hit'])*.05)
        results.append({'path':str(doc['path']),'score':round(score,4),'lexical':lexical,
                        'recency':doc['recency'],
                        'common_words':common,'shared_phrases':shared_phrases,
                        'future_modified':doc['future_modified'],
                        'downloaded_at':doc['downloaded_at'], 'download_time_source':doc['download_time_source']})
    results.sort(key=lambda x:x['score'],reverse=True)
    if not results:return None,[], 'unreadable'
    first=results[0]
    second=results[1] if len(results)>1 else None
    # Require some meaningful transcript-vs-slide match and enough lead over runner-up.
    if first['common_words'] < 7 or (first['lexical'] < .05 and first['shared_phrases'] < 2):
        return None,results,'weak_text_overlap'
    rival = max((item for item in results[1:] if item['common_words'] >= 7),
                key=lambda item: item['lexical'], default=None)
    if (second and first['score']-second['score'] < .025) or (
            rival and abs(first['recency'] - rival['recency']) < .025
            and first['lexical'] - rival['lexical'] < .02):
        return None,results,'ambiguous'
    return Path(first['path']),results,'selected'
