import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal
from itertools import pairwise

_HAN_DIGITS = {digit: value for value, digit in enumerate('零一二三四五六七八九')} | {
    '\u3007': 0,
    '兩': 2,
}
_HAN_UNITS = {'十': 10, '百': 100, '千': 1000}
_HAN_SCALES = {'萬': 10**4, '億': 10**8, '兆': 10**12}
_HAN_WEIGHTS = _HAN_UNITS | _HAN_SCALES
_HAN_CHARACTERS = rf'\d{"".join((*_HAN_DIGITS, *_HAN_WEIGHTS))}'
_HAN = rf'[{_HAN_CHARACTERS}]+'
_HAN_NUMBER = re.compile(_HAN)
_HAN_VERSION = re.compile(rf'(?<![.{_HAN_CHARACTERS}]){_HAN}(?:點{_HAN}){{2,}}')
_HAN_CLOCK = re.compile(
    rf'(?<![.{_HAN_CHARACTERS}])({_HAN})\s*([點時])\s*'
    rf'(半|整|[一三]刻|({_HAN})(?:\s*分(?![鐘之]))?)?',
)
_MINUTES = {None: '00', '整': '00', '半': '30', '一刻': '15', '三刻': '45'}

_ONES = dict[str, int]() | {
    word: value
    for value, word in enumerate(
        [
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
        ],
    )
}
_TENS = {
    word: value * 10
    for value, word in enumerate(
        ['twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety'],
        start=2,
    )
}
_ORDINALS = {f'{word}th': value for word, value in _ONES.items()} | {
    'first': 1,
    'second': 2,
    'third': 3,
    'fifth': 5,
    'eighth': 8,
    'ninth': 9,
    'twelfth': 12,
}
_WORDS = (
    _ONES
    | _TENS
    | _ORDINALS
    | {f'{word.removesuffix("y")}ieth': value for word, value in _TENS.items()}
    | {'oh': 0}
)
_MAGNITUDES = {
    'hundred': 100,
    'thousand': 10**3,
    'million': 10**6,
    'billion': 10**9,
    'trillion': 10**12,
}


def _any(words: Iterable[str]) -> str:
    return f'(?:{"|".join(sorted(words, key=len, reverse=True))})'


_GAP = r'[\s-]+'
_BELOW_TEN = _any(word for word, value in (_ONES | _ORDINALS).items() if 0 < value < 10)
_BELOW_HUNDRED = rf'(?:{_any(_TENS)}(?:{_GAP}{_BELOW_TEN}\b)?|{_any(_WORDS.keys() - _TENS.keys())})\b'
_CHUNK = (
    rf'\b{_BELOW_HUNDRED}(?:{_GAP}hundred\b'
    rf'(?:{_GAP}(?:and\s+)?{_BELOW_HUNDRED}(?!{_GAP}hundred\b))?)?'
    rf'(?:{_GAP}{_any(_MAGNITUDES.keys() - {"hundred"})}\b)?'
)
_ENGLISH_CHUNK = re.compile(_CHUNK)
_ENGLISH_RUN = re.compile(
    rf'(?!oh\b){_CHUNK}(?:(?:{_GAP}|(?:(?<=thousand)|(?<=illion))\s+and\s+){_CHUNK})*',
)
_ENGLISH_DECIMALS = re.compile(rf'\b(?:point|dot)((?:{_GAP}{_BELOW_HUNDRED})+)')
_ENGLISH_FRACTION = re.compile(
    rf'\b({_any(_ONES)}){_GAP}(half|{_any(_ORDINALS.keys() - {"first", "second"})})s?\b',
)

_NUMBER = r'\d+(?:\.\d+)*'
_START = r'(?=[−±]?\d)'
_END = r'(?<=[\d%‰年月日分])'

