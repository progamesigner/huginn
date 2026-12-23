"""One tool that reads and edits a person's own config documents."""

import json
from typing import Annotated, Literal, override

from pydantic import Field, JsonValue
from sqlalchemy.exc import SQLAlchemyError

from app.features.agents.config import AgentConfig
from app.features.agents.contracts import (
    ExecutionAccess,
    ToolHarvest,
    ToolOutput,
    ToolParams,
    ToolSource,
    TypedTool,
)
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.assets.exceptions import AssetConflictError, AssetError
from lib.mcp import MCPError
from lib.observability import Logger

from .changes import ConfigChange, entries
from .contracts import DocumentServiceContract
from .documents import note
from .entities import CONFIG_TOOL, ConfigKind, PersonalDocument
from .services import PermissionGate

KINDS = tuple[ConfigKind, ...](('permissions', 'hooks', 'mcp'))


class ConfigDocumentParams(ToolParams):
    kind: Annotated[ConfigKind, Field(description='Which document')]
    action: Annotated[
        Literal['read', 'write', 'remove'],
        Field(description='`write` replaces the whole document; `remove` empties it'),
    ]
    version: Annotated[
        str | None,
        Field(description='The version `read` returned; needed to write or remove'),
    ] = None
    content: Annotated[
        str | None,
        Field(description='For `write`: the complete new document, as a JSON object'),
    ] = None


class ConfigDocumentTool(TypedTool[ConfigDocumentParams]):
    name = CONFIG_TOOL
    params = ConfigDocumentParams
    inherits_to_child = False
    description = (
        'Read or change the documents that configure your own turns for this person: '
        'permissions {"rules": [{"tool": "mcp__server__*", "action": "allow|ask|deny"}]}, '
        'hooks {"name": {"kind": "http", "url": "https://...", "event": "before_tool"}} '
        'and mcp {"mcpServers": {"name": {"url": "https://...", "credential": "name"}}}. '
        'Change one only when the person asks. A change that only tightens applies at '
        'once; any other waits until the person approves it with a button.'
    )

    def __init__(
        self,
        documents: DocumentServiceContract,
        gate: PermissionGate,
        scope: TurnScope,
    ) -> None:
        self.documents = documents
        self.gate = gate
        self.scope = scope

    @override
    async def run(self, params: ConfigDocumentParams) -> ToolOutput:
        context = ExecutionAccess.current()
        if context is not None and context.depth:
            raise ToolRefusedError('a subagent may not change config documents')
        document = await self._current(params.kind)
        version = _version(document)
        if params.action == 'read':
            return json.dumps(
                {
                    'state': document.state,
                    'version': version,
                    'document': document.value,
                    **({'problem': note(document)} if document.problem else {}),
                },
                ensure_ascii=False,
            )
        if params.version is None:
            raise ToolRefusedError('read the document first and pass its version')
        new = (
            _emptied(params.kind)
            if params.action == 'remove'
            else self.documents.parse(params.kind, params.content or '')
        )
        if new is None:
            raise ToolRefusedError(
                f'content is not a valid {params.kind} document. It must be one JSON '
                'object without repeated keys, and name a credential instead of '
                'holding headers, a query string or a password',
            )
        if document.problem in {'unreadable', 'shared'}:
            raise ToolRefusedError(note(document))
        await self.gate.admit_change(
            ConfigChange(
                kind=params.kind,
                document=document.key.path,
                old_version=params.version,
                # NOTE: None is unknown, which always needs an approval
                old=None
                if document.state == 'unavailable'
                else entries(document.value, params.kind),
                new=entries(new, params.kind),
            ),
            version,
            self.scope,
        )
        try:
            if params.action == 'remove' and document.problem == 'missing':
                await self.documents.forget(document)
            else:
                await self.documents.replace(document, new)
        except AssetConflictError:
            raise ToolRefusedError(
                'the document changed meanwhile and nothing was written; read it again',
            ) from None
        except (
            AssetError,
            MCPError,
            OSError,
            ValueError,
            RuntimeError,
            SQLAlchemyError,
        ) as error:
            raise ToolRefusedError(
                f'the change could not be confirmed ({type(error).__name__}); '
                'read the document before trying again',
            ) from None
        return (
            f'The {params.kind} document is changed and applies from now on. '
            'An entry that huginn.yaml does not permit stays inactive, and a before_tool '
            'hook among those blocks every other tool.'
        )

    async def _current(self, kind: ConfigKind) -> PersonalDocument:
        found = await self.documents.read(kind, self.scope)
        if len(found) != 1:
            raise ToolRefusedError(f'no {kind} document is configured for this turn')
        return found[0]


def _version(document: PersonalDocument) -> str:
    # NOTE: without a file the stored revision stands in, so a later change still shows
    return document.version or f'{document.state}:{document.revision}'


def _emptied(kind: ConfigKind) -> dict[str, JsonValue]:
    return {'mcpServers': {}} if kind == 'mcp' else {}


class ConfigDocumentToolSource(ToolSource):
    def __init__(
        self,
        documents: DocumentServiceContract,
        gate: PermissionGate,
        *,
        logger: Logger,
    ) -> None:
        self.documents = documents
        self.gate = gate
        self.logger = logger.bind(component='documents')

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        context = ExecutionAccess.current()
        if context is not None and context.depth:
            return ToolHarvest()
        try:
            found = [
                document
                for kind in KINDS
                for document in await self.documents.read(kind, scope)
            ]
        except (LookupError, RuntimeError, ValueError) as error:
            self.logger.warning(
                'Could not read config documents (%s)',
                type(error).__name__,
            )
            return ToolHarvest(
                context=('The config documents of this turn could not be read.',),
            )
        # NOTE: a turn that mixes people edits nobody's documents
        return ToolHarvest(
            tools=()
            if scope.mixes_people() or not found
            else ((CONFIG_TOOL, ConfigDocumentTool(self.documents, self.gate, scope)),),
            context=tuple(
                f'Tell the person: {note(document)}.'
                for document in found
                if document.problem is not None
            ),
        )
