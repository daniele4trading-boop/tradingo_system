"""Parser ``gold_club`` (GOLD CLUB ITALY VIP). Messaggi reali da
``docs/fixtures/goldclub_history.jsonl`` (numero = message id)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import tradingo_bridge as tb
from bridge_core import apply_lot_rules, validate_signal

ROOT = Path(__file__).resolve().parents[1]
CH = {
    "id": "CH_GOLDCLUB",
    "magic_base": 20000,
    "execution": {"fixed_lot_single": 0.01, "fixed_lot_per_tp": 0.01, "tp_levels_expected": 3},
}
T0 = 1_796_000_000.0


@pytest.fixture(autouse=True)
def _reset():
    tb.gc_reset_state()
    yield
    tb.gc_reset_state()


def _p(text, at=0.0, **kw):
    kw.setdefault("msg_ts", T0 + at)
    return tb.parser_gold_club(text, CH, None, now=T0 + at, **kw)


def _valid(sig):
    sig = apply_lot_rules(dict(sig), CH)
    ok, why = validate_signal(sig)
    assert ok, why
    return sig


GOLD_716 = "XAUUSD BUY NOW 3575 \n\nTP1 3580 \nTP2 3585 \nTP3 3591 \n\nSL 3564"


def test_gold_setup_three_tp():
    s = _p(GOLD_716, msg_id=716)
    assert (s["action"], s["direction"], s["symbol"]) == ("OPEN", "BUY", "XAUUSD")
    assert (s["entry"], s["tp_levels"], s["sl"], s["magic_base"]) == (3575, [3580, 3585, 3591], 3564, 20000)
    assert s["allow_stack"] is True
    v = _valid(s)
    assert (v["trades"], v["fixed_lot"]) == (3, 0.01)


def test_gold_variants_tp4_open_question_sl_dash_and_unnumbered_tp():
    s = _p("XAUUSD BUY 3650 \n\nTP1 3655 \nTP2 3659 \nTP3 3665 \nTP4 OPEN \n\n?SL 3638", msg_id=756)
    assert (s["tp_levels"], s["runner_legs"], s["sl"]) == ([3655, 3659, 3665], 1, 3638)
    s = _p("XAUUSD BUY NOW 4115\n\nTP 4130\nTP 4140\nTP 4150 \n\nSL 4108", msg_id=1)
    assert (s["entry"], s["tp_levels"], s["sl"]) == (4115, [4130, 4140, 4150], 4108)
    s = _p("XAUUSD SELL NOW 4170\n\nTP1 41 65\nTP2 41 60\n\nSL — 4182", msg_id=2)
    assert (s["tp_levels"], s["sl"]) == ([4165, 4160], 4182)
    s = _p("XAUUSD SELL NOW 4040\n\nTP1 4035\nTP2 4030\n\nSTOP LOSS 4052", msg_id=3)
    assert s["sl"] == 4052


def test_forex_setups():
    s = _p("USDCAD SELL 1.42490 \n\nTP1 1.42377 \nTP2 1.42263 \n\nSL 1.42613 \n\n 📊setup di rimbalzo su resistenza", msg_id=782)
    assert (s["symbol"], s["direction"], s["entry"], s["tp_levels"], s["sl"]) == (
        "USDCAD", "SELL", 1.4249, [1.42377, 1.42263], 1.42613)
    _valid(s)
    s = _p("EURUSD SELL 1.08001 \n\nSL 1.08187 \nTP 1.07599 \n\n 📊setup di continuazione", msg_id=849)
    assert (s["tp_levels"], s["sl"]) == ([1.07599], 1.08187)
    s = _p("USDJPY BUY 160.932 \n\nTP1 161.205 \nTP2 161.481 \n\nSL 160.657", msg_id=786)
    assert s["entry"] == 160.932 and s["tp_levels"] == [161.205, 161.481]


def test_incoherent_and_incomplete_setups_discarded():
    # 816: SL uguale all'entry; 774: refuso sul prezzo di ingresso (SL sopra entry su BUY)
    assert _p("USDJPY SELL 160.859 \n\nTP1 160.661 \nTP2 160.463 \n\nSL 160.859", msg_id=816) is None
    assert _p("XAUUSD BUY NOW 3599 \n\nTP1 3619 \nTP2 3624 \nTP3 3631 \n\nSL 3603", msg_id=774) is None
    assert _p("Era a 3609 prezzo di ingresso", at=12 * 60) is None   # troppo tardi: nessuna apertura
    tb.gc_reset_state()
    assert _p("XAUUSD BUY NOW 3599 \n\nTP1 3619 \nTP2 3624 \nTP3 3631 \n\nSL 3603", msg_id=774) is None
    s = _p("Era a 3609 prezzo di ingresso", at=120)
    assert (s["action"], s["entry"], s["sl"]) == ("OPEN", 3609, 3603)
    # 75: BUY NOW senza prezzo
    assert _p("XAUUSD BUY NOW \n\nTP1 4195 \nTP2  4206\nTP3  open\n\nSL — 4160", msg_id=75) is None


def test_split_setup_over_several_messages():
    assert _p("XAUUSD SELL NOW 3996", msg_id=496) is None
    assert _p("Tp1 3991", at=10) is None
    assert _p("Tp2 3987", at=40) is None
    s = _p("SL 4004", at=60)
    assert (s["action"], s["entry"], s["tp_levels"], s["sl"]) == ("OPEN", 3996, [3991, 3987], 4004)
    tb.gc_reset_state()
    assert _p("XAUUSD SELL NOW 4010 \n\nTP1 4005 \nTP2 4000 \nTP3 3995 \n\nSl", msg_id=491) is None
    s = _p("4020", at=5)
    assert (s["tp_levels"], s["sl"]) == ([4005, 4000, 3995], 4020)


def test_split_setup_expires():
    assert _p("XAUUSD SELL NOW 3996", msg_id=496) is None
    assert _p("SL 4004 \nTp1 3991", at=6 * 60) is None


def test_edit_of_open_setup_updates_levels_only():
    t = "XAUUSD SELL NOW 3989\n\nTP1 3984\nTP2 3979\nTP3 3972\n\nSL 4002"
    assert _p(t, msg_id=357)["action"] == "OPEN"
    assert _p(t, at=60, msg_id=357, is_edit=True) is None
    s = _p(t.replace("4002", "4004"), at=90, msg_id=357, is_edit=True)
    assert (s["action"], s["levels_only"], s["sl"]) == ("UPDATE_OPEN", True, 4004)
    _valid(s)


def test_edit_of_unknown_setup_opens_only_if_recent():
    t = GOLD_716
    assert _p(t, at=3 * 3600, msg_id=9, is_edit=True, msg_ts=T0) is None      # dopo restart
    assert _p(t, at=120, msg_id=10, is_edit=True, msg_ts=T0)["action"] == "OPEN"  # naked -> completo


def test_correction_messages():
    _p("XAUUSD SELL NOW 3976\n\nTP1 3975\nTP2 3969\nTP3 3964\nTP4 3960\n\nSL 3989", msg_id=348)
    s = _p("Editato \nTp1 3971 \nTp2 3967", at=120)
    assert (s["action"], s["tp_levels"], s["sl"]) == ("UPDATE_OPEN", [3971, 3967, 3964, 3960], 3989)
    s = _p("SL 3992 editato", at=200)
    assert s["sl"] == 3992
    s = _p("Stop loss editato a 3990", at=300)
    assert s["sl"] == 3990
    _p("USDJPY SELL 160.959 \n\nTP1 160.661 \nTP2 160.463 \n\nSL 161.100", msg_id=816)
    s = _p("USDJPY modifichiamo il target finale al prezzo di 159.955", at=400)
    assert (s["symbol"], s["tp_levels"]) == ("USDJPY", [160.661, 159.955])


def test_management_be_and_close():
    _p(GOLD_716, msg_id=716)
    assert _p("BE RAGAZZI 🚨🚨", at=600)["action"] == "CHECK_AND_BE"
    assert _p("TP2 HIT💸💰🔥 BE RAGAZZI 🚨", at=600)["action"] == "CHECK_AND_BE"
    s = _valid(_p("Mettete a BE🔥🚨", at=600))
    assert (s["symbol"], s["be_price"]) == ("XAUUSD", 3575)
    # Daniele 05/12: i BE consigliati / "per chi vuole" si eseguono sempre.
    for t in ("Be per chi vuole 🚨", "Chi vuole può mettere a BE🚨", "TP2 HIT🔥🔥 BE PER CHI VUOLE",
              "Chi non vuole rischiare può mettere e BE🔥🚨",
              "A breve news ad alto impatto , consigliamo a chi non l ha fatto di mettere a BE 🚨🚨",
              "Se non volete rischiare mettete a be se avete trade aperti"):
        s = _valid(_p(t, at=650))
        assert (s["action"], s["symbol"], s["be_price"]) == ("CHECK_AND_BE", "XAUUSD", 3575), t
    for t in ("Ragazzi prezzo quasi a BE", "Ragazzi su questa posizione siamo ancora sul BE",
              "Chi vuole può chiudere", "CHI NON VUOLE RISCHIARE CHIUDA ORA🚨🚨",
              "TP1 HIT 50 PIPS🔥🔥🔥", "Stoppati ragazzi", "SL preso ❌",
              "Chiudiamo comunque abbondantemente in profitto dopo \n I 600 pips🔥💪🏽",
              "Buongiorno ragazzi 💪🏽", "A breve altro setup💪🏽"):
        assert _p(t, at=700) is None, t
    assert _p("CHIUDETE TUTTO 🚨💰🔥", at=800)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Ragazzi chiudete adesso per chi non ha chiuso prima a TP1 🚨", at=800)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Ragazzi per chi fosse entrato chiudere ora a metà stop perché non ci è piaciuta reazione 🚨",
              at=800)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("BE RAGAZZI", at=13 * 3600) is None   # nessun setup recente


def test_forex_reply_management():
    _p("USDJPY BUY 160.932 \n\nTP1 161.205 \nTP2 161.481 \n\nSL 160.657", msg_id=786)
    _p("XAUUSD BUY NOW 3624 \n\nTP1 3629 \nTP2 3634 \nTP3 3641 \n\nSL 3613", at=60, msg_id=788)
    s = _p("USDJPY \nTP1 raggiunto \n\nspostiamo lo stop loss al prezzo di ingresso oppure chiusura "
           "totale della posizione se soddisfatti del profitto generato ✅", at=600, reply_to=786)
    assert (s["action"], s["symbol"], s["be_price"], s["be_symbol_only"]) == (
        "CHECK_AND_BE", "USDJPY", 160.932, True)
    s = _p("Per chi vuole su xau può mettere a BE🚨", at=700)
    assert (s["action"], s["symbol"], s["be_price"]) == ("CHECK_AND_BE", "XAUUSD", 3624)


def test_multi_symbol_close_and_be():
    _p("USDJPY SELL 160.959 \n\nTP1 160.661 \nTP2 160.463 \n\nSL 161.100", msg_id=816)
    _p("USDCAD BUY 1.42704 \n\nTP1 1.42944 \nTP2 1.43184 \n\nSL 1.42464", at=60, msg_id=831)
    _p(GOLD_716, at=120, msg_id=850)
    s = _valid(_p("USDJPY e USDCAD \nchiusura totale se siete ancora dentro \n\nmercati forex completamente fermi",
                  at=900))
    assert (s["action"], s["symbols"]) == ("CLOSE_ALL_SYMBOL", "USDJPY,USDCAD")
    s = _valid(_p("USDJPY e USDCAD mettete a BE", at=950))
    assert (s["action"], s["symbols"], s["be_symbol_only"]) == ("CHECK_AND_BE", "USDJPY,USDCAD", True)
    assert "be_price" not in s
    s = _valid(_p("Se non volete rischiare mettete a be se avete trade aperti", at=1000))
    assert s["symbols"] == "XAUUSD,USDCAD,USDJPY"
    assert _p("CHIUDETE TUTTO", at=1100)["symbols"] == "XAUUSD,USDCAD,USDJPY"


def test_selective_close_uses_ivan_logic():
    _p(GOLD_716, msg_id=716)
    _p("XAUUSD BUY NOW 3580 \n\nTP1 3585 \nTP2 3590 \nTP3 3596 \n\nSL 3569", at=300, msg_id=720)
    s = _valid(_p("Chiudete le entry peggiori ragazzi", at=600))
    assert (s["action"], s["keep"], s["symbol"]) == ("CLOSE_SELECTIVE", "BEST", "XAUUSD")
    assert _p("CHIUDETE TUTTO", at=650)["action"] == "CLOSE_ALL_SYMBOL"
    s = _valid(_p("Mettiamo a BE le entrate più brutte", at=700))
    assert (s["action"], s["scope"]) == ("CHECK_AND_BE", "WORST")
    s = _valid(_p("chiudiamo la re-entry", at=750))
    assert (s["action"], s["keep"]) == ("CLOSE_SELECTIVE", "ALL_BUT_NEWEST")
    assert _p("Non chiudiamo la re-entry, lasciamo correre", at=800) is None
    s = _valid(_p("Chiudete a BE le entry più alte", at=850))
    assert s["action"] == "CHECK_AND_BE"
    assert _p("Chiudete ora a BE o quasi", at=900)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Chiudete a BE ora", at=910)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Chiudete a break even o quasi", at=920)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Chiudete a BE\nOra lasciate correre", at=930)["action"] == "CHECK_AND_BE"
    assert _p("Chiudete a BE ora solo le entrate più brutte", at=940) is None
    assert _p("Chiudete a BE\no quasi", at=945)["action"] == "CLOSE_ALL_SYMBOL"
    s = _p("Chiudete ora a BE o quasi, anche le entrate più brutte", at=948)
    assert s["action"] == "CLOSE_ALL_SYMBOL"
    s = _valid(_p("Chiudete a BE le entry più alte. Ora lasciate correre le altre", at=950))
    assert s["action"] == "CHECK_AND_BE"


def test_selective_management_on_several_symbols_is_ignored():
    _p("USDJPY SELL 160.959 \n\nTP1 160.661 \nTP2 160.463 \n\nSL 161.100", msg_id=816)
    _p("USDCAD BUY 1.42704 \n\nTP1 1.42944 \nTP2 1.43184 \n\nSL 1.42464", at=60, msg_id=831)
    assert _p("USDJPY e USDCAD chiudete le entry peggiori", at=600) is None
    assert _p("USDJPY e USDCAD mettiamo a BE le entrate più brutte", at=650) is None


def test_reply_to_unknown_or_rejected_setup_never_targets_last_trade():
    _p(GOLD_716, msg_id=716)
    assert _p("USDJPY SELL 160.859 \n\nTP1 160.661 \nTP2 160.463 \n\nSL 160.859", at=60, msg_id=816) is None
    assert _p("Be ragazzi", at=600, reply_to=816) is None
    assert _p("CHIUDETE TUTTO", at=600, reply_to=816) is None
    assert _p("Editato \nTp1 3581", at=600, reply_to=999) is None
    assert _p("Be ragazzi", at=600, reply_to=716)["symbol"] == "XAUUSD"


def test_forex_correction_uses_target_symbol_prices():
    _p(GOLD_716, msg_id=716)
    _p("USDJPY BUY 160.932 \n\nTP1 161.205 \nTP2 161.481 \n\nSL 160.657", at=60, msg_id=786)
    s = _p("SL 160.700 editato", at=120, reply_to=786)
    assert (s["action"], s["symbol"], s["sl"]) == ("UPDATE_OPEN", "USDJPY", 160.7)
    s = _p("USDJPY SL 160.750 editato", at=180)
    assert (s["symbol"], s["sl"]) == ("USDJPY", 160.75)


def test_open_setups_survive_restart(bridge_state):
    t = "XAUUSD SELL NOW 3989\n\nTP1 3984\nTP2 3979\nTP3 3972\n\nSL 4002"
    assert tb.parser_gold_club(t, CH, bridge_state, msg_id=357, msg_ts=T0, now=T0)["action"] == "OPEN"
    tb.gc_reset_state()                      # restart del bridge
    reloaded = type(bridge_state)(bridge_state.state_file)
    s = tb.parser_gold_club(t.replace("4002", "4004"), CH, reloaded, msg_id=357,
                            is_edit=True, msg_ts=T0, now=T0 + 120)
    assert (s["action"], s["sl"]) == ("UPDATE_OPEN", 4004)
    tb.gc_forget_signal(CH, 357, reloaded)
    assert "CH_GOLDCLUB|357" not in type(bridge_state)(bridge_state.state_file).gc_trades


def test_pending_setup_not_completed_by_reply_to_other_setup():
    _p("USDCAD BUY 1.42651 \n\nTP1 1.42867 \nTP2 1.43000 \n\nSL 1.42510", msg_id=787)
    assert _p("USDCHF BUY 0.84823", at=30, msg_id=790) is None          # pending, senza livelli
    s = _p("SL 1.42550 editato", at=60, reply_to=787)
    assert (s["action"], s["symbol"], s["sl"]) == ("UPDATE_OPEN", "USDCAD", 1.4255)
    assert _p("USDCAD SL 1.42560 editato", at=90)["symbol"] == "USDCAD"


def test_expired_saved_setups_are_not_reloaded(bridge_state):
    tb.parser_gold_club(GOLD_716, CH, bridge_state, msg_id=716, msg_ts=T0, now=T0)
    tb.gc_reset_state()
    later = T0 + tb.GC_STATE_TTL_SEC + 60
    reloaded = type(bridge_state)(bridge_state.state_file)
    assert tb.parser_gold_club("CHIUDETE TUTTO", CH, reloaded, reply_to=716, now=later) is None
    assert tb.parser_gold_club("BE RAGAZZI", CH, reloaded, now=later) is None


def test_replay_full_history_is_consistent():
    sys.path.insert(0, str(ROOT / "tools"))
    import goldclub_replay as gr

    rows = [json.loads(x) for x in (ROOT / "docs/fixtures/goldclub_history.jsonl").read_text(encoding="utf-8").splitlines()]
    rows.sort(key=lambda r: r["date"])
    res = gr.replay(rows, gr._channel_cfg())
    assert len(res) == len(rows)
    assert not [r for r in res if r["outcome"] == "SCARTATO_VALIDAZIONE"]
    week = [r for r in res if "2026-11-28" <= r["date"][:10] <= "2026-12-04"]
    assert sum(r["action"] == "OPEN" for r in week) == 24
    assert sum(r["action"] == "OPEN" for r in res) >= 155


def test_config_example_goldclub(channel_configs, tg_root):
    ch = channel_configs["CH_GOLDCLUB"]
    assert (ch["parser"], ch["telegram_id"], ch["signal_file"]) == ("gold_club", -1004374612489, "signal_ch_goldclub.json")
    bases = [c["magic_base"] for c in channel_configs.values()]
    assert bases.count(20000) == 1 and ch["magic_base"] % 1000 == 0
    assert "gold_club" in tb.PARSERS
    cfg = json.loads((tg_root / "tradingo_config.example.json").read_text(encoding="utf-8"))
    fpg = next(i for i in cfg["mt5_instances"] if i["name"] == "Gamehosting_FPG_MT5")
    assert fpg["enabled"] is False
