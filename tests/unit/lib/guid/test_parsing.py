from uuid import UUID

from lib.guid import parse_guid


def test_parse_guid_reads_an_id_and_answers_none_for_anything_else() -> None:
    text = '01a2641a-4c3a-74e1-8e20-6cefbdf4ea7d'

    assert parse_guid(text) == UUID(text)
    assert parse_guid('alice') is None
    assert parse_guid(None) is None
