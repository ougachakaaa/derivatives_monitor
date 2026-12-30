"""Registered TickFlow REST snapshots through the provider's official SDK."""

API_BASE = "https://api.tickflow.org"
ENDPOINT = API_BASE + "/v1/quotes"
RESPONSE_LIMIT = 256 * 1024
HTTP_TIMEOUT = 8


class QuotesError(Exception):
    def __init__(self, kind, status=None, retry_after=None):
        super().__init__(kind)
        self.status = status
        self.retry_after = retry_after


def inspect_response(response, client):
    code = response.status_code
    client.status = code
    if code == 429:
        raise QuotesError("rate_limited", code, response.headers.get("Retry-After"))
    if code in (401, 403):
        raise QuotesError("invalid_credentials" if code == 401 else "permission_denied", code)
    if not 200 <= code < 300:
        raise QuotesError("http_error", code)
    length = response.headers.get("Content-Length", "")
    if (response.headers.get("Content-Encoding", "identity").lower() != "identity"
            or (length.isascii() and length.isdecimal() and int(length) > RESPONSE_LIMIT)):
        raise QuotesError("invalid_response", code)

    class BoundedStream(client.httpx.SyncByteStream):
        def __init__(self, stream):
            self.stream = stream

        def __iter__(self):
            size = 0
            for chunk in self.stream:
                size += len(chunk)
                if size > RESPONSE_LIMIT:
                    raise QuotesError("invalid_response", code)
                yield chunk

        def close(self):
            self.stream.close()

    response.stream = BoundedStream(response.stream)


class TickFlow:
    def __init__(self, key, *, transport=None, base_url=API_BASE):
        # Read-only host commands and unconfigured processes do not need the SDK.
        import httpx
        import tickflow

        self.httpx = httpx
        self.sdk = tickflow.TickFlow(
            api_key=key, base_url=base_url, timeout=HTTP_TIMEOUT, max_retries=0,
            default_headers={"Accept-Encoding": "identity"},
        )
        self.network_errors = (tickflow.ConnectionError, tickflow.APIError, httpx.HTTPError, OSError)
        self.timeout_errors = (tickflow.TimeoutError, httpx.TimeoutException)
        self.status = None
        # The pinned SDK has no public HTTPX hook injection. Observe the actual
        # status and Retry-After before SDK decoding, without logging its payload.
        wire = self.sdk._client._client
        if transport is not None:
            wire.close()
            wire = httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False)
            self.sdk._client._client = wire
        wire.event_hooks["response"].append(self.capture_response)

    def capture_response(self, response):
        inspect_response(response, self)

    def quotes(self, symbols):
        self.status = None
        try:
            rows = self.sdk.quotes.get(symbols=symbols)
        except self.timeout_errors:
            raise QuotesError("timeout") from None
        except self.network_errors:
            raise QuotesError("network_error") from None
        except (KeyError, ValueError, TypeError):
            raise QuotesError("invalid_response", self.status) from None
        if not isinstance(rows, list):
            raise QuotesError("invalid_response", self.status)
        return self.status, rows

    def close(self):
        self.sdk.close()
