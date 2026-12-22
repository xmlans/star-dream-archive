"""Outbound address checks (design section 11, SSRF).

``check_url`` validates a URL before Star Dream connects to it: http/https
only, no credentials in the URL, and every address the host resolves to must
be public, unless the host or address is on the allowlist (admin-trusted
private endpoints such as an in-cluster MinIO).

``SafeResolver`` applies the same rule inside aiohttp at connect time, so a DNS
answer that changes after the check (rebinding) cannot reach a private address.
aiobotocore offers no such hook; for S3 endpoints the check runs when the
endpoint is saved and before each probe, and only superusers can set them.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from urllib.parse import urlsplit

from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]


class UnsafeUrlError(ValueError):
    """URL rejected. ``code``: invalid_url, scheme_not_allowed, https_required,
    dns_failed or address_not_allowed."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _parse_ip(text: str) -> IPAddress | None:
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


_EMBEDDED_V4 = (
    ipaddress.ip_network("::/96"),  # IPv4-compatible (deprecated)
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64
    ipaddress.ip_network("::ffff:0:0:0/96"),  # SIIT IPv4-translated
)

# Deprecated site-local space: ``is_global`` still reports it as public.
_NEVER_PUBLIC = (ipaddress.ip_network("fec0::/10"),)


_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


def is_public_ip(ip: IPAddress) -> bool:
    """Globally routable unicast address.

    IPv6 forms that embed an IPv4 address (IPv4-compatible, NAT64, SIIT, 6to4) are
    judged by the embedded address, since ``is_global`` reports them as public
    even when they wrap a private IPv4 address.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: ipaddress.IPv4Address | None = None
        if any(ip in net for net in _EMBEDDED_V4):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _SIX_TO_FOUR:
            embedded = ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)
        if embedded is not None and not is_public_ip(embedded):
            return False
        if any(ip in net for net in _NEVER_PUBLIC):
            return False
    return ip.is_global and not ip.is_multicast


class EndpointPolicy:
    """Allowlist of host names and networks that may be private."""

    def __init__(self, allowlist: Iterable[str] = ()):
        hosts: set[str] = set()
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in allowlist:
            entry = raw.strip().lower().rstrip(".")
            if entry.startswith("[") and entry.endswith("]"):
                entry = entry[1:-1]
            if not entry:
                continue
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                hosts.add(entry)
        self.hosts = frozenset(hosts)
        self.networks = tuple(networks)

    def host_allowlisted(self, host: str) -> bool:
        """Host name, or literal address inside an allowlisted network."""
        name = host.strip().lower().rstrip(".")
        if name.startswith("[") and name.endswith("]"):
            name = name[1:-1]
        if name in self.hosts:
            return True
        ip = _parse_ip(name)
        return ip is not None and any(ip in net for net in self.networks)

    def ip_allowed(self, host: str, ip_text: str) -> bool:
        """May we connect to ``ip_text`` for ``host``?"""
        if self.host_allowlisted(host):
            return True
        ip = _parse_ip(ip_text)
        if ip is None:
            return False
        if any(ip in net for net in self.networks):
            return True
        return is_public_ip(ip)


async def _system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


async def check_url(
    url: str,
    policy: EndpointPolicy,
    *,
    require_https: bool = False,
    resolver: Resolver | None = None,
) -> None:
    """Raise UnsafeUrlError unless ``url`` may be connected to."""
    if not isinstance(url, str) or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url
    ):
        raise UnsafeUrlError("invalid_url", "whitespace or control characters in URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError("invalid_url", str(exc)) from exc

    if parts.scheme not in ("http", "https"):
        raise UnsafeUrlError("scheme_not_allowed", parts.scheme)

    host = parts.hostname
    if not host or parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("invalid_url", "missing host or credentials in URL")

    allowlisted = policy.host_allowlisted(host)
    if require_https and parts.scheme != "https" and not allowlisted:
        raise UnsafeUrlError("https_required", host)
    if allowlisted:
        return

    literal = _parse_ip(host)
    if literal is not None:
        addresses = [str(literal)]
    else:
        port = port or (443 if parts.scheme == "https" else 80)
        try:
            addresses = await (resolver or _system_resolve)(host, port)
        except (OSError, UnicodeError) as exc:
            raise UnsafeUrlError("dns_failed", host) from exc
        if not addresses:
            raise UnsafeUrlError("dns_failed", host)

    for address in addresses:
        if not policy.ip_allowed(host, address):
            raise UnsafeUrlError("address_not_allowed", f"{host} -> {address}")


class SafeResolver(AbstractResolver):
    """aiohttp resolver that drops answers the policy does not allow."""

    def __init__(self, policy: EndpointPolicy, inner: AbstractResolver | None = None):
        self._policy = policy
        self._inner = inner or DefaultResolver()

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,  # pylint: disable=no-member
    ) -> list[ResolveResult]:
        answers = await self._inner.resolve(host, port, family)
        allowed = [a for a in answers if self._policy.ip_allowed(host, a["host"])]
        if not allowed:
            raise OSError(f"address not allowed for {host}")
        return allowed

    async def close(self) -> None:
        await self._inner.close()
