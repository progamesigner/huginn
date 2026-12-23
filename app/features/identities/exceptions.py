from typing import Literal


class IdentityLinkError(Exception):
    pass


class InvalidIdentityLinkError(IdentityLinkError):
    reason: str

    def __init__(self, reason: str) -> None:
        super().__init__('This link is invalid or expired. Ask for a new invite.')
        self.reason = reason


class IdentityLinkSecretError(IdentityLinkError):
    pass


class IdentitySettingsError(ValueError):
    def __init__(self, reason: Literal['unlinked', 'invalid_settings']) -> None:
        super().__init__(
            'link your account first'
            if reason == 'unlinked'
            else 'display name, locale or time zone is invalid',
        )
        self.reason = reason


class IdentityUnavailableError(LookupError):
    """A stored account cannot be read now, so nothing made with it may run."""
