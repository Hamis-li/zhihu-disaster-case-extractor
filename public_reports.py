"""手动登记公开报道。只处理输入文本，正文、图片和链接均不发起网络请求。"""

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote, unquote_plus, urlsplit

from case_bundle import MAX_CASES, SCHEMA, _field, _source_url, build_bundle, bundle_bytes
from case_receipt import material_id


@dataclass(frozen=True)
class Report:
    case: dict
    publisher: str
    published: str
    event_date: str
    photo_url: str
    photo_credit: str


# 保留文章、检索结果和 PDF 的公开定位参数。未知参数交给人确认，避免静默改变目标。
_LOCATOR = re.compile(r"(?:article|news|content|story|doc|item|channel|cat|post|page)?_?id|"
                      r"page|p|aid|article|date|lang|q|query|keyword|section|no|codeid|type|v", re.I)
_TRACKING = re.compile(r"utm_.+|from|spm|ref|source|gclid|fbclid|share.*|tracking.*|"
                       r"wechat_redirect|wxfrom|scene|isappinstalled|mpshare|zhida_source", re.I)
_PRIVATE = re.compile(r"(?i)(?:token|password|passwd|secret|signature|sessionid|api[_-]?key|"
                      r"access[_-]?key|authorization|auth|cookie|ticket|openid|userid|uid|"
                      r"share[_-]?id|utm_[a-z]+|spm|fbclid|gclid)\s*[=:]|"
                      r"https?://[^/\s?#]+@|bearer\s+[A-Za-z0-9._-]{10,}")


def public_link(value):
    """仅生成手动跳转的链接。做格式和显式本地地址检查，不用 DNS 或远程探测。"""
    value = _field(value, "链接", 2048, optional=True)
    if not value:
        return ""
    _source_url(value)  # 同步沿用 v1 的协议、凭据、端口和控制字符限制。
    parts = urlsplit(value)
    try:
        host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("请检查公开网页的域名。") from exc
    if (not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]+)", host)
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa"))
            or parts.netloc.endswith(":") or re.search(r"%([^\da-f]|$|[\da-f](?:[^\da-f]|$))", value, re.I)):
        raise ValueError("请使用公开网页的完整域名，检查端口和链接编码。")

    keep = []
    for pair in parts.query.split("&"):
        name = unquote_plus(pair.partition("=")[0])
        if not pair or _TRACKING.fullmatch(name):
            continue
        if not _LOCATOR.fullmatch(name):
            raise ValueError("链接带有未识别的参数，请使用原文页的公开链接，去掉登录或分享参数。")
        keep.append(pair)
    fragment = parts.fragment
    if fragment and not re.fullmatch(r"[\w.:-]+|page=\d+(?:&zoom=[\d.,]+)?", unquote(fragment)):
        raise ValueError("链接中的页内定位不明确，请只保留章节锚点或 #page=页码。")
    url = parts._replace(query="&".join(keep)).geturl()
    decoded = unquote(unquote(url))
    if _PRIVATE.search(decoded) or re.search(r"[\x00-\x1f\x7f\\]", decoded):
        raise ValueError("链接可能含身份凭据或无效字符，请改用公开原文链接。")
    return url


def _date(value, *, time=False):
    value = value.strip()
    if not value:
        return ""
    pattern = r"\d{4}-\d{2}-\d{2}"
    if time:
        pattern += r"(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?"
    try:
        if not re.fullmatch(pattern, value):
            raise ValueError
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("请使用有效日期，如 2021-07-21。发布时间可附时分或秒，如 2021-07-21 01:45。") from exc
    return value


