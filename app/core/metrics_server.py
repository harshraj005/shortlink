"""Dedicated internal HTTP server exposing multiprocess Prometheus /metrics."""

import logging
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess

from app.core.config import get_settings
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)


def render_multiprocess_metrics() -> bytes:
    """Collect and serialize Prometheus metrics across all live Uvicorn worker processes."""
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    return generate_latest(registry)


class _MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        payload = render_multiprocess_metrics()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE_LATEST)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        # Never spam access logs for Prometheus scrapes.
        return


def main() -> None:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    if not settings.METRICS_ENABLED:
        logger.info("METRICS_ENABLED is false; metrics server exiting.")
        return

    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR", "")
    if not multiproc_dir:
        logger.error("PROMETHEUS_MULTIPROC_DIR must be set for multiprocess metrics server.")
        sys.exit(1)
    os.makedirs(multiproc_dir, exist_ok=True)

    server = HTTPServer(("0.0.0.0", settings.METRICS_PORT), _MetricsHandler)

    def _shutdown(_signum: int, _frame: object) -> None:
        server.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    logger.info("Starting internal metrics server on port %d", settings.METRICS_PORT)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
