"""对已验证的 zhiweijian.cases.v1 案例做离线对读。序号从 1 开始。

保留原记录和引文，不读身份、评论、模型结论或全文，不调用外部服务。
同一事件与引文相似是两种独立线索，均不能证明来源独立或内容真实。
"""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Match:
    numbers: tuple[int, int]
    event: bool
    similar: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Review:
    groups: tuple[tuple[int, ...], ...]
    matches: tuple[Match, ...]
    issues: dict[int, tuple[str, ...]]


# 有限的领域同义词表。保留数量、否定词和不同灾种的区别。
_HAZARDS = {
    "暴雨": ("特大暴雨", "大暴雨", "强降雨", "强降水"),
    "洪水": ("洪灾", "洪涝灾害", "洪涝"),
    "山洪": (), "内涝": (), "泥石流": (), "地震": (), "台风": (),
    "滑坡": ("山体滑坡", "山体滑塌"),
    "火灾": ("失火", "起火"),
    "干旱": ("旱灾",), "暴雪": (), "龙卷风": (),
}
_ACTIONS = {
    "疏散": ("转移安置", "紧急转移", "撤离", "转移"),
    "群众": ("居民", "民众"),
    "救援": ("施救", "营救"),
    "受困": ("被困",),
}
_WORDS = {word: root for root, variants in {**_HAZARDS, **_ACTIONS}.items()
          for word in (root, *variants)}
_TERM = re.compile("|".join(sorted(_WORDS, key=len, reverse=True)))
_DAY = re.compile(r"(?<!\d)(\d{4})\s*(?:年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
                  r"|([./-])(\d{1,2})\4(\d{1,2})(?!\d))")
_QUANTITY = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*(万人|人|户|毫米|公里|级|米)")
_ZH_PATH = re.compile(r"/(?:question/\d+/)?(answer|p|question|pin)/(\d+)/?")

# 省级地名用于识别冲突。省名相同不能单独触发同一事件提示。
_PROVINCES = "河北 山西 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 河南 湖北 湖南 广东 海南 四川 贵州 云南 陕西 甘肃 青海 台湾 内蒙古 广西 西藏 宁夏 新疆".split()
_CITIES = "北京 天津 上海 重庆 香港 澳门 石家庄 太原 沈阳 长春 哈尔滨 南京 杭州 合肥 福州 南昌 济南 郑州 武汉 长沙 广州 海口 成都 贵阳 昆明 西安 兰州 西宁 台北 呼和浩特 南宁 拉萨 银川 乌鲁木齐".split()
_KNOWN = re.compile(f"({'|'.join(_PROVINCES)})省?|({'|'.join(_CITIES)})(?![县区])市?")
_LOCAL = re.compile(r"([\u4e00-\u9fff]{1,5}?)(社区|自治县|市|县|区|旗|镇|乡)")
_PREFIX = re.compile(r"位于|发生在|报道|通报|当地|来自|境内|[在据从对向及与和的至到年月日]")


def _places(text):
    places = defaultdict(set)

    def known(match):
        province, city = match.groups()
        places["省" if province else "市"].add(province or city)
        return " "

    # 将明确的省市名切开，避免把“甘肃省舟曲县”识别为一个地名。
    rest = _PREFIX.sub(" ", _KNOWN.sub(known, text))
    for name, suffix in _LOCAL.findall(rest):
        if name.endswith(("本", "全", "该", "某", "各", "多", "我", "所在", "受灾", "辖")):
            continue
        if name in {"一", "地", "城", "山", "灾", "小"}:
            continue
        level = {"自治县": "县", "区": "县", "旗": "县", "乡": "镇"}.get(suffix, suffix)
        places[level].add(name + suffix)
    return dict(places)


def _source(row, issues):
    url, ident = row["source_url"], row["source_id"]
    if not ident:
        issues.append("缺少来源编号")
    if not url:
        issues.append("缺少原文链接")
        return None
    parts = urlsplit(url)
    if parts.scheme != "https":
        issues.append("链接未使用 HTTPS")
    if parts.hostname not in {"zhihu.com", "www.zhihu.com", "m.zhihu.com", "zhuanlan.zhihu.com"}:
        issues.append("请核对站外链接的原始出处")
        return url
    match = _ZH_PATH.fullmatch(parts.path)
    if not match:
        issues.append("无法从链接识别具体内容，请核对原文")
        return url
    kind, number = match.groups()
    if ident.isdecimal() and number != ident:
        issues.append("来源编号与链接中的编号不同，请核对是否直达该内容")
    return kind, number


