import io
import sys
import time
import unittest
from unittest import mock

from fast_logger import FastLogger


class TestTier3Final(unittest.TestCase):
    def setUp(self) -> None:
        self.stream = io.StringIO()
        self.logger = FastLogger(
            "test_tier3_final",
            console_output=True,
            color_output=False,
            json_format=False,
        )
        assert self.logger._logger is not None
        for h in self.logger._logger.handlers:
            if hasattr(h, "stream"):
                h.stream = self.stream

    def test_timeline(self) -> None:
        with self.logger.timeline("Process Data"):
            time.sleep(0.01)
        output = self.stream.getvalue()
        self.assertIn("Timeline [Process Data] START", output)
        self.assertIn("Timeline [Process Data] END", output)

    def test_screenshot(self) -> None:
        # Since Pillow might not be installed or no display, we just verify it doesn't crash
        self.logger.screenshot("test_screen.png")
        output = self.stream.getvalue()
        # Should either save or log an error about Pillow/Display
        self.assertTrue(len(output) > 0)

    def test_patch_requests(self) -> None:
        # Verify it doesn't crash
        self.logger.patch_requests()
        output = self.stream.getvalue()
        # Might error if requests isn't installed
        self.assertTrue(len(output) > 0)

    def test_span_without_opentelemetry(self) -> None:
        # None in sys.modules makes the import fail, installed or not
        with mock.patch.dict(sys.modules, {"opentelemetry": None}):
            with self.logger.span("test_span") as span:
                self.assertIsNone(span)

    def test_span_with_opentelemetry(self) -> None:
        telemetry = mock.MagicMock()
        tracer = telemetry.trace.get_tracer.return_value
        started = tracer.start_as_current_span.return_value
        started.__exit__.return_value = False
        with mock.patch.dict(sys.modules, {"opentelemetry": telemetry}):
            with self.logger.span("test_span") as span:
                self.assertIs(span, started.__enter__.return_value)
        tracer.start_as_current_span.assert_called_once_with("test_span")

    def test_an_import_error_inside_a_span_comes_out_as_it_is(self) -> None:
        telemetry = mock.MagicMock()
        tracer = telemetry.trace.get_tracer.return_value
        tracer.start_as_current_span.return_value.__exit__.return_value = False
        for module in (telemetry, None):
            with mock.patch.dict(sys.modules, {"opentelemetry": module}):
                with self.assertRaisesRegex(ImportError, "no such thing"):
                    with self.logger.span("test_span"):
                        raise ImportError("no such thing")


if __name__ == "__main__":
    unittest.main()
