"""公开资料录入、下载、回执和页面隔离的离线测试。"""

import csv
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from case_bundle import MAX_CASES, bundle_bytes
from case_receipt import check_receipt, material_id
from public_reports import index_csv, make_report, public_link, report_bundle, zhengzhou_examples


def parse_csv(raw):
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def linked(row):
    entry = {"material_id": material_id(row), "state": "linked"}
    return json.dumps({"schema": "zhiweijian.receipt.v1", "entries": [entry]}).encode()


class ReportTests(unittest.TestCase):
    def test_demo_matches_v1_and_index_after_receipt_filter(self):
        reports = zhengzhou_examples()
        bundle = report_bundle(reports)
        self.assertEqual(bundle["schema"], "zhiweijian.cases.v1")
        rows = bundle["cases"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[0]), {"title", "source_id", "source_url", "evidence"})
        self.assertEqual(check_receipt(rows, linked(rows[0])).linked, (1,))
        self.assertNotIn(reports[0].photo_credit, bundle_bytes(bundle).decode())
        all_rows = parse_csv(index_csv(reports, bundle))
        self.assertEqual([x["material_id"] for x in all_rows], list(map(material_id, rows)))
        self.assertEqual(all_rows[0]["事发日期"], "2021-07-20")
        self.assertEqual(all_rows[0]["发布时间"], "2021-07-21 01:45:49")
        self.assertEqual(all_rows[0]["图文出处页"], reports[0].photo_url)
        self.assertEqual(parse_csv(index_csv(reports, {"cases": rows[1:]})), all_rows[1:])

    def test_public_query_and_pdf_fragment_are_retained_but_tracking_is_removed(self):
        url = "https://press.example/news?id=1&utm_source=x&articleId=2&from=share#page=7"
        clean = "https://press.example/news?id=1&articleId=2#page=7"
        self.assertEqual(public_link(url), clean)
        self.assertEqual(public_link("http://报纸.中国/稿件?article_id=123#section"), "http://报纸.中国/稿件?article_id=123#section")
        kwargs = dict(title="本地信息", quote="现场道路情况。", source_url=url)
        a = make_report(**kwargs)
        b = make_report(**kwargs, photo_url=url, photo_credit="图集页")
        self.assertEqual(a.case["source_url"], clean)
        self.assertEqual(b.photo_url, clean)
        self.assertEqual(material_id(a.case), material_id(b.case))

    def test_invalid_or_private_addresses_are_rejected_without_network(self):
        urls = ["file:///report", "javascript:alert(1)", "http://localhost:8888",
                "http://127.0.0.1", "http://[::1]/", "http://name.local/", "https://a.example:0",
                "https://user@a.example", "https://a.example:88888", "https://a.example/x y",
                "https://a.example/" + "a"*2048, "https://a.example\\b", "https://a.example/?access_token=x",
                "https://a.example/?id=%2574oken%253Dxyz", "https://a.example/#token=value",
                "https://a.example/?signature=abc", "https://a.example/?id=1&uid=9"]
        with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected lookup")):
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    public_link(url)

    def test_plain_text_metadata_validation_and_csv_escaping(self):
        report = make_report(title="@标题", publisher="+机构", quote='=1+1\n"文字",下段')
        item = report.case["evidence"][0]
        self.assertEqual(item["claim"], item["quote"])
        self.assertFalse(report.case["source_url"])
        row, = parse_csv(index_csv([report], report_bundle([report])))
        self.assertEqual(row["标题"], "'@标题")
        self.assertEqual(row["发布机构"], "'+机构")
        self.assertEqual(row["原文摘录"], "'" + item["quote"])
        self.assertEqual(row["发布时间"], "")
        for edit in ({"title": " "}, {"published": "2026-02-30"}, {"event_date": "2026"},
                     {"published": "2026-01-10 27:68"}, {"photo_credit": "缺少链接"},
                     {"photo_url": "https://photo.example/1"}, {"claim": "q"*2001},
                     {"quote": "示例 https://a.example/?token=test"}, {"quote": "..."}, {"quote": "a"*2001}):
            with self.subTest(edit=list(edit)), self.assertRaises(ValueError):
                make_report(**{"title": "新闻", "quote": "原文", **edit})

    def test_no_duplicate_or_empty_export(self):
        report = make_report(title="提要", quote="记录")
        for rows in [[], [report, report], [report]*(MAX_CASES+1)]:
            with self.assertRaises(ValueError):
                report_bundle(rows)


class PublicPageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("streamlit.secrets", {}))
        self.enterContext(patch.dict(os.environ, {"ZHIHU_OAUTH_APP_ID": "", "ZHIHU_OAUTH_APP_KEY": "",
                                                 "ZHIHU_ACCESS_SECRET": "private-test"}))
        self.http = self.enterContext(patch("requests.sessions.Session.request",
                                            side_effect=AssertionError("unexpected request")))
        self.download = self.enterContext(patch("streamlit.delta_generator.DeltaGenerator.download_button"))
        self.app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=15)

    def tearDown(self):
        self.http.assert_not_called()

    def field(self, label):
        return next(widget for widget in self.app.text_input if widget.label == label)

    def submit(self):
        return next(b for b in self.app.button if b.label in ("加入材料", "保存修改")).click()

    def downloads(self, action, count):
        self.download.reset_mock()
        action.run()
        self.assertFalse(self.app.exception)
        self.assertEqual(self.download.call_count, 2)
        bundle = json.loads(self.download.call_args_list[0].args[1])
        index = parse_csv(self.download.call_args_list[1].args[1])
        self.assertEqual(len(index), count)
        self.assertEqual([r["material_id"] for r in index], list(map(material_id, bundle["cases"])))
        return bundle["cases"]

    def test_deep_link_and_receipt(self):
        self.app.query_params["mode"] = "reports"
        self.app.query_params["event"] = "zhengzhou"
        rows = self.downloads(self.app, 2)
        self.assertEqual(rows, [r.case for r in zhengzhou_examples()])
        self.assertFalse(self.app.text_input)
        upload = self.app.file_uploader[0].set_value(("receipt.json", linked(rows[0]), "application/json"))
        self.assertEqual(self.downloads(upload, 2), rows)
        self.assertEqual(self.downloads(self.app.checkbox[0].check(), 1), rows[1:])
        self.app.button(key="back_from_reports").click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(self.app.file_uploader)
        self.assertFalse(self.app.text_input)
        self.assertNotIn("mode", self.app.query_params)
        self.assertNotIn("event", self.app.query_params)

    def test_recent_demo_switch_and_change_protection(self):
        self.app.query_params["mode"] = "reports"
        self.app.query_params["event"] = "huining"
        rows = self.downloads(self.app, 2)
        self.assertIn("柳家岔村", rows[0]["evidence"][0]["quote"])
        self.assertTrue(rows[1]["source_url"].endswith("742858.shtml"))
        self.assertIn("4 支", rows[1]["evidence"][0]["claim"])
        self.assertIn("12 月 15 日 8 时", rows[1]["evidence"][0]["claim"])
        history = self.downloads(self.app.button(key="switch_example").click(), 2)
        self.assertEqual(history, [r.case for r in zhengzhou_examples()])
        # AppTest 1.63 将单值参数表示为列表，1.68 返回字符串。
        event = self.app.query_params["event"]
        self.assertEqual([event] if isinstance(event, str) else event, ["zhengzhou"])
        self.app.button(key="confirm_drop_0").click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(any(b.key == "switch_example" for b in self.app.button))
        self.app.button(key="back_from_reports").click().run()
        self.assertEqual(self.downloads(self.app.button(key="resume_reports").click(), 1), history[1:])

    def test_add_edit_clear_without_auth(self):
        self.app.run()
        self.app.button(key="start_reports").click().run()
        self.assertFalse(self.app.exception)
        self.field("报道标题 *").input("第一篇")
        self.submit().run()
        self.assertTrue(self.app.error)
        self.assertEqual(self.field("报道标题 *").value, "第一篇")
        self.app.text_area[0].input("公开照片及文字。")
        rows = self.downloads(self.submit(), 1)
        self.app.button(key="edit_source_0").click().run()
        self.field("报道标题 *").input("改后标题")
        revised = self.downloads(self.submit(), 1)
        self.assertNotEqual(rows, revised)
        self.app.button(key="add_report").click().run()
        self.assertEqual(self.field("报道标题 *").value, "")
        self.assertEqual(self.app.text_area[0].value, "")
        self.field("报道标题 *").input("第二篇")
        self.app.text_area[0].input("第二段。")
        self.assertEqual(self.downloads(self.submit(), 2)[0], revised[0])
        self.app.button(key="clear_reports").click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(self.app.session_state["reports"])
        self.assertFalse(self.app.file_uploader)
        self.assertNotIn("cfg_secret", self.app.session_state)

    def test_editing_other_report_and_cancelling_do_not_transfer_drafts(self):
        self.app.query_params["mode"] = "reports"
        self.app.query_params["event"] = "huining"
        first, second = self.downloads(self.app, 2)
        self.app.button(key="edit_source_0").click().run()
        self.assertEqual(self.field("报道标题 *").value, first["title"])
        self.field("报道标题 *").input("已保存的标题")
        self.field("发布机构").input("第一条的发布机构")
        saved = self.downloads(self.submit(), 2)
        self.assertEqual(saved[0]["title"], "已保存的标题")
        self.assertEqual(saved[1], second)

        self.app.button(key="edit_source_1").click().run()
        self.assertEqual(self.field("报道标题 *").value, second["title"])
        self.assertEqual(self.field("原文链接").value, second["source_url"])
        self.assertEqual(self.field("发布机构").value, "应急管理部")
        self.assertEqual(self.field("图文出处页").value, "")
        self.assertEqual(self.field("图片署名与说明").value, "")
        evidence = second["evidence"][0]
        self.assertEqual(self.app.text_area[0].value, evidence["quote"])
        self.assertEqual(self.app.selectbox[0].value, evidence["dimension"])
        self.assertEqual(self.field("你的概括").value, evidence["claim"])
        self.field("报道标题 *").input("不应保存的草稿")
        self.field("发布时间").input("错误日期")
        self.submit().run()
        self.assertTrue(self.app.error)
        self.assertEqual(self.field("报道标题 *").value, "不应保存的草稿")
        cancel = next(b for b in self.app.button if b.label == "取消")
        self.assertEqual(self.downloads(cancel.click(), 2), saved)

        self.app.button(key="edit_source_1").click().run()
        self.assertEqual(self.field("报道标题 *").value, second["title"])
        self.assertEqual(self.field("发布时间").value, "2026-12-15 21:15")
        self.field("报道标题 *").input("修订第二条")
        revised = self.downloads(self.submit(), 2)
        self.assertEqual(revised[0], saved[0])
        self.assertEqual(revised[1], {**second, "title": "修订第二条"})
        self.app.button(key="add_report").click().run()
        self.assertTrue(all(field.value == "" for field in [*self.app.text_input, *self.app.text_area]))
        self.assertEqual(self.app.selectbox[0].value, "事件概况")


if __name__ == "__main__":
    unittest.main()
