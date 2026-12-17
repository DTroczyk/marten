"""The ``seq`` sink: CLEF over HTTP to Seq (spec §5).

Events are posted to ``{SEQ_URL}/api/events/raw?clef`` as newline-delimited JSON in the
Compact Log Event Format, with the ``X-Seq-ApiKey`` header when ``SEQ_API_KEY`` is set.
"""

import json
import logging
from collections.abc import Iterator, Sequence
from datetime import UTC
from typing import TYPE_CHECKING, Any

import httpx

from marten.events.model import Event
from marten.events.sinks.base import SinkUnavailableError
from marten.events.throttle import ThrottledCounter

if TYPE_CHECKING:
    from marten.config import Settings

logger = logging.getLogger(__name__)

CLEF_CONTENT_TYPE = "application/vnd.serilog.clef"
API_KEY_HEADER = "X-Seq-ApiKey"
INGEST_PATH = "/api/events/raw?clef"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)

MAX_REQUEST_BYTES = 1024 * 1024
"""Upper limit of one request body; larger batches are split into several requests."""

MAX_STRING_LENGTH = 64 * 1024
"""Longer string values are cut to this many characters and marked as truncated."""

REJECTION_REPORT_INTERVAL = 60.0
"""Minimum seconds between two app log lines about batches Seq rejected for good."""

RETRYABLE_STATUSES = frozenset(
    {
        httpx.codes.UNAUTHORIZED,
        httpx.codes.FORBIDDEN,
        httpx.codes.NOT_FOUND,
        httpx.codes.TOO_MANY_REQUESTS,
    }
)
"""4xx answers that a configuration change or waiting can fix, so the batch is retried."""

INVALID_REDIRECT = "Seq answered a redirect to an invalid URL; check SEQ_URL"


def _clean(value: str) -> str:
    """Make ``value`` encodable as UTF-8 and cut it to :data:`MAX_STRING_LENGTH` characters.

    Lone surrogates (e.g. from undecodable file names) become ``\\udcxx`` escapes.
    """
    if len(value) > MAX_STRING_LENGTH:
        cut = len(value) - MAX_STRING_LENGTH
        value = f"{value[:MAX_STRING_LENGTH]}... [truncated {cut} characters]"
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def to_clef(event: Event) -> dict[str, Any]:
    """Map an event to a CLEF object: ``@t``, ``@mt``, ``@l``, ``@x``, then properties.

    Property names starting with ``@`` are escaped by doubling the ``@``, as CLEF requires.
    String values are made encodable and cut when very long.
    """
    clef: dict[str, Any] = {
        "@t": event.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "@mt": _clean(event.message_template),
        "@l": str(event.level),
    }
    if event.exception is not None:
        clef["@x"] = _clean(event.exception)
    clef["EventType"] = str(event.type)
    for name, value in event.properties.items():
        key = _clean(f"@{name}" if name.startswith("@") else name)
        clef[key] = _clean(value) if isinstance(value, str) else value
    return clef


def encode_event(event: Event) -> bytes:
    """One CLEF line for ``event``, including the newline."""
    return json.dumps(to_clef(event), ensure_ascii=False).encode("utf-8") + b"\n"


def request_bodies(batch: Sequence[Event], max_bytes: int = MAX_REQUEST_BYTES) -> Iterator[bytes]:
    """Newline-delimited CLEF for ``batch``, split so each body stays within ``max_bytes``.

    A single event larger than ``max_bytes`` is sent in a body of its own.
    """
    body = bytearray()
    for event in batch:
        line = encode_event(event)
        if body and len(body) + len(line) > max_bytes:
            yield bytes(body)
            body.clear()
        body += line
    if body:
        yield bytes(body)


def _redirect_origin(response: httpx.Response) -> str | None:
    """Scheme, host and port of the redirect's ``Location``, without credentials or path.

    A relative ``Location`` is resolved against the request URL.
    """
    location = response.headers.get("Location")
    if not location:
        return None
    try:
        target = response.request.url.join(location)
    except (httpx.InvalidURL, UnicodeError):
        return None
    # The raw ASCII host (punycode for IDNs): decoding an IDN can fail or show look-alikes.
    host = target.raw_host.decode("ascii", "replace")
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    port = f":{target.port}" if target.port is not None else ""
    return f"{target.scheme}://{host}{port}"


