"""Controlli statici sull'EA (MetaEditor non gira in CI): contratto Hybrid v2.40."""
from __future__ import annotations

import re
from pathlib import Path

import bridge_core
import tradingo_bridge as tb

EA = (Path(__file__).resolve().parents[1] / "mql5" / "TG_TradinGoEA.mq5").read_text(encoding="utf-8")


def test_version_aligned_with_bridge():
    assert f'#define EA_VERSION "{tb.BRIDGE_VERSION}"' in EA
    assert f'#property version   "{tb.BRIDGE_VERSION}"' in EA


def test_post_tp1_defaults_keep_legacy_behaviour():
    for name in ("InpPostTp1HybridGold", "InpPostTp1HybridFx"):
        assert re.search(rf"input ENUM_POST_TP1_MODE {name}\s*=\s*POST_TP1_LEGACY;", EA), name
    for mode in ("POST_TP1_NONE", "POST_TP1_BE", "POST_TP1_TRAIL_STEP", "POST_TP1_TRAIL_AT"):
        assert mode in EA
    assert "return InpAutoBreakEvenOnTp1 && AutoBeTagEnabled(tag);" in EA
    assert "ProcessPostTpTrail();" in EA


def test_new_actions_dispatched_and_valid():
    assert 'action == "REDUCE_RISK"' in EA and "bool HandleReduceRisk(const string json)" in EA
    assert 'JsonGetBool(json, "close_if_crossed")' in EA
    assert "REDUCE_RISK" in bridge_core.VALID_ACTIONS


def _block(start: str, end: str) -> str:
    i = EA.index(start)
    return EA[i:EA.index(end, i)]


def test_new_blocks_balanced():
    for start, end in (("ENUM_POST_TP1_MODE PostTp1Mode", "void DetectClosedPositions"),
                       ("bool HandleReduceRisk", "bool HandleCheckAndClose"),
                       ("bool HandleUpdateSl", "bool HandleReduceRisk")):
        src = re.sub(r'"(?:\\.|[^"\\])*"', '""', _block(start, end))
        src = re.sub(r"//[^\n]*", "", src)
        assert (src.count("{"), src.count("(")) == (src.count("}"), src.count(")")), start
