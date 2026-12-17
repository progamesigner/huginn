from collections.abc import Mapping
from typing import Annotated, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BeforeValidator

from app.core.config.registry import HuginnConfig
from app.core.history import resolve_time_zone

LOCALES = ('zh-TW', 'zh-CN', 'en', 'ja', 'ko')
type Locale = Literal['zh-TW', 'zh-CN', 'en', 'ja', 'ko']


def normalize_locale(value: object) -> Locale:
    if isinstance(value, str):
        for locale in LOCALES:
            if value.lower() == locale.lower():
                return locale
    raise ValueError('locale must be zh-TW, zh-CN, en, ja or ko')


def validate_time_zone(value: object) -> str:
    if isinstance(value, str):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError('time_zone must be an IANA name') from error
        return value
    raise ValueError('time_zone must be an IANA name')


type LocaleSetting = Annotated[Locale, BeforeValidator(normalize_locale)]
type TimeZoneSetting = Annotated[str, BeforeValidator(validate_time_zone)]


def resolve_locale(
    account_locale: str | None = None,
    telegram_language_code: str | None = None,
    default_locale: str | None = None,
) -> Locale:
    if account_locale is not None:
        try:
            return normalize_locale(account_locale)
        except ValueError:
            pass
    if telegram_language_code:
        tag = telegram_language_code.lower().replace('_', '-')
        if any(
            tag == prefix or tag.startswith(prefix + '-')
            for prefix in (
                'zh-hant',
                'zh-tw',
                'zh-hk',
                'zh-mo',
            )
        ):
            return 'zh-TW'
        primary = tag.partition('-')[0]
        if primary == 'zh':
            return 'zh-CN'
        return cast(Locale, primary) if primary in ('en', 'ja', 'ko') else 'en'
    try:
        return normalize_locale(default_locale) if default_locale is not None else 'en'
    except ValueError:
        return 'en'


def localization_defaults(info: Mapping[str, object]) -> tuple[Locale, str]:
    resolver = info.get('localization_defaults')
    values = resolver() if callable(resolver) else None
    if isinstance(values, tuple) and len(values) == 2:
        locale, zone = values
        return (
            resolve_locale(default_locale=locale if isinstance(locale, str) else None),
            resolve_time_zone(None, zone if isinstance(zone, str) else None).key,
        )
    return 'en', 'UTC'


def config_localization_defaults(config: HuginnConfig | None) -> tuple[Locale, str]:
    defaults = config.sections.get('defaults') if config is not None else None
    locale = cast(object, getattr(defaults, 'locale', None))
    time_zone = cast(object, getattr(defaults, 'time_zone', None))
    return (
        resolve_locale(default_locale=locale if isinstance(locale, str) else None),
        resolve_time_zone(None, time_zone if isinstance(time_zone, str) else None).key,
    )
