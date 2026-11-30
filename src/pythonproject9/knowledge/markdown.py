import re
from collections.abc import Iterator


_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_TOKEN = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_QUERY_FILLER = re.compile(r"请问|帮我|麻烦|看看|如何|怎么|排查|检查|当前|一下")
CHUNK_CHARS = 400


def search_terms(text: str) -> Iterator[str]:
    for term in _TOKEN.findall(text.lower()):
        if len(term) > 1 and "\u3400" <= term[0] <= "\u9fff":
            # SQLite's default tokenizer otherwise sees adjacent Chinese characters as a single token.
            yield from (term[index:index + 2] for index in range(len(term) - 1))
        else:
            yield term[:64]


def keyword_query(text: str) -> str:
    terms = list(dict.fromkeys(search_terms(_QUERY_FILLER.sub(" ", text))))[:48]
    return " OR ".join(f'"{term}"' for term in terms)


def _chunk_body(lines: list[str]) -> Iterator[str]:
    remaining = "\n".join(lines).strip()
    while len(remaining) > CHUNK_CHARS:
        stop = remaining.rfind("\n", CHUNK_CHARS // 2, CHUNK_CHARS + 1)
        if stop == -1:
            stop = CHUNK_CHARS
        yield remaining[:stop].strip()
        remaining = remaining[stop:].strip()
    if remaining:
        yield remaining


def markdown_chunks(text: str) -> Iterator[tuple[str, str]]:
    headings: list[tuple[int, str]] = []
    lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if marker:
            delimiter, rest = marker.groups()
            if not fence:
                fence = delimiter
            elif delimiter.startswith(fence) and not rest.strip():
                fence = ""
            lines.append(line)
            # Fenced code may contain Markdown-looking headings. Keep those in the current section.
            continue
        heading = _HEADING.match(line) if not fence else None
        if heading is None:
            lines.append(line)
            continue
        section = " / ".join(name for _, name in headings) or "正文"
        yield from ((section, body) for body in _chunk_body(lines))
        lines.clear()
        level, name = heading.groups()
        while headings and headings[-1][0] >= len(level):
            headings.pop()
        headings.append((len(level), re.sub(r"[ \t]+#+$", "", name).strip()))
    section = " / ".join(name for _, name in headings) or "正文"
    yield from ((section, body) for body in _chunk_body(lines))
