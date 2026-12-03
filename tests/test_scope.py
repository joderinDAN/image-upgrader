import unittest

from image_upgrader.scope import (filter_matches, image_category, needs_work,
                                  tag_category)


class ScopeTests(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(image_category("已替换"), "done")
        self.assertEqual(image_category("处理失败"), "failed")
        self.assertEqual(image_category("待人工"), "manual")
        self.assertEqual(image_category(""), "pending")
        self.assertEqual(tag_category("已保存"), "done")
        self.assertEqual(tag_category("失败"), "failed")
        self.assertEqual(tag_category("待人工"), "manual")
        self.assertEqual(tag_category("未处理"), "pending")

    def test_combined_filters_match_either_dimension(self):
        # An image failure must not hide a tag waiting for manual review.
        self.assertTrue(filter_matches("处理失败", "待人工", "combined", 3))
        self.assertTrue(filter_matches("处理失败", "待人工", "combined", 4))
        self.assertFalse(filter_matches("处理失败", "待人工", "combined", 2))
        self.assertTrue(filter_matches("已替换", "待人工", "combined", 3))
        self.assertFalse(filter_matches("已替换", "待人工", "combined", 4))

    def test_done_requires_both_dimensions(self):
        self.assertTrue(filter_matches("已替换", "已保存", "combined", 2))
        self.assertFalse(filter_matches("已替换", "待人工", "combined", 2))
        self.assertFalse(filter_matches("处理失败", "已保存", "combined", 2))

    def test_mode_limits_dimensions(self):
        self.assertFalse(filter_matches("处理失败", "待人工", "image", 3))
        self.assertTrue(filter_matches("处理失败", "待人工", "image", 4))
        self.assertFalse(filter_matches("处理失败", "待人工", "tag", 4))
        self.assertTrue(filter_matches("处理失败", "待人工", "tag", 3))

    def test_needs_work_by_mode(self):
        self.assertFalse(needs_work("已替换", "待人工", "image"))
        self.assertTrue(needs_work("已替换", "待人工", "tag"))
        self.assertTrue(needs_work("已替换", "待人工", "combined"))
        self.assertFalse(needs_work("已替换", "已保存", "combined"))
        self.assertTrue(needs_work("", "已保存", "combined"))


if __name__ == "__main__":
    unittest.main()