# NOTE: each spoken operator, sign or unit becomes the symbol a writer would use for it
_NOTATION = [
    (re.compile(pattern), symbol)
    for pattern, symbol in (
        (r'分之\s*(負?)\s*(\d+)點(\d+)', r'分之\1\2.\3'),
        (rf'(?<!\d)100\s*分之\s*(負?)\s*({_NUMBER})', r'\1\2%'),
        (rf'(?<!\d)1000\s*分之\s*(負?)\s*({_NUMBER})', r'\1\2‰'),
        (r'(?<!\d)(\d+)\s*分之\s*(\d+)', r'\2⁄\1'),
        (r'(?<=\d)\s*(?:又|and a(?= 1⁄2))\s*(?=\d+⁄)', ' '),
        (r'(?<!\d)(\d+)\s+dollars?\s+(?:and\s+)?(\d\d)\s+cents?\b', r'\1.\2'),
        (r'(?<!\d)(\d+)\s+dollars?\s+(?:and\s+)?(\d)\s+cents?\b', r'\1.0\2'),
        (r'(?<=\d)\s*(?:st|nd|rd|th)\b', ''),
        (r'(?<!\d)(\d+)\s*oclock\b', r'\1時00'),
        (r'(?<=\d)\s*(?:%|per\s?cent\b)', '%'),
        (r'(?<=\d)\s*號', '日'),
        (r'(?<=\d)\s*([‰年月日]|分(?![鐘之]))', r'\1'),
        (r'(?:負|\b(?:minus|negative)\b)\s*(?=\d)', '−'),
        (r'(?<![\da-z])(?<!\d[%‰年月日分])[-–](?=\d)', '−'),
        (r'±\s*(?=\d)', '±'),
        (
            (
                rf'{_END}(?:[-–—−]|\s+[-–−]\s+|\s*(?:[~〜→]|[-=]>|到|至|\b(?:to|through)\b)\s*)'
                rf'{_START}'
            ),
            '~',
        ),
        (rf'(?<=\d)\s*比\s*{_START}', '∶'),
        (rf'{_END}\s*(?:[x×*]|乘以?|\b(?:times|by)\b)\s*{_START}', '×'),
        (rf'{_END}\s*(?:÷|除以|\bdivided by\b)\s*{_START}', '÷'),
        (rf'{_END}\s*(?:\+|加上?|\bplus\b)', '+'),
        (
            rf'(?:≤|小於或?等於|[最至]多|\b(?:less than or equal to|at most)\b)\s*{_START}',
            '≤',
        ),
        (
            rf'(?:≥|大於或?等於|[最至]少|\b(?:greater than or equal to|at least)\b)\s*{_START}',
            '≥',
        ),
        (
            rf'(?:<|[小少低]於|不到|\b(?:(?:less|fewer) than|under|below)\b)\s*{_START}',
            '<',
        ),
        (
            (
                rf'(?:(?<![-=a-z"/])>|[大多高]於|超過|\b(?:(?:more|greater) than|over|above)\b)'
                rf'\s*{_START}'
            ),
            '>',
        ),
        (rf'(?:=|等於|\bequals\b)\s*{_START}', '='),
        (
            (
                rf'(?:(?<![\d%‰年月日分])~|大?約|\b(?:about|around|approximately|roughly)\b)'
                rf'\s*{_START}'
            ),
            '≈',
        ),
        # NOTE: 5-10%, 5%-10% and 百分之五到十 all give both ends in percent
        (rf'(?<!\d)({_NUMBER})~(−?{_NUMBER})([%‰])', r'\1\3~\2\3'),
        (rf'([%‰])~(−?{_NUMBER})(?![\d.%‰年月日分:/])', r'\1~\2\1'),
    )
]


