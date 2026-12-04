from __future__ import annotations

import bridge_core
import tradingo_bridge as tb

GOLD = {"id": "CH_HYBRIDGOLD", "magic_base": 15000}
FX = {"id": "CH_HYBRIDFX", "magic_base": 16000}


def _p(text, ch=GOLD, **kw):
    return tb.parser_hybrid(text, ch, None, **kw)


def test_gold_open_tp3_open_is_runner():
    s = _p("▲ Buy xauusd.pro 4124\n\nSl: 4119 (50 pips)\n\nTp1: 4129\nTp2: 4134\nTp3: open", msg_id=6977)
    assert s["action"] == "OPEN" and s["direction"] == "BUY" and s["symbol"] == "XAUUSD"
    assert (s["entry"], s["sl"], s["tp_levels"], s["magic_base"]) == (4124, 4119, [4129, 4134], 15000)


def test_gold_open_low_risk_with_anticipo_note():
    s = _p("Low Risk\n\n▼ Sell xauusd.pro 4170\n\nSl: 4178 (80 pips)\n\nTp1: 4160\nTp2: 4150\nTp3: open", msg_id=6965)
    assert (s["direction"], s["entry"], s["sl"], s["tp_levels"]) == ("SELL", 4170, 4178, [4160, 4150])
    s = _p("▲ Buy xauusd.pro 4138\n\nSl: 4128 (100 pips)\n\nTp1: 4148 — possibile anticipo area 4145\nTp2: 4158\nTp3: open")
    assert s["tp_levels"] == [4148, 4158]


def test_forex_open_sl_after_tps():
    s = _p("🟢BUY CHFJPY 190.128\n\nTP1 190.760\nTP2 191.420\nTP3 open\n\nSL 189.500 (63 pips)", FX, msg_id=3064)
    assert (s["symbol"], s["entry"], s["sl"], s["tp_levels"]) == ("CHFJPY", 190.128, 189.5, [190.76, 191.42])
    s = _p("🔴SELL USDCAD 1.42579\n\nTP1 1.42210\nTP2 1.41850\nTP3 open \n\nSL 1.42951 (37 pips)", FX, msg_id=3058)
    assert s["direction"] == "SELL" and s["sl"] == 1.42951


def test_replies_follow_reply_to_not_last_signal():
    _p("🔴SELL AUDCHF 0.58150\n\nTP1 0.57700\nTP2 0.57300\nTP3 open\n\nSL 0.58570 (44 pips)", FX, msg_id=3043)
    _p("🟢BUY USDJPY 158.160\n\nTP1 159.000\nTP2 open\nTP3 open\n\nSL 157.300 (85 pips)", FX, msg_id=3045)
    s = _p("Noi anticipiamo il tp1 qui 🔥", FX, reply_to=3043)
    assert (s["action"], s["symbol"], s["direction"]) == ("CLOSE_ALL_SYMBOL", "AUDCHF", "SELL")
    assert _p("Stoploss preso", FX, reply_to=3045)["action"] == "CHECK_AND_CLOSE"
    assert _p("Noi chiudiamo ora la posizione a 2.3R 🔥", FX, reply_to=3043)["action"] == "CLOSE_ALL_SYMBOL"
    assert _p("Break even preso", FX, reply_to=3043)["action"] == "CHECK_AND_BE"


def test_info_and_analysis_messages_ignored():
    _p("▲ Buy xauusd.pro 4122\nSl: 4112 (100 pips)\nTp1: 4132 Tp2: 4142 Tp3: open", msg_id=6971)
    for t in ("Tp 2 preso 🔥🔥", "Tp 1 effettivo preso 🔥", "Bella reazione 👀", "Attenzione alla volatilità"):
        assert _p(t, reply_to=6971) is None
    assert _p("📊 Aggiornamento operativo\n\nAbbiamo individuato un livello BUY a 4.104, che rispetta il nostro modello.") is None
    assert _p("☀️ Buongiorno a tutti!\n\n🟡 XAUUSD: 4.187–4.191\n🔵 CADCHF: 0.58700") is None
    assert _p("📊 Chiusura della giornata\n\nChiudiamo qui la giornata.", reply_to=6971) is None


def test_edit_of_known_signal_does_not_reopen():
    t = "▲ Buy xauusd.pro 4124\nSl: 4119\nTp1: 4129"
    assert _p(t, msg_id=1)["action"] == "OPEN"
    assert _p(t, msg_id=1, is_edit=True) is None


