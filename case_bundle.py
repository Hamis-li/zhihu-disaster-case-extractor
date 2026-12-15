"""知危鉴待审案例包。仅依赖标准库，不读取登录态或请求网络。"""

import json
import re
from collections import defaultdict
from urllib.parse import urlsplit


DIMENSIONS = [
    ("事件概况", "🏗️"),
    ("风险因素", "⚠️"),
    ("应急处置措施", "🚑"),
    ("经验教训", "📚"),
]
BODY_LIMIT = 6000
MAX_CASES = 50
MAX_BYTES = 2 * 1024 * 1024
SCHEMA = "zhiweijian.cases.v1"


def quote_key(text):
    """容忍排版空白，保留标点、数字和英文单词之间的分隔。"""
    text = " ".join(text.split())
    return re.sub(r"(?<=[\u4e00-\u9fff，。！？、；：]) (?=[\u4e00-\u9fff，。！？、；：])", "", text)


def verify_claim(item, source_key, content_field, quote_field):
    """只保留能在本次输入正文中定位引文的条目，不把核验失败说成原文未提及。"""
    unverified = ("⚠️引文未核实", "")
    if not isinstance(item, dict):
        return unverified
    content = item.get(content_field)
    if not isinstance(content, str) or not content.strip():
        return unverified
    content = content.strip()
    if re.match(r"^(?:⚠️?\s*)?原文未提及", content):
        return "⚠️原文未提及", ""

    quote = item.get(quote_field)
    if not isinstance(quote, str) or not re.search(r"[^\W_]", quote):
        return unverified
    quote = quote.strip()
    if quote_key(quote) in source_key:
        return content, quote
    # 模型常在整段摘录外加引号。只去掉成对的外层引号，不忽略正文标点。
    if quote[0] + quote[-1] in ('""', "''", "“”", "‘’", "「」", "『』"):
        quote = quote[1:-1].strip()
        if quote_key(quote) in source_key:
            return content, quote
    return unverified


def _field(value, label, limit, *, optional=False):
    if optional and value is None:
        return ""
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ValueError(f"{label}缺失或格式错误。")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label}超过 {limit} 个字符，请核对后再导出。")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value):
        raise ValueError(f"{label}含无效字符，请核对后再导出。")
    return value


def _source_url(value):
    url = _field(value, "来源链接", 2048, optional=True)
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in ("https", "http") and parts.hostname and parts.username is None
                 and parts.port != 0 and not re.search(r"[\s\x00-\x1f\x7f\\]", url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("来源链接无效，请使用不带登录凭据的 HTTP 或 HTTPS 地址。")
    # 知乎文章由路径定位，查询参数和片段可能携带分享者信息。
    return parts._replace(query="", fragment="").geturl()


def bundle_bytes(bundle):
    """校验下载文件实际的 UTF-8 字节数。"""
    try:
        data = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("案例中有无效的 Unicode 字符，请核对后再导出。") from exc
    if len(data) > MAX_BYTES:
        raise ValueError("待审案例包超过 2 MiB，请分批导出。")
    return data


def build_bundle(cases):
    """导出有正文依据的案例，按原顺序去掉完全重复的记录。"""
    rows = []
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("无法识别案例格式。")
        body = case.get("original_text")
        extract = case.get("extract")
        if not isinstance(body, str) or not isinstance(extract, dict):
            continue
        source = quote_key(body[:BODY_LIMIT])
        evidence = []
        for dimension, _ in DIMENSIONS:
            claim, quote = verify_claim(extract.get(dimension), source, "内容", "证据片段")
            if quote:
                evidence.append({
                    "dimension": dimension,
                    "claim": _field(claim, "结论", 2000),
                    "quote": _field(quote, "引文", 2000),
                })
        if not evidence:
            continue
        row = {
            "title": _field(case.get("title"), "案例标题", 300),
            "source_id": _field(case.get("id"), "来源编号", 128, optional=True),
            "source_url": _source_url(case.get("url")),
            "evidence": evidence,
        }
        if row not in rows:
            rows.append(row)
            if len(rows) > MAX_CASES:
                raise ValueError(f"待审案例包最多 {MAX_CASES} 个案例，请分批导出。")
    if not rows:
        raise ValueError("没有可与输入正文匹配的引文，无法导出待审案例包。")
    bundle = {"schema": SCHEMA, "cases": rows}
    bundle_bytes(bundle)
    return bundle


def review_hints(bundle):
    """仅按包内序号提示重复来源及引文，不给结论打分或附加审核字段。"""
    sources = defaultdict(set)
    quotes = defaultdict(set)
    for number, row in enumerate(bundle["cases"], 1):
        for key in ("source_id", "source_url"):
            if row[key]:
                sources[key, row[key]].add(number)
        for item in row["evidence"]:
            quotes[quote_key(item["quote"])].add(number)

    def groups(index):
        return {tuple(sorted(group)) for group in index.values() if len(group) > 1}

    repeated = groups(sources)
    for group in sorted(repeated):
        yield f"案例包第 {'、'.join(map(str, group))} 条指向相同来源，请核对是否重复收录。"
    for group in sorted(groups(quotes)):
        if not any(set(group).issubset(same) for same in repeated):
            yield f"案例包第 {'、'.join(map(str, group))} 条含相同引文，请核对原始出处，避免当作多份独立证据。"
