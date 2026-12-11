"""The ``seq`` sink: CLEF over HTTP to Seq (spec §5).

Events are posted to ``{SEQ_URL}/api/events/raw?clef`` as newline-delimited JSON in the
Compact Log Event Format, with the ``X-Seq-ApiKey`` header when ``SEQ_API_KEY`` is set.
"""

import json
import logging
from collections.abc import Sequence
from datetime import UTC
from typing import TYPE_CHECKING, Any

import httpx

from marten.events.model import Event

if TYPE_CHECKING:
    from marten.config import Settings

logger = logging.getLogger(__name__)

CLEF_CONTENT_TYPE = "application/vnd.serilog.clef"
API_KEY_HEADER = "X-Seq-ApiKey"
INGEST_PATH = "/api/events/raw?clef"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class SeqUnavailableError(Exception):
    """Seq could not take the batch now; the dispatcher retries it later."""


def to_clef(event: Event) -> dict[str, Any]:
    """Map an event to a CLEF object: ``@t``, ``@mt``, ``@l``, ``@x``, then properties.

    Property names starting with ``@`` are escaped by doubling the ``@``, as CLEF requires.
    """
    clef: dict[str, Any] = {
        "@t": event.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "@mt": event.message_template,
        "@l": str(event.level),
    }
    if event.exception is not None:
        clef["@x"] = event.exception
    clef["EventType"] = str(event.type)
    for name, value in event.properties.items():
        clef[f"@{name}" if name.startswith("@") else name] = value
    return clef


def encode_batch(batch: Sequence[Event]) -> bytes:
    """Newline-delimited CLEF for ``batch``."""
    lines = (json.dumps(to_clef(event), ensure_ascii=False) for event in batch)
    return ("\n".join(lines) + "\n").encode("utf-8")


class SeqSink:
    """Sends event batches to one Seq server."""

    name = "seq"

    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"Content-Type": CLEF_CONTENT_TYPE}
        if api_key:
            headers[API_KEY_HEADER] = api_key
        self._endpoint = url.rstrip("/") + INGEST_PATH
        self._client = httpx.AsyncClient(headers=headers, timeout=TIMEOUT, transport=transport)

    async def send(self, batch: Sequence[Event]) -> None:
        """Post ``batch``.

        Raises on network errors, HTTP 429 and 5xx so the batch is retried; any other
        rejection is logged (status only) and the batch is dropped.
        """
        if not batch:
            return
        response = await self._client.post(self._endpoint, content=encode_batch(batch))
        status = response.status_code
        if status == httpx.codes.TOO_MANY_REQUESTS or status >= httpx.codes.INTERNAL_SERVER_ERROR:
            msg = f"Seq answered HTTP {status}"
            raise SeqUnavailableError(msg)
        if status >= httpx.codes.BAD_REQUEST:
            logger.error("Seq rejected %d event(s) with HTTP %d; dropped them", len(batch), status)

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