class _Profile:
    def __init__(self, row, issues):
        self.ident = row["source_id"]
        self.link = _source(row, issues)
        self.quotes = {re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", item["quote"])
                       for item in row["evidence"]}
        if any(sum(c.isalnum() for c in q) < 8 for q in self.quotes):
            issues.append("含不足 8 字的引文，请结合上下文核对")
        if len(self.quotes) < len(row["evidence"]):
            issues.append("多个维度复用同一引文")

        self.days = set()
        self.hazards = set()
        self.concepts = set()
        self.qualifier = False
        self.grams = set()
        self.quantities = defaultdict(set)
        texts, years = [], set()
        invalid = False
        for pos, value in enumerate([row["title"], *sorted(self.quotes)]):
            value = unicodedata.normalize("NFKC", value).casefold()
            for year, month, day, _, m, d in _DAY.findall(value):
                try:
                    self.days.add(date(int(year), int(month or m), int(day or d)))
                except ValueError:
                    invalid = True
            text = _DAY.sub(" ", value)
            years.update(int(y) for y in re.findall(r"(?<!\d)(\d{4})\s*年", text))
            texts.append(text)
            normalized = _TERM.sub(lambda m: _WORDS[m[0]], text)
            self.hazards.update(word for word in _HAZARDS if word in normalized)
            if pos == 0:
                continue  # 标题只能提示事件，不能作为相似引文计入。
            self.concepts.update(word for word in _ACTIONS if word in normalized)
            self.qualifier |= bool(re.search(r"未|不|无|没|否认|预计|计划|将要|拟|演练|模拟|假设", text))
            for quantity, unit in _QUANTITY.findall(text):
                self.quantities[unit].add(quantity)
            tokens = re.findall(r"\d+(?:\.\d+)?|[a-z]+|[^\W_]", normalized)
            self.grams.update(zip(tokens, tokens[1:]))

        self.places = _places(" ".join(texts))
        years.update(d.year for d in self.days)
        multiple_places = any(len(names) > 1 for names in self.places.values())
        if invalid:
            issues.append("含无效日期，请核对原文")
        if len(self.days) > 1 or len(years) > 1:
            issues.append("提及多个日期，请区分事件和报道时间")
        if multiple_places:
            issues.append("提及多个地点，请区分事发地与其他地点")
        self.ambiguous = invalid or len(self.days) != 1 or len(years) > 1 or multiple_places


def _compare(numbers, a, b):
    reasons = []
    if a.ident and a.ident == b.ident:
        reasons.append("来源编号相同")
    if a.link and a.link == b.link:
        reasons.append("链接指向同一内容")
    if a.quotes & b.quotes:
        reasons.append("有相同引文，需追溯原始出处")

    # Dice 系数衡量两篇材料中归一化词对的重合度。短引文只提示原样重复。
    similar = False
    if min(len(a.grams), len(b.grams)) >= 10:
        overlap = 2 * len(a.grams & b.grams) / (len(a.grams) + len(b.grams))
        if overlap >= 0.75:
            reasons.append(f"同义表达归一后，引文相邻词对重合度 {overlap:.0%}")
            similar = True

    hazards = a.hazards & b.hazards
    days = a.days & b.days
    levels = a.places.keys() & b.places.keys()
    conflict = any(a.places[level].isdisjoint(b.places[level]) for level in levels)
    common = sorted(name for level in levels - {"省"} for name in a.places[level] & b.places[level])
    event = bool(days and hazards and common and not (a.ambiguous or b.ambiguous or conflict))
    if event:
        reasons.append(f"共同线索有 {min(days).isoformat()}、{'、'.join(common)}、{'、'.join(sorted(hazards))}")
        # 语序改变会显著降低词对重合度。仅在同一事件候选内，且有相同量值、
        # 处置和对象时提示另一种写法。包含否定或计划语气时不作这种推断。
        if (not similar and not (a.qualifier or b.qualifier) and a.quantities
                and a.quantities == b.quantities and a.concepts == b.concepts
                and a.concepts & {"疏散", "救援"} and a.concepts & {"群众", "受困"}):
            similar = True
            reasons.append(f"引文语序可能不同，但量值相同，均提及{'、'.join(sorted(a.concepts))}")
    if not reasons:
        return None
    if a.days and b.days and not days:
        reasons.append("日期不同，未归入同一事件")
    if conflict:
        reasons.append("地点不同，未归入同一事件")
    if a.hazards and b.hazards and not hazards:
        reasons.append("灾种不同，未归入同一事件")
    for unit in sorted(a.quantities.keys() & b.quantities.keys()):
        if a.quantities[unit] != b.quantities[unit]:
            reasons.append(f"“{unit}”对应的数值不同，请核对时间和统计口径")
    return Match(numbers, event, similar, tuple(reasons))


def review_cases(rows):
    """只读分析有序案例。候选组内要求两两匹配，避免通过第三篇串联不同事件。"""
    issues = defaultdict(list)
    profiles = {i: _Profile(row, issues[i]) for i, row in enumerate(rows, 1)}
    matches = []
    edges = set()
    for i, j in combinations(profiles, 2):
        match = _compare((i, j), profiles[i], profiles[j])
        if match:
            matches.append(match)
            if match.event:
                edges.add((i, j))

    groups = []
    for number in profiles:
        for group in groups:
            if all((i, number) in edges for i in group):
                group.append(number)
                break
        else:
            groups.append([number])
    return Review(
        tuple(tuple(g) for g in groups if len(g) > 1), tuple(matches),
        {i: tuple(dict.fromkeys(notes)) for i, notes in issues.items() if notes},
    )