def test_sl_moves_and_false_closes():
    _p("🟢BUY EURUSD 1.16300\nTP1 1.16700\nTP2 open\nSL 1.16000 (30 pips)", FX, msg_id=50)
    s = _p("Portiamo lo Stoploss a 1.16514 così da avere un rischio praticamente a 0", FX, reply_to=50)
    assert (s["action"], s["new_sl"], s["symbol"]) == ("UPDATE_SL", 1.16514, "EURUSD")
    assert _p("Noi spostiamo lo stop loss a Break even (punto di entrata)", FX, reply_to=50)["action"] == "CHECK_AND_BE"
    assert _p("Abbiamo corretto lo Stoploss", FX, reply_to=50) is None
    assert _p("Stoploss", FX, reply_to=50)["action"] == "CHECK_AND_CLOSE"
    assert _p("Il nostro setup é andato in stop loss.", FX, reply_to=50)["action"] == "CHECK_AND_CLOSE"
    for t in ("Setup filtrato stop loss evitato 🔥",
              "Noi chiudiamo parte dell’operazione ora, e manteniamo come ultimo tp : 3385",
              "Siamo a 5 pips da take profit 1, per chi vuole può chiuderlo qui 🫶"):
        assert _p(t, FX, reply_to=50) is None, t
    assert _p("Noi chiudiamo qui a Tp 3 🤝", FX, reply_to=50)["action"] == "CLOSE_ALL_SYMBOL"


def test_sl_far_from_entry_ignored():
    _p("Buy ltcusd 55.20\nSl: 54.00\nTp1: 57.00", msg_id=60)
    assert _p("Come potete notare il nostro stop loss è di 1.24 euro", reply_to=60) is None


def test_rejected_open_forgotten_so_corrective_edit_opens():
    # 27/10: entry 0.73675 (refuso), TP incoerenti → scartato dal bridge; EDIT 11 s dopo con 0.83675
    s = _p("Low Risk\n\n🔴SELL EURGBP 0.73675\n\nTP1 0.83320\nTP2 0.82970\nTP3 open\n\nSL 0.84035", FX, msg_id=3300)
    assert s["action"] == "OPEN"
    assert _p("Low Risk\n\n🔴SELL EURGBP 0.83675\n\nTP1 0.83320\nTP2 0.82970\nTP3 open\n\nSL 0.84035",
              FX, msg_id=3300, is_edit=True) is None
    tb.hybrid_forget_signal(FX, 3300)
    s = _p("Low Risk\n\n🔴SELL EURGBP 0.83675\n\nTP1 0.83320\nTP2 0.82970\nTP3 open\n\nSL 0.84035",
           FX, msg_id=3300, is_edit=True)
    assert s["action"] == "OPEN" and s["entry"] == 0.83675
    assert tb.coerce_edit_open_to_update(s, True)["action"] == "UPDATE_OPEN"
    assert _p("Stoploss preso", FX, reply_to=3300)["action"] == "CHECK_AND_CLOSE"


def test_tp3_open_adds_runner_leg_with_same_sl():
    s = _p("▲ Buy xauusd.pro 3892\nSl: 3882\nTp1: 3902\nTp2: 3912\nTp3: open", msg_id=7101)
    assert (s["tp_levels"], s["runner_legs"], s["sl"]) == ([3902, 3912], 1, 3882)
    import bridge_core
    ch = {**GOLD, "execution": {"fixed_lot_single": 0.01, "fixed_lot_per_tp": 0.01}}
    bridge_core.apply_lot_rules(s, ch)
    assert (s["trades"], s["fixed_lot"]) == (3, 0.01)
    s = _p("▼ Sell xauusd.pro 4042\nSl: 4058\nTp1: 4037\nTp2: 4030\nTp3: 4022", msg_id=7102)
    assert (s["tp_levels"], s["runner_legs"]) == ([4037, 4030, 4022], 0)
    bridge_core.apply_lot_rules(s, ch)
    assert s["trades"] == 3


def test_edit_of_open_signal_updates_sl_and_tp():
    # 4/11: SL corretto da 4058 a 4052 modificando il messaggio del segnale
    t = "Low Risk\n\n▼ Sell xauusd.pro 4042\n\nSl: {sl}\n\nTp1: 4037\nTp2: {tp2}\nTp3: 4022"
    assert _p(t.format(sl=4058, tp2=4030), msg_id=7201)["action"] == "OPEN"
    s = _p(t.format(sl=4052, tp2=4030), msg_id=7201, is_edit=True)
    assert (s["action"], s["levels_only"], s["sl"], s["tp_levels"]) == ("UPDATE_OPEN", True, 4052, [4037, 4030, 4022])
    assert _p(t.format(sl=4052, tp2=4030), msg_id=7201, is_edit=True) is None
    s = _p(t.format(sl=4052, tp2=4028), msg_id=7201, is_edit=True)
    assert (s["action"], s["tp_levels"]) == ("UPDATE_OPEN", [4037, 4028, 4022])
    assert tb.coerce_edit_open_to_update(s, True)["levels_only"] is True


