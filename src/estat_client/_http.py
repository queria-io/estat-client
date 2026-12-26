"""HTTP fetching with retries, using only the standard library."""

import contextlib
import hashlib
import http.client
import logging
import ssl
import time
from collections.abc import Callable, Collection, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

logger = logging.getLogger("estat_client")

T = TypeVar("T")

DEFAULT_TIMEOUT = 60
# Waits 5, 10, 20 and 40 seconds between attempts.
DEFAULT_RETRIES = 4
DEFAULT_BACKOFF = 5.0
DEFAULT_MAX_WAIT = 60.0


def _is_transient(error: Exception, retry_status: Collection[int]) -> bool:
    if isinstance(error, HTTPError):
        return error.code >= 500 or error.code == 429 or error.code in retry_status
    # An untrusted certificate stays untrusted.
    if isinstance(error, URLError) and isinstance(error.reason, ssl.SSLCertVerificationError):
        return False
    # Dropped connections and timeouts are OSError; a truncated
    # body (IncompleteRead) is HTTPException.
    return isinstance(error, (OSError, http.client.HTTPException))


def request(
    req: Request,
    read: Callable[[http.client.HTTPResponse], T],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    max_wait: float = DEFAULT_MAX_WAIT,
    retry_status: Collection[int] = (),
    label: str | None = None,
) -> T:
    """Send ``req`` and return ``read(response)``, retrying transient failures.

    5xx, 429, dropped connections, timeouts and truncated bodies are retried.
    ``retry_status`` adds status codes to retry. Other exceptions raised inside
    ``read`` propagate at once. ``label`` replaces the URL in log messages; use
    it when the URL holds a credential.
    """
    for attempt in range(retries + 1):
        try:
            with urlopen(req, timeout=timeout) as response:
                return read(response)
        except Exception as error:
            if not _is_transient(error, retry_status) or attempt == retries:
                raise
            wait = min(backoff * 2**attempt, max_wait)
            logger.warning("retry in %.0fs: %s (%s)", wait, label or req.full_url, error)
            time.sleep(wait)
    raise AssertionError("unreachable")


def _headers(user_agent: str | None, headers: dict[str, str] | None = None) -> dict[str, str]:
    return {**(headers or {}), **({"User-Agent": user_agent} if user_agent else {})}


def fetch(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    user_agent: str | None = None,
    **options,
) -> bytes:
    """Return the body of ``url``. ``options`` go to :func:`request`."""
    return request(Request(url, headers=_headers(user_agent, headers)), lambda r: r.read(), **options)


def _save(response, path: Path, chunk_size: int) -> tuple[int, str]:
    """Stream the body to ``path``; return its size and SHA-256."""
    digest = hashlib.sha256()
    written = 0
    with replacing(path) as partial, partial.open("wb") as handle:
        while block := response.read(chunk_size):
            handle.write(block)
            digest.update(block)
            written += len(block)
        expected = response.headers.get("Content-Length")
        if expected is not None and written != int(expected):
            raise http.client.IncompleteRead(b"", int(expected) - written)
    return written, digest.hexdigest()


def _conditions(previous: dict | None, path: Path) -> dict[str, str]:
    if not previous or not path.exists():
        return {}
    pairs = (("If-None-Match", previous.get("etag")), ("If-Modified-Since", previous.get("last_modified")))
    return {key: value for key, value in pairs if value}


def fetch_file(
    url: str,
    path: Path,
    *,
    previous: dict | None = None,
    user_agent: str | None = None,
    chunk_size: int = 1 << 20,
    **options,
) -> dict:
    """Download ``url`` to ``path`` and return a record of the file.

    The record holds url, sha256, bytes, media_type, retrieved_at (UTC), etag
    and last_modified. Pass the last record as ``previous`` to send a
    conditional GET: on 304, ``previous``
    is returned and nothing is downloaded. The folder of ``path`` is created
    when missing.
    """
    conditions = _conditions(previous, path)
    path.parent.mkdir(parents=True, exist_ok=True)

    def save(response) -> dict:
        size, sha256 = _save(response, path, chunk_size)
        return {
            "url": url,
            "sha256": sha256,
            "bytes": size,
            "media_type": response.headers.get_content_type(),
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "etag": response.headers.get("ETag"),
            "last_modified": response.headers.get("Last-Modified"),
        }

    try:
        return request(Request(url, headers=_headers(user_agent, conditions)), save, **options)
    except HTTPError as error:
        if error.code == 304 and conditions and previous:
            return previous
        raise


@contextlib.contextmanager
def replacing(path: Path) -> Iterator[Path]:
    """Yield a temporary path that replaces ``path`` when the block succeeds.

    If the block raises, the temporary file is removed and ``path`` keeps its
    previous content.
    """
    partial = path.with_name(path.name + ".part")
    try:
        yield partial
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    partial.replace(path)
