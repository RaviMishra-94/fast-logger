"""Masking never stops the program, shows no value of a call that cannot be put
together, leaves instrument numbers readable and finds encoded secrets."""

import collections
import json
import logging
import unittest
import urllib.parse
import warnings
from io import StringIO
from typing import Any, Callable

from fast_logger.masking import (
    MASK,
    SecretMasker,
    SecretMaskingFilter,
    mask_secrets_in_string,
)

SECRET = "Zq7xK9pLm2Vt"
Order = collections.namedtuple("Order", "id qty")


class Speechless:
    """An object that cannot be shown."""

    def __str__(self) -> str:
        raise ValueError(SECRET)

    __repr__ = __str__


def _written(call: Callable[[logging.Logger], Any], **options: Any) -> str:
    """What one log call writes. Raises what the call raises."""
    stream = StringIO()
    logger = logging.Logger("robust")
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter("%(message)s %(thing)s", defaults={"thing": ""})
    )
    logger.addHandler(handler)
    logger.addFilter(SecretMaskingFilter(SecretMasker(**options)))
    call(logger)
    return stream.getvalue()


class TestNeverStopsTheProgram(unittest.TestCase):
    def test_a_named_tuple_in_extra_stays_one(self) -> None:
        self.assertIn(
            "Order(id=1, qty=65)",
            _written(lambda log: log.info("placed", extra={"thing": Order(1, 65)})),
        )

    def test_things_that_hold_themselves(self) -> None:
        loop: dict[str, Any] = {"token": SECRET}
        loop["me"] = [loop]
        out = _written(lambda log: log.info("state", extra={"thing": loop}))
        self.assertIn("state", out)
        self.assertNotIn(SECRET, out)

    def test_the_same_thing_twice_is_no_loop(self) -> None:
        leg = {"qty": 65}
        self.assertEqual(SecretMasker().mask_data([leg, leg]), [leg, leg])

    def test_an_object_that_cannot_be_shown(self) -> None:
        for call in (
            lambda log: log.info("got %s", Speechless()),
            lambda log: log.info("got", extra={"thing": Speechless()}),
            lambda log: log.info("got", extra={"thing": [Speechless()]}),
            lambda log: log.info(Speechless()),
        ):
            out = _written(call)
            self.assertTrue(out.strip())
            self.assertNotIn(SECRET, out)


class TestBrokenCalls(unittest.TestCase):
    def test_a_wrong_placeholder_shows_no_value(self) -> None:
        for message, args in (
            ("token=%d", (SECRET,)),
            ("order placed", (SECRET,)),
            ("token=%s for %s", (SECRET,)),
        ):
            out = _written(lambda log: log.info(message, *args))
            self.assertNotIn(SECRET, out)
            self.assertIn("TypeError", out)

    def test_the_message_as_written_is_kept(self) -> None:
        out = _written(lambda log: log.info("order %d placed", "x1"))
        self.assertIn("order %d placed", out)


class TestInstrumentNumbers(unittest.TestCase):
    def test_brokers_numbers_of_instruments_stay_readable(self) -> None:
        for text in (
            "symboltoken: 99926000",
            '{"symboltoken": "99926000", "ltp": 1}',
            "instrument_token=256265",
            "exchange_token=1001",
        ):
            self.assertEqual(mask_secrets_in_string(text), text)
        self.assertEqual(
            SecretMasker().mask_mapping({"symboltoken": "99926000"}),
            {"symboltoken": "99926000"},
        )

    def test_a_bare_token_is_a_secret_unless_said_otherwise(self) -> None:
        text = "token=99926000"
        self.assertEqual(mask_secrets_in_string(text), f"token={MASK}")
        self.assertEqual(SecretMasker(safe_keys=["token"]).mask_text(text), text)

    def test_an_exact_secret_wins_over_a_safe_key(self) -> None:
        masker = SecretMasker(secrets=[SECRET], safe_keys=["token"])
        self.assertNotIn(SECRET, masker.mask_text(f"token={SECRET}"))
        self.assertEqual(masker.mask_mapping({"token": SECRET}), {"token": MASK})


class TestEncodedSecrets(unittest.TestCase):
    def test_a_known_secret_is_found_in_every_writing(self) -> None:
        secret = 'aB3+/x9=Q z"é'
        masker = SecretMasker(secrets=[secret])
        quoted = urllib.parse.quote(secret, safe="")
        for text in (
            secret,
            quoted,
            quoted.replace("%2B", "%2b").replace("%2F", "%2f"),
            urllib.parse.quote(secret),
            urllib.parse.quote_plus(secret),
            json.dumps(secret)[1:-1],
            json.dumps(secret, ensure_ascii=False)[1:-1],
            json.dumps(secret)[1:-1].replace("/", "\\/"),
        ):
            self.assertEqual(masker.mask_text(f"<{text}>"), f"<{MASK}>", text)

    def test_a_secret_given_as_bytes(self) -> None:
        masker = SecretMasker(secrets=[SECRET.encode()])
        self.assertEqual(masker.mask_text(SECRET), MASK)

    def test_a_secret_too_short_to_mask_is_said(self) -> None:
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            SecretMasker(secrets=["123"])
        self.assertEqual(len(seen), 1)
        self.assertNotIn("123", str(seen[0].message))


class TestMoreForms(unittest.TestCase):
    def test_forms_that_passed_before(self) -> None:
        for text in (
            json.dumps({"body": json.dumps({"access_token": SECRET})}),
            json.dumps({"a": json.dumps({"b": json.dumps({"password": SECRET})})}),
            repr({"access_token": SECRET.encode()}),
            repr([("Authorization", f"Bearer {SECRET}"), ("X-Api-Key", SECRET)]),
            repr([(b"x-api-key", SECRET.encode())]),
            urllib.parse.quote(f"access_token={SECRET}"),
            f"redis://:{SECRET}@h:6379/0",
        ):
            self.assertNotIn(SECRET, mask_secrets_in_string(text), text)

    def test_a_list_of_column_names_is_left_alone(self) -> None:
        text = "columns ['token', 'price']"
        self.assertEqual(mask_secrets_in_string(text), text)


if __name__ == "__main__":
    unittest.main()
