import re

_HANDLE = re.compile(r'[a-z0-9._-]{1,64}')
_SCOPE = re.compile(r'[A-Za-z0-9._-]{1,64}')
# NOTE: same shapes as binding.<service>.<key> in config and the bound-value check at turn time
_BINDING_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
_BINDING_VALUE = re.compile(r'[A-Za-z0-9._:-]{1,256}')
_RESERVED = frozenset({'default', 'shared', 'admin', 'system', 'root', 'anonymous'})


def normalize_handle(value: str) -> str:
    normalized = value.strip().lower()
    if not _HANDLE.fullmatch(normalized) or normalized in {'.', '..'}:
        raise ValueError(
            'handle must contain 1 to 64 lowercase letters, digits, ., _ or -',
        )
    return normalized


def validate_scope(value: str) -> str:
    if not _SCOPE.fullmatch(value) or value in {'.', '..'}:
        raise ValueError('invalid memory scope')
    return value


def registration_handle(value: str) -> str:
    handle = normalize_handle(value)
    if handle in _RESERVED:
        raise ValueError('that name is reserved')
    validate_scope(handle)
    return handle


def validate_binding(service: str, scope_key: str, scope_value: str) -> None:
    if not _BINDING_NAME.fullmatch(service):
        raise ValueError('service must be lowercase letters, digits, _ or -')
    if not _BINDING_NAME.fullmatch(scope_key):
        raise ValueError('key must be lowercase letters, digits, _ or -')
    if not _BINDING_VALUE.fullmatch(scope_value):
        raise ValueError('value must be 1 to 256 letters, digits, ., _, : or -')
    if service == 'muninn' and scope_key == 'user':
        validate_scope(scope_value)
