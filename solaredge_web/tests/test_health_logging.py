# Copyright (c) 2026 8ecker.de
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.health import HealthManager, healthy
from app.logging_config import SafeFormatter
from app.main import retry_delay


class HealthLoggingTests(unittest.TestCase):
    def test_masks_known_secrets_email_and_url_query(self):
        formatter = SafeFormatter(("sensitive-pass", "token-value"))
        record = logging.LogRecord("test", logging.ERROR, "", 0,
                                   "sensitive-pass token-value user@example.com https://example.com/?code=private", (), None)
        result = formatter.format(record)
        for secret in ("sensitive-pass", "token-value", "user@example.com", "code=private"):
            self.assertNotIn(secret, result)
        self.assertEqual(json.loads(result)["level"], "ERROR")

    def test_health_ignores_stale_data_but_rejects_stale_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = HealthManager(Config(data_dir=Path(directory)))
            moment = time.time()
            manager.update(status="error", last_scrape_success=moment - 86400,
                           consecutive_failures=manager.snapshot["max_retries"])
            self.assertTrue(healthy(manager.path, now=moment + 1))
            self.assertFalse(healthy(manager.path, now=moment + 1000))

    def test_health_rejects_dead_and_offline_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = HealthManager(Config(data_dir=Path(directory)))
            manager.update()
            with patch('app.health.process_alive', return_value=False):
                self.assertFalse(healthy(manager.path))
            manager.update(status="offline")
            self.assertFalse(healthy(manager.path))

    def test_health_accepts_retrying_without_first_success_browser_or_mqtt(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = HealthManager(Config(data_dir=Path(directory)))
            manager.update(started_at=time.time() - 3600, status="error",
                           browser_connected=False, mqtt_connected=False)
            self.assertTrue(healthy(manager.path))

    def test_backoff_is_bounded(self):
        self.assertEqual([retry_delay(n) for n in range(1, 6)], [10, 30, 60, 120, 300])
        self.assertEqual(retry_delay(100), 300)

    def test_terms_pause_does_not_require_a_scrape_success_but_requires_liveness(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = HealthManager(Config(data_dir=Path(directory)))
            moment = time.time()
            manager.update(started_at=moment-3600, status='terms_confirmation_required',
                           browser_connected=True, mqtt_connected=True)
            self.assertTrue(healthy(manager.path, now=moment+1))
            manager.update(browser_connected=False)
            self.assertTrue(healthy(manager.path, now=moment+1))
            self.assertFalse(healthy(manager.path, now=moment+301))
