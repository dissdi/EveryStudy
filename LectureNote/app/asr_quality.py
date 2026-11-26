"""Detect ASR loops, without pretending that fluency proves recognition accuracy."""
from collections import Counter
import re

from .page_notes import normalized


def repetition_reason(text):
    clean = normalized(text)
    if len(clean) < 120:
        return ''
    sentences = [s.strip() for s in re.split(r'[.!?。！？]+', clean) if len(s.strip()) >= 8]
    if sentences:
        repeated, count = Counter(sentences).most_common(1)[0]
        if count >= 6 and len(repeated) * count / len(clean) > .30:
            return f'동일 문장 {count}회 반복'
    tokens = clean.split()
    width = 10
    grams = Counter(tuple(tokens[i:i + width]) for i in range(len(tokens) - width + 1))
    if grams:
        _, count = grams.most_common(1)[0]
        if count >= 7 and count * width / max(1, len(tokens)) > .35:
            return f'긴 구절 {count}회 반복'
    return ''
