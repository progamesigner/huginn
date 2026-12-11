from uuid import UUID


def parse_guid(text: str | None) -> UUID | None:
    """The id `text` spells, or None when it spells no id."""
    try:
        return None if text is None else UUID(text)
    except ValueError:
        return None
