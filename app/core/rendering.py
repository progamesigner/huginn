from collections.abc import Sequence
from html import escape

from pydantic import JsonValue

from app.contracts.channels import (
    ActionButton,
    ChannelCapabilities,
    ContentBlock,
)

TELEGRAM_CAPABILITIES = ChannelCapabilities(
    inline_buttons=True,
    url_buttons=True,
    copy_buttons=True,
    collapsible_quotes=True,
    spoilers=True,
    reactions=True,
    silent_delivery=True,
    protect_content=True,
    max_buttons_per_row=3,
    max_message_length=4096,
)

_INFO_ICON = '\u2139\ufe0f'
_TONE_PREFIX = {
    'info': _INFO_ICON,
    'warning': '⚠️',
    'error': '❌',
    'success': '✅',
}

_SHORT_LABEL_MAX = 16


def _pack_group(
    buttons: Sequence[ActionButton],
    *,
    max_per_row: int,
    short_limit: int,
) -> list[list[ActionButton]]:
    rows = list[list[ActionButton]]()
    current = list[ActionButton]()
    for button in buttons:
        if len(button.label) > short_limit:
            if current:
                rows.append(current)
                current = []
            rows.append([button])
            continue
        current.append(button)
        if len(current) >= max_per_row:
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    return rows


def pack_buttons(
    actions: Sequence[ActionButton],
    *,
    max_per_row: int = 3,
    short_limit: int = _SHORT_LABEL_MAX,
) -> list[list[ActionButton]]:
    """Auto-pack semantic action buttons: decisions on top, links/copy below."""
    decisions = [action for action in actions if action.kind == 'decision']
    secondary = [action for action in actions if action.kind != 'decision']
    return [
        *_pack_group(decisions, max_per_row=max_per_row, short_limit=short_limit),
        *_pack_group(secondary, max_per_row=max_per_row, short_limit=short_limit),
    ]


def render_block_markdown(block: ContentBlock) -> str:
    """Render a semantic content block into platform-neutral Markdown fallback."""
    if block.fallback_markdown is not None:
        return block.fallback_markdown
    match block.kind:
        case 'collapsible':
            heading = f'**{block.title}**\n' if block.title else ''
            quoted = '\n'.join(f'> {line}' for line in block.body.splitlines())
            return f'{heading}{quoted}'
        case 'callout':
            icon = _TONE_PREFIX.get(block.tone or 'info', _INFO_ICON)
            heading = f'{icon} **{block.title}**\n' if block.title else f'{icon} '
            return f'{heading}{block.body}'
        case 'code' | 'diff':
            lang = block.language or ('diff' if block.kind == 'diff' else '')
            return f'```{lang}\n{block.body}\n```'
        case 'spoiler':
            return f'||{block.body}||'
        case 'kv_list':
            lines = [f'- **{key}**: {value}' for key, value in block.items]
            heading = f'**{block.title}**\n' if block.title else ''
            return heading + '\n'.join(lines)
        case 'table':
            lines = list[str]()
            if block.title:
                lines.append(f'**{block.title}**')
            if block.headers:
                lines.append('| ' + ' | '.join(block.headers) + ' |')
                lines.append('| ' + ' | '.join('---' for _ in block.headers) + ' |')
            for row in block.rows:
                lines.append('| ' + ' | '.join(row) + ' |')
            return '\n'.join(lines)
        case 'custom':
            heading = f'**{block.title}**\n' if block.title else ''
            return f'{heading}{block.body}'


def _render_table_text(block: ContentBlock) -> str:
    all_rows = ([block.headers] if block.headers else []) + list(block.rows)
    if not all_rows:
        return ''
    col_count = max(len(row) for row in all_rows)
    widths = [
        max((len(row[i]) for row in all_rows if i < len(row)), default=0)
        for i in range(col_count)
    ]
    formatted = list[str]()
    for index, row in enumerate(all_rows):
        cells = [
            (row[i] if i < len(row) else '').ljust(widths[i]) for i in range(col_count)
        ]
        formatted.append(' | '.join(cells).rstrip())
        if index == 0 and block.headers:
            formatted.append('-+-'.join('-' * width for width in widths))
    return '\n'.join(formatted)


def render_block_telegram_html(block: ContentBlock) -> str:
    """Render a semantic content block into Telegram HTML."""
    match block.kind:
        case 'collapsible':
            title = f'<b>{escape(block.title)}</b>\n' if block.title else ''
            return f'<blockquote expandable>{title}{escape(block.body)}</blockquote>'
        case 'callout':
            icon = _TONE_PREFIX.get(block.tone or 'info', _INFO_ICON)
            title = (
                f'{icon} <b>{escape(block.title)}</b>\n' if block.title else f'{icon} '
            )
            return f'<blockquote>{title}{escape(block.body)}</blockquote>'
        case 'code' | 'diff':
            lang = block.language or ('diff' if block.kind == 'diff' else '')
            attr = f' class="language-{escape(lang)}"' if lang else ''
            return f'<pre><code{attr}>{escape(block.body)}</code></pre>'
        case 'spoiler':
            return f'<tg-spoiler>{escape(block.body)}</tg-spoiler>'
        case 'kv_list':
            lines = [
                f'<b>{escape(key)}:</b> {escape(value)}' for key, value in block.items
            ]
            heading = f'<b>{escape(block.title)}</b>\n' if block.title else ''
            return heading + '\n'.join(lines)
        case 'table':
            heading = f'<b>{escape(block.title)}</b>\n' if block.title else ''
            return f'{heading}<pre>{escape(_render_table_text(block))}</pre>'
        case 'custom':
            return escape(render_block_markdown(block))


def render_telegram_html(text: str, blocks: Sequence[ContentBlock] = ()) -> str:
    """Combine main text and semantic blocks into Telegram HTML."""
    parts = [escape(text)] if text else []
    parts.extend(render_block_telegram_html(block) for block in blocks)
    return '\n\n'.join(part for part in parts if part)


def build_telegram_reply_markup(
    actions: Sequence[ActionButton],
    *,
    max_per_row: int = TELEGRAM_CAPABILITIES.max_buttons_per_row,
) -> dict[str, JsonValue] | None:
    """Convert semantic action buttons into a Telegram InlineKeyboardMarkup dict."""
    if not actions:
        return None
    keyboard = list[JsonValue]()
    for row in pack_buttons(actions, max_per_row=max_per_row):
        rendered_row = list[JsonValue]()
        for button in row:
            if button.kind == 'link':
                rendered_row.append({'text': button.label, 'url': button.value})
            elif button.kind == 'copy':
                rendered_row.append(
                    {'text': button.label, 'copy_text': {'text': button.value}},
                )
            else:
                rendered_row.append(
                    {'text': button.label, 'callback_data': button.value},
                )
        keyboard.append(rendered_row)
    return {'inline_keyboard': keyboard}
