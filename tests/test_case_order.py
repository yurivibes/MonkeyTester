import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mt-tests" / "scripts"))
import case_order  # noqa: E402


class CaseOrderTest(unittest.TestCase):
    def test_numbers_first_by_value_then_alphabetical_ignoring_case(self):
        self.assertEqual(
            case_order.sort_cases(["time-check", "Zebra", "10_b", "2_a", "02_c", "alpha", "1"]),
            ["1", "2_a", "02_c", "10_b", "alpha", "time-check", "Zebra"])

    def test_equal_numbers_order_by_the_rest(self):
        self.assertEqual(case_order.sort_cases(["3-b", "3-a"]), ["3-a", "3-b"])


if __name__ == "__main__":
    unittest.main()
