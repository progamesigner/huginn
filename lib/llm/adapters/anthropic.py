import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Literal, cast

from anthropic import AsyncAnthropic, omit
from anthropic.types import (
    AssistantMessageParam,
    Base64ImageSourceParam,
    Base64PDFSourceParam,
    CacheControlEphemeralParam,
    DocumentBlockParam,
    ImageBlockParam,
    InputJSONDelta,
    JSONOutputFormatParam,
    MessageParam,
    OutputConfigParam,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStreamEvent,
    SystemMessageParam,
    TextBlockParam,
    TextDelta,
    ThinkingBlockParam,
    ThinkingConfigAdaptiveParam,
    ThinkingDelta,
    ToolParam,
    ToolResultBlockParam,
    ToolUnionParam,
    ToolUseBlock,
    ToolUseBlockParam,
    UserMessageParam,
)
from httpx2 import Timeout
from pydantic import JsonValue

from lib.llm.client import ProviderConfig
from lib.llm.contracts import HTTPConnector
from lib.llm.types import (
    CompletionChunk,
    CompletionRequest,
    DocumentSegment,
    FinishChunk,
    FinishReason,
    ImageSegment,
    Message,
    TextChunk,
    TextSegment,
    ThinkingChunk,
    ThinkingSegment,
    ToolCallChunk,
    ToolCallSegment,
    ToolResultSegment,
)

_DEFAULT_MAX_TOKENS = 8192

_STOP_REASONS = dict[str, FinishReason](
    {
        'end_turn': 'stop',
        'stop_sequence': 'stop',
        'pause_turn': 'stop',
        'max_tokens': 'length',
        'tool_use': 'tool_calls',
        'refusal': 'refusal',
    },
)

type _Block = (
    TextBlockParam
    | ImageBlockParam
    | ToolUseBlockParam
    | ToolResultBlockParam
    | DocumentBlockParam
    | ThinkingBlockParam
)
type _MediaType = Literal['image/gif', 'image/jpeg', 'image/png', 'image/webp']


def build_messages(
    messages: tuple[Message, ...],
    *,
    cache: bool = True,
) -> Iterator[MessageParam]:
    def build_blocks(message: Message) -> Iterator[_Block]:
        last_index = len(message.segments) - 1

        for index, segment in enumerate(message.segments):
            cache_control = (
                CacheControlEphemeralParam(type='ephemeral')
                if cache and message.cacheable and index == last_index
                else None
            )

            match segment:
                case TextSegment(text=text):
                    block = TextBlockParam(type='text', text=text)
                    if cache_control:
                        block['cache_control'] = cache_control
                    yield block
                case ImageSegment(media_type=media_type, data=data):
                    image = ImageBlockParam(
                        type='image',
                        source=Base64ImageSourceParam(
                            type='base64',
                            data=data,
                            media_type=cast(_MediaType, media_type),
                        ),
                    )
                    if cache_control:
                        image['cache_control'] = cache_control
                    yield image
                case DocumentSegment(media_type=media_type, data=data, name=name):
                    document = DocumentBlockParam(
                        type='document',
                        source=Base64PDFSourceParam(
                            type='base64',
                            media_type=media_type,
                            data=data,
                        ),
                    )
                    if name is not None:
                        document['title'] = name
                    if cache_control:
                        document['cache_control'] = cache_control
                    yield document
                case ToolCallSegment(id=id_, name=name, arguments=arguments):
                    tool_use = ToolUseBlockParam(
                        type='tool_use',
                        id=id_,
                        name=name,
                        input=json.loads(arguments),
                    )
                    if cache_control:
                        tool_use['cache_control'] = cache_control
                    yield tool_use
                case ToolResultSegment(
                    tool_call_id=tool_call_id,
                    content=content,
                    error=error,
                ):
                    result = ToolResultBlockParam(
                        type='tool_result',
                        tool_use_id=tool_call_id,
                        content=content,
                    )
                    if error:
                        result['is_error'] = True
                    if cache_control:
                        result['cache_control'] = cache_control
                    yield result
                case ThinkingSegment(data=data):
                    fields = cast(dict[str, JsonValue], data)
                    # NOTE: thinking blocks have no cache_control field
                    yield ThinkingBlockParam(
                        type='thinking',
                        thinking=cast(str, fields['thinking']),
                        signature=cast(str, fields['signature']),
                    )

    for message in messages:
        blocks = list(build_blocks(message))
        if not blocks:
            continue

        match message.role:
            case 'assistant':
                yield AssistantMessageParam(role='assistant', content=blocks)
            case 'system':
                # NOTE: system messages carry only text segments
                yield SystemMessageParam(
                    role='system',
                    content=[block for block in blocks if block['type'] == 'text'],
                )
            case 'user' | 'tool':
                yield UserMessageParam(role='user', content=blocks)


