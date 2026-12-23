from app.exts.speech.clients import SpeechClient
from app.exts.speech.exceptions import SpeechSynthesisError
from app.exts.speech.gemini import GeminiSpeechClient
from app.exts.speech.realtime import RealtimeSpeechClient
from app.features.tools.exceptions import ToolError
from lib.http import HTTPClientContract
from lib.observability import Logger

from .config import SpeechToolConfig


class SpeechRepository:
    http: HTTPClientContract
    logger: Logger

    def __init__(self, http: HTTPClientContract, *, logger: Logger) -> None:
        self.http = http
        self.logger = logger.bind(component='speech')

    async def synthesize(
        self,
        config: SpeechToolConfig,
        text: str,
        voice: str,
    ) -> bytes:
        try:
            data = await self._client(config).synthesize(text, voice, config.format)
        except SpeechSynthesisError as error:
            raise ToolError(str(error)) from error

        if not data:
            raise ToolError('the vendor answered with no audio')

        return data

    def _client(
        self,
        config: SpeechToolConfig,
    ) -> GeminiSpeechClient | RealtimeSpeechClient | SpeechClient:
        if config.transport == 'realtime':
            return RealtimeSpeechClient(
                api_key=config.api_key,
                base_url=str(config.base_url),
                model=config.model,
                logger=self.logger,
            )
        client_type = GeminiSpeechClient if config.vendor == 'gemini' else SpeechClient
        return client_type(
            http=self.http,
            api_key=config.api_key,
            base_url=str(config.base_url),
            model=config.model,
        )
