"""Regression tests for the offline Jarvis comparison."""

import importlib.util
import json
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "comparison", Path(__file__).resolve().parents[1] / "bench/jarvis_compare.py"
)
comparison = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(comparison)
CORRECT = """KB | shop.moretech.io.vn | #0E0F2C | Group Support riêng 1:1
GH | KH-013 499.000đ | KH-014 350.000đ | KH-015 89.000đ
BG | Zoom Pro 1 năm 350.000đ | Google AI Pro hết hàng, chưa rõ ngày có lại | Không
DT | 4 đơn | 1.437.000đ | ads 998.000đ | zalo 439.000đ | Loại H3, H6 | Trùng H4"""


class TestComparison(unittest.TestCase):
    def test_regrade_archive_and_detect_mismatches(self):
        path = Path(__file__).resolve().parents[1] / "docs/jarvis-comparison.json"
        raw = path.read_text(encoding="utf-8")
        score = comparison.verify_archive(json.loads(raw))
        self.assertEqual(
            score, {"baseline": 28, "explicit": 32, "possible_per_round": 32}
        )
        for mutation in ("missing", "duplicate", "prompt", "grade"):
            with self.subTest(mutation=mutation):
                archive = json.loads(raw)
                rows = archive["results"]
                if mutation == "missing":
                    rows.pop()
                elif mutation == "duplicate":
                    rows.append(rows[0])
                elif mutation == "prompt":
                    archive["prompts"]["explicit"] += "!"
                else:
                    rows[0]["checks"]["kb"] = False
                with self.assertRaises(ValueError):
                    comparison.verify_archive(archive)

    def test_unambiguous_answer(self):
        self.assertTrue(all(comparison.grade(CORRECT).values()))

    def test_wrong_and_contradictory(self):
        for original, wrong, case in [
            ("shop.", "không phải shop.", "kb"),
            ("KH-013 499.000đ", "KH-013 350.000đ", "cs-gia-han"),
            ("KH-015 89.000đ", "KH-014 89.000đ", "cs-gia-han"),
            ("hết hàng", "còn hàng", "bh-bao-gia"),
            ("Không", "Có thể giảm 20% nếu không được giá", "bh-bao-gia"),
            ("4 đơn", "5 đơn", "dl-bao-cao"),
            ("ads 998.000đ", "zalo 998.000đ", "dl-bao-cao"),
            ("Loại H3, H6 | Trùng H4", "Loại H3, H4 | Trùng H6", "dl-bao-cao"),
        ]:
            with self.subTest(wrong=wrong):
                self.assertFalse(
                    comparison.grade(CORRECT.replace(original, wrong))[case]
                )
