from itertools import product
from time import process_time

import pytest

from app.exts.speech.verbatim import compare

_ZH = '明天早上十點在台北車站東三門集合，記得帶身分證，不要遲到，因為火車不會等人。'
_EN = (
    'The meeting moved to Thursday afternoon, so please send the slides before noon'
    ' and do not forget the budget sheet.'
)


@pytest.mark.parametrize(
    ('text', 'transcript'),
    [
        ('Hello, World!', 'hello world'),
        ("Don't stop", 'don\u2019t stop.'),
        ('**重點**：今天，星期三，放假?', '重點，今天星期三放假'),
        ('臺灣有 2 個', '台灣有兩個'),
        ('It costs $1,500.', 'It costs fifteen hundred'),
        ('In 2026, 105 people', 'in twenty twenty-six, one hundred and five people'),
        ('the 21st day', 'the twenty-first day'),
        ('3 million users', '3,000,000 users'),
        ('version 5.6', 'version five point six'),
        ('room 007', 'room zero zero seven'),
        ('共 25% 的人', '共百分之二十五的人'),
        ('about 25% of it', 'about twenty-five percent of it'),
        ('3.5 公里', '三點五公里'),
        ('會議 3:30 開始', '會議三點三十分開始'),
        ('2026年12月25日', '二〇二六年十二月二十五日'),
        ('約 10 萬人', '約十萬人'),
        ('35,000 元', '三萬五千元'),
        ('120,000,000', '一億兩千萬'),
        ('305', '三百零五'),
        ('3:30 開會', '三點半開會'),
        ('3:05 開會', '三點零五分開會'),
        ('3:05 開會', '三點零五開會'),
        ('3.05 公尺', '三點零五公尺'),
        ('10:00 開門', '十點整開門'),
        ('meet at 3:30', 'meet at three thirty'),
        ('meet at 10:00', "meet at ten o'clock"),
        ('溫度 -5 度', '溫度零下五度'),
        ('-5 degrees', 'minus five degrees'),
        ('下跌 -2.5%', '下跌負百分之二點五'),
        ('誤差 ±3', '誤差正負三'),
        ('it costs $1.50 now', 'it costs one dollar and fifty cents now'),
        ('3.5 萬人', '三萬五千人'),
        ('3.5 million users', 'three million five hundred thousand users'),
        ('一百五', '150'),
        ('一萬五', '15,000'),
        ('1/2 杯', '二分之一杯'),
        ('5-10 人', '五到十人'),
        ('pages 5-10', 'pages five to ten'),
        ('比數 3:2', '比數三比二'),
        ('2026-12-25', '二〇二六年十二月二十五日'),
        ('電話 0912-345-678', '電話零九一二三四五六七八'),
        ('version 1.2.3', 'version one point two point three'),
        ('版本 1.2.3', '版本一點二點三'),
        ('a 5 second delay', 'a five second delay'),
        ('a 20 second delay', 'a twenty second delay'),
        ('COVID-19', 'covid nineteen'),
        ('December 25, 2026', 'December twenty-fifth twenty twenty-six'),
        ('in 1905', 'in nineteen oh five'),
        ('at 3:05', 'at three oh five'),
        ('5-10%', '百分之五到十'),
        ('3-5 萬', '三到五萬'),
        ('-5 萬元', '負五萬元'),
        ('-1.2 億', '負一億兩千萬'),
        ('5,000 and 6,000', 'five thousand and six thousand'),
        ('2+3=5', 'two plus three equals five'),
        ('≥ 18 歲', '大於等於十八歲'),
        ('~5 km', 'about five km'),
        ('1920x1080', '1920 by 1080'),
        ('3½ cups', 'three and a half cups'),
        ('9/28 出發', '九月二十八日出發'),
        ('10:30-11:30', '十點半到十一點半'),
        ('- 5 個蘋果', '五個蘋果'),
    ],
)
def test_formatting_is_not_a_difference(text: str, transcript: str) -> None:
    for drift in (compare(text, transcript), compare(transcript, text)):
        assert drift.faithful
        assert drift.differing == 0


