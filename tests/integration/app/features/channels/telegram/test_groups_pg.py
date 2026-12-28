"""In a group, the agent can tell who said each message, however old it is."""

import re

import pytest

from lib.llm import Message, TextSegment

from .test_crash_recovery_pg import (
    _EXECUTOR,
    Bot,
    Model,
    Process,
    eventually,
    says,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
def bot(database_url: str, redis_url: str) -> Bot:
    return Bot(database_url, redis_url)


async def say(process: Process, number: int, user: int, text: str) -> None:
    message = {
        **process.said(number, text),
        'chat': {'id': process.bot.chat, 'type': 'group'},
        'from': {'id': user, 'is_bot': False, 'first_name': 'Sam'},
    }
    await process.update(number, message=message)


def senders(text: str) -> list[tuple[str, str]]:
    found = re.findall(r'<message [^>]*?from="[^"]*:(\d+)"[^>]*/>\n(\w+)', text)
    return [(user, said) for user, said in found]


def told(messages: tuple[Message, ...]) -> str:
    return '\n\n'.join(
        ''.join(part.text for part in item.segments if isinstance(part, TextSegment))
        for item in messages
        if item.role != 'system'
    )


async def test_the_model_sees_who_sent_earlier_group_messages(bot: Bot) -> None:
    async with bot.running(model := Model(says('one'), says('two'))) as process:
        await say(process, 1, 41, 'ferns')
        await bot.heard(1)
        await eventually(process.settled)
        await say(process, 2, 42, 'trains')
        await bot.heard(2)
    assert senders(told(model.requests[-1].messages)) == [
        ('41', 'ferns'),
        ('42', 'trains'),
    ]


async def test_a_runner_sees_who_sent_each_group_message(bot: Bot) -> None:
    bot.agent = 'hands'
    prompts = list[str]()
    async with bot.running(Model()) as process:

        async def claimed() -> bool:
            taken = await process.client.post(
                '/v1/attempts',
                headers={'Authorization': 'Bearer runner-key'},
                json={'executors': [_EXECUTOR]},
            )
            if taken.status_code != 201:
                return False
            body = taken.json()
            prompts.append(body['run']['payload']['prompt'])
            ended = await process.client.put(
                f'/v1/attempts/{body["attempt"]["id"]}/result',
                headers={'Authorization': f'Bearer {body["token"]}'},
                json={'status': 'succeeded', 'output': {'text': 'done'}},
            )
            return ended.is_success

        await say(process, 1, 41, 'ferns')
        await eventually(claimed)
        await bot.heard(1)
        await eventually(process.settled)
        await say(process, 2, 42, 'trains')
        await eventually(claimed)
        await bot.heard(2)
    assert senders(prompts[0]) == [('41', 'ferns')]
    assert senders(prompts[1]) == [('41', 'ferns'), ('42', 'trains')]
