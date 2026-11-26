"""Literal source anchors with PDF line wrapping removed only for comparison."""
from .page_notes import normalized


def anchor_key(text):
    return ''.join(normalized(text).split())


def anchor_matches(quote, text):
    return len(anchor_key(quote)) >= 3 and anchor_key(quote) in anchor_key(text)


def anchor_on_page(quote, page):
    if not anchor_matches(quote, page['text']):
        return False
    if 'anchors' not in page:
        return True
    return any(anchor_matches(quote, source) for source in page['anchors'])


def anchor_choices(pages):
    from itertools import zip_longest
    choices = []
    lines = [[line.strip() for line in page.get('anchors', page['text'].splitlines())
              if 5 <= len(line.strip()) <= 140] for page in pages]
    total = 0
    for row in zip_longest(*lines):
        for line in row:
            if line is None:
                continue
            line = line.strip()
            if 5 <= len(line) <= 140 and line not in choices:
                if len(choices) >= 240 or total + len(line) > 10000:
                    return choices + ['']
                choices.append(line)
                total += len(line)
    return choices + ['']
