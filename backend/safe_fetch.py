import re
import asyncio
import ipaddress
import socket
import ssl
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
import certifi

MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130 Safari/537.36"
)


def is_public_ip(address: str) -> bool:
    """Accept only globally routable IP addresses."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])

        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped:
                return is_public_ip(str(ip.ipv4_mapped))
            if ip.sixtofour is not None or ip.teredo is not None:
                return False

        return (
            ip.is_global
            and not ip.is_private
            and not ip.is_loopback
            and not ip.is_link_local
            and not ip.is_multicast
            and not ip.is_reserved
            and not ip.is_unspecified
        )
    except ValueError:
        return False


def validate_url(url: str) -> str:
    """Validate URL syntax, scheme, credentials and destination port."""
    if not isinstance(url, str) or not url:
        raise ValueError("A valid webpage URL is required.")

    if url != url.strip():
        raise ValueError("Invalid whitespace in URL.")

    if "\\" in url or any(ord(char) < 32 for char in url):
        raise ValueError("Invalid characters in URL.")

    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid webpage URL.") from exc

    if scheme not in ("http", "https"):
        raise ValueError("Only HTTP and HTTPS webpages are supported.")

    if not host or not parsed.netloc:
        raise ValueError("A valid webpage hostname is required.")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing credentials are not allowed.")

    expected_port = 443 if scheme == "https" else 80

    if port is not None and port != expected_port:
        raise ValueError("Only standard HTTP and HTTPS ports are allowed.")

    labels = host.rstrip(".").split(".")
    numeric_candidate = all(
        label.isdigit()
        or re.fullmatch(r"0x[0-9a-f]+", label, re.IGNORECASE)
        for label in labels
    )
    if numeric_candidate:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("Ambiguous numeric hostnames are not allowed.")
    
    

    if not host or "%" in host:
        raise ValueError("Invalid webpage hostname.")

    # IP literals bypass DNS resolution in aiohttp, so validate them here.
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(str(ip)):
            raise ValueError("Private or restricted network addresses are blocked.")

    return url


class PublicOnlyResolver(AbstractResolver):
    """Resolve hostnames and reject any non-public DNS result."""

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ):
        loop = asyncio.get_running_loop()

        records = await loop.getaddrinfo(
            host,
            port,
            family=family,
            type=socket.SOCK_STREAM,
        )

        results = []
        seen = set()

        for address_family, _, proto, _, sockaddr in records:
            address = sockaddr[0]

            if not is_public_ip(address):
                raise OSError(
                    "The hostname resolves to a restricted network address."
                )

            key = (address_family, address)

            if key in seen:
                continue

            seen.add(key)

            results.append({
                "hostname": host,
                "host": address,
                "port": port,
                "family": address_family,
                "proto": proto,
                "flags": 0,
            })

        if not results:
            raise OSError("The hostname did not resolve to a public address.")

        return results

    async def close(self):
        pass


async def _fetch_public_url(url: str):
    current_url = validate_url(url)

    timeout = aiohttp.ClientTimeout(
        total=20,
        connect=8,
        sock_read=12,
    )
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(
        resolver=PublicOnlyResolver(),
    use_dns_cache=False,
    force_close=True,
    limit=1,
    family=socket.AF_UNSPEC,
    ssl=ssl_context,
    )

    async with aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        trust_env=False,
        auto_decompress=True,
        headers={"User-Agent": USER_AGENT},
    ) as session:

        for redirect_count in range(MAX_REDIRECTS + 1):

            async with session.get(
                current_url,
                allow_redirects=False,
            ) as response:

                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")

                    if not location:
                        raise RuntimeError(
                            "The webpage returned an invalid redirect."
                        )

                    if redirect_count >= MAX_REDIRECTS:
                        raise RuntimeError(
                            "Too many webpage redirects."
                        )

                    next_url = urljoin(current_url, location)
                    current_url = validate_url(next_url)
                    continue

                response.raise_for_status()

                content_length = response.headers.get("Content-Length")

                if content_length:
                    try:
                        if int(content_length) > MAX_RESPONSE_BYTES:
                            raise RuntimeError(
                                "The webpage is too large to process."
                            )
                    except ValueError:
                        raise RuntimeError(
                            "The webpage returned an invalid content length."
                        )

                body = bytearray()

                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)

                    if len(body) > MAX_RESPONSE_BYTES:
                        raise RuntimeError(
                            "The webpage exceeds the allowed download size."
                        )

                encoding = response.charset or "utf-8"

                return body.decode(encoding, errors="replace"), str(response.url)

        raise RuntimeError("Unable to retrieve the webpage.")


def fetch_public_url(url: str):
    """Synchronous entry point for the existing FastAPI pipeline."""
    validate_url(url)

    try:
        return asyncio.run(_fetch_public_url(url))

    except RuntimeError:
        raise

    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(
            "Could not safely retrieve this webpage. "
            "Check the URL and try again."
        ) from exc
