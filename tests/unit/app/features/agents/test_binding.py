from app.contracts.runs import RunOrigin
from app.features.agents.config import BindingSource
from app.features.agents.entities import TurnScope, resolve_bindings


def scope(**changes: str | None) -> TurnScope:
    values = {
        'actor': 'user:1',
        'agent': 'assistant',
        'channel': 'support',
        'chat': '42',
        'account': '00000000-0000-0000-0000-000000000001',
        'handle': 'alice',
    }
    values.update(changes)
    return TurnScope(
        actor=str(values['actor'] or ''),
        agent=str(values['agent'] or ''),
        channel=str(values['channel'] or ''),
        chat=str(values['chat'] or ''),
        account=values['account'],
        handle=values['handle'],
        memory_scope=values.get('memory_scope'),
    )


def binding(source: BindingSource) -> dict[str, BindingSource]:
    return {'user': source}


def all_bindings() -> dict[str, BindingSource]:
    return {
        'account_arg': 'account',
        'actor_arg': 'actor',
        'agent_arg': 'agent',
        'channel_arg': 'channel',
        'chat_arg': 'chat',
        'handle_arg': 'handle',
    }


def test_plain_injection_is_unchanged() -> None:
    assert resolve_bindings({'agent': 'default'}, {}, scope()) == {
        'agent': 'default',
    }


def test_every_turn_binding_source_resolves() -> None:
    resolved = resolve_bindings(
        {},
        all_bindings(),
        scope(),
    )

    assert resolved == {
        'account_arg': '00000000-0000-0000-0000-000000000001',
        'actor_arg': 'user:1',
        'agent_arg': 'assistant',
        'channel_arg': 'support',
        'chat_arg': '42',
        'handle_arg': 'alice',
    }


def test_missing_optional_identity_withholds_the_binding() -> None:
    assert resolve_bindings({}, binding('handle'), scope(handle=None)) is None
    assert resolve_bindings({}, binding('account'), scope(account=None)) is None


def test_empty_actor_withholds_the_binding() -> None:
    assert resolve_bindings({}, binding('actor'), scope(actor='')) is None


def test_unsafe_path_like_value_withholds_the_binding() -> None:
    assert (
        resolve_bindings(
            {},
            binding('handle'),
            scope(handle='../../alice'),
        )
        is None
    )


def test_personal_memory_uses_approved_scope_and_preserves_other_handle_bindings() -> (
    None
):
    current = scope(handle='fictional', memory_scope='prior-memory')
    bindings = binding('handle')
    bindings['name'] = 'handle'
    assert resolve_bindings({}, bindings, current) == {
        'user': 'prior-memory',
        'name': 'fictional',
    }
    assert resolve_bindings({}, binding('memory_scope'), current) == {
        'user': 'prior-memory',
    }


def test_v2_namespaced_and_service_bindings() -> None:
    current = TurnScope(
        actor='user:1',
        agent='dev',
        channel='primary',
        chat='123',
        account='00000000-0000-0000-0000-000000000001',
        handle='han',
        display_name='Han',
        bindings=(
            ('gleipnir', 'owner', 'han-sandbox'),
            ('muninn', 'user', 'default'),
        ),
    )
    assert resolve_bindings(
        {'agent': 'default'},
        {
            'user': 'binding.muninn.user',
            'owner': 'binding.gleipnir.owner',
            'handle': 'account.handle',
            'chat': 'conversation.chat_id',
            'role': 'agent.name',
        },
        current,
    ) == {
        'agent': 'default',
        'user': 'default',
        'owner': 'han-sandbox',
        'handle': 'han',
        'chat': '123',
        'role': 'dev',
    }
    assert (
        resolve_bindings({}, {'workspace': 'binding.notion.workspace'}, current) is None
    )


def test_a_run_a_turn_queues_acts_for_the_same_person_with_the_same_bindings() -> None:
    scope = TurnScope(
        actor='telegram:primary:7',
        agent='scout',
        channel='primary',
        chat='77',
        account='acc-7',
        handle='han',
        display_name='Han',
        memory_scope='han-vault',
        bindings=(('muninn', 'user', 'han'),),
    )

    assert scope.run_origin() == RunOrigin(
        agent='scout',
        actor='telegram:primary:7',
        channel='primary',
        chat='77',
        account='acc-7',
        handle='han',
        display_name='Han',
        memory_scope='han-vault',
        bindings=(('muninn', 'user', 'han'),),
    )
