"""案例包契约与边界测试，使用标准库即可离线运行。"""

import json
import unittest

from case_bundle import DIMENSIONS, build_bundle, bundle_bytes, review_hints


def article(number="101", quote="记录了降雨"):
    return {
        "id": number,
        "title": "回放样例",
        "url": f"https://www.zhihu.com/question/{number}",
        "original_text": "样例中记录了降雨。\n10 20",
        "extract": {"事件概况": {"内容": "记录降雨", "证据片段": quote}},
    }


class BundleTests(unittest.TestCase):
    def test_only_matched_evidence_and_public_fields_are_exported(self):
        case = article()
        case["comments"] = ["评论中的句子"]
        case["oauth_user"] = {"_oauth_token": "secret"}
        case["url"] += "?token=secret#shared"
        case["reviewed"] = True
        case["extract"].update({
            "风险因素": {"内容": "不可靠", "证据片段": "评论中的句子"},
            "应急处置措施": {"内容": "不可靠", "证据片段": "1020"},
            "经验教训": {"内容": "⚠️原文未提及", "证据片段": "降雨"},
        })
        bundle = build_bundle([case, article(), article("202", "伪造引文")])
        self.assertEqual(json.loads(bundle_bytes(bundle)), {
            "schema": "zhiweijian.cases.v1",
            "cases": [{
                "title": "回放样例", "source_id": "101",
                "source_url": "https://www.zhihu.com/question/101",
                "evidence": [{"dimension": "事件概况", "claim": "记录降雨", "quote": "记录了降雨"}],
            }],
        })

    def test_quote_must_appear_in_the_actual_input(self):
        case = article()
        case["original_text"] = "文" * 6000 + "记录了降雨"
        with self.assertRaisesRegex(ValueError, "引文"):
            build_bundle([case])
        case = article(quote="“记录了降雨”")
        case["original_text"] = "记录了\n降雨"
        case.pop("id")
        case.pop("url")
        row = build_bundle([case])["cases"][0]
        self.assertEqual((row["source_id"], row["source_url"]), ("", ""))
        self.assertEqual(row["evidence"][0]["quote"], "记录了降雨")

    def test_shared_sources_and_quotes_get_hints_without_merging_different_cases(self):
        same_source = article(quote="样例中")
        different_source = article("202")
        different_source["title"] = "另一篇"
        bundle = build_bundle([article(), same_source, different_source])
        hints = list(review_hints(bundle))
        self.assertEqual(len(bundle["cases"]), 3)
        self.assertEqual(len(hints), 2)
        self.assertIn("1、2 条指向相同来源", hints[0])
        self.assertIn("1、3 条含相同引文", hints[1])

    def test_invalid_metadata_and_excess_lengths_do_not_silently_truncate(self):
        for url in ("javascript:alert(1)", "https://", "https://name:secret@example.com",
                    "https://a\\b", "https://example.com:99999", "https://a b", "https://a/" + "x" * 2040):
            with self.subTest(url=url), self.assertRaises(ValueError):
                build_bundle([{**article(), "url": url}])
        for key, value in (("title", " "), ("title", "字" * 301), ("id", "x" * 129),
                           ("title", "a\x00b"), ("id", "\ud800")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                build_bundle([{**article(), key: value}])
        for key in ("内容", "证据片段"):
            case = article()
            case["original_text"] += "雨" * 2001
            case["extract"]["事件概况"][key] = "雨" * 2001
            with self.assertRaisesRegex(ValueError, "2000"):
                build_bundle([case])

    def test_actual_utf8_byte_and_deduplicated_record_limits(self):
        cases = [article(str(i)) for i in range(50)]
        self.assertEqual(len(build_bundle(cases + cases)["cases"]), 50)
        with self.assertRaisesRegex(ValueError, "50"):
            build_bundle(cases + [article("51")])
        for case in cases:
            case["original_text"] = "雨" * 2000
            case["extract"] = {name: {"内容": "雨" * 2000, "证据片段": "雨" * 2000}
                               for name, _ in DIMENSIONS}
        self.assertEqual(len(build_bundle(cases[:1])["cases"][0]["evidence"]), 4)
        with self.assertRaisesRegex(ValueError, "2 MiB"):
            build_bundle(cases)
