import os
import re
import time
import json
import hashlib
from pathlib import Path
import streamlit as st
import requests
import pandas as pd
import concurrent.futures

from case_bundle import (BODY_LIMIT, DIMENSIONS, _source_url, build_bundle, bundle_bytes,
                         quote_key, verify_claim)
from case_receipt import MAX_RECEIPT_BYTES, check_receipt
from event_review import review_cases
from public_reports_ui import open_reports, render_reports, report_intro

# ============================================================
# 知危鉴 · 灾害应急案例AI萃取助手 - 完整四层流程
# 赛事：知乎黑客松 2026 校园新锐季 · 知识炼金场赛道
# 架构：智能检索 → 案例萃取 → 案例分析 → AI综合复盘
# 接口：按官方 zhihu-cli skill 0.7.2（HTTP API）实现
#       域名 developer.zhihu.com · Bearer Access Secret + X-Request-Timestamp
# 防幻觉：所有结论必附原文证据片段，未提及标记⚠️
# 部署：Streamlit Cloud 兼容，Access Secret 从侧边栏输入不硬编码
# ============================================================


# ===== 知乎开放接口常量（按官方开发者文档 2026-07-16 核验） =====
BELL_IMAGE = str(Path(__file__).resolve().parent / "assets" / "bell.png")
ZHIHU_API_BASE = "https://developer.zhihu.com"
ZHIHU_SEARCH_PATH = "/api/v1/content/zhihu_search"
ZHIHU_AGENT_PATH = "/v1/chat/completions"
ZHIHU_QUOTA_PATH = "/api/v1/quota"

# 直答模型档位（官方支持）
MODEL_FAST = "zhida-fast-1p5"          # 快速回答
MODEL_THINKING = "zhida-thinking-1p5"  # 深度思考
MODEL_AGENT = "zhida-agent"            # 智能检索生成

# ===== 知乎 OAuth 登录（黑客松官方协议 2026-09-13 核验） =====
ZHIHU_OAUTH_AUTHORIZE = "https://openapi.zhihu.com/authorize"      # 授权页
ZHIHU_OAUTH_TOKEN = "https://openapi.zhihu.com/access_token"       # 换 token
ZHIHU_OAUTH_USER = "https://openapi.zhihu.com/user"                # 用户基础信息
# 默认回调地址 = 提报表单登记的 Demo 链接（提报时回调留空=作品链接）
DEFAULT_REDIRECT_URI = "https://zhihu-disaster-case-extractor-kqojwnlr7fdrzhesgew7ma.streamlit.app"

# 业务错误码
ERROR_MAP = {
    10001: "参数错误",
    20001: "鉴权失败（请检查 Access Secret）",
    30001: "频率限制或当日额度耗尽",
    90001: "服务内部错误",
}

TIMELINE_NODES = ["预警", "发生", "响应", "处置", "复盘"]

# 防幻觉萃取提示词（严格基于原文）
EXTRACT_PROMPT_TEMPLATE = """你是应急案例信息抽取专家，**只允许使用提供的原文内容，严禁编造任何不存在的事件、时间、数据**。
任务：从给定知乎原文，提取下面4个维度内容，每一条结论后面附带【原文证据片段】。
维度列表：
1.事件概况
2.风险因素
3.应急处置措施
4.经验教训

规则：
1. 如果原文没有对应信息，字段内容写：⚠️原文未提及，不需要编造内容。
2. 每个维度的证据片段必须逐字摘录正文中一段连续的原文，保留标点，不要拼接或改写。
3. 不要扩写、不要推断原文不存在的信息，不要臆测。
4. 标题、作者、评论可作为辅助理解上下文，但证据片段只能引用正文原文。
输出格式（严格JSON）：
{
  "事件概况": {"内容": "xxx", "证据片段": "原文摘抄xxx"},
  "风险因素": {"内容": "xxx", "证据片段": "原文摘抄xxx"},
  "应急处置措施": {"内容": "xxx", "证据片段": "原文摘抄xxx"},
  "经验教训": {"内容": "xxx", "证据片段": "原文摘抄xxx"}
}
信息完整度统计：统计✅有依据 / ⚠️原文未提及 的维度数量，计算完整度百分比。

原文：
__ORIGINAL_TEXT__
"""


# ============================================================
# 通用工具：鉴权头构造、文本清理
# ============================================================

def build_headers(access_secret):
    """
    构造官方要求的请求头：
    - Authorization: Bearer <Access Secret>
    - X-Request-Timestamp: 秒级 Unix 时间戳（必填，服务端校验）
    - Content-Type: application/json
    """
    return {
        "Authorization": f"Bearer {access_secret}",
        "X-Request-Timestamp": str(int(time.time())),
        "Content-Type": "application/json",
    }


def clean_text(text):
    """清理搜索摘要中的 <em> 高亮标签（官方 ContentText 可能携带）。"""
    if not text:
        return ""
    return re.sub(r"</?em>", "", text)


def record_error(message):
    st.session_state["last_error"] = message


def env_secret():
    """
    从部署环境读取预置的 Access Secret（公网 Demo 供评委直接使用）。
    优先级：Streamlit secrets -> 环境变量；未配置返回空串。
    本地开发未配置时，走侧边栏输入。
    """
    try:
        s = st.secrets.get("ZHIHU_ACCESS_SECRET", "")
    except Exception:
        s = ""
    return s or os.environ.get("ZHIHU_ACCESS_SECRET", "")


# ============================================================
# 知乎 OAuth 登录（人气奖：接入知乎登录的用户数）
# 官方协议：authorize 授权 -> authorization_code 回调 -> access_token -> /user
# App ID / App Key 由黑客松赛事页面分配，配置在 Streamlit Secrets：
#   ZHIHU_OAUTH_APP_ID / ZHIHU_OAUTH_APP_KEY / ZHIHU_OAUTH_REDIRECT_URI（可选）
# ============================================================

def oauth_config():
    """
    读取 OAuth 配置。优先级：Streamlit secrets -> 环境变量。
    App ID 可公开；App Key 必须留在服务端（secrets），不进源码。
    返回 (app_id, app_key, redirect_uri)；未配置返回空串。
    """
    try:
        app_id = st.secrets.get("ZHIHU_OAUTH_APP_ID", "")
    except Exception:
        app_id = ""
    try:
        app_key = st.secrets.get("ZHIHU_OAUTH_APP_KEY", "")
    except Exception:
        app_key = ""
    try:
        redirect_uri = st.secrets.get("ZHIHU_OAUTH_REDIRECT_URI", "")
    except Exception:
        redirect_uri = ""
    app_id = app_id or os.environ.get("ZHIHU_OAUTH_APP_ID", "")
    app_key = app_key or os.environ.get("ZHIHU_OAUTH_APP_KEY", "")
    redirect_uri = redirect_uri or os.environ.get("ZHIHU_OAUTH_REDIRECT_URI", "") or DEFAULT_REDIRECT_URI
    return app_id, app_key, redirect_uri


def build_oauth_auth_url(app_id, redirect_uri, state):
    """
    构造知乎授权页 URL（OAuth2 authorization code flow）。
    参数：redirect_uri / app_id / response_type=code / state
    """
    import urllib.parse
    params = {
        "redirect_uri": redirect_uri,
        "app_id": app_id,
        "response_type": "code",
        "state": state,
    }
    return ZHIHU_OAUTH_AUTHORIZE + "?" + urllib.parse.urlencode(params)


def render_oauth_login(app_id, redirect_uri, key):
    """侧栏与正文共用同一个两步授权流程。仅在用户点击时创建 state。"""
    if st.button("🔑 登录知乎账号", key=key, type="primary", width="stretch"):
        import secrets
        state = secrets.token_urlsafe(16)
        st.session_state.oauth_state = state
        auth_url = build_oauth_auth_url(app_id, redirect_uri, state)
        st.link_button("前往知乎授权", auth_url, width="stretch", key=f"{key}_next")


