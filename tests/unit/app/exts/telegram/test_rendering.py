import pytest

from app.contracts.channels import ContentBlock
from app.exts.telegram.rendering import render_message
from app.exts.telegram.types import MessageEntity


@pytest.mark.parametrize(
    ('block', 'text', 'entities'),
    [
        (
            ContentBlock(
                kind='callout',
                tone='warning',
                title='*Heads*',
                body='**plain** <&>',
            ),
            '⚠️ *Heads*\n**plain** <&>',
            (
                MessageEntity(type='bold', offset=3, length=7),
                MessageEntity(type='blockquote', offset=0, length=24),
            ),
        ),
        (
            ContentBlock(kind='code', language='python', body='x = "<&>"'),
            'x = "<&>"',
            (MessageEntity(type='pre', offset=0, length=9, language='python'),),
        ),
        (
            ContentBlock(kind='diff', body='-old\n+new'),
            '-old\n+new',
            (MessageEntity(type='pre', offset=0, length=9, language='diff'),),
        ),
        (
            ContentBlock(kind='spoiler', body='**plain** <&>'),
            '**plain** <&>',
            (MessageEntity(type='spoiler', offset=0, length=13),),
        ),
        (
            ContentBlock(kind='kv_list', title='Status', items=(('*Key*', '`value`'),)),
            'Status\n*Key*: `value`',
            (
                MessageEntity(type='bold', offset=0, length=6),
                MessageEntity(type='bold', offset=7, length=6),
            ),
        ),
        (
            ContentBlock(
                kind='table',
                title='Table',
                headers=('A', 'BB'),
                rows=(('x', 'y'),),
            ),
            'Table\nA | BB\n--+---\nx | y',
            (
                MessageEntity(type='bold', offset=0, length=5),
                MessageEntity(type='pre', offset=6, length=19),
            ),
        ),
        (
            ContentBlock(kind='custom', title='*Title*', body='**body**'),
            '***Title***\n**body**',
            (),
        ),
        (
            ContentBlock(kind='custom', fallback_markdown='**literal** <&>'),
            '**literal** <&>',
            (),
        ),
    ],
)
def test_other_blocks_preserve_their_text_and_formatting(
    block: ContentBlock,
    text: str,
    entities: tuple[MessageEntity, ...],
) -> None:
    assert render_message('', (block,)) == (text, entities)


def test_collapsible_body_renders_markdown_lists_and_fenced_code() -> None:
    text, entities = render_message(
        '',
        (
            ContentBlock(
                kind='collapsible',
                title='Title',
                body='- **item**\n\n```python\nx = 1\n```',
            ),
        ),
    )

    assert text.startswith('Title\n')
    assert '**' not in text
    assert '```' not in text
    assert any(entity.type == 'bold' and entity.length == 4 for entity in entities)
    assert any(
        entity.type == 'pre' and entity.language == 'python' for entity in entities
    )
    assert entities[0] == MessageEntity(
        type='expandable_blockquote',
        offset=0,
        length=len(text),
    )