def test_edit_changing_direction_of_open_signal_ignored():
    assert _p("▲ Buy xauusd.pro 3929\nSl: 3919\nTp1: 3939", msg_id=7301)["action"] == "OPEN"
    assert _p("▼ Sell xauusd.pro 3928\nSl: 3938\nTp1: 3918", msg_id=7301, is_edit=True) is None


FX_LEG = {**FX, "hybrid": {"anticipate_tp": "close_leg"}}


def test_low_risk_in_setup_halves_lot():
    s = _p("Low risk\n\n▲ Buy xauusd.pro 4120\n\nSl: 4110 (100 pips)\n\nTp1: 4127\nTp2: 4140\nTp3: open", msg_id=7148)
    assert (s["action"], s["lot_factor"]) == ("OPEN", 0.5)
    import bridge_core
    bridge_core.apply_lot_rules(s, {**GOLD, "execution": {"fixed_lot_single": 0.02, "fixed_lot_per_tp": 0.02}})
    assert s["fixed_lot"] == 0.01
    s = _p("Rischio a metà\n🔴SELL EURUSD 1.16000\nTP1 1.15800\nTP2 open\nSL 1.16200", FX, msg_id=3401)
    assert s["lot_factor"] == 0.5
    s = _p("▼ Sell xauusd.pro 3644\n\nSl: 3652 (80 pips)\nRisk 0.01 lot ≈ 8$\n\nTp1: 3636\nTp2: 3628\nTp3: open", msg_id=7258)
    assert "lot_factor" not in s


def test_low_risk_after_setup_reduces_open_legs_once():
    # 17/11: setup 7177, "Low risk" 38 s dopo come messaggio separato
    _p("▼ Sell xauusd.pro 3857\n\nSl: 3864 (70 pips)\n\nTp1: 3850 Tp2: 3843 Tp3: open", msg_id=7177)
    s = _p("Low risk")
    assert (s["action"], s["fraction"], s["symbol"], s["direction"]) == ("REDUCE_RISK", 0.5, "XAUUSD", "SELL")
    assert bridge_core.validate_signal(s)[0]
    assert _p("Low risk") is None
    assert _p("Low risk per chi non ha margine") is None
    s = _p("Low risk\n\n▼ Sell xauusd.pro 4042\nSl: 4058\nTp1: 4037\nTp2: 4030", msg_id=7117)
    assert s["lot_factor"] == 0.5 and _p("Low Risk", reply_to=7117) is None


def test_low_risk_long_after_setup_ignored(monkeypatch):
    _p("▼ Sell xauusd.pro 3857\n\nSl: 3864\n\nTp1: 3850", msg_id=7190)
    t0 = tb.time.monotonic()
    monkeypatch.setattr(tb.time, "monotonic", lambda: t0 + tb.HYBRID_HALF_RISK_FOLLOWUP_SEC + 1)
    assert _p("Low risk") is None


def test_cut_stop_to_minus_n_pips_moves_sl():
    # 24/11 Gold: "Noi tagliamo lo stop a -60 ips" (refuso di pips)
    _p("▲ Buy xauusd.pro 3622\n\nSl: 3612 (100 pips)\n\nTp1: 3632\nTp2: 3642\nTp3: open", msg_id=7225)
    for t in ("Noi tagliamo lo stop a -60 ips", "Noi tagliamo lo stop a -60 pips"):
        s = _p(t, reply_to=7225)
        assert (s["action"], s["new_sl"], s["close_if_crossed"]) == ("UPDATE_SL", 3616.0, True), t
    _p("🔴SELL AUDCHF 0.58150\nTP1 0.57700\nTP2 0.57300\nTP3 open\nSL 0.58570 (42 pips)", FX, msg_id=3043)
    s = _p("Tagliamo lo stop loss a -20 pips", FX, reply_to=3043)
    assert (s["action"], s["new_sl"], s["direction"]) == ("UPDATE_SL", 0.5835, "SELL")
    s = _p("Tagliamo lo stop a -0,5R", FX, reply_to=3043)
    assert s["new_sl"] == 0.5836
    _p("🟢BUY USDJPY 158.160\nTP1 159.000\nTP2 open\nSL 157.300 (86 pips)", FX, msg_id=3045)
    assert _p("tagliamo lo stop a -30 pips", FX, reply_to=3045)["new_sl"] == 157.86
    # taglio piu largo dello stop originale: non e un taglio
    assert _p("Noi tagliamo lo stop a -120 pips", reply_to=7225) is None


