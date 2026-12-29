"""Regression tests for secret masking gaps (unquoted values, %-args, extras,
tracebacks, JSON output, async mode, exact-value secrets, broker headers)."""

import json
import logging
import os
import tempfile
import unittest
from io import StringIO
from typing import Any

from fast_logger.core import FastLogger, JsonFormatter
from fast_logger.masking import (
    MASK,
    SecretMasker,
    SecretMaskingFilter,
    mask_dict,
    mask_secrets_in_string,
)

SECRET = "SuPeRsEcReT123xyz"

LEAK_CASES = {
    "quoted json": f'{{"api_key": "{SECRET}"}}',
    "unquoted kv": f"api_key={SECRET}",
    "unquoted password colon": f"password: {SECRET}",
    "api_secret": f"api_secret={SECRET}",
    "access_token": f"access_token={SECRET}",
    "dict repr": str({"api_secret": SECRET}),
    "x-api-key header": f"X-API-KEY: {SECRET}",
    "binance header": f"X-MBX-APIKEY: {SECRET}",
    "angel private key header": f"X-PrivateKey: {SECRET}",
    "kite auth header": f"Authorization: token myapikey:{SECRET}",
    "bearer": f"Authorization: Bearer {SECRET}",
    "url query": f"GET /orders?api_key={SECRET}&qty=1",
    "url creds": f"postgres://user:{SECRET}@db:5432/x",
    "private_key": f"private_key={SECRET}",
    "client_secret": f"client_secret = '{SECRET}'",
    "refresh_token json": f'{{"refresh_token":"{SECRET}"}}',
    "signature": f"signature={SECRET}",
    "totp": f"totp={SECRET}",
}


def _make_logger(name: str, **kwargs: Any) -> "tuple[FastLogger, StringIO]":
    folder = tempfile.mkdtemp()
    kwargs.setdefault("mask_secrets", True)
    logger = FastLogger(
        name,
        level=logging.DEBUG,
        log_folder=folder,
        base_path=folder,
        console_output=False,
        **kwargs,
    )
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    if kwargs.get("json_format"):
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(message)s"))
    logger.get_logger().addHandler(handler)
    return logger, stream


class TestMaskText(unittest.TestCase):
    def test_leak_cases(self) -> None:
        for name, text in LEAK_CASES.items():
            with self.subTest(case=name):
                masked = mask_secrets_in_string(text)
                self.assertNotIn(SECRET, masked)
                self.assertIn(MASK, masked)

    def test_token_formats(self) -> None:
        samples = [
            "AKIAIOSFODNN7EXAMPLE",
            "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "ghp_" + "a" * 36,
            "xoxb-1234567890-abcdefghij",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.SflKxwRJSMeKKF2QT4fwpM",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
        ]
        for s in samples:
            with self.subTest(sample=s[:12]):
                self.assertNotIn(s, mask_secrets_in_string(f"value is {s} here"))

    def test_nested_pairs(self) -> None:
        text = (
            "secret: aws_secret_access_key='wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'"
        )
        self.assertNotIn("wJalrXUtnFEMI", mask_secrets_in_string(text))

    def test_no_false_positives(self) -> None:
        for text in [
            "max_tokens=100",
            "author=Bob",
            "password_hint=dog",
            "tokens_used: 512",
            "user=alice order_id=42",
            "Authentication succeeded",
        ]:
            with self.subTest(text=text):
                self.assertEqual(mask_secrets_in_string(text), text)

    def test_quotes_preserved(self) -> None:
        self.assertEqual(
            mask_secrets_in_string("password='hunter22'"), f"password='{MASK}'"
        )
        self.assertEqual(
            mask_secrets_in_string("Authorization: Bearer abc.def"),
            f"Authorization: Bearer {MASK}",
        )

    def test_mask_dict_nested(self) -> None:
        data = {
            "user": "alice",
            "api_secret": SECRET,
            "pin": 1234,
            "headers": {"Authorization": "token a:b", "X-API-KEY": SECRET},
            "items": [{"access_token": SECRET}, f"token={SECRET}"],
            "author": "Bob",
            "max_tokens": 100,
            "auth": None,
        }
        masked = mask_dict(data)
        self.assertNotIn(SECRET, json.dumps(masked))
        self.assertEqual(masked["user"], "alice")
        self.assertEqual(masked["author"], "Bob")
        self.assertEqual(masked["max_tokens"], 100)
        self.assertEqual(masked["headers"]["Authorization"], MASK)
        self.assertIsNone(masked["auth"])
        self.assertEqual(masked["pin"], 1234)  # not sensitive by default

    def test_custom_keys_values_patterns(self) -> None:
        masker = SecretMasker(
            secrets=["ABCD-9999", "x"],  # "x" too short -> ignored
            secret_keys=["pin", "client_code"],
            secret_patterns=[r"ACCT-\d{6}"],
        )
        out = masker.mask_text("pin=1234 client_code: Z99 ref ABCD-9999 ACCT-123456 x")
        self.assertNotIn("1234", out)
        self.assertNotIn("Z99", out)
        self.assertNotIn("ABCD-9999", out)
        self.assertNotIn("ACCT-123456", out)
        self.assertTrue(out.endswith(" x"))
        self.assertEqual(masker.mask_mapping({"PIN": 1234})["PIN"], MASK)


