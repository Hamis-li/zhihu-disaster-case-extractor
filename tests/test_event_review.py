"""合成材料仅用于检验候选提示，不表示实际事件。"""

import copy
import unittest

from case_bundle import build_bundle
from event_review import review_cases


def rows(*quotes):
    return build_bundle([{
        "title": "模拟记录", "id": str(i), "url": f"https://zhuanlan.zhihu.com/p/{i}",
        "original_text": quote,
        "extract": {"事件概况": {"内容": "模型生成的结论", "证据片段": quote}},
    } for i, quote in enumerate(quotes, 1)])["cases"]


class ReviewTests(unittest.TestCase):
    def test_paraphrases_and_independent_accounts_stay_separate(self):
        cases = rows(
            "2025年6月1日，青禾社区暴雨，救援人员疏散群众120人。",
            "２０２５-０６-０１ 青禾社区强降雨，救援人员转移安置居民120人。",
            "2025/6/1 青禾社区暴雨，志愿者整理物资。",
        )
        original = copy.deepcopy(cases)
        review = review_cases(cases)
        self.assertEqual(cases, original)
        self.assertEqual(review.groups, ((1, 2, 3),))
        self.assertEqual([p.numbers for p in review.matches if p.similar], [(1, 2)])
        self.assertIn("青禾社区", " ".join(review.matches[0].reasons))
        self.assertFalse(review.issues)

    def test_conflicting_dates_places_or_hazards_still_allow_text_comparison(self):
        quote = "2025年6月1日，青禾社区暴雨，居民正在核对名单、领取物资和整理现场记录。"
        for old, new, warning in [("6月1日", "6月2日", "日期不同"),
                                  ("青禾", "青山", "地点不同"), ("暴雨", "火灾", "灾种不同")]:
            with self.subTest(new=new):
                review = review_cases(rows(quote, quote.replace(old, new)))
                self.assertFalse(review.groups)
                self.assertTrue(review.matches[0].similar)
                self.assertIn(warning, " ".join(review.matches[0].reasons))

    def test_no_transitive_join_through_less_specific_material(self):
        review = review_cases(rows(
            "2025年6月1日，郑州市金水区暴雨。",
            "2025年6月1日，郑州强降雨。",
            "2025年6月1日，郑州市二七区暴雨。",
        ))
        self.assertEqual([p.numbers for p in review.matches if p.event], [(1, 2), (2, 3)])
        self.assertEqual(review.groups, ((1, 2),))

    def test_model_claims_and_repeated_titles_do_not_create_matches(self):
        cases = rows("志愿者登记物资", "现场教学活动结束")
        for row in cases:
            row["title"] = "模拟演练如何改进社区应急响应能力"
            row["evidence"][0]["claim"] = "2025年6月1日，青禾社区暴雨，救援人员疏散群众120人。"
        self.assertFalse(review_cases(cases).matches)

    def test_ambiguous_or_missing_event_anchors(self):
        for quote in ("青禾社区发生火灾", "2025年6月1日，暴雨影响全市",
                      "2025年6月1日，河南省暴雨", "2025-06-01，青禾社区整理物资",
                      "2025年6月1日，青禾社区和流水社区发生火灾",
                      "2025年2月29日，青禾社区发生火灾",
                      "2025-06-01，青禾社区复盘2024年火灾",
                      "2025.06.01青禾社区火灾，2025.06.02更新"):
            with self.subTest(quote=quote):
                self.assertFalse(review_cases(rows(quote, quote)).groups)

    def test_same_name_in_different_provinces(self):
        review = review_cases(rows("2025-06-01 浙江省青禾镇暴雨", "2025-06-01 安徽省青禾镇暴雨"))
        self.assertFalse(review.groups)

    def test_numeric_disagreement_remains_visible(self):
        cases = rows("2025-06-01 青禾社区发生火灾，疏散20人。",
                     "2025-06-01 青禾社区发生火灾，疏散120人。")
        review = review_cases(cases)
        self.assertEqual(review.groups, ((1, 2),))
        self.assertIn("数值不同", " ".join(review.matches[0].reasons))

    def test_reordered_semantic_equivalents_and_qualification(self):
        cases = rows("街道人员组织居民转移，现场清点共120人。",
                     "120人已从现场撤离，群众目前全部到达安置点。")
        for row in cases:
            row["title"] = "2025年6月1日青禾社区暴雨"
        match = review_cases(cases).matches[0]
        self.assertTrue(match.similar)
        self.assertIn("语序", " ".join(match.reasons))
        for quote in ("120人尚未撤离，居民信息待统计。", "群众中已有20人撤离。"):
            cases[1]["evidence"][0]["quote"] = quote
            self.assertFalse(review_cases(cases).matches[0].similar)

    def test_zhihu_aliases_and_source_mismatch(self):
        cases = rows("物资检查已完成", "正在检查相关物资", "另一份材料", "来源缺失")
        cases[0]["source_url"] = "https://www.zhihu.com/question/123/answer/1"
        cases[1]["source_url"] = "http://m.zhihu.com/answer/1/"
        cases[2]["source_url"] = "https://www.zhihu.com.example.org/answer/1"
        cases[3].update(source_url="", source_id="")
        review = review_cases(cases)
        self.assertEqual([p.numbers for p in review.matches], [(1, 2)])
        self.assertIn("链接指向同一内容", review.matches[0].reasons)
        self.assertIn("编号不同", " ".join(review.issues[2]))
        self.assertIn("HTTPS", " ".join(review.issues[2]))
        self.assertIn("站外", " ".join(review.issues[3]))
        self.assertIn("缺少原文链接", review.issues[4])
        self.assertIn("缺少来源编号", review.issues[4])

    def test_short_exact_quote_only_warns_about_reuse(self):
        review = review_cases(rows("人员\n转移", "人员转移"))
        self.assertFalse(review.matches[0].event or review.matches[0].similar)
        self.assertIn("有相同引文", " ".join(review.matches[0].reasons))
        self.assertIn("不足 8 字", " ".join(review.issues[1]))

    def test_maximum_batch_deterministic(self):
        cases = rows(*(["2025年6月1日，青禾社区暴雨，救援人员疏散群众120人。"] * 50))
        review = review_cases(cases)
        self.assertEqual(len(review.matches), 1225)
        self.assertEqual(review.groups, (tuple(range(1, 51)),))
        self.assertEqual(review, review_cases(cases))
