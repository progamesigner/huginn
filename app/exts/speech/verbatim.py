import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from .numerals import written

_LONGEST_GAP = 4
_LONGEST_SPELLING = 20

_CJK = '\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff'
_TOKEN = re.compile(
    rf"""
    (?P<sign>[−±]?)
    (?P<body>\d+(?:_\d+)+|\d+[點時:/⁄]\d+|\d+(?:\.\d+)*)
    (?P<unit>[%‰年月日分]?)
    |(?P<operator>[~∶×÷<>≤≥=≈^](?=[−±]?\d)|(?<=[\d%‰年月日分])\+)
    |(?P<word>[{_CJK}]|[^\W\d_{_CJK}]+)
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class Drift:
    differing: int
    total: int
    faithful: bool


# NOTE: a unit is one CJK character or one word; every number must match, since it is a fact
def compare(text: str, transcript: str) -> Drift:
    source, source_numbers = _units(text)
    spoken, spoken_numbers = _units(transcript)
    same_numbers = _overlap(source_numbers, spoken_numbers)
    total = max(len(source), len(spoken))
    differing = total - (Counter(source) & Counter(spoken)).total()
    longest = 0
    # NOTE: this count is a lower bound, so only near matches pay for the slow exact diff
    if differing * 10 <= total:
        matcher = SequenceMatcher(None, source, spoken, autojunk=False)
        gaps = [
            max(source_end - source_start, spoken_end - spoken_start)
            for tag, source_start, source_end, spoken_start, spoken_end in (
                matcher.get_opcodes()
            )
            if tag != 'equal'
        ]
        differing, longest = sum(gaps), max(gaps, default=0)

    return Drift(
        differing=differing + (not same_numbers),
        total=total,
        faithful=(same_numbers and differing * 10 <= total and longest <= _LONGEST_GAP),
    )


# NOTE: node n lists the numbers that may be read next and the node that follows each one
type _Readings = list[list[tuple[str, int]]]


def _units(text: str) -> tuple[list[str], _Readings]:
    words = list[str]()
    readings = [list[tuple[str, int]]()]
    for token in _TOKEN.finditer(written(text)):
        if token['word']:
            words.append('度' if token['word'] == 'degrees' else token['word'])
        elif token['operator']:
            _add(readings, [(token['operator'],)])
        elif '_' in token['body']:
            groups = token['body'].split('_')
            groups[0] = token['sign'] + groups[0]
            _add_groups(readings, groups, token['unit'])
        else:
            _add(readings, _meanings(token['sign'], token['body'], token['unit']))
    return words, readings


def _add(readings: _Readings, meanings: list[tuple[str, ...]]) -> None:
    start = len(readings) - 1
    end = start + 1 + sum(len(meaning) - 1 for meaning in meanings)
    for meaning in meanings:
        node = start
        for number in meaning[:-1]:
            readings.append([])
            readings[node].append((number, len(readings) - 1))
            node = len(readings) - 1
        readings[node].append((meaning[-1], end))
    readings.append([])


def _meanings(sign: str, body: str, unit: str) -> list[tuple[str, ...]]:
    parts = re.split('([點時:/⁄])', body)
    if len(parts) == 1:
        return [(sign + (body.lstrip('0') if unit in {'月', '日'} else body) + unit,)]
    first, separator, second = parts
    meanings = list[tuple[str, ...]]()
    if separator == '點':
        meanings.append((f'{sign}{first}.{second}{unit}',))
    if separator in {'/', '⁄'}:
        meanings.append((f'{sign}{int(first)}/{int(second)}{unit}',))
    if separator == '/' and 0 < int(first) <= 12 and 0 < int(second) <= 31:
        meanings.append((f'{int(first)}月', f'{int(second)}日'))
    if separator == ':':
        meanings += [(sign + first, operator, second + unit) for operator in ('∶', '~')]
    if separator == '時' or (
        separator in {'點', ':'}
        and (len(second) == 2 or unit == '分')
        and int(first) <= 24
        and int(second) < 60
    ):
        meanings.append((f'{sign}{int(first)}:{int(second):02}',))
        if not int(second):
            meanings.append((f'{sign}{int(first)}',))
    return meanings


# NOTE: twenty twenty-six may be 2026 or 20 and 26, and three thirty may also be a time
def _add_groups(readings: _Readings, groups: list[str], unit: str) -> None:
    start = len(readings) - 1
    readings.extend([] for _ in groups)
    for first in range(len(groups)):
        for last in range(first + 1, min(first + _LONGEST_SPELLING, len(groups)) + 1):
            chunk = groups[first:last]
            ending = unit if last == len(groups) else ''
            head, rest = chunk[0], ''.join(chunk[1:])
            pairs = len(head.lstrip('−±')) <= 2 and all(len(g) == 2 for g in chunk[1:])
            digits = all(len(group.lstrip('−±')) == 1 for group in chunk)
            digits = digits or (len(rest) == 2 and rest[0] == '0')
            if not (last == first + 1 or pairs or digits):
                continue
            readings[start + first].append((head + rest + ending, start + last))
            if (
                len(rest) == 2
                and head.isdecimal()
                and int(head) <= 24
                and int(rest) < 60
            ):
                readings[start + first].append((f'{head}:{rest}', start + last))


def _overlap(source: _Readings, spoken: _Readings) -> bool:
    pending = [(0, 0)]
    seen = {(0, 0)}
    while pending:
        left, right = pending.pop()
        if (left, right) == (len(source) - 1, len(spoken) - 1):
            return True
        for number, after in source[left]:
            for other, following in spoken[right]:
                state = (after, following)
                if number == other and state not in seen:
                    seen.add(state)
                    pending.append(state)
    return False
