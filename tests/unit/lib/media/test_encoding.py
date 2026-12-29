import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from lib.media import encoding


@pytest.fixture(autouse=True)
def clear_encoder_cache() -> None:
    encoding.opus_encoder.cache_clear()


def test_encoder_requires_opusenc(monkeypatch: pytest.MonkeyPatch) -> None:
    which = Mock(return_value=None)
    monkeypatch.setattr(encoding.shutil, 'which', which)

    with pytest.raises(ValueError, match='requires opusenc from opus-tools'):
        encoding.opus_encoder()

    which.assert_called_once_with('opusenc')


def test_encoder_finds_and_caches_opusenc(monkeypatch: pytest.MonkeyPatch) -> None:
    which = Mock(return_value='/usr/bin/opusenc')
    monkeypatch.setattr(encoding.shutil, 'which', which)

    assert encoding.opus_encoder() == '/usr/bin/opusenc'
    assert encoding.opus_encoder() == '/usr/bin/opusenc'
    which.assert_called_once_with('opusenc')


@pytest.mark.parametrize('sample_rate', [16000, 24000])
async def test_encoding_streams_mono_pcm(
    monkeypatch: pytest.MonkeyPatch,
    sample_rate: int,
) -> None:
    process = Mock(returncode=0)
    process.communicate = AsyncMock(return_value=(b'OggSencoded', b''))
    spawn = AsyncMock(return_value=process)
    timeout = Mock(wraps=encoding.asyncio.timeout)
    monkeypatch.setattr(encoding.asyncio, 'timeout', timeout)
    monkeypatch.setattr(encoding, 'opus_encoder', lambda: '/usr/bin/opusenc')
    monkeypatch.setattr(encoding.asyncio, 'create_subprocess_exec', spawn)

    assert await encoding.encode_opus(b'\x00\x80\xff\x7f', sample_rate=sample_rate) == (
        b'OggSencoded'
    )

    spawn.assert_awaited_once_with(
        '/usr/bin/opusenc',
        '--quiet',
        '--raw',
        '--raw-rate',
        str(sample_rate),
        '--raw-chan',
        '1',
        '--bitrate',
        '48',
        '-',
        '-',
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    process.communicate.assert_awaited_once_with(b'\x00\x80\xff\x7f')
    process.kill.assert_not_called()
    timeout.assert_called_once_with(30)


@pytest.mark.parametrize(
    ('returncode', 'output'),
    [(1, b'OggSinvalid'), (0, b''), (0, b'not ogg')],
)
async def test_encoding_reports_failure_without_encoder_stderr(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    output: bytes,
) -> None:
    process = Mock(returncode=returncode)
    process.communicate = AsyncMock(return_value=(output, b'private speech details'))
    monkeypatch.setattr(encoding, 'opus_encoder', lambda: '/usr/bin/opusenc')
    monkeypatch.setattr(
        encoding.asyncio,
        'create_subprocess_exec',
        AsyncMock(return_value=process),
    )

    with pytest.raises(
        ValueError,
        match=r'^opusenc could not encode the generated speech as ogg/opus$',
    ):
        await encoding.encode_opus(b'')


@pytest.mark.parametrize('cancel', [False, True])
async def test_interrupted_encoding_kills_and_reaps_the_child(
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    started = asyncio.Event()

    async def communicate(data: bytes) -> tuple[bytes, bytes]:
        started.set()
        await asyncio.Future()
        return b'', b''

    process = Mock(returncode=None, communicate=communicate, wait=AsyncMock())
    monkeypatch.setattr(encoding, 'opus_encoder', lambda: '/usr/bin/opusenc')
    monkeypatch.setattr(
        encoding.asyncio,
        'create_subprocess_exec',
        AsyncMock(return_value=process),
    )
    timeout = encoding.asyncio.timeout
    if not cancel:
        monkeypatch.setattr(encoding.asyncio, 'timeout', lambda _: timeout(0))

    task = asyncio.create_task(encoding.encode_opus(b''))
    await started.wait()
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task

    process.kill.assert_called_once_with()
    process.wait.assert_awaited_once_with()