# NOTE: spoken forms with two meanings stay marked: 3點05 is 3.05 or 3:05, 20_26 is 2026 or 20 26
def written(text: str) -> str:
    text = _fold(text)
    text = _HAN_VERSION.sub(_han_version, text)
    text = _HAN_CLOCK.sub(_han_clock, text)
    text = re.sub(r'(?<!\d)(\d+\.\d+)([百千萬億兆]+)', _han_scaled, text)
    text = _HAN_NUMBER.sub(
        lambda match: (
            match[0] if match[0].isdecimal() else _space(match, _han_number(match[0]))
        ),
        text,
    )
    text = _ENGLISH_DECIMALS.sub(_english_decimals, text)
    text = _ENGLISH_FRACTION.sub(_english_fraction, text)
    text = _ENGLISH_RUN.sub(_english_run, text)
    text = re.sub(r'(?<=\d)\s+(?:point|dot)\s+(?=\d)', '.', text)
    text = re.sub(r'\bpoint\s+(?=\d)', '0.', text)
    text = re.sub(
        rf'(?<!\d)(\d+(?:\.\d+)?)\s*({_any(_MAGNITUDES)})\b',
        lambda match: _scaled(match[1], _MAGNITUDES[match[2]]),
        text,
    )
    for pattern, symbol in _NOTATION:
        text = pattern.sub(symbol, text)
    return text


def _fold(text: str) -> str:
    # NOTE: only the ASCII comma groups thousands, and folding would turn 1，500 into 1,500
    text = re.sub(
        r'(?<![\d.,])\d{1,3}(?:,\d{3})+(?![\d]|,\d)',
        lambda match: match[0].replace(',', ''),
        text,
    )
    text = ''.join(map(_fold_character, text)).casefold().replace('臺', '台')
    for pattern, replacement in (
        (r"['\u2019]", ''),
        (r'_', ' '),
        (r'(?m)^\s*(?:[>#*+-]+\s+)+', ' '),
        (r'(?<!\d)[$€£¥]\s*', ''),
        (r'(?<![\d.])\.(?=\d)', '0.'),
        (r'正負|\bplus or minus\b|\+/-', '±'),
        (r'零下', '負'),
        (r'(?<=\d)\s+(?=[萬億兆])', ''),
        (rf'(\d|\b{_any(_ONES)})[\s-]+second\b', r'\1 seconds'),
        (rf'\b({_any(_TENS)})\s+second\b', r'\1 seconds'),
        (rf'\ba\s+(?={_any(_MAGNITUDES)}\b)', 'one '),
        (r'\band a half\b', '1⁄2'),
        (
            r'(?<!\d)(\d{4})([-/])(0?[1-9]|1[0-2])\2(0?[1-9]|[12]\d|3[01])(?!\d)',
            r'\1年\3月\4日',
        ),
    ):
        text = re.sub(pattern, replacement, text)
    # NOTE: phone numbers are grouped only for reading, unlike the ends of a range
    return re.sub(
        r'(?<![\d-])(?:0\d{1,3}(?:[- ]\d{3,4}){2}|0\d{1,3}-\d{6,8}|\d{3}-\d{3}-\d{4})(?![\d-])',
        lambda match: re.sub(r'\D', '', match[0]),
        text,
    )


# NOTE: NFKC alone turns 10² into 102 and 3½ into 31⁄2
def _fold_character(char: str) -> str:
    folded = unicodedata.normalize('NFKC', char)
    if char.isdecimal() or not any(part.isdecimal() for part in folded):
        return folded
    if unicodedata.decomposition(char).startswith('<super>'):
        return f'^{folded}'
    return _pad(folded)


def _pad(text: str) -> str:
    return f' {text} '


# NOTE: a hyphen before an ASCII digit may be a sign or a range, so it must stay attached
def _space(match: re.Match[str], number: str) -> str:
    return f'{number} ' if match[0][0].isdecimal() else _pad(number)


def _scaled(number: str, scale: int) -> str:
    value = Decimal(number) * scale
    return str(int(value)) if value == int(value) else f'{value.normalize():f}'


def _han_scaled(match: re.Match[str]) -> str:
    scale = 1
    for char in match[2]:
        scale *= _HAN_WEIGHTS[char]
    return _space(match, _scaled(match[1], scale))


