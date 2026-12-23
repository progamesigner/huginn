"""People's own config documents, with a last valid copy that outlives a restart."""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import override

from pydantic import JsonValue

from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.entities import TurnScope
from app.features.assets.config import asset_settings
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.entities import (
    ConfigAbsent,
    ConfigDocument,
    ConfigLastValid,
    ConfigUnavailable,
    ConfigValid,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from lib.observability import Logger

from .changes import classify, entries, rules_of
from .contracts import DocumentServiceContract, DocumentStore
from .entities import (
    CONFIG_TOOL,
    Absent,
    ConfigKind,
    DocumentKey,
    LastValid,
    PersonalDocument,
    PolicyInput,
    StoredDocument,
    Unavailable,
    Valid,
)

# NOTE: a turn asks once for every tool, so reads this close together share one
FRESH = 5.0
_TIMEOUT = 10.0
_ATTEMPTS = 3

# NOTE: the document without entries that must not be stored; None when it is invalid
type Cleaner = Callable[[Mapping[str, JsonValue]], dict[str, JsonValue] | None]
# NOTE: whether the library is known to be private to one person, beside its key
type _Library = tuple[DocumentKey, bool]
type Copy = tuple[dict[str, JsonValue] | None, str | None]


class DocumentService(DocumentServiceContract):
    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        assets: Callable[[], AssetsServiceContract],
        store: DocumentStore,
        identities: Callable[[], IdentityResolutionServiceContract | None],
        cleaners: Mapping[ConfigKind, Cleaner],
        *,
        logger: Logger,
    ) -> None:
        self.config = config
        self.assets = assets
        self.store = store
        self.identities = identities
        self.cleaners = cleaners
        self.logger = logger.bind(component='documents')
        self.recent = dict[
            _Library,
            tuple[float, asyncio.Task[PersonalDocument]],
        ]()

    @override
    async def read(
        self,
        kind: ConfigKind,
        scope: TurnScope,
    ) -> tuple[PersonalDocument, ...]:
        config = self.config()
        settings = asset_settings(config)
        agent = config.section(AGENTS).root.get(scope.agent)
        name = (agent.documents.source if agent is not None else None) or 'default'
        source = settings.sources.get(name)
        if source is None:
            return ()
        path = source.documents.for_name(kind)
        if path is None:
            return ()
        found = dict[_Library, TurnScope]()
        for person in await self._people(scope):
            key = DocumentKey(
                source=name,
                kind=kind,
                path=path,
                scope=_digest(settings.binding(name, person)),
            )
            found[key, source.reads_documents(person)] = person
        documents = await asyncio.gather(
            *(self._shared(library, person) for library, person in found.items()),
        )
        return tuple(
            document
            for (_, private), document in zip(found, documents, strict=True)
            if private or document.state != 'absent'
        )

    async def _people(self, scope: TurnScope) -> list[TurnScope]:
        # NOTE: a continued turn names one account and still carries the others' limits
        people = [] if scope.account is None and scope.participants else [scope]
        for account in scope.participants:
            if account == scope.account:
                continue
            user = await IdentityResolutionServiceContract.current_user(
                self.identities(),
                account,
            )
            people.append(
                scope.model_copy(
                    update={
                        'account': account,
                        'handle': user.handle,
                        'display_name': user.display_name,
                        'memory_scope': user.memory_scope,
                        'bindings': user.bindings,
                        'exclusive_bindings': user.exclusive_bindings,
                    },
                ),
            )
        return people

    def _shared(
        self,
        library: _Library,
        turn: TurnScope,
    ) -> Awaitable[PersonalDocument]:
        now = asyncio.get_running_loop().time()
        self.recent = {k: v for k, v in self.recent.items() if v[0] > now}
        if library not in self.recent:
            task = asyncio.create_task(self._load(library, turn))
            self.recent[library] = now + FRESH, task
        return asyncio.shield(self.recent[library][1])

    async def _load(self, library: _Library, turn: TurnScope) -> PersonalDocument:
        key, _ = library
        [document] = await asyncio.gather(
            asyncio.wait_for(self._settle(library, turn), _TIMEOUT),
            return_exceptions=True,
        )
        if isinstance(document, BaseException):
            if not isinstance(document, Exception):
                raise document
            # NOTE: the cause can quote a private document, so only its type is logged
            self.logger.warning(
                'Could not settle the %s document of source=%s (%s)',
                key.kind,
                key.source,
                type(document).__name__,
            )
            document = PersonalDocument(
                key=key,
                turn=turn,
                state='unavailable',
                problem='unreadable',
            )
        if document.problem is not None:
            self.logger.warning(
                'The %s document of source=%s is %s; %s',
                key.kind,
                key.source,
                document.problem,
                'its last valid copy applies'
                if document.state == 'kept'
                else 'no usable copy of it exists',
            )
        return document

    async def _settle(self, library: _Library, turn: TurnScope) -> PersonalDocument:
        key, private = library
        for _ in range(_ATTEMPTS):
            # NOTE: the row comes first, so a save proves no newer read was saved since
            row = await self.store.find(key)
            # NOTE: the row may be another person's, so it only shows that limits exist
            if not private:
                held = row is not None and row.value is not None
                return PersonalDocument(
                    key=key,
                    turn=turn,
                    state='unavailable' if held else 'absent',
                    problem='shared' if held else None,
                )
            found = await self.assets().read_config(key.source, key.kind, turn)
            document, copy = self._judge(key, turn, row, found)
            if copy is None or (row is not None and (row.value, row.version) == copy):
                return document
            if await self.store.save(key, *copy, seen=document.revision):
                return document.model_copy(
                    update={'revision': document.revision + 1},
                )
        raise RuntimeError('the document keeps changing')

    def _judge(
        self,
        key: DocumentKey,
        turn: TurnScope,
        row: StoredDocument | None,
        found: ConfigDocument,
    ) -> tuple[PersonalDocument, Copy | None]:
        """What applies, and the copy that must be stored before it does."""
        base = PersonalDocument(
            key=key,
            turn=turn,
            state='absent',
            revision=row.revision if row else 0,
        )
        cleaned = self.cleaners[key.kind]
        version = None
        match found:
            case ConfigValid(value=value, version=version):
                if (safe := cleaned(value)) is not None:
                    return base.model_copy(
                        update={'state': 'valid', 'value': value, 'version': version},
                    ), (safe, version)
                problem = 'invalid'
            case ConfigAbsent():
                problem = 'missing'
            case (
                ConfigLastValid(reason=problem, current=version)
                | ConfigUnavailable(reason=problem, current=version)
            ):
                pass
        kept = row.value if row is not None else None
        if problem == 'missing' and kept is None:
            return base, None
        if not isinstance(kept, dict) or cleaned(kept) != kept:
            return base.model_copy(
                update={'state': 'unavailable', 'problem': problem, 'version': version},
            ), None
        if problem == 'missing' and not _limits(kept, key.kind):
            return base, (None, None)
        return base.model_copy(
            update={
                'state': 'kept',
                'value': kept,
                'problem': problem,
                'version': version,
            },
        ), None

    def _forget(self, key: DocumentKey) -> None:
        for private in (True, False):
            self.recent.pop((key, private), None)

    @override
    def parse(self, kind: ConfigKind, content: str) -> dict[str, JsonValue] | None:
        try:
            value = self.assets().parse_config(content)
        except ValueError:
            return None
        return value if self.cleaners[kind](value) == value else None

    @override
    async def replace(
        self,
        document: PersonalDocument,
        value: dict[str, JsonValue],
    ) -> None:
        key = document.key
        try:
            written = await self.assets().write_config(
                key.source,
                key.kind,
                document.turn,
                _rendered(key.path, value),
                expected_version=document.version,
            )
            # NOTE: until it is stored, a lost or broken file would bring back the old copy
            if written.value == value and await self.store.save(
                key,
                value,
                written.version,
                seen=document.revision,
            ):
                return
            settled = await self._settle((key, True), document.turn)
            if settled.state != 'valid' or settled.value != value:
                raise RuntimeError('the written document could not be stored')
        finally:
            self._forget(key)

    @override
    async def forget(self, document: PersonalDocument) -> None:
        saved = await self.store.save(
            document.key,
            None,
            None,
            seen=document.revision,
        )
        self._forget(document.key)
        if not saved:
            raise RuntimeError('the document changed; read it again')


