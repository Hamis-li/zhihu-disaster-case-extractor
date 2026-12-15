"""公开资料的桌面对照页。界面只在用户主动选择此模式时显示。"""

from html import escape
from urllib.parse import urlsplit

import streamlit as st

from case_bundle import DIMENSIONS, MAX_CASES, bundle_bytes, review_hints
from public_reports import huining_examples, index_csv, make_report, report_bundle, zhengzhou_examples


LIBRARY = "https://zhiweijian-4htwmwawbylnwo4jdnfuvn.streamlit.app/"
EXAMPLES = {
    "huining": ("甘肃会宁地震", huining_examples),
    "zhengzhou": ("郑州暴雨", zhengzhou_examples),
}
STYLE = """
<style>
[data-testid="stAppViewContainer"],[data-testid="stHeader"] {background:#f5f5ef!important}
.block-container {max-width:1250px;padding:4.4rem 3.5rem 3rem}
.st-key-press, .st-key-reports_intro {
  --ink:#15363c;--teal:#00655e;--accent:#b04421;--line:#c4cfca;color:var(--ink);
}
.press-title {font:700 30px/1.45 "Source Han Serif SC","Songti SC","SimSun",serif;letter-spacing:.025em}
.press-label {color:var(--teal);font:700 13px/1.5 "Microsoft YaHei",sans-serif;letter-spacing:.06em}
.press-strip {display:flex;align-items:baseline;gap:22px;border-top:3px solid var(--ink);
  border-bottom:1px solid var(--line);padding:15px 0;font-size:14px;color:#465e60}
.press-strip b {color:var(--accent);font:600 21px/1 Georgia,serif;margin-right:5px}
.press-strip span:last-child {margin-left:auto}
.press-item {overflow-wrap:anywhere}
.press-item h3 {font:700 21px/1.55 "Source Han Serif SC","Songti SC","SimSun",serif;
  min-height:3.1em;margin:8px 0;padding:0;color:var(--ink)}
.press-item .number {color:var(--accent);font:600 19px Georgia,serif;margin-right:12px}
.press-item .meta {color:#476365;font-size:13px;line-height:1.8}
.press-item .excerpt {border-left:3px solid #b04421;background:#f7f3e9;white-space:pre-wrap;
  margin:14px 0;padding:12px 15px;line-height:1.7;max-height:205px;overflow:auto}
.press-item .credit {font-size:14px;color:#255a58;line-height:1.7;min-height:24px}
.st-key-press [data-testid="stCaptionContainer"] {opacity:1;color:#415d60}
.st-key-press :is([data-testid="stTextInputRootElement"],[data-testid="stTextAreaRootElement"],
  [data-testid="stSelectbox"] [role="combobox"],[data-baseweb="input"],[data-baseweb="textarea"]) {
  border:1px solid #9cafa9;background:#fafcfb;border-radius:5px
}
.st-key-press :is([data-testid="stTextInputRootElement"],[data-testid="stTextAreaRootElement"],
  [data-baseweb="input"],[data-baseweb="textarea"]):focus-within {
  outline:2px solid var(--teal);outline-offset:2px
}
.st-key-press [class*="st-key-source_"] {background:#fff;border-radius:6px;border-color:var(--line)}
.st-key-press button[kind="primary"],.st-key-press button[kind="primaryFormSubmit"],
.st-key-press [data-testid="stDownloadButton"] button,.st-key-press [data-testid="stLinkButton"] a {
  background:var(--teal);border-color:var(--teal);color:#fff;border-radius:5px
}
.st-key-press button:hover,.st-key-press [data-testid="stLinkButton"] a:hover {box-shadow:0 2px 6px #1c454824}
.st-key-press [data-testid="stForm"] {background:#fff;padding:20px}
</style>
"""


def _begin_editor(index):
    # 每次打开编辑器都分配新的表单标识。校验失败的重绘沿用原标识，保留已填内容。
    st.session_state.report_form_id = st.session_state.get("report_form_id", 0) + 1
    st.session_state.report_editor = index


def open_reports(event=None):
    if not st.session_state.get("reports"):
        st.session_state.reports = EXAMPLES[event][1]() if event in EXAMPLES else []
        st.session_state.report_example = event
        st.session_state.report_page = 0
    st.session_state.reports_open = True
    if st.session_state.reports:
        st.session_state.report_editor = None
    else:
        _begin_editor(-1)


def report_intro():
    with st.container(border=True, key="reports_intro"):
        st.subheader("公开报道与现场图片", anchor=False)
        st.write("对读会宁地震现场图文与救援进展，回看郑州暴雨调查结论，或自行整理报道交给知危鉴审核。")
        if st.session_state.get("reports"):
            st.button("继续整理本次材料", key="resume_reports", on_click=open_reports)
        else:
            recent, history, add = st.columns(3)
            recent.button("查看会宁地震报道", key="quake_reports", on_click=open_reports, args=("huining",), width="stretch")
            history.button("体验郑州暴雨示例", key="demo_reports", on_click=open_reports, args=("zhengzhou",), width="stretch")
            add.button("粘贴公开报道", key="start_reports", on_click=open_reports, width="stretch")
        st.caption("无需登录或密钥。仅处理你提供的公开文字和链接，图片在原发布页查看。")


