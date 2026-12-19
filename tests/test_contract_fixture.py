"""ControlDeck 側の約束の写し（backend/tests/fixtures/node_agent_contract.json）が、このリポジトリの見本（tests/contract_examples.json）と同じ中身かを確かめる試験。

目的: 約束の見本が 2 つのリポジトリで食い違うのを止める（片方だけ直すと ControlDeck の試験は通るのに実機の代理とずれる）。
根拠: 2026-12-19 利用者の依頼（代理を ControlDeck から別のリポジトリへ移した。約束は両方で守る）。ControlDeck 側は fixture だけで完結する試験にしてある。
ControlDeck の checkout の場所は環境変数 CONTROLDECK_REPO（未指定なら /data1tb/ControlDeck の下の既知の場所）。見つからなければ飛ばす。_note は比べない。
"""
import json
import os
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REL = Path("backend") / "tests" / "fixtures" / "node_agent_contract.json"


def _candidates():
    env = os.environ.get("CONTROLDECK_REPO")
    if env:
        yield Path(env) / REL
    base = Path("/data1tb/ControlDeck")
    if base.is_dir():
        for sub in ("app-latest", "app-strata", "wt-node-ops"):
            yield base / sub / REL


def _find():
    return next((p for p in _candidates() if p.is_file()), None)


class FixtureSyncTests(unittest.TestCase):
    def test_controldeck_fixture_matches_examples(self):
        """目的: ControlDeck の写しとこの見本が、_note を除いて同じ。根拠: 2026-12-19 約束の食い違いを止める。"""
        other = _find()
        if other is None:
            self.skipTest("ControlDeck の checkout が見つからない（CONTROLDECK_REPO で指す）")
        mine = json.loads((HERE / "contract_examples.json").read_text(encoding="utf-8"))
        theirs = json.loads(other.read_text(encoding="utf-8"))
        mine.pop("_note", None)
        theirs.pop("_note", None)
        self.assertEqual(mine, theirs, f"{other} と中身が違う。約束を変えたら両方を組で直す")


if __name__ == "__main__":
    unittest.main()