def test_anticipate_tp_or_stop_closes_whole_setup():
    _p("🔴SELL AUDCHF 0.58150\nTP1 0.57700\nTP2 0.57300\nTP3 open\nSL 0.58570", FX, msg_id=3043)
    for t in ("Noi anticipiamo il tp1 qui🔥", "Noi anticipiamo qui il tp 3 a +2,77R", "Anticipiamo il TP2",
              "Noi anticipiamo ora lo stop loss a -0,6R aspettando il movimento successivo"):
        s = _p(t, FX, reply_to=3043)
        assert (s["action"], s["symbol"], s["direction"]) == ("CLOSE_ALL_SYMBOL", "AUDCHF", "SELL"), t
    s = _p("Noi anticipiamo il tp1 qui🔥", FX_LEG, reply_to=3043)
    assert (s["action"], s["tp_index"]) == ("CHECK_AND_CLOSE_TP", 1)


def test_close_here_messages_close_all():
    _p("▲ Buy xauusd.pro 3892\nSl: 3882\nTp1: 3902\nTp2: 3912\nTp3: open", msg_id=7101)
    for t in ("Noi chiudiamo qui a Tp 3 1:4,2", "Noi chiudiamo il trade qui a -20 pips", "Noi chiudiamo  -20 pip",
              "Noi chiudiamo tutta la posizione a +2,5R", "Noi chiediamo qui a tp3"):
        assert _p(t, reply_to=7101)["action"] == "CLOSE_ALL_SYMBOL", t


def test_tp_milestones_and_stop_before_tp():
    _p("▲ Buy xauusd.pro 3892\nSl: 3882\nTp1: 3902\nTp2: 3912\nTp3: 3922", msg_id=7102)
    for t in ("Tp 1 preso", "Tp1 raggiunto 🔥", "Tp 2 raggiunto", "Tp 3 raggiunto a 1:3R"):
        assert _p(t, reply_to=7102) is None, t
    assert _p("Stop loss preso", reply_to=7102)["action"] == "CHECK_AND_CLOSE"


def test_hypothetical_management_ignored():
    _p("▲ Buy xauusd.pro 3622\nSl: 3612\nTp1: 3632\nTp2: 3642", msg_id=7226)
    for t in ("Rimaniamo in osservazione, senza escludere un possibile taglio anticipato dello stop.",
              "Se il prezzo non reagisce valutiamo di tagliare lo stop a -50 pips",
              "Potremmo anticipare il tp1 se il prezzo rallenta",
              "Per chi vuole può anticipare il TP1 qui",
              "Chi ha margine può comunque tenere la posizione aperta",
              "Setup invalidato siamo interessati ad entrare sell"):
        assert _p(t, reply_to=7226) is None, t


def test_single_typo_tp_dropped_setup_kept():
    # 19/11 USDCHF SELL con TP2 sopra l'entry
    s = _p("🔴SELL USDCHF 0.80274\nTP1 0.79900\nTP2 0.93900\nTP3 open\nSL 0.80650", FX, msg_id=3120)
    assert (s["action"], s["tp_levels"], s["runner_legs"]) == ("OPEN", [0.799], 1)
    assert bridge_core.validate_signal(s)[0]
    # TP assurdamente lontano (cifra in piu)
    s = _p("🟢BUY GBPNZD 2.33400\nTP1 2.400444\nTP2 2.34600\nSL 2.32800", FX, msg_id=3121)
    assert s["tp_levels"] == [2.346]
    # tutti incoerenti: refuso sull'entry, niente ritocchi (il bridge scarta il setup)
    s = _p("🔴SELL EURGBP 0.73675\nTP1 0.83320\nTP2 0.82970\nSL 0.84035", FX, msg_id=3122)
    assert s["tp_levels"] == [0.8332, 0.8297]



def test_forecast_anticipate_not_executed():
    _p("🔴SELL AUDCHF 0.58150\nTP1 0.57700\nTP2 0.57300\nTP3 open\nSL 0.58570", FX, msg_id=3043)
    for t in ("Probabilmente anticipiamo il TP1", "Forse anticipiamo il TP2", "Pensiamo di anticipare lo stop"):
        assert _p(t, FX, reply_to=3043) is None, t


def test_cut_stop_keeps_pip_precision_with_trailing_zeros():
    _p("🔴SELL EURUSD 1.10000\nTP1 1.09500\nTP2 open\nSL 1.10500", FX, msg_id=3050)
    assert _p("Tagliamo lo stop a -20 pips", FX, reply_to=3050)["new_sl"] == 1.102