def _is_invalid_location(exc: httpx.TransportError) -> bool:
    """Whether httpx raised ``exc`` for an unparsable redirect ``Location``, not the network.

    httpx re-raises the :class:`httpx.InvalidURL` of a bad ``Location`` as a
    :class:`httpx.RemoteProtocolError` (``from None``, which keeps it as the context).
    """
    return isinstance(exc, httpx.RemoteProtocolError) and isinstance(
        exc.__context__, httpx.InvalidURL
    )


def _unavailable_message(response: httpx.Response) -> str:
    """The app log reason for a retried answer; for a redirect, where it points."""
    message = f"Seq answered HTTP {response.status_code}"
    if not httpx.codes.MULTIPLE_CHOICES <= response.status_code < httpx.codes.BAD_REQUEST:
        return message
    origin = _redirect_origin(response)
    if origin is not None:
        message += f" redirecting to {origin}"
    return f"{message}; check SEQ_URL (redirects are not followed)"


class SeqSink:
    """Sends event batches to one Seq server."""

    name = "seq"

    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_request_bytes: int = MAX_REQUEST_BYTES,
    ) -> None:
        headers = {"Content-Type": CLEF_CONTENT_TYPE}
        if api_key:
            headers[API_KEY_HEADER] = api_key
        self._endpoint = url.rstrip("/") + INGEST_PATH
        # Redirects are never followed: that would re-post the events, with the API key,
        # to a scheme or host nobody configured. A redirect is reported as a SEQ_URL problem.
        self._client = httpx.AsyncClient(
            headers=headers, timeout=TIMEOUT, transport=transport, follow_redirects=False
        )
        self._max_request_bytes = max_request_bytes
        self._rejections = ThrottledCounter(REJECTION_REPORT_INTERVAL)

    async def send(self, batch: Sequence[Event]) -> None:
        """Post ``batch``, in several requests if it is large.

        Only a 2xx answer counts as delivered. Raises :class:`SinkUnavailableError` on
        network errors, redirects (3xx), HTTP 401, 403, 404, 429, 5xx and any other status
        outside 2xx-4xx, so the batch is retried (events of requests already accepted may
        then be sent twice). Any other 4xx drops that request's events and is logged with
        the status only, at most once per :data:`REJECTION_REPORT_INTERVAL`.
        """
        for body in request_bodies(batch, self._max_request_bytes):
            await self._post(body)

    async def _post(self, body: bytes) -> None:
        # httpx parses a redirect's Location even when it does not follow it, so a bad
        # Location surfaces as an exception of post(). The details are left out of the
        # message: they could hold credentials.
        try:
            response = await self._client.post(self._endpoint, content=body)
        except httpx.TransportError as exc:
            msg = INVALID_REDIRECT if _is_invalid_location(exc) else "cannot reach Seq"
            raise SinkUnavailableError(f"{msg} ({type(exc).__name__})") from exc
        except (httpx.InvalidURL, UnicodeError) as exc:
            raise SinkUnavailableError(f"{INVALID_REDIRECT} ({type(exc).__name__})") from exc
        status = response.status_code
        if response.is_success:
            return
        if response.is_client_error and status not in RETRYABLE_STATUSES:
            count = self._rejections.add(body.count(b"\n"))
            if count:
                logger.error(
                    "Seq rejected %d event(s), last with HTTP %d; dropped them", count, status
                )
            return
        raise SinkUnavailableError(_unavailable_message(response))

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()


def create_seq_sink(settings: "Settings") -> SeqSink:
    """Build the sink from ``SEQ_URL`` and ``SEQ_API_KEY``."""
    if settings.seq_url is None:
        msg = "SEQ_URL is required for the seq event sink"
        raise ValueError(msg)
    api_key = settings.seq_api_key.get_secret_value() if settings.seq_api_key else None
    return SeqSink(str(settings.seq_url), api_key)
