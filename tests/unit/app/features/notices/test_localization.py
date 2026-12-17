import pytest
from pydantic import ValidationError

from app.core.history import resolve_time_zone
from app.core.localization import normalize_locale, resolve_locale, validate_time_zone
from app.features.agents.config import DefaultsConfig


@pytest.mark.parametrize(
    ('tag', 'locale'),
    [
        ('zh-Hant', 'zh-TW'),
        ('zh-TW', 'zh-TW'),
        ('zh-hk', 'zh-TW'),
        ('zh-MO', 'zh-TW'),
        ('zh-Hant-HK', 'zh-TW'),
        ('zh', 'zh-CN'),
        ('zh-Hans', 'zh-CN'),
        ('zh-CN', 'zh-CN'),
        ('zh-sg', 'zh-CN'),
        ('en-US', 'en'),
        ('ja-JP', 'ja'),
        ('ko_KR', 'ko'),
        ('fr', 'en'),
    ],
)
def test_telegram_language_mapping(tag: str, locale: str) -> None:
    assert resolve_locale(None, tag, 'ja') == locale


def test_locale_resolution_obeys_override_and_unsupported_tag_rules() -> None:
    assert resolve_locale('ko', 'zh-Hant', 'ja') == 'ko'
    assert resolve_locale(None, None, 'ja') == 'ja'
    assert resolve_locale(None, '', None) == 'en'
    assert resolve_locale(None, 'de', 'zh-TW') == 'en'
    assert normalize_locale('ZH-tw') == 'zh-TW'
    with pytest.raises(ValueError, match='locale'):
        normalize_locale('fr')


def test_zone_resolution_skips_invalid_legacy_values_before_using_utc() -> None:
    assert resolve_time_zone(None, 'Asia/Taipei').key == 'Asia/Taipei'
    assert resolve_time_zone('Invalid/Legacy', 'Asia/Taipei').key == 'Asia/Taipei'
    assert resolve_time_zone('Asia/Tokyo', 'Asia/Taipei').key == 'Asia/Tokyo'
    assert resolve_time_zone('Invalid/Legacy', 'Invalid/Default').key == 'UTC'


@pytest.mark.parametrize('zone', ['UTC', 'Asia/Taipei', 'EST', 'Etc/GMT+8'])
def test_iana_aliases_are_accepted(zone: str) -> None:
    assert validate_time_zone(zone) == zone


@pytest.mark.parametrize('zone', ['+08:00', '/etc/passwd', '../UTC', 'Invalid/Zone'])
def test_invalid_zone_is_rejected(zone: str) -> None:
    with pytest.raises(ValueError, match='IANA'):
        validate_time_zone(zone)


def test_defaults_validate_and_normalize_settings_without_changing_omission() -> None:
    defaults = DefaultsConfig.model_validate(
        {'locale': 'zh-tw', 'time_zone': 'Asia/Taipei'},
    )
    assert defaults.locale == 'zh-TW'
    assert defaults.time_zone == 'Asia/Taipei'
    assert DefaultsConfig().locale is None
    assert DefaultsConfig().time_zone is None
    for values in ({'locale': 'fr'}, {'time_zone': '+08:00'}):
        with pytest.raises(ValidationError):
            DefaultsConfig.model_validate(values)


def test_default_settings_callback_and_direct_session_fallback() -> None:
    from app.core.localization import localization_defaults

    assert localization_defaults({}) == ('en', 'UTC')
    assert localization_defaults(
        {
            'localization_defaults': lambda: ('zh-TW', 'Asia/Taipei'),
        },
    ) == ('zh-TW', 'Asia/Taipei')


@pytest.mark.parametrize('configured', [False, True])
def test_missing_config_defaults_use_en_and_utc(configured: bool) -> None:
    from app.core.config.registry import HuginnConfig
    from app.core.localization import config_localization_defaults

    config = HuginnConfig(sections={}) if configured else None
    assert config_localization_defaults(config) == ('en', 'UTC')


def test_registered_localization_defaults_are_resolved_without_affecting_other_sections() -> (
    None
):
    from app.core.config.registry import HuginnConfig
    from app.core.localization import config_localization_defaults

    assert config_localization_defaults(
        HuginnConfig(
            sections={
                'defaults': DefaultsConfig(locale='zh-TW', time_zone='Asia/Taipei'),
            },
        ),
    ) == ('zh-TW', 'Asia/Taipei')
