from pathlib import Path

import pytest
import yaml

from tests.unit.app.core.config.test_command import _VALID, invoke_cli
from tests.unit.lib.mcp.test_dynamic_security import credential_policy


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('origin', 'https://typo.example'),
        ('header', 'Host'),
        ('path_prefix', 'relative/path'),
        ('value', 'Bearer SENTINEL '),
        ('agents', []),
    ],
)
def test_operator_error_names_field_without_echoing_value(
    field: str,
    value: object,
    tmp_path: Path,
) -> None:
    data = credential_policy().model_dump(mode='json')
    data['credentials']['token']['value'] = 'Bearer SENTINEL'
    data['credentials']['token'][field] = value
    path = tmp_path / 'policy.yaml'
    path.write_text(_VALID + '\n' + yaml.safe_dump({'dynamic_mcp': data}))
    result = invoke_cli(['config', 'validate', str(path)])
    assert result.exit_code == 1
    assert f'dynamic_mcp.credentials.token.{field}' in result.output
    assert 'SENTINEL' not in result.output


def test_invalid_host_names_field_without_echoing_value(tmp_path: Path) -> None:
    data = credential_policy().model_dump(mode='json')
    data['hosts'] = {'UPPER_SENTINEL': {}}
    path = tmp_path / 'policy.yaml'
    path.write_text(_VALID + '\n' + yaml.safe_dump({'dynamic_mcp': data}))
    result = invoke_cli(['config', 'validate', str(path)])
    assert result.exit_code == 1
    assert 'dynamic_mcp.hosts:' in result.output
    assert 'SENTINEL' not in result.output
