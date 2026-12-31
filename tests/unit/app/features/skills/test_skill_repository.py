from collections.abc import Mapping
from typing import override

from pydantic import JsonValue

from app.features.skills.entities import Skill, SkillMeta
from app.features.skills.repositories import SkillRepository
from app.features.skills.sources.contracts import SkillSource


class FakeSource(SkillSource):
    metas: tuple[SkillMeta, ...]

    def __init__(self, metas: tuple[SkillMeta, ...]) -> None:
        self.metas = metas

    @override
    async def list(self, scope: Mapping[str, JsonValue]) -> tuple[SkillMeta, ...]:
        return self.metas

    @override
    async def load(self, path: str, scope: Mapping[str, JsonValue]) -> Skill:
        meta = next(meta for meta in self.metas if meta.path == path)
        return Skill(meta=meta, body=f'body of {meta.name}')


def _meta(name: str) -> SkillMeta:
    return SkillMeta(name=name, description=f'{name} desc', path=f'skills/{name}.md')


def repository() -> SkillRepository:
    return SkillRepository(FakeSource((_meta('alpha'), _meta('beta'))))


async def test_load_finds_skill_by_name() -> None:
    repo = repository()

    skill = await repo.load('beta', {})

    assert skill is not None
    assert skill.body == 'body of beta'


async def test_load_returns_none_for_unknown_skill() -> None:
    repo = repository()

    assert await repo.load('missing', {}) is None
