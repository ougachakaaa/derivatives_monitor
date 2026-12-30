"""TickFlow's registered REST quote endpoint. Errors expose fixed codes only."""
import http.client
import json
import urllib.error
import urllib.request

ENDPOINT = "https://api.tickflow.org/v1/quotes"
RESPONSE_LIMIT = 256 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class QuotesError(Exception):
    def __init__(self, kind, status=None, retry_after=None):
        super().__init__(kind)
        self.status = status
        self.retry_after = retry_after


class TickFlow:
    def __init__(self, key, opener=None):
        self.key = key
        self.opener = opener if opener is not None else urllib.request.build_opener(NoRedirect())

    def quotes(self, symbols):
        request = urllib.request.Request(
            ENDPOINT, method="POST",
            data=json.dumps({"symbols": symbols}).encode(),
            headers={"x-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=8) as response:
                status = response.status
                body = response.read(RESPONSE_LIMIT + 1)
        except urllib.error.HTTPError as error:
            try:
                code = error.code
                if code == 429:
                    raise QuotesError("rate_limited", code, error.headers.get("Retry-After"))
                if code in (401, 403):
                    raise QuotesError("invalid_credentials" if code == 401 else "permission_denied", code)
                raise QuotesError("http_error", code)
            finally:
                error.close()
        except TimeoutError:
            raise QuotesError("timeout") from None
        except urllib.error.URLError as error:
            raise QuotesError("timeout" if isinstance(error.reason, TimeoutError) else "network_error") from None
        except (OSError, http.client.HTTPException):
            raise QuotesError("network_error") from None
        try:
            if len(body) > RESPONSE_LIMIT:
                raise ValueError
            rows = json.loads(body)["data"]
            if not isinstance(rows, list):
                raise ValueError
            return status, rows
        except (ValueError, TypeError, KeyError):
            raise QuotesError("invalid_response", status) from None
