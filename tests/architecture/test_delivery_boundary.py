import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_visible_telegram_operations_stay_inside_delivery_transport() -> None:
    operations = {
        'send_message',
        'send_long_message',
        'edit_message_text',
        'replace_message',
        'delete_message',
        'set_message_reaction',
        'send_artifact',
        'edit_reply_markup',
        'mark_decision',
        'send_message_draft',
    }
    allowed = {
        Path('app/exts/telegram/delivery.py'),
        Path('app/features/channels/telegram/outbox.py'),
    }
    violations = []
    for path in (ROOT / 'app').rglob('*.py'):
        if path.relative_to(ROOT) in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func,
                ast.Attribute,
            ):
                continue
            receiver = ast.unparse(node.func.value)
            if node.func.attr in operations and (
                receiver.endswith('.client') or receiver == 'client'
            ):
                violations.append(
                    f'{path.relative_to(ROOT)}:{node.lineno} {node.func.attr}',
                )
    assert violations == []


def test_runtime_does_not_reference_legacy_mapping_or_owner_tables() -> None:
    violations = []
    for path in (ROOT / 'app').rglob('*.py'):
        if path.name == 'sqlalchemy.py':
            continue
        source = path.read_text()
        for marker in (
            'ConversationAnchorRecord',
            'OwnedMessageRecord',
            'conversation_anchor',
            'message_owner',
            'sendMessageDraft',
        ):
            if marker in source:
                violations.append(f'{path.relative_to(ROOT)}: {marker}')
    assert violations == []


def test_visible_wire_methods_exist_only_in_delivery_transport() -> None:
    visible = {
        'sendMessage',
        'editMessageText',
        'editMessageReplyMarkup',
        'deleteMessage',
        'setMessageReaction',
        'sendPhoto',
        'sendAudio',
        'sendDocument',
        'sendVideo',
        'sendVoice',
        'sendMessageDraft',
    }
    violations = []
    for path in (ROOT / 'app').rglob('*.py'):
        if path.relative_to(ROOT) == Path('app/exts/telegram/delivery.py'):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in visible
            ):
                violations.append(
                    f'{path.relative_to(ROOT)}:{node.lineno} {node.value}',
                )
    assert violations == []


def test_ownership_repository_never_updates_committed_events() -> None:
    path = ROOT / 'app/features/conversations/repositories/ownership.py'
    writes = [
        ast.unparse(node)
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and target.attr in {'body', 'api_key'}
            for target in node.targets
        )
    ]
    assert not writes
