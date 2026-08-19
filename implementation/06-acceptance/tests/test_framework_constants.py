from __future__ import annotations

import unittest

from acceptance.constants import (
    ALLOWED_RELEASE_OBJECTS,
    CATEGORIES,
    NODE_RUNTIME,
    PYTHON_RUNTIME,
    SUPER_STORE_SHA256,
)


class ConstantsTests(unittest.TestCase):
    def test_frozen_categories_and_release_objects(self) -> None:
        self.assertEqual(("plus", "pro_5x", "pro_20x"), CATEGORIES)
        self.assertEqual(
            ("recharge-app", "recharge-control"),
            ALLOWED_RELEASE_OBJECTS,
        )
        self.assertNotIn("super-store", ALLOWED_RELEASE_OBJECTS)
        self.assertNotIn("chrome1-local-archive", ALLOWED_RELEASE_OBJECTS)

    def test_fixed_absolute_runtimes_and_hash(self) -> None:
        self.assertTrue(PYTHON_RUNTIME.is_absolute())
        self.assertTrue(NODE_RUNTIME.is_absolute())
        self.assertEqual(64, len(SUPER_STORE_SHA256))
        self.assertEqual(SUPER_STORE_SHA256, SUPER_STORE_SHA256.upper())


if __name__ == "__main__":
    unittest.main()
