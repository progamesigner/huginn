import json
import unicodedata
from collections.abc import Sequence

from pydantic import JsonValue

from app.features.interactions.entities import MARK

TITLE = f'{MARK} Huginn approval request'
# NOTE: a chat message holds about this much; a longer call is refused, never cut
LIMIT = 3500

_HIDDEN = frozenset({'Cc', 'Cf', 'Co', 'Cn', 'Cs', 'Zl', 'Zp', 'Zs'})
# NOTE: Unicode's Default_Ignorable ranges and the blank braille cell; none of them shows
_IGNORABLE = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def visible(text: str) -> str:
    """Spell out characters that can hide, reorder or pass for a space."""
    return ''.join(
        json.dumps(char)[1:-1] if _invisible(char) else char for char in text
    )


def _invisible(char: str) -> bool:
    if char == ' ':
        return False
    return unicodedata.category(char) in _HIDDEN or any(
        low <= ord(char) <= high for low, high in _IGNORABLE
    )


def render(
    fields: Sequence[tuple[str, str]],
    label: str,
    body: JsonValue,
    *,
    ascii_only: bool = False,
) -> str | None:
    """The card of one request, or None when it does not fit in a message."""
    encoded = json.dumps(
        body,
        sort_keys=True,
        ensure_ascii=ascii_only,
        allow_nan=False,
    )
    return render_lines(fields, label, (encoded,))


def render_lines(
    fields: Sequence[tuple[str, str]],
    label: str,
    body: Sequence[str],
) -> str | None:
    """A card whose body is already laid out line by line."""
    # NOTE: every line sits in one fence, so markdown cannot restyle a name or a value
    head = [f'{name}: {visible(value)}' for name, value in fields]
    text = '\n'.join(
        (TITLE, '```', *head, f'{label}:', *map(visible, body), '```'),
    )
    return text if len(text.encode()) <= LIMIT else None
