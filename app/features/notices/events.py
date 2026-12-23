from collections.abc import Mapping
from functools import cache

from pydantic import JsonValue

from app.contracts.notices import Notice

from .catalog import load_catalogs, parameter_names
from .rendering import render_help, render_notice


def notice_body(notice: Notice) -> dict[str, JsonValue]:
    render_notice(notice, 'en')
    return _body(notice)


def _body(notice: Notice) -> dict[str, JsonValue]:
    body = dict[str, JsonValue](
        code=notice.code,
        params=dict[str, JsonValue](notice.params),
    )
    if notice.lines:
        body['lines'] = [_body(line) for line in notice.lines]
    return body


def read_notice(body: Mapping[str, JsonValue], *, validate: bool = True) -> Notice:
    if 'text' in body:
        raise ValueError('New notices must not contain text')
    notice = Notice.model_validate(
        {
            'code': body.get('code'),
            'params': body.get('params', {}),
            'lines': body.get('lines', []),
        },
        # NOTE: stored JSON has lists where the notice has tuples
        strict=False,
    )
    if validate:
        notice_body(notice)
    return notice


def artifact_failure_notice(
    name: str | None,
    blob: str | None,
    *,
    too_large: bool,
) -> Notice:
    params = {'name': name or ''}
    if blob is not None:
        params['url'] = '/v1/blobs/' + blob
    code = (
        ('artifact_too_large' if blob else 'artifact_too_large_no_url')
        if too_large
        else ('artifact_refused_url' if blob else 'artifact_refused')
    )
    return Notice(code=code, params=params)


def render_notice_body(
    body: Mapping[str, JsonValue],
    locale: str,
    time_zone: str = 'UTC',
) -> str:
    notice = read_notice(body, validate=False)
    delivery = body.get('delivery')
    help_menu = delivery.get('help') if isinstance(delivery, dict) else None
    if notice.code == 'command.help_heading' and isinstance(help_menu, dict):
        render_notice(notice, 'en')
        builtins, scoped = help_menu.get('builtins'), help_menu.get('scoped')
        if (
            not isinstance(builtins, list)
            or not all(isinstance(item, str) for item in builtins)
            or not isinstance(scoped, list)
        ):
            raise ValueError('Invalid help metadata')
        lines = []
        for item in scoped:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not all(isinstance(value, str) for value in item)
            ):
                raise ValueError('Invalid scoped help metadata')
            lines.append((str(item[0]), str(item[1])))
        return render_help(
            tuple(str(item) for item in builtins),
            lines,
            locale,
            time_zone,
            hint=help_menu.get('hint') is True,
        )
    return render_notice(notice, locale, time_zone)


_PRIVATE_PARAMS = {
    'command.invite_issued': frozenset({'code'}),
}


@cache
def _public_params(code: str) -> tuple[str, ...]:
    template = load_catalogs()['en'].get(code)
    if template is None:
        return ()
    excluded = _PRIVATE_PARAMS.get(code, frozenset())
    return tuple(sorted(parameter_names(template) - excluded))


def public_notice_body(body: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    code = body.get('code')
    if not isinstance(code, str) or code not in load_catalogs()['en']:
        return {'code': 'legacy_notice', 'params': {}}
    params = body.get('params')
    lines = body.get('lines')
    public = dict[str, JsonValue](
        code=code,
        params={
            key: value
            for key in _public_params(code)
            if isinstance(params, dict)
            and key in params
            and (
                isinstance(value := params[key], (str, int, float, bool))
                or value is None
            )
        },
    )
    if isinstance(lines, list) and lines:
        public['lines'] = [
            public_notice_body(line) for line in lines if isinstance(line, dict)
        ]
    return public
