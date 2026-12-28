import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core import metrics
from app.core.config import Settings


def test_metrics_disabled_by_default_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """When METRICS_ENABLED is false (default), recording helpers are safe no-ops."""
    metrics.reset_metrics_cache_for_tests()
    monkeypatch.setattr(
        metrics,
        "get_settings",
        lambda: Settings(
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
            METRICS_ENABLED=False,
        ),
    )
    metrics.record_cache_event("hit")
    metrics.record_redirect("hit_recorded", "hit", 0.004)
    metrics.record_http_request("GET", 302)
    metrics.update_db_pool_metrics(None, force=True)
    metrics.reset_metrics_cache_for_tests()


def test_multiprocess_metrics_expose_expected_series_without_path_label(tmp_path: Path) -> None:
    """Subprocess with PROMETHEUS_MULTIPROC_DIR exposes buckets, cache hits, and pool gauges."""
    multiproc_dir = tmp_path / "prom"
    multiproc_dir.mkdir()
    env = os.environ.copy()
    env["PROMETHEUS_MULTIPROC_DIR"] = str(multiproc_dir)
    env["METRICS_ENABLED"] = "true"
    env.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db")

    script = """
import os
from unittest.mock import MagicMock
from app.core import metrics
from app.core.metrics_server import render_multiprocess_metrics

pool = MagicMock()
pool.size.return_value = 4
pool.checkedout.return_value = 1
pool.overflow.return_value = 0
engine = MagicMock()
engine.sync_engine.pool = pool

metrics.record_cache_event("hit")
metrics.record_cache_event("miss")
metrics.record_redirect("hit_recorded", "hit", 0.008)
metrics.record_http_request("GET", 302)
metrics.update_db_pool_metrics(engine, force=True)

rendered = render_multiprocess_metrics().decode("utf-8")
assert "shortlink_redirects_total" in rendered
assert 'outcome="hit_recorded"' in rendered
assert "shortlink_redirect_cache_events_total" in rendered
assert 'result="hit"' in rendered
assert 'result="miss"' in rendered
for bound in ("0.005", "0.01", "0.025", "0.05", "0.075", "0.1"):
    assert f'le="{bound}"' in rendered, f"missing bucket {bound}"
assert "shortlink_http_requests_total" in rendered
assert 'status_code="302"' in rendered
assert 'path="' not in rendered
assert "shortlink_db_pool_checked_out" in rendered
assert os.listdir(os.environ["PROMETHEUS_MULTIPROC_DIR"])
print("MULTIPROC_METRICS_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "MULTIPROC_METRICS_OK" in proc.stdout