def make_report(*, title, quote, publisher="", published="", event_date="", source_url="",
                photo_url="", photo_credit="", dimension="事件概况", claim=""):
    """每篇保留一条原文摘录。未填写概括时直接沿用摘录，不自动生成新结论。"""
    title = _field(title, "标题", 300)
    publisher = _field(publisher, "发布机构", 160, optional=True)
    published = _date(published, time=True)
    event_date = _date(event_date)
    source_url = public_link(source_url)
    photo_url = public_link(photo_url)
    photo_credit = _field(photo_credit, "图片署名与说明", 400, optional=True)
    if bool(photo_url) != bool(photo_credit):
        raise ValueError("登记图片时请同时填写图文出处页和图片署名或说明。")
    quote = _field(quote, "原文摘录", 2000)
    claim = _field(claim, "概括", 2000, optional=True) or quote
    if any(_PRIVATE.search(unquote(v)) for v in (title, publisher, photo_credit, quote, claim)):
        raise ValueError("材料中可能含分享参数或凭据，请改选不含私人信息的原文片段。")

    # 照片说明独立存档。更正照片说明不应导致同一条 v1 材料失去原有回执关联。
    identity = json.dumps([publisher, published, source_url or title], ensure_ascii=False)
    row = build_bundle([{
        "id": "public-" + hashlib.sha256(identity.encode()).hexdigest()[:24],
        "title": title, "original_text": quote, "url": source_url,
        "extract": {dimension: {"内容": claim, "证据片段": quote}},
    }])["cases"][0]
    # 知乎 URL 的默认处理会丢弃整段查询。公开报道需保留已检查的文章编号和页码。
    row["source_url"] = source_url
    return Report(row, publisher, published, event_date, photo_url, photo_credit)


def report_bundle(reports):
    rows = [r.case for r in reports]
    if not 1 <= len(rows) <= MAX_CASES:
        raise ValueError(f"每次请整理 1 至 {MAX_CASES} 条摘录。")
    if len(set(map(material_id, rows))) != len(rows):
        raise ValueError("已收录相同材料。若要补充图片或修正出处，请编辑原条目。")
    bundle = {"schema": SCHEMA, "cases": rows}
    bundle_bytes(bundle)
    return bundle


def _cell(value):
    # 避免 Excel 等表格软件将用户提供的文字解释成公式。
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) else value


def index_csv(reports, selected):
    """与筛选后的 JSON 一一对应，编号与知危鉴导出的审核回执一致。"""
    index = {material_id(r.case): r for r in reports}
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["material_id", "标题", "发布机构", "发布时间", "事发日期", "原文链接",
                     "维度", "概括", "原文摘录", "图文出处页", "图片署名与说明"])
    for row in selected["cases"]:
        mid = material_id(row)
        report = index[mid]
        evidence = row["evidence"][0]
        writer.writerow(map(_cell, [
            mid, row["title"], report.publisher, report.published, report.event_date, row["source_url"],
            evidence["dimension"], evidence["claim"], evidence["quote"], report.photo_url, report.photo_credit,
        ]))
    return output.getvalue().encode("utf-8-sig")


def huining_examples():
    photo = "https://www.news.cn/politics/20261215/2212cf89a2fe44ca956d9df29a98130b/c.html"
    return [
        make_report(title="风雪中的震后第一夜", publisher="新华网",
                    published="2026-12-15 11:08:54", event_date="2026-12-14",
                    source_url=photo, photo_url=photo,
                    photo_credit="新华网图集 · 12 月 14 日会宁县老君坡镇柳家岔村安置点，摄影署名见原页",
                    quote="柳家岔村临时安置点，通信人员检查通信设备。"),
        make_report(title="安全生产应急救援队伍持续开展甘肃会宁5.8级地震抗震救灾工作",
                    publisher="应急管理部", published="2026-12-15 21:15", event_date="2026-12-14",
                    source_url="https://www.mem.gov.cn/xw/yjglbgzdt/202612/t20261215_742858.shtml",
                    dimension="应急处置措施", claim="截至 12 月 15 日 8 时，文中 4 支安全生产应急救援队伍已搭建 26 顶帐篷。",
                    quote="累计搭建帐篷26顶"),
    ]


def zhengzhou_examples():
    photo = "https://www.news.cn/photo/2021-07/21/c_1127676227.htm"
    return [
        make_report(title="暴雨致使郑州东站大量旅客滞留", publisher="新华网",
                    published="2021-07-21 01:45:49", event_date="2021-07-20",
                    source_url=photo, photo_url=photo,
                    photo_credit="2021 年 7 月 20 日 · 郑州东站候车厅 · 新华社记者许雅楠摄",
                    quote="暴雨致使郑州东站多趟列车停运"),
        make_report(title="河南郑州“7·20”特大暴雨灾害调查报告公布", publisher="应急管理部（新华社稿）",
                    published="2022-01-21 17:25", event_date="2021-07-20",
                    source_url="https://www.mem.gov.cn/xw/bndt/202201/t20220121_407106.shtml",
                    dimension="经验教训", quote="预警与响应联动机制不健全"),
    ]
