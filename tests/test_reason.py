import unittest

from image_upgrader.reason import (image_reason_group, reason_matches,
                                  tag_reason_group)


class ReasonTests(unittest.TestCase):
    def test_image_manual_groups(self):
        self.assertEqual(image_reason_group("待人工", "存在多个不同画面组，无法明确对应图片"),
                         "multiple_groups")
        self.assertEqual(image_reason_group("待人工", "候选画面未通过保守内容核验"),
                         "content_mismatch")
        self.assertEqual(image_reason_group("待人工", "前5条来源最高相似度 75%，低于80%"),
                         "low_similarity")
        self.assertEqual(image_reason_group("待人工", "达标来源暂不支持自动取图"),
                         "unsupported_source")
        self.assertEqual(image_reason_group("待人工", "其他原因"), "other")

    def test_image_failure_groups(self):
        self.assertEqual(image_reason_group("名称冲突", "目标文件已存在"), "file")
        self.assertEqual(image_reason_group("查询失败", "HTTP 429"), "rate")
        self.assertEqual(image_reason_group("处理失败", "登录失效"), "login")
        self.assertEqual(image_reason_group("无法访问", "HTTP 403"), "access")
        self.assertEqual(image_reason_group("处理失败", "连接超时"), "network")
        self.assertEqual(image_reason_group(
            "查询失败", "SauceNAO 查询失败（服务状态 -5），请检查图片或稍后重试"),
            "service_status")
        self.assertEqual(image_reason_group("处理失败", ""), "other")

    def test_tag_manual_groups(self):
        self.assertEqual(tag_reason_group("待人工", "标签来源存在多个不同画面组，请人工确认"),
                         "multiple_groups")
        self.assertEqual(tag_reason_group("待人工", "标签来源画面未匹配"), "tag_mismatch")
        self.assertEqual(tag_reason_group("待人工", "仅读取来源标签，未核验画面；保存前请人工确认"),
                         "tag_unverified")
        self.assertEqual(tag_reason_group("待人工", "没有相似度达标且可核验的标签来源"),
                         "low_similarity")
        self.assertEqual(tag_reason_group("待人工", "其他原因"), "other")

    def test_tag_failure_groups(self):
        self.assertEqual(tag_reason_group("失败", "HTTP 503"), "network")
        self.assertEqual(tag_reason_group("失败", "HTTP 429"), "rate")
        self.assertEqual(tag_reason_group("失败", "认证失败"), "login")
        self.assertEqual(tag_reason_group("失败", "无权限"), "access")
        self.assertEqual(tag_reason_group("失败", "目标文件已存在"), "file")
        self.assertEqual(tag_reason_group(
            "失败", "SauceNAO 查询失败（服务状态 -5），请检查图片或稍后重试"),
            "service_status")

    def test_non_problem_status_has_no_reason_group(self):
        self.assertIsNone(image_reason_group("已替换", "画面明确且尺寸提升"))
        self.assertIsNone(tag_reason_group("已保存", "画面核验通过"))

    def test_reason_matches_dimension_and_status(self):
        self.assertTrue(reason_matches("image", "multiple_groups", "待人工", "已保存",
                                       "multiple_groups", None))
        self.assertFalse(reason_matches("image", "tag_mismatch", "待人工", "待人工",
                                        "multiple_groups", "tag_mismatch"))
        self.assertTrue(reason_matches("tag", "tag_mismatch", "已替换", "待人工",
                                       None, "tag_mismatch"))
        self.assertFalse(reason_matches("tag", "tag_mismatch", "已替换", "已保存",
                                        None, None))


if __name__ == "__main__":
    unittest.main()
