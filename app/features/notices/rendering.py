from collections.abc import Mapping, Sequence
from datetime import datetime

from app.contracts.notices import Notice, NoticeParam
from app.core.history import resolve_time_zone
from app.core.localization import resolve_locale

from .catalog import load_catalogs, parameter_names

_PREFIX = {
    'zh-TW': '[系統]',
    'zh-CN': '[系统]',
    'en': '[System]',
    'ja': '[システム]',
    'ko': '[시스템]',
}
_TIME_PARAMS = frozenset({'expires_at', 'next_at', 'retry_at', 'now'})


def render_text(
    code: str,
    params: Mapping[str, NoticeParam],
    locale: str,
    time_zone: str = 'UTC',
) -> str:
    catalog = load_catalogs()[resolve_locale(account_locale=locale)]
    if code not in catalog:
        raise ValueError('Unknown catalog code')
    template = catalog[code]
    if params.keys() != parameter_names(template):
        raise ValueError('Catalog parameters must match the template')
    if any(value is None for value in params.values()):
        raise ValueError('Catalog parameters must not be null')
    values = dict(params)
    if values.get('name') == '':
        values['name'] = catalog['artifact']
    for key in _TIME_PARAMS & values.keys():
        value = values[key]
        if not isinstance(value, str):
            raise TypeError('Timestamp parameters must be UTC ISO strings')
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError('Timestamp parameters must include a time zone')
        values[key] = parsed.astimezone(resolve_time_zone(time_zone)).strftime(
            '%Y-%m-%d %H:%M %Z',
        )
    return template.format_map(values)


def render_notice(notice: Notice, locale: str, time_zone: str = 'UTC') -> str:
    return (
        _PREFIX[resolve_locale(account_locale=locale)]
        + ' '
        + '\n'.join(
            render_text(line.code, line.params, locale, time_zone)
            for line in (notice, *notice.lines)
        )
    )


def render_help(
    builtins: Sequence[str],
    scoped: Sequence[tuple[str, str]],
    locale: str,
    time_zone: str = 'UTC',
    *,
    hint: bool = False,
) -> str:
    lines = [render_text('command.help_heading', {}, locale, time_zone)]
    lines.extend(
        f'/{name} — ' + render_text('menu.' + name, {}, locale, time_zone)
        for name in builtins
    )
    lines.extend(f'/{name} — {description}' for name, description in scoped)
    if hint:
        lines.append(render_text('command.menu_hint', {}, locale, time_zone))
    return _PREFIX[resolve_locale(account_locale=locale)] + ' ' + '\n'.join(lines)


def render_label(code: str, locale: str, *, chosen: bool = False) -> str:
    return ('✓ ' if chosen else '') + render_text(code, {}, locale)
