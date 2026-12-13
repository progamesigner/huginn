import pytest

from app.features.identities.validation import registration_handle, validate_binding


@pytest.mark.parametrize(
    'value',
    [
        '.',
        '..',
        '../person',
        'a/b',
        'a\\b',
        'a:b',
        '',
        'a' * 65,
        'default',
        'shared',
        'admin',
        'system',
        'root',
        'anonymous',
    ],
)
def test_registration_rejects_unsafe_and_reserved_names(value: str) -> None:
    with pytest.raises(ValueError, match=r'handle|reserved|scope'):
        registration_handle(value)


@pytest.mark.parametrize(
    'value',
    ['a', 'person.name', 'person-name', 'person_name', 'a' * 64],
)
def test_registration_accepts_safe_readable_handles(value: str) -> None:
    assert registration_handle(value) == value


@pytest.mark.parametrize(
    ('service', 'key', 'value'),
    [
        ('gna', 'identity', 'u:42'),
        ('muninn', 'user', 'Alice.Notes'),
        ('team-tools', 'scope_1', 'x' * 256),
    ],
)
def test_binding_accepts_values_turns_can_bind(
    service: str,
    key: str,
    value: str,
) -> None:
    validate_binding(service, key, value)


@pytest.mark.parametrize(
    ('service', 'key', 'value'),
    [
        ('', 'identity', 'a'),
        ('-gna', 'identity', 'a'),
        ('gna', 'id.entity', 'a'),
        ('gna', 'identity', ''),
        ('gna', 'identity', 'a/b'),
        ('muninn', 'user', '..'),
    ],
)
def test_binding_rejects_values_turns_would_drop(
    service: str,
    key: str,
    value: str,
) -> None:
    with pytest.raises(ValueError, match=r'must be|invalid memory scope'):
        validate_binding(service, key, value)
