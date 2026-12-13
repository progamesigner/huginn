from collections.abc import Sequence
from html.parser import HTMLParser
from typing import override

from telegramify_markdown import utf16_len

from app.contracts.channels import ContentBlock
from app.core.rendering import render_block_telegram_html

from .types import MessageEntity, render


class _BlockHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text = ''
        self.entities = list[MessageEntity]()
        self.opened = list[tuple[str, MessageEntity]]()

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        kinds = {
            'b': 'bold',
            'pre': 'pre',
            'code': 'code',
            'tg-spoiler': 'spoiler',
            'blockquote': 'blockquote',
        }
        if tag == 'code' and self.opened and self.opened[-1][0] == 'pre':
            language = dict(attrs).get('class', '') or ''
            if language.startswith('language-'):
                opened_tag, entity = self.opened[-1]
                self.opened[-1] = (
                    opened_tag,
                    entity.model_copy(
                        update={'language': language.removeprefix('language-')},
                    ),
                )
            return
        if tag in kinds:
            self.opened.append(
                (
                    tag,
                    MessageEntity(
                        type=kinds[tag],
                        offset=utf16_len(self.text),
                        length=0,
                    ),
                ),
            )

    @override
    def handle_endtag(self, tag: str) -> None:
        if not self.opened or self.opened[-1][0] != tag:
            return
        _, entity = self.opened.pop()
        length = utf16_len(self.text) - entity.offset
        if length:
            self.entities.append(entity.model_copy(update={'length': length}))

    @override
    def handle_data(self, data: str) -> None:
        self.text += data


def render_message(
    markdown: str,
    blocks: Sequence[ContentBlock] = (),
) -> tuple[str, tuple[MessageEntity, ...]]:
    text, rendered = render(markdown)
    entities = list(rendered)
    for block in blocks:
        if block.kind == 'collapsible':
            body, body_entities = render(block.body)
            heading = f'{block.title}\n' if block.title else ''
            part = heading + body
            block_entities = list[MessageEntity]()
            if part:
                block_entities.append(
                    MessageEntity(
                        type='expandable_blockquote',
                        offset=0,
                        length=utf16_len(part),
                    ),
                )
            if block.title:
                block_entities.append(
                    MessageEntity(
                        type='bold',
                        offset=0,
                        length=utf16_len(block.title),
                    ),
                )
            block_entities.extend(
                entity.model_copy(
                    update={
                        'offset': entity.offset + utf16_len(heading),
                    },
                )
                for entity in body_entities
            )
        else:
            parser = _BlockHTMLParser()
            parser.feed(render_block_telegram_html(block))
            part, block_entities = parser.text, parser.entities
        if not part:
            continue
        if text:
            text += '\n\n'
        offset = utf16_len(text)
        entities.extend(
            entity.model_copy(update={'offset': entity.offset + offset})
            for entity in block_entities
        )
        text += part
    return text, tuple(entities)
