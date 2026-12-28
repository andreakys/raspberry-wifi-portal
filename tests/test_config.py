from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from config import _int


class NumberSettingTests(unittest.TestCase):
    def read(self, value: str) -> int:
        with patch.dict(os.environ, {"PROVA": value}):
            return _int("PROVA", 30, minimum=1)

    def test_valid_and_empty_values(self) -> None:
        self.assertEqual(self.read(" 45 "), 45)
        self.assertEqual(self.read(""), 30)

    def test_mistakes_fall_back_to_the_default(self) -> None:
        with self.assertLogs("config", "WARNING"):
            self.assertEqual(self.read("45s"), 30)
        with self.assertLogs("config", "WARNING"):
            self.assertEqual(self.read("0"), 30)


if __name__ == "__main__":
    unittest.main()