def build_tools(tools: tuple[JsonValue, ...]) -> Iterator[ToolUnionParam]:
    for tool in tools:
        entry = cast(dict[str, JsonValue], tool)
        function = cast(dict[str, JsonValue], entry['function'])
        yield ToolParam(
            name=cast(str, function['name']),
            description=cast(str, function.get('description', '')),
            input_schema=dict(cast(dict[str, JsonValue], function['parameters'])),
        )


def decode_event(event: RawMessageStreamEvent) -> Iterator[CompletionChunk]:
    match event:
        case RawContentBlockStartEvent(
            content_block=ToolUseBlock(id=id_, name=name),
            index=index,
        ):
            yield ToolCallChunk(index=index, id=id_, name=name, arguments='')
        case RawContentBlockDeltaEvent(delta=TextDelta(text=text)):
            yield TextChunk(text=text)
        case RawContentBlockDeltaEvent(
            delta=InputJSONDelta(partial_json=partial_json),
            index=index,
        ):
            yield ToolCallChunk(index=index, arguments=partial_json)
        case RawContentBlockDeltaEvent(delta=ThinkingDelta(thinking=thinking)):
            yield ThinkingChunk(text=thinking)
        case RawMessageDeltaEvent() if event.delta.stop_reason is not None:
            yield FinishChunk(reason=_STOP_REASONS[event.delta.stop_reason])
        case _:
            pass  # other stream events carry no completion chunk


class AnthropicAdapter:
    client_factory: Callable[..., AsyncAnthropic]
    http: HTTPConnector
    max_tokens: int
    provider: ProviderConfig

    def __init__(
        self,
        provider: ProviderConfig,
        http: HTTPConnector,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
        client_factory: Callable[..., AsyncAnthropic] = AsyncAnthropic,
    ) -> None:
        self.provider = provider
        self.http = http
        self.max_tokens = max_tokens
        self.client_factory = client_factory

    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        thinking = omit
        effort = request.effort
        if effort in ('none', 'minimal'):
            raise ValueError('Unsupported Anthropic effort')
        if effort is not None:
            thinking = ThinkingConfigAdaptiveParam(type='adaptive')

        output_format = None
        if request.output_schema is not None:
            output_format = JSONOutputFormatParam(
                type='json_schema',
                schema=dict(request.output_schema.json_schema),
            )

        output_config = omit
        if effort is not None and output_format is not None:
            output_config = OutputConfigParam(effort=effort, format=output_format)
        elif effort is not None:
            output_config = OutputConfigParam(effort=effort)
        elif output_format is not None:
            output_config = OutputConfigParam(format=output_format)

        async with self.http.connect() as http_client:
            timeout = Timeout(http_client.timeout)
            timeout.read = None
            client = self.client_factory(
                api_key=self.provider.api_key.get_secret_value(),
                base_url=self.provider.base_url,
                http_client=http_client,
                timeout=timeout,
            )
            if not request.retry:
                client = client.with_options(max_retries=0)
            message = await client.messages.create(
                model=request.model,
                max_tokens=request.max_completion_tokens or self.max_tokens,
                messages=build_messages(
                    request.messages,
                    cache=self.provider.caches(request.model),
                ),
                tools=build_tools(request.tools) if request.tools else omit,
                thinking=thinking,
                output_config=output_config,
                stream=True,
            )

            prompt = 0
            async for event in message:
                if isinstance(event, RawMessageStartEvent):
                    usage = event.message.usage
                    prompt = (
                        usage.input_tokens
                        + (usage.cache_creation_input_tokens or 0)
                        + (usage.cache_read_input_tokens or 0)
                    )
                for piece in decode_event(event):
                    if isinstance(event, RawMessageDeltaEvent) and isinstance(
                        piece,
                        FinishChunk,
                    ):
                        piece = piece.model_copy(
                            update={'tokens': prompt + event.usage.output_tokens},
                        )
                    yield piece
