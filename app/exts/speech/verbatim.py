import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

_LONGEST_GAP = 4

_CJK = '\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff'
_TOKEN = re.compile(rf'\d+|[{_CJK}]|[^\W\d_{_CJK}]+')

_HAN_DIGITS = {digit: value for value, digit in enumerate('零一二三四五六七八九')} | {
    '\u3007': 0,
    '兩': 2,
}
_HAN_UNITS = {'十': 10, '百': 100, '千': 1000}
_HAN_SCALES = {'萬': 10**4, '億': 10**8, '兆': 10**12}
_HAN_NUMBER = re.compile(
    rf'[\d{"".join((*_HAN_DIGITS, *_HAN_UNITS, *_HAN_SCALES))}]+',
)

_ONES = [
    'zero',
    'one',
    'two',
    'three',
    'four',
    'five',
    'six',
    'seven',
    'eight',
    'nine',
    'ten',
    'eleven',
    'twelve',
    'thirteen',
    'fourteen',
    'fifteen',
    'sixteen',
    'seventeen',
    'eighteen',
    'nineteen',
]
_TENS = ['twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety']
_CARDINALS = {word: value for value, word in enumerate(_ONES)} | {
    word: value for value, word in zip(range(20, 100, 10), _TENS, strict=True)
}
_WORDS = (
    _CARDINALS
    | {f'{word.removesuffix("y")}ieth': _CARDINALS[word] for word in _TENS}
    | {f'{word}th': value for word, value in _CARDINALS.items() if value < 20}
    | {
        'first': 1,
        'second': 2,
        'third': 3,
        'fifth': 5,
        'eighth': 8,
        'ninth': 9,
        'twelfth': 12,
    }
)
_MAGNITUDES = {
    'hundred': 100,
    'thousand': 10**3,
    'million': 10**6,
    'billion': 10**9,
    'trillion': 10**12,
}


@dataclass(frozen=True)
class Drift:
    differing: int
    total: int
    faithful: bool


# NOTE: a unit is one CJK character or one word; numbers must match since a digit is a fact
def compare(text: str, transcript: str) -> Drift:
    source, source_numbers = _units(text)
    spoken, spoken_numbers = _units(transcript)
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
        differing=differing,
        total=total,
        faithful=(
            source_numbers == spoken_numbers
            and differing * 10 <= total
            and longest <= _LONGEST_GAP
        ),
    )


def _units(text: str) -> tuple[list[str], str]:
    text = unicodedata.normalize('NFKC', text).casefold().replace('臺', '台')
    text = re.sub("['\u2019]", '', text)
    text = re.sub(r'(?<=\d),(?=\d{3})', '', text)
    text = re.sub(r'(\d)(?:st|nd|rd|th)\b', r'\1', text)
    text = re.sub(r'百分之|\bpercent\b', ' ', text)
    text = re.sub(r'(?<=\d)\s+(?=[萬億兆])', '', text)
    text = _HAN_NUMBER.sub(lambda match: f' {_han_number(match[0])} ', text)
    # NOTE: 3:30 and 三點三十分, or 3.5 and 三點五, differ only in how numbers are written
    text = re.sub(r'(\d)\s*[年月日號點時分]', r'\1 ', text)
    return _split_numbers(_TOKEN.findall(text))


def _han_number(run: str) -> str:
    if not any(char in _HAN_UNITS or char in _HAN_SCALES for char in run):
        return ''.join(str(_HAN_DIGITS.get(char, char)) for char in run)

    total = section = number = 0
    for char in run:
        if char in _HAN_SCALES:
            scale = _HAN_SCALES[char]
            section += number
            if total < scale:
                total = (total + section or 1) * scale
            else:
                total += (section or 1) * scale
            section = number = 0
        elif char in _HAN_UNITS:
            section += (number or 1) * _HAN_UNITS[char]
            number = 0
        else:
            number = number * 10 + int(_HAN_DIGITS.get(char, char))
    return str(total + section + number)


def _split_numbers(tokens: list[str]) -> tuple[list[str], str]:
    words = list[str]()
    numbers = list[str]()
    total = 0
    current = None
    previous = ''
    for word, following in zip(tokens, [*tokens, ''][1:], strict=True):
        value = _WORDS.get(word)
        magnitude = _MAGNITUDES.get(word)
        joins = following.isdecimal() or following in _WORDS
        if magnitude is not None:
            if magnitude == 100:
                current = (current or 1) * magnitude
            else:
                total += (current or 1) * magnitude
                current = 0
        elif word == 'and' and previous in _MAGNITUDES and joins:
            pass
        else:
            if current is not None and not (value and _extends(total, current, value)):
                numbers.append(str(total + current))
                total, current = 0, None
            if word.isdecimal() and following not in _MAGNITUDES:
                numbers.append(word)
            elif word.isdecimal():
                current = int(word)
            elif value is not None:
                current = (current or 0) + value
            elif not (
                word == 'point'
                and joins
                and (previous.isdecimal() or previous in _WORDS)
            ):
                words.append(word)
        previous = word
    if current is not None:
        numbers.append(str(total + current))
    return words, ''.join(numbers)


def _extends(total: int, current: int, value: int) -> bool:
    if value < 10:
        return current % 10 == 0 and current % 100 != 10 and bool(total or current)
    return current % 100 == 0 and bool(total or current)
