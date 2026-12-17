from app.contracts.auth import ApiClient, ApiRouting
from app.features.agents.entities import ShadowPolicy
from app.features.messages.routing import routing_policy as _policy


def test_a_key_router_carries_its_decision_thresholds_to_the_turn() -> None:
    client = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        routing=ApiRouting(
            fallback='scout',
            engine='decision',
            model='jev',
            min_confidence=0.5,
            min_margin=0.25,
        ),
    )

    selection = _policy(None, client).selection

    assert selection is not None
    assert (selection.min_confidence, selection.min_margin) == (0.5, 0.25)


def test_a_key_router_carries_its_shadow_to_the_turn() -> None:
    client = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        routing=ApiRouting(
            fallback='scout',
            model='chat',
            shadow_model='jev',
            shadow_provider='gateway',
        ),
    )

    selection = _policy(None, client).selection

    assert selection is not None
    assert selection.shadow == ShadowPolicy(model='jev', provider='gateway')
