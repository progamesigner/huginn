from app.exts.github.webhooks import push_facts


def push_prompt(body: bytes, repository: str) -> str | None:
    facts = push_facts(body, repository)
    if facts is None:
        return None
    return (
        'GitHub push received.\n'
        f'Repository: {facts["repository"]}\n'
        f'Ref: {facts["ref"]}\n'
        f'Before: {facts["before"]}\n'
        f'After: {facts["after"]}'
    )