def _editor(index):
    reports = st.session_state.reports
    prev = reports[index] if index >= 0 else None
    row = prev.case if prev else {}
    evidence = row["evidence"][0] if prev else {}
    dimensions = [name for name, _ in DIMENSIONS]
    saved_claim = evidence.get("claim") if evidence.get("claim") != evidence.get("quote") else ""
    st.caption("星号为必填。每次提交一篇，可连续添加。只粘贴可公开分享的短摘录，请勿填写身份信息或授权链接。")
    form = f"report_entry_{st.session_state.report_form_id}"
    with st.form(form):
        left, right = st.columns([1.4, 1], gap="large")
        with left:
            title = st.text_input("报道标题 *", row.get("title", ""), max_chars=300, key=f"{form}_title")
            source = st.text_input("原文链接", row.get("source_url", ""), key=f"{form}_source",
                                   placeholder="https://…  或留空仅记文字")
            quote = st.text_area("原文摘录 *", evidence.get("quote", ""), height=110, max_chars=2000,
                                 placeholder="粘贴原文的一段连续文字。", key=f"{form}_quote")
            dim = st.selectbox("材料维度", dimensions, key=f"{form}_dimension",
                               index=dimensions.index(evidence.get("dimension", dimensions[0])))
            claim = st.text_input("你的概括", saved_claim, max_chars=2000, key=f"{form}_claim",
                                  placeholder="留空时沿用摘录")
        with right:
            publisher = st.text_input("发布机构", prev.publisher if prev else "", max_chars=160, key=f"{form}_publisher")
            published = st.text_input("发布时间", prev.published if prev else "", key=f"{form}_published",
                                      placeholder="2021-07-21 01:45 或仅填日期")
            event = st.text_input("事发日期", prev.event_date if prev else "", key=f"{form}_event",
                                  placeholder="2021-07-20，未知可留空")
            photo = st.text_input("图文出处页", prev.photo_url if prev else "", key=f"{form}_photo",
                                  placeholder="含照片、署名或图注的公开页面")
            credit = st.text_input("图片署名与说明", prev.photo_credit if prev else "", max_chars=400,
                                   placeholder="拍摄时间、地点、图注及原署名", key=f"{form}_credit")
            st.caption("链接会移除常见跟踪参数。请核实发布机构、日期、图像出处和使用许可。")
        save, cancel = st.columns([1, 3])
        submitted = save.form_submit_button("保存修改" if prev else "加入材料", type="primary", width="stretch")
        if reports and cancel.form_submit_button("取消"):
            st.session_state.report_editor = None
            st.rerun()
    if submitted:
        try:
            report = make_report(title=title, publisher=publisher, published=published, event_date=event,
                                 source_url=source, quote=quote, dimension=dim, claim=claim,
                                 photo_url=photo, photo_credit=credit)
            updated = reports.copy()
            if prev:
                updated[index] = report
            else:
                updated.append(report)
            report_bundle(updated)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state.reports = updated
        st.session_state.report_example = None
        st.session_state.report_editor = None
        st.session_state.report_page = (index if prev else len(updated) - 1) // 2
        st.rerun()


def _card(report, i):
    row = report.case
    item = row["evidence"][0]
    with st.container(border=True, key=f"source_{i}"):
        extra = (f'<div class="credit">概括　{escape(item["claim"])}</div>'
                 if item["claim"] != item["quote"] else "")
        if report.photo_url:
            extra += f'<div class="credit">图注　{escape(report.photo_credit)}</div>'
        elif not extra:
            extra = '<div class="credit">文字材料　·　未登记图片出处</div>'
        st.html(f"""<article class="press-item">
            <div class="press-label"><span class="number">{i+1:02d}</span>{item["dimension"]}　·　{escape(report.publisher or "机构未注明")}</div>
            <h3>{escape(row["title"])}</h3>
            <div class="meta">发布　{escape(report.published or "未注明")}　 /　事发　{escape(report.event_date or "未注明")}</div>
            <div class="excerpt">{escape(item["quote"])}</div>{extra}</article>""")
        source = row["source_url"]
        if source or report.photo_url:
            with st.container(horizontal=True):
                if source:
                    label = "查看原文与现场图" if source == report.photo_url else "查看原文"
                    st.link_button(label, source, help=urlsplit(source).netloc)
                if report.photo_url and report.photo_url != source:
                    st.link_button("查看图片出处", report.photo_url, help=urlsplit(report.photo_url).netloc)
        else:
            st.caption("仅有摘录，待补原文链接。")
        with st.container(horizontal=True, vertical_alignment="center"):
            if st.button("编辑", key=f"edit_source_{i}"):
                _begin_editor(i)
                st.rerun()
            with st.popover("移除", key=f"drop_source_{i}"):
                if st.button(f"确认移除第 {i+1} 条", key=f"confirm_drop_{i}"):
                    st.session_state.reports.pop(i)
                    st.session_state.report_example = None
                    if not st.session_state.reports:
                        _begin_editor(-1)
                    st.rerun()
            if source:
                st.text(urlsplit(source).netloc)


