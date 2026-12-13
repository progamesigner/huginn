import pytest
from pydantic import ValidationError

from app.features.interactions.entities import InteractionSpec, ResponseInput


def test_options_need_choices_and_questions_allow_free_text() -> None:
    with pytest.raises(ValidationError):
        InteractionSpec(kind='options', prompt='Choose')
    assert InteractionSpec(kind='ask_user', prompt='Why?').free_text
    with pytest.raises(ValidationError):
        InteractionSpec(kind='ask_user', prompt='Why?', free_text=False)


@pytest.mark.parametrize('payload', [{}, {'index': 0, 'text': 'yes'}, {'index': -1}])
def test_response_requires_exactly_one_answer(payload: dict[str, int | str]) -> None:
    with pytest.raises(ValidationError):
        ResponseInput.model_validate(payload)
