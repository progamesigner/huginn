from typing import override

from lib.container import ContainerContract, ProviderContract

from .catalog import load_catalogs
from .events import (
    artifact_failure_notice,
    notice_body,
    public_notice_body,
    read_notice,
    render_notice_body,
)
from .rendering import render_help, render_label, render_notice, render_text

__all__ = (
    'NoticesProvider',
    'artifact_failure_notice',
    'notice_body',
    'public_notice_body',
    'read_notice',
    'render_help',
    'render_label',
    'render_notice',
    'render_notice_body',
    'render_text',
)


class NoticesProvider(ProviderContract):
    @override
    def __call__(self, container: ContainerContract) -> None:
        load_catalogs()
