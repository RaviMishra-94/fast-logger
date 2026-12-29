"""Regression tests for bugs found during the v1.0.2 security & reliability audit."""

import json
import logging
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from fast_logger.core import FastLogger, JsonFormatter
from fast_logger.export import export_html, export_markdown
from fast_logger.formatters import format_json
from fast_logger.plugins.openai import _estimate_cost
from fast_logger.replay import replay_logs


class TestAuditFixes(unittest.TestCase):
    def test_caller_filename_and_funcname_not_core_py(self) -> None:
        folder = tempfile.mkdtemp()
        logger = FastLogger(
            "audit_stacklevel",
            log_folder=folder,
            base_path=folder,
            console_output=False,
            json_format=True,
        )
        stream = StringIO()
        h = logging.StreamHandler(stream)
        h.setFormatter(JsonFormatter())
        logger.get_logger().addHandler(h)

        logger.info("hello from test")
        payload = json.loads(stream.getvalue().strip())
        self.assertEqual(payload["filename"], "test_audit_fixes.py")
        self.assertEqual(
            payload["funcName"], "test_caller_filename_and_funcname_not_core_py"
        )

    def test_percent_in_bound_extra_with_format_args(self) -> None:
        folder = tempfile.mkdtemp()
        logger = FastLogger(
            "audit_percent_extra",
            log_folder=folder,
            base_path=folder,
            console_output=False,
            json_format=False,
        )
        stream = StringIO()
        h = logging.StreamHandler(stream)
        h.setFormatter(logging.Formatter("%(message)s"))
        logger.get_logger().addHandler(h)

        logger.bind(path="/api/100%20done").info("order %s qty=%d", "ORD-1", 5)
        out = stream.getvalue()
        self.assertIn("order ORD-1 qty=5", out)
        self.assertIn("path=/api/100%20done", out)

    def test_openai_cost_longest_prefix_match(self) -> None:
        # gpt-4o-mini must NOT match gpt-4o ($2.50/$10.00 vs $0.15/$0.60)
        mini_cost = _estimate_cost("gpt-4o-mini", 1_000_000, 1_000_000)
        self.assertAlmostEqual(mini_cost, 0.75, places=6)

        mini_dated = _estimate_cost("gpt-4o-mini-2024-07-18", 1_000_000, 0)
        self.assertAlmostEqual(mini_dated, 0.15, places=6)

        # o1-mini must NOT match o1 ($15/$60 vs $3/$12)
        o1_mini_cost = _estimate_cost("o1-mini", 1_000_000, 1_000_000)
        self.assertAlmostEqual(o1_mini_cost, 15.0, places=6)

        # gpt-4o still matches gpt-4o
        gpt4o_cost = _estimate_cost("gpt-4o", 1_000_000, 1_000_000)
        self.assertAlmostEqual(gpt4o_cost, 12.50, places=6)

    def test_redis_auth_command_redacted(self) -> None:
        folder = tempfile.mkdtemp()
        logger = FastLogger(
            "audit_redis_auth",
            level="DEBUG",
            log_folder=folder,
            base_path=folder,
            console_output=False,
        )
        stream = StringIO()
        h = logging.StreamHandler(stream)
        h.setFormatter(logging.Formatter("%(message)s"))
        logger.get_logger().addHandler(h)

        class FakeRedisClient:
            def execute_command(self, *args: Any, **kwargs: Any) -> str:
                return "OK"

        client = FakeRedisClient()
        fake_redis_mod = types.ModuleType("redis")
        with patch.dict(sys.modules, {"redis": fake_redis_mod}):
            from fast_logger.plugins.redis import patch_redis

            patch_redis(client, logger)

        client.execute_command("AUTH", "default", "SuperSecretRedisPass99")
        client.execute_command("GET", "user:1")
        out = stream.getvalue()
        self.assertNotIn("SuperSecretRedisPass99", out)
        self.assertIn("Redis AUTH ********", out)
        self.assertIn("Redis GET user:1", out)

    def test_export_html_renders_exc_info_and_escapes_xss(self) -> None:
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "session.fl")
        out_html = os.path.join(tmp, "report.html")
        out_md = os.path.join(tmp, "report.md")

        record = {
            "timestamp": "<script>alert(1)</script>",
            "level": "ERROR<img src=x>",
            "logger": "app",
            "message": None,
            "exc_info": "Traceback: ValueError('boom')",
        }
        with open(src, "w", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

        export_html(src, out_html)
        export_markdown(src, out_md)

        html_text = Path(out_html).read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html_text)
        self.assertNotIn("<img src=x>", html_text)
        self.assertIn("color:#ef4444", html_text)
        self.assertIn("ValueError(&#x27;boom&#x27;)", html_text)

        md_text = Path(out_md).read_text(encoding="utf-8")
        self.assertIn("| `<script>alert(1)</script>` |", md_text)

    def test_format_json_handles_non_serializable_types(self) -> None:
        payload = {
            "ts": datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
            "path": Path("/tmp/example"),
        }
        formatted = format_json(payload)
        self.assertIsNotNone(formatted)

    def test_replay_rejects_non_positive_speed(self) -> None:
        with self.assertRaises(ValueError):
            replay_logs("nonexistent.fl", speed_multiplier=0)
        with self.assertRaises(ValueError):
            replay_logs("nonexistent.fl", speed_multiplier=-1.0)

    def test_reinit_closes_old_handlers(self) -> None:
        folder = tempfile.mkdtemp()
        logger1 = FastLogger(
            "audit_reinit_close",
            log_folder=folder,
            base_path=folder,
            console_output=False,
        )
        old_handler = logger1.get_logger().handlers[0]
        old_handler.close = MagicMock(wraps=old_handler.close)  # type: ignore[method-assign]

        FastLogger(
            "audit_reinit_close",
            log_folder=folder,
            base_path=folder,
            console_output=False,
        )
        old_handler.close.assert_called_once()

    def test_async_stop_closes_listener_handlers_without_resource_warning(self) -> None:
        import gc
        import warnings

        folder = tempfile.mkdtemp()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with FastLogger(
                "audit_async_close",
                log_folder=folder,
                base_path=folder,
                console_output=False,
                async_safe=True,
            ) as logger:
                logger.info("hello async")
            gc.collect()

        resource_warnings = [
            w for w in caught if issubclass(w.category, ResourceWarning)
        ]
        self.assertEqual(resource_warnings, [])


if __name__ == "__main__":
    unittest.main()