def exchange_oauth_token(app_id, app_key, redirect_uri, code):
    """
    用 authorization_code 换取 OAuth access_token。
    官方端点: POST https://openapi.zhihu.com/access_token (x-www-form-urlencoded)
    返回 (access_token, error_msg)：成功时 error_msg 为空串；失败时 token 为空串并带服务端原文错误。
    """
    try:
        resp = requests.post(
            ZHIHU_OAUTH_TOKEN,
            data={
                "app_id": app_id,
                "app_key": app_key,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": code,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        data = resp.json()
        token = data.get("access_token") or (data.get("data") or {}).get("access_token") if isinstance(data.get("data"), dict) else data.get("access_token")
        if token:
            return token, ""
        # 不回显响应正文、请求参数或异常中的授权地址。
        err = "服务端未发放登录令牌，请重新授权。"
        record_error(f"OAuth 换取 token 失败: {err}")
        return "", err
    except Exception:
        err = "暂时无法完成授权请求，请稍后重试。"
        record_error(err)
        return "", err


def _parse_oauth_user(data):
    """从 /user 响应中提取用户对象（兼容 data/Data/顶层三种包裹，成功判据看 fullname/uid/name）。"""
    if not isinstance(data, dict):
        return None
    source = data.get("data") or data.get("Data") or data.get("user") or data
    if isinstance(source, dict) and (source.get("fullname") or source.get("Fullname") or source.get("uid") or source.get("name")):
        return source
    return None


def fetch_oauth_user(access_token, access_secret):
    """
    获取授权用户基础信息 GET https://openapi.zhihu.com/user。
    官方两份材料鉴权写法不一致，这里两种都试，任一成功即可：
      方式A（官方可运行模板 oauth.mjs，三头）：
        Authorization: Bearer <Access Secret> + X-OAuth-Token: <OAuth token> + X-Request-Timestamp
      方式B（oauth.md 协议文档，单头）：
        Authorization: Bearer <OAuth access_token>
    成功返回用户 dict；失败返回 None。
    """
    if not access_token:
        return None
    ts = str(int(time.time()))
    attempts = []
    if access_secret:
        attempts.append({
            "Authorization": f"Bearer {access_secret}",
            "X-OAuth-Token": access_token,
            "X-Request-Timestamp": ts,
            "Content-Type": "application/json",
        })
    attempts.append({
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    })
    last_err = ""
    for headers in attempts:
        try:
            resp = requests.get(ZHIHU_OAUTH_USER, headers=headers, timeout=15)
            user = _parse_oauth_user(resp.json())
            if user:
                return user
            last_err = f"HTTP {resp.status_code}"
        except Exception:
            last_err = "用户信息请求异常"
    record_error(f"OAuth 获取用户信息失败: {last_err}")
    return None


def handle_oauth_callback():
    """
    处理 OAuth 回调：页面 URL 携带 authorization_code（兼容 code）时，
    换取 token -> 拉取用户信息 -> 存入 session_state -> 清理 URL 参数。
    在侧边栏/主界面渲染前调用。
    """
    try:
        qp = st.query_params
    except Exception:
        return

    code = qp.get("authorization_code") or qp.get("code")
    if not code:
        return
    if isinstance(code, list):
        code = code[0] if code else ""
    if not code:
        return

    # 已登录则忽略重复回调
    if st.session_state.get("oauth_user"):
        _clear_oauth_params(qp)
        return

    app_id, app_key, redirect_uri = oauth_config()
    if not (app_id and app_key):
        st.session_state["oauth_error"] = "OAuth 未配置（缺少 App ID / App Key）"
        _clear_oauth_params(qp)
        return

    # state 校验：官方黑客松协议支持 state 透传；若平台未返回则不阻塞登录
    state = qp.get("state")
    if isinstance(state, list):
        state = state[0] if state else ""
    saved_state = st.session_state.get("oauth_state", "")
    if saved_state and state and state != saved_state:
        st.session_state["oauth_error"] = "登录校验失败（state 不匹配），请重试"
        _clear_oauth_params(qp)
        return

    with st.spinner("正在完成知乎登录..."):
        access_secret = env_secret()
        access_token, token_err = exchange_oauth_token(app_id, app_key, redirect_uri, code)
        if access_token:
            user = fetch_oauth_user(access_token, access_secret)
            if user:
                user["_oauth_token"] = access_token
                st.session_state["oauth_user"] = user
                st.session_state.pop("oauth_error", None)
            else:
                # token 已换到（授权有效），仅用户信息拉取失败：仍建立登录态，昵称降级显示
                st.session_state["oauth_user"] = {"fullname": "知乎用户", "_oauth_token": access_token, "_profile_pending": True}
                st.session_state["oauth_error"] = "已登录，但用户资料拉取失败（不影响登录状态）"
        else:
            st.session_state["oauth_error"] = f"登录失败（换取令牌被拒）：{token_err}"

    st.session_state.pop("oauth_state", None)
    _clear_oauth_params(qp)
    st.rerun()


def _clear_oauth_params(qp):
    """清理回调后残留的 URL 参数（authorization_code / code / state）。"""
    for key in ("authorization_code", "code", "state"):
        try:
            if key in qp:
                del qp[key]
        except Exception:
            pass


# ============================================================
# 第一层：智能检索 - 函数定义
# ============================================================

def zhihu_search(keyword, access_secret, count=10):
    """
    调用知乎搜索API，根据关键词检索灾害应急相关文章。
    官方端点: GET https://developer.zhihu.com/api/v1/content/zhihu_search
    参数: Query（必填）、Count（可选，默认10，最大10）
    额度: 默认每租户每自然日 100 次（以 /api/v1/quota 实际查询为准）

    入参:
        keyword (str): 搜索关键词
        access_secret (str): 开放平台 Access Secret
        count (int): 返回数量，最大10
    返回:
        list[dict]: 搜索结果列表
    """
    if not access_secret:
        return []

    url = ZHIHU_API_BASE + ZHIHU_SEARCH_PATH
    params = {"Query": keyword, "Count": min(count, 10)}
    try:
        resp = requests.get(url, headers=build_headers(access_secret),
                            params=params, timeout=15)
        data = resp.json()
        code = data.get("Code")
        if code == 0:
            items = data.get("Data", {}).get("Items", []) or []
            results = []
            for it in items:
                comment_list = it.get("CommentInfoList") or []
                results.append({
                    "title": it.get("Title", ""),
                    "id": str(it.get("ContentID", "")),
                    "url": it.get("Url", ""),
                    "excerpt": clean_text(it.get("ContentText", "")),
                    "author": it.get("AuthorName", ""),
                    "voteup": it.get("VoteUpCount", 0),
                    "comments": [c.get("Content", "") for c in comment_list if c.get("Content")],
                    "authority_level": it.get("AuthorityLevel", ""),
                    "content_type": it.get("ContentType", ""),
                })
            return results
        else:
            record_error(f"搜索接口错误 Code {code}: {ERROR_MAP.get(code, data.get('Message', '未知'))}")
            return []
    except Exception as e:
        record_error(f"搜索请求异常: {e}")
        return []


# ============================================================
# 第二层：案例萃取 - 调用直答Agent + 防幻觉提示词
# ============================================================

def call_zhihu_agent(messages, access_secret, model=MODEL_FAST):
    """
    调用知乎直答Agent接口（OpenAI兼容格式）。
    官方端点: POST https://developer.zhihu.com/v1/chat/completions
    支持字段: model / messages / stream（其他字段不保证生效）
    额度: 默认每租户每自然日 100 次（以 /api/v1/quota 实际查询为准）
    超时自动重试 1 次；额度耗尽返回友好提示。

    入参:
        messages (list): OpenAI格式消息列表
        access_secret (str): 开放平台 Access Secret
        model (str): zhida-fast-1p5 / zhida-thinking-1p5 / zhida-agent
    返回:
        str: agent回答文本
    """
    if not access_secret:
        return ""

    url = ZHIHU_API_BASE + ZHIHU_AGENT_PATH
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    for attempt in range(2):
        try:
            resp = requests.post(url, headers=build_headers(access_secret),
                                 json=payload, timeout=60)
            data = resp.json()
            if data.get("Code") == 0 or "choices" in data:
                return data.get("choices", [{}])[0].get("message", {}).get("content", "")
            else:
                code = data.get("Code")
                if code == 30001:
                    record_error("今日直答额度已用完，请在侧边栏查看额度，明日重置")
                else:
                    record_error(f"直答接口错误 Code {code}: {ERROR_MAP.get(code, data.get('Message', '未知'))}")
                return ""
        except requests.exceptions.Timeout:
            if attempt == 0:
                time.sleep(1)
                continue
            record_error("直答调用超时（已重试1次），请稍后重试")
            return ""
        except Exception as e:
            record_error(f"直答调用异常: {e}")
            return ""
    return ""


def extract_case_info(original_text, access_secret, model=MODEL_FAST, title="", author="", comments=None):
    """
    案例萃取：调用直答Agent，按四维结构化提取案例信息。
    防幻觉：每条结论必附原文证据片段，未提及标记⚠️原文未提及。
    萃取输入包含标题/作者/精选评论作为辅助上下文，提升信息覆盖度。
    """
    if not original_text:
        return {}

    # 构造辅助上下文（不替代原文，仅帮助 LLM 理解场景）
    context_parts = []
    if title:
        context_parts.append(f"【标题】{title}")
    if author:
        context_parts.append(f"【作者】{author}")
    if comments:
        comment_text = " | ".join(comments[:3])
        context_parts.append(f"【精选评论】{comment_text}")
    context = "\n".join(context_parts)

    body = original_text[:BODY_LIMIT]
    full_input = f"{context}\n\n原文：\n{body}" if context else body
    # 用占位符替换而非 format()：模板内含 JSON 示例大括号，format 会误解析为占位符
    prompt = EXTRACT_PROMPT_TEMPLATE.replace("__ORIGINAL_TEXT__", full_input)
    messages = [
        {"role": "system", "content": "你是应急案例信息抽取专家，严格基于原文，不编造。"},
        {"role": "user", "content": prompt},
    ]
    raw = call_zhihu_agent(messages, access_secret, model=model)
    if not isinstance(raw, str) or not raw.strip():
        return {}

    # 解析JSON（兼容LLM可能包裹```json的情况）
    try:
        # 去除可能的```json代码块包裹
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("```")[1] if "```" in text[3:] else text
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
            if text.endswith("```"):
                text = text[:-3]
        result = json.loads(text)
    except json.JSONDecodeError:
        # JSON解析失败，尝试用正则提取
        result = {}
        for dim_name, _ in DIMENSIONS:
            pattern = rf'["\']?{dim_name}["\']?\s*:\s*\{{[^}}]*["\']?内容["\']?\s*:\s*["\']([^"\']*)["\'][^}}]*["\']?证据片段["\']?\s*:\s*["\']([^"\']*)["\']'
            m = re.search(pattern, raw, re.DOTALL)
            if m:
                result[dim_name] = {"内容": m.group(1), "证据片段": m.group(2)}

    if not isinstance(result, dict) or not any(name in result for name, _ in DIMENSIONS):
        return {}

    # 只将核验后的四维结果交给风险分析、复盘和导出，忽略模型自报的统计值。
    source_key = quote_key(body)
    verified = {}
    has_evidence = 0
    for dim_name, _ in DIMENSIONS:
        content, quote = verify_claim(result.get(dim_name), source_key, "内容", "证据片段")
        verified[dim_name] = {"内容": content, "证据片段": quote}
        if quote:
            has_evidence += 1
    verified["completeness"] = {
        "total": len(DIMENSIONS),
        "has_evidence": has_evidence,
        "missing": len(DIMENSIONS) - has_evidence,
        "percent": f"{int(has_evidence / len(DIMENSIONS) * 100)}%",
    }
    return verified


# ============================================================
# 第三层：案例分析 - 风险高亮 + 多案例对比 + 共性汇总
# ============================================================

def analyze_risks(extracted_cases):
    """
    风险高亮：从萃取结果中提取所有风险因素，高亮展示。
    """
    risks = []
    for case in extracted_cases:
        title = case.get("title", "未知案例")
        extract = case.get("extract", {})
        risk = extract.get("风险因素", {})
        content = risk.get("内容", "")
        if content and risk.get("证据片段"):
            risks.append({
                "case": title,
                "risk": content,
                "evidence": risk.get("证据片段", ""),
            })
    return risks


def extract_timeline(case, access_secret, model=MODEL_FAST):
    """
    时间线抽取：调用直答Agent，从案例原文+萃取结果中提取事件演进时间线。
    防幻觉：严格基于原文证据，未提及节点标注⚠️原文未提及。
    """
    body = case.get("original_text", "")[:4000]
    extract = case.get("extract", {})
    title = case.get("title", "")

    # 拼接萃取结果作为辅助材料
    material = f"案例标题: {title}\n\n原文片段:\n{body}\n\n已萃取四维信息:\n"
    for dim_name, _ in DIMENSIONS:
        d = extract.get(dim_name, {})
        material += f"{dim_name}: {d.get('内容', '')}\n"

    prompt = f"""你是应急案例时间线分析专家。**严格基于提供的原文与萃取信息，严禁编造任何不存在的事件、时间、数据。**
任务：从案例材料中提取事件演进时间线，分为5个节点：预警、发生、响应、处置、复盘。

规则：
1. 如果原文没有对应节点的信息，该节点内容写：⚠️原文未提及，不编造。
2. 每个节点的"证据"必须逐字摘录原文片段中的一段连续文字，保留标点，不要拼接或改写。
3. 时间字段如原文未明确，写"原文未明确时间"。

输出格式（严格JSON）：
{{
  "预警": {{"时间": "xxx或原文未明确时间", "动作": "xxx", "证据": "原文摘抄xxx"}},
  "发生": {{"时间": "...", "动作": "...", "证据": "..."}},
  "响应": {{"时间": "...", "动作": "...", "证据": "..."}},
  "处置": {{"时间": "...", "动作": "...", "证据": "..."}},
  "复盘": {{"时间": "...", "动作": "...", "证据": "..."}}
}}

材料：
{material}
"""
    messages = [
        {"role": "system", "content": "你是应急案例时间线分析专家，严格基于原文，不编造。"},
        {"role": "user", "content": prompt},
    ]
    raw = call_zhihu_agent(messages, access_secret, model=model)
    if not isinstance(raw, str) or not raw.strip():
        return {}

    # 解析JSON
    try:
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("```")[1] if "```" in text[3:] else text
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
            if text.endswith("```"):
                text = text[:-3]
        result = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(result, dict) or not any(node in result for node in TIMELINE_NODES):
        return {}

    source_key = quote_key(body)
    timeline = {}
    for node in TIMELINE_NODES:
        item = result.get(node)
        action, quote = verify_claim(item, source_key, "动作", "证据")
        when = item.get("时间") if quote else None
        timeline[node] = {
            "时间": when if isinstance(when, str) and when.strip() else "—",
            "动作": action,
            "证据": quote,
        }
    return timeline


def compare_cases_table(extracted_cases):
    """
    多案例横向对比：构建对比表格 DataFrame，含结构化维度。
    """
    rows = []
    for case in extracted_cases:
        title = case.get("title", "未知案例")
        extract = case.get("extract", {})
        comp = extract.get("completeness", {})
        row = {"案例名称": title[:20]}
        row["完整度"] = comp.get("percent", "—")
        row["引文匹配"] = comp.get("has_evidence", 0)
        row["缺少有效引文"] = comp.get("missing", 0)
        for dim_name, _ in DIMENSIONS:
            content = extract.get(dim_name, {}).get("内容", "")
            row[dim_name] = content[:60] if content else "—"
        rows.append(row)
    return pd.DataFrame(rows) if rows else pd.DataFrame(columns=["案例名称", "完整度", "引文匹配", "缺少有效引文"] + [d[0] for d in DIMENSIONS])


def summarize_commonality(extracted_cases, access_secret, model=MODEL_FAST):
    """
    共性汇总：调用直答Agent汇总共性风险、高频处置、共性短板。
    严格基于已萃取的原文证据，不编造。
    """
    if not extracted_cases:
        return ""

    material = ""
    for i, case in enumerate(extracted_cases, 1):
        material += f"\n【案例{i}: {case.get('title', '')}】\n"
        extract = case.get("extract", {})
        for dim_name, _ in DIMENSIONS:
            d = extract.get(dim_name, {})
            material += f"{dim_name}: {d.get('内容', '')}\n证据: {d.get('证据片段', '')}\n"

    prompt = f"""你是应急案例分析专家。基于以下多个案例的萃取信息（含原文证据），总结共性问题。
**严格基于提供的材料，不编造任何未提及的事件或数据。**

材料：
{material}

请输出：
1. 共性风险（多个案例共同暴露的风险点）
2. 高频处置措施（多次出现的有效处置做法）
3. 共性短板（多个案例共同存在的问题）

每条结论后附【证据案例编号】。如果材料不足，标注⚠️材料不足。"""

    messages = [
        {"role": "system", "content": "你是应急案例分析专家，严格基于材料，不编造。"},
        {"role": "user", "content": prompt},
    ]
    return call_zhihu_agent(messages, access_secret, model=model)


# ============================================================
# 第四层：AI综合复盘 - 知识卡片 + 复盘报告 + 追问
# ============================================================

def generate_knowledge_card(extracted_cases, access_secret, model=MODEL_FAST):
    """
    生成结构化知识卡片：提炼核心知识点。
    严格基于原文证据，不编造。
    """
    if not extracted_cases:
        return ""

    material = ""
    for i, case in enumerate(extracted_cases, 1):
        material += f"\n【案例{i}: {case.get('title', '')}】\n"
        extract = case.get("extract", {})
        for dim_name, _ in DIMENSIONS:
            d = extract.get(dim_name, {})
            material += f"{dim_name}: {d.get('内容', '')}\n"

    prompt = f"""你是应急知识整理专家。基于以下案例萃取信息，提炼可复用的核心知识点生成知识卡片。
**严格基于提供的材料，不编造未提及的内容。**

材料：
{material}

输出格式：
## 知识卡片
### 核心要点
- 要点1（来源：案例N）
- 要点2
### 处置原则
- 原则1
### 注意事项
- 注意1
如果材料不足，标注⚠️材料不足。"""

    messages = [
        {"role": "system", "content": "你是应急知识整理专家，严格基于材料。"},
        {"role": "user", "content": prompt},
    ]
    return call_zhihu_agent(messages, access_secret, model=model)


def generate_review_report(extracted_cases, commonality_summary, access_secret, model=MODEL_FAST):
    """
    生成结构化复盘报告：整合多案例。
    严格基于原文证据，不编造。
    """
    if not extracted_cases:
        return ""

    material = ""
    for i, case in enumerate(extracted_cases, 1):
        material += f"\n【案例{i}: {case.get('title', '')}】\n"
        extract = case.get("extract", {})
        for dim_name, _ in DIMENSIONS:
            d = extract.get(dim_name, {})
            material += f"{dim_name}: {d.get('内容', '')}\n证据: {d.get('证据片段', '')}\n"

    prompt = f"""你是应急复盘专家。基于以下案例萃取信息与共性分析，生成结构化复盘报告。
**严格基于提供的材料，不编造任何未提及的事件、数据、时间。**

案例材料：
{material}

共性分析：
{commonality_summary}

输出格式：
## 灾害应急复盘报告
### 一、事件概述
（基于案例材料汇总）
### 二、风险分析
（基于共性风险）
### 三、处置评估
（基于高频处置）
### 四、问题与改进
（基于共性短板）
### 五、可复用经验
（基于知识要点）
如果某部分材料不足，标注⚠️材料不足，不编造。"""

    messages = [
        {"role": "system", "content": "你是应急复盘专家，严格基于材料，不编造。"},
        {"role": "user", "content": prompt},
    ]
    return call_zhihu_agent(messages, access_secret, model=model)


def public_link(case):
    """展示、报告和追问也使用待审包的链接规则。无效链接留给导出校验提示。"""
    try:
        return _source_url(case.get("url"))
    except ValueError:
        return ""


def ask_followup(question, extracted_cases, access_secret, model=MODEL_FAST, history=None):
    """
    追问：用户针对案例提问，LLM基于原文证据回答。
    支持多轮对话：将历史问答作为上下文传入，保持连续性。
    严格基于原文，不编造。
    """
    if not question or not extracted_cases:
        return ""

    material = ""
    for i, case in enumerate(extracted_cases, 1):
        material += f"\n【案例{i}: {case.get('title', '')}】\n"
        extract = case.get("extract", {})
        for dim_name, _ in DIMENSIONS:
            d = extract.get(dim_name, {})
            material += f"{dim_name}: {d.get('内容', '')}\n证据: {d.get('证据片段', '')}\n"
        material += f"原文链接: {public_link(case)}\n"

    prompt = f"""你是应急案例问答助手。基于以下案例材料（含原文证据片段），回答用户问题。
**严格基于提供的材料，不编造未提及的事件、数据、时间。如果材料中没有答案，明确回答"根据已有材料无法回答此问题"。**

案例材料：
{material}

用户问题：{question}

回答格式：
【回答】
（基于材料的回答，附【案例N】来源标注）
【依据】
（引用原文证据片段）"""

    messages = [
        {"role": "system", "content": "你是应急案例问答助手，严格基于材料，不编造。"},
    ]
    if history:
        for h in history[-4:]:
            messages.append({"role": "user", "content": h["question"]})
            messages.append({"role": "assistant", "content": h["answer"]})
    messages.append({"role": "user", "content": prompt})
    return call_zhihu_agent(messages, access_secret, model=model)


# ============================================================
# 额度查询（官方 /api/v1/quota，查询本身不消耗业务额度）
# ============================================================

def quota_table(records):
    """按字段名对齐额度，兼容大小写和下划线，未知结构返回 None。"""
    if not isinstance(records, list):
        return None
    columns = {"apiid": "APIID", "apiname": "名称", "totalquota": "总额度",
               "totalused": "已用", "remainingquota": "剩余"}
    rows = []
    for record in records:
        if not isinstance(record, dict):
            return None
        row = {key.lower().replace("_", ""): value for key, value in record.items()}
        if not any(row.get(key) not in (None, "") for key in columns):
            return None
        if any(isinstance(row.get(key), (dict, list)) for key in columns):
            return None
        rows.append(row)
    return pd.DataFrame(rows, columns=list(columns)).rename(columns=columns)


def get_quota(access_secret):
    """
    查询当前 Access Secret 所属账号的当日开放 API 额度。
    官方端点: GET https://developer.zhihu.com/api/v1/quota
    返回:
        list[dict]: [{"APIID":..., "APIName":..., "TotalQuota":..., "TotalUsed":..., "RemainingQuota":...}]
    """
    if not access_secret:
        return []
    url = ZHIHU_API_BASE + ZHIHU_QUOTA_PATH
    try:
        resp = requests.get(url, headers=build_headers(access_secret), timeout=15)
        data = resp.json()
        if data.get("Code") == 0:
            return data.get("Data", [])
        else:
            code = data.get("Code")
            record_error(f"额度查询错误 Code {code}: {ERROR_MAP.get(code, data.get('Message', '未知'))}")
            return []
    except Exception as e:
        record_error(f"额度查询异常: {e}")
        return []


# ============================================================
# 导出功能：将萃取结果导出为 Markdown 报告
# ============================================================

def export_cases_markdown(extracted_cases, commonality_summary="", review_report=""):
    """
    将已萃取案例、共性分析、复盘报告汇总为 Markdown 文本，供下载。
    """
    if not extracted_cases:
        return ""

    lines = ["# 知危鉴 · 灾害应急案例AI萃取报告\n"]
    lines.append(f"> 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n")

    for i, case in enumerate(extracted_cases, 1):
        lines.append(f"\n---\n\n## 案例{i}：{case.get('title', '未知')}\n")
        lines.append(f"**原文链接**：{public_link(case) or '无有效链接'}\n")
        extract = case.get("extract", {})
        completeness = extract.get("completeness", {})
        if completeness:
            lines.append(f"\n**完整度**：{completeness.get('percent', '—')}（✅{completeness.get('has_evidence', 0)} / ⚠️{completeness.get('missing', 0)}）\n")
        for dim_name, dim_emoji in DIMENSIONS:
            d = extract.get(dim_name, {})
            content = d.get("内容", "")
            evidence = d.get("证据片段", "")
            lines.append(f"\n### {dim_emoji} {dim_name}\n")
            lines.append(f"{content if content else '⚠️原文未提及'}\n")
            if evidence and content:
                lines.append(f"\n> 📖 证据片段：{evidence}\n")

    if commonality_summary:
        lines.append(f"\n---\n\n## 共性分析\n\n{commonality_summary}\n")

    if review_report:
        lines.append(f"\n---\n\n## 复盘报告\n\n{review_report}\n")

    lines.append("\n---\n")
    lines.append("\n*完整度按四个维度中引文与输入正文匹配的比例计算。引文匹配仅核对文字出处，结论和复盘内容仍需人工复核。*\n")
    return "\n".join(lines)


# ============================================================
# 搜索历史（会话级，不持久化）
# ============================================================

def add_search_history(keyword, count):
    """记录搜索历史到 session_state，最多保留 5 条。"""
    history = st.session_state.get("search_history", [])
    entry = {"keyword": keyword, "count": count, "time": time.strftime("%H:%M")}
    history = [h for h in history if h["keyword"] != keyword]
    history.insert(0, entry)
    st.session_state["search_history"] = history[:5]


# ============================================================
# 缓存装饰器（减少重复调用，适配限额）
# ============================================================

class _RequestFailed(Exception):
    """失败时退出缓存函数，允许用户立刻重试。"""


@st.cache_data(show_spinner=False, ttl=3600)
def cached_search(keyword, access_secret, count=10):
    results = zhihu_search(keyword, access_secret, count)
    if st.session_state.last_error:
        raise _RequestFailed
    return results  # 正常的空列表也可缓存，节省检索额度。


@st.cache_data(show_spinner=False, ttl=3600)
def cached_extract(text_hash, original_text, access_secret, model, title="", author="", comments=None):
    """仅缓存核对过正文引文的萃取结果。"""
    result = extract_case_info(original_text, access_secret, model, title=title, author=author, comments=comments)
    if not result:
        raise _RequestFailed
    return result


def select_search_keyword(keyword):
    st.session_state.search_keyword = keyword


def replace_case_results(cases):
    """换一批案例后，旧报告和追问不能再作为新案例的材料或导出内容。"""
    st.session_state.extracted_cases = cases
    st.session_state.last_commonality = ""
    st.session_state.last_report = ""
    st.session_state.last_card = ""
    st.session_state.chat_history = []
    st.session_state.restored_hint = bool(cases)
    st.session_state.pop("ask_input", None)
    st.session_state.pop("timeline_case_sel", None)
    st.session_state.pop("bundle_review", None)
    st.session_state.pop("bundle_omit", None)
    # 即使重新萃取出完全相同的材料，上一批的文件与增量选择也不应沿用。
    st.session_state["receipt_batch"] = st.session_state.get("receipt_batch", 0) + 1


def review_before_export(bundle):
    """原始序号始终对应本次通过引文核对的材料。只过滤下载副本。"""
    rows = bundle["cases"]
    review = review_cases(rows)
    near = sum(pair.similar for pair in review.matches)
    st.markdown("**导出前核对**")
    st.caption(f"同一事件候选 {len(review.groups)} 组 · 引文近重复 {near} 对 · "
               f"来源或引文需核对 {len(review.issues)} 条。仅比对本批标题、来源与匹配引文，不调用模型。")
    options = {}
    for pair in review.matches:
        signals = []
        if pair.event:
            signals.append("同一事件候选")
        if pair.similar:
            signals.append("近重复")
        first, second = pair.numbers
        options[pair.numbers] = f"第 {first}、{second} 条 · {' / '.join(signals) or '来源或引文重复'}"
    for number, row in enumerate(rows, 1):
        flag = " · 请核对" if number in review.issues else ""
        options[(number,)] = f"第 {number} 条{flag} · {row['title'][:28]}"

    with st.expander("对读引文与来源", expanded=bool(review.matches)):
        st.caption("日期、地点和灾种吻合时才提示同一事件。不同来源可能转载同一材料，"
                   "引文相似度不能证明结论正确。请核对事发时间、地名和数字。")
        for i, group in enumerate(review.groups, 1):
            st.markdown(f"**事件候选组 {i}**　材料第 {'、'.join(map(str, group))} 条")
        selected = st.selectbox("选择一对材料或单篇查看", list(options),
                                format_func=options.get, key="bundle_review")
        match = next((p for p in review.matches if p.numbers == selected), None)
        if match:
            st.info(" · ".join(match.reasons))
        for col, number in zip(st.columns(len(selected)), selected):
            row = rows[number - 1]
            with col:
                st.markdown(f"**第 {number} 条**")
                st.text(row["title"])
                if number in review.issues:
                    st.warning(" · ".join(review.issues[number]))
                if row["source_id"]:
                    st.text(f"来源编号 {row['source_id']}")
                if row["source_url"]:
                    st.text(row["source_url"])
                for item in row["evidence"]:
                    st.caption(item["dimension"])
                    st.text(f"结论　{item['claim']}\n引文　{item['quote']}")

    omitted = st.multiselect("本次 JSON 暂不导出", range(1, len(rows) + 1),
                             format_func=lambda n: f"第 {n} 条 · {rows[n - 1]['title'][:28]}",
                             key="bundle_omit", placeholder="默认保留全部材料，可按序号手动排除")
    return [n for n in range(1, len(rows) + 1) if n not in omitted]


def receipt_export(bundle, numbers):
    """先应用人工排除，再依据明确选择过滤本次下载。保持原序号方便对读。"""
    rows = [bundle["cases"][n - 1] for n in numbers]
    selected = {**bundle, "cases": rows}
    if not rows:
        return selected
    with st.expander("审核回执核对"):
        st.caption("请手动上传知危鉴导出的审核回执（JSON，最多 50 条、64 KiB）。"
                   "文件交给当前应用核对，不转发给知乎或模型。请勿上传完整备份。"
                   "回执只反映导出当时的关联状态，无法证明内容真实，也不会改变审核结果。")
        batch = st.session_state.get("receipt_batch", 0)
        fingerprint = hashlib.sha256(bundle_bytes(bundle)).hexdigest()
        upload = st.file_uploader("选择知危鉴审核回执", type=["json"], max_upload_size=1,
                                  key=f"receipt_{batch}_{fingerprint}")
        if upload is None:
            return selected
        try:
            if upload.size > MAX_RECEIPT_BYTES:
                raise ValueError("审核回执不能超过 64 KiB。")
            result = check_receipt(rows, upload.getvalue())
        except ValueError as exc:
            st.warning(f"{exc} 本次不按回执排除材料。")
            return selected

        st.markdown(f"**已关联 {len(result.linked)} 条** · 待审 {len(result.pending)} 条 · "
                    f"无记录 {len(result.missing)} 条 · 多余 {len(result.extra)} 条")
        st.caption("只核对手动排除后剩余的材料。表中沿用上方原序号。"
                   "标题、来源、结论或引文有改动时，材料编号也会变化。")
        st.dataframe([
            {"原序号": numbers[i - 1], "回执状态": "已关联" if i in result.linked else
             "待审" if i in result.pending else "无记录", "材料标题": row["title"]}
            for i, row in enumerate(rows, 1)
        ], hide_index=True)
        if result.extra:
            st.caption("回执中的多余项为第 " + "、".join(map(str, result.extra))
                       + " 条。它们不在当前待导出材料中，已忽略。")
        if not result.linked:
            return selected
        # 上传新文件或改变手动排除范围后，默认重新保留全部候选。
        choice = hashlib.sha256(bundle_bytes(selected)).hexdigest()
        if st.checkbox("只导出未关联材料（待审和无记录）", key=f"receipt_only_{upload.file_id}_{choice}"):
            return {**selected, "cases": [row for i, row in enumerate(rows, 1) if i not in result.linked]}
        return selected


# ============================================================
# 页面配置
# ============================================================
st.set_page_config(page_title="知危鉴 · 灾害应急案例AI萃取助手", page_icon="🌊", layout="wide")

# 公开材料无需授权。与登录回调、搜索、模型及其凭据完全分开。
if st.query_params.get("mode") == "reports" or st.session_state.get("reports_open"):
    render_reports(receipt_export)
    st.stop()

# ============================================================
# OAuth 回调处理（必须在侧边栏/主界面渲染前执行）
# ============================================================
handle_oauth_callback()

# ============================================================
# 知乎蓝主题：专业蓝 · 知乎系配色（#0066FF 主色 + 蓝白灰文字层级）
# ============================================================
st.markdown("""<style>
html, body, [data-testid="stAppViewContainer"] { background: #F8FAFC !important; }
[data-testid="stHeader"] { background: rgba(248,250,252,0.9) !important; }
[data-testid="stSidebar"] { background: #FFFFFF !important; border-right: 1px solid #E2E8F0 !important; }
.block-container { padding-top: calc(4.75rem + env(safe-area-inset-top, 0px)) !important; max-width: 1280px; }
.brand-banner { padding: 25px 30px; border-radius: 6px; border-top: 4px solid #d99560; background: #15363c; color: white; }
.brand-heading { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 16px; font: 700 34px/1.3 "Songti SC","SimSun",serif; }
.brand-heading span { font-size: 18px; font-weight: 600; }
.brand-summary { margin-top: 10px; font-size: 14px; line-height: 1.6; }
.st-key-login_panel { background: white; }
.st-key-reports_intro {background:white;border-radius:6px!important}
.st-key-reports_intro [data-testid="stCaptionContainer"] {opacity:1}
.st-key-reports_intro [data-testid="stCaptionContainer"] p {color:#425963!important}
.st-key-reports_intro .st-key-start_reports .stButton > button {background:#15363c!important}
.st-key-reports_intro .stButton > button {background:#00655e!important;min-height:44px}
.st-key-reports_intro .stButton > button p {color:white!important}
.st-key-oauth_login button[data-testid], .st-key-oauth_login_main button[data-testid] { min-height: 48px; background: #0859cd !important; }
.st-key-login_panel [data-testid="stCaptionContainer"] { opacity: 1; }
.st-key-login_panel [data-testid="stCaptionContainer"] p { color: #475569 !important; }
.st-key-oauth_login button p, .st-key-oauth_login_main button p { color: white !important; }
.st-key-oauth_login_next a, .st-key-oauth_login_main_next a { min-height: 48px; }
h1 { font-family: 'Helvetica Neue', 'Microsoft YaHei', 'PingFang SC', sans-serif !important; font-weight: 900 !important; font-size: 2.4rem !important; color: #0F172A !important; letter-spacing: -0.02em !important; }
h2 { font-family: 'Helvetica Neue', 'Microsoft YaHei', sans-serif !important; font-weight: 800 !important; font-size: 1.4rem !important; color: #0F172A !important; }
h3 { font-family: 'Helvetica Neue', 'Microsoft YaHei', sans-serif !important; font-weight: 700 !important; color: #0F172A !important; }
p, .stMarkdown { color: #334155 !important; font-family: 'Helvetica Neue', 'Microsoft YaHei', Arial, sans-serif !important; line-height: 1.75 !important; }
[data-testid="stCaptionContainer"] p { color: #64748B !important; font-size: 0.84rem !important; }
.stButton > button, [data-testid="stBaseButton"] button { background: #4D9FFF !important; color: #FFFFFF !important; border: none !important; border-radius: 8px !important; font-weight: 600 !important; letter-spacing: 0.02em !important; transition: all 0.2s ease !important; }
.stButton > button:hover, [data-testid="stBaseButton"] button:hover { background: #3B8BF5 !important; color: #FFF !important; box-shadow: 0 2px 8px rgba(0,102,255,0.25) !important; }
.stButton > button:active, [data-testid="stBaseButton"] button:active { background: #2E7AE6 !important; }
.stTextInput input, [data-testid="stTextInput"] input { background: #FFFFFF !important; border: 1px solid #E2E8F0 !important; border-radius: 8px !important; color: #0F172A !important; box-shadow: none !important; }
.stTextInput input:focus { border-color: #0066FF !important; box-shadow: 0 0 0 3px #E6F0FF !important; }
[data-testid="stMetric"] { background: #FFFFFF !important; border: 1px solid #E2E8F0 !important; border-left: 4px solid #0066FF !important; border-radius: 8px !important; padding: 10px 14px !important; }
[data-testid="stMetricLabel"] { color: #64748B !important; font-weight: 700 !important; text-transform: uppercase; font-size: 0.75rem !important; }
[data-testid="stMetricValue"] { color: #0F172A !important; font-weight: 900 !important; font-size: 1.8rem !important; }
hr { border-color: #E2E8F0 !important; }
[data-testid="stDataFrame"] { border: 1px solid #E2E8F0 !important; border-radius: 8px !important; }
[data-testid="stSelectbox"] div[data-baseweb="select"] > div { background: #FFFFFF !important; border: 1px solid #E2E8F0 !important; border-radius: 8px !important; }
[data-testid="stSuccess"] { border-left: 4px solid #10B981 !important; border-radius: 8px !important; }
[data-testid="stInfo"] { border-left: 4px solid #0066FF !important; border-radius: 8px !important; }
[data-testid="stWarning"] { border-left: 4px solid #F59E0B !important; border-radius: 8px !important; }
[data-testid="stError"] { border-left: 4px solid #EF4444 !important; border-radius: 8px !important; }

/* 四维知识卡片彩色边框 */
.dim-card-overview { border-left: 4px solid #0066FF !important; }
.dim-card-risk { border-left: 4px solid #EF4444 !important; }
.dim-card-measure { border-left: 4px solid #10B981 !important; }
.dim-card-lesson { border-left: 4px solid #8B5CF6 !important; }

/* 时间线节点样式 */
.timeline-node { background: #FFFFFF !important; border: 1px solid #E2E8F0 !important; border-radius: 10px !important; padding: 12px !important; transition: box-shadow 0.2s ease !important; }
.timeline-node:hover { box-shadow: 0 2px 8px rgba(0,0,0,0.06) !important; }
.timeline-node-done { border-top: 3px solid #10B981 !important; }
.timeline-node-missing { border-top: 3px solid #F59E0B !important; }

/* 搜索结果卡片悬停 */
.search-result-card { transition: background 0.2s ease !important; border-radius: 8px !important; padding: 8px 12px !important; }
.search-result-card:hover { background: #F1F5F9 !important; }

/* 搜索历史标签 */
.history-tag { display: inline-block; padding: 4px 10px; margin: 2px 4px 2px 0; background: #F1F5F9; border: 1px solid #E2E8F0; border-radius: 16px; font-size: 0.8rem; color: #334155; cursor: pointer; transition: all 0.2s; }
.history-tag:hover { background: #E6F0FF; border-color: #0066FF; color: #0066FF; }

/* 收藏星标 */
.bookmark-star { font-size: 1.2rem; cursor: pointer; transition: transform 0.2s; }
.bookmark-star:hover { transform: scale(1.2); }

/* 移动端适配：小屏幕四列变两列 */
@media (max-width: 768px) {
  .dim-card-overview, .dim-card-risk, .dim-card-measure, .dim-card-lesson {
    margin-bottom: 8px !important;
  }
  [data-testid="stHorizontalBlock"] { gap: 0.3rem !important; }
  h1 { font-size: 1.8rem !important; }
  h2 { font-size: 1.2rem !important; }
  .block-container { padding-left: 0.8rem !important; padding-right: 0.8rem !important; }
  .brand-banner { padding: 18px 20px; }
  .brand-heading { display: grid; font-size: 30px; }
  .brand-heading span { font-size: 17px; }
  .brand-summary { font-size: 13px; margin-top: 6px; }
  .st-key-login_panel h3 { font-size: 1.25rem !important; }
}
</style>""", unsafe_allow_html=True)

# 公开资料与知乎检索共用的首页
st.markdown("""
<div class="brand-banner">
  <div class="brand-heading" role="heading" aria-level="1">知危鉴<span>灾害应急案例 AI 萃取助手</span></div>
  <div class="brand-summary">从现场图文到调查报告，保留每条摘录的出处。</div>
</div>
""", unsafe_allow_html=True)

# 初始化session_state
if "search_results" not in st.session_state:
    st.session_state.search_results = []
if "extracted_cases" not in st.session_state:
    st.session_state.extracted_cases = []
if "last_error" not in st.session_state:
    st.session_state.last_error = ""
if "oauth_user" not in st.session_state:
    st.session_state.oauth_user = None
if "oauth_state" not in st.session_state:
    st.session_state.oauth_state = ""
if "oauth_error" not in st.session_state:
    st.session_state.oauth_error = ""
if "search_history" not in st.session_state:
    st.session_state.search_history = []
if "last_commonality" not in st.session_state:
    st.session_state.last_commonality = ""
if "last_report" not in st.session_state:
    st.session_state.last_report = ""
if "last_card" not in st.session_state:
    st.session_state.last_card = ""
if "chat_history" not in st.session_state:
    st.session_state.chat_history = []
if "bookmarks" not in st.session_state:
    st.session_state.bookmarks = []
if "restored_hint" not in st.session_state:
    st.session_state.restored_hint = False

# ===== 侧边栏：登录与配置 =====
with st.sidebar:
    st.image(BELL_IMAGE, width=96)
    st.caption("知危鉴 · 灾害案例资料工具")

    # ===== 知乎账号登录（OAuth，人气奖参考：接入知乎登录的用户数） =====
    st.markdown("### 👤 知乎账号登录")
    oauth_app_id, oauth_app_key, oauth_redirect = oauth_config()
    oauth_user = st.session_state.get("oauth_user")
    oauth_error = st.session_state.get("oauth_error", "")
    if oauth_user:
        # 已登录：显示用户信息
        st.success(f"✅ 已登录：{oauth_user.get('fullname', '知乎用户')}")
        avatar = oauth_user.get("avatar_path", "")
        if avatar:
            st.image(avatar, width=48)
        st.button("整理公开报道", key="logged_in_reports", on_click=open_reports)
        if st.button("🚪 退出登录", key="oauth_logout"):
            # 同一浏览器窗口可能切换用户，清除本会话的凭据、案例、报告和历史记录。
            st.session_state.clear()
            st.rerun()
    elif oauth_app_id and oauth_app_key:
        # 未登录但有配置：显示登录按钮
        st.caption("🔓 登录后解锁：多案例萃取 · 时间线 · 对比分析 · 复盘报告 · 导出 · 追问")
        render_oauth_login(oauth_app_id, oauth_redirect, "oauth_login")
    else:
        # 未配置 OAuth
        st.caption("⚙️ 尚未配置知乎登录（需在部署 Secrets 配置 App ID / App Key）")
        with st.expander("📋 OAuth 配置状态诊断"):
            st.caption(f"App ID: {'✅ 已配置' if oauth_app_id else '❌ 未配置'}")
            st.caption(f"App Key: {'✅ 已配置' if oauth_app_key else '❌ 未配置'}")
            st.caption("回调地址已配置" if oauth_redirect else "缺少回调地址")
    if oauth_error:
        st.warning(oauth_error)
    st.markdown("---")

# 公开资料整理独立开放，知乎接口仍需授权。
if not oauth_user:
    report_intro()
    if not (oauth_app_id and oauth_app_key):
        st.warning("当前站点尚未配置知乎登录。上方的公开报道整理和下载可直接使用。")
        st.stop()
    with st.container(border=True, key="login_panel"):
        intro, handoff = st.columns(2, gap="large")
        with intro:
            st.subheader("从知乎文章整理案例", anchor=False)
            st.write("登录后可检索文章、核对原文引文、对比处置过程，并导出复盘报告。")
            render_oauth_login(oauth_app_id, oauth_redirect, "oauth_login_main")
            st.caption("点击登录，再选择「前往知乎授权」。请勿分享授权链接。")
            if oauth_error:
                st.warning(oauth_error)
        with handoff:
            st.subheader("与灾害案例库配合使用", anchor=False)
            st.markdown("在[知危鉴](https://zhiweijian-4htwmwawbylnwo4jdnfuvn.streamlit.app/)的「导入与审核」中上传待审案例包。")
            st.write("人工关联后，在本页「导出报告 → 审核回执核对」上传回执，可只导出未关联材料。")
            st.caption("两端不会自动同步。回执只含材料编号和关联状态，请勿上传工作区备份。")
    st.stop()

with st.sidebar:
    _deploy_secret = env_secret()
    st.header("⚙️ 配置")
    if _deploy_secret:
        st.caption("✅ 已从部署环境加载密钥，可直接使用；如需覆盖可输入")
    else:
        st.caption("Access Secret 仅在本会话使用，不保存到文件/服务器")
    access_secret_input = st.text_input("Access Secret", type="password",
                                        placeholder="知乎开放平台个人中心获取，部署环境已配置时可留空",
                                        key="cfg_secret")
    access_secret = access_secret_input or _deploy_secret

    st.markdown("---")
    st.subheader("🤖 直答模型档位")
    st.caption("萃取/分析/复盘使用，深度思考更稳但更慢")
    model_choice = st.selectbox(
        "模型",
        options=[MODEL_FAST, MODEL_THINKING, MODEL_AGENT],
        format_func=lambda m: {
            MODEL_FAST: "快速回答 (zhida-fast-1p5)",
            MODEL_THINKING: "深度思考 (zhida-thinking-1p5)",
            MODEL_AGENT: "智能检索 (zhida-agent)",
        }[m],
        index=0,
        key="cfg_model",
    )

    st.markdown("---")
    st.subheader("🔬 API 连通性测试")
    st.caption("验证 Access Secret 能否调通知乎搜索接口")
    if st.button("测试API", type="primary"):
        if not access_secret:
            st.warning("请先填写 Access Secret")
        else:
            with st.spinner("测试中..."):
                st.session_state.last_error = ""
                results = zhihu_search("地震应急", access_secret)
            if st.session_state.last_error:
                st.error(f"❌ 失败: {st.session_state.last_error}")
            else:
                st.success(f"✅ 连通正常，返回 {len(results)} 条")
                st.json(results[:2])

    st.markdown("---")
    st.subheader("📊 今日额度")
    if st.button("查询剩余额度"):
        if not access_secret:
            st.warning("请先填写 Access Secret")
        else:
            with st.spinner("查询中..."):
                st.session_state.last_error = ""
                quota_list = get_quota(access_secret)
            if st.session_state.last_error:
                st.error(f"查询失败: {st.session_state.last_error}")
            elif quota_list == []:
                st.info("暂无额度记录")
            else:
                quota_df = quota_table(quota_list)
                if quota_df is None:
                    st.warning("无法识别额度记录格式，请稍后重试。")
                else:
                    st.dataframe(quota_df, hide_index=True, placeholder="—")
    st.caption("默认每个能力每自然日 100 次，注意节约")
    st.write(f"已萃取案例数: {len(st.session_state.extracted_cases)}")

    # 搜索历史
    if st.session_state.get("search_history"):
        st.markdown("---")
        st.subheader("🕑 搜索历史")
        for h in st.session_state["search_history"]:
            st.caption(f"🔑 {h['keyword']} · {h['count']}条 · {h['time']}")

    # 清空操作
    if st.session_state.extracted_cases:
        st.markdown("---")
        if st.button("🗑️ 清空萃取结果", width="stretch"):
            replace_case_results([])
            st.rerun()

    # 收藏夹
    if st.session_state.get("bookmarks"):
        st.markdown("---")
        st.subheader("⭐ 收藏夹")
        for i, bm in enumerate(st.session_state["bookmarks"]):
            st.caption(f"⭐ {bm['title'][:25]} · 赞同{bm.get('voteup', 0)}")
            if st.button("❌", key=f"del_bm_{i}", help="取消收藏"):
                st.session_state.bookmarks.pop(i)
                st.rerun()

# ============================================================
# 第一层：智能检索区
# ============================================================
st.markdown('<div style="font-family: \'Helvetica Neue\', \'Microsoft YaHei\', sans-serif; font-size: 1.45rem; font-weight: 800; color: #0066FF; margin: 1.4rem 0 0.1rem;">🔍 第一层 · 智能检索</div>', unsafe_allow_html=True)
st.caption("输入关键词或点击快捷按钮，调用知乎搜索API检索灾害应急相关文章")

col_kw, col_cnt, col_btn = st.columns([5, 1.5, 1])
with col_kw:
    keyword = st.text_input(
        "检索关键词",
        key="search_keyword",
        placeholder="例如：城市内涝、台风灾害、矿山事故、地质灾害应对",
    )
with col_cnt:
    result_count = st.select_slider("结果数", options=[3, 5, 10], value=10, key="result_count")
with col_btn:
    st.write("")
    search_btn = st.button("检索", type="primary", width="stretch")

st.markdown("**热门案例快捷检索：**")
quick_cols = st.columns(4)
quick_cases = ["城市内涝", "台风", "矿山事故", "地质灾害"]
for i, case in enumerate(quick_cases):
    with quick_cols[i]:
        if st.button(case, key=f"quick_{case}", width="stretch",
                     on_click=select_search_keyword, args=(case,)):
            search_btn = True

# 检索触发
if search_btn:
    actual_kw = keyword.strip()
    if not access_secret:
        st.warning("请先在左侧填写 Access Secret")
    elif not actual_kw:
        st.warning("请输入关键词或选择快捷案例")
    else:
        with st.spinner(f"正在检索：{actual_kw}..."):
            st.session_state.last_error = ""
            try:
                results = cached_search(actual_kw, access_secret, result_count)
            except _RequestFailed:
                results = []
        if results != st.session_state.search_results:
            # 复选框按行号复用，新列表不能继承之前勾选的文章。
            for i in range(len(st.session_state.search_results)):
                st.session_state[f"chk_{i}"] = False
            st.session_state.search_results = results
        if results:
            add_search_history(actual_kw, len(results))
            st.success(f"找到 {len(results)} 条结果")
        else:
            err = st.session_state.get("last_error", "")
            st.info(f"暂无结果。{('原因: ' + err) if err else ''}")

# 展示检索结果 + 选择文章萃取
if st.session_state.search_results:
    st.markdown("### 检索结果（勾选文章后点击萃取）")
    selected_indices = []
    for i, item in enumerate(st.session_state.search_results):
        col_chk, col_show, col_bm = st.columns([1, 9, 0.8])
        with col_chk:
            if st.checkbox(f"选择第{i + 1}条结果", key=f"chk_{i}", label_visibility="collapsed"):
                selected_indices.append(i)
        with col_show:
            auth_level = item.get("authority_level", "")
            auth_badge = ""
            if auth_level == "4":
                auth_badge = '<span style="background:#FEF3C7; color:#92400E; padding:1px 6px; border-radius:4px; font-size:0.7rem; font-weight:600;">超高权威</span>'
            elif auth_level == "3":
                auth_badge = '<span style="background:#DBEAFE; color:#1E40AF; padding:1px 6px; border-radius:4px; font-size:0.7rem; font-weight:600;">高权威</span>'
            st.markdown(f"""<div class="search-result-card">
            <b style="font-size:1.05rem; color:#0F172A;">{item.get('title', '无标题')}</b> {auth_badge}
            <br><span style="color:#64748B; font-size:0.8rem;">作者: {item.get('author', '')} · 赞同: {item.get('voteup', 0)} · 类型: {item.get('content_type', '')}</span>
            </div>""", unsafe_allow_html=True)
            if item.get("excerpt"):
                st.caption(item["excerpt"][:200] + "...")
            if source_link := public_link(item):
                st.link_button("🔗 查看原文", source_link, key=f"search_source_{i}", type="tertiary")
        with col_bm:
            bm_ids = [b.get("id") for b in st.session_state.get("bookmarks", [])]
            is_bookmarked = item.get("id") in bm_ids
            star = "⭐" if is_bookmarked else "☆"
            if st.button(star, key=f"bm_{i}", help="收藏/取消收藏"):
                if is_bookmarked:
                    st.session_state.bookmarks = [b for b in st.session_state.bookmarks if b.get("id") != item.get("id")]
                else:
                    st.session_state.bookmarks.append({
                        "id": item.get("id", ""),
                        "title": item.get("title", ""),
                        "url": item.get("url", ""),
                        "author": item.get("author", ""),
                        "voteup": item.get("voteup", 0),
                    })
                st.rerun()

    if selected_indices and st.button("🃏 萃取选中案例", type="primary"):
        if not access_secret:
            st.warning("请先填写 Access Secret")
        else:
            items_to_extract = []
            for i in selected_indices:
                item = st.session_state.search_results[i]
                original_text = item.get("excerpt", "")
                if not original_text:
                    st.warning(f"「{item.get('title', '')}」无内容摘要，已跳过")
                    continue
                items_to_extract.append((item, original_text))

            if items_to_extract:
                # 并发执行但按选择顺序编号，等拿到有效结果后再替换当前批次。
                pending_cases = [None] * len(items_to_extract)
                progress = st.progress(0)
                status_text = st.empty()
                done_count = 0

                def do_extract(item, text):
                    text_hash = hashlib.md5(text.encode()).hexdigest()
                    try:
                        result = cached_extract(
                            text_hash, text, access_secret, model_choice,
                            title=item.get("title", ""),
                            author=item.get("author", ""),
                            comments=item.get("comments", []),
                        )
                    except _RequestFailed:
                        result = {}
                    return item, text, result

                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
                    futures = {
                        executor.submit(do_extract, item, text): idx
                        for idx, (item, text) in enumerate(items_to_extract)
                    }
                    for future in concurrent.futures.as_completed(futures):
                        item, original_text, extract = future.result()
                        if extract:
                            pending_cases[futures[future]] = {
                                "title": item.get("title", ""),
                                "url": item.get("url", ""),
                                "id": item.get("id", ""),
                                "original_text": original_text,
                                "extract": extract,
                            }
                        else:
                            st.warning(f"「{item.get('title', '')}」未返回可解析的萃取结果，已跳过")
                        done_count += 1
                        progress.progress(done_count / len(items_to_extract))
                        status_text.info(f"已完成 {done_count}/{len(items_to_extract)}：{item.get('title', '')[:30]}")

                new_cases = [case for case in pending_cases if case is not None]
                if new_cases:
                    replace_case_results(new_cases)
                    st.success(f"✅ 萃取完成，共 {len(new_cases)} 个案例")
                    col_c, _, _ = st.columns([1, 3, 1])
                    col_c.image(BELL_IMAGE, width=72)
                    col_c.caption("应急警钟：案例已就绪，去分析吧！")
                elif st.session_state.extracted_cases:
                    st.info("本次未萃取到新案例，已保留上次的结果和报告。")
            else:
                err = st.session_state.get("last_error", "")
                st.error(f"萃取失败，请检查 Access Secret 与接口连通性。{('原因: ' + err) if err else ''}")

st.markdown("---")

# ============================================================
# 第二层：案例萃取卡片区
# ============================================================
st.markdown('<div style="font-family: \'Helvetica Neue\', \'Microsoft YaHei\', sans-serif; font-size: 1.45rem; font-weight: 800; color: #10B981; margin: 1.4rem 0 0.1rem;">🃏 第二层 · 案例萃取</div>', unsafe_allow_html=True)
st.caption("完整度按四个维度中引文与输入正文匹配的比例计算。引文匹配只核对出处，结论仍需人工复核。")

if st.session_state.restored_hint and st.session_state.extracted_cases:
    st.info(f"📌 本会话已保留 {len(st.session_state.extracted_cases)} 个萃取结果，可直接进入下方分析层")

if not st.session_state.extracted_cases:
    st.info("暂无萃取结果，请先在第一层检索并萃取案例")
else:
    for case_idx, case in enumerate(st.session_state.extracted_cases):
        st.markdown(f"### 案例{case_idx + 1}: {case.get('title', '未知')}")
        extract = case.get("extract", {})
        completeness = extract.get("completeness", {})

        # 完整度展示
        col_c1, col_c2, col_c3 = st.columns(3)
        with col_c1:
            st.metric("完整度", completeness.get("percent", "—"))
        with col_c2:
            st.metric("✅ 引文匹配", completeness.get("has_evidence", 0))
        with col_c3:
            st.metric("⚠️ 缺少有效引文", completeness.get("missing", 0))

        # 四维卡片（彩色边框区分维度）
        dim_cols = st.columns(4)
        dim_classes = ["dim-card-overview", "dim-card-risk", "dim-card-measure", "dim-card-lesson"]
        dim_colors = ["#0066FF", "#EF4444", "#10B981", "#8B5CF6"]
        for i, (dim_name, dim_emoji) in enumerate(DIMENSIONS):
            with dim_cols[i]:
                d = extract.get(dim_name, {})
                content = d.get("内容", "")
                evidence = d.get("证据片段", "")
                is_missing = not evidence or not content
                status = "⚠️" if is_missing else "✅"
                border_color = dim_colors[i]
                st.markdown(f"""<div class="{dim_classes[i]}" style="background:#FFFFFF; border:1px solid #E2E8F0; border-left:4px solid {border_color}; border-radius:8px; padding:12px; min-height:120px;">
                <div style="font-weight:700; color:{border_color}; font-size:0.95rem; margin-bottom:6px;">{dim_emoji} {dim_name} {status}</div>
                <div style="color:#334155; font-size:0.88rem; line-height:1.6;">{content if content else '—'}</div>
                </div>""", unsafe_allow_html=True)
                if evidence and not is_missing:
                    st.caption(f"📖 证据: {evidence[:150]}{'…' if len(evidence) > 150 else ''}")

        # 原文溯源
        if source_link := public_link(case):
            st.link_button("🔗 查看原文", source_link, key=f"case_source_{case_idx}", type="tertiary")
        else:
            st.caption("无有效原文链接，请核对来源。")
        st.markdown("---")

# ============================================================
# 第三层：案例分析区
# ============================================================
st.markdown('<div style="font-family: \'Helvetica Neue\', \'Microsoft YaHei\', sans-serif; font-size: 1.45rem; font-weight: 800; color: #EF4444; margin: 1.4rem 0 0.1rem;">📊 第三层 · 案例分析</div>', unsafe_allow_html=True)
st.caption("风险高亮、多案例横向对比、共性汇总")

if not st.session_state.extracted_cases:
    st.info("暂无案例可分析，请先萃取")
else:
    # 风险高亮
    st.subheader("⚠️ 风险高亮")
    risks = analyze_risks(st.session_state.extracted_cases)
    if risks:
        for r in risks:
            st.markdown(f"**{r['case']}**")
            st.markdown(f"- 风险: {r['risk']}")
            st.caption(f"📖 证据: {r['evidence'][:200]}")
    else:
        st.info("暂无可匹配正文引文的风险因素")

    # 时间线
    st.subheader("⏱️ 事件时间线")
    st.caption("从原文提取事件演进5节点，每节点附原文证据，未提及标注⚠️")
    if access_secret:
        case_options = [c.get("title", f"案例{i+1}") for i, c in enumerate(st.session_state.extracted_cases)]
        selected_case_idx = st.selectbox("选择案例", range(len(case_options)), format_func=lambda x: case_options[x], key="timeline_case_sel")
        if st.button("生成时间线", type="primary"):
            with st.spinner("正在抽取时间线..."):
                timeline = extract_timeline(st.session_state.extracted_cases[selected_case_idx], access_secret, model_choice)
            if timeline:
                timeline_emojis = ["🟡", "🔴", "🟠", "🟢", "🔵"]
                timeline_cols = st.columns(5)
                for i, node in enumerate(TIMELINE_NODES):
                    with timeline_cols[i]:
                        node_data = timeline.get(node, {})
                        is_missing = not node_data.get("证据")
                        status = "⚠️" if is_missing else "✅"
                        css_class = "timeline-node-missing" if is_missing else "timeline-node-done"
                        st.markdown(f"""<div class="timeline-node {css_class}" style="text-align:center;">
                        <div style="font-size:1.5rem;">{timeline_emojis[i]}</div>
                        <div style="font-weight:700; color:#0F172A; font-size:0.95rem; margin:4px 0;">{node} {status}</div>
                        <div style="color:#64748B; font-size:0.75rem; margin-bottom:4px;">⏰ {node_data.get('时间', '—')}</div>
                        <div style="color:#334155; font-size:0.82rem; line-height:1.5; text-align:left;">📝 {node_data.get('动作', '—')}</div>
                        </div>""", unsafe_allow_html=True)
                        ev = node_data.get("证据", "")
                        if ev:
                            st.caption(f"📖 {ev[:100]}")
                # 箭头连接线
                st.markdown("""<div style="text-align:center; color:#CBD5E1; font-size:1.2rem; margin:-4px 0 8px;">→ → → → →</div>""", unsafe_allow_html=True)
            else:
                err = st.session_state.get("last_error", "")
                st.error(f"时间线抽取失败. {err}")
    else:
        st.warning("请先填写 Access Secret")

    # 多案例对比表格
    st.subheader("📋 多案例横向对比")
    df = compare_cases_table(st.session_state.extracted_cases)
    st.dataframe(df, hide_index=True)

    # 完整度对比图
    if len(st.session_state.extracted_cases) > 1:
        st.subheader("📊 案例完整度对比")
        chart_data = pd.DataFrame([
            {
                "案例": c.get("title", f"案例{i+1}")[:12],
                "✅ 引文匹配": c.get("extract", {}).get("completeness", {}).get("has_evidence", 0),
                "⚠️ 缺少有效引文": c.get("extract", {}).get("completeness", {}).get("missing", 0),
            }
            for i, c in enumerate(st.session_state.extracted_cases)
        ])
        st.bar_chart(chart_data.set_index("案例"), color=["#10B981", "#F59E0B"], width="stretch")
        st.caption("绿色表示引文匹配，黄色表示原文未提及或引文未核实。")

    # 共性汇总
    st.subheader("🔍 共性汇总")
    if access_secret and st.button("生成共性分析", type="primary"):
        with st.spinner("正在调用Agent生成共性分析..."):
            summary = summarize_commonality(st.session_state.extracted_cases, access_secret, model_choice)
        if summary:
            st.session_state["last_commonality"] = summary
            st.markdown(summary)
        else:
            err = st.session_state.get("last_error", "")
            st.error(f"生成失败. {err}")

st.markdown("---")

# ============================================================
# 第四层：AI综合复盘区
# ============================================================
st.markdown('<div style="font-family: \'Helvetica Neue\', \'Microsoft YaHei\', sans-serif; font-size: 1.45rem; font-weight: 800; color: #8B5CF6; margin: 1.4rem 0 0.1rem;">🧠 第四层 · AI综合复盘</div>', unsafe_allow_html=True)
st.caption("知识卡片、复盘报告、追问深入")

if not st.session_state.extracted_cases:
    st.info("暂无案例可复盘，请先萃取")
else:
    preview_cols = st.columns(2)
    with preview_cols[0]:
        st.subheader("📇 知识卡片")
        if st.button("生成知识卡片", type="primary"):
            with st.spinner("生成中..."):
                card = generate_knowledge_card(st.session_state.extracted_cases, access_secret, model_choice)
            if card:
                st.session_state["last_card"] = card
                st.markdown(f"""<div style="background:linear-gradient(135deg, #F0F4FF, #FAF5FF); border:1px solid #C7D2FE; border-radius:12px; padding:18px 20px; margin:8px 0;">
                <div style="font-weight:800; color:#4338CA; font-size:1.1rem; margin-bottom:10px;">📇 应急案例知识卡片</div>
                </div>""", unsafe_allow_html=True)
                st.markdown(card)
            else:
                err = st.session_state.get("last_error", "")
                st.error(f"失败. {err}")
    with preview_cols[1]:
        st.subheader("📝 复盘报告")
        if st.button("生成复盘报告", type="primary"):
            with st.spinner("生成中..."):
                summary = summarize_commonality(st.session_state.extracted_cases, access_secret, model_choice)
                report = generate_review_report(st.session_state.extracted_cases, summary, access_secret, model_choice)
            if report:
                st.session_state["last_report"] = report
                st.session_state["last_commonality"] = summary
                st.markdown(f"""<div style="background:linear-gradient(135deg, #ECFDF5, #F0FDF4); border:1px solid #A7F3D0; border-radius:12px; padding:18px 20px; margin:8px 0;">
                <div style="font-weight:800; color:#065F46; font-size:1.1rem; margin-bottom:10px;">📝 灾害应急复盘报告</div>
                </div>""", unsafe_allow_html=True)
                st.markdown(report)
            else:
                err = st.session_state.get("last_error", "")
                st.error(f"失败. {err}")

    # 导出报告
    st.markdown("---")
    st.subheader("📤 导出报告")
    try:
        bundle = build_bundle(st.session_state.extracted_cases)
    except ValueError as exc:
        st.info(str(exc))
    else:
        count = len(bundle["cases"])
        excluded = len(st.session_state.extracted_cases) - count
        st.caption(f"可导出材料共 {count} 条，已排除 {excluded} 条重复记录或无匹配引文的案例。"
                   "只导出标题、来源、结论和匹配引文。请先检查敏感信息，导入知危鉴后仍需人工复核。")
        numbers = review_before_export(bundle)
        selected_bundle = receipt_export(bundle, numbers)
        kept = len(selected_bundle["cases"])
        st.caption(f"本次 JSON 保留 {kept} 条，手动排除 {count - len(numbers)} 条，"
                   f"按回执排除 {len(numbers) - kept} 条。萃取结果和 Markdown 仍保留全部案例。")
        if selected_bundle["cases"]:
            st.download_button(
                label="⬇️ 导出知危鉴待审案例包（JSON）",
                data=bundle_bytes(selected_bundle),
                file_name=f"知危鉴_待审案例_{time.strftime('%Y%m%d_%H%M')}.json",
                mime="application/json",
                on_click="ignore",
            )
            st.caption("下载后，前往[知危鉴](https://zhiweijian-4htwmwawbylnwo4jdnfuvn.streamlit.app/) → 灾害案例库 → 导入与审核。请逐篇核对，文件不会自动发送。")
        elif numbers:
            st.info("回执中本批材料均已关联。如需重新导出，请取消「只导出未关联材料」。")
        else:
            st.info("已排除全部材料。取消排除至少一条即可下载 JSON，Markdown 仍保留全部案例。")

    export_md = export_cases_markdown(
        st.session_state.extracted_cases,
        st.session_state.get("last_commonality", ""),
        st.session_state.get("last_report", ""),
    )
    if export_md:
        st.download_button(
            label="⬇️ 下载 Markdown 报告",
            data=export_md,
            file_name=f"知危鉴_应急案例报告_{time.strftime('%Y%m%d_%H%M')}.md",
            mime="text/markdown",
            width="stretch",
        )
        st.caption("含全部萃取案例、共性分析、复盘报告，可用于离线复盘与分享")

    # 追问（多轮对话）
    st.markdown("---")
    st.subheader("💬 追问深入（多轮对话）")
    st.caption("支持连续追问，AI 会结合上下文回答。最多保留最近 4 轮对话。")

    # 显示历史对话
    if st.session_state.get("chat_history"):
        for h in st.session_state["chat_history"]:
            st.markdown(f"""<div style="background:#F1F5F9; border-radius:10px; padding:10px 14px; margin:6px 0;">
            <span style="color:#64748B; font-size:0.8rem;">🙋 问</span>
            <div style="color:#0F172A; margin-top:2px;">{h['question']}</div>
            </div>""", unsafe_allow_html=True)
            st.markdown(f"""<div style="background:#EFF6FF; border-left:3px solid #0066FF; border-radius:10px; padding:10px 14px; margin:6px 0;">
            <span style="color:#0066FF; font-size:0.8rem;">🤖 答</span>
            <div style="color:#334155; margin-top:2px;">{h['answer'][:500]}{'...' if len(h['answer']) > 500 else ''}</div>
            </div>""", unsafe_allow_html=True)

    ask_cols = st.columns([4, 1])
    with ask_cols[0]:
        ask_input = st.text_input("针对案例或复盘报告追问", key="ask_input", placeholder="例如：这次救援中物资调度为何滞后？")
    with ask_cols[1]:
        st.write("")
        ask_btn = st.button("追问", type="primary", width="stretch")

    if st.session_state.get("chat_history"):
        if st.button("🗑️ 清空对话", width="stretch"):
            st.session_state.chat_history = []
            st.rerun()

    if ask_btn:
        if not ask_input:
            st.warning("请输入追问内容")
        elif not access_secret:
            st.warning("请先填写 Access Secret")
        else:
            with st.spinner("正在追问..."):
                answer = ask_followup(
                    ask_input, st.session_state.extracted_cases, access_secret, model_choice,
                    history=st.session_state.get("chat_history", []),
                )
            if answer:
                st.session_state.chat_history.append({"question": ask_input, "answer": answer})
                st.rerun()
            else:
                err = st.session_state.get("last_error", "")
                st.error(f"追问失败. {err}")

# 底部说明
st.markdown("---")
st.markdown("""<div style="background:#F8FAFC; border:1px solid #E2E8F0; border-radius:10px; padding:16px 20px; margin-top:10px;">
<div style="font-weight:700; color:#0F172A; font-size:0.95rem; margin-bottom:8px;">🏗️ 防幻觉机制</div>
<div style="color:#64748B; font-size:0.82rem; line-height:1.7;">
所有萃取结论严格基于知乎原文证据片段 · 未提及内容标记⚠️原文未提及 · 不编造灾害数据与事件<br>
四维萃取：事件概况 · 风险因素 · 应急处置措施 · 经验教训 · 每条附原文溯源
</div>
<div style="margin-top:10px; padding-top:10px; border-top:1px dashed #E2E8F0; color:#94A3B8; font-size:0.78rem;">
知危鉴 · 灾害应急案例AI萃取助手 · 知乎黑客松 2026 校园新锐季 · 知识炼金场 · 应急有我团队
</div>
</div>""", unsafe_allow_html=True)
