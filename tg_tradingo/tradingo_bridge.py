"""
TG TradinGo Bridge - v2.24 (vedi BRIDGE_VERSION)
Sessione Telegram riutilizzata da C:\\TelegramBridge\\telegram_bridge_session.session

CANALI:
  CH1 - ZANNI VIP SIGNALS       (-1003026686847)
  CH2 - SALA GOLD VIP           (-1003302540529)
  CH3 - SALA VIP                (-1002890661441)
  CH4 - SALA STARK              (-1002073368935)
"""

import asyncio
import json
import logging
import math
import os
import re
import sys
import time
import traceback
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

from telethon import TelegramClient, events

import sertorio_zones
from bridge_core import (
    BridgeState,
    ProcessedMessageStore,
    apply_lot_rules,
    atomic_write_text_timed,
    is_unc_path,
    make_signal_id,
    match_break_even_intent,
    match_close_all_intent,
    match_close_price_followup,
    match_move_sl_price,
    match_move_tp_price,
    match_partial_close_intent,
    match_selective_be_intent,
    match_selective_close_intent,
    payload_for_ea,
    resolve_telegram_credentials,
    salvage_incoherent_entry_range,
    validate_signal,
)
from bridge_journal import append_bridge_event, write_heartbeat
from ivan_interpreter import (
    InterpreterConfig,
    IvanInterpreter,
    IvanMessageBuffer,
    build_size_add_signal,
    classify_size,
    describe_signal,
    interpretation_to_signal,
    is_urgent,
)

# ─────────────────────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────────────────────

_BASE_DIR = os.path.dirname(__file__)
CONFIG_FILE = os.environ.get(
    "TRADINGO_CONFIG",
    os.path.join(_BASE_DIR, "tradingo_config.json"),
)

def load_config():
    cfg_path = CONFIG_FILE
    if not os.path.exists(cfg_path):
        example = os.path.join(_BASE_DIR, "tradingo_config.example.json")
        if os.path.exists(example):
            cfg_path = example
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)

CONFIG = load_config()

BRIDGE_VERSION = "2.40"
HEARTBEAT_INTERVAL_SEC = 30
JOURNAL_RETENTION_DAYS = 90

# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

LOG_DIR  = Path(CONFIG["paths"]["logs"])
LOG_DIR.mkdir(parents=True, exist_ok=True)
log_file = LOG_DIR / f"tradingo_{datetime.now().strftime('%Y%m%d')}.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)
log = logging.getLogger("TradinGo")

# ─────────────────────────────────────────────────────────────────────────────
# UTILITY
# ─────────────────────────────────────────────────────────────────────────────

log = logging.getLogger("TradinGo")

SIGNALS_DIR: Path | None = None
STATE_DIR: Path | None = None
BRIDGE_STATE: BridgeState | None = None
PROCESSED_MESSAGES: ProcessedMessageStore | None = None


def _paths() -> tuple[Path, Path]:
    signals = Path(CONFIG["paths"]["signals"])
    state = Path(CONFIG["paths"].get("state", Path(CONFIG["paths"]["base"]) / "state"))
    return signals, state


def _ensure_runtime() -> tuple[BridgeState, ProcessedMessageStore]:
    global SIGNALS_DIR, STATE_DIR, BRIDGE_STATE, PROCESSED_MESSAGES
    if BRIDGE_STATE is None:
        SIGNALS_DIR, STATE_DIR = _paths()
        SIGNALS_DIR.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        BRIDGE_STATE = BridgeState(STATE_DIR / "bridge_state.json")
        PROCESSED_MESSAGES = ProcessedMessageStore(STATE_DIR / "processed_messages.json")
    return BRIDGE_STATE, PROCESSED_MESSAGES

def get_mt5_paths(only=None, exclude=None):
    """Signal dirs of the enabled mt5_instances, optionally filtered by name."""
    only = set(only) if only else None
    exclude = set(exclude or ())
    return [
        i["signals_path"]
        for i in CONFIG.get("mt5_instances", [])
        if i.get("enabled", True)
        and (only is None or i.get("name") in only)
        and i.get("name") not in exclude
    ]

def write_signal(channel_cfg: dict, signal: dict, meta: dict | None = None,
                 only=None, exclude=None):
    signal["timestamp"]    = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    signal["channel_id"]   = channel_cfg["id"]
    signal["channel_name"] = channel_cfg["name"]
    written_targets: list[str] = []
    if meta:
        signal["message_id"]    = meta.get("message_id")
        signal["chat_id"]       = meta.get("chat_id")
        signal["telegram_date"] = meta.get("telegram_date")
        signal["event_type"]    = meta.get("event_type")
        if meta.get("chat_id") is not None and meta.get("message_id") is not None:
            signal["signal_id"] = make_signal_id(
                meta["chat_id"],
                meta["message_id"],
                meta.get("event_type") or "NEW",
            )

    apply_lot_rules(signal, channel_cfg)

    ok, reason = validate_signal(signal)
    if not ok:
        salvaged = salvage_incoherent_entry_range(signal, reason)
        if salvaged:
            log.warning(f"[{channel_cfg['id']}] {salvaged}")
            ok, reason = validate_signal(signal)
    if not ok:
        log.error(f"[{channel_cfg['id']}] Segnale non valido: {reason} | action={signal.get('action')}")
        return False

    payload = json.dumps(payload_for_ea(signal), indent=2)
    # Local disks first; UNC/Tailscale shares last so a hung SMB cannot delay Contabo.
    paths = sorted(
        get_mt5_paths(only, exclude),
        key=lambda p: (1 if is_unc_path(p) else 0, str(p).lower()),
    )
    for mt5_path in paths:
        out_file = Path(mt5_path) / channel_cfg["signal_file"]
        try:
            # Short timeout on UNC so Telethon event loop never freezes for minutes.
            atomic_write_text_timed(
                out_file,
                payload,
                retries=3 if is_unc_path(out_file) else 5,
            )
            written_targets.append(str(out_file))
            log.info(f"[{channel_cfg['id']}] -> {out_file.name} | "
                     f"action={signal.get('action')} symbol={signal.get('symbol','')} "
                     f"dir={signal.get('direction','')} sid={signal.get('signal_id','')}")
        except Exception as e:  # noqa: BLE001
            log.error(f"[{channel_cfg['id']}] Errore scrittura {out_file}: {e}")
            # Keep going: Contabo local must succeed even if Gamehosting share hangs.
            continue
    if meta is not None:
        meta["written_targets"] = written_targets
    if not written_targets:
        log.error(f"[{channel_cfg['id']}] Nessun target mt5_instances scritto")
        return False
    return True


def coerce_edit_open_to_update(signal: dict | None, is_edit: bool) -> dict | None:
    """Avoid MSG+EDIT duplicate OPEN stacking on the EA."""
    if (
        signal
        and is_edit
        and signal.get("action") == "OPEN"
        and not signal.get("allow_stack")
    ):
        signal["action"] = "UPDATE_OPEN"
        log.info(
            f"EDIT OPEN → UPDATE_OPEN (avoid duplicate stack) "
            f"{signal.get('direction')} {signal.get('symbol')}"
        )
    return signal


def pf(s: str | None) -> float | None:
    """Parse float; return None on empty/invalid tokens (never raise)."""
    if s is None:
        return None
    cleaned = re.sub(r"[^\d.]", "", str(s).strip().replace(",", "."))
    if cleaned in ("", ".", "..") or cleaned.count(".") > 1:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _close_signal(
    ch: dict,
    raw: str,
    reference_price: float | None = None,
    *,
    symbol: str | None = "XAUUSD",
) -> dict:
    sig: dict = {
        "action": "CLOSE_ALL_SYMBOL",
        "magic_base": ch["magic_base"],
        "raw_message": raw,
    }
    if symbol:
        sig["symbol"] = symbol
    if reference_price is not None:
        sig["reference_price"] = reference_price
    return sig


def _maybe_close_from_text(
    upper: str,
    ch: dict,
    raw: str,
    state: BridgeState | None = None,
    *,
    symbol: str | None = "XAUUSD",
) -> dict | None:
    """Shared close intent + optional price follow-up (after ignore_pats).

    La chiusura SELETTIVA ha la precedenza: "chiudiamo le entry meno premium"
    deve chiudere solo quelle, non tutto il simbolo.
    """
    keep = match_selective_close_intent(upper)
    if keep:
        if state is not None:
            state.pop_close_price_pending(ch["id"])
        log.info(f"[{ch['id']}] CLOSE_SELECTIVE keep={keep}: {raw[:60]}")
        sig: dict = {
            "action": "CLOSE_SELECTIVE",
            "keep": keep,
            "magic_base": ch["magic_base"],
            "raw_message": raw,
        }
        sig["symbol"] = symbol or "XAUUSD"
        return sig

    matched, ref = match_close_all_intent(upper)
    if matched:
        if state is not None and ref is None:
            state.set_close_price_pending(ch["id"])
        elif state is not None and ref is not None:
            state.pop_close_price_pending(ch["id"])
        log.info(f"[{ch['id']}] CLOSE_ALL_SYMBOL ref={ref}: {raw[:60]}")
        return _close_signal(ch, raw, ref, symbol=symbol)

    if state is not None:
        follow = match_close_price_followup(upper)
        if follow is not None and state.pop_close_price_pending(ch["id"]):
            log.info(f"[{ch['id']}] CLOSE_ALL_SYMBOL follow-up price={follow}: {raw[:60]}")
            return _close_signal(ch, raw, follow, symbol=symbol)
    return None

def normalize_symbol(raw: str) -> str:
    """Rimuove suffisso 'pm', mappa alias (GOLD -> XAUUSD)."""
    s = raw.upper().strip()
    s = re.sub(r"PM$", "", s)
    aliases = {"GOLD": "XAUUSD"}
    return aliases.get(s, s)

def strip_md(text: str) -> str:
    """Rimuove markdown e caratteri invisibili (zero-width spaces, ecc.)."""
    # Rimuove markdown
    text = re.sub(r"[*`_]", " ", text)
    # Rimuove caratteri zero-width e spazi non-breaking invisibili
    text = re.sub("[\u200B\u200C\u200D\u200E\u200F\uFEFF\u00A0\u2060]", " ", text)
    # Normalizza spazi multipli
    text = re.sub(r"  +", " ", text)
    return text


