from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from lib.egress.urls import checked_url
from lib.mcp.dynamic import DynamicMCPPolicy, merge, validate_policy
from tests.unit.lib.mcp.test_dynamic import policy
from tests.unit.lib.mcp.test_dynamic_security import credential_policy


@pytest.mark.parametrize(
    'path',
    ['/tenant-a/..;/tenant-b', '/tenant-a/..;x=1/tenant-b'],
)
def test_path_parameters_cannot_escape_credential_prefix(path: str) -> None:
    result = merge(
        [],
        {
            'mcpServers': {
                'notes': {'url': 'https://mcp.example' + path, 'credential': 'token'},
            },
        },
        policy=credential_policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert not result.dynamic


def test_oversized_document_does_not_validate_or_digest_every_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    original = DynamicMCPPolicy.digest.fget

    def digest(self: DynamicMCPPolicy) -> str:
        calls.append(1)
        return original(self)

    monkeypatch.setattr(DynamicMCPPolicy, 'digest', property(digest))
    result = merge(
        [],
        {
            'mcpServers': {
                f'notes{i}': {'url': 'https://mcp.example/mcp'} for i in range(10000)
            },
        },
        policy=policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert len(calls) <= 1
    assert len(result.rejected) <= 64


@pytest.mark.parametrize(
    'value',
    ['Bearer SENTINEL ', ' Bearer SENTINEL', 'Bearer SENTINELé'],
)
def test_credential_value_rejected_without_echoing_it(value: str) -> None:
    data = credential_policy().model_dump()
    data['credentials']['token']['value'] = value
    with pytest.raises(ValueError, match=r'header value|allowlist') as caught:
        validate_policy(DynamicMCPPolicy.model_validate(data), checked_url)
    assert 'SENTINEL' not in str(caught.value)


def test_bad_credential_origin_never_echoes_credential() -> None:
    data = credential_policy().model_dump()
    data['credentials']['token']['value'] = 'Bearer-0123456789-SENTINEL'
    data['credentials']['token']['origin'] = 'https://typo.example'
    with pytest.raises(ValueError, match=r'header value|allowlist') as caught:
        validate_policy(DynamicMCPPolicy.model_validate(data), checked_url)
    assert 'SENTINEL' not in str(caught.value)


def test_config_validate_never_echoes_bad_credential(tmp_path: Path) -> None:
    import yaml

    from tests.unit.app.core.config.test_command import _VALID, invoke_cli

    data = credential_policy().model_dump(mode='json')
    data['credentials']['token']['origin'] = 'https://typo.example'
    data['credentials']['token']['value'] = 'Bearer-0123456789-SENTINEL'
    path = tmp_path / 'config.yaml'
    path.write_text(_VALID + '\n' + yaml.safe_dump({'dynamic_mcp': data}))
    result = invoke_cli(['config', 'validate', str(path)])
    assert result.exit_code == 1
    assert 'SENTINEL' not in result.output


def test_missing_url_checker_is_an_error() -> None:
    with pytest.raises(TypeError, match='check_url'):
        # Calling via kwargs lets this test deliberately omit a required argument.
        cast(Callable[..., object], merge)(
            yaml=[],
            document={'mcpServers': {}},
            policy=policy(),
            agent='scout',
        )


def test_dynamic_manager_requires_url_checker() -> None:
    from lib.mcp import MCPManager
    from tests.helpers.logging import make_logger
    from tests.unit.lib.mcp.test_manager import _failing_connector

    with pytest.raises(ValueError, match='URL checker'):
        MCPManager(
            [],
            _failing_connector,
            logger=make_logger(),
            dynamic_policy=policy(),
        )