def _han_digits(run: str) -> str:
    return ''.join(str(_HAN_DIGITS.get(char, char)) for char in run)


def _han_number(run: str) -> str:
    counted = any(char in _HAN_WEIGHTS for char in run)
    adjacent = [
        index
        for index, pair in enumerate(pairwise(run), start=1)
        if all(_HAN_DIGITS.get(char) for char in pair)
    ]
    if counted and len(adjacent) > 1:
        return ' '.join(
            str((_HAN_DIGITS | _HAN_WEIGHTS).get(char, char)) for char in run
        )
    if len(adjacent) == 1 and (counted or len(run) == 2):
        index = adjacent[0]
        # NOTE: 七八十 is 70 to 80 and 十五六 is 15 to 16, never 780 or 156
        if _HAN_DIGITS[run[index]] == _HAN_DIGITS[run[index - 1]] + 1:
            first = _han_number(run[:index] + run[index + 1 :])
            last = _han_number(run[: index - 1] + run[index:])
            return f'{first}~{last}'
        if counted:
            return f'{_han_number(run[:index])} {_han_number(run[index:])}'
    return str(_han_value(run)) if counted else _han_digits(run)


def _han_value(run: str) -> int:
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
    # NOTE: a digit straight after a unit counts the next unit down, so 一百五 is 150
    weight = _HAN_WEIGHTS.get(run[-2:-1], 10)
    return total + section + number * weight // 10


def _han_version(match: re.Match[str]) -> str:
    if any(char in _HAN_WEIGHTS for char in match[0]):
        return match[0]
    return _space(match, '.'.join(map(_han_digits, match[0].split('點'))))


def _han_clock(match: re.Match[str]) -> str:
    hour, separator, tail, count = match.groups()
    hour = _han_number(hour)
    if tail in _MINUTES:
        return _space(match, f'{hour}時{_MINUTES[tail]}')
    unit = '' if tail == count else '分'
    if separator == '點':
        if not any(char in _HAN_WEIGHTS for char in count):
            return _space(match, f'{hour}點{_han_digits(count)}{unit}')
        if count[-1] in _HAN_SCALES and all(char in _HAN_DIGITS for char in count[:-1]):
            decimal = f'{hour}.{_han_digits(count[:-1]) or 0}'
            return _space(match, _scaled(decimal, _HAN_SCALES[count[-1]]))
    minutes = _han_number(count)
    if minutes.isdecimal() and int(minutes) < 60:
        return _space(match, f'{hour}時{minutes:0>2}')
    return _space(match, f'{hour}時00 {minutes}{unit}')


def _english_below_hundred(words: str) -> int:
    return sum(_WORDS[word] for word in re.findall('[a-z]+', words))


def _english_groups(words: str) -> list[str]:
    return [
        str(_english_below_hundred(match[0]))
        for match in re.finditer(_BELOW_HUNDRED, words)
    ]


def _english_decimals(match: re.Match[str]) -> str:
    return f' point {"".join(_english_groups(match[1]))} '


def _english_fraction(match: re.Match[str]) -> str:
    return _pad(f'{_ONES[match[1]]}⁄{_ORDINALS.get(match[2], 2)}')


def _english_run(match: re.Match[str]) -> str:
    text = ''
    current = end = 0
    smallest = 1
    for chunk in _ENGLISH_CHUNK.finditer(match[0]):
        value, magnitude = 0, 1
        for word in re.findall('[a-z]+', chunk[0]):
            if word == 'hundred':
                value *= 100
            elif word in _MAGNITUDES:
                magnitude = _MAGNITUDES[word]
            else:
                value += _WORDS.get(word, 0)
        if value and value * magnitude < smallest:
            current += value * magnitude
        else:
            if end:
                joined = 'and' not in match[0][end : chunk.start()]
                text += f'{current}{"_" if joined else " and "}'
            current = value * magnitude
        smallest = magnitude
        end = chunk.end()
    return _pad(f'{text}{current}')
