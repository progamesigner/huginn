import re
from html.parser import HTMLParser
from typing import override
from urllib.parse import urljoin, urlsplit

_HIDDEN = frozenset(
    {
        'aside',
        'canvas',
        'footer',
        'iframe',
        'nav',
        'noscript',
        'script',
        'style',
        'svg',
        'template',
    },
)
_BLOCKS = frozenset(
    {
        'article',
        'blockquote',
        'br',
        'dd',
        'div',
        'dl',
        'dt',
        'figcaption',
        'figure',
        'header',
        'hr',
        'li',
        'main',
        'ol',
        'p',
        'pre',
        'section',
        'table',
        'td',
        'th',
        'tr',
        'ul',
    },
)
_HEADINGS = {f'h{level}': level for level in range(1, 7)}
_SPACES = re.compile(r'[ \t\r\f\v\n]+')
_GAPS = re.compile(r'\n{3,}')


class _Reader(HTMLParser):
    base: str
    parts: list[str]
    title: str
    hidden: int
    preformatted: int
    in_title: bool
    link: str | None
    label: list[str]

    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.parts = []
        self.title = ''
        self.hidden = 0
        self.preformatted = 0
        self.in_title = False
        self.link = None
        self.label = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN:
            self.hidden += 1
        elif tag == 'title':
            self.in_title = True
        elif self.hidden:
            return
        elif tag in _HEADINGS:
            self.parts.append(f'\n\n{"#" * _HEADINGS[tag]} ')
        elif tag == 'li':
            self.parts.append('\n- ')
        elif tag in _BLOCKS:
            self.parts.append('\n\n' if tag != 'br' else '\n')
            if tag == 'pre':
                self.preformatted += 1
        elif tag == 'a':
            self.link = _absolute(self.base, dict(attrs).get('href'))
            self.label = []

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag == 'title':
            self.in_title = False
        elif self.hidden or tag == 'li':
            return
        elif tag in _HEADINGS or tag in _BLOCKS:
            if tag == 'pre':
                self.preformatted = max(0, self.preformatted - 1)
            self.parts.append('\n\n')
        elif tag == 'a' and self.link is not None:
            text = _SPACES.sub(' ', ''.join(self.label)).strip()
            self.parts.append(f'[{text}]({self.link})' if text else '')
            self.link = None

    @override
    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        elif self.hidden:
            return
        elif self.link is not None:
            self.label.append(data)
        elif self.preformatted:
            self.parts.append(data)
        else:
            text = _SPACES.sub(' ', data)
            at_line_start = not self.parts or self.parts[-1].endswith(('\n', '- '))
            self.parts.append(text.lstrip() if at_line_start else text)


def _absolute(base: str, href: str | None) -> str | None:
    if not href or href.startswith('#'):
        return None
    target = urljoin(base, href)
    return target if urlsplit(target).scheme in {'http', 'https'} else None


def html_to_text(html: str, base: str) -> tuple[str, str]:
    """Return the page title and its readable text, links kept as markdown."""
    reader = _Reader(base)
    reader.feed(html)
    reader.close()
    lines = (line.rstrip() for line in ''.join(reader.parts).split('\n'))
    text = _GAPS.sub('\n\n', '\n'.join(lines)).strip()
    return _SPACES.sub(' ', reader.title).strip(), text
