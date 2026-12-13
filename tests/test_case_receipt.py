"""与知危鉴交换的合成样例和回执边界，无需联网或安装 Streamlit。"""

import copy
import json
import unittest
from pathlib import Path

from case_bundle import build_bundle
from case_receipt import MAX_RECEIPT_BYTES, SCHEMA, check_receipt, material_id, read_receipt


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "receipt"
CASES = json.loads((EXAMPLES / "cases.json").read_bytes())
RECEIPT = (EXAMPLES / "receipt.json").read_bytes()


def encode(entries):
    return json.dumps({"schema": SCHEMA, "entries": entries}).encode()


def entry(n=1, state="pending"):
    return {"material_id": f"{n:064x}", "state": state}


class ReceiptTests(unittest.TestCase):
    def test_shared_sample_round_trip(self):
        rows = CASES["cases"]
        articles = [{
            "title": row["title"], "id": row["source_id"], "url": row["source_url"],
            "original_text": "\n".join(e["quote"] for e in row["evidence"]),
            "extract": {e["dimension"]: {"内容": e["claim"], "证据片段": e["quote"]}
                        for e in row["evidence"]},
        } for row in rows]
        self.assertEqual(build_bundle(articles), CASES)
        snapshot = copy.deepcopy(rows)
        result = check_receipt(rows, RECEIPT)
        self.assertEqual((result.linked, result.pending, result.missing, result.extra),
                         ((1,), (2,), (3,), (1,)))
        self.assertEqual(rows, snapshot)
        self.assertEqual(check_receipt(rows[::-1], RECEIPT).linked, (3,))
        self.assertEqual(check_receipt(rows[1:], RECEIPT).extra, (1, 3))

    def test_canonical_ids_match_receiver_including_unicode_and_evidence_order(self):
        # 来自知危鉴 case_review.material_id(validate_material(row))，独立于本地实现。
        expected = [
            "9378683cb859af499d440ff331d79f529da3a20cc76b5bd2665e5b4117565f0f",
            "d7f89c043fb7e7054d9dd584eda3db7e62bef9c2bbae6a22187e3bcd3c8e199d",
            "1aca774f64262f9f3d74057dec019100615021ae6a8d37b28a5401ad4a793f4e",
        ]
        self.assertEqual([material_id(row) for row in CASES["cases"]], expected)
        row = copy.deepcopy(CASES["cases"][0])
        row["evidence"].reverse()
        row["title"] += "　"
        row["evidence"][0]["quote"] += "\n"
        self.assertEqual(material_id(dict(reversed(list(row.items())))), expected[0])
        for field in ("title", "source_id", "source_url", "quote", "claim"):
            updated = copy.deepcopy(row)
            target = updated if field in updated else updated["evidence"][0]
            target[field] += "https://example.org/article" if field == "source_url" else "修订"
            self.assertEqual(check_receipt([updated], RECEIPT).missing, (1,))

    def test_record_and_byte_limits(self):
        raw = encode([entry(n) for n in range(50)])
        self.assertEqual(len(read_receipt(raw)), 50)
        self.assertEqual(len(read_receipt(b"\xef\xbb\xbf" + raw)), 50)
        padded = raw.ljust(MAX_RECEIPT_BYTES)
        self.assertEqual(read_receipt(raw), read_receipt(padded))
        for bad in (padded + b" ", encode([entry(n) for n in range(51)]),
                    encode([]), encode({}), b"\xff", b"[" * 5000 + b"]" * 5000):
            with self.assertRaises(ValueError):
                read_receipt(bad)

    def test_invalid_entries_reject_the_entire_receipt(self):
        bad = [None, "text", {}, entry(), entry(1, "linked"), entry(2, "approved"),
               entry(2, []), {**entry(2), "source_url": "https://example.com"}]
        bad.extend({**entry(2), "material_id": key} for key in
                   [1, None, "A" * 64, "f" * 63, "0" * 65, "0" * 64 + "\n", "g" * 64])
        for item in bad:
            with self.subTest(item=item), self.assertRaises(ValueError):
                check_receipt(CASES["cases"], encode([entry(), item]))

    def test_schema_extra_fields_and_duplicate_keys(self):
        valid = encode([entry()])
        for bad in (valid.replace(b"v1", b"v2"), valid.replace(b"{", b'{"note": "test",', 1),
                    valid.replace(b"{", b'{"schema": "other",', 1),
                    valid.replace(b'"state":', b'"state": "linked", "state":'),
                    json.dumps(CASES).encode(), b"null", b"[]", b"{}"):
            with self.assertRaises(ValueError):
                read_receipt(bad)
