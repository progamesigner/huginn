import json
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import ValidationError

from app.contracts.notices import Notice
from app.features.notices.catalog import (
    load_catalogs,
    parameter_names,
    validate_catalogs,
)
from app.features.notices.rendering import render_notice, render_text


def test_all_locales_have_the_same_codes_and_parameters() -> None:
    catalogs = load_catalogs()
    assert set(catalogs) == {'zh-TW', 'zh-CN', 'en', 'ja', 'ko'}
    reference = catalogs['en']
    assert reference
    for catalog in catalogs.values():
        assert set(catalog) == set(reference)
        assert isinstance(catalog, MappingProxyType)
        for code, template in catalog.items():
            assert parameter_names(template) == parameter_names(reference[code])


@pytest.mark.parametrize(
    'template',
    ['{user.name}', '{user[0]}', '{value!r}', '{value:>10}', '{}', '{', '{0}'],
)
def test_catalog_rejects_executable_or_positional_templates(template: str) -> None:
    with pytest.raises(ValueError, match='Catalog'):
        parameter_names(template)


def test_catalog_rejects_missing_codes_parameters_and_non_text() -> None:
    for bad in ({}, {'hello': 'Hello {other}'}, {'hello': 1}):
        with pytest.raises((ValueError, TypeError), match='Catalog'):
            validate_catalogs({'en': {'hello': 'Hello {name}'}, 'ja': bad})


@pytest.mark.parametrize('value', [['nested'], {'nested': 'object'}, float('inf')])
def test_notice_params_are_finite_scalars(value: object) -> None:
    with pytest.raises(ValidationError):
        Notice.model_validate({'code': 'test', 'params': {'value': value}})


def test_notice_values_are_not_interpreted_as_templates_or_markdown() -> None:
    text = '{value.__class__} **raw** <b>raw</b>'
    notice = Notice(code='run_notification', params={'text': text})
    assert render_notice(notice, 'zh-TW') == '[系統] ' + text
    with pytest.raises(ValueError, match='parameters'):
        render_notice(Notice(code='run_notification'), 'en')
    with pytest.raises(ValueError, match='Unknown'):
        render_notice(Notice(code='unknown'), 'en')


def test_expiry_timestamp_uses_the_resolved_zone() -> None:
    rendered = render_text(
        'command.invite_issued',
        {'target': 'web', 'code': 'ABCD', 'expires_at': '2026-07-01T00:00:00Z'},
        'en',
        'America/New_York',
    )
    assert '2026-06-30 20:00 EDT' in rendered
    assert 'web' in rendered
    assert 'ABCD' in rendered


def test_every_code_in_every_locale_matches_the_snapshot() -> None:
    values = {
        'expires_at': datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
        'next_at': datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
        'retry_at': datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
        'now': datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
    }
    actual = {}
    for locale, catalog in load_catalogs().items():
        actual[locale] = {
            code: render_text(
                code,
                {key: values.get(key, f'<{key}>') for key in parameter_names(text)},
                locale,
                'Asia/Taipei',
            )
            for code, text in catalog.items()
        }
    expected = json.loads(Path(__file__).with_name('catalog_snapshot.json').read_text())
    assert actual == expected


def test_help_localizes_builtins_and_keeps_scoped_descriptions_verbatim() -> None:
    from app.features.notices.rendering import render_help, render_label

    text = render_help(
        ('help', 'language'),
        (('report', 'External **description**'),),
        'zh-TW',
    )
    assert text == (
        '[系統] 可用指令：\n/help — 列出可用指令。\n/language — 查看或變更語言。'
        '\n/report — External **description**'
    )
    assert render_label('label.approve', 'zh-TW', chosen=True) == '✓ 核准'
    assert render_label('label.reject', 'ko', chosen=True) == '✓ 거부'


@pytest.mark.parametrize(
    ('locale', 'prefix'),
    [
        ('zh-TW', '[系統]'),
        ('zh-CN', '[系统]'),
        ('en', '[System]'),
        ('ja', '[システム]'),
        ('ko', '[시스템]'),
    ],
)
def test_each_locale_uses_its_system_prefix(locale: str, prefix: str) -> None:
    assert (
        render_notice(
            Notice(code='run_notification', params={'text': 'raw'}),
            locale,
        )
        == prefix + ' raw'
    )


def test_timestamp_params_require_an_explicit_offset() -> None:
    with pytest.raises(ValueError, match='time zone'):
        render_text(
            'runner_unavailable_until',
            {'retry_at': '2026-07-01T00:00:00'},
            'en',
        )


def test_timezone_confirmation_formats_now_in_the_requested_zone() -> None:
    text = render_notice(
        Notice(
            code='command.timezone_updated',
            params={
                'time_zone': 'Asia/Taipei',
                'now': '2026-12-17T06:00:00Z',
            },
        ),
        'en',
        'Asia/Taipei',
    )
    assert '2026-12-17 14:00 CST' in text
    assert '2026-12-17T06:00:00Z' not in text


def test_null_parameters_are_rejected_before_rendering() -> None:
    with pytest.raises(ValueError, match='null'):
        render_notice(Notice(code='run_failed', params={'kind': None}), 'zh-TW')


def test_cancel_confirmation_has_distinct_singular_and_plural_codes() -> None:
    assert render_text('command.run_cancelled', {}, 'en') == 'Cancelled 1 run.'
    assert (
        render_text('command.runs_cancelled', {'count': 2}, 'en') == 'Cancelled 2 runs.'
    )


def test_interaction_refusals_keep_actionable_reasons_in_every_locale() -> None:
    codes = (
        'link_required',
        'not_yours',
        'expired',
        'already_answered',
        'approval_button_required',
        'already_queued',
    )
    for locale in load_catalogs():
        messages = {render_text('callback.' + code, {}, locale) for code in codes}
        assert len(messages) == len(codes)
        assert render_text('callback.refused', {}, locale) not in messages


def test_korean_templates_do_not_attach_particles_to_dynamic_values() -> None:
    import re

    for code, template in load_catalogs()['ko'].items():
        assert not re.search(
            r'\}(?:이|가|은|는|을|를|으로|로|에서|에|의|\(으\)로)',
            template,
        ), code
        assert '하세요' not in template.removeprefix('안녕하세요.'), code


def test_chinese_and_japanese_continuation_prompts_use_the_reviewed_wording() -> None:
    assert '傳送者' in render_text('command.unidentified', {}, 'zh-TW')
    for code in ('turn_timeout', 'turn_exhausted'):
        assert '如果需要我繼續，請再告訴我。' in render_text(code, {}, 'zh-TW')
        assert '如需继续，请告诉我。' in render_text(code, {}, 'zh-CN')
        assert '続ける場合はお知らせください。' in render_text(code, {}, 'ja')
    assert render_text('turn_cancelled', {}, 'ja') == 'ご指示どおり停止しました。'