def _reader(reports, receipt_export):
    bundle = report_bundle(reports)
    total = len(reports)
    page = max(0, min(st.session_state.get("report_page", 0), (total - 1) // 2))
    st.html(f"""<div class="press-strip">
        <span><b>{total}</b> 条摘录</span><span><b>{sum(bool(r.photo_url) for r in reports)}</b> 条含图文出处</span>
        <span>按录入顺序对照　·　请以原发布页为准</span></div>""")
    if total > 2:
        prev, counter, nxt = st.columns([1, 4, 1], vertical_alignment="center")
        if prev.button("上一组", disabled=not page):
            st.session_state.report_page = page - 1
            st.rerun()
        counter.caption(f"第 {2*page+1} 至 {min(total, 2*page+2)} 条，共 {total} 条")
        if nxt.button("下一组", disabled=(2*page+2 >= total)):
            st.session_state.report_page = page + 1
            st.rerun()
    for col, i in zip(st.columns(min(total, 2), gap="medium"), range(2*page, min(2*page+2, total))):
        with col:
            _card(reports[i], i)
    hints = list(review_hints(bundle))
    if hints:
        with st.expander(f"有 {len(hints)} 处来源或引文重合"):
            for hint in hints:
                st.caption(hint)
    selected = receipt_export(bundle, list(range(1, total+1)))
    count = len(selected["cases"])
    if not count:
        st.info("全部材料均已关联。取消上方回执筛选可重新下载。")
        return
    data, index, library = st.columns([1, 1, 1], gap="medium")
    data.download_button(f"待审材料 JSON · {count} 条", bundle_bytes(selected), "public-cases.json",
                         "application/json", width="stretch", on_click="ignore")
    index.download_button(f"出处索引 CSV · {count} 条", index_csv(reports, selected), "public-sources.csv",
                          "text/csv", width="stretch", on_click="ignore")
    library.link_button("打开知危鉴", LIBRARY + "?workspace=review", width="stretch")
    st.caption("在知危鉴「材料工作台 → 导入与审核」中上传 JSON。CSV 单独保存发布时间、图片出处和回执编号，两端不会自动同步。")


def render_reports(receipt_export):
    if "reports" not in st.session_state:
        event = st.query_params.get("event")
        open_reports(event if event in EXAMPLES else "huining")
    reports = st.session_state.reports
    example = st.session_state.report_example
    st.html(STYLE)
    with st.container(key="press"):
        title, controls = st.columns([1, 1.35], vertical_alignment="center")
        headline = EXAMPLES[example][0] if example else "报道与现场图文"
        title.html(f"""<div class="press-label">知危鉴　/　公开资料</div>
                       <div class="press-title" role="heading" aria-level="1">{headline}</div>""")
        with controls.container(horizontal=True, horizontal_alignment="right"):
            if st.session_state.report_editor is None:
                # 仅允许替换未改动的示例。用户新增、修订、删除后隐藏切换入口。
                if example:
                    other = "zhengzhou" if example == "huining" else "huining"
                    if st.button("切换到" + EXAMPLES[other][0], key="switch_example"):
                        st.session_state.reports = []
                        open_reports(other)
                        if st.query_params.get("mode") == "reports":
                            st.query_params["event"] = other
                        st.rerun()
                if st.button("添加报道", key="add_report", type="primary", disabled=len(reports) >= MAX_CASES):
                    _begin_editor(-1)
                    st.rerun()
            if not reports:
                st.button("载入会宁示例", on_click=open_reports, args=("huining",))
                st.button("载入郑州示例", on_click=open_reports, args=("zhengzhou",))
            elif st.session_state.report_editor is None:
                with st.popover("清空"):
                    st.caption("清空后无法恢复。请先下载需要保留的材料。")
                    if st.button("清空本次材料", key="clear_reports"):
                        st.session_state.reports = []
                        open_reports()
                        st.rerun()
            if st.button("返回首页", key="back_from_reports"):
                st.query_params.pop("mode", None)
                st.query_params.pop("event", None)
                if example:
                    st.session_state.reports = []
                st.session_state.reports_open = False
                st.rerun()
        if st.session_state.report_editor is not None:
            _editor(st.session_state.report_editor)
        else:
            _reader(reports, receipt_export)
        st.caption("材料仅在当前会话中整理，刷新前请下载。此页不抓取网页、不下载照片，也不向知乎或模型提交材料。")
