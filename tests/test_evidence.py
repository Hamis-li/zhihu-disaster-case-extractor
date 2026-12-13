"""Run from the project root with python -m unittest discover -s tests."""

import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from streamlit.testing.v1 import AppTest

from case_receipt import SCHEMA, material_id


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("streamlit.secrets", {}))
        self.enterContext(patch.dict(os.environ, {
            "ZHIHU_ACCESS_SECRET": "", "ZHIHU_OAUTH_APP_ID": "", "ZHIHU_OAUTH_APP_KEY": "",
        }))
        self.app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=15)
        self.app.session_state["oauth_user"] = {"fullname": "离线测试"}
        self.post = self.enterContext(patch("requests.post"))
        self.get = self.enterContext(patch("requests.get", side_effect=AssertionError("Unexpected GET")))
        self.download = self.enterContext(patch("streamlit.download_button"))

    def click(self, label):
        next(b for b in self.app.button if b.label == label).click().run()
        self.assertFalse(self.app.exception)

    def click_with_response(self, label, result):
        message = {"content": json.dumps(result, ensure_ascii=False)}
        self.post.return_value.json.return_value = {"choices": [{"message": message}]}
        self.click(label)

    def extract(self, body, result):
        self.app.session_state["search_results"] = [{
            "title": "示例标题", "excerpt": body, "comments": ["评论文字"],
        }]
        self.app.run()
        self.app.text_input(key="cfg_secret").input("test-only")
        self.app.checkbox(key="chk_0").check().run()
        self.click_with_response("🃏 萃取选中案例", result)
        return self.app.session_state["extracted_cases"]

    def test_first_visit_from_another_directory(self):
        self.app.session_state["oauth_user"] = None
        with TemporaryDirectory() as folder, chdir(folder):
            self.app.run()
            self.assertFalse(self.app.exception)
            self.assertTrue(any("尚未配置" in m.value for m in self.app.warning))
            self.assertFalse(any("点击「🔑 登录知乎账号」" in m.value for m in self.app.markdown))
            with patch.dict(os.environ, {"ZHIHU_OAUTH_APP_ID": "demo", "ZHIHU_OAUTH_APP_KEY": "demo"}):
                self.app.run()
                self.assertFalse(self.app.exception)
                self.assertTrue(any(b.key == "oauth_login" for b in self.app.button))
                self.assertFalse(any(b.label == "检索" for b in self.app.button))
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_api_controls_require_login_even_with_deployment_secret(self):
        self.app.session_state["oauth_user"] = None
        with patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": "test-only"}):
            for cred in ("", "demo"):
                with patch.dict(os.environ, {"ZHIHU_OAUTH_APP_ID": cred, "ZHIHU_OAUTH_APP_KEY": cred}):
                    self.app.run()
                    self.assertFalse(self.app.exception)
                    self.assertFalse(self.app.text_input)
                    self.assertFalse(self.app.file_uploader)
                    self.assertFalse(any(b.label in ("测试API", "查询剩余额度", "检索")
                                         for b in self.app.button))
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_login_buttons_share_authorization_flow_without_exposing_parameters(self):
        self.app.session_state["oauth_user"] = None
        env = {"ZHIHU_OAUTH_APP_ID": "test-app", "ZHIHU_OAUTH_APP_KEY": "test-private",
               "ZHIHU_OAUTH_REDIRECT_URI": "https://example.org/callback"}
        with patch.dict(os.environ, env), patch("streamlit.link_button") as link:
            self.app.run()
            link.assert_not_called()
            previous = ""
            for key in ("oauth_login_main", "oauth_login"):
                link.reset_mock()
                self.app.button(key=key).click().run()
                self.assertFalse(self.app.exception)
                self.assertEqual(link.call_count, 1)
                dest = urlsplit(link.call_args.args[1])
                query = parse_qs(dest.query)
                state = self.app.session_state["oauth_state"]
                self.assertTrue(state and state != previous)
                previous = state
                self.assertEqual(dest.hostname, "openapi.zhihu.com")
                self.assertEqual(set(query), {"redirect_uri", "app_id", "response_type", "state"})
                self.assertTrue(query["state"] == [state] and query["response_type"] == ["code"])
                rendered = "".join(m.value for m in [*self.app.markdown, *self.app.caption])
                self.assertFalse(any(v in rendered for v in (*env.values(), state)))
                self.assertFalse(self.app.file_uploader)
                self.assertFalse(self.app.text_input)
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_failed_login_does_not_echo_callback_data(self):
        self.app.session_state["oauth_user"] = None
        self.app.query_params["code"] = "synthetic-code"
        self.post.return_value.json.return_value = {"message": "callback?code=synthetic-code"}
        with patch.dict(os.environ, {"ZHIHU_OAUTH_APP_ID": "demo", "ZHIHU_OAUTH_APP_KEY": "demo"}):
            self.app.run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any("登录失败" in m.value for m in self.app.warning))
        self.assertFalse(any("synthetic-code" in m.value for m in self.app.warning))
        self.assertFalse(self.app.file_uploader)
        self.assertFalse(self.app.session_state["oauth_user"])
        self.get.assert_not_called()

    def test_logout_clears_personal_data_before_another_login(self):
        self.extract("登录测试正文", {"事件概况": {"内容": "案例", "证据片段": "登录测试正文"}})
        self.app.session_state["last_report"] = "旧报告"
        self.app.session_state["bookmarks"] = [{"title": "旧收藏"}]
        self.app.session_state["chat_history"] = [{"question": "旧问题", "answer": "旧回答"}]
        self.click("🚪 退出登录")
        self.app.run()
        self.assertNotIn("cfg_secret", self.app.session_state)
        for key in ("oauth_user", "bookmarks", "chat_history", "last_report", "search_results",
                    "extracted_cases"):
            self.assertFalse(self.app.session_state[key], key)
        self.app.session_state["oauth_user"] = {"fullname": "新用户"}
        self.download.reset_mock()
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertEqual(self.app.text_input(key="cfg_secret").value, "")
        self.download.assert_not_called()

    def test_quota_follows_field_names_and_handles_empty_success(self):
        self.app.run()
        self.app.text_input(key="cfg_secret").input("test-only")
        self.get.side_effect = None
        self.get.return_value.json.return_value = {"Code": 0, "Data": [{
            "RemainingQuota": 93, "APIName": "搜索", "APIID": 1, "TotalQuota": 100,
            "TotalUsed": 7, "ExtraField": "无关字段",
        }]}
        self.click("查询剩余额度")
        self.assertEqual(self.app.dataframe[0].value.iloc[0].tolist(), [1, "搜索", 100, 7, 93])
        self.app.session_state["last_error"] = "此前连接失败"
        self.get.return_value.json.return_value = {"Code": 0, "Data": []}
        self.click("查询剩余额度")
        self.assertFalse(self.app.error)
        self.assertTrue(any("暂无额度" in m.value for m in self.app.info))

    def test_quota_recognizes_field_variants_and_warns_on_unknown_rows(self):
        self.app.run()
        self.app.text_input(key="cfg_secret").input("test-only")
        self.get.side_effect = None
        self.get.return_value.json.return_value = {"Code": 0, "Data": [
            {"ApiID": 1, "ApiName": "检索", "remaining_quota": 0},
        ]}
        self.click("查询剩余额度")
        row = self.app.dataframe[0].value.iloc[0]
        self.assertEqual((row["APIID"], row["名称"], row["剩余"]), (1, "检索", 0))
        self.assertTrue(row[["总额度", "已用"]].isna().all())
        for malformed in ([{"Unexpected": 1}], [{"APIID": 1}, {}], [{"TotalUsed": []}], {}):
            self.get.return_value.json.return_value = {"Code": 0, "Data": malformed}
            self.click("查询剩余额度")
            self.assertFalse(self.app.dataframe)
            self.assertTrue(any("无法识别" in m.value for m in self.app.warning))

    def test_unverified_claims_are_not_counted_highlighted_or_exported(self):
        cases = self.extract("第一句。", {
            "事件概况": {"内容": "示例一", "证据片段": "第一句"},
            "风险因素": {"内容": "示例二", "证据片段": "评论文字"},
            "应急处置措施": {"内容": "示例三", "证据片段": ""},
            "经验教训": {"内容": "示例四", "证据片段": "虚构片段"},
            "completeness": {"percent": "100%"},
        })
        self.assertEqual(cases[0]["extract"]["completeness"], {
            "total": 4, "has_evidence": 1, "missing": 3, "percent": "25%",
        })
        report = self.download.call_args.kwargs["data"]
        self.assertIn("示例一", report)
        self.assertIn("第一句", report)
        self.assertIn("引文未核实", report)
        rendered = "".join(block.value for block in self.app.markdown)
        for unsupported in ("示例二", "示例三", "示例四", "评论文字", "虚构片段"):
            self.assertNotIn(unsupported, report + rendered)

    def test_download_review_bundle_alongside_markdown_only_for_matched_claims(self):
        self.extract("导出正文", {"事件概况": {"内容": "降雨", "证据片段": "正文"}})
        by_mime = {call.kwargs["mime"]: call.kwargs["data"] for call in self.download.call_args_list}
        self.assertIn("降雨", by_mime["text/markdown"])
        bundle = json.loads(by_mime["application/json"])
        self.assertEqual(bundle["cases"][0]["evidence"][0]["quote"], "正文")
        self.extract("无引文正文", {"事件概况": {"内容": "降雨", "证据片段": "找不到"}})
        self.download.reset_mock()
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertEqual([c.kwargs["mime"] for c in self.download.call_args_list], ["text/markdown"])

    def test_review_and_manual_omission_only_affect_json_for_this_batch(self):
        cases = []
        for i, text in enumerate(("2025年6月1日，青禾社区暴雨，救援人员疏散群众120人。",
                                  "2025-06-01 青禾社区强降雨，救援人员撤离居民120人。"), 1):
            cases.append({
                "title": f"演示材料{i}", "id": str(i), "original_text": text,
                "url": f"https://zhuanlan.zhihu.com/p/{i}?token=secret",
                "extract": {"事件概况": {"内容": "模拟案例", "证据片段": text}},
            })

        def downloads():
            return {c.kwargs["mime"]: c.kwargs["data"] for c in self.download.call_args_list}

        self.app.session_state["extracted_cases"] = cases
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any("引文近重复 1 对" in c.value for c in self.app.caption))
        self.assertTrue(any("共同线索" in c.value for c in self.app.info))
        self.assertNotIn("secret", "".join(c.value for c in self.app.text))
        bundle = json.loads(downloads()["application/json"])
        self.assertEqual(len(bundle["cases"]), 2)
        self.app.selectbox(key="bundle_review").select((2,)).run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any(c.value == "演示材料2" for c in self.app.text))
        self.assertFalse(any(c.value == "演示材料1" for c in self.app.text))

        self.download.reset_mock()
        self.app.multiselect(key="bundle_omit").select(2).run()
        self.assertFalse(self.app.exception)
        filtered = json.loads(downloads()["application/json"])
        self.assertEqual(filtered, {"schema": bundle["schema"], "cases": bundle["cases"][:1]})
        self.assertIn("演示材料2", downloads()["text/markdown"])
        self.assertIn("https://zhuanlan.zhihu.com/p/2", downloads()["text/markdown"])
        self.assertNotIn("secret", downloads()["text/markdown"])
        self.assertEqual(self.app.session_state["extracted_cases"], cases)
        self.download.reset_mock()
        self.app.multiselect(key="bundle_omit").select(1).run()
        self.assertFalse(self.app.exception)
        self.assertEqual(set(downloads()), {"text/markdown"})
        self.post.assert_not_called()
        self.get.assert_not_called()

        self.extract("新批次模拟材料", {"事件概况": {"内容": "新批次", "证据片段": "模拟材料"}})
        self.assertEqual(self.app.multiselect(key="bundle_omit").value, [])
        self.assertEqual(len(json.loads(downloads()["application/json"])["cases"]), 1)

    def test_receipt_filters_only_explicit_downloads_and_resets_on_changes(self):
        fixtures = Path(__file__).resolve().parents[1] / "examples" / "receipt"
        pack = json.loads((fixtures / "cases.json").read_bytes())
        raw = (fixtures / "receipt.json").read_bytes()
        cases = [{
            "title": row["title"], "id": row["source_id"], "url": row["source_url"],
            "original_text": "\n".join(e["quote"] for e in row["evidence"]),
            "extract": {e["dimension"]: {"内容": e["claim"], "证据片段": e["quote"]}
                        for e in row["evidence"]},
        } for row in pack["cases"]]

        def exported(widget, expected):
            self.download.reset_mock()
            widget.run()
            self.assertFalse(self.app.exception)
            files = {c.kwargs["mime"]: c.kwargs["data"] for c in self.download.call_args_list}
            for row in pack["cases"]:
                self.assertIn(row["title"], files["text/markdown"])
            if expected:
                self.assertEqual(json.loads(files["application/json"]), {
                    "schema": pack["schema"], "cases": [pack["cases"][n-1] for n in expected]})
            else:
                self.assertNotIn("application/json", files)

        def upload(content):
            return self.app.file_uploader[0].set_value(("receipt.json", content, "application/json"))

        self.app.session_state["extracted_cases"] = cases
        exported(self.app, [1, 2, 3])
        exported(upload(raw), [1, 2, 3])
        self.assertTrue(any("已关联 1 条" in m.value and "无记录 1 条" in m.value and
                            "多余 1 条" in m.value and "待审 1 条" in m.value for m in self.app.markdown))
        self.assertEqual(self.app.dataframe[-1].value["回执状态"].tolist(), ["已关联", "待审", "无记录"])
        self.assertFalse(self.app.checkbox[0].value)
        exported(self.app.checkbox[0].check(), [2, 3])
        exported(self.app.multiselect(key="bundle_omit").select(2), [1, 3])
        self.assertEqual(self.app.dataframe[-1].value["原序号"].tolist(), [1, 3])
        self.assertFalse(self.app.checkbox[0].value)
        exported(self.app.checkbox[0].check(), [3])
        all_linked = json.dumps({"schema": SCHEMA, "entries": [
            {"material_id": material_id(row), "state": "linked"} for row in pack["cases"]]}).encode()
        exported(upload(all_linked), [1, 3])
        self.assertFalse(self.app.checkbox[0].value)
        exported(self.app.checkbox[0].check(), [])
        exported(upload(b"{}"), [1, 3])
        self.assertFalse(self.app.checkbox)
        self.assertTrue(any("不按回执排除" in msg.value for msg in self.app.warning))
        exported(upload(raw), [1, 3])
        exported(self.app.checkbox[0].check(), [3])
        exported(self.app.file_uploader[0].set_value(None), [1, 3])
        self.assertEqual(self.app.session_state["extracted_cases"], cases)
        self.get.assert_not_called()
        self.post.assert_not_called()
        exported(upload(raw), [1, 3])
        exported(self.app.checkbox[0].check(), [3])
        self.extract("另一批", {"事件概况": {"内容": "换批", "证据片段": "另一批"}})
        self.assertIsNone(self.app.file_uploader[0].value)
        self.assertFalse(any(c.key.startswith("receipt_only") for c in self.app.checkbox))

    def test_formatting_and_source_boundaries(self):
        cases = self.extract("正文，\n下一行。10 20".ljust(6000) + "截断部分", {
            "事件概况": {"内容": "概况", "证据片段": " “正文，下一行。” "},
            "风险因素": {"内容": "内容", "证据片段": "截断部分"},
            "应急处置措施": {"内容": "内容", "证据片段": "1020"},
            "经验教训": {"内容": "⚠️ 原文未提及", "证据片段": "正文"},
        })
        result = cases[0]["extract"]
        self.assertEqual(result["事件概况"]["证据片段"], "正文，下一行。")
        self.assertEqual(result["经验教训"]["内容"], "⚠️原文未提及")
        self.assertEqual(result["completeness"]["percent"], "25%")

    def test_invalid_fields_cannot_resurrect_old_report_or_conversation(self):
        self.app.session_state["last_report"] = "旧报告"
        self.app.session_state["last_commonality"] = "旧分析"
        self.app.session_state["chat_history"] = [{"question": "旧问题", "answer": "旧回答"}]
        cases = self.extract("正文。", {
            "事件概况": None, "风险因素": [],
            "应急处置措施": {"内容": "内容", "证据片段": ["正文"]},
            "经验教训": {"内容": "内容", "证据片段": "。"},
        })
        self.assertEqual(cases[0]["extract"]["completeness"]["percent"], "0%")
        self.assertEqual(self.app.session_state["chat_history"], [])
        self.assertNotIn("旧", self.download.call_args.kwargs["data"])

    def test_non_object_response_is_skipped(self):
        self.assertFalse(self.extract("无效返回", [None]))
        self.download.assert_not_called()
        self.assertTrue(any("已跳过" in w.value for w in self.app.warning))

    def test_extraction_retries_after_failure_then_reuses_success(self):
        self.assertFalse(self.extract("重试正文", None))
        self.click_with_response("🃏 萃取选中案例", {
            "事件概况": {"内容": "重试成功", "证据片段": "重试正文"},
        })
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("重试成功", self.download.call_args.kwargs["data"])
        self.click("🃏 萃取选中案例")
        self.assertEqual(self.post.call_count, 2)

    def test_quick_search_replaces_keyword_and_resets_selection(self):
        previous = self.extract("保留原材料", {
            "事件概况": {"内容": "原案例", "证据片段": "保留原材料"},
        })
        self.get.side_effect = None
        self.get.return_value.json.return_value = {"Code": 0, "Data": {"Items": [
            {"ContentID": 10, "Title": "台风案例", "ContentText": "台风预警"},
        ]}}
        self.app.text_input(key="search_keyword").input("山洪").run()
        self.click("台风")
        self.assertEqual(self.get.call_args.kwargs["params"]["Query"], "台风")
        self.assertEqual(self.app.text_input(key="search_keyword").value, "台风")
        self.assertFalse(self.app.checkbox(key="chk_0").value)
        self.app.checkbox(key="chk_0").check().run()
        self.click("检索")
        self.assertEqual(self.get.call_count, 1)
        self.assertTrue(self.app.checkbox(key="chk_0").value)

        self.app.text_input(key="search_keyword").input("滑坡")
        self.get.return_value.json.return_value = {"Code": 0, "Data": {"Items": []}}
        self.click("检索")
        self.assertEqual(self.app.session_state["search_results"], [])
        self.assertFalse(self.app.checkbox)
        self.assertEqual(self.app.session_state["extracted_cases"], previous)

    def test_search_retries_after_error_then_caches_valid_empty_result(self):
        self.app.run()
        self.app.text_input(key="cfg_secret").input("test-only")
        self.app.text_input(key="search_keyword").input("重试检索")
        self.get.side_effect = None
        self.get.return_value.json.return_value = {"Code": 90001}
        self.click("检索")
        self.assertTrue(any("90001" in m.value for m in self.app.info))
        self.get.return_value.json.return_value = {"Code": 0, "Data": {"Items": []}}
        self.click("检索")
        self.assertEqual(self.get.call_count, 2)
        self.assertFalse(any("90001" in m.value for m in self.app.info))
        self.click("检索")
        self.assertEqual(self.get.call_count, 2)

    def test_failed_replacement_keeps_the_previous_batch(self):
        previous = self.extract("原有正文", {
            "事件概况": {"内容": "原有案例", "证据片段": "原有正文"},
        })
        self.app.session_state["last_report"] = "原有报告"
        self.app.session_state["search_results"] = [{"title": "新案例", "excerpt": "新正文"}]
        self.click_with_response("🃏 萃取选中案例", None)
        self.assertEqual(self.app.session_state["extracted_cases"], previous)
        self.assertIn("原有报告", self.download.call_args.kwargs["data"])
        self.assertTrue(any("已保留上次" in m.value for m in self.app.info))

    def test_timeline_uses_its_own_input_slice(self):
        self.extract("首段".ljust(4000) + "后半段", {
            "事件概况": {"内容": "后半段", "证据片段": "后半段"},
        })
        self.click_with_response("生成时间线", {
            "预警": {"动作": "匹配动作", "证据": "首段"},
            "发生": {"动作": "无效动作", "时间": "无效时间", "证据": "后半段"},
            "响应": "异常节点",
        })
        rendered = "".join(block.value for block in self.app.markdown)
        self.assertIn("匹配动作", rendered)
        self.assertNotIn("无效动作", rendered)
        self.assertNotIn("无效时间", rendered)
