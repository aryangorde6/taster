"""Synthetic header examples with an empty payload and a placeholder signature."""

import base64
import json
import unittest

from shop import daily_summary, format_label


def sample(**header):
    encoded = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
    return encoded + ".e30.AA"


class ShopTests(unittest.TestCase):
    def test_header(self):
        self.assertEqual(format_label(sample(typ="JWT", alg="RS256")), "JWT / RS256")

    def test_missing_type(self):
        self.assertEqual(format_label(sample(alg="ES256")), "UNSPECIFIED / ES256")

    def test_missing_algorithm(self):
        self.assertEqual(format_label(sample(typ="jwt")), "JWT / unspecified")

    def test_no_other_fields(self):
        self.assertEqual(format_label(sample(typ="jwt", alg="RS256", order="private")), "JWT / RS256")

    def test_non_text(self):
        self.assertEqual(format_label(sample(typ=42)), "unreadable")

    def test_broken_sample(self):
        self.assertEqual(format_label("broken"), "unreadable")

    def test_empty_day(self):
        self.assertEqual(daily_summary([]), [])

    def test_count_and_order(self):
        items = [sample(typ="jwt", alg="RS256"), "broken", sample(typ="JWT", alg="RS256")]
        self.assertEqual(daily_summary(iter(items)), [("JWT / RS256", 2), ("unreadable", 1)])
