"""The relevant v0.13 schemas and selectors from commit 9614a33."""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.config.types import DurationSeconds
from lib.llm import ModelCapabilities, ModelRef


class LegacyValue(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='allow')


class LegacyProvider(LegacyValue):
    models: Annotated[tuple[str, ...], Field()]
    vision: Annotated[tuple[str, ...], Field()] = ()
    documents: Annotated[tuple[str, ...], Field()] = ()
    cache_control: Annotated[tuple[str, ...], Field()] = ()

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(
            vision=model in self.vision,
            documents=model in self.documents,
            cache=model in self.cache_control,
        )


class LegacyDefaults(LegacyValue):
    provider: Annotated[str | None, Field()] = None
    model: Annotated[str | None, Field()] = None
    max_completion_tokens: Annotated[int | None, Field()] = None
    max_iterations: Annotated[int | None, Field()] = None
    turn_timeout: Annotated[DurationSeconds | None, Field()] = None


class LegacyRuntime(LegacyDefaults):
    kind: Annotated[Literal['default', 'api', 'runner'], Field()] = 'default'
    executors: Annotated[tuple[str, ...], Field()] = ()
    claim_timeout: Annotated[DurationSeconds, Field()] = 45.0
    tool_timeout: Annotated[DurationSeconds | None, Field()] = None


class LegacyToolRef(LegacyValue):
    name: Annotated[str, Field()]
    params: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)
    inject: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)


class LegacyChild(LegacyValue):
    model: Annotated[str | None, Field()] = None


class LegacySubagents(LegacyValue):
    definitions: Annotated[dict[str, LegacyChild], Field()] = Field(
        default_factory=dict,
    )


class LegacyAgent(LegacyDefaults):
    runtime: Annotated[LegacyRuntime, Field()] = Field(default_factory=LegacyRuntime)
    fallback: Annotated[LegacyRuntime | None, Field()] = None
    tool_timeout: Annotated[DurationSeconds | None, Field()] = None
    subagents: Annotated[LegacySubagents, Field()] = Field(
        default_factory=LegacySubagents,
    )
    tools: Annotated[tuple[LegacyToolRef, ...], Field()] = ()


class LegacyBudget(LegacyValue):
    max_completion_tokens: Annotated[int | None, Field()] = None
    max_iterations: Annotated[int, Field()] = 10
    turn_timeout: Annotated[float, Field()] = 300.0
    tool_timeout: Annotated[float, Field()] = 60.0


class LegacyConfig(LegacyValue):
    defaults: Annotated[LegacyDefaults, Field()] = Field(default_factory=LegacyDefaults)
    providers: Annotated[dict[str, LegacyProvider], Field()] = Field(
        default_factory=dict,
    )
    agents: Annotated[dict[str, LegacyAgent], Field()] = Field(default_factory=dict)

    @classmethod
    def load(cls, data: dict[str, object]) -> LegacyConfig:
        return cls.model_validate_json(json.dumps(data))

    def answering_agent(self, name: str, *, fallback: bool = False) -> LegacyAgent:
        agent = self.agents[name]
        if not fallback:
            return agent
        setting = agent.fallback
        assert setting is not None
        if setting.kind != 'api':
            return agent
        return agent.model_copy(
            update={
                field: getattr(setting, field)
                for field in (
                    'model',
                    'provider',
                    'max_completion_tokens',
                    'max_iterations',
                    'turn_timeout',
                    'tool_timeout',
                )
                if getattr(setting, field) is not None
            },
        )

    def selection(self, name: str, *, fallback: bool = False) -> ModelRef:
        agent = self.answering_agent(name, fallback=fallback)
        model = agent.model or self.defaults.model
        assert model is not None
        inherited = None if agent.model is not None else self.defaults.provider
        provider = agent.provider or inherited
        if provider is None:
            owners = [
                name
                for name, provider in self.providers.items()
                if model in provider.models
            ]
            assert len(owners) == 1
            provider = owners[0]
        return ModelRef(provider=provider, model=model)

    def child_selection(
        self,
        agent: str,
        child: str,
        *,
        fallback: bool = False,
    ) -> ModelRef:
        parent = self.selection(agent, fallback=fallback)
        model = self.agents[agent].subagents.definitions[child].model or parent.model
        return ModelRef(provider=parent.provider, model=model)

    def budget(self, name: str, *, fallback: bool = False) -> LegacyBudget:
        agent = self.answering_agent(name, fallback=fallback)
        default = LegacyBudget()
        return LegacyBudget(
            max_completion_tokens=agent.max_completion_tokens
            or self.defaults.max_completion_tokens,
            max_iterations=agent.max_iterations
            or self.defaults.max_iterations
            or default.max_iterations,
            turn_timeout=agent.turn_timeout
            or self.defaults.turn_timeout
            or default.turn_timeout,
            tool_timeout=agent.tool_timeout or default.tool_timeout,
        )
