from urllib.parse import unquote, urlsplit

from httpx2 import URL, InvalidURL


def checked_url(value: str, *, allow_http: bool = False, path_prefix: str = '/') -> URL:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('URL control characters are forbidden')
    raw_path = urlsplit(value).path
    if (
        any(token in raw_path.lower() for token in ('%2f', '%5c', '%25'))
        or '\\' in raw_path
        or '..' in unquote(raw_path).split('/')
        or ';' in unquote(raw_path)
        or any(ord(char) < 32 for char in unquote(raw_path))
    ):
        raise ValueError('ambiguous URL path is forbidden')
    try:
        url = URL(value)
    except InvalidURL:
        raise ValueError('invalid URL') from None
    if url.username or url.password:
        raise ValueError('URL credentials are forbidden')
    if url.scheme != 'https' and not (url.scheme == 'http' and allow_http):
        raise ValueError('HTTPS is required')
    if not url.host:
        raise ValueError('URL host is required')
    path = unquote(url.path)
    prefix = path_prefix.rstrip('/') or '/'
    if prefix != '/' and path != prefix and not path.startswith(prefix + '/'):
        raise ValueError('URL is outside the authorized path prefix')
    return url
