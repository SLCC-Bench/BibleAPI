"""Separate imported Psalm superscriptions from the verse body."""
import re

PSALM_BOOK = re.compile(r"^(?:(?:the book of\s+)?psalms?|Mga\s+Awit)$", re.I)
HEADING_START = re.compile(r"^(?:Awit ni\b|For the choir director\b|(?:A )?(?:Psalm|Song|Prayer|Maskil|Mikhtam|Shiggaion)\b)", re.I)


def strip_import_annotations(text):
    """Remove source verse numbers and footnotes before stripping markup."""
    return re.sub(r'<(n|f)\b[^>]*>.*?</\1\s*>', '', str(text or ''), flags=re.I | re.S)


def is_psalm_start(book, verse):
    return bool(PSALM_BOOK.fullmatch(str(book or "").strip())) and str(verse) == "1"


def split_psalm_heading(text, book=None, verse=None):
    if not is_psalm_start(book, verse):
        return text, None
    original = str(text or "")
    headings = []
    remaining = original
    while True:
        candidate = re.sub(r"^(?:\s*<(?:pb\s*/|t)>)\s*", "", remaining, flags=re.I)
        # A source can have several consecutive paragraph/text wrappers.
        while candidate != remaining and re.match(r"^\s*<(?:pb\s*/|t)>", candidate, re.I):
            candidate = re.sub(r"^\s*<(?:pb\s*/|t)>\s*", "", candidate, flags=re.I)
        match = re.match(r"^<e\b[^>]*>(.*?)</e>\s*", candidate, re.I | re.S)
        if not match:
            match = re.match(r"^\(([^()]*)\)\s*", candidate)
        if not match:
            # Older API builds have already removed the heading tags. Limit
            # recovery to a recognized introductory sentence at Psalm verse 1.
            match = re.match(r"^((?:Awit ni|For the choir director|(?:A )?(?:Psalm|Song|Prayer|Maskil|Mikhtam|Shiggaion))\b[^.<>]{0,300}\.)\s+", candidate, re.I)
        if not match:
            break
        heading = re.sub(r"<S>\d+</S>|<[^>]+>", "", match.group(1), flags=re.I).strip()
        if not HEADING_START.match(re.sub(r"[\[\]]", "", heading)):
            break
        headings.append(heading)
        remaining = candidate[match.end():]
    if headings and re.sub(r"<[^>]+>", "", remaining).strip():
        return remaining.strip(), " ".join(headings)
    return text, None
