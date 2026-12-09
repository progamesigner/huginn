import hashlib

from app.contracts.auth import ApiClient


def user_channel_prefix(key: str) -> str:
    return f'http:{len(key)}:{key}:user:'


def conversation_channel(client: ApiClient) -> str:
    """The channel an HTTP caller's conversations are stored under."""
    if client.asserted_user is None:
        return client.key
    digest = hashlib.sha256(client.asserted_user.encode()).hexdigest()
    return f'{user_channel_prefix(client.key)}{digest}'


def conversation_lock_key(channel: str, chat: str) -> str:
    """Shared Redis lock key serializing all turns and wakeups on one conversation."""
    return f'huginn:conv:{channel}:{chat}:lock'