def cleaned_permissions(value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    return None if rules_of(dict(value)) is None else dict(value)


def note(document: PersonalDocument) -> str:
    """What is wrong with a document, and how the person gets out of it."""
    key = document.key
    where = f'the {key.kind} document {key.path!r} in the {key.source!r} library'
    if document.problem == 'shared':
        return (
            f'{where} is not used, because that library is no longer known to be only '
            "this person's. The person can unlink it from the other account, or the "
            'operator can change who holds it'
        )
    effect = (
        'its last valid copy still applies'
        if document.state == 'kept'
        else 'no valid copy of it exists'
    )
    return (
        f'{where} is {document.problem}, and {effect}. The person can restore or fix '
        f'that file, or ask to remove the document: call {CONFIG_TOOL!r} with action '
        "'remove', which they approve with a button"
    )


def policy_documents(
    documents: DocumentServiceContract,
) -> Callable[[TurnScope], Awaitable[Sequence[PolicyInput]]]:
    async def read(scope: TurnScope) -> tuple[PolicyInput, ...]:
        permissions, hooks, servers = await asyncio.gather(
            documents.read('permissions', scope),
            documents.read('hooks', scope),
            documents.read('mcp', scope),
        )
        return (
            *(_policy_input(document) for document in permissions),
            # NOTE: a hook nobody can read might have blocked any tool
            *(
                Unavailable(note=note(document))
                for document in hooks
                if document.state == 'unavailable'
            ),
            # NOTE: limits nothing, but an edit of any document can open a card
            *(Absent() for _ in (*hooks, *servers)),
        )

    return read


def server_documents(
    documents: DocumentServiceContract,
) -> Callable[[TurnScope], Awaitable[tuple[str, dict[str, JsonValue] | None]]]:
    async def read(scope: TurnScope) -> tuple[str, dict[str, JsonValue] | None]:
        [document] = await documents.read('mcp', scope)
        key = document.key
        owner = f'{key.source}\n{key.path}\n{key.scope}'
        return hashlib.sha256(owner.encode()).hexdigest(), document.value

    return read


def _policy_input(document: PersonalDocument) -> PolicyInput:
    if document.state == 'absent':
        return Absent()
    rules = rules_of(document.value)
    if document.state == 'unavailable' or rules is None:
        return Unavailable(note=note(document))
    if document.state == 'kept':
        return LastValid(rules=rules, note=note(document))
    return Valid(rules=rules)


def _limits(kept: Mapping[str, JsonValue], kind: ConfigKind) -> bool:
    """Whether losing the document would loosen anything."""
    if kind == 'permissions':
        return any(rule.action != 'allow' for rule in rules_of(dict(kept)) or ())
    return classify(entries(kept, kind), {}, kind).verdict != 'tightens'


def _digest(binding: Mapping[str, JsonValue] | None) -> str:
    encoded = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _rendered(path: str, value: Mapping[str, JsonValue]) -> str:
    text = json.dumps(dict(value), indent=2, ensure_ascii=False)
    return f'```json\n{text}\n```\n' if path.casefold().endswith('.md') else text + '\n'