class TestLoggerMasking(unittest.TestCase):
    def _check_all_paths(self, logger: FastLogger, stream: StringIO) -> None:
        for name, text in LEAK_CASES.items():
            logger.info(text)
        logger.info("token=%s", SECRET)
        logger.info("login ok for %s with key %r", "alice", {"api_key": SECRET})
        logger.info("hello", extra={"api_secret": SECRET, "order_id": 42})
        logger.bind(access_token=SECRET, user="alice").info("bound")
        try:
            raise ValueError(f"broker rejected api_key={SECRET}")
        except ValueError:
            logger.exception("order failed")
        with self.assertRaises(RuntimeError):
            with logger.catch("caught"):
                api_secret = SECRET  # noqa: F841 - shows up in rich locals
                raise RuntimeError(f"Authorization: Bearer {SECRET}")
        logger.stop()
        out = stream.getvalue()
        self.assertNotIn(SECRET, out)
        self.assertIn("alice", out)
        self.assertIn("order_id", out)

    def test_text_mode(self) -> None:
        self._check_all_paths(*_make_logger("mask_text_mode"))

    def test_json_mode(self) -> None:
        logger, stream = _make_logger("mask_json_mode", json_format=True)
        self._check_all_paths(logger, stream)
        for line in stream.getvalue().splitlines():
            json.loads(line)  # still valid JSON
        self.assertNotIn("_fl_masked", stream.getvalue())

    def test_async_mode_file_output(self) -> None:
        folder = tempfile.mkdtemp()
        logger = FastLogger(
            "mask_async",
            log_folder="logs",
            base_path=folder,
            console_output=False,
            async_safe=True,
            mask_secrets=True,
        )
        logger.info("api_key=%s", SECRET)
        logger.info("ctx", extra={"api_secret": SECRET})
        logger.stop()
        with open(
            os.path.join(folder, "logs", "mask_async.log"), encoding="utf-8"
        ) as f:
            content = f.read()
        self.assertIn("api_key=", content)
        self.assertNotIn(SECRET, content)

    def test_percent_args_still_format(self) -> None:
        logger, stream = _make_logger("mask_args_format")
        logger.info("token='%s' qty=%d", SECRET, 5)
        out = stream.getvalue()
        self.assertIn(f"token='{MASK}' qty=5", out)

    def test_exact_secret_values(self) -> None:
        broker_key = "kq9z7Lx2PlainLookingValue"
        logger, stream = _make_logger("mask_exact", secrets=[broker_key])
        logger.info(f"connecting with {broker_key}")
        logger.info("raw %s", broker_key)
        late = "LateAddedToken987"
        logger.add_secret(late)
        logger.bind(user="a").info(f"payload {late}")
        out = stream.getvalue()
        self.assertNotIn(broker_key, out)
        self.assertNotIn(late, out)
        self.assertEqual(out.count(MASK), 3)

    def test_session_recording_masked(self) -> None:
        logger, _ = _make_logger("mask_record")
        logger.record()
        logger.info(f"api_key={SECRET}")
        path = os.path.join(tempfile.mkdtemp(), "bug.fl")
        logger.save(path)
        with open(path, encoding="utf-8") as f:
            self.assertNotIn(SECRET, f.read())

    def test_child_logger_propagation(self) -> None:
        logger, stream = _make_logger("mask_parent")
        logging.getLogger("mask_parent.child").warning("password=%s", SECRET)
        self.assertNotIn(SECRET, stream.getvalue())

    def test_caller_extra_not_mutated(self) -> None:
        logger, _ = _make_logger("mask_extra_mutation")
        extra = {"api_key": SECRET}
        logger.bind(user="x").info("m", extra=extra)
        self.assertEqual(extra, {"api_key": SECRET})

    def test_recreate_without_masking_removes_filter(self) -> None:
        _make_logger("mask_recreate")
        logger, stream = _make_logger("mask_recreate", mask_secrets=False)
        logger.info(f"password={SECRET}")
        self.assertIn(SECRET, stream.getvalue())
        self.assertFalse(
            any(isinstance(f, SecretMaskingFilter) for f in logger.get_logger().filters)
        )

    def test_add_secret_requires_masking(self) -> None:
        logger, _ = _make_logger("mask_disabled", mask_secrets=False)
        with self.assertRaises(RuntimeError):
            logger.add_secret("whatever123")


if __name__ == "__main__":
    unittest.main()
