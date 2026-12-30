import asyncio
import shutil
from functools import cache


@cache
def opus_encoder() -> str:
    executable = shutil.which('opusenc')
    if executable is None:
        raise ValueError('converting speech to opus requires opusenc from opus-tools')
    return executable


async def encode_opus(data: bytes, *, sample_rate: int = 24000) -> bytes:
    process = await asyncio.create_subprocess_exec(
        opus_encoder(),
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
    try:
        async with asyncio.timeout(30):
            output, _ = await process.communicate(data)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0 or not output.startswith(b'OggS'):
        raise ValueError('opusenc could not encode the generated speech as ogg/opus')
    return output
