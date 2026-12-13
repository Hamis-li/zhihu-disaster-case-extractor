"""核对知危鉴的人工审核回执。只比较当前待导出的材料，不修改原始案例。"""

import hashlib
import json
import re
from dataclasses import dataclass

from case_bundle import DIMENSIONS, MAX_CASES


SCHEMA = "zhiweijian.receipt.v1"
MAX_RECEIPT_BYTES = 64 * 1024
_ORDER = {name: i for i, (name, _) in enumerate(DIMENSIONS)}


def material_id(row):
    """仅用于已通过 build_bundle 校验的行，与知危鉴的规范化和序列化保持一致。"""
    item = {key: row[key].strip() for key in ("title", "source_id", "source_url")}
    item["evidence"] = [
        {"dimension": e["dimension"], "claim": e["claim"].strip(), "quote": e["quote"].strip()}
        for e in sorted(row["evidence"], key=lambda entry: _ORDER[entry["dimension"]])
    ]
    # 此处必须保留 json.dumps 默认的 ASCII 转义和分隔空格，不能对下载文件直接求摘要。
    return hashlib.sha256(json.dumps(item, sort_keys=True).encode("utf-8")).hexdigest()


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复字段")
    return result


def read_receipt(raw):
    """整份回执校验通过后再返回状态，不接受重复字段或重复材料编号。"""
    if len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError("审核回执不能超过 64 KiB。")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ValueError("请使用 UTF-8 JSON 回执，检查格式、嵌套深度和重复字段。") from exc
    if not isinstance(data, dict) or set(data) != {"schema", "entries"} or data["schema"] != SCHEMA:
        raise ValueError("请选择知危鉴导出的审核回执（zhiweijian.receipt.v1），不要上传案例包或工作区备份。")
    entries = data["entries"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_CASES:
        raise ValueError(f"每份回执应有 1 至 {MAX_CASES} 条记录。")
    states = {}
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or set(entry) != {"material_id", "state"}:
            raise ValueError(f"回执第 {i} 条的字段不符合要求。")
        key, state = entry["material_id"], entry["state"]
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            raise ValueError(f"回执第 {i} 条的材料编号格式无效。")
        if state not in ("linked", "pending"):
            raise ValueError(f"回执第 {i} 条的关联状态无效。")
        if key in states:
            raise ValueError(f"回执第 {i} 条的材料编号重复。")
        states[key] = state
    return states


@dataclass(frozen=True)
class ReceiptCheck:
    linked: tuple[int, ...]
    pending: tuple[int, ...]
    missing: tuple[int, ...]
    extra: tuple[int, ...]


def check_receipt(rows, raw):
    """前三类按当前待导出包编号，多余项按回执编号。均从 1 开始。"""
    states = read_receipt(raw)
    keys = [material_id(row) for row in rows]
    groups = {"linked": [], "pending": [], "missing": []}
    for i, key in enumerate(keys, 1):
        groups[states.get(key, "missing")].append(i)
    current = set(keys)
    return ReceiptCheck(
        tuple(groups["linked"]), tuple(groups["pending"]), tuple(groups["missing"]),
        tuple(i for i, key in enumerate(states, 1) if key not in current),
    )
