import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def direct_system_text(source: str, *, commands: bool = False) -> list[int]:
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if (
            commands
            and isinstance(node, ast.Return)
            and (
                isinstance(node.value, ast.JoinedStr)
                or (
                    isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                )
            )
        ):
            offenders.append(node.lineno)
        if not isinstance(node, ast.Call):
            continue
        name = (
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else node.func.id
            if isinstance(node.func, ast.Name)
            else ''
        )
        if name in {'on_text', 'on_notice', 'publish'}:
            position = 2 if name == 'publish' else 0
            if len(node.args) > position:
                value = node.args[position]
                if isinstance(value, ast.JoinedStr) or (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and value.value.strip()
                ):
                    offenders.append(node.lineno)
        if name in {'answer_callback', 'ActionButton'}:
            keyword = 'text' if name == 'answer_callback' else 'label'
            position = 1 if name == 'answer_callback' else 0
            value = next(
                (item.value for item in node.keywords if item.arg == keyword),
                None,
            )
            if value is None and len(node.args) > position:
                value = node.args[position]
            if (
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and value.value.strip()
            ):
                offenders.append(node.lineno)
        if name == 'EventDraft':
            fields = {item.arg: item.value for item in node.keywords}
            kind, body = fields.get('kind'), fields.get('body')
            if (
                isinstance(kind, ast.Constant)
                and kind.value == 'notice'
                and isinstance(body, ast.Dict)
                and any(
                    isinstance(key, ast.Constant) and key.value == 'text'
                    for key in body.keys
                )
            ):
                offenders.append(node.lineno)
    return offenders


@pytest.mark.parametrize(
    'source',
    [
        "await reply.on_text('Stopped.')",
        "await reply.on_notice(f'Failed: {error}')",
        "await outbox.publish(channel, chat, 'System failure')",
        "EventDraft(kind='notice', body={'text': 'old'})",
        "await gateway.answer_callback(query, text='Answered.')",
        "await gateway.answer_callback(query, 'Answered.')",
        "ActionButton(label='Cancel', kind='decision', value='cancel')",
        "ActionButton('Cancel')",
    ],
)
def test_guard_rejects_direct_system_text(source: str) -> None:
    assert direct_system_text(source)
    assert direct_system_text("def command(): return 'Done.'", commands=True)


def test_writers_use_structured_notices_and_preserve_dynamic_agent_output() -> None:
    assert direct_system_text('await reply.on_text(answer)') == []
    assert direct_system_text("await gateway.answer_callback(query, text='')") == []
    assert direct_system_text('await gateway.answer_callback(query, text=answer)') == []
    assert direct_system_text('ActionButton(label=custom_label)') == []
    assert direct_system_text("ActionButton(label='')") == []
    assert direct_system_text("ActionButton(label=f'✓ {answer}')") == []
    assert (
        direct_system_text("ActionButton(label=render_label('label.cancel', 'en'))")
        == []
    )
    assert (
        direct_system_text("Notice(code='run_notification', params={'text': text})")
        == []
    )
    for path in (_ROOT / 'app/features').rglob('*.py'):
        relative = path.relative_to(_ROOT / 'app/features').as_posix()
        assert (
            direct_system_text(
                path.read_text(),
                commands=relative in {'channels/handlers.py', 'channels/registry.py'},
            )
            == []
        ), relative
    for path in (_ROOT / 'app').rglob('*.py'):
        assert '(answered on' not in path.read_text(), path
