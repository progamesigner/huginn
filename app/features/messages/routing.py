from app.contracts.auth import ApiClient
from app.features.agents.entities import RoutingPolicy, SelectionPolicy, ShadowPolicy


def routing_policy(agent: str | None, client: ApiClient) -> RoutingPolicy:
    return RoutingPolicy(
        agent=agent,
        selection=(
            None
            if client.routing is None
            else SelectionPolicy(
                fallback=client.routing.fallback,
                engine=client.routing.engine,
                history_turns=client.routing.history_turns,
                model=client.routing.model,
                provider=client.routing.provider,
                allowed=client.routing.allowed,
                min_confidence=client.routing.min_confidence,
                min_margin=client.routing.min_margin,
                shadow=(
                    None
                    if client.routing.shadow_model is None
                    else ShadowPolicy(
                        model=client.routing.shadow_model,
                        provider=client.routing.shadow_provider,
                    )
                ),
            )
        ),
        allowed=client.agents,
    )