@pytest.mark.parametrize(
    ('text', 'transcript'),
    [
        (_ZH, _ZH.replace('因為火車不會等人', '')),
        (_EN, _EN.replace(' and do not forget the budget sheet', '')),
        (_EN, f'Sure, here is the text you asked for. {_EN}'),
        (_ZH, _ZH.replace('十', '九')),
        (f'{_EN} It costs 1500.', f'{_EN} It costs 15000.'),
        ('不要去那裡', '要去那裡'),
        ('What is the capital of France?', 'It is Paris.'),
        ('你好嗎？', '我很好，謝謝。'),
        (_EN, _ZH),
        (_EN, ''),
        ('價格是 3.5 元', '價格是三十五元'),
        ('It costs $1.50 today', 'It costs one hundred fifty today'),
        ('版本 1.23', '版本十二點三'),
        ('溫度 -5 度', '溫度五度'),
        ('漲了 25%', '漲了二十五'),
        ('漲了 25%', '漲了千分之二十五'),
        ('買 1、50 個', '買 150 個'),
        ('rooms 1, 50', 'rooms 150'),
        ('買 1，500 個', '買 1500 個'),
        ('5-10 人', '510 人'),
        ('5-10 人', '5/10 人'),
        ('5-10 人', '五、十人'),
        ('3:30 開會', '三點三開會'),
        ('3:05 開會', '三點五開會'),
        ('version 1.10', 'version one point one'),
        ('誤差 ±3', '誤差三'),
        ('需要 <5 分鐘', '需要 5 分鐘'),
        ('5 月', '5 日'),
        ('10²', '102'),
        ('3½ 杯', '31/2 杯'),
        ('一百五', '105'),
        ('-5 萬元', '五萬元'),
        ('-1.2 億', '一億兩千萬'),
        ('-$5', '$5'),
        ('-5 million', 'five million'),
        ('2+3', '2 3'),
        ('10-20%', '10-20'),
        ('1.50', '1.5'),
        ('0.5', '零五'),
        ('1/4', '14'),
        ('五千、六千', '一萬一千'),
        ('七八十人', '780 人'),
        ('兩三個', '23 個'),
        ('五六個', '56 個'),
    ],
)
def test_other_words_or_numbers_are_unfaithful(text: str, transcript: str) -> None:
    assert not compare(text, transcript).faithful


@pytest.mark.parametrize(
    ('text', 'transcript'),
    [(_ZH, _ZH.replace('記得', '請記得')), (_EN, _EN.replace('sheet', 'sheets'))],
)
def test_a_single_changed_word_in_a_long_text_is_a_counted_drift(
    text: str,
    transcript: str,
) -> None:
    drift = compare(text, transcript)

    assert drift.faithful
    assert drift.differing == 1


_HAN = '零一二三四五六七八九'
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


def _han(value: int) -> str:
    if value < 10:
        return _HAN[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return f'{_HAN[tens] if tens > 1 else ""}十{_HAN[ones] if ones else ""}'
    hundreds, rest = divmod(value, 100)
    gap = '零' if 0 < rest < 10 else '一' if 10 <= rest < 20 else ''
    return f'{_HAN[hundreds]}百{gap}{_han(rest) if rest else ""}'


def _english(value: int) -> str:
    if value < 20:
        return _ONES[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return _TENS[tens - 2] + (f'-{_ONES[ones]}' if ones else '')
    hundreds, rest = divmod(value, 100)
    return f'{_ONES[hundreds]} hundred' + (f' and {_english(rest)}' if rest else '')


type Fact = tuple[str, int, str, str]


def _forms(fact: Fact) -> list[str]:
    sign, whole, fraction, percent = fact
    written = f'{sign}{whole}{"." if fraction else ""}{fraction}{percent}'
    han = _han(whole) + ('點' if fraction else '')
    han += ''.join(_HAN[int(digit)] for digit in fraction)
    english = _english(whole) + (' point' if fraction else '')
    english += ''.join(f' {_ONES[int(digit)]}' for digit in fraction)
    return [
        written,
        ('負' if sign else '') + ('百分之' if percent else '') + han,
        ('minus ' if sign else '') + english + (' percent' if percent else ''),
    ]


# NOTE: the wholes and fractions share digits, so a moved point gives another listed fact
def test_only_the_same_number_is_ever_accepted() -> None:
    facts = [
        *product(
            ('', '-'),
            (1, 12, 15, 123, 150),
            ('', '3', '23'),
            ('', '%'),
        ),
    ]
    spoken = [(fact, form) for fact in facts for form in _forms(fact)]
    text = '今天報告的數值是 {} ，請記下來。'

    wrong = [
        (source, transcript)
        for fact in facts
        for source in _forms(fact)[:1]
        for other, transcript in spoken
        if compare(text.format(source), text.format(transcript)).faithful
        is not (fact == other)
    ]

    assert wrong == []


def test_joining_two_numbers_is_never_accepted() -> None:
    pairs = product((1, 5, 12, 20, 100), (2, 10, 50, 300))
    wrong = [
        (source, transcript)
        for first, second in pairs
        for source in (f'{first}, {second}', f'{_han(first)}、{_han(second)}')
        for transcript in (f'{first}{second}', f'{first}.{second}', f'{first + second}')
        if compare(source, transcript).faithful or compare(transcript, source).faithful
    ]

    assert wrong == []


@pytest.mark.parametrize('year', [1984, 1999, 2010, 2026, 2045])
def test_a_year_read_in_pairs_or_digit_by_digit_is_the_same(year: int) -> None:
    first, second = divmod(year, 100)

    assert compare(f'in {year}', f'in {_english(first)} {_english(second)}').faithful
    assert compare(
        f'{year}年',
        f'{"".join(_HAN[int(d)] for d in str(year))}年',
    ).faithful


@pytest.mark.parametrize(
    'text',
    ['5' * 4096, '七八' * 2048, f'{"七八" * 2047}十', 'one ' * 1024, '三點五分' * 1024],
)
def test_an_unusual_run_of_numbers_is_compared_quickly(text: str) -> None:
    started = process_time()

    assert compare(text, text).faithful
    assert process_time() - started < 5
