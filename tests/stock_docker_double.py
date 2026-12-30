"""Isolated Compose TEST DOUBLE entrypoint. Uses a local HTTP socket, no external upstream."""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from stock_collector import __main__ as app
from stock_collector.client import TickFlow

session_start = int(datetime(2026, 12, 30, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        request = urlsplit(self.path)
        assert request.path == "/v1/quotes"
        symbols = parse_qs(request.query)["symbols"][0].split(",")
        if self.headers.get("x-api-key") != "TEST-DOUBLE":
            self.send_error(401)
            return
        # Pin the first authorized quote across restarts so this fixture is a duplicate.
        # Time spent building images or checking CTP before authentication cannot age it.
        source_time = Path("/stock-data/test-source-time")
        if not source_time.exists():
            source_time.write_text(str(app.wall_ms()))
        timestamp = int(source_time.read_text())
        body = json.dumps({"data": [{"symbol": symbol, "region": "CN", "timestamp": timestamp,
                                     "last_price": 10, "volume": 200, "amount": 2000}
                                    for symbol in symbols]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalTickFlow(TickFlow):
    def __init__(self, key):
        super().__init__(key, base_url=f"http://127.0.0.1:{server.server_port}")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    app.TickFlow = LocalTickFlow
    # Synthetic time progresses across restarts from the same host monotonic clock.
    anchor = Path("/stock-config/clock-anchor").read_text()
    app.wall_ms = lambda: session_start + int(time.monotonic() * 1000) - int(anchor)
    run = app.run
    app.run = lambda config, data, stop: run(config, data, stop, app.wall_ms)
    sys.exit(app.main())
