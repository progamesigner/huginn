import asyncio
import socket
from collections.abc import Awaitable, Callable
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

type Resolver = Callable[[str, int], Awaitable[tuple[str, ...]]]


async def resolve(host: str, port: int) -> tuple[str, ...]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host,
        port,
        type=socket.SOCK_STREAM,
    )
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos))


def is_public(address: str) -> bool:
    ip = ip_address(address.split('%', 1)[0])
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in ip_network('64:ff9b::/96') or int(ip) <= 0xFFFFFFFF:
            ip = IPv4Address(int(ip) & 0xFFFFFFFF)
        elif (
            ip.sixtofour is not None
            or ip.teredo is not None
            or ip.is_site_local
            or ip in ip_network('64:ff9b:1::/48')
        ):
            return False
    return ip.is_global and not ip.is_multicast