def fold_accents(text: str) -> str:
    """NFKD fold: METÀ → META, useful for Ivan lot-size keywords."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def contains_any(text: str, *words) -> bool:
    t = text.upper()
    return any(w.upper() in t for w in words)


# ─────────────────────────────────────────────────────────────────────────────
# IGNORE PATTERNS (per parser)
# ─────────────────────────────────────────────────────────────────────────────
#
# Un solo registro per parser: usato dai parser stessi e dal journal del bridge
# per etichettare l'outcome come IGNORED_PATTERN invece di UNPARSED.
# Gli ignore sono sempre subordinati al contenuto operativo del messaggio:
# ogni parser controlla prima se il testo contiene un segnale/comando valido.

IGNORE_PATTERNS: dict[str, tuple[str, ...]] = {
    "sala_gold": (
        r"ZOOM\.US", r"SALA\s+APERT", r"FORMAZIONE", r"STASERA\s+FORM",
        r"TP\d*\s+HIT", r"PIPS\s+BREAK",
        r"SL\s+HIT", r"\bSL\s+\d{4}\b",
        r"\bBE\s+HIT\b", r"PAREGGIO\s+(?:PRESO|RAGGIUNTO|FATTO)",
        # comunicazioni broker/promo ricorrenti (arrivano su GOLD e su FOREX)
        r"COMUNICAZIONE\s+IMPORTANTE", r"CONTO\s+FINANZIAT", r"NUOVA\s+DASHBOARD",
        r"TRAMITE\s+QUESTA\s+GUIDA", r"POSSESSORI\s+DI\s+UN\s+CONTO",
        r"BE\s+O\s+TP", r"RICORDO\s+A\s+TUTTI", r"MINUTI\s+E\s+APRIAMO",
        r"ID\s+DE\s+REUNI", r"CODIGO\s+DE\s+ACCESO",
        r"LINK\s+.*LIVE", r"SALA\s+APERTAAAA",
        r"PIPS\s+\d", r"\+\d+\s+PIPS",
    ),
    "sala_vip": (
        r"GIORNALIERO\s+RAPPORTO", r"SETTIMANALE\s+RAPPORTO", r"REPORT\s+SETTIMANALE",
        r"SALA\s+APERT", r"ZOOM\.US", r"FORMAZIONE\s+STRATEG", r"LIVE\s+DI\s+FORMAZIONE",
        r"LEZIONE\s+LIVE", r"VIDEO\s+ANALISI", r"RICORDO\s+A\s+TUTTI",
        r"ENTRATE\s+TUTTI", r"LINK\s+.*LIVE", r"ID\s+DE\s+REUNI",
        r"NEL\s+TRADING\s+NON", r"QUESTI\s+SONO\s+I\s+RISULTATI",
        r"ORDINI\s+ANCORA\s+IN\s+ESECUZIONE",
        r"QUESTO MESSAGGIO NON INCITA",
        r"COMUNICAZIONE\s+IMPORTANTE", r"CONTO\s+FINANZIAT", r"NUOVA\s+DASHBOARD",
        r"TRAMITE\s+QUESTA\s+GUIDA", r"POSSESSORI\s+DI\s+UN\s+CONTO",
    ),
    # ORO: \b evita di ignorare parole contenute (LIVELLO conteneva LIVE) e
    # FORMAZIONE in upper-case (il pattern misto "FORMazione" non matchava mai).
    "sala_oro": (
        r"\bREPORT\b",
        r"BOOO?MM",
        r"\bRAGAZZI\b",
        r"\bPOTREBBE\b",
        r"\bATTENDIAMO\b",
        r"\bDOVREBBE\b",
        r"FORMAZIONE",
        r"\bLIVE\b",
        r"^\d+\s+PIPS?\s*✅\s*$",
    ),
    "sala_stark": (
        r"SPOSTO\s+LO\s+STOP\s+LOSS\s+A",
        r"BREAK\s*EVEN",
        r"TAKE\s+PROFIT\s*\d*\s+PRESO",
        r"TAKE\s+PROFIT\s+PRESO",
        r"STOP\s+LOSS\s+PRESO",
        r"CHIUSA\s+A\s+BREAK",
        r"CI\s+VEDIAMO\b",
        r"WEBINARJAM",
        r"LINK\s+PER\s+PRENOTARE",
        r"COME\s+POTETE\s+CAPIRE",
        r"MINUTI\s+PRIMA",
        r"SI\s+COMINCIA",
        r"ENTRATE\s+TUTTI",
        r"LINK\s+LIVE",
        r"RAGAZZI\s+COME\s+POTETE",
    ),
    "ivan_vip": (
        r"^SL$",
        r"^PECCATO$",
        r"BUONGIORNO",
        r"GTA\s+FRATELLI",
        r"SCREEN\s+DI\s+PROFITTI",
        r"STO\s+(?:SEMPRE\s+)?VALUTANDO",
        r"^PROVIAMO$",
        r"BOOO+MM",
        r"EHEHE",
        r"TP\s*\d+\s+HIT",
        r"BE\s+HIT",
        r"TAKE\s+PROFIT",
        r"GESTIAMO\s+A\s+MERCATO",
        r"SE\s+NON\s+LI\s+PIACE",
        r"PRONTI\s+A\s+CHIUDERE",
        r"VI\s+ERO\s+MANCATO",
        r"CECCHINO",
        r"INIZIO\s+SETTIMANA",
        r"SIAMO\s+IN\s+LIVE",
        r"TIK\s*TOK",
        r"YOUTUBE\.COM",
        r"^HTTPS?://",
    ),
    "ivan_btc": (
        r"^SL\W*$",
        r"^PECCATO$",
        r"BUONGIORNO",
        r"BUONASERA",
        r"SCREEN\s+D",
        r"MANDATEMI",
        r"BOOO+MM",
        r"TP\s*\d+\s+HIT",
        r"BE\s+HIT",
        r"HIT\s+SQUAD",
        r"TAKE\s+PROFIT",
        r"RICARICATE",
        r"RIDEPOSITATE",
        r"PRONTI\s+A\s+CHIUDERE",
        r"SL\s+DOPO\s+TP",
        r"AGGIORNATO\s+SL",
        r"TIK\s*TOK",
        r"YOUTUBE\.COM",
        r"^HTTPS?://",
    ),
}


def matched_ignore_pattern(parser_name: str, upper: str) -> str | None:
    """First ignore pattern matching an already normalised/upper text."""
    for pat in IGNORE_PATTERNS.get(parser_name, ()):
        if re.search(pat, upper):
            return pat
    return None

# ─────────────────────────────────────────────────────────────────────────────
# PARSER CH1 — ZANNI VIP SIGNALS
# ─────────────────────────────────────────────────────────────────────────────
#
# Formato segnale (multiriga):
#   [emoji] BUY/SELL SIMBOLO ENTRY
#   TP1: xxx
#   TP2: xxx
#   TP3: xxx
#   SL:  xxx
#
# Azioni emesse:
#   OPEN              -> nuovo trade
#   CHECK_AND_BE      -> verifica se TP1 raggiunto, se no sposta SL a BE ora
#   CHECK_AND_CLOSE_TP -> verifica se TP N gia' chiuso, se no chiudi ora

def parser_zanni_vip(text: str, ch: dict) -> dict | None:
    raw   = text.strip()
    upper = strip_md(raw).upper()

    # ── 1. BE signal ─────────────────────────────────────────────────────────
    # "TP1 ✅ Spostiamo SL a BE" / "TP1 preso, sposto a BE" / "porto a BE"
    # Anche senza menzione TP1: "porto stop a BE", "sposto a BE", "metto a BE"
    be_with_tp1 = re.search(r"TP\s*1", upper) and contains_any(upper, " BE", "BREAK EVEN", "PAREGGIO")
    # "sposto stop a BE", "portiamo lo stop loss in pareggio", "metto a BE", …
    be_generic  = bool(re.search(
        r"\b(?:SPOST|PORT|METT)(?:O|IAMO|IATE|ATE)\s+"
        r"(?:(?:LO|IL|LA)\s+)?(?:STOP(?:\s+LOSS)?|SL)?\s*"
        r"(?:A|IN)\s+(?:BE|PAREGGIO|BREAK\s*EVEN)\b",
        upper,
    )) or contains_any(upper, "MOVE TO BE", "SET BE")
    if be_with_tp1 or be_generic:
        log.info(f"[CH1] CHECK_AND_BE: {raw[:60]}")
        return {"action": "CHECK_AND_BE", "tp_index": 1, "raw_message": raw}

    # ── 1b. "TP2 preso" / "chiudiamo TP3" → chiudi quel TP ─────────────────
    # IMPORTANTE: questo check viene PRIMA del generico per evitare falsi positivi
    m_tp_preso = re.search(r"TP\s*(\d)\s*(?:PRESO|HIT|DONE|TAKEN|✅)", upper)
    if m_tp_preso:
        tp_n = int(m_tp_preso.group(1))
        log.info(f"[CH1] CHECK_AND_CLOSE_TP{tp_n} (preso): {raw[:60]}")
        return {"action": "CHECK_AND_CLOSE_TP", "tp_index": tp_n, "raw_message": raw}

    # CHIUDO / CHIUDI / CHIUDETE / CHIUDIAMO + "tp N"
    m_cl = re.search(r"(?:CHIUD[OIEA]\w*|CLOSING)\b.*?TP\s*(\d)", upper)
    if m_cl:
        tp_n = int(m_cl.group(1))
        log.info(f"[CH1] CHECK_AND_CLOSE_TP{tp_n}: {raw[:60]}")
        return {"action": "CHECK_AND_CLOSE_TP", "tp_index": tp_n, "raw_message": raw}

    # ── 2a. Chiusura generica (shared recognizer) ────────────────────────────
    if re.search(r"CAMBIO\s+DI\s+TREND", upper):
        log.info(f"[CH1] CLOSE_ALL_SYMBOL (trend): {raw[:60]}")
        return _close_signal(ch, raw, symbol="XAUUSD")
    close_sig = _maybe_close_from_text(upper, ch, raw, symbol="XAUUSD")
    if close_sig:
        return close_sig

    # ── 3. Segnale di apertura ───────────────────────────────────────────────
    # Gestisce sia "BUY XAUUSD 4819" che "EURJPY BUY 186.942"
    # Il punto nel prezzo (186.942) non viene matchato da \w+ quindi
    # usiamo [A-Z]{3,8} per il simbolo e un pattern specifico per il prezzo
    m_dir = re.search(
        r"(?:([A-Z]{3,8})\s+)?(BUY|SELL)\s+(?:([A-Z]{3,8})\s+)?(\d+[.,]\d+|\d{3,})",
        upper
    )
    if not m_dir:
        return None

    sym1, direction, sym2, price_str = m_dir.groups()
    symbol = normalize_symbol(sym1 or sym2 or "")
    if not symbol:
        return None
    entry = pf(price_str)
    if entry is None:
        return None

    tps, sl = [], None
    for line in raw.splitlines():
        lu = strip_md(line).upper().strip()
        m_tp = re.match(r"TP\s*\d\s*[:\s]\s*([\d.,]+)", lu)
        if m_tp:
            v = pf(m_tp.group(1))
            if v is not None:
                tps.append(v)
            continue
        m_sl = re.match(r"SL\s*[:\s]\s*([\d.,]+)", lu)
        if m_sl:
            sl = pf(m_sl.group(1))

    if not tps and sl is None:
        return None

    log.info(f"[CH1] OPEN {direction} {symbol} @ {entry} TP={tps} SL={sl}")
    return {
        "action":       "OPEN",
        "direction":    direction,
        "symbol":       symbol,
        "entry":        entry,
        "tp_levels":    tps,
        "sl":           sl,
        "magic_base":   ch["magic_base"],
        "raw_message":  raw,
    }


# ─────────────────────────────────────────────────────────────────────────────
# PARSER CH2 — SALA GOLD VIP
# ─────────────────────────────────────────────────────────────────────────────
#
# Formato naked (apre subito a mercato):
#   "Gold sell now"  /  "Sell gold now"  /  "Gold buy now"
#
# Formato completo (aggiorna il trade naked appena aperto, oppure standalone):
#   "Sell gold now 4775 - 4780\nSL: 4789\nTp: 4768*\nTp: 4755"
#
# Entry range: [min, max] — EA valuta se il prezzo e' nel range (non usa la media)
# BE: AUTOMATICO nell'EA su TP1 hit — messaggi BE/SL/TP hit ignorati

# ── CH2 GOLD: il canale pubblica in italiano e poi edita in inglese ─────────
# I sinonimi vengono normalizzati verso la forma canonica inglese, così tutta la
# logica esistente (naked → OPEN_NOW, range, SL/TP, dedup) vale per entrambe le
# lingue. Registro additivo: nuove forme si aggiungono, nulla viene rimosso.

GOLD_SELL_WORDS = (
    r"VENDIAMO", r"VENDETE", r"VENDERE", r"VENDIMO", r"VENDI", r"VENDO",
    r"VENDITA", r"SHORTIAMO", r"SHORTA", r"SHORT",
    # spagnolo: il canale traduce lo stesso setup anche in ES
    r"VENDEMOS", r"VENDAN", r"VENDER", r"VENDE", r"VENTA",
)
GOLD_BUY_WORDS = (
    r"COMPRIAMO", r"COMPRATE", r"COMPRARE", r"COMPRA", r"COMPRO",
    r"ACQUISTIAMO", r"ACQUISTATE", r"ACQUISTARE", r"ACQUISTA", r"ACQUISTO",
    r"LONGHIAMO", r"LONG",
    # spagnolo
    r"COMPRAMOS", r"COMPREN", r"COMPRAR", r"COMPRE",
)
GOLD_ASSET_WORDS = (r"ORO", r"GOLD", r"XAUUSD", r"XAU\/USD", r"XAU")
GOLD_NOW_WORDS = (
    r"ADESSO", r"ORA", r"SUBITO", r"IMMEDIATAMENTE", r"A\s+MERCATO",
    r"SUL\s+MERCATO", r"NOW", r"MARKET",
    # spagnolo
    r"AHORA", r"YA", r"AL\s+MERCADO",
)

# Locuzioni che danno la direzione senza verbo, tipiche della traduzione
# automatica del canale: "Gold on sale now" (oro in vendita ora), "Oro a la
# venta ahora". Vanno canonicalizzate prima dei singoli verbi, altrimenti
# "VENTA"/"SALE" verrebbero riscritti lasciando la preposizione a metà frase.
GOLD_SELL_PHRASES = (
    r"ON\s+SALE", r"FOR\s+SALE", r"IN\s+VENDITA", r"A\s+LA\s+VENTA",
    r"EN\s+VENTA",
    # FR: il canale scrive anche "Tjrs en vente ici", "Or a vendre 4342-4350".
    r"EN\s+VENTE", r"A\s+VENDRE",
)
GOLD_BUY_PHRASES = (
    r"FOR\s+PURCHASE", r"ON\s+PURCHASE", r"IN\s+ACQUISTO", r"A\s+LA\s+COMPRA",
    r"EN\s+COMPRA",
    r"A\s+L\s*ACHAT", r"EN\s+ACHAT",
)

# Etichette che il canale mette tra direzione e prezzi: "BUY XAUUSD ZONE 4425 -
# 4422", "Sell gold @ 4407", "Precio actual del oro: 4414,8 - 4422".
_GOLD_ENTRY_LABEL = (
    r"(?:ZONE|ZONA|AREA|ENTRY|ENTRATA|ENTRADA|PRICE|PREZZO|PRECIO|ACTUAL|DEL|"
    r"LIVELLO|LEVEL|NIVEL|RANGE)"
)
# Separatore tra la direzione e il primo prezzo: spazi, ':', '@' ed etichette.
_GOLD_ENTRY_SEP = rf"(?:\s|:|@|{_GOLD_ENTRY_LABEL})*"

# "Typ" è il typo ricorrente del canale per "Tp" (compare anche come "T.P.").
_GOLD_TP_KW = r"(?:TP|TYP|T\.P\.?|TAKE\s*PROFIT)"

# "Go sell now gold !": il canale mette NOW anche prima dell'asset.
_GOLD_NOW_OPT = r"(?:\s+NOW)?"

_GOLD_PENDING_ORDER_RE = re.compile(
    r"\b(?:BUY|SELL)\s+(?:STOP|LIMIT)\b|\b(?:STOP|LIMIT)\s+(?:BUY|SELL)\b"
)

# "Canceled" / "Annullato": il canale ritira il setup appena pubblicato (anche
# nelle rese automatiche ES/FR del bot di traduzione).
_GOLD_CANCEL_RE = re.compile(r"\b(?:CANCEL\w*|ANNULL\w*|ANULAD\w*|ANNULE\w*)\b")

# "Annulliamo il TP3" non annulla il trade: se il messaggio nomina un livello
# resta materia dei recognizer di gestione, non una chiusura.
_GOLD_LEVEL_WORD_RE = re.compile(rf"\bSL\b|\b{_GOLD_TP_KW}\d*\b")

# Comando naked di apertura: usato anche per non ignorare i messaggi compositi
# ("SL hit | | Sell gold now": la prima parte è rumore, la seconda è un ordine).
_GOLD_OPEN_NOW_RE = re.compile(
    r"(?:BUY|SELL)(?:\s+NOW)?\s+(?:GOLD|XAUUSD)\s+NOW\b|"
    r"(?:BUY|SELL)\s+NOW\s+(?:GOLD|XAUUSD)\b|"
    r"(?:GOLD|XAUUSD)\s+(?:BUY|SELL)\s+NOW\b"
)


def _gold_canonicalize(upper: str) -> str:
    """Traduce i sinonimi italiani nella forma canonica 'BUY/SELL GOLD [NOW]'.

    "VENDI oro ora 4063 - 4070 | SL:4078" → "SELL GOLD NOW 4063 - 4070 | SL:4078"
    """
    # Emoji e frecce decorative ("ZONA ➡️ 4425 - 4422", "TP1 ➡️ 4429") spezzano
    # l'estrazione dei livelli: via i caratteri non ASCII, gli accenti restano
    # leggibili come lettere base.
    out = re.sub(r"[^\x00-\x7F]+", " ", fold_accents(upper))
    for phrase in GOLD_SELL_PHRASES:
        out = re.sub(rf"\b{phrase}\b", "SELL", out)
    for phrase in GOLD_BUY_PHRASES:
        out = re.sub(rf"\b{phrase}\b", "BUY", out)
    for word in GOLD_SELL_WORDS:
        out = re.sub(rf"\b{word}\b", "SELL", out)
    for word in GOLD_BUY_WORDS:
        out = re.sub(rf"\b{word}\b", "BUY", out)
    for word in GOLD_ASSET_WORDS:
        out = re.sub(rf"\b{word}\b", "GOLD", out)
    # "NOW" solo se segue direzione+asset: evita di riscrivere "ora" nel testo libero.
    now_alt = "|".join(GOLD_NOW_WORDS)
    out = re.sub(
        rf"\b((?:BUY|SELL)\s+GOLD|GOLD\s+(?:BUY|SELL))\s+(?:{now_alt})\b",
        r"\1 NOW",
        out,
    )
    # canale mono-asset: "Compriamo ora 4063" → "BUY NOW 4063" (asset implicito)
    out = re.sub(rf"\b(BUY|SELL)\s+(?:{now_alt})\s+(?=[\d])", r"\1 NOW ", out)
    return re.sub(r"  +", " ", out)


def _gold_has_full_setup(upper: str) -> bool:
    """Direzione + prezzo + almeno un livello: il messaggio è un setup, non rumore."""
    if not re.search(
        rf"(?:BUY|SELL){_GOLD_NOW_OPT}\s+(?:GOLD|XAUUSD)|(?:GOLD|XAUUSD)\s+(?:BUY|SELL)",
        upper,
    ):
        return False
    if not re.search(r"\d{3,}", upper):
        return False
    return bool(
        re.search(r"\bSL\b", upper) or re.search(rf"\b{_GOLD_TP_KW}\d*\b", upper)
    )


def _gold_has_levels_setup(upper: str) -> bool:
    """Setup senza il nome dell'asset: direzione + prezzo + SL + TP.

    Il canale è mono-asset (oro), quindi "Compriamo ora 4063 - 4070 SL 4055
    TP 4080" è un setup valido anche se la parola "oro" non compare.
    """
    if not re.search(r"\b(?:BUY|SELL)\b", upper):
        return False
    if not re.search(r"\d{3,}", upper):
        return False
    if not re.search(r"\bSL\b\s*[:\s]\s*[\d.,]+", upper):
        return False
    return bool(re.search(rf"\b{_GOLD_TP_KW}\d*\b\s*[:.\s]\s*[\d.,]+", upper))


def _gold_levels_setup_no_direction(upper: str) -> bool:
    """Prezzi + SL + TP ma nessuna direzione: la traduzione l'ha persa.

    "Precio actual del oro: 4414,8 - 4422 SL: 4429 Tp: 4405" è l'edit ES di un
    sell: la direzione si ricava dai livelli (SL da un lato, TP dall'altro).
    """
    if re.search(r"\b(?:BUY|SELL)\b", upper):
        return False
    if not re.search(r"\bSL\b\s*[:\s]\s*[\d.,]+", upper):
        return False
    return bool(re.search(rf"\b{_GOLD_TP_KW}\d*\b\s*[:.\s]\s*[\d.,]+", upper))


def _gold_infer_direction(entry: float | None, entry_range: list[float] | None,
                          sl: float | None, tps: list[float]) -> str | None:
    """Direzione dai livelli: SL da un lato dell'entry, tutti i TP dall'altro."""
    if sl is None or not tps or any(tp is None for tp in tps):
        return None
    if entry_range and len(entry_range) == 2:
        lo, hi = min(entry_range), max(entry_range)
    elif entry is not None:
        lo = hi = entry
    else:
        return None
    if sl < lo and all(tp > hi for tp in tps):
        return "BUY"
    if sl > hi and all(tp < lo for tp in tps):
        return "SELL"
    return None


GOLD_REPOST_TTL_SEC = 1800.0
# Il canale ripubblica lo stesso comando di gestione prima in italiano e poi in
# inglese (EDIT): entro questa finestra un comando equivalente non viene riemesso.
GOLD_CMD_DEDUP_TTL_SEC = 180.0


def _gold_is_repost(last: dict | None, signal: dict) -> bool:
    """Stesso setup rinviato entro TTL: evita il secondo trade stacked.

    Il canale pubblica il setup in italiano e poi lo edita in inglese ritoccando
    l'entry di qualche decimo (4076-4086 → 4076.8-4086): stessi SL e TP +
    range sovrapposti o vicini = stesso setup, non un secondo segnale.
    """
    if not last:
        return False
    ts = last.get("ts")
    if not isinstance(ts, (int, float)) or time.time() - ts > GOLD_REPOST_TTL_SEC:
        return False
    if last.get("direction") != signal.get("direction"):
        return False
    if last.get("sl") != signal.get("sl"):
        return False
    if list(last.get("tp_levels") or []) != list(signal.get("tp_levels") or []):
        return False
    if _entry_interval(last) == _entry_interval(signal):
        return True
    return _same_trade_setup(last, signal, max_gap=2.0)


# Un "Canceled" vale solo per un setup recente: più tardi il canale sta
# commentando qualcosa d'altro e non va chiusa una posizione ormai autonoma.
GOLD_CANCEL_TTL_SEC = 1800.0


# Allargare lo stop è una scelta legittima del canale (dare respiro al prezzo),
# ma la size è stata calcolata sul rischio precedente: oltre questo multiplo il
# nuovo SL viene fissato al limite invece di essere seguito senza tetto.
GOLD_MAX_SL_WIDEN_FACTOR = 2.0


def _gold_entry_ref(trade: dict | None) -> float | None:
    """Prezzo di riferimento del setup: entry, o centro della zona."""
    if not trade:
        return None
    entry = trade.get("entry")
    if isinstance(entry, (int, float)):
        return float(entry)
    er = trade.get("entry_range")
    if isinstance(er, (list, tuple)) and len(er) == 2 and all(
            isinstance(v, (int, float)) for v in er):
        return (float(er[0]) + float(er[1])) / 2.0
    return None


def _gold_cap_widened_sl(direction: str | None, entry: float | None,
                         old_sl: float | None, new_sl: float) -> float:
    """Limita un SL che allontana lo stop al doppio del rischio precedente.

    Il 24/08 il canale ha scritto "SL 4660" su un SELL a 4639.55 che aveva SL
    4656: lo spostamento si esegue (il canale sta dando respiro al prezzo), ma
    un allargamento fuori scala — o il typo di un numero — moltiplicherebbe la
    perdita massima su una size già calcolata. Oltre il tetto lo SL è fissato lì.
    """
    if old_sl is None or entry is None or direction not in ("BUY", "SELL"):
        return new_sl
    widens = new_sl > old_sl if direction == "SELL" else new_sl < old_sl
    if not widens:
        return new_sl
    risk = abs(entry - old_sl)
    if risk <= 0:
        return new_sl
    max_risk = risk * GOLD_MAX_SL_WIDEN_FACTOR
    if abs(entry - new_sl) <= max_risk:
        return new_sl
    capped = entry + max_risk if direction == "SELL" else entry - max_risk
    return round(capped, 2)


def _gold_cancel_signal(state: BridgeState, ch: dict, raw: str) -> dict | None:
    """"Canceled" sul setup appena pubblicato → chiusura di quel trade."""
    last = state.gold_last_trade if isinstance(state.gold_last_trade, dict) else None
    fresh = False
    if last:
        ts = last.get("ts")
        fresh = isinstance(ts, (int, float)) and (time.time() - ts) <= GOLD_CANCEL_TTL_SEC
    if not fresh and not state.ch2_pending_open:
        log.info(f"[CH2] Annullamento senza segnale recente, nessuna azione: {raw[:60]}")
        return None
    # La chiave include il setup annullato: il canale ripete l'annullamento in
    # inglese (dedup), ma un annullamento di un setup successivo deve passare.
    cmd_key = f"CANCEL:{(last or {}).get('ts', 'pending')}"
    if _gold_cmd_is_repeat(state, cmd_key):
        log.info(f"[CH2] Annullamento già emesso di recente, ignorato: {raw[:60]}")
        return None
    state.set_gold_last_cmd(cmd_key)
    state.clear_ch2_pending()
    state.clear_gold_last_trade()
    log.info(f"[CH2] CANCELED → CLOSE_ALL_SYMBOL XAUUSD: {raw[:60]}")
    return _close_signal(ch, raw, symbol="XAUUSD")


def _gold_cmd_is_repeat(state: BridgeState, key: str) -> bool:
    """True se lo stesso comando di gestione è già stato emesso entro il TTL."""
    last = state.gold_last_cmd
    if not isinstance(last, dict) or last.get("key") != key:
        return False
    ts = last.get("ts")
    if not isinstance(ts, (int, float)):
        return False
    return (time.time() - ts) <= GOLD_CMD_DEDUP_TTL_SEC


def parser_sala_gold(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw   = text.strip()
    upper = _gold_canonicalize(strip_md(raw).upper())

    # ── Ordini pendenti: non supportati, ma non vanno eseguiti a mercato ──────
    # "Vendi stop oro 4065" → SELL STOP: ingresso differito che il sistema non
    # gestisce. Meglio nessun trade che un ingresso a mercato non richiesto.
    if _GOLD_PENDING_ORDER_RE.search(upper):
        log.warning(f"[CH2] Ordine pendente non supportato, nessun segnale: {raw[:60]}")
        return None

    # ── Annullamento del setup appena pubblicato ────────────────────────────
    # "Canceled" 21 secondi dopo un OPEN_NOW: il trade va chiuso, non lasciato
    # correre fino allo stop. Un messaggio che contiene anche un setup completo
    # non è un annullamento (il canale sta ripubblicando).
    if _GOLD_CANCEL_RE.search(upper) and not (
        _gold_has_full_setup(upper)
        or _gold_has_levels_setup(upper)
        or _GOLD_LEVEL_WORD_RE.search(upper)
        # "Formazione annullata", "sala di stasera annullata": non è un trade.
        or contains_any(upper, "FORMAZION", "SALA", "ZOOM", "LEZION", "WEBINAR")
    ):
        return _gold_cancel_signal(state, ch, raw)

    # ── Partial / half + break even → CLOSE_HALF_BE ─────────────────────────
    # Deve stare PRIMA del recognizer di chiusura totale: "+70 pips close half
    # break even close" finiva in CLOSE_ALL_SYMBOL per il "close" finale.
    # E prima del match "N gold break even", altrimenti
    # "Partial close, break even +100 pips" cattura la virgola come prezzo.
    is_partial = match_partial_close_intent(upper) or contains_any(
        upper,
        "CLOSE HALF", "PARTIAL CLOSE", "PARTIAL CLOSURE", "HALF CLOSE",
        "CHIUDI META", "PARZIALE", "CLOSE PART", "PARTIAL",
    )
    is_be_msg = bool(
        match_break_even_intent(upper)
        or contains_any(upper, "BREAK EVEN", "BREAKEVEN", "BREAK-EVEN")
    )
    # "Rompere anche la chiusura parziale" = resa automatica di "break even +
    # partial close": ROMPERE vale come break-even solo insieme al parziale.
    if is_partial and re.search(r"\bROMP\w*", upper):
        is_be_msg = True
    if is_partial and is_be_msg:
        if _gold_cmd_is_repeat(state, "CLOSE_HALF_BE"):
            log.info(f"[CH2] CLOSE_HALF_BE già emesso di recente, ignorato: {raw[:60]}")
            return None
        state.set_gold_last_cmd("CLOSE_HALF_BE")
        log.info(f"[CH2] CLOSE_HALF_BE: {raw[:60]}")
        return {"action": "CLOSE_HALF_BE", "symbol": "XAUUSD",
                "magic_base": ch["magic_base"], "raw_message": raw}

    # ── Chiusura totale CH2 (shared recognizer) ─────────────────────────────
    close_sig = _maybe_close_from_text(upper, ch, raw, state)
    if close_sig:
        cmd_key = f"{close_sig.get('action')}:{close_sig.get('close_price')}"
        if _gold_cmd_is_repeat(state, cmd_key):
            log.info(f"[CH2] Chiusura già emessa di recente, ignorata: {raw[:60]}")
            return None
        state.set_gold_last_cmd(cmd_key)
        state.clear_gold_last_trade()
        return close_sig

    # ── BE con prezzo esplicito: "4789 gold break Even" ─────────────────────
    # Richiede almeno 3 cifre (prezzo XAU), non pips (+100) né virgole isolate.
    _be_kw = r"(?:BREAK\s*-?\s*EVEN|BREAKEVEN|BREKIVEN|PAREGGI\w*)"
    m_be_price = re.search(
        rf"(?<!\d)(\d{{3,}}(?:[.,]\d+)?)\s+(?:GOLD|XAUUSD)?\s*{_be_kw}|"
        rf"{_be_kw}\s+(?:(?:IN|SU|SUL|A|AL|SULL')\s*)?(?:GOLD|XAUUSD)?\s*"
        rf"(?<!\d)(\d{{3,}}(?:[.,]\d+)?)",
        upper,
    )
    if m_be_price:
        raw_px = m_be_price.group(1) or m_be_price.group(2)
        be_price = pf(raw_px)
        if be_price is None or be_price < 100:
            log.debug(f"[CH2] BE price token ignorato: {raw_px!r} -> CHECK_AND_BE")
            log.info(f"[CH2] CHECK_AND_BE (break even, no usable price): {raw[:60]}")
            return {
                "action": "CHECK_AND_BE",
                "symbol": "XAUUSD",
                "tp_index": 1,
                "magic_base": ch["magic_base"],
                "raw_message": raw,
            }
        if _gold_cmd_is_repeat(state, f"BREAK_EVEN_PRICE:{be_price}"):
            log.info(f"[CH2] BE {be_price} già emesso di recente, ignorato: {raw[:60]}")
            return None
        state.set_gold_last_cmd(f"BREAK_EVEN_PRICE:{be_price}")
        log.info(f"[CH2] BE con prezzo esplicito: {be_price}")
        return {"action": "BREAK_EVEN_PRICE", "be_price": be_price,
                "symbol": "XAUUSD", "magic_base": ch["magic_base"], "raw_message": raw}

    # ── "break even" standalone / manual BE instruction → SL a entry ───────
    # Esempi: "break Even", "MANUALLY SET A BREAK EVEN ON ALL YOUR POSITIONS!"
    if is_be_msg or re.search(r"MANUALLY\s+SET\s+A\s+BREAK\s*EVEN", upper):
        if _gold_cmd_is_repeat(state, "CHECK_AND_BE"):
            log.info(f"[CH2] CHECK_AND_BE già emesso di recente, ignorato: {raw[:60]}")
            return None
        state.set_gold_last_cmd("CHECK_AND_BE")
        log.info(f"[CH2] CHECK_AND_BE (break even): {raw[:60]}")
        return {
            "action": "CHECK_AND_BE",
            "symbol": "XAUUSD",
            "tp_index": 1,
            "magic_base": ch["magic_base"],
            "raw_message": raw,
        }

    # ── SL spostato senza altro contesto: "SL 4807" ─────────────────────────
    # Solo se c'è un trade GOLD noto e il livello è diverso da quello corrente,
    # altrimenti è una ripetizione del setup appena inviato.
    m_sl_only = re.match(r"^SL\s*[:\s]\s*(\d{3,}(?:[.,]\d+)?)\s*$", upper)
    if m_sl_only:
        new_sl = pf(m_sl_only.group(1))
        last = state.gold_last_trade
        if new_sl is None or not last:
            log.debug(f"[CH2] SL standalone senza trade noto, ignorato: {raw[:60]}")
            return None
        if last.get("sl") == new_sl:
            log.debug(f"[CH2] SL standalone uguale al corrente ({new_sl}), ignorato")
            return None
        capped = _gold_cap_widened_sl(
            last.get("direction"), _gold_entry_ref(last), last.get("sl"), new_sl)
        if capped != new_sl:
            log.warning(
                f"[CH2] UPDATE_SL limitato: {new_sl} allarga il rischio oltre "
                f"{GOLD_MAX_SL_WIDEN_FACTOR}x (SL corrente {last.get('sl')}), "
                f"applicato {capped}: {raw[:60]}"
            )
            new_sl = capped
        if last.get("sl") == new_sl:
            log.debug(f"[CH2] SL standalone uguale al corrente ({new_sl}), ignorato")
            return None
        state.set_gold_last_trade({**last, "sl": new_sl})
        log.info(f"[CH2] UPDATE_SL {last.get('direction')} XAUUSD SL={new_sl}")
        return {
            "action":      "UPDATE_SL",
            "direction":   last.get("direction"),
            "symbol":      "XAUUSD",
            "new_sl":      new_sl,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }

    # ── Messaggi da ignorare completamente ───────────────────────────────────
    # Solo se il messaggio non contiene un setup completo: i canali mescolano
    # spesso il segnale con testo promozionale ("+70 pips", "formazione", …).
    # Un comando di apertura dentro un messaggio composito ("SL hit | | Sell
    # gold now") vale come segnale: l'ignore copre solo la parte di cronaca.
    pat = matched_ignore_pattern("sala_gold", upper)
    if pat and not (
        _gold_has_full_setup(upper)
        or _gold_has_levels_setup(upper)
        or _GOLD_OPEN_NOW_RE.search(upper)
    ):
        log.debug(f"[CH2] Ignorato ({pat}): {raw[:60]}")
        return None

    # ── Controlla se ci sono numeri significativi nel testo ──────────────────
    has_numbers = bool(re.search(r"\d{3,}", upper))

    # ── Determina direzione ───────────────────────────────────────────────────
    m_dir = re.search(
        rf"(BUY|SELL){_GOLD_NOW_OPT}\s+(?:GOLD|XAUUSD)(?:\s+NOW)?|"
        r"(?:GOLD|XAUUSD)\s+(BUY|SELL)(?:\s+NOW)?",
        upper
    )
    # Fallback: canale mono-asset, la direzione può arrivare senza nominare l'oro
    # ("Compriamo ora 4063 - 4070 SL 4055 TP 4080"). Solo con setup completo,
    # così una frase di commento non apre nulla.
    if not m_dir and _gold_has_levels_setup(upper):
        m_dir = re.search(r"\b(BUY|SELL)\b(?:\s+NOW)?", upper)
    # Setup completo con la direzione persa dalla traduzione ("Precio actual del
    # oro: … SL … Tp …"): si prosegue e la si ricava dai livelli più sotto.
    infer_direction = m_dir is None and _gold_levels_setup_no_direction(upper)
    if not m_dir and not infer_direction:
        return None

    direction = None
    if m_dir:
        direction = m_dir.group(1) or (
            m_dir.group(2) if m_dir.lastindex and m_dir.lastindex >= 2 else None
        )

    # ── NAKED: messaggio senza numeri → OPEN_NOW a mercato ───────────────────
    if not has_numbers and direction:
        state.set_ch2_pending(direction)
        log.info(f"[CH2] OPEN_NOW (naked) {direction} XAUUSD — in attesa completamento")
        return {
            "action":       "OPEN_NOW",
            "direction":    direction,
            "symbol":       "XAUUSD",
            "entry":        None,
            "entry_range":  None,
            "tp_levels":    [],
            "sl":           None,
            "magic_base":   ch["magic_base"],
            "raw_message":  raw,
        }

    # ── Segnale completo con numeri ───────────────────────────────────────────
    # Entry (possibile range)
    # Il separatore tra direzione e prezzi ammette ":", "@" ed etichette di zona
    # ("Buy gold now: 4319 - 4310", "BUY XAUUSD ZONE 4425 - 4422").
    entry_raw_m = re.search(
        rf"(?:BUY|SELL){_GOLD_NOW_OPT}\s+(?:GOLD|XAUUSD)(?:\s+NOW)?{_GOLD_ENTRY_SEP}([\d.,\s\-]+)|"
        rf"(?:GOLD|XAUUSD)\s+(?:BUY|SELL)(?:\s+NOW)?{_GOLD_ENTRY_SEP}([\d.,\s\-]+)",
        upper
    )
    if not entry_raw_m:
        # forma senza asset: "BUY NOW 4063 - 4070" (canale mono-asset)
        entry_raw_m = re.search(
            rf"(?:BUY|SELL)(?:\s+NOW)?{_GOLD_ENTRY_SEP}([\d.,\s\-]+)", upper
        )
    entry_range = None
    entry       = None
    raw_entry = ""
    if entry_raw_m:
        raw_entry = next((g for g in entry_raw_m.groups() if g), "").strip()
    elif infer_direction:
        # Senza direzione i prezzi d'ingresso sono quelli che precedono SL/TP.
        head = re.split(rf"\bSL\b|\b{_GOLD_TP_KW}\d*\b", upper)[0]
        raw_entry = " ".join(re.findall(r"\d{3,}(?:[.,]\d+)?", head))
    if raw_entry:
        parts     = re.findall(r"[\d.,]+", raw_entry)
        if len(parts) >= 2:
            v1 = pf(parts[0])
            v2 = pf(parts[1])
            # Sanity check: se differenza > 500 punti, uno dei due è malformato
            # Usa solo il valore più grande (più vicino al prezzo reale)
            if abs(v1 - v2) > 500:
                log.warning(f"[CH2] Range anomalo [{v1},{v2}], uso solo il valore più grande")
                entry = max(v1, v2)
                entry_range = None
            else:
                entry_range = [min(v1, v2), max(v1, v2)]
                entry       = None
        elif len(parts) == 1:
            entry = pf(parts[0])

    # SL — cerca "SL: 4789" o riga "SL 4828"
    sl = None
    m_sl = re.search(r"\bSL\b\s*[:\s]\s*([\d.,]+)", upper)
    if m_sl:
        sl = pf(m_sl.group(1))

    # TP — gestisce "Tp: 4768*", "Tp. 4824", "TP1: 5195" e il typo "Typ: 4370"
    tp_matches = re.findall(rf"{_GOLD_TP_KW}\d*\s*[:.]\s*([\d.,]+)\*?", upper)
    if not tp_matches:
        # forma senza separatore: "TP 4080", "TP1 4069"
        tp_matches = re.findall(rf"\b{_GOLD_TP_KW}\d*\s+([\d.,]+)\*?", upper)
    tps        = [pf(v) for v in tp_matches]

    if direction is None:
        direction = _gold_infer_direction(entry, entry_range, sl, tps)
        if direction is None:
            log.debug(f"[CH2] Setup senza direzione ricavabile, ignorato: {raw[:60]}")
            return None
        log.info(f"[CH2] Direzione ricavata dai livelli: {direction}")

    signal = {
        "action":       "OPEN",
        "direction":    direction,
        "symbol":       "XAUUSD",
        "entry":        entry,
        "entry_range":  entry_range,
        "tp_levels":    tps,
        "sl":           sl,
        "magic_base":   ch["magic_base"],
        "raw_message":  raw,
    }

    # Determina se e' completamento di un OPEN_NOW o nuovo segnale standalone
    if state.ch2_pending_open and state.ch2_pending_dir == direction:
        # L'edit del naked che aggiunge solo il prezzo ("Go sell now gold ! 4357")
        # non porta livelli: un UPDATE_OPEN senza SL/TP non protegge nulla e su un
        # terminale senza posizioni aprirebbe allo scoperto. Resta in attesa.
        if sl is None and not tps:
            log.info(f"[CH2] Completamento senza SL/TP, resto in attesa: {raw[:60]}")
            return None
        signal["action"] = "UPDATE_OPEN"
        state.clear_ch2_pending()
        log.info(f"[CH2] UPDATE_OPEN {direction} range={entry_range} TP={tps} SL={sl}")
    else:
        state.clear_ch2_pending()
        if _gold_is_repost(state.gold_last_trade, signal):
            log.info(f"[CH2] Setup identico già inviato, ignorato: {raw[:60]}")
            return None
        log.info(f"[CH2] OPEN {direction} range={entry_range} TP={tps} SL={sl}")

    state.set_gold_last_trade(signal)
    return signal


# ─────────────────────────────────────────────────────────────────────────────
# PARSER CH3 — SALA VIP
# ─────────────────────────────────────────────────────────────────────────────
#
# Formato apertura:
#   NUOVO ORDINE - XAUUSDpm Buy
#   Entrata: 4736.64 [Lotti: 0.01]   <- lotto ignorato
#   Nessuno SL / Nessuno TP
#
# Formato modifica:
#   XAUUSDpm Buy - Modificato
#   Nuovo TP: 4747.00 [103.6 Pips]
#   Nuovo SL: 1.64356 [15.9 Pips]
#   Stop spostato a pareggio         <- SL e' gia' il valore numerico di BE
#
# Formato chiusura:
#   CHIUSO - XAUUSDpm Buy            <- verifica se gia' chiuso, altrimenti chiudi

# Registro additivo dei termini usati dal canale FOREX (bot IT + EN).
_FX_DIR = r"(?:BUY|SELL|LONG|SHORT|COMPRA|VENDI|ACQUISTA|VENDITA|ACQUISTO)"
_FX_SEP = r"\s*(?:[-–—:|]|\s)\s*"
_FX_NEW = r"(?:NUOVO\s+ORDINE|NUOVA\s+OPERAZIONE|NUOVO\s+TRADE|ORDINE\s+APERTO|" \
          r"NEW\s+ORDER|NEW\s+TRADE|NEW\s+POSITION|ORDER\s+OPENED|OPENED)"
_FX_MOD = r"(?:MODIFICAT[OA]|MODIFICA|MODIFIED|UPDATED|UPDATE|AGGIORNAT[OA]|" \
          r"SPOSTAT[OA]|MOVED)"
_FX_CLOSE = r"(?:CHIUS[OAE]|CHIUSURA|CLOSED|CLOSE|EXIT|EXITED|TERMINAT[OA]|USCIT[OAI])"
_FX_TP = r"(?:TP|TAKE\s*PROFIT)"
_FX_SL = r"(?:SL|STOP\s*LOSS|STOP)"
_FX_LEVEL_PREFIX = r"(?:NUOVO|NUOVA|NEW|MODIFICATO|AGGIORNATO|SET|SPOSTATO|MOVED)"
_FX_ENTRY_LABEL = r"(?:ENTRATA|ENTRY|PREZZO|PRICE|APERTURA|OPEN(?:ED)?\s+AT)"


def _fx_direction(token: str) -> str | None:
    """Normalizza la direzione del canale FOREX (IT/EN) su BUY/SELL."""
    t = (token or "").upper()
    if t in ("BUY", "LONG", "COMPRA", "ACQUISTA", "ACQUISTO"):
        return "BUY"
    if t in ("SELL", "SHORT", "VENDI", "VENDITA"):
        return "SELL"
    return None


def parser_sala_vip(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw   = text.strip()
    upper = strip_md(raw).upper()

    # ── Apertura (IT / EN) — TP arriva nel messaggio Modified successivo ─────
    # Separatore e ordine simbolo/direzione tollerati in tutte le varianti viste.
    m_new = re.search(
        rf"{_FX_NEW}{_FX_SEP}(\w+)\s+({_FX_DIR})\b", upper
    ) or re.search(
        rf"(\w+)\s+({_FX_DIR}){_FX_SEP}{_FX_NEW}", upper
    )
    m_mod = re.search(
        rf"(\w+)\s+({_FX_DIR}){_FX_SEP}{_FX_MOD}", upper
    ) or re.search(
        rf"{_FX_MOD}{_FX_SEP}(\w+)\s+({_FX_DIR})\b", upper
    )
    m_close = re.search(
        rf"{_FX_CLOSE}{_FX_SEP}(\w+)\s+({_FX_DIR})\b", upper
    ) or re.search(
        rf"(\w+)\s+({_FX_DIR}){_FX_SEP}{_FX_CLOSE}\b", upper
    )
    # Un messaggio di modifica cita spesso anche "chiuso parzialmente"/"stop
    # spostato": la modifica ha precedenza sulla chiusura solo se porta livelli.
    if m_mod and m_close and re.search(rf"{_FX_LEVEL_PREFIX}\s+{_FX_TP}|{_FX_LEVEL_PREFIX}\s+{_FX_SL}", upper):
        m_close = None

    # ── Messaggi da ignorare ─────────────────────────────────────────────────
    # Solo se non c'è un blocco ordine: il canale allega il disclaimer
    # "Questo messaggio non incita a investire" a NUOVO ORDINE e CHIUSO, che
    # finivano quindi ignorati (nessun OPEN e nessun CHECK_AND_CLOSE emesso).
    if not (m_new or m_mod or m_close):
        pat = matched_ignore_pattern("sala_vip", upper)
        if pat:
            log.debug(f"[CH3] Ignorato ({pat}): {raw[:60]}")
            return None

    if m_new:
        symbol    = normalize_symbol(m_new.group(1))
        direction = _fx_direction(m_new.group(2))
        if direction is None:
            return None
        m_entry   = re.search(rf"{_FX_ENTRY_LABEL}\s*[:\s]\s*([\d.,]+)", upper)
        entry     = pf(m_entry.group(1)) if m_entry else None
        # "No SL"/"Nessuno TP" non portano numeri e non matchano: il livello
        # entra nel segnale solo se il canale lo scrive davvero.
        m_nsl     = re.search(rf"(?<!NO )(?<!NESSUNO ){_FX_SL}\s*:\s*([\d.,]+)", upper)
        m_ntp     = re.search(rf"(?<!NO )(?<!NESSUNO ){_FX_TP}\s*:\s*([\d.,]+)", upper)
        sl        = pf(m_nsl.group(1)) if m_nsl else None
        tp        = pf(m_ntp.group(1)) if m_ntp else None
        if sl is not None and sl <= 0:
            sl = None
        tps       = [tp] if tp is not None and tp > 0 else []
        # L'ordine nuovo apre subito, anche senza SL/TP: è l'unico messaggio che
        # dichiara un'apertura. Prima restava solo pending e l'apertura veniva
        # emessa dal Modified successivo, cioè da una modifica di livello.
        signal = {
            "action":      "OPEN",
            "direction":   direction,
            "symbol":      symbol,
            "entry":       entry,
            "tp_levels":   tps,
            "sl":          sl,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        log.info(
            f"[FOREX] OPEN (nuovo ordine) {direction} {symbol} @{entry} "
            f"TP={tps} SL={sl}"
        )
        state.set_forex_last_trade(signal)
        state.clear_forex_pending()
        return signal

    # ── Modifica TP/SL (IT / EN) ─────────────────────────────────────────────
    if m_mod:
        symbol    = normalize_symbol(m_mod.group(1))
        direction = _fx_direction(m_mod.group(2))
        if direction is None:
            return None

        m_tp = re.search(rf"{_FX_LEVEL_PREFIX}\s+{_FX_TP}\s*[:\s]\s*([\d.,]+)", upper)
        m_sl = re.search(rf"{_FX_LEVEL_PREFIX}\s+{_FX_SL}\s*[:\s]\s*([\d.,]+)", upper)

        if m_tp:
            tp_val = pf(m_tp.group(1))
            sl_val = pf(m_sl.group(1)) if m_sl else None
            # Solo per uno stato scritto dalle versioni precedenti, dove il
            # nuovo ordine restava pending senza aprire: il pending non viene
            # piu' creato, quindi una modifica non puo' piu' generare un OPEN.
            if (
                state.forex_pending_symbol == symbol
                and state.forex_pending_dir == direction
            ):
                entry = state.forex_pending_entry
                log.info(
                    f"[FOREX] OPEN (pending+modified) {direction} {symbol} "
                    f"@{entry} TP={tp_val} SL={sl_val}"
                )
                signal = {
                    "action":      "OPEN",
                    "direction":   direction,
                    "symbol":      symbol,
                    "entry":       entry,
                    "tp_levels":   [tp_val],
                    "sl":          sl_val,
                    "magic_base":  ch["magic_base"],
                    "raw_message": raw,
                }
                state.set_forex_last_trade(signal)
                state.clear_forex_pending()
                return signal

            known_trade = bool(
                state.forex_last_trade
                and state.forex_last_trade.get("symbol") == symbol
                and state.forex_last_trade.get("direction") == direction
            )
            last_entry = (
                state.forex_last_trade.get("entry") if known_trade else None
            )
            if known_trade:
                state.set_forex_last_trade({
                    **state.forex_last_trade,
                    "tp_levels": [tp_val],
                    "sl": sl_val or state.forex_last_trade.get("sl"),
                })
            # TP e SL nello stesso messaggio: UPDATE_TP porterebbe solo il TP e
            # lo stop nuovo andrebbe perso. UPDATE_OPEN è la sola azione che
            # applica entrambi i livelli alle posizioni già aperte.
            if sl_val is not None and known_trade:
                log.info(
                    f"[FOREX] UPDATE_OPEN (TP+SL) {symbol} {direction} "
                    f"TP={tp_val} SL={sl_val}"
                )
                return {
                    "action":      "UPDATE_OPEN",
                    "symbol":      symbol,
                    "direction":   direction,
                    "entry":       last_entry,
                    "tp_levels":   [tp_val],
                    "sl":          sl_val,
                    "magic_base":  ch["magic_base"],
                    "raw_message": raw,
                }
            log.info(f"[FOREX] UPDATE_TP {symbol} {direction} TP={tp_val}")
            return {
                "action":      "UPDATE_TP",
                "symbol":      symbol,
                "direction":   direction,
                "new_tp":      tp_val,
                "tp_levels":   [tp_val],
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }

        if m_sl:
            sl_val = pf(m_sl.group(1))
            # Come sopra: solo per un pending residuo di una versione
            # precedente, altrimenti quel segnale resterebbe in attesa.
            # Il pending non viene piu' creato dal nuovo ordine.
            if (
                state.forex_pending_symbol == symbol
                and state.forex_pending_dir == direction
            ):
                entry = state.forex_pending_entry
                log.info(
                    f"[FOREX] OPEN (pending+SL) {direction} {symbol} @{entry} SL={sl_val}"
                )
                signal = {
                    "action":      "OPEN",
                    "direction":   direction,
                    "symbol":      symbol,
                    "entry":       entry,
                    "tp_levels":   [],
                    "sl":          sl_val,
                    "magic_base":  ch["magic_base"],
                    "raw_message": raw,
                }
                state.set_forex_last_trade(signal)
                state.clear_forex_pending()
                return signal
            is_be  = match_break_even_intent(upper) or contains_any(
                upper, "PAREGGIO", "BREAK EVEN", "BREAKEVEN"
            )
            if state.forex_last_trade and state.forex_last_trade.get("symbol") == symbol:
                state.set_forex_last_trade({**state.forex_last_trade, "sl": sl_val})
            log.info(f"[FOREX] UPDATE_SL {symbol} {direction} SL={sl_val} be={is_be}")
            return {
                "action":      "UPDATE_SL",
                "symbol":      symbol,
                "direction":   direction,
                "new_sl":      sl_val,
                "is_be":       is_be,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }

        return None

    # ── Chiusura (IT / EN) ────────────────────────────────────────────────────
    if m_close:
        symbol    = normalize_symbol(m_close.group(1))
        direction = _fx_direction(m_close.group(2))
        if direction is None:
            return None
        if (
            state.forex_pending_symbol == symbol
            and state.forex_pending_dir == direction
        ):
            state.clear_forex_pending()
        if (
            state.forex_last_trade
            and state.forex_last_trade.get("symbol") == symbol
            and state.forex_last_trade.get("direction") == direction
        ):
            state.clear_forex_last_trade()
        log.info(f"[CH3] CHECK_AND_CLOSE {symbol} {direction}")
        return {
            "action":      "CHECK_AND_CLOSE",
            "symbol":      symbol,
            "direction":   direction,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }

    return None


# ─────────────────────────────────────────────────────────────────────────────
# PARSER SALA ORO VIP
# ─────────────────────────────────────────────────────────────────────────────
#
# Canale sempre XAUUSD. Formati:
#   XAUUSD SELL 4020-4022 | TP 4010 | SL 4024
#   4020 sell  /  sell 4020  (senza simbolo)
#   Tp 4010 | Sl 4024  (completamento edit)
#   60 PIPS CLOSE OR BREKIVEN  -> CLOSE_HALF_BE (meta' + BE)

def _parse_oro_sl_tp(upper: str) -> tuple[float | None, list[float]]:
    sl = None
    m_sl = re.search(r"\bSL\s*[:\s|]\s*([\d.,]+)", upper)
    if m_sl:
        sl = pf(m_sl.group(1))
    tps = [pf(v) for v in re.findall(r"TP\d*\s*[:\s|]\s*([\d.,]+)", upper)]
    if not tps:
        tps = [pf(v) for v in re.findall(r"\bTP\s+([\d.,]+)", upper)]
    return sl, tps


def _parse_oro_direction_entry(upper: str) -> tuple[str | None, float | None, list[float] | None]:
    m = re.search(
        r"ZONA\s+(BUY|SELL)\s+([\d.,]+)\s*-\s*([\d.,]+)",
        upper,
    )
    if m:
        direction = m.group(1)
        v1 = pf(m.group(2))
        v2 = pf(m.group(3))
        return direction, None, [min(v1, v2), max(v1, v2)]

    # "3998-3995 zona buy": range prima della parola ZONA
    m = re.search(r"([\d.,]+)\s*-\s*([\d.,]+)\s+ZONA\s+(BUY|SELL)", upper)
    if m:
        v1 = pf(m.group(1))
        v2 = pf(m.group(2))
        if v1 is not None and v2 is not None:
            return m.group(3), None, [min(v1, v2), max(v1, v2)]

    m = re.search(
        r"(?:XAUUSD|GOLD)\s+(BUY|SELL)\s+([\d.,]+)(?:\s*-\s*([\d.,]+))?",
        upper,
    )
    if m:
        direction = m.group(1)
        entry1 = pf(m.group(2))
        entry2 = pf(m.group(3)) if m.group(3) else None
        if entry2 is not None:
            return direction, None, [min(entry1, entry2), max(entry1, entry2)]
        return direction, entry1, None

    # "Buy now 4042" / "SELL NOW @4038" — NOW must not block BUY/SELL + price
    m = re.search(r"\b(BUY|SELL)\s+NOW\s*@?\s*([\d.,]+)", upper)
    if m:
        return m.group(1), pf(m.group(2)), None
    m = re.search(r"\bNOW\s+(BUY|SELL)\s*@?\s*([\d.,]+)", upper)
    if m:
        return m.group(1), pf(m.group(2)), None

    m = re.search(r"([\d.,]+)\s+(BUY|SELL)\b", upper)
    if m:
        return m.group(2), pf(m.group(1)), None

    m = re.search(r"\b(BUY|SELL)\s+@?\s*([\d.,]+)", upper)
    if m:
        return m.group(1), pf(m.group(2)), None

    return None, None, None


def _oro_is_close_half_be(upper: str) -> bool:
    # Forma esplicita: "chiusura parziale in pareggio" (senza conteggio pips)
    if match_partial_close_intent(upper) and match_break_even_intent(upper):
        return True
    if not re.search(r"\d+\s*PIPS?", upper):
        return False
    return contains_any(
        upper,
        "CLOSE",
        "BREK",
        "BREAK",
        "BREAKEVEN",
        " BE ",
    )


def _is_reentry_intent(upper: str) -> bool:
    """Rientriamo / rientrate ora / riapriamo: riapri sull'ultimo setup del canale.

    Registro additivo: comprende anche le forme di entrata aggiuntiva viste in
    produzione ("Okay dentro anche da qui", "Rientri piccola da qui a 58",
    "E altra metà sui 4057").
    """
    folded = fold_accents(upper)
    return bool(
        re.search(r"\bRIENTR(?:O|I|IAMO|ATE|IAMOCI|ARE|IAMO\w*)\w*\b", folded)
        or re.search(r"\bRIAPR(?:O|IAMO|ITE|IRE)\b", folded)
        or re.search(r"\bRE[- ]?ENTR(?:Y|IAMO)\b", folded)
        or re.search(r"\bDENTRO\s+(?:ANCHE|PURE|ALTRA|ALTRO)\b", folded)
        or re.search(r"\b(?:ENTRIAMO|ENTRATE|ENTRA)\s+(?:ANCHE|PURE|ALTRA)\b", folded)
        or re.search(r"\bAGGIUNGIAMO\b|\bAGGIUNGO\b|\bADD\s+(?:ANOTHER|MORE)\b", folded)
        or re.search(r"\b(?:E\s+)?ALTRA\s+(?:META|MEZZA|SIZE|PARTE)\b", folded)
    )


_REENTRY_IMMEDIATE = (
    r"\bORA\b|\bADESSO\b|\bSUBITO\b|\bDA\s+QUI\b|\bQUI\b|\bA\s+MERCATO\b|"
    r"\bNOW\b|\bMARKET\b|\bDENTRO\b|\bOK(?:AY|EY)?\b"
)

_REENTRY_DEFERRED = (
    r"\bASPETT(?:IAMO|O|ATE|A|ANDO|IAMOCI)\b|\bATTENDIAMO\b|\bPOI\b|\bDOPO\b|"
    r"\bPIU\s+TARDI\b|\bPRONTI\b|\bCON\s+CALMA\b|\bA\s+BREVE\b|\bTRA\s+POCO\b|"
    r"\bPAZIENZA\b|\bDOMANI\b|\bLATER\b|\bWAIT\b|"
    # Annuncio di una zona/livello: descrive dove si rientrerà, non ordina nulla
    # ("Zona reentry 56-53" aveva aperto a mercato).
    r"\bZON[AE]\b|\bAREA\b|\bLIVELL[OI]\b|\bRANGE\b|\bZONE\b"
)

# Condizionali forti: l'ordine è subordinato a un evento futuro, quindi non vale
# nemmeno con un marcatore operativo nella frase ("Se ritraccia rientriamo qui").
# Valgono solo se precedono il verbo di rientro: in "Rientriamo ora anche se il
# volume è basso" la subordinata non annulla l'ordine già dato.
_REENTRY_CONDITIONAL = (
    r"\bSE\b|\bQUANDO\b|\bAPPENA\b|\bIN\s+CASO\b|\bEVENTUALMENTE\b|"
    r"\bMAGARI\b|\bFORSE\b|\bPROBABILMENTE\b|\bSPERIAMO\b|\bVALUTIAMO\b|"
    r"\bVALUTO\b|\bVEDIAMO\b|\bPOTREMMO\b|\bPOTREI\b|\bMAYBE\b|\bIF\b"
)
# Condizione di prezzo futura: vale in qualunque posizione della frase.
# "Aspettiamo ora prima di rientrare" (14/10): l'"ora" si riferisce all'attesa,
# non al rientro; "prima di <verbo>" e "aspettiamo ora/adesso" sono attese.
_REENTRY_CONDITIONAL_ALWAYS = (
    r"\bRITRA[CX]\w*|\bPULLBACK\b|\bSTORNO\b|"
    r"\bPRIMA\s+DI\s+(?:RI)?(?:ENTR|APR)\w*|"
    r"\b(?:ASPETT\w+|ATTEND\w+)\s+(?:ORA|ADESSO|UN\s+ATTIMO|UN\s+PO)\b"
)
_REENTRY_VERB = (
    r"\bRIENTR\w*|\bRIAPR\w*|\bRE[- ]?ENTR\w*|\bDENTRO\b|\bENTR(?:IAMO|ATE|A)\b|"
    r"\bAGGIUNG\w*"
)


def _conditional_precedes_reentry(folded: str) -> bool:
    """True se un condizionale ('se', 'quando', …) apre la frase del rientro."""
    m_cond = re.search(_REENTRY_CONDITIONAL, folded)
    if not m_cond:
        return False
    m_verb = re.search(_REENTRY_VERB, folded)
    return m_verb is None or m_cond.start() < m_verb.start()


_REENTRY_NOT_YET = (
    r"\bRIENTRER(?:EMO|EMMO|O|EI|ESTE|ANNO|A)\b|\bRIAPRIR(?:EMO|EMMO|O|EI|ANNO)\b|"
    r"\bENTRER(?:EMO|EMMO|O|EI|ANNO)\b"
)

# Desiderativi: il canale esprime un'intenzione, non un ordine ("Vorrei
# rientrare sell ehhh" aveva aperto quattro posizioni a mercato). Valgono in
# qualunque posizione della frase e battono i marcatori operativi.
_REENTRY_WISH = (
    r"\bVORREI\b|\bVORREMMO\b|\bVORREBBE\b|\bVOLEVO\b|\bVOLEVAMO\b|"
    r"\bMI\s+PIACEREBBE\b|\bCI\s+PIACEREBBE\b|\bPIACEREBBE\b|"
    r"\bSAREBBE\s+(?:BELLO|MEGLIO|IDEALE|DA)\b|\bMI\s+SA\s+CHE\b|"
    r"\bPENSAVO\s+DI\b|\bPENSO\s+DI\b|\bSPEREREI\b|\bIDEA\s+(?:DI|E)\b|"
    r"\bWOULD\s+LIKE\b|\bI\s+WANT\s+TO\b|\bTHINKING\s+OF\b"
)


# Rientro negato: "Ci stava rientrare da sopra ma non me la sono sentita"
# (02/10) era diventato un OPEN a mercato. Una negazione che precede il verbo
# di rientro, o una rinuncia esplicita, annulla l'ordine ovunque compaia.
_REENTRY_NEGATED = (
    r"\bNON\s+(?:ME\s+LA\s+)?(?:SONO\s+|HO\s+|MI\s+)?SENT\w+\b|"
    r"\bNON\s+(?:LO\s+|LA\s+|CI\s+|VI\s+)?(?:FACCIO|FAREI|FAREMO|RIFACCIO)\b|"
    r"\bNIENTE\s+(?:RIENTR\w*|RE[- ]?ENTR\w*)\b|\bNESSUN\s+RIENTR\w*\b|"
    r"\bLASCI(?:O|AMO)\s+(?:STARE|PERDERE)\b|\bNON\s+NE\s+VALE\b"
)
_REENTRY_NEGATION_WORDS = r"\bNON\b|\bNO\b|\bMAI\b|\bNEANCHE\b|\bNEMMENO\b|\bSENZA\b"


def _negation_precedes_reentry(folded: str) -> bool:
    """True se "non"/"mai"/… precede il verbo di rientro nella stessa frase."""
    m_verb = re.search(_REENTRY_VERB, folded)
    if not m_verb:
        return False
    for clause in re.split(r"[.!?;\n]", folded):
        if not re.search(_REENTRY_VERB, clause):
            continue
        m_neg = re.search(_REENTRY_NEGATION_WORDS, clause)
        m_v = re.search(_REENTRY_VERB, clause)
        if m_neg and m_v and m_neg.start() < m_v.start():
            return True
    return False


# Racconto di un rientro già fatto ("abbiamo preso ieri sera una super
# Reentry"): passato o riferimento temporale passato, non un ordine.
_REENTRY_PAST = (
    r"\bABBIAMO\s+(?:PRESO|FATTO|CHIUSO|APERTO)\b|\bHO\s+(?:PRESO|FATTO|CHIUSO|APERTO)\b|"
    r"\bAVEVAMO\b|\bAVEVO\b|\bIERI\b|\bSTAMATTINA\b|\bSTANOTTE\b|"
    r"\bLA\s+SCORSA\b|\bSCORS[AO]\b|\bYESTERDAY\b|\bLAST\s+NIGHT\b"
)

# Altri mercati di cui il canale parla senza operare sull'oro: un "rientro" che
# li nomina non riguarda l'ultimo setup XAUUSD.
_OTHER_MARKET_WORDS = (
    r"\bBTC\w*\b|\bBITCOIN\b|\bETH\w*\b|\bCRYPTO\b|\bCRIPTO\b|"
    r"\bNAS(?:DAQ|100)?\b|\bUS30\b|\bDOW\b|\bSP500\b|\bUS500\b|\bDAX\b|"
    r"\bEUR(?:USD|JPY|GBP|CHF|AUD)\b|\bGBP(?:USD|JPY)\b|\bUSDJPY\b|\bOIL\b|\bPETROLIO\b|"
    r"\bXAG\w*\b|\bSILVER\b|\bARGENTO\b|\bINDICI\b|\bFOREX\b"
)


def _mentions_other_market(upper: str, symbol: str | None = "XAUUSD") -> bool:
    """True se il testo nomina un mercato diverso dal simbolo del setup."""
    folded = fold_accents(upper)
    if symbol and re.search(re.escape(symbol.upper()), folded):
        return False
    if re.search(r"\bGOLD\b|\bORO\b|\bXAU\w*\b", folded):
        return False
    return bool(re.search(_OTHER_MARKET_WORDS, folded))


def _is_deferred_reentry(upper: str) -> bool:
    """True per le frasi di attesa: preannunciano un rientro, non lo ordinano.

    Es. "Aspettiamo migliori conferme e poi rientriamo con calma" — che in
    produzione aveva aperto quattro posizioni a mercato. Un marcatore operativo
    esplicito ("ora", "da qui", "a mercato") ha comunque la precedenza.
    """
    folded = fold_accents(upper)
    if re.search(_REENTRY_NEGATED, folded) or _negation_precedes_reentry(folded):
        return True
    if re.search(_REENTRY_NOT_YET, folded):
        return True
    if re.search(_REENTRY_PAST, folded):
        return True
    if re.search(_REENTRY_WISH, folded):
        return True
    if re.search(_REENTRY_CONDITIONAL_ALWAYS, folded):
        return True
    if _conditional_precedes_reentry(folded):
        return True
    if not re.search(_REENTRY_DEFERRED, folded):
        return False
    return not re.search(_REENTRY_IMMEDIATE, folded)


def _expand_short_price(value: float, reference: float | None) -> float:
    """'da qui a 58' con ultimo entry 4054 → 4058 (abbreviazione del canale)."""
    if reference is None or value >= 100:
        return value
    base = math.floor(reference / 100.0) * 100.0
    candidates = [base + value, base + value + 100.0, base + value - 100.0]
    return min(candidates, key=lambda c: abs(c - reference))


def _reduced_size_factor(upper: str) -> float | None:
    """'piccola', 'metà size', 'size ridotta' → lot_factor 0.5."""
    folded = fold_accents(upper)
    if re.search(
        r"\bPICCOL[AEIO]\b|\bPICCOLINA\b|\bRIDOTT[AEIO]\b|\bMINI\b|"
        r"\b(?:META|MEZZA|HALF)\s*(?:SIZE|SAZIE|POSIZIONE)?\b|\bSMALL\b",
        folded,
    ):
        return 0.5
    return None


IVAN_REENTRY_DEDUP_TTL_SEC = 180.0
IVAN_REENTRY_DEDUP_MAX_GAP = 3.0

# Apertura del canale: "XAUUSD SELL 4011", "XAUUSD BUY: 4591-4587" (dal 26/08 il
# canale scrive i due punti dopo la direzione e talvolta una zona d'ingresso).
_IVAN_OPEN_RE = (
    r"(XAUUSD|GOLD)\s+(BUY|BUU|BIU|SELL)\s*[:@]?\s*(\d+(?:[.,]\d+)?)"
    r"(?:\s*-\s*(\d+(?:[.,]\d+)?))?"
)
# "Spostiamo SL a BE", "Mettiamo BE x free risk", "SL a BE", "free risk":
# ogni forma con cui il canale annuncia lo stop a pareggio. Solo verbi
# coniugati: "se spostare a BE", "riuscito a mettere BE" non sono ordini.
_IVAN_BE_RE = (
    r"\b(?:(?:SPOST|METT|PORT|MUOV)(?:O|IAMO|ATE|ETE|IAMOL[AEIO])|ANDIAMO|SIAMO|SET|MOVE)\s+"
    r"(?:LO\s+|IL\s+|LA\s+|GLI\s+|TUTTO\s+|TUTTI\s+)?"
    r"(?:SL\s+|STOP\s+(?:LOSS\s+)?|STOPS?\s+)?(?:(?:A|AL|IN|TO|@)\s+)?"
    r"(?:BE|B\.E\.?|BREAK\s*EVEN|BREAKEVEN|PAREGGIO)\b|"
    r"\b(?:SL|STOP)\s+(?:A|AL|IN|TO|@)\s+(?:BE|B\.E\.?|BREAK\s*EVEN|BREAKEVEN|PAREGGIO)\b|"
    r"\bFREE\s*RISK\b|\bRISK\s*FREE\b"
)
# "Come tocca TP 1 mettiamo stop a BE": il BE e' annunciato per dopo, il
# canale lo ordina poi con un messaggio a se'.
_IVAN_BE_DEFERRED_RE = r"\bQUANDO\b|\bAPPENA\b|\bCOME\s+TOCCA\b|\bSE\s+TOCCA\b|\bSE\s+ARRIVA\b"


def _ivan_be_ordered(upper: str) -> bool:
    return bool(re.search(_IVAN_BE_RE, upper)) and not re.search(_IVAN_BE_DEFERRED_RE, upper)


def _ivan_setup_entry(trade: dict | None) -> float | None:
    """Entry pubblicato dal setup base (riferimento del BE del canale)."""
    if not trade:
        return None
    setup_entry = trade.get("setup_entry")
    if isinstance(setup_entry, (int, float)):
        return float(setup_entry)
    if trade.get("allow_stack"):
        return None
    return _ivan_entry_ref(trade)


def _ivan_entry_ref(trade: dict | None) -> float | None:
    """Prezzo di riferimento del setup: entry, o centro della zona d'ingresso."""
    if not trade:
        return None
    entry = trade.get("entry")
    if isinstance(entry, (int, float)):
        return float(entry)
    er = trade.get("entry_range")
    if (isinstance(er, (list, tuple)) and len(er) == 2
            and all(isinstance(v, (int, float)) for v in er)):
        return (float(er[0]) + float(er[1])) / 2.0
    return None


def _ivan_reentry_is_repeat(last: dict | None, entry: float | None) -> bool:
    """True se lo stesso rientro è già stato emesso da poco (MSG poi EDIT)."""
    if not isinstance(last, dict) or not last.get("allow_stack"):
        return False
    ts = last.get("ts")
    if not isinstance(ts, (int, float)) or (time.time() - ts) > IVAN_REENTRY_DEDUP_TTL_SEC:
        return False
    prev = last.get("entry")
    if entry is None or prev is None:
        return True
    return abs(float(entry) - float(prev)) <= IVAN_REENTRY_DEDUP_MAX_GAP


# Ampiezza massima della forchetta SL→TP più lontano di un setup IVAN leggibile.
IVAN_TYPO_MAX_SPAN = 300.0

# Finestra entro cui "chiudiamo questa" dopo un rientro si riferisce al rientro.
IVAN_CLOSE_THIS_REENTRY_SEC = 30 * 60.0


def _ivan_close_targets_recent_reentry(upper: str, last: dict | None) -> bool:
    """"Chiudiamo questa" subito dopo un rientro: va chiuso solo il rientro.

    Il dimostrativo singolare indica l'ultima posizione aperta; senza un rientro
    recente (o con "tutto") resta una chiusura totale.
    """
    if not isinstance(last, dict) or not last.get("allow_stack"):
        return False
    ts = last.get("ts")
    if not isinstance(ts, (int, float)) or (time.time() - ts) > IVAN_CLOSE_THIS_REENTRY_SEC:
        return False
    text = fold_accents(upper)
    if re.search(r"\bTUTT[OIE]\b|\bALL\b|\bEVERYTHING\b|\bENTRAMB[EI]\b", text):
        return False
    return re.search(
        r"\b(?:QUEST[AO]|QUEST'ULTIM[AO]|L'ULTIM[AO]|THIS\s+ONE|THIS)\b", text
    ) is not None


def _ivan_repair_range_typo(a: float, b: float, sl: float,
                            tps: list[float]) -> tuple[float, float] | None:
    """Zona con una cifra sbagliata ("4401-3399" per 4401-4399).

    Se un estremo è coerente con la forchetta SL→TP e l'altro no, l'estremo
    fuori viene riallineato copiando le cifre iniziali di quello buono; vale
    solo se il risultato rientra nella forchetta. Altrimenti ``None``.
    """
    if any(tp is None or tp <= 0 for tp in tps):
        return None
    lo = min([sl] + list(tps))
    hi = max([sl] + list(tps))
    if hi - lo > IVAN_TYPO_MAX_SPAN:
        return None

    def inside(v: float) -> bool:
        return lo <= v <= hi

    if inside(a) == inside(b):
        return None
    good, bad = (a, b) if inside(a) else (b, a)
    gs, bs = f"{int(good)}", f"{int(bad)}"
    if len(gs) != len(bs) or len(gs) < 3:
        return None
    # Copia le cifre iniziali dal valore buono fin dove serve a rientrare.
    for n in range(1, len(gs) - 1):
        fixed = float(gs[:n] + bs[n:]) + (bad - int(bad))
        if inside(fixed) and abs(fixed - good) <= IVAN_TYPO_MAX_SPAN:
            return min(good, fixed), max(good, fixed)
    return None


def _ivan_entry_is_typo(direction: str, entry: float | None,
                        sl: float | None, tps: list[float]) -> bool:
    """Entry sbagliata di battitura ma SL e TP coerenti fra loro.

    "XAUUSD SELL 4326 / TP 4420 4417 4412 4408 / SL @ 4436": l'entry non regge
    (i TP sono sopra), mentre SL e TP delimitano una forchetta operativa
    plausibile intorno a 4427. In quel caso l'entry va ignorata, non il segnale.
    """
    if entry is None or sl is None or not tps:
        return False
    if direction not in ("BUY", "SELL"):
        return False
    if any(tp is None or tp <= 0 for tp in tps):
        return False
    # Entry coerente: nessun typo da correggere.
    if direction == "BUY" and sl < entry and all(tp > entry for tp in tps):
        return False
    if direction == "SELL" and sl > entry and all(tp < entry for tp in tps):
        return False
    # SL e TP devono stare su lati opposti, nel verso della direzione.
    if direction == "BUY" and not all(tp > sl for tp in tps):
        return False
    if direction == "SELL" and not all(tp < sl for tp in tps):
        return False
    lo = min([sl] + list(tps))
    hi = max([sl] + list(tps))
    if hi - lo > IVAN_TYPO_MAX_SPAN:
        return False
    # Il typo è tale se l'entry cade fuori dalla forchetta SL→TP.
    return not (lo <= entry <= hi)


def _ivan_update_tp_signal(tp_move: tuple[float, int | None], ch: dict, raw: str,
                           state: BridgeState) -> dict | None:
    """``UPDATE_TP`` da "Spostiamo TP 4 a 4376", ``None`` se il prezzo non regge.

    Il TP nominato vale solo per la posizione di quello split (``tp_index``);
    senza indice il livello vale per tutte le posizioni del segnale. Un prezzo
    dal lato sbagliato rispetto all'entry chiuderebbe la posizione a mercato,
    quindi non viene emesso.
    """
    new_tp, tp_index = tp_move
    last = state.ivan_last_trade or {}
    direction = last.get("direction")
    # Un setup pubblicato come zona ("BUY: 4591-4587") non ha entry singolo:
    # il riferimento è il centro della zona.
    entry = _ivan_entry_ref(last)
    new_tp = _expand_short_price(new_tp, entry)
    if new_tp < 100:
        return None
    if direction in ("BUY", "SELL") and entry is not None:
        profitable = new_tp > entry if direction == "BUY" else new_tp < entry
        if not profitable:
            log.warning(
                f"[IVAN] TP {new_tp} dal lato sbagliato per {direction} "
                f"entry {entry}, ignorato: {raw[:60]}"
            )
            return None
    tps = list(last.get("tp_levels") or [])
    if tp_index is not None and 1 <= tp_index <= len(tps):
        tps[tp_index - 1] = new_tp
    elif tp_index is None:
        tps = [new_tp]
    if last:
        state.set_ivan_last_trade({**last, "tp_levels": tps})
    log.info(
        f"[IVAN] UPDATE_TP XAUUSD {direction} TP={new_tp} "
        f"tp_index={tp_index if tp_index is not None else 'all'}"
    )
    signal = {
        "action":      "UPDATE_TP",
        "direction":   direction,
        "symbol":      "XAUUSD",
        "new_tp":      new_tp,
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }
    if tp_index is not None:
        signal["tp_index"] = tp_index
    return signal


def _entry_interval(trade: dict) -> tuple[float, float] | None:
    er = trade.get("entry_range")
    if er and len(er) >= 2:
        return min(er[0], er[1]), max(er[0], er[1])
    entry = trade.get("entry")
    if entry is not None:
        return float(entry), float(entry)
    return None


def _same_trade_setup(a: dict, b: dict, *, max_gap: float = 5.0) -> bool:
    """Same direction and compatible entry (exact, overlapping range, or near).

    Treats refinements like entry 4060 → range 4060-4062 as the same setup so
    Telegram EDITs do not emit a second OPEN.
    """
    if a.get("direction") != b.get("direction"):
        return False
    ia = _entry_interval(a)
    ib = _entry_interval(b)
    if ia is None or ib is None:
        return False
    a_lo, a_hi = ia
    b_lo, b_hi = ib
    # Overlap (inclusive)
    if a_lo <= b_hi and b_lo <= a_hi:
        return True
    # Near but non-overlapping (range expansion/contraction within max_gap)
    gap = max(b_lo - a_hi, a_lo - b_hi)
    return gap <= max_gap


def _oro_resolve_context(state: BridgeState) -> tuple[str | None, float | None, list[float] | None]:
    if state.oro_pending_dir:
        return state.oro_pending_dir, state.oro_pending_entry, state.oro_pending_range
    if state.oro_last_trade:
        lt = state.oro_last_trade
        return lt.get("direction"), lt.get("entry"), lt.get("entry_range")
    return None, None, None


def _oro_try_emit_pending_open(state: BridgeState, ch: dict, raw: str) -> dict | None:
    """Emit OPEN when fragmented ORO messages collected direction + SL + TP."""
    if not state.oro_pending_dir:
        return None
    if state.oro_pending_sl is None or not state.oro_pending_tps:
        return None
    direction = state.oro_pending_dir
    entry = state.oro_pending_entry
    entry_range = state.oro_pending_range
    sl = state.oro_pending_sl
    tps = list(state.oro_pending_tps)
    entry_log = f"range={entry_range}" if entry_range else f"@{entry}"
    log.info(f"[ORO] OPEN (fragmented) {direction} XAUUSD {entry_log} TP={tps} SL={sl}")
    signal = {
        "action":      "OPEN",
        "direction":   direction,
        "symbol":      "XAUUSD",
        "entry":       entry,
        "entry_range": entry_range,
        "tp_levels":   tps,
        "sl":          sl,
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }
    state.set_oro_last_trade(signal)
    state.clear_oro_pending()
    return signal


def _oro_parse_range_only(upper: str) -> list[float] | None:
    m = re.match(r"^([\d.,]+)\s*-\s*([\d.,]+)$", upper.strip())
    if not m:
        return None
    v1 = pf(m.group(1))
    v2 = pf(m.group(2))
    return [min(v1, v2), max(v1, v2)]


def parser_sala_oro(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw = text.strip()
    if not raw or raw in (".", "…", "-", "—"):
        return None

    upper = strip_md(raw).upper()

    sl, tps = _parse_oro_sl_tp(upper)
    direction, entry, entry_range = _parse_oro_direction_entry(upper)
    want_stack = _is_reentry_intent(upper) and not _is_deferred_reentry(upper)

    # Ignore solo se il messaggio non porta direzione, livelli né intento di
    # chiusura: le parole di contorno ("ragazzi", "live", …) convivono spesso
    # con il segnale ("Chiudiamo tutto ragazzi" era ignorato).
    close_intent, _ = match_close_all_intent(upper)
    pat = matched_ignore_pattern("sala_oro", upper)
    if pat and direction is None and sl is None and not tps and not close_intent:
        log.debug(f"[ORO] Ignorato ({pat}): {raw[:60]}")
        return None

    if _oro_is_close_half_be(upper):
        log.info(f"[ORO] CLOSE_HALF_BE: {raw[:60]}")
        return {
            "action":      "CLOSE_HALF_BE",
            "symbol":      "XAUUSD",
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }

    # Chiusura totale ("chiudiamo tutto", "usciamo qui a 4060"): il canale ORO
    # non aveva alcun recognizer di uscita, i messaggi finivano UNPARSED.
    if direction is None:
        close_sig = _maybe_close_from_text(upper, ch, raw, state)
        if close_sig:
            # Una chiusura selettiva lascia aperte le entry migliori: il setup
            # resta valido e non va dimenticato.
            if close_sig["action"] == "CLOSE_ALL_SYMBOL":
                state.clear_oro_pending()
                state.oro_last_trade = None
                state.save()
            return close_sig

    range_only = _oro_parse_range_only(upper)
    if range_only and state.oro_pending_dir:
        state.oro_pending_entry = None
        state.oro_pending_range = range_only
        state.save()
        log.info(f"[ORO] Pending range {range_only} for {state.oro_pending_dir}")
        return None

    if direction is None and (sl is not None or tps):
        direction, entry, entry_range = _oro_resolve_context(state)
        if not direction:
            log.debug(f"[ORO] SL/TP senza contesto: {raw[:60]}")
            return None

        if state.oro_pending_dir:
            state.oro_pending_add_levels(sl, tps if tps else None)
            log.info(
                f"[ORO] Fragment accumulate {direction} SL={state.oro_pending_sl} "
                f"TP={state.oro_pending_tps}"
            )
            return _oro_try_emit_pending_open(state, ch, raw)

        if tps and sl is None:
            log.info(f"[ORO] UPDATE_TP XAUUSD {direction} TP={tps[0]}")
            state.set_oro_last_trade({
                "direction": direction,
                "entry": entry,
                "entry_range": entry_range,
                "sl": state.oro_last_trade.get("sl") if state.oro_last_trade else None,
                "tp_levels": tps,
            })
            return {
                "action":      "UPDATE_TP",
                "symbol":      "XAUUSD",
                "direction":   direction,
                "new_tp":      tps[0],
                "tp_levels":   tps,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }
        if sl is not None and not tps:
            log.info(f"[ORO] UPDATE_SL XAUUSD {direction} SL={sl}")
            state.set_oro_last_trade({
                "direction": direction,
                "entry": entry,
                "entry_range": entry_range,
                "sl": sl,
                "tp_levels": state.oro_last_trade.get("tp_levels") if state.oro_last_trade else [],
            })
            return {
                "action":      "UPDATE_SL",
                "symbol":      "XAUUSD",
                "direction":   direction,
                "new_sl":      sl,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }
        # Combined SL+TP without pending: never inherit stale oro_last_trade
        # entry/range (07:51 bug — "Buy now 4042" missed → OPEN on [4061,4063]).
        if sl is not None and tps:
            log.info(
                f"[ORO] SL+TP senza pending entry (ignorato, no reuse last_trade): "
                f"{raw[:60]}"
            )
            return None

    if direction is None:
        return None

    if not tps and sl is None:
        # New entry far from last setup → drop stale last_trade so later
        # fragments cannot UPDATE_OPEN against the overnight range.
        last = state.oro_last_trade
        if last and not _same_trade_setup(
            {"direction": direction, "entry": entry, "entry_range": entry_range},
            last,
        ):
            log.info(
                f"[ORO] New entry resets last_trade "
                f"(was {last.get('direction')} "
                f"entry={last.get('entry')} range={last.get('entry_range')})"
            )
            state.oro_last_trade = None
        state.set_oro_pending(direction, entry, entry_range)
        log.info(f"[ORO] Pending {direction} XAUUSD entry={entry} range={entry_range}")
        return None

    signal = {
        "action":      "OPEN",
        "direction":   direction,
        "symbol":      "XAUUSD",
        "entry":       entry,
        "entry_range": entry_range,
        "tp_levels":   tps,
        "sl":          sl,
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }

    last = state.oro_last_trade
    if last and _same_trade_setup(signal, last) and not want_stack:
        last_tps = last.get("tp_levels") or []
        last_sl = last.get("sl")
        tps_changed = tps != last_tps
        sl_changed = sl != last_sl
        entry_changed = _entry_interval(signal) != _entry_interval(last)
        if not tps_changed and not sl_changed and not entry_changed:
            log.info(f"[ORO] Duplicate OPEN ignored (same levels) {direction}")
            return None
        if tps_changed and not sl_changed and not entry_changed:
            log.info(f"[ORO] UPDATE_TP (edit) XAUUSD {direction} TP={tps}")
            signal = {
                "action":      "UPDATE_TP",
                "symbol":      "XAUUSD",
                "direction":   direction,
                "new_tp":      tps[0],
                "tp_levels":   tps,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }
        elif sl_changed and not tps_changed and not entry_changed:
            log.info(f"[ORO] UPDATE_SL (edit) XAUUSD {direction} SL={sl}")
            signal = {
                "action":      "UPDATE_SL",
                "symbol":      "XAUUSD",
                "direction":   direction,
                "new_sl":      sl,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }
        else:
            # Range refinement and/or combined SL+TP change → UPDATE_OPEN
            log.info(
                f"[ORO] UPDATE_OPEN (edit) XAUUSD {direction} "
                f"entry={entry} range={entry_range} TP={tps} SL={sl}"
            )
            signal["action"] = "UPDATE_OPEN"

    if signal["action"] == "OPEN":
        entry_log = f"range={entry_range}" if entry_range else f"@{entry}"
        if want_stack:
            signal["allow_stack"] = True
            log.info(
                f"[ORO] OPEN (re-entry/stack) {direction} XAUUSD {entry_log} "
                f"TP={tps} SL={sl}"
            )
        else:
            log.info(f"[ORO] OPEN {direction} XAUUSD {entry_log} TP={tps} SL={sl}")

    if signal["action"] in ("OPEN", "UPDATE_OPEN"):
        state.set_oro_last_trade(signal)
    elif signal["action"] == "UPDATE_TP":
        state.set_oro_last_trade({
            "direction": direction,
            "entry": entry,
            "entry_range": entry_range,
            "sl": last.get("sl") if last else sl,
            "tp_levels": tps,
        })
    elif signal["action"] == "UPDATE_SL":
        state.set_oro_last_trade({
            "direction": direction,
            "entry": entry,
            "entry_range": entry_range,
            "sl": sl,
            "tp_levels": last.get("tp_levels") if last else tps,
        })
    state.clear_oro_pending()
    return signal


# ─────────────────────────────────────────────────────────────────────────────
# PARSER CH4 — SALA STARK
# ─────────────────────────────────────────────────────────────────────────────
#
# Formato markdown:
#   Apro una nuova operazione
#   XAUUSD BUY
#   Entry: 4725
#   SL: 4712.37
#   TP1: 4726.87 / TP2: 4730.77 / TP3: 4798.71 (opzionale)
#
# "Aggiungo un'altra operazione" -> is_add_signal=True, lotto dimezzato
#   - con SL/TP propri -> trade indipendente
#   - senza SL/TP -> inherit_from_first=True, EA copia valori del primo trade aperto
#
# Formato forex piatto:
#   BUY   GBPUSD 1.35864
#   SL    1.31230
#   TP    1.36050
#
# BE: automatico nell'EA su TP1 hit. "Sposto SL a Break Even" ignorato

def parser_sala_stark(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw   = text.strip()
    upper = strip_md(raw).upper()

    # ── Chiusura manuale dell'operazione ─────────────────────────────────
    # "Chiusa a Break Even" / "Chiusa in take profit": il canale ha chiuso tutto,
    # va replicato sulle nostre posizioni residue (prima degli ignore, che
    # matchano BREAK EVEN / TAKE PROFIT).
    if re.search(r"\bCHIUS[AO]\b\s+(?:A|IN)\b", upper):
        m_sym = re.search(r"\b(XAUUSD|GOLD|[A-Z]{3}(?:USD|JPY|EUR|GBP|CHF|CAD|AUD|NZD))\b", upper)
        symbol = (
            normalize_symbol(m_sym.group(1)) if m_sym
            else (state.stark_last_trade or {}).get("symbol")
        )
        if not symbol:
            log.debug(f"[CH4] Chiusura senza simbolo né trade noto: {raw[:60]}")
            return None
        state.clear_stark_last_trade()
        log.info(f"[CH4] CLOSE_ALL_SYMBOL {symbol}: {raw[:60]}")
        return {
            "action":      "CLOSE_ALL_SYMBOL",
            "symbol":      symbol,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }

    pat = matched_ignore_pattern("sala_stark", upper)
    if pat:
        log.debug(f"[CH4] Ignorato ({pat}): {raw[:60]}")
        return None

    is_add = bool(re.search(r"AGGIUNGO\s+UN", upper))

    # ── Formato markdown: "Apro" / "Aggiungo" ────────────────────────────────
    if re.search(r"(APRO|AGGIUNGO)\s+UN", upper):
        m_sd = re.search(
            r"(XAUUSD|GBPUSD|EURUSD|USDJPY|GBPJPY|AUDUSD|\w{6,7})\s+(BUY|SELL)",
            upper
        )
        if not m_sd:
            return None
        symbol    = normalize_symbol(m_sd.group(1))
        direction = m_sd.group(2)

        m_entry = re.search(r"ENTRY\s*[:\s]\s*([\d.,]+)", upper)
        entry   = pf(m_entry.group(1)) if m_entry else None

        m_sl = re.search(r"\bSL\b\s*[:\s]\s*([\d.,]+)", upper)
        sl   = pf(m_sl.group(1)) if m_sl else None

        # "TP1: x" oppure, dal 9/10/2026, un solo "TP: x" senza numero.
        tps = [pf(m.group(2))
               for m in re.finditer(r"\bTP\s*(\d)?\s*[:\s]\s*([\d.,]+)", upper)]

        inherit = is_add and sl is None and not tps

        log.info(f"[CH4] {'ADD' if is_add else 'OPEN'} {direction} {symbol} @ {entry} "
                 f"SL={sl} TP={tps} inherit={inherit}")
        state.set_stark_last_trade({"symbol": symbol, "direction": direction})
        return {
            "action":             "OPEN",
            "direction":          direction,
            "symbol":             symbol,
            "entry":              entry,
            "tp_levels":          tps,
            "sl":                 sl,
            "is_add_signal":      is_add,
            "inherit_from_first": inherit,
            "magic_base":         ch["magic_base"],
            "raw_message":        raw,
        }

    # ── Formato piatto forex ──────────────────────────────────────────────────
    m_flat = re.search(r"(BUY|SELL)\s+([\w]{6,7})\s+([\d.,]+)", upper)
    if m_flat:
        direction = m_flat.group(1)
        symbol    = normalize_symbol(m_flat.group(2))
        entry     = pf(m_flat.group(3))

        m_sl = re.search(r"\bSL\b\s+([\d.,]+)", upper)
        sl   = pf(m_sl.group(1)) if m_sl else None

        tps = [pf(m.group(1)) for m in re.finditer(r"\bTP\d*\s+([\d.,]+)", upper)]

        log.info(f"[CH4] OPEN FLAT {direction} {symbol} @ {entry} SL={sl} TP={tps}")
        state.set_stark_last_trade({"symbol": symbol, "direction": direction})
        return {
            "action":             "OPEN",
            "direction":          direction,
            "symbol":             symbol,
            "entry":              entry,
            "tp_levels":          tps,
            "sl":                 sl,
            "is_add_signal":      False,
            "inherit_from_first": False,
            "magic_base":         ch["magic_base"],
            "raw_message":        raw,
        }

    return None


# ─────────────────────────────────────────────────────────────────────────────
# PARSER IVANTRADES VIP
# ─────────────────────────────────────────────────────────────────────────────
#
# Formato tipico:
#   XAUUSD SELL 4011
#   TP 1 4006
#   TP 2 4004
#   ...
#   SL @ 4022
#
# Gestione:
#   Spostiamo SL a BE  -> CHECK_AND_BE
#   CHIUDERE ORA       -> CLOSE_ALL_SYMBOL (XAUUSD)
#   Meta size / METÀ SIZE / MEZZA SIZE -> lot_factor 0.5

# "TP4: swing": il trade si apre comunque. L'ultimo TP mancante vale il
# precedente + 300 pips (30 $ sull'oro); quelli intermedi stanno a metà tra il
# precedente e il successivo; il primo a metà tra entry e il successivo.
IVAN_TP_FALLBACK_PIPS = 300
IVAN_PIP_XAU = 0.1


def _ivan_fill_missing_tps(
    slots: list[float | None],
    direction: str,
    entry: float | None,
    entry_range: list[float] | None,
) -> list[float]:
    if not slots:
        return []
    known = [v for v in slots if v is not None]
    if not known:
        return []
    sign = 1.0 if direction == "BUY" else -1.0
    step = IVAN_TP_FALLBACK_PIPS * IVAN_PIP_XAU
    if entry is not None:
        ref = entry
    elif entry_range:
        ref = (entry_range[0] + entry_range[1]) / 2.0
    else:
        ref = None
    out: list[float | None] = list(slots)
    for i, v in enumerate(out):
        if v is not None:
            continue
        prev = next((out[j] for j in range(i - 1, -1, -1) if out[j] is not None), None)
        nxt = next((out[j] for j in range(i + 1, len(out)) if out[j] is not None), None)
        if prev is None:
            prev = ref
        if nxt is not None and prev is not None:
            out[i] = round((prev + nxt) / 2.0, 2)
        elif prev is not None:
            out[i] = round(prev + sign * step, 2)
        else:
            out[i] = nxt
    return [v for v in out if v is not None]


def ivan_is_setup_text(upper: str) -> bool:
    """Setup completo (direzione+prezzo+SL): resta al parser deterministico."""
    return bool(re.search(_IVAN_OPEN_RE, upper) and re.search(r"\bSL\b", upper))


def parser_ivan_vip(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw = text.strip()
    if not raw:
        return None

    upper = strip_md(raw).upper()

    # Gli ignore DEVONO precedere il recognizer di chiusura (frasi preparatorie),
    # ma non devono coprire un setup completo: "TAKE PROFIT"/"TP n" compaiono sia
    # nei commenti sia nei segnali veri.
    has_setup = ivan_is_setup_text(upper)
    # "Spostiamo il take profit 4 a 4376" è un ordine, non il commento che
    # l'ignore "TAKE PROFIT" intercetta: la forma con verbo esplicito passa.
    has_move_tp_cmd = match_move_tp_price(upper, require_verb=True) is not None
    pat = matched_ignore_pattern("ivan_vip", upper)
    if pat and not has_setup and not has_move_tp_cmd:
        log.debug(f"[IVAN] Ignorato ({pat}): {raw[:60]}")
        return None

    # "Mettiamo a BE le entrate più brutte" / "chiudere a BE le entry più alte"
    # (08-09/10): il canale protegge a pareggio solo un gruppo di entry. Prima
    # diventava CLOSE_SELECTIVE e chiudeva a mercato in perdita.
    be_scope = match_selective_be_intent(upper) if not has_setup else None
    if be_scope is not None:
        be_price = _ivan_setup_entry(state.ivan_last_trade)
        log.info(f"[IVAN] CHECK_AND_BE scope={be_scope} be_price={be_price}: {raw[:60]}")
        signal = {
            "action":      "CHECK_AND_BE",
            "symbol":      "XAUUSD",
            "tp_index":    1,
            "scope":       be_scope,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        if be_price is not None:
            signal["be_price"] = be_price
        return signal

    # Un ordine di chiusura che nomina il rientro ("chiudo la rientry") non deve
    # passare dal ramo di apertura: il verbo di chiusura ha la precedenza.
    close_first = (
        match_selective_close_intent(upper) is not None
        or match_close_all_intent(upper)[0]
    )

    # "Rientrate ora" / "rientriamo": riapre l'ultimo setup del canale (solo GOLD)
    # nella stessa direzione, a mercato. Senza setup noto non si indovina nulla.
    if not has_setup and not close_first and _is_reentry_intent(upper):
        if _is_deferred_reentry(upper):
            log.info(f"[IVAN] Rientro annunciato ma non operativo, ignorato: {raw[:60]}")
            return None
        last = state.ivan_last_trade
        if not last or not last.get("direction"):
            log.warning(f"[IVAN] Rientro senza setup precedente: {raw[:60]}")
            return None
        # "Su btc abbiamo preso una super Reentry" (15/09) era diventato un
        # rientro BUY XAUUSD: il canale parla di un altro mercato.
        if _mentions_other_market(upper, last.get("symbol") or "XAUUSD"):
            log.info(f"[IVAN] Rientro su altro mercato, ignorato (REENTRY_OTHER_MARKET): {raw[:60]}")
            return None
        direction = last["direction"]
        # "Rientrare ora a 4023": il prezzo nel messaggio è il nuovo entry.
        # "Rientri piccola da qui a 58": il canale abbrevia le ultime due cifre.
        m_px = re.search(r"\b(\d{2,}(?:[.,]\d+)?)\b", upper)
        raw_px = pf(m_px.group(1)) if m_px else None
        last_ref = _ivan_entry_ref(last)
        if raw_px is not None:
            raw_px = _expand_short_price(raw_px, last_ref)
        entry = raw_px or last_ref
        tps = list(last.get("tp_levels") or [])
        sl = last.get("sl")
        # 17/11: rientro ereditato da un setup senza SL → gamba nuda sui conti.
        if sl is None:
            log.warning(f"[IVAN] Rientro senza SL nel setup di riferimento, ignorato (REENTRY_NO_SL): {raw[:60]}")
            return None
        if entry is not None:
            # I livelli già superati dal nuovo entry non sono più coerenti.
            tps = [
                tp for tp in tps
                if (tp > entry if direction == "BUY" else tp < entry)
            ]
            if sl is not None and (
                sl >= entry if direction == "BUY" else sl <= entry
            ):
                sl = None
        # MSG + EDIT dello stesso rientro ("… a 58" poi "… a 58.5") non deve
        # aprire due volte: lo stack è consentito solo a distanza di tempo/prezzo.
        if _ivan_reentry_is_repeat(last, entry):
            log.info(f"[IVAN] Rientro già emesso di recente, ignorato: {raw[:60]}")
            return None

        # Il rientro è per definizione una posizione in più su un setup già
        # aperto: senza allow_stack l'EA lo tratterebbe come modifica SL/TP.
        lot_factor = _reduced_size_factor(upper) or last.get("lot_factor")
        log.info(
            f"[IVAN] OPEN (rientro) {direction} {last.get('symbol')} "
            f"@ {entry} TP={tps} SL={sl} lot_factor={lot_factor}"
        )
        signal = {
            "action":      "OPEN",
            "direction":   direction,
            "symbol":      last.get("symbol") or "XAUUSD",
            "entry":       entry,
            "tp_levels":   tps,
            "sl":          sl,
            "allow_stack": True,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        if lot_factor is not None:
            signal["lot_factor"] = lot_factor
        state.set_ivan_last_trade({**signal, "setup_entry": _ivan_setup_entry(last)})
        return signal

    if _ivan_be_ordered(upper):
        # Il BE di IVAN e' sul prezzo pubblicato nel setup: il fill reale puo'
        # essere 2-3 $ peggiore (14/09: BE al fill 4278.1 stoppato subito, il
        # suo 4276 mai toccato). L'EA usa be_price se legale, altrimenti il fill.
        be_price = _ivan_setup_entry(state.ivan_last_trade)
        log.info(f"[IVAN] CHECK_AND_BE be_price={be_price}: {raw[:60]}")
        signal = {
            "action":      "CHECK_AND_BE",
            "symbol":      "XAUUSD",
            "tp_index":    1,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        if be_price is not None:
            signal["be_price"] = be_price
        return signal

    # "Spostiamo lo stop a 4255": lo stop va aggiornato sulle posizioni aperte.
    # Senza questo ramo il messaggio era UNPARSED e le posizioni restavano sullo
    # SL originale.
    if not has_setup:
        new_sl = match_move_sl_price(upper)
        if new_sl is not None:
            last = state.ivan_last_trade
            direction = (last or {}).get("direction")
            if last:
                state.set_ivan_last_trade({**last, "sl": new_sl})
            log.info(f"[IVAN] UPDATE_SL XAUUSD {direction} SL={new_sl}")
            return {
                "action":      "UPDATE_SL",
                "direction":   direction,
                "symbol":      "XAUUSD",
                "new_sl":      new_sl,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }

    # "Spostiamo TP 4 a 4376": il canale allunga o accorcia un singolo target.
    # Senza questo ramo il messaggio era UNPARSED (17/08) e la posizione restava
    # sul TP pubblicato nel setup.
    if not has_setup:
        tp_move = match_move_tp_price(upper)
        if tp_move is not None:
            signal = _ivan_update_tp_signal(tp_move, ch, raw, state)
            if signal is not None:
                return signal

    # "Chiduamo questa" due minuti dopo "Rientriamo con piccola size": il
    # canale chiude il rientro, non il setup base (09/09 aveva chiuso tutto e
    # il setup ha poi preso TP3).
    if (
        not has_setup
        and match_close_all_intent(upper)[0]
        and match_selective_close_intent(upper) is None
        and _ivan_close_targets_recent_reentry(upper, state.ivan_last_trade)
    ):
        state.pop_close_price_pending(ch["id"])
        log.info(f"[IVAN] CLOSE_SELECTIVE keep=ALL_BUT_NEWEST (rientro): {raw[:60]}")
        return {
            "action":      "CLOSE_SELECTIVE",
            "keep":        "ALL_BUT_NEWEST",
            "symbol":      "XAUUSD",
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }

    close_sig = _maybe_close_from_text(upper, ch, raw, state)
    if close_sig:
        return close_sig

    m_open = re.search(_IVAN_OPEN_RE, upper)
    if not m_open:
        return None

    symbol = normalize_symbol(m_open.group(1))
    # "XAUUSD BUU 3848-3845" (17/11): refuso di BUY, due volte nello stesso giorno.
    direction = "BUY" if m_open.group(2) in ("BUU", "BIU") else m_open.group(2)
    entry = pf(m_open.group(3))
    if entry is None:
        return None

    # "XAUUSD BUY: 4591-4587": il canale pubblica una zona d'ingresso invece del
    # prezzo singolo. Stessa convenzione degli altri canali oro: entry_range.
    entry_range = None
    entry2 = pf(m_open.group(4)) if m_open.group(4) else None
    if entry2 is not None:
        entry_range = [min(entry, entry2), max(entry, entry2)]
        entry = None

    tps: list[float] = []
    sl = None
    # I setup arrivano sia multiriga ("TP 1 4006") sia su una riga sola con
    # separatori ("| TP1: 4596 | ... | SL: 4570"): i segmenti valgono uguale.
    tp_slots: list[float | None] = []
    for line in re.split(r"[\n|]", raw):
        lu = strip_md(line).upper().strip()
        m_tp = re.match(r"TP\s*\d?\s*[:.@]?\s*(\d[\d.,]{2,})", lu)
        if m_tp:
            v = pf(m_tp.group(1))
            if v is not None:
                tp_slots.append(v)
            continue
        # "TP4: swing" / "TP4: open" (14/10): livello non numerico. Prima il
        # "4" di "TP4" diventava il prezzo e il setup veniva scartato.
        if re.match(r"TP\s*\d?\s*[:.@]?\s*\S", lu):
            tp_slots.append(None)
            continue
        m_sl = re.match(r"SL\s*[:@]?\s*([\d.,]+)", lu)
        if m_sl:
            sl = pf(m_sl.group(1))

    if sl is None:
        log.debug(f"[IVAN] Segnale incompleto: {raw[:60]}")
        return None
    tps = _ivan_fill_missing_tps(tp_slots, direction, entry, entry_range)
    if None in tp_slots:
        log.warning(
            f"[IVAN] TP non interpretabile in {tp_slots}, livelli calcolati "
            f"{tps} (TP_FALLBACK)"
        )
    # "XAUUSD SELL 4313 | SL: 4327" (16/09): i TP arrivano con l'EDIT 2-3 minuti
    # dopo, quando il prezzo è già scappato. Il setup con solo SL apre subito
    # senza TP; l'UPDATE_OPEN successivo aggiunge i target.
    if not tps:
        log.warning(f"[IVAN] Setup senza TP, apertura con solo SL (OPEN_SL_ONLY): {raw[:60]}")

    # Entry con typo di battitura ("XAUUSD SELL 4326" invece di 4427): se SL e
    # TP sono coerenti fra loro il setup è leggibile, si apre a mercato invece
    # di scartare il segnale. La distanza dal prezzo la valuta poi l'EA.
    if entry is not None and _ivan_entry_is_typo(direction, entry, sl, tps):
        log.warning(
            f"[IVAN] Entry {entry} incoerente con SL {sl} e TP {tps}: "
            f"apertura a mercato (ENTRY_TYPO_MARKET)"
        )
        entry = None

    # Zona con typo ("BUY 4401-3399" per 4401-4399): senza correzione la zona
    # era scartata come non plausibile e il setup non apriva (09/09).
    if entry_range is not None and entry_range[1] - entry_range[0] > IVAN_TYPO_MAX_SPAN:
        repaired = _ivan_repair_range_typo(entry_range[0], entry_range[1], sl, tps)
        if repaired is not None:
            log.warning(
                f"[IVAN] Zona {entry_range} con typo, corretta in "
                f"{list(repaired)} (RANGE_TYPO_FIXED)"
            )
            entry_range = list(repaired)

    # Accent-insensitive: METÀ SIZE, Meta size, MEZZA SIZE, typo META SAZIE
    folded = fold_accents(upper)
    lot_factor = 0.5 if re.search(
        r"(?:META|MEZZA|HALF)\s*(?:SIZE|SAZIE)",
        folded,
    ) else 1.0
    # "XAUUSD SELL 4171 … Reentry, si" (12/10): un setup completo che si
    # dichiara rientro è una posizione in più sul setup aperto. Senza
    # allow_stack l'EA lo trattava come modifica SL/TP del primo setup
    # (SL peggiorato, rientro mai aperto). "Piccole size" dimezza il lotto.
    # EDIT dello stesso messaggio di rientro: niente secondo stack (coerce →
    # UPDATE_OPEN).
    is_stack = bool(
        state.ivan_last_trade
        and _is_reentry_intent(upper)
        and not _negation_precedes_reentry(folded)
        and not _ivan_reentry_is_repeat(state.ivan_last_trade, entry)
    )
    if is_stack and lot_factor == 1.0:
        lot_factor = _reduced_size_factor(upper) or 1.0
    log.info(
        f"[IVAN] OPEN{' (rientro, stack)' if is_stack else ''} {direction} {symbol} "
        f"{'range=' + str(entry_range) if entry_range else '@ ' + str(entry)} "
        f"TP={tps} SL={sl} lot_factor={lot_factor}"
    )
    signal = {
        "action":      "OPEN",
        "direction":   direction,
        "symbol":      symbol,
        "entry":       entry,
        "entry_range": entry_range,
        "tp_levels":   tps,
        "sl":          sl,
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }
    if is_stack:
        signal["allow_stack"] = True
    if lot_factor != 1.0:
        signal["lot_factor"] = lot_factor
    # 17/11: "SELL 3858 … SL 3845" scartato dalla validazione era diventato il
    # setup di riferimento del rientro successivo. Si memorizza solo se valido.
    ok, reason = validate_signal(signal)
    if ok:
        state.set_ivan_last_trade({**signal, "setup_entry": _ivan_entry_ref(signal)})
    else:
        log.warning(f"[IVAN] Setup non valido ({reason}): non memorizzato come ultimo trade")
    return signal


# ─────────────────────────────────────────────────────────────────────────────
# PARSER IVANTRADES - BTC
# ─────────────────────────────────────────────────────────────────────────────
#
# Canale separato dal VIP oro: opera SOLO su BTCUSD e XAGUSD, con stato per
# simbolo (state.ivan_btc_trades). Ivan ripubblica nel VIP i setup BTC come
# vetrina e viceversa parla di XAU qui: ogni parser resta sul proprio mercato.
#
# Formati:
#   BTCUSD SELL 78700 / TP1: 74000 … TP4: 55000 / 🛑 SL: 81500 / Size medio piccole
#   BTCUSD SELL 77700 / TP 1 77000 … / SL @ 79200
#   Proviamo Long su XAGUSD 64.365 / TP: OPEN / SL 63.000
#   XAGUSD rientriamo BUY 64.500 / Size medio basse / SL: 62.700
#   Aggiungiamo una piccola entry qui a 65250     -> rientro (allow_stack)
#   potete rientrare ora da 78.800                -> rientro (78.800 = 78800)
#   Spostiamo SL a BE / Mettiamo SL a BE          -> CHECK_AND_BE sull'ultimo simbolo
#   Stop loss a 63.000                            -> UPDATE_SL XAGUSD
#   Chiduamo quasi tutto su BTC                   -> CLOSE_SELECTIVE keep=BEST
#
# Prezzi: BTC usa il punto delle migliaia ("78.800" = 78800), XAG i decimali
# ("64.365" = 64,365 $). La lettura è per simbolo con controllo di plausibilità.

IVAN_BTC_SYMBOL_ALIASES = {
    "BTCUSD": "BTCUSD", "BTC": "BTCUSD", "BITCOIN": "BTCUSD",
    "XAGUSD": "XAGUSD", "XAG": "XAGUSD", "SILVER": "XAGUSD", "ARGENTO": "XAGUSD",
}
_IVAN_BTC_SYM_RE = r"(BTCUSD|BITCOIN|BTC|XAGUSD|SILVER|ARGENTO|XAG)"
_IVAN_BTC_DIR_RE = r"(BUY|SELL|LONG|SHORT)"
_IVAN_BTC_PRICE_RE = r"(\d+(?:[.,]\d+)*)"
# "BTCUSD SELL 78700", "XAGUSD rientriamo BUY 64.500", "BTC SELL NOW"
_IVAN_BTC_OPEN_RE = (
    rf"\b{_IVAN_BTC_SYM_RE}\b\s+(?:RIENTRIAMO\s+|RIENTRO\s+|RIENTRATE\s+)?"
    rf"{_IVAN_BTC_DIR_RE}\s*[:@]?\s*{_IVAN_BTC_PRICE_RE}"
)
# "Proviamo Long su XAGUSD 64.365"
_IVAN_BTC_OPEN_VERB_RE = (
    rf"\b(?:PROVIAMO|PROVO|ENTRIAMO|ENTRO|APRIAMO|APRO|RIENTRIAMO)\s+{_IVAN_BTC_DIR_RE}"
    rf"\s+(?:SU|ON|SUL)\s+{_IVAN_BTC_SYM_RE}\b\s*[:@]?\s*{_IVAN_BTC_PRICE_RE}"
)
# Range di plausibilità dei prezzi per simbolo (esclude letture sbagliate).
IVAN_BTC_PRICE_BOUNDS = {"BTCUSD": (10_000.0, 1_000_000.0), "XAGUSD": (5.0, 500.0)}
# Due rientri sullo stesso prezzo entro la finestra dedup = MSG + EDIT.
IVAN_BTC_REENTRY_DEDUP_GAP = {"BTCUSD": 50.0, "XAGUSD": 0.05}
# Gli swing del canale restano aperti settimane: un nuovo setup nello stesso
# verso entro questa finestra è un'aggiunta, non un setup indipendente.
IVAN_BTC_SETUP_ACTIVE_SEC = 7 * 24 * 3600.0
# Un rientro senza setup completo vale solo se è un ordine: verbo imperativo,
# marcatore "ora/qui" o un prezzo esplicito ("E via di 100 pips di reentry" no).
_IVAN_BTC_REENTRY_ORDER_RE = (
    r"\bRIENTR(?:IAMO|ATE|IAMOCI|ARE)\b|\bAGGIUNG(?:IAMO|O|ETE)\b|\bENTRIAMO\b|"
    r"\bSTO\s+ENTRANDO\b|\bSTO\s+AGGIUNGENDO\b|\bPOTETE\s+RIENTRARE\b"
)
# Mercati di cui il canale parla senza operare: oro (canale VIP), SOL, ETH…
_IVAN_BTC_FOREIGN_MARKET = (
    r"\bXAU\w*\b|\bGOLD\b|\bORO\b|\bSOL(?:USD|ANA)?\b|\bETH\w*\b|\bETHEREUM\b|"
    r"\bNAS(?:DAQ|100)?\b|\bUS30\b|\bSP500\b|\bDAX\b|\bEUR\w{3}\b|\bGBP\w{3}\b|\bUSDJPY\b"
)
# Messaggi rivolti a una parte della sala ("per i nuovi entrati", "solo per chi
# non è ancora dentro"): non sono un'aggiunta per chi è già in posizione.
_IVAN_BTC_AUDIENCE_RE = (
    r"\bNUOVI\s+ENTRATI\b|\bNUOVI\s+ARRIVATI\b|\bPER\s+CHI\b|\bSOLO\s+PER\b|"
    r"\bCHI\s+(?:E|E'|È|HA|NON|ANCORA|ERA)\b|\bAPPENA\s+ENTRAT[OI]\b|\bENTRAT[OI]\s+DA\s+POCO\b"
)
# Parole che dichiarano un'aggiunta esplicita a un setup già aperto.
_IVAN_BTC_STACK_RE = (
    r"\bAGGIUNG\w+\b|\bALTR[AO]\s+(?:PICCOL[AO]\s+)?(?:ENTRY|SCAGLIONE|ENTRATA|POSIZIONE)\b|"
    r"\bSCAGLIONE\b|\bENTRIAMO\s+DI\s+NUOVO\b|\bRIENTR\w*\b|\bRE[- ]?ENTRY\b|"
    r"\bSTO\s+ENTRANDO\s+ANCORA\b|\bMEDIARE\b"
)
_IVAN_BTC_DEFERRED_CLOSE_RE = (
    r"\bA\s+BREVE\b|\bPOTREMMO\b|\bPOTREI\b|\bFORSE\b|\bMAGARI\b|\bPRONTI\b|"
    r"\bSE\s+TORNA\b|\bDOMANI\b|\bPOI\b"
)
_IVAN_BTC_MOVE_SL_RE = (
    r"(?:STOP\s*LOSS|STOPLOSS|STOP|\bSL\b)\s*(?:A|AL|SU|IN|TO|@|:)?\s*"
    rf"{_IVAN_BTC_PRICE_RE}"
)


def _ivan_btc_price(token: str | None, symbol: str) -> float | None:
    """Prezzo del canale letto per simbolo.

    BTC: "78.800", "78,800", "78700" → 78800 (punto/virgola = migliaia).
    XAG: "64.365" → 64.365, "63.000" → 63.0, "64,5" → 64.5 (decimali).
    Ritorna ``None`` se il valore non è plausibile per il simbolo.
    """
    if token is None:
        return None
    tok = token.strip()
    if not re.fullmatch(r"\d+(?:[.,]\d+)*", tok):
        return None
    value: float | None
    if symbol == "BTCUSD":
        if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", tok):
            value = float(re.sub(r"[.,]", "", tok))
        else:
            value = pf(tok)
    else:
        if tok.count(".") + tok.count(",") > 1:
            return None
        value = pf(tok)
    if value is None:
        return None
    lo, hi = IVAN_BTC_PRICE_BOUNDS[symbol]
    return value if lo <= value <= hi else None


def _ivan_btc_symbol_in_text(folded: str) -> str | None:
    """Simbolo nominato nel testo (BTCUSD/XAGUSD), ``None`` se nessuno."""
    m = re.search(rf"\b{_IVAN_BTC_SYM_RE}\b", folded)
    return IVAN_BTC_SYMBOL_ALIASES[m.group(1)] if m else None


def _ivan_btc_direction(word: str) -> str:
    return "BUY" if word in ("BUY", "LONG") else "SELL"


def _ivan_btc_levels(raw: str, symbol: str) -> tuple[list[float], float | None]:
    """TP e SL dalle righe del setup ("TP1: 74000", "🛑 SL: 81500", "TP: OPEN")."""
    tps: list[float] = []
    sl: float | None = None
    for line in re.split(r"[\n|]", raw):
        lu = strip_md(line).upper().strip()
        lu = re.sub(r"^[^A-Z0-9]+", "", lu)
        m_tp = re.match(rf"TP\s*\d*\s*[:.@]?\s*{_IVAN_BTC_PRICE_RE}", lu)
        if m_tp:
            v = _ivan_btc_price(m_tp.group(1), symbol)
            if v is not None:
                tps.append(v)
            continue
        m_sl = re.match(rf"SL\s*[:@]?\s*{_IVAN_BTC_PRICE_RE}", lu)
        if m_sl and sl is None:
            sl = _ivan_btc_price(m_sl.group(1), symbol)
    return tps, sl


def _ivan_btc_levels_coherent(direction: str, entry: float | None,
                              sl: float | None, tps: list[float]) -> bool:
    if entry is None:
        return True
    if sl is not None and ((sl >= entry) if direction == "BUY" else (sl <= entry)):
        return False
    return all((tp > entry) if direction == "BUY" else (tp < entry) for tp in tps)


def _ivan_btc_reentry_is_repeat(last: dict | None, entry: float | None, symbol: str) -> bool:
    """Stesso ordine ripetuto entro la finestra dedup (MSG+EDIT, "Rientriamo da qui"
    subito dopo il setup): non si apre una seconda volta."""
    if not isinstance(last, dict):
        return False
    ts = last.get("ts")
    if not isinstance(ts, (int, float)) or (time.time() - ts) > IVAN_REENTRY_DEDUP_TTL_SEC:
        return False
    prev = last.get("entry")
    if entry is None or prev is None:
        return True
    return abs(float(entry) - float(prev)) <= IVAN_BTC_REENTRY_DEDUP_GAP[symbol]


# Un prezzo senza simbolo appartiene al setup da cui dista meno di questa quota.
IVAN_BTC_PRICE_MATCH_PCT = 0.15


def _ivan_btc_target_symbol(folded: str, state: BridgeState) -> str | None:
    """Simbolo a cui si riferisce un comando di gestione.

    Quello nominato nel testo; altrimenti, se c'è un prezzo, il setup aperto a
    cui il prezzo è vicino ("rientrare da 78.800" è BTC anche se l'ultimo setup
    era XAG: 78,8 $ non è vicino a 64,5); altrimenti l'ultimo setup emesso.
    """
    mentioned = _ivan_btc_symbol_in_text(folded)
    if mentioned:
        return mentioned
    tokens = re.findall(_IVAN_BTC_PRICE_RE, folded)
    if tokens and len(state.ivan_btc_trades) > 1:
        matches: set[str] = set()
        for symbol, trade in state.ivan_btc_trades.items():
            ref = _ivan_entry_ref(trade)
            if ref is None:
                continue
            for tok in tokens:
                v = _ivan_btc_price(tok, symbol)
                if v is not None and abs(v - ref) <= ref * IVAN_BTC_PRICE_MATCH_PCT:
                    matches.add(symbol)
        if len(matches) == 1:
            return matches.pop()
        if len(matches) > 1:
            return None
    return state.ivan_btc_last_symbol


def parser_ivan_btc(text: str, ch: dict, state: BridgeState | None = None) -> dict | None:
    if state is None:
        state, _ = _ensure_runtime()
    raw = text.strip()
    if not raw:
        return None

    upper = strip_md(raw).upper()
    folded = fold_accents(upper)

    m_open = re.search(_IVAN_BTC_OPEN_RE, folded)
    if m_open:
        symbol = IVAN_BTC_SYMBOL_ALIASES[m_open.group(1)]
        direction = _ivan_btc_direction(m_open.group(2))
        entry_tok = m_open.group(3)
    else:
        m_open = re.search(_IVAN_BTC_OPEN_VERB_RE, folded)
        if m_open:
            symbol = IVAN_BTC_SYMBOL_ALIASES[m_open.group(2)]
            direction = _ivan_btc_direction(m_open.group(1))
            entry_tok = m_open.group(3)
        else:
            symbol = direction = entry_tok = None

    tps: list[float] = []
    sl: float | None = None
    if symbol is not None:
        tps, sl = _ivan_btc_levels(raw, symbol)
    has_setup = symbol is not None and sl is not None

    pat = matched_ignore_pattern("ivan_btc", folded)
    if pat and not has_setup:
        log.debug(f"[IVAN_BTC] Ignorato ({pat}): {raw[:60]}")
        return None

    mentioned = _ivan_btc_symbol_in_text(folded)
    # "Sia XAU che BTC" / "Menomale che c'è XAG": il canale commenta altri
    # mercati; senza il nostro simbolo nel testo non c'è nulla da eseguire.
    if not has_setup and mentioned is None and re.search(_IVAN_BTC_FOREIGN_MARKET, folded):
        log.info(f"[IVAN_BTC] Altro mercato, ignorato (OTHER_MARKET): {raw[:60]}")
        return None

    if has_setup:
        entry = _ivan_btc_price(entry_tok, symbol)
        if entry is None:
            log.warning(f"[IVAN_BTC] Entry non plausibile per {symbol}: {raw[:60]}")
            return None
        if not _ivan_btc_levels_coherent(direction, entry, sl, tps):
            log.warning(
                f"[IVAN_BTC] Livelli incoerenti {direction} {symbol} entry={entry} "
                f"SL={sl} TP={tps}, scartato (LEVELS_INCOHERENT): {raw[:60]}"
            )
            return None
        if not tps:
            log.warning(f"[IVAN_BTC] Setup senza TP, apertura con solo SL (OPEN_SL_ONLY): {raw[:60]}")
        audience = re.search(_IVAN_BTC_AUDIENCE_RE, folded) is not None
        last = state.ivan_btc_trades.get(symbol)
        # "Aggiungiamo una entry qui" nel corpo del setup, o un nuovo setup nello
        # stesso verso di quello ancora in corso ("Size PICCOLE" + "Entriamo di
        # nuovo da qui" un secondo dopo): posizione in più. Le ripubblicazioni
        # "per i nuovi entrati" non lo sono: senza allow_stack l'EA, se è già
        # in posizione, aggiorna solo SL/TP.
        same_dir_recent = (
            isinstance(last, dict)
            and last.get("direction") == direction
            and isinstance(last.get("ts"), (int, float))
            and (time.time() - float(last["ts"])) <= IVAN_BTC_SETUP_ACTIVE_SEC
        )
        stack = not audience and (
            bool(re.search(_IVAN_BTC_STACK_RE, folded)) or same_dir_recent
        )
        if stack and _ivan_btc_reentry_is_repeat(last, entry, symbol):
            log.info(f"[IVAN_BTC] Aggiunta già emessa di recente, ignorata: {raw[:60]}")
            return None
        log.info(
            f"[IVAN_BTC] OPEN {direction} {symbol} @ {entry} TP={tps} SL={sl} stack={stack}"
        )
        signal = {
            "action":      "OPEN",
            "direction":   direction,
            "symbol":      symbol,
            "entry":       entry,
            "tp_levels":   tps,
            "sl":          sl,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        if stack:
            signal["allow_stack"] = True
        setup_entry = entry
        if stack and last and isinstance(last.get("setup_entry"), (int, float)):
            setup_entry = float(last["setup_entry"])
        state.set_ivan_btc_trade({**signal, "setup_entry": setup_entry})
        return signal

    target = _ivan_btc_target_symbol(folded, state)

    # Chiusure: "Chiduamo quasi tutto su BTC" lascia qualcosa aperto
    # (keep=BEST), "chiudiamo tutto" chiude il simbolo.
    if re.search(_IVAN_BTC_DEFERRED_CLOSE_RE, folded) and (
        match_selective_close_intent(folded) or match_close_all_intent(folded)[0]
    ):
        log.info(f"[IVAN_BTC] Chiusura annunciata ma non operativa, ignorata: {raw[:60]}")
        return None
    if target is not None:
        partial = re.search(r"\bQUASI\s+TUTT[OE]\b|\bQUALCOSINA\b|\bQUALCOSA\s+(?:OPEN|APERT[AO])\b", folded)
        close_verb_partial = re.search(
            r"\b(?:CHIUDIAMO|CHIDUAMO|CHIUDAMO|CHIUDIAM|CHIUDO|CHIUDETE|CHIUDIAMONE)\s+"
            r"(?:QUASI\s+TUTT[OE]|LA\s+MAGGIOR\s+PARTE|BUONA\s+PARTE)\b",
            folded,
        )
        if partial and (close_verb_partial or match_close_all_intent(folded)[0]):
            state.pop_close_price_pending(ch["id"])
            log.info(f"[IVAN_BTC] CLOSE_SELECTIVE keep=BEST {target}: {raw[:60]}")
            return {
                "action":      "CLOSE_SELECTIVE",
                "keep":        "BEST",
                "symbol":      target,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }
        close_sig = _maybe_close_from_text(folded, ch, raw, state, symbol=target)
        if close_sig:
            return close_sig

    if _ivan_be_ordered(folded):
        if target is None:
            log.warning(f"[IVAN_BTC] BE senza setup precedente: {raw[:60]}")
            return None
        last = state.ivan_btc_trades.get(target)
        be_price = _ivan_setup_entry(last)
        log.info(f"[IVAN_BTC] CHECK_AND_BE {target} be_price={be_price}: {raw[:60]}")
        signal = {
            "action":      "CHECK_AND_BE",
            "symbol":      target,
            "tp_index":    1,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        if be_price is not None:
            signal["be_price"] = be_price
        return signal

    # "Stop loss a 63.000": nuovo SL esplicito sull'ultimo simbolo.
    words = re.findall(r"[A-Z]+", folded)
    m_sl = re.search(_IVAN_BTC_MOVE_SL_RE, folded)
    if m_sl and target is not None and len(words) <= 8 and not re.search(r"\bBE\b", folded):
        new_sl = _ivan_btc_price(m_sl.group(1), target)
        if new_sl is not None:
            last = state.ivan_btc_trades.get(target)
            direction = (last or {}).get("direction")
            if last:
                state.set_ivan_btc_trade({**last, "sl": new_sl})
            log.info(f"[IVAN_BTC] UPDATE_SL {target} {direction} SL={new_sl}")
            return {
                "action":      "UPDATE_SL",
                "direction":   direction,
                "symbol":      target,
                "new_sl":      new_sl,
                "magic_base":  ch["magic_base"],
                "raw_message": raw,
            }

    # Rientro / aggiunta senza setup completo: riapre l'ultimo setup del simbolo.
    if _is_reentry_intent(folded) or re.search(_IVAN_BTC_STACK_RE, folded):
        if _is_deferred_reentry(folded):
            log.info(f"[IVAN_BTC] Rientro annunciato ma non operativo, ignorato: {raw[:60]}")
            return None
        has_price = any(
            _ivan_btc_price(tok, target) is not None
            for tok in re.findall(_IVAN_BTC_PRICE_RE, folded)
        ) if target else False
        if not (
            has_price
            or re.search(_IVAN_BTC_REENTRY_ORDER_RE, folded)
            or re.search(_REENTRY_IMMEDIATE, folded)
        ):
            log.info(f"[IVAN_BTC] Rientro narrativo, ignorato (REENTRY_NARRATIVE): {raw[:60]}")
            return None
        if re.search(_IVAN_BTC_AUDIENCE_RE, folded):
            log.info(f"[IVAN_BTC] Rientro rivolto ai nuovi entrati, ignorato (AUDIENCE): {raw[:60]}")
            return None
        if target is None:
            log.warning(f"[IVAN_BTC] Rientro senza setup precedente: {raw[:60]}")
            return None
        last = state.ivan_btc_trades.get(target)
        if not last or not last.get("direction"):
            log.warning(f"[IVAN_BTC] Rientro senza setup {target}: {raw[:60]}")
            return None
        direction = last["direction"]
        m_dir = re.search(rf"\b{_IVAN_BTC_DIR_RE}\b", folded)
        if m_dir and _ivan_btc_direction(m_dir.group(1)) != direction:
            log.warning(
                f"[IVAN_BTC] Rientro {m_dir.group(1)} contrario al setup {direction} "
                f"{target}, ignorato (REENTRY_DIRECTION_MISMATCH): {raw[:60]}"
            )
            return None
        entry = None
        for tok in re.findall(_IVAN_BTC_PRICE_RE, folded):
            entry = _ivan_btc_price(tok, target)
            if entry is not None:
                break
        last_ref = _ivan_entry_ref(last)
        if entry is None:
            entry = last_ref
        tps = list(last.get("tp_levels") or [])
        sl = last.get("sl")
        if entry is not None:
            tps = [tp for tp in tps if (tp > entry if direction == "BUY" else tp < entry)]
            if sl is not None and (sl >= entry if direction == "BUY" else sl <= entry):
                sl = None
        if _ivan_btc_reentry_is_repeat(last, entry, target):
            log.info(f"[IVAN_BTC] Rientro già emesso di recente, ignorato: {raw[:60]}")
            return None
        log.info(
            f"[IVAN_BTC] OPEN (rientro) {direction} {target} @ {entry} TP={tps} SL={sl}"
        )
        signal = {
            "action":      "OPEN",
            "direction":   direction,
            "symbol":      target,
            "entry":       entry,
            "tp_levels":   tps,
            "sl":          sl,
            "allow_stack": True,
            "magic_base":  ch["magic_base"],
            "raw_message": raw,
        }
        state.set_ivan_btc_trade({**signal, "setup_entry": _ivan_setup_entry(last)})
        return signal

    return None


# ─────────────────────────────────────────────────────────────────────────────
# MAPPA PARSER
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# PARSER HYBRID — Hybrid | Setup Gold / Hybrid | Setup Forex
# ─────────────────────────────────────────────────────────────────────────────
#
# Segnale (a mercato, TP "open" = runner senza TP):
#   "▲ Buy xauusd.pro 4124 / Sl: 4119 (50 pips) / Tp1: 4129 / Tp2: 4134 / Tp3: open"
#   "🟢BUY CHFJPY 190.128 / TP1 190.760 / TP2 191.420 / TP3 open / SL 189.500 (63 pips)"
# Gestione = reply al segnale: "Noi anticipiamo il tp 1 qui", "Stop loss preso",
# "Noi chiudiamo ora la posizione a 2.3R", "Break even preso". "Tp N preso" è solo
# informativo (BE automatico nell'EA dopo la chiusura in profitto della gamba T1).
# "Tp3: open" apre una gamba runner senza TP; l'EDIT del segnale aggiorna SL/TP. Analisi e aggiornamenti: nessun segnale.
_HYBRID_OPEN_RE = re.compile(
    r"\b(BUY|SELL)\s+([A-Z]{6})(?:\.[A-Z]+)?\s+(\d+(?:[.,]\d+)?)\b")
_HYBRID_PENDING_RE = re.compile(r"\b(?:BUY|SELL)\s+(?:LIMIT|STOP)\b")
_HYBRID_SL_RE = re.compile(r"\bSL\s*:?\s*(\d+(?:[.,]\d+)?)")
_HYBRID_TP_RE = re.compile(r"\bTP\s*([1-4])\s*:?\s*(\d+(?:[.,]\d+)?|OPEN)")
_HYBRID_TRADES: dict[tuple[str, int], dict] = {}
_HYBRID_LAST: dict[str, dict] = {}


def hybrid_forget_signal(ch: dict, msg_id: int | None) -> None:
    """Un OPEN Hybrid scartato dalla validazione (es. EURGBP 27/10: entry 0.73675
    per refuso) non deve bloccare l'EDIT correttivo come "segnale già aperto"."""
    if msg_id is None:
        return
    tag = ch.get("id", "HYBRID")
    trade = _HYBRID_TRADES.pop((tag, int(msg_id)), None)
    if trade is not None and _HYBRID_LAST.get(tag) is trade:
        _HYBRID_LAST.pop(tag, None)


def _hybrid_target(ch: dict, reply_to: int | None) -> dict | None:
    if reply_to is not None:
        t = _HYBRID_TRADES.get((ch["id"], int(reply_to)))
        if t:
            return t
    return _HYBRID_LAST.get(ch["id"])


def _hybrid_edit_levels(ch: dict, trade: dict, direction: str, symbol: str,
                        sl: float, tps: list[float], raw: str) -> dict | None:
    """EDIT del messaggio di un segnale già aperto (4/11: SL 4058 -> 4052): solo
    SL/TP nuovi alle posizioni aperte, mai una nuova apertura."""
    tag = ch.get("id", "HYBRID")
    if (direction, symbol) != (trade["direction"], trade["symbol"]):
        log.warning(f"[{tag}] EDIT cambia {trade['direction']} {trade['symbol']} -> "
                    f"{direction} {symbol} su un segnale già aperto, ignorato: {raw[:60]}")
        return None
    if sl == trade.get("sl") and tps == trade.get("tp_levels"):
        log.info(f"[{tag}] EDIT senza cambi di SL/TP, ignorato: {raw[:60]}")
        return None
    log.info(f"[{tag}] EDIT livelli {symbol}: SL {trade.get('sl')} -> {sl}, "
             f"TP {trade.get('tp_levels')} -> {tps}")
    trade["sl"], trade["tp_levels"] = sl, tps
    return {
        "action":       "UPDATE_OPEN",
        "levels_only":  True,
        "direction":    direction,
        "symbol":       symbol,
        "entry":        trade["entry"],
        "tp_levels":    tps,
        "runner_legs":  trade.get("runner_legs", 0),
        "sl":           sl,
        "magic_base":   ch["magic_base"],
        "raw_message":  raw,
    }


def parser_hybrid(text: str, ch: dict, state: BridgeState | None = None,
                  reply_to: int | None = None, msg_id: int | None = None,
                  is_edit: bool = False) -> dict | None:
    raw = text.strip()
    upper = strip_md(raw).upper()
    tag = ch.get("id", "HYBRID")

    m_open = _HYBRID_OPEN_RE.search(upper)
    if m_open and _HYBRID_SL_RE.search(upper):
        if _HYBRID_PENDING_RE.search(upper):
            log.warning(f"[{tag}] Ordine pendente non supportato: {raw[:60]}")
            return None
        direction = m_open.group(1)
        symbol = normalize_symbol(m_open.group(2))
        entry = pf(m_open.group(3))
        sl = pf(_HYBRID_SL_RE.search(upper).group(1))
        tp_raw = sorted(_HYBRID_TP_RE.findall(upper))
        tps = [pf(v) for _, v in tp_raw if v != "OPEN"]
        tps = [v for v in tps if v is not None]
        # "Tp3: open": gamba runner senza TP (SL come le altre, BE dopo il TP1).
        runner = 1 if tps and any(v == "OPEN" for _, v in tp_raw) else 0
        if entry is None or sl is None:
            return None
        if (direction == "BUY" and sl >= entry) or (direction == "SELL" and sl <= entry):
            log.warning(f"[{tag}] SL dal lato sbagliato, nessun segnale: {raw[:60]}")
            return None
        known = _HYBRID_TRADES.get((tag, int(msg_id))) if is_edit and msg_id is not None else None
        if known is not None:
            return _hybrid_edit_levels(ch, known, direction, symbol, sl, tps, raw)
        trade = {"symbol": symbol, "direction": direction, "entry": entry,
                 "sl": sl, "tp_levels": tps, "runner_legs": runner}
        if msg_id is not None:
            _HYBRID_TRADES[(tag, int(msg_id))] = trade
        _HYBRID_LAST[tag] = trade
        log.info(f"[{tag}] OPEN {direction} {symbol} @ {entry} TP={tps}"
                 f"{' +runner' if runner else ''} SL={sl}")
        return {
            "action":       "OPEN",
            "direction":    direction,
            "symbol":       symbol,
            "entry":        entry,
            "tp_levels":    tps,
            "runner_legs":  runner,
            "sl":           sl,
            "magic_base":   ch["magic_base"],
            "raw_message":  raw,
        }

    if len(upper) > 160:
        return None
    target = _hybrid_target(ch, reply_to)
    if not target:
        return None
    base = {"symbol": target["symbol"], "direction": target["direction"],
            "magic_base": ch["magic_base"], "raw_message": raw}

    m_ant = re.search(r"ANTICIP\w*\s+(?:QUA\s+|QUI\s+)?(?:IL\s+)?(?:NOSTRO\s+)?TP\s*(\d)", upper)
    if m_ant:
        log.info(f"[{tag}] CHECK_AND_CLOSE_TP{m_ant.group(1)} {target['symbol']}: {raw[:60]}")
        return {"action": "CHECK_AND_CLOSE_TP", "tp_index": int(m_ant.group(1)), **base}
    sl_word = r"(?:STOP\s*-?\s*LOSS|STOPLOSS|\bSL\b)"
    if re.search(rf"(?:SPOST|PORT|CORRE|ERRORE|AGGIORN)\w*.*{sl_word}|{sl_word}.*\bÈ\b", upper):
        if re.search(r"BREAK\s*-?\s*EVEN|BREAKEVEN|\bBE\b|INGRESSO|ENTRATA", upper):
            log.info(f"[{tag}] CHECK_AND_BE {target['symbol']} (SL a BE): {raw[:60]}")
            return {"action": "CHECK_AND_BE", "tp_index": 1, **base}
        m_px = re.search(rf"{sl_word}\D{{0,12}}?(\d+(?:[.,]\d+)?)\b", upper)
        new_sl = pf(m_px.group(1)) if m_px else None
        if new_sl is None:
            log.info(f"[{tag}] Correzione SL senza prezzo, ignorata: {raw[:60]}")
            return None
        ref = target.get("entry")
        if ref and abs(new_sl - ref) / ref > 0.03:
            log.warning(f"[{tag}] SL {new_sl} troppo lontano dall'entry {ref}, ignorato: {raw[:60]}")
            return None
        log.info(f"[{tag}] UPDATE_SL {target['symbol']} SL={new_sl}: {raw[:60]}")
        return {"action": "UPDATE_SL", "new_sl": new_sl, **base}
    if re.search(
        rf"^\W*{sl_word}\W*$|{sl_word}\s+PRES|(?:ANDAT\w*|ANDANDO|FINIT\w*)\s+(?:IN|A)\s+{sl_word}"
        rf"|{sl_word}\s+E\s+SETUP\s+INVALIDATO", upper):
        log.info(f"[{tag}] CHECK_AND_CLOSE {target['symbol']} (stop preso): {raw[:60]}")
        return {"action": "CHECK_AND_CLOSE", **base}
    if re.search(r"\bCHIUD\w*\b|\bSI\s+CHIUDE\b", upper) and not re.search(
            r"GIORNATA|SETTIMANA|\bPARTE\b|PARZIAL|PER\s+CHI|CHI\s+VUOLE|IMPOSTATE|PU[OÒ]\s+CHIUDER", upper):
        log.info(f"[{tag}] CLOSE_ALL_SYMBOL {target['symbol']}: {raw[:60]}")
        return {"action": "CLOSE_ALL_SYMBOL", **base}
    if re.search(r"BREAK\s*-?\s*EVEN\s+PRES", upper):
        log.info(f"[{tag}] CHECK_AND_BE {target['symbol']}: {raw[:60]}")
        return {"action": "CHECK_AND_BE", "tp_index": 1, **base}
    return None


# ─────────────────────────────────────────────────────────────────────────────
# PARSER CH_GOLDCLUB — GOLD CLUB ITALY (VIP)
# Formati e interpretazione: docs/GOLDCLUB.md, campioni in docs/fixtures/goldclub_samples.txt.
# ─────────────────────────────────────────────────────────────────────────────

_GC_CCY = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "XAU", "XAG")
_GC_PX = r"\d[\d ]{0,6}(?:[.,]\d+)?"
_GC_HEADER_RE = re.compile(
    r"\b(GOLD|[A-Z]{6})\s+(BUY|SELL)\b(?:\s+NOW\b)?(?:[ \t]*[@:]?[ \t]*(" + _GC_PX + r"))?"
)
_GC_TP_RE = re.compile(r"\bTP[ \t]*(\d(?!\d))?[ \t]*[:\-—=]?[ \t]*(OPEN\b|" + _GC_PX + r")")
_GC_SL_RE = re.compile(r"(?:\bSL\b|\bSTOP[ \t]*LOSS\b|\bSTOPLOSS\b)[ \t]*[:\-—=]?[ \t]*(?:(?:EDITAT|SPOSTAT|MODIFICAT)\w*[ \t]+)?(?:A[ \t]+)?(" + _GC_PX + r")")
_GC_SYMBOL_WORDS = {
    "XAUUSD": r"\bXAU\w*|\bGOLD\b|\bORO\b",
    "EURUSD": r"\bEURUSD\b|\bEUR[ \t]*USD\b|\bEURO[ \t]*DOLLARO\b",
}
# "per chi vuole", "chi non vuole rischiare può chiudere", "se soddisfatti":
# scelte lasciate al singolo, non istruzioni meccaniche.
_GC_OPTIONAL_RE = re.compile(
    r"PER\s+CHI\s+(?:VUOLE|VOLESSE)|\bCHI\s+VUOLE\b|\bSE\s+VOLETE\b|CHI\s+NON\s+VUOLE"
    r"|SE\s+NON\s+VOLETE|\bPU[OÒ]\s+(?:METTERE|CHIUDERE|ENTRARE)|\bVALUTATE\b"
    r"|SE\s+SODDISFATT|\bSE\s+PREFERITE\b|\bCONSIGLI\w*|\bSE\s+AVETE\b"
)
_GC_BE_RE = re.compile(r"(?:^|[^A-Z])(?:BE|BREAK\s*-?\s*EVEN|BREAKEVEN)(?:$|[^A-Z])")
_GC_BE_DESCRIPTIVE_RE = re.compile(
    r"TORNAT\w*\s+A\s+BE|\bSUL\s+BE\b|\bIN\s+BE\b|\bBE\s+(?:HIT|PRES)|PRES\w*\s+(?:IL\s+)?BE"
    r"|CHIUS\w*\s+A\s+BE|\bA\s+BE\s+O\s+QUASI|QUASI\s+A\s+BE"
)
_GC_SL_TO_ENTRY_RE = re.compile(
    r"(?:SPOST|PORT|METT)\w*\s+(?:LO\s+)?(?:STOP(?:\s*LOSS)?|SL)\s+(?:AL|A)\s+"
    r"(?:PREZZO\s+DI\s+(?:INGRESSO|ENTRATA)|BE\b|BREAK)"
)
_GC_CLOSE_RE = re.compile(
    r"\bCHIUDETE\b|\bCHIUDERE\s+(?:ORA|ADESSO|SUBITO|TUTTO)|\bCHIUDIAMO\s+(?:ORA|ADESSO|SUBITO|TUTTO|QUI)\b"
    r"|\bCHIUSURA\s+TOTALE\b"
)
_GC_CLOSE_NOT_OPERATIVE_RE = re.compile(
    r"GIORNATA|SETTIMANA|\bIN\s+PROFIT|COMUNQUE|\bMERCAT\w*\s+(?:CHIUS|CHIUD)|\bNEWS\b|\bNFP\b|\bFOMC\b|\bCPI\b"
)
_GC_EDIT_WORD_RE = re.compile(
    r"EDITAT|EDITIAMO|ERRORE|BATTITURA|CORRETT|MODIFICHIAMO|AGGIUNGO|AGGIORNIAMO|\bSEGNALE\s+EDIT"
)
_GC_ENTRY_FIX_RE = re.compile(
    r"(?:ERA\s+A|INGRESSO\s+(?:A|DI|È|E')?|ENTRY\s*[:@]?)\s*(" + _GC_PX + r")|^\s*\*\s*(" + _GC_PX + r")\s*$"
)
_GC_FINAL_TARGET_RE = re.compile(r"TARGET\s+FINALE\s+(?:AL\s+PREZZO\s+DI\s+|A\s+)?(" + _GC_PX + r")")

GC_PENDING_MAX_SEC = 5 * 60           # setup spezzato su più messaggi / refuso di ingresso
GC_CORRECTION_MAX_SEC = 60 * 60       # correzione livelli senza reply
GC_MGMT_MAX_SEC = 12 * 3600           # BE/chiusure riferite all'ultimo setup
GC_EDIT_OPEN_MAX_SEC = 10 * 60        # EDIT di un setup mai visto (restart): apri solo se recente

_GC_TRADES: dict[tuple[str, int], dict] = {}
_GC_LAST: dict[str, dict] = {}
_GC_PENDING: dict[str, dict] = {}
_GC_HYDRATED: set[str] = set()
GC_STATE_TTL_SEC = 24 * 3600
_GC_STATE_KEYS = ("symbol", "direction", "entry", "sl", "tp_levels", "runner_legs", "ts")


def gc_reset_state() -> None:
    _GC_TRADES.clear()
    _GC_LAST.clear()
    _GC_PENDING.clear()
    _GC_HYDRATED.clear()


def _gc_hydrate(tag: str, state: BridgeState | None, now: float) -> None:
    """Dopo un restart ricarica i setup aperti: l'EDIT di un setup già eseguito
    resta un UPDATE_OPEN e non diventa un secondo OPEN."""
    if state is None or tag in _GC_HYDRATED:
        return
    _GC_HYDRATED.add(tag)
    for key, t in (getattr(state, "gc_trades", None) or {}).items():
        k_tag, _, mid = key.rpartition("|")
        if (k_tag == tag and mid.isdigit() and isinstance(t.get("ts"), (int, float))
                and now - t["ts"] <= GC_STATE_TTL_SEC):
            _GC_TRADES.setdefault((tag, int(mid)), dict(t))
    mine = [t for (k, _), t in _GC_TRADES.items() if k == tag]
    if mine and tag not in _GC_LAST:
        _GC_LAST[tag] = max(mine, key=lambda x: x["ts"])


def _gc_persist(tag: str, state: BridgeState | None, now: float) -> None:
    if state is None or not hasattr(state, "set_gc_trades"):
        return
    keep = {k: v for k, v in state.gc_trades.items() if not k.startswith(tag + "|")}
    for (k, mid), t in _GC_TRADES.items():
        if k == tag and now - t["ts"] <= GC_STATE_TTL_SEC:
            keep[f"{tag}|{mid}"] = {x: t.get(x) for x in _GC_STATE_KEYS}
    state.set_gc_trades(keep)


def gc_forget_signal(ch: dict, msg_id: int | None, state: BridgeState | None = None) -> None:
    """OPEN scartato dalla validazione: l'EDIT correttivo deve poterlo riaprire."""
    if msg_id is None:
        return
    tag = ch.get("id", "CH_GOLDCLUB")
    trade = _GC_TRADES.pop((tag, int(msg_id)), None)
    if trade is not None and _GC_LAST.get(tag) is trade:
        _GC_LAST.pop(tag, None)
    if trade is not None:
        _gc_persist(tag, state, time.time())


def _gc_symbol(token: str) -> str | None:
    s = normalize_symbol(token)
    if s == "XAUUSD":
        return s
    if len(s) == 6 and s[:3] in _GC_CCY and s[3:] in _GC_CCY and s[:3] != s[3:]:
        return s
    return None


def _gc_price(token: str | None, symbol: str) -> float | None:
    """'41 75' -> 4175 (spazio interno); se non plausibile prova il primo gruppo
    ('3564 50' = prezzo + pips)."""
    if not token:
        return None
    tok = token.strip()
    for cand in (tok.replace(" ", ""), tok.split(" ")[0]):
        v = pf(cand)
        if v is None:
            continue
        if symbol in ("XAUUSD", "GOLD"):
            ok = 1000 <= v <= 10000
        elif symbol.endswith("JPY"):
            ok = 50 <= v <= 400
        else:
            ok = 0.3 <= v <= 3.0
        if ok:
            return v
    return None


def _gc_levels(upper: str, symbol: str) -> tuple[dict[int, float], list[float], int, float | None]:
    """TP numerati {n: prezzo}, TP non numerati in ordine, gambe OPEN, SL."""
    numbered: dict[int, float] = {}
    plain: list[float] = []
    runner = 0
    for idx, tok in _GC_TP_RE.findall(upper):
        if tok.startswith("OPEN"):
            runner = 1
            continue
        v = _gc_price(tok, symbol)
        if v is None:
            continue
        if idx:
            numbered.setdefault(int(idx), v)
        else:
            plain.append(v)
    sl = None
    for tok in _GC_SL_RE.findall(upper):
        sl = _gc_price(tok, symbol)
        if sl is not None:
            break
    return numbered, plain, runner, sl


def _gc_tp_list(numbered: dict[int, float], plain: list[float]) -> list[float]:
    return [numbered[k] for k in sorted(numbered)] + plain


def _gc_coherent(direction: str, entry: float | None, sl: float | None, tps: list[float]) -> bool:
    if entry is None or sl is None:
        return False
    if direction == "BUY":
        return sl < entry and all(tp > entry for tp in tps)
    return sl > entry and all(tp < entry for tp in tps)


def _gc_mentioned_symbol(upper: str) -> str | None:
    for m in re.finditer(r"\b[A-Z]{6}\b", upper):
        s = _gc_symbol(m.group(0))
        if s:
            return s
    for sym, pat in _GC_SYMBOL_WORDS.items():
        if re.search(pat, upper):
            return sym
    return None


def _gc_mentioned_symbols(upper: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"\b[A-Z]{6}\b", upper):
        s = _gc_symbol(m.group(0))
        if s and s not in out:
            out.append(s)
    for sym, pat in _GC_SYMBOL_WORDS.items():
        if sym not in out and re.search(pat, upper):
            out.append(sym)
    return out


def _gc_target(tag: str, reply_to: int | None, symbol: str | None, now: float,
               max_age: float) -> dict | None:
    if reply_to is not None:
        # Reply a un setup scartato, scaduto o sconosciuto: mai ripiegare su un altro trade.
        t = _GC_TRADES.get((tag, int(reply_to)))
        return t if t and now - t["ts"] <= GC_STATE_TTL_SEC else None
    if symbol is not None:
        cands = [t for (k, _), t in _GC_TRADES.items() if k == tag and t["symbol"] == symbol]
        t = max(cands, key=lambda x: x["ts"], default=None)
    else:
        t = _GC_LAST.get(tag)
    if t and now - t["ts"] <= max_age:
        return t
    return None


def _gc_open_signal(ch: dict, trade: dict, raw: str) -> dict:
    return {
        "action":      "OPEN",
        "direction":   trade["direction"],
        "symbol":      trade["symbol"],
        "entry":       trade["entry"],
        "tp_levels":   list(trade["tp_levels"]),
        "runner_legs": trade.get("runner_legs", 0),
        "sl":          trade["sl"],
        # Ogni setup del canale è un trade distinto (anche stesso simbolo/verso
        # mentre il precedente è a BE): senza allow_stack l'EA modificherebbe
        # SL/TP delle posizioni del setup precedente.
        "allow_stack": True,
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }


def _gc_update_signal(ch: dict, trade: dict, raw: str) -> dict:
    return {
        "action":      "UPDATE_OPEN",
        "levels_only": True,
        "direction":   trade["direction"],
        "symbol":      trade["symbol"],
        "entry":       trade["entry"],
        "tp_levels":   list(trade["tp_levels"]),
        "runner_legs": trade.get("runner_legs", 0),
        "sl":          trade["sl"],
        "magic_base":  ch["magic_base"],
        "raw_message": raw,
    }


def _gc_register(tag: str, trade: dict, msg_id: int | None) -> None:
    if msg_id is not None:
        _GC_TRADES[(tag, int(msg_id))] = trade
    _GC_LAST[tag] = trade


def _gc_try_open(ch: dict, cand: dict, raw: str, msg_id: int | None) -> dict | None:
    """Apre un setup completo (entry + SL + almeno un TP) e coerente."""
    tag = ch.get("id", "CH_GOLDCLUB")
    tps = cand["tp_levels"]
    if cand.get("entry") is None:
        log.warning(f"[{tag}] Setup senza prezzo di ingresso, scartato (ENTRY_MISSING): {raw[:60]}")
        cand["reason"] = "ENTRY_MISSING"
        return None
    if cand.get("sl") is None or not tps:
        cand["reason"] = "INCOMPLETE"
        return None
    if not _gc_coherent(cand["direction"], cand["entry"], cand["sl"], tps):
        log.warning(
            f"[{tag}] Livelli incoerenti {cand['direction']} {cand['symbol']} entry={cand['entry']} "
            f"SL={cand['sl']} TP={tps}, scartato (LEVELS_INCOHERENT): {raw[:60]}"
        )
        cand["reason"] = "LEVELS_INCOHERENT"
        return None
    cand.pop("reason", None)
    _gc_register(tag, cand, msg_id if msg_id is not None else cand.get("msg_id"))
    _GC_PENDING.pop(tag, None)
    log.info(
        f"[{tag}] OPEN {cand['direction']} {cand['symbol']} @ {cand['entry']} TP={tps}"
        f"{' +runner' if cand.get('runner_legs') else ''} SL={cand['sl']}"
    )
    return _gc_open_signal(ch, cand, raw)


def _gc_apply_levels(trade: dict, numbered: dict[int, float], plain: list[float],
                     sl: float | None, final_tp: float | None) -> bool:
    tps = list(trade["tp_levels"])
    for n in sorted(numbered):
        if 1 <= n <= len(tps):
            tps[n - 1] = numbered[n]
        elif n == len(tps) + 1:
            tps.append(numbered[n])
    if plain and not numbered and not tps:
        tps = list(plain)
    if final_tp is not None and tps:
        tps[-1] = final_tp
    changed = tps != trade["tp_levels"] or (sl is not None and sl != trade["sl"])
    if changed:
        trade["tp_levels"] = tps
        if sl is not None:
            trade["sl"] = sl
    return changed


def parser_gold_club(text: str, ch: dict, state: BridgeState | None = None,
                     reply_to: int | None = None, msg_id: int | None = None,
                     is_edit: bool = False, msg_ts: float | None = None,
                     now: float | None = None) -> dict | None:
    tag = ch.get("id", "CH_GOLDCLUB")
    now = time.time() if now is None else now
    _gc_hydrate(tag, state, now)
    sig = _parser_gold_club(text, ch, reply_to, msg_id, is_edit, msg_ts, now)
    if sig is not None:
        _gc_persist(tag, state, now)
    return sig


def _parser_gold_club(text: str, ch: dict, reply_to: int | None, msg_id: int | None,
                      is_edit: bool, msg_ts: float | None, now: float) -> dict | None:
    raw = (text or "").strip()
    if not raw:
        return None
    tag = ch.get("id", "CH_GOLDCLUB")
    msg_ts = now if msg_ts is None else msg_ts
    upper = fold_accents(strip_md(raw).upper()).replace("—", "-")

    # 1) Setup: "XAUUSD BUY NOW 4340 / TP1 .. TP3 [TP4|TP4 OPEN] / SL ..".
    m_head = None
    for m in _GC_HEADER_RE.finditer(upper):
        if _gc_symbol(m.group(1)):
            m_head = m
            break
    if m_head is not None:
        symbol = _gc_symbol(m_head.group(1))
        direction = m_head.group(2)
        entry = _gc_price(m_head.group(3), symbol)
        numbered, plain, runner, sl = _gc_levels(upper[m_head.end():], symbol)
        tps = _gc_tp_list(numbered, plain)
        runner = runner if tps else 0

        known = _GC_TRADES.get((tag, int(msg_id))) if (is_edit and msg_id is not None) else None
        if known is not None:
            if (direction, symbol) != (known["direction"], known["symbol"]):
                log.warning(f"[{tag}] EDIT cambia simbolo/verso di un setup aperto, ignorato: {raw[:60]}")
                return None
            if sl is None or not tps:
                return None
            if sl == known["sl"] and tps == known["tp_levels"]:
                log.info(f"[{tag}] EDIT senza cambi di SL/TP, ignorato: {raw[:60]}")
                return None
            if not _gc_coherent(direction, known["entry"], sl, tps):
                log.warning(f"[{tag}] EDIT con livelli incoerenti, ignorato: {raw[:60]}")
                return None
            log.info(f"[{tag}] EDIT livelli {symbol}: SL {known['sl']} -> {sl}, "
                     f"TP {known['tp_levels']} -> {tps}")
            known["sl"], known["tp_levels"] = sl, tps
            return _gc_update_signal(ch, known, raw)

        if is_edit and now - msg_ts > GC_EDIT_OPEN_MAX_SEC:
            log.info(f"[{tag}] EDIT di un setup vecchio mai aperto, ignorato (EDIT_STALE): {raw[:60]}")
            return None
        cand = {"symbol": symbol, "direction": direction, "entry": entry, "sl": sl,
                "tp_levels": tps, "runner_legs": runner, "ts": msg_ts, "msg_id": msg_id}
        if sl is None or not tps:
            if entry is not None:
                _GC_PENDING[tag] = cand
                log.info(f"[{tag}] Setup incompleto {direction} {symbol} @ {entry}, attendo SL/TP: {raw[:60]}")
            return None
        sig = _gc_try_open(ch, cand, raw, msg_id)
        if sig is None and cand.get("reason") == "LEVELS_INCOHERENT":
            _GC_PENDING[tag] = cand   # "errore di battitura prezzo di ingresso": correzione a seguire
        return sig

    if len(upper) > 400:
        return None

    pending = _GC_PENDING.get(tag)
    if pending and now - pending["ts"] > GC_PENDING_MAX_SEC:
        _GC_PENDING.pop(tag, None)
        pending = None
    sym_hint = _gc_mentioned_symbol(upper)
    reply_trade = _GC_TRADES.get((tag, int(reply_to))) if reply_to is not None else None
    probe = (
        (pending or {}).get("symbol") or (reply_trade or {}).get("symbol") or sym_hint
        or (_GC_LAST.get(tag) or {}).get("symbol") or "XAUUSD"
    )
    numbered, plain, runner, sl = _gc_levels(upper, probe)
    m_entry = _GC_ENTRY_FIX_RE.search(upper)
    m_final = _GC_FINAL_TARGET_RE.search(upper)
    has_levels = bool(numbered or plain or sl is not None or m_final)
    is_result = bool(re.search(r"\bHIT\b|RAGGIUNT|SFONDAT|PRES[OA]\b|STOPPAT|SFIORAT", upper))

    # 2) Setup spezzato / errore di ingresso su messaggi successivi.
    bare_px = bool(re.fullmatch(r"\W*(" + _GC_PX + r")\W*", upper))
    pending_ok = (
        pending is not None
        and reply_to in (None, pending.get("msg_id"))
        and sym_hint in (None, pending["symbol"])
    )
    if pending_ok and not is_result and (has_levels or m_entry or bare_px):
        sym = pending["symbol"]
        n2, p2, r2, sl2 = _gc_levels(upper, sym)
        if sl2 is None and pending.get("sl") is None and re.fullmatch(r"\W*(" + _GC_PX + r")\W*", upper):
            sl2 = _gc_price(upper.strip(" \t\n*-"), sym)   # "Sl" e il prezzo nel messaggio dopo
        if m_entry:
            e = _gc_price(m_entry.group(1) or m_entry.group(2), sym)
            if e is not None:
                pending["entry"] = e
        for k, v in n2.items():
            if 1 <= k <= len(pending["tp_levels"]):
                pending["tp_levels"][k - 1] = v
            elif k == len(pending["tp_levels"]) + 1:
                pending["tp_levels"].append(v)
        if p2 and not n2:
            pending["tp_levels"].extend(p2)
        if sl2 is not None:
            pending["sl"] = sl2
        pending["runner_legs"] = pending.get("runner_legs", 0) or r2
        sig = _gc_try_open(ch, pending, raw, pending.get("msg_id"))
        if sig is None:
            log.info(f"[{tag}] Setup {pending['symbol']} ancora incompleto/incoerente, attendo: {raw[:60]}")
        return sig

    # 3) Correzioni di un setup aperto: "Editato Tp1 3971 Tp2 3967", "SL 4004 editato",
    #    "Errore di battitura tp3 3589", "modifichiamo il target finale al prezzo di 159.955".
    if has_levels and not is_result:
        corr_age = GC_CORRECTION_MAX_SEC if (_GC_EDIT_WORD_RE.search(upper) or reply_to) else GC_PENDING_MAX_SEC
        target = _gc_target(tag, reply_to, sym_hint, now, corr_age)
        if target is not None:
            symbol = target["symbol"]
            n2, p2, _, sl2 = _gc_levels(upper, symbol)
            final_tp = _gc_price(m_final.group(1), symbol) if m_final else None
            before = (target["sl"], list(target["tp_levels"]))
            if not _gc_apply_levels(target, n2, p2, sl2, final_tp):
                return None
            if not _gc_coherent(target["direction"], target["entry"], target["sl"], target["tp_levels"]):
                target["sl"], target["tp_levels"] = before
                log.warning(f"[{tag}] Correzione livelli incoerente, ignorata: {raw[:60]}")
                return None
            log.info(f"[{tag}] Correzione {symbol}: SL {before[0]} -> {target['sl']}, "
                     f"TP {before[1]} -> {target['tp_levels']}")
            return _gc_update_signal(ch, target, raw)
    if m_entry and not has_levels:
        log.info(f"[{tag}] Correzione prezzo di ingresso su posizione già aperta, ignorata: {raw[:60]}")
        return None

    # 4) Gestione. Daniele (05/12): i BE si eseguono sempre, anche "per chi vuole" o
    # consigliati; le chiusure facoltative ("chi vuole può chiudere") no.
    if len(upper) > 220:
        return None
    optional = bool(_GC_OPTIONAL_RE.search(upper))
    sl_to_entry = bool(_GC_SL_TO_ENTRY_RE.search(upper))
    wants_be = sl_to_entry or (
        bool(_GC_BE_RE.search(upper)) and not _GC_BE_DESCRIPTIVE_RE.search(upper)
    )
    keep = match_selective_close_intent(upper)
    # "chiudere a BE" = stop all'entry, non chiusura a mercato; "non chiudiamo …" non è un'uscita.
    # "chiudete ora a BE o quasi" invece è un'uscita immediata.
    m_be = re.search(r"CHIUD\w*\s+(?:(\w+)\s+)?A\s+(?:BE\b|BREAK\s*-?\s*EVEN\b|BREAKEVEN\b|BREAK\b)"
                     r"([ \t]+(?:ORA|ADESSO|SUBITO)\b|\s+O\s+QUASI\b)?", upper)
    close_at_be = bool(m_be) and m_be.group(1) not in ("ORA", "ADESSO", "SUBITO") and not m_be.group(2)
    negated = bool(re.search(r"\bNON\s+(?:\w+\s+){0,2}CHIUD", upper))
    wants_close = (
        (bool(_GC_CLOSE_RE.search(upper)) or keep is not None)
        and not optional
        and not close_at_be
        and not negated
        and not _GC_CLOSE_NOT_OPERATIVE_RE.search(upper)
    )
    if not (wants_be or wants_close):
        if optional and re.search(r"CHIUD", upper):
            log.info(f"[{tag}] Chiusura facoltativa, nessuna azione (OPTIONAL): {raw[:60]}")
        return None
    symbols = _gc_mentioned_symbols(upper) if reply_to is None else []
    if reply_to is None and not symbols and re.search(
            r"TRADE\s+APERT|POSIZIONI\s+APERT|OPERAZIONI\s+APERT|\bTUTT[OIE]\b", upper):
        # "mettete a be se avete trade aperti" / "chiudete tutto": ogni simbolo con un setup recente.
        recent = sorted((t for (k, _), t in _GC_TRADES.items()
                         if k == tag and now - t["ts"] <= GC_MGMT_MAX_SEC), key=lambda x: -x["ts"])
        symbols = list(dict.fromkeys(t["symbol"] for t in recent))
    if len(symbols) > 1:
        # "USDJPY e USDCAD chiusura totale": stessa azione su ogni simbolo con un setup recente.
        targets = [t for t in (_gc_target(tag, None, sym, now, GC_MGMT_MAX_SEC) for sym in symbols) if t]
    else:
        t = _gc_target(tag, reply_to, sym_hint, now, GC_MGMT_MAX_SEC)
        targets = [t] if t else []
    if not targets:
        log.info(f"[{tag}] Gestione senza setup recente, ignorata: {raw[:60]}")
        return None
    target = targets[0]
    base = {"symbol": target["symbol"], "direction": target["direction"],
            "magic_base": ch["magic_base"], "raw_message": raw}
    if len(targets) > 1:
        base["symbols"] = ",".join(t["symbol"] for t in targets)
    sym_log = base.get("symbols", target["symbol"])
    if wants_close and not sl_to_entry:
        # Più setup sullo stesso simbolo condividono i magic: la chiusura vale per tutti,
        # salvo qualificatori nel testo ("le peggiori", "la re-entry") come per Ivan.
        if keep is None and match_selective_be_intent(upper) is not None \
                and not re.search(r"\bANCHE\b|\bTUTT[OIE]\b", upper):
            # "chiudete ora solo le entrate più brutte": selettiva che il matcher di chiusura non
            # riconosce; chiudere tutto chiuderebbe anche le entry da lasciare.
            log.warning(f"[{tag}] Chiusura selettiva non riconosciuta, ignorata: {raw[:60]}")
            return None
        if keep is not None:
            if len(targets) > 1:
                log.warning(f"[{tag}] Chiusura selettiva su più simboli ({sym_log}), ambigua: ignorata: {raw[:60]}")
                return None
            log.info(f"[{tag}] CLOSE_SELECTIVE keep={keep} {sym_log}: {raw[:60]}")
            return {"action": "CLOSE_SELECTIVE", "keep": keep, **base}
        log.info(f"[{tag}] CLOSE_ALL_SYMBOL {sym_log}: {raw[:60]}")
        return {"action": "CLOSE_ALL_SYMBOL", **base}
    # be_symbol_only: l'EA (>= 2.40) limita il BE a symbol/symbols; senza, CHECK_AND_BE
    # tocca tutte le posizioni del magic (anche gli altri simboli del canale).
    sig = {"action": "CHECK_AND_BE", "tp_index": 1, "be_symbol_only": True, **base}
    if len(targets) == 1:
        sig["be_price"] = target["entry"]
    scope = match_selective_be_intent(upper)
    if scope is not None:
        if len(targets) > 1:
            # L'EA ordina le entry di tutti i simboli insieme: su più simboli lo scope è ambiguo.
            log.warning(f"[{tag}] BE selettivo su più simboli ({sym_log}), ambiguo: ignorato: {raw[:60]}")
            return None
        sig["scope"] = scope
    log.info(f"[{tag}] CHECK_AND_BE {sym_log} be_price={sig.get('be_price')} scope={scope}: {raw[:60]}")
    return sig

def update_levels_safe(ch_cfg: dict, text: str) -> None:
    """Livelli dalle analisi -> CSV per TG_TradinGoLevels. Mai bloccante per i segnali."""
    lv_cfg = CONFIG.get("levels") or {}
    if not lv_cfg.get("enabled"):
        return
    try:
        import levels_extract
        default = "XAUUSD" if ch_cfg.get("id") == "CH_HYBRIDGOLD" else None
        for f in lv_cfg.get("output_files", []):
            n = levels_extract.update_levels(Path(f), ch_cfg["id"], text, default_symbol=default)
        if n:
            log.info(f"[LEVELS] {ch_cfg['id']}: {n} livelli aggiornati")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[LEVELS] {ch_cfg.get('id')}: {exc}")


PARSERS = {
    "zanni_vip":  parser_zanni_vip,
    "sala_gold":  parser_sala_gold,
    "sala_vip":   parser_sala_vip,
    "sala_oro":   parser_sala_oro,
    "sala_stark": parser_sala_stark,
    "ivan_vip":   parser_ivan_vip,
    "ivan_btc":   parser_ivan_btc,
    "hybrid":     parser_hybrid,
    "gold_club":  parser_gold_club,
    "placeholder": lambda _t, _c: None,
    "sertorio_zones": lambda _t, _c: None,  # analisi -> zone/setup shadow, nessun segnale
}

def get_parser(name: str):
    p = PARSERS.get(name)
    if not p:
        log.warning(f"Parser '{name}' non trovato.")
    return p

# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL MAP
# ─────────────────────────────────────────────────────────────────────────────

def build_channel_map() -> dict:
    return {
        int(ch["telegram_id"]): ch
        for ch in CONFIG["channels"]
        if ch.get("enabled", True)
    }

# ─────────────────────────────────────────────────────────────────────────────
# MAIN BRIDGE
# ─────────────────────────────────────────────────────────────────────────────

async def run_bridge():
    bridge_state, processed_messages = _ensure_runtime()
    tg_cfg = CONFIG["telegram"]
    log.info("=" * 60)
    log.info(f"TG TradinGo Bridge v{BRIDGE_VERSION}")
    log.info(f"Config:  {CONFIG_FILE}")
    log.info(f"Session: {tg_cfg['session_file']}")

    channel_map = build_channel_map()
    active_ids  = list(channel_map.keys())

    if not active_ids:
        log.error("Nessun canale abilitato. Uscita.")
        return

    for cid, cfg in channel_map.items():
        log.info(f"  {cfg['id']} [{cid}] {cfg['name']} (parser: {cfg['parser']})")

    # Interprete LLM per i messaggi di gestione IVAN (config canale "interpreter").
    ivan_llm: dict[int, tuple[InterpreterConfig, IvanInterpreter, IvanMessageBuffer]] = {}
    ivan_llm_tasks: dict[int, asyncio.Task] = {}
    ivan_size_tasks: dict[int, asyncio.Task] = {}
    # Segnali legacy di gestione non scritti sui conti "live": riserva se l'LLM fallisce.
    ivan_llm_fallback: dict[int, list[tuple[dict, dict]]] = {}
    for cid, cfg in channel_map.items():
        if cfg["parser"] != "ivan_vip":
            continue
        icfg = InterpreterConfig.from_channel(cfg)
        if not icfg.enabled:
            continue
        from secrets_store import store as _ss
        if not _ss.get(icfg.api_key_env):
            log.warning(
                f"  {cfg['id']} interpreter abilitato ma {icfg.api_key_env} assente: disattivato"
            )
            continue
        ivan_llm[cid] = (icfg, IvanInterpreter(icfg), IvanMessageBuffer())
        log.info(
            f"  {cfg['id']} interpreter LLM {icfg.model} "
            f"mode={'shadow' if icfg.shadow else 'LIVE'} debounce={icfg.debounce_sec}s "
            f"min_conf={icfg.min_confidence} live_instances={icfg.live_instances or 'ALL'} "
            f"size_upgrade={icfg.size_upgrade}/{icfg.size_window_sec}s"
        )

    def llm_only(icfg: InterpreterConfig):
        return icfg.live_instances or None

    async def ivan_llm_evaluate(cid: int, ch_cfg: dict, meta: dict, delay: float):
        """Dopo il debounce valuta l'insieme dei messaggi in attesa."""
        icfg, interp, buf = ivan_llm[cid]
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            now = time.time()
            context, pending = buf.take_pending(now)
            if not pending or not context:
                return
            last_trade = bridge_state.ivan_last_trade
            res = await asyncio.to_thread(
                interp.interpret, context, last_trade, buf.executed(now)
            )
            fallback = ivan_llm_fallback.pop(cid, [])
            if res.reason.startswith("errore") and fallback and not icfg.shadow:
                for fb_sig, fb_meta in fallback:
                    if write_signal(ch_cfg, dict(fb_sig), dict(fb_meta), only=llm_only(icfg)):
                        log.warning(
                            f"[IVAN_LLM] interprete in errore: riserva parser "
                            f"{fb_sig.get('action')} sui conti live"
                        )
                return
            signal = interpretation_to_signal(res, ch_cfg, last_trade, context[-1])
            if signal:
                buf.mark_executed(now, describe_signal(signal))
            append_bridge_event(CONFIG, {
                "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "channel_id": ch_cfg["id"],
                "chat_id": cid,
                "message_id": pending[-1],
                "event_type": "LLM",
                "raw_text": " | ".join(context[-3:]),
                "outcome": ("LLM_SHADOW" if icfg.shadow else "LLM_EMITTED") if signal else "LLM_NONE",
                "action": (signal or {}).get("action"),
                "payload": signal,
                "llm": res.raw,
            })
            if not signal:
                return
            if icfg.shadow:
                log.info(
                    f"[IVAN_LLM shadow] would -> {signal['action']} "
                    f"scope={signal.get('scope')} keep={signal.get('keep')} "
                    f"new_sl={signal.get('new_sl')} new_tp={signal.get('new_tp')}"
                )
                return
            meta = {**meta, "message_id": pending[-1], "event_type": "LLM"}
            if write_signal(ch_cfg, signal, meta, only=llm_only(icfg)):
                log.info(f"[IVAN_LLM] EMESSO {signal['action']} ({res.reason[:60]})")
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.error(f"[IVAN_LLM] errore: {e}\n{traceback.format_exc()}")

    async def ivan_size_watch(cid: int, ch_cfg: dict, setup: dict, meta: dict, t0: float):
        """Size prudenziale: il setup è aperto a size media; se nella finestra Ivan
        non dà indicazioni di size/rischio, un secondo ordine porta a size piena
        (l'EA lo apre solo con prezzo nel range o migliore)."""
        icfg, _, buf = ivan_llm[cid]
        try:
            await asyncio.sleep(float(icfg.size_window_sec))
            now = time.time()
            msgs = buf.messages_since(t0)
            executed = buf.executed(now)
            if buf.flat or executed:
                size, reason, source = "KEEP", f"gestione già eseguita: {executed}", "state"
            else:
                dec = await asyncio.to_thread(classify_size, icfg, setup, msgs)
                size, reason, source = dec.size, dec.reason, dec.source
            add = size in ("NONE", "FULL")
            if not add:
                outcome = "LLM_SIZE_KEEP"
            elif icfg.shadow:
                outcome = "LLM_SIZE_SHADOW"
            else:
                outcome = "LLM_SIZE_ADD"
            add_sig = build_size_add_signal(setup, ch_cfg) if add else None
            append_bridge_event(CONFIG, {
                "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "channel_id": ch_cfg["id"],
                "chat_id": cid,
                "message_id": meta.get("message_id"),
                "event_type": "LLM_SIZE",
                "raw_text": " | ".join(msgs[-5:]),
                "outcome": outcome,
                "action": (add_sig or {}).get("action"),
                "payload": add_sig,
                "llm": {"size": size, "reason": reason, "source": source},
            })
            log.info(f"[IVAN_LLM SIZE] {outcome} size={size} ({source}: {reason[:60]})")
            if add_sig and not icfg.shadow:
                write_signal(ch_cfg, add_sig, {**meta, "event_type": "LLM_SIZE"},
                             only=llm_only(icfg))
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.error(f"[IVAN_LLM SIZE] errore: {e}\n{traceback.format_exc()}")

    def ivan_llm_schedule(cid: int, ch_cfg: dict, meta: dict, text: str):
        icfg, _, _ = ivan_llm[cid]
        prev = ivan_llm_tasks.get(cid)
        if prev and not prev.done():
            prev.cancel()  # nuovo messaggio: si rivaluta l'insieme
        delay = 0.0 if is_urgent(text) else float(icfg.debounce_sec)
        ivan_llm_tasks[cid] = asyncio.create_task(
            ivan_llm_evaluate(cid, ch_cfg, meta, delay)
        )

    # Inizializza file segnale vuoti (never crash the bridge if a UNC share is down)
    for mt5_path in get_mt5_paths():
        for cfg in channel_map.values():
            f = Path(mt5_path) / cfg["signal_file"]
            try:
                if f.exists():
                    continue
                # Do not mkdir UNC roots (\\host\share) — share must already exist.
                if not is_unc_path(f):
                    f.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text_timed(f, json.dumps({"action": "NONE"}, indent=2))
                log.info(f"Init: {f}")
            except Exception as exc:  # noqa: BLE001
                log.error(f"Init skipped {f}: {exc}")

    tg_cfg = resolve_telegram_credentials(tg_cfg)
    client = TelegramClient(tg_cfg["session_file"], tg_cfg["api_id"], tg_cfg["api_hash"])

    async def sertorio_analyze(ch_cfg: dict, text: str):
        """Interprete analisi Sertorio fuori dal percorso dei segnali (mai bloccante)."""
        try:
            doc = await asyncio.to_thread(
                sertorio_zones.handle_analysis, ch_cfg, text, STATE_DIR
            )
            if doc:
                append_bridge_event(CONFIG, {
                    "ts_utc": doc["ts_utc"], "channel_id": ch_cfg["id"],
                    "chat_id": ch_cfg.get("telegram_id"), "event_type": "ANALYSIS",
                    "raw_text": text[:200], "outcome": "ZONES_SHADOW" if doc["shadow"] else "ZONES",
                    "payload": {"analysis_id": doc["analysis_id"], "setups": doc["setups"]},
                })
        except Exception as e:  # noqa: BLE001
            log.error(f"[SZ] errore analisi: {e}\n{traceback.format_exc()}")

    async def process_message(event, is_edit: bool = False):
        """Handler condiviso per messaggi nuovi e modificati."""
        try:
            chat_id = event.chat_id
            text    = (event.raw_text or "").strip()
            if not text:
                return
            ch_cfg = channel_map.get(int(chat_id))
            if not ch_cfg:
                return
            parser = get_parser(ch_cfg["parser"])
            if not parser:
                return

            event_type = "EDIT" if is_edit else "NEW"
            message_id = event.id
            dedup_key = ProcessedMessageStore.make_key(
                int(chat_id), int(message_id), event_type, text
            )
            if processed_messages.is_duplicate(dedup_key):
                log.debug(
                    f"[{ch_cfg['id']}] Duplicato ignorato {event_type} id={message_id}"
                )
                append_bridge_event(CONFIG, {
                    "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "channel_id": ch_cfg["id"],
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "event_type": event_type,
                    "raw_text": text,
                    "outcome": "DUPLICATE",
                })
                return

            prefix = "EDIT" if is_edit else "MSG"
            log.info(f"[{ch_cfg['id']}] {prefix}: {text[:80].replace(chr(10), ' | ')}")

            # Per i messaggi modificati di CH2: se il testo contiene ora
            # sia la direzione che i dati completi (SL/TP), va trattato come
            # UPDATE_OPEN — forziamo il pending state se non era già impostato
            if is_edit and ch_cfg["parser"] == "sala_gold":
                upper = text.upper()
                has_numbers = bool(re.search(r"\d{3,}", upper))
                has_direction = bool(re.search(
                    r"(BUY|SELL)\s+(?:GOLD|XAUUSD)|(?:GOLD|XAUUSD)\s+(BUY|SELL)", upper
                ))
                if has_numbers and has_direction and not bridge_state.ch2_pending_open:
                    m = re.search(
                        r"(BUY|SELL)\s+(?:GOLD|XAUUSD)|(?:GOLD|XAUUSD)\s+(BUY|SELL)", upper
                    )
                    if m:
                        direction = m.group(1) or m.group(2)
                        bridge_state.set_ch2_pending(direction)
                        log.info(f"[CH2] EDIT con dati completi → forzo UPDATE_OPEN {direction}")

            update_levels_safe(ch_cfg, text)
            if ch_cfg["parser"] == "sertorio_zones" and not is_edit:
                asyncio.create_task(sertorio_analyze(ch_cfg, text))

            matched_ignore = matched_ignore_pattern(
                ch_cfg["parser"], strip_md(text).upper()
            )

            try:
                if ch_cfg["parser"] == "hybrid":
                    signal = parser(
                        text, ch_cfg, bridge_state,
                        reply_to=getattr(event.message, "reply_to_msg_id", None),
                        msg_id=getattr(event.message, "id", None),
                        is_edit=is_edit,
                    )
                elif ch_cfg["parser"] == "gold_club":
                    msg_date = getattr(event.message, "date", None)
                    signal = parser(
                        text, ch_cfg, bridge_state,
                        reply_to=getattr(event.message, "reply_to_msg_id", None),
                        msg_id=getattr(event.message, "id", None),
                        is_edit=is_edit,
                        msg_ts=msg_date.timestamp() if msg_date else None,
                    )
                elif ch_cfg["parser"] in (
                    "sala_gold", "sala_oro", "sala_vip", "sala_stark", "ivan_vip"
                ):
                    signal = parser(text, ch_cfg, bridge_state)
                else:
                    signal = parser(text, ch_cfg)
            except Exception as parse_exc:
                append_bridge_event(CONFIG, {
                    "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "channel_id": ch_cfg["id"],
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "event_type": event_type,
                    "raw_text": text,
                    "outcome": "PARSE_ERROR",
                    "error": f"{type(parse_exc).__name__}: {parse_exc}",
                })
                raise

            signal = coerce_edit_open_to_update(signal, is_edit)
            write_exclude = None
            size_setup = None

            # Messaggi di gestione IVAN (no setup numerico): l'interprete LLM li
            # valuta nel contesto dei messaggi precedenti dopo un breve debounce.
            # In shadow logga soltanto; in live sostituisce il parser legacy per
            # le azioni di gestione (BE/chiusure/SL/TP), mai per i setup.
            if (
                int(chat_id) in ivan_llm
                and not is_edit
                and ivan_is_setup_text(strip_md(text).upper())
                and signal
                and signal.get("action") == "OPEN"
            ):
                ivan_llm[int(chat_id)][2].reset()  # nuovo setup: contesto nuovo
                prev_size = ivan_size_tasks.pop(int(chat_id), None)
                if prev_size and not prev_size.done():
                    prev_size.cancel()
                ivan_llm_fallback.pop(int(chat_id), None)
                lot_factor = signal.get("lot_factor")
                if (
                    ivan_llm[int(chat_id)][0].size_upgrade
                    and not signal.get("allow_stack")
                    and not (lot_factor and float(lot_factor) < 1.0)
                ):
                    size_setup = dict(signal)
            if (
                int(chat_id) in ivan_llm
                and not is_edit
                and not ivan_is_setup_text(strip_md(text).upper())
            ):
                icfg, _, buf = ivan_llm[int(chat_id)]
                buf.push(time.time(), int(message_id), text)
                ivan_llm_schedule(
                    int(chat_id), ch_cfg,
                    {"chat_id": int(chat_id), "message_id": message_id, "event_type": "LLM"},
                    text,
                )
                if (
                    not icfg.shadow
                    and signal
                    and signal.get("action") not in ("OPEN", "UPDATE_OPEN")
                ):
                    ivan_llm_fallback.setdefault(int(chat_id), []).append((
                        dict(signal),
                        {"chat_id": int(chat_id), "message_id": message_id,
                         "event_type": event_type},
                    ))
                    if icfg.live_instances:
                        write_exclude = list(icfg.live_instances)
                        log.info(
                            f"[IVAN_LLM] legacy {signal['action']} solo sui conti parser: "
                            f"su {icfg.live_instances} decide l'interprete"
                        )
                    else:
                        log.info(
                            f"[IVAN_LLM] legacy {signal['action']} sospeso: decide l'interprete"
                        )
                        signal = None

            if signal:
                msg_date = getattr(event, "date", None)
                telegram_date = (
                    msg_date.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if msg_date
                    else None
                )
                meta = {
                    "message_id": message_id,
                    "chat_id": int(chat_id),
                    "telegram_date": telegram_date,
                    "event_type": event_type,
                }
                if write_signal(ch_cfg, signal, meta, exclude=write_exclude):
                    if size_setup is not None:
                        ivan_size_tasks[int(chat_id)] = asyncio.create_task(
                            ivan_size_watch(int(chat_id), ch_cfg, size_setup,
                                            dict(meta), time.time())
                        )
                    # Un EDIT che non cambia il testo non porta informazione
                    # nuova: prenotiamo la sua chiave così non riemette il
                    # segnale (STARK ri-pubblica ogni setup come EDIT identico
                    # ~60s dopo e l'EA riapriva a mercato dopo SL/TP).
                    edit_alias = (
                        ()
                        if is_edit
                        else (
                            ProcessedMessageStore.make_key(
                                int(chat_id), int(message_id), "EDIT", text
                            ),
                        )
                    )
                    processed_messages.mark_processed(dedup_key, *edit_alias)
                    append_bridge_event(CONFIG, {
                        "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "channel_id": ch_cfg["id"],
                        "chat_id": int(chat_id),
                        "message_id": int(message_id),
                        "event_type": event_type,
                        "raw_text": text,
                        "outcome": "EMITTED",
                        "signal_id": signal.get("signal_id"),
                        "action": signal.get("action"),
                        "payload": signal,
                        "targets": meta.get("written_targets") or [],
                    })
                elif (ch_cfg["parser"] == "hybrid" and signal.get("action") in ("OPEN", "UPDATE_OPEN")
                      and not signal.get("levels_only")):
                    hybrid_forget_signal(ch_cfg, message_id)
                elif (ch_cfg["parser"] == "gold_club" and signal.get("action") == "OPEN"):
                    gc_forget_signal(ch_cfg, message_id, bridge_state)
            else:
                outcome = "IGNORED_PATTERN" if matched_ignore else "UNPARSED"
                append_bridge_event(CONFIG, {
                    "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "channel_id": ch_cfg["id"],
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "event_type": event_type,
                    "raw_text": text,
                    "outcome": outcome,
                    "matched_pattern": matched_ignore,
                })
                log.debug(f"[{ch_cfg['id']}] Ignorato")

        except Exception as e:  # noqa: BLE001
            log.error(f"Errore: {e}\n{traceback.format_exc()}")

    @client.on(events.NewMessage(chats=active_ids))
    async def on_message(event):
        await process_message(event, is_edit=False)

    @client.on(events.MessageEdited(chats=active_ids))
    async def on_edit(event):
        await process_message(event, is_edit=True)

    @client.on(events.Raw())
    async def on_raw(update):
        """Rileva ban da canali e lo segnala immediatamente."""
        # Gestito dal BanDetector sul logger Telethon

    async def check_banned_channels():
        """Controlla periodicamente se siamo stati bannati da canali sconosciuti."""
        known_ids = set(active_ids)
        try:
            dialogs = await client.get_dialogs()
            for d in dialogs:
                entity = d.entity
                eid = getattr(entity, 'id', None)
                if eid and eid not in known_ids:
                    # Canale sconosciuto — non fa nulla ma lo monitoriamo
                    pass
        except Exception as e:  # noqa: BLE001
            log.error(f"[BAN CHECK] Errore: {e}")

    async with client:
        log.info("Connesso. In ascolto (NewMessage + MessageEdited)...")

        # Intercetta messaggi di ban dal logger Telethon
        import logging as _logging
        class BanDetector(_logging.Handler):
            def emit(self, record):
                msg = self.format(record)
                # Filtra solo i veri ban Telethon — formato esatto:
                # "Account is now banned in XXXXXXX"
                if "Account is now banned in" in msg:
                    # Estrai ID canale dal messaggio
                    import re as _re
                    m = _re.search(r"banned in (\d+)", msg)
                    if m:
                        banned_id = int(m.group(1))
                        if banned_id not in active_ids:
                            log.warning(
                                f"[BAN] ⚠️  Account bannato da canale ESTERNO ID={banned_id}. "
                                f"NON è uno dei 4 canali operativi. "
                                f"Esegui dump_channels.py per identificarlo."
                            )
                        else:
                            log.error(
                                f"[BAN] 🚨 Account bannato da canale OPERATIVO ID={banned_id}! "
                                f"Segnale da quel canale non sarà più ricevuto."
                            )

        ban_handler = BanDetector()
        ban_handler.setLevel(_logging.WARNING)
        _logging.getLogger("telethon").addHandler(ban_handler)

        async def _heartbeat_loop():
            while True:
                write_heartbeat(CONFIG, HEARTBEAT_INTERVAL_SEC)
                await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            write_heartbeat(CONFIG, HEARTBEAT_INTERVAL_SEC)
            await client.run_until_disconnected()
        finally:
            hb_task.cancel()

# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT CON AUTO-RESTART
# ─────────────────────────────────────────────────────────────────────────────

def main():
    delay = 10
    while True:
        try:
            log.info("Avvio bridge...")
            asyncio.run(run_bridge())
        except KeyboardInterrupt:
            log.info("Stop manuale.")
            break
        except Exception as e:  # noqa: BLE001
            log.error(f"Crash: {e}\n{traceback.format_exc()}")
            log.info(f"Restart in {delay}s...")
            time.sleep(delay)

if __name__ == "__main__":
    main()
