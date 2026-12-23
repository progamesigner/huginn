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
