
import asyncio
import ipaddress
import socket
import ssl
from urllib.parse import urljoin, urlsplit

import aiohttp
import certifi
from aiohttp.abc import AbstractResolver


MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5


class URLSecurityError(ValueError):
    """Raised when a URL targets a restricted or unsafe destination."""


USER_AGENT = (
    "Mozilla/5.0 (compatible; InsightLens/1.0; "
    "+https://insight-lens-2-0.vercel.app)"
)


def is_public_ip(value: str) -> bool:
    """Return True only for globally routable public IP addresses."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False

    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return is_public_ip(str(address.ipv4_mapped))

        if address.sixtofour is not None:
            return False

        if address.teredo is not None:
            return False

    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )



def validate_url(url: str) -> str:
    """Validate URL syntax and reject unsafe destinations."""
    if not isinstance(url, str) or not url:
        raise ValueError("A URL is required.")

    if url != url.strip():
        raise ValueError("URL cannot contain surrounding whitespace.")

    if "\\" in url or any(ord(char) < 32 for char in url):
        raise ValueError("Invalid URL.")

    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()

        if scheme not in ("http", "https"):
            raise ValueError("Only HTTP and HTTPS URLs are supported.")

        if not parsed.netloc or not parsed.hostname:
            raise ValueError("Invalid URL.")

        if parsed.username is not None or parsed.password is not None:
            raise ValueError("URLs containing credentials are not allowed.")

        port = parsed.port
        if port is not None:
            allowed_port = 80 if scheme == "http" else 443
            if port != allowed_port:
                raise ValueError("Non-standard ports are not allowed.")

        hostname = parsed.hostname.lower().rstrip(".")

        if not hostname or "%" in hostname:
            raise ValueError("Invalid hostname.")

        # Reject localhost and its subdomains.
        if hostname == "localhost" or hostname.endswith(".localhost"):
            raise URLSecurityError(
                "Localhost addresses are blocked."
            )

        # Reject ambiguous numeric IP representations.
        # Examples: 2130706433, 0177.0.0.1, 0x7f000001
        if all(char in "0123456789." for char in hostname):
            try:
                ipaddress.ip_address(hostname)
            except ValueError as exc:
                raise URLSecurityError(
                    "Ambiguous numeric hostnames are not allowed."
                ) from exc

        elif hostname.startswith("0x") or hostname.isdigit():
            raise URLSecurityError(
                "Ambiguous numeric hostnames are not allowed."
            )

        # Validate IP literals immediately.
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None

        if address is not None and not is_public_ip(str(address)):
            raise URLSecurityError(
                "Private or restricted network addresses are blocked."
            )

        return url

    except ValueError:
        raise


class PublicOnlyResolver(AbstractResolver):
    """Resolve hostnames and reject any restricted IP address."""

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: int = socket.AF_INET,
    ):
        loop = asyncio.get_running_loop()

        try:
            records = await loop.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
                family=family,
            )
        except OSError:
            raise

        if not records:
            raise OSError(
                "The hostname did not resolve to a public address."
            )

        results = []
        seen = set()

        for record in records:
            address = record[4][0]

            if not is_public_ip(address):
                raise URLSecurityError(
                    "The hostname resolves to a restricted network address."
                )

            key = (record[0], address, record[4][1])

            if key in seen:
                continue

            seen.add(key)

            results.append(
                {
                    "hostname": host,
                    "host": address,
                    "port": record[4][1],
                    "family": record[0],
                    "proto": record[2],
                    "flags": record[3],
                }
            )

        return results

    async def close(self):
        pass


async def _fetch_public_url(url: str):
    """Fetch a public URL while validating every redirect."""

    validate_url(url)

    timeout = aiohttp.ClientTimeout(
        total=20,
        connect=8,
        sock_read=12,
    )

    ssl_context = ssl.create_default_context(
        cafile=certifi.where()
    )

    connector = aiohttp.TCPConnector(
        resolver=PublicOnlyResolver(),
        use_dns_cache=False,
        force_close=True,
        limit=1,
        family=socket.AF_UNSPEC,
        ssl=ssl_context,
    )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    }

    async with aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        trust_env=False,
        auto_decompress=True,
        headers=headers,
    ) as session:

        current_url = url

        for redirect_count in range(MAX_REDIRECTS + 1):
            validate_url(current_url)

            async with session.get(
                current_url,
                allow_redirects=False,
            ) as response:

                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")

                    if not location:
                        raise RuntimeError(
                            "The website returned an invalid redirect."
                        )

                    if redirect_count >= MAX_REDIRECTS:
                        raise RuntimeError(
                            "Too many redirects."
                        )

                    current_url = urljoin(current_url, location)
                    validate_url(current_url)
                    continue

                response.raise_for_status()

                content_length = response.headers.get("Content-Length")

                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                    except ValueError as exc:
                        raise RuntimeError(
                            "The website returned an invalid content length."
                        ) from exc

                    if declared_length < 0:
                        raise RuntimeError(
                            "The website returned an invalid content length."
                        )

                    if declared_length > MAX_RESPONSE_BYTES:
                        raise RuntimeError(
                            "The website response exceeds the 5 MB limit."
                        )

                body = bytearray()

                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)

                    if len(body) > MAX_RESPONSE_BYTES:
                        raise RuntimeError(
                            "The website response exceeds the 5 MB limit."
                        )

                encoding = response.charset or "utf-8"

                try:
                    html = bytes(body).decode(encoding, errors="replace")
                except LookupError:
                    html = bytes(body).decode("utf-8", errors="replace")

                return html, str(response.url)

        raise RuntimeError("Unable to fetch the website.")


def fetch_public_url(url: str):
    """Synchronous entry point for safely fetching a public URL."""

    try:
        validate_url(url)
        return asyncio.run(_fetch_public_url(url))

    except URLSecurityError:
        raise

    except RuntimeError:
        raise

    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        OSError,
        ValueError,
    ) as exc:
        raise RuntimeError(
            "Unable to fetch this website. Please check the URL and try again."
        ) from exc
