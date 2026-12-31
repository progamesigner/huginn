from collections.abc import Callable, Mapping

from pydantic import JsonValue

from .entities import Skill, SkillMeta
from .sources.contracts import SkillSource


class SkillRepository:
    def __init__(self, source: SkillSource) -> None:
        self.source = source

    async def inventory(
        self,
        scope: Mapping[str, JsonValue],
    ) -> tuple[SkillMeta, ...]:
        return await self.source.list(scope)

    async def load(
        self,
        name: str,
        scope: Mapping[str, JsonValue],
    ) -> Skill | None:
        meta = next(
            (meta for meta in await self.inventory(scope) if meta.name == name),
            None,
        )
        # NOTE: full body is read fresh (uncached) so an edited skill takes effect
        return await self.source.load(meta.path, scope) if meta is not None else None


class SkillRepositories:
    def __init__(self, factory: Callable[[str], SkillRepository]) -> None:
        self.factory = factory
        self.repositories = dict[str, SkillRepository]()

    def get(self, name: str) -> SkillRepository:
        if name not in self.repositories:
            self.repositories[name] = self.factory(name)
        return self.repositories[name]
