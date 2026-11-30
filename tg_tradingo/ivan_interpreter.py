"""Interprete LLM dei messaggi di gestione del canale IVAN.

Il parser a parole chiave (:func:`tradingo_bridge.parser_ivan_vip`) resta la
fonte dei setup numerici (entry/SL/TP) e delle chiusure urgenti. Tutto il resto
("mettiamo a BE le entry più brutte", "lasciamo con stop originale le
migliori", "chiudiamo la reentry") è linguaggio naturale, spesso spezzato su
più messaggi consecutivi: qui viene interpretato da un modello Anthropic con
il contesto del setup aperto e degli ultimi messaggi, e tradotto in un payload
JSON del contratto EA (docs/EA_SPEC.md). Sotto la soglia di confidenza non si
emette nulla e si logga la frase dubbia.

Nessuna dipendenza nuova: chiamata HTTPS con urllib.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger("tradingo.ivan_llm")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-4-5"
DEFAULT_MIN_CONFIDENCE = 0.75
DEFAULT_DEBOUNCE_SEC = 25.0
DEFAULT_CONTEXT_MESSAGES = 8
DEFAULT_TIMEOUT_SEC = 20.0

# Azioni che il modello può restituire e il payload EA corrispondente.
ACTIONS = (
    "NONE",             # chiacchiere, screenshot, TP hit, promo
    "BE_ALL",           # SL a pareggio su tutte le gambe
    "BE_SCOPE",         # SL a pareggio solo su un gruppo (scope)
    "CLOSE_ALL",        # chiudi tutto il simbolo
    "CLOSE_LAST_SETUP", # chiudi solo il blocco più recente (reentry)
    "CLOSE_SCOPE",      # chiudi un gruppo, tieni il resto (keep)
    "MOVE_SL",          # nuovo SL numerico
    "MOVE_TP",          # nuovo TP numerico (tp_index opzionale)
    "WAIT",             # attesa / nessuna operazione ora
)
SCOPES = ("WORST", "BEST", "HIGHEST", "LOWEST")
KEEPS = ("BEST", "HIGHEST", "LOWEST", "ALL_BUT_NEWEST")

_URGENT_RE = re.compile(
    r"\b(ORA|SUBITO|ADESSO|IMMEDIATAMENTE|NOW|USCIAMO|USCITE)\b"
    r"|\bCHIUD\w*\s+(?:TUTTO|TUTTE|ORA)\b"
)

SYSTEM_PROMPT = """Sei l'interprete dei messaggi di un canale Telegram di segnali sull'oro (XAUUSD).
Il trader (Ivan) pubblica un setup con 4 take profit (TP1..TP4) e poi, in italiano colloquiale e spesso
spezzato su più messaggi consecutivi, dà indicazioni per gestire le posizioni già aperte.
Noi copiamo il setup con 4 posizioni uguali (T1..T4, una per TP), tutte allo stesso prezzo di ingresso.

Devi tradurre l'INSIEME dei messaggi recenti (l'ultimo è il più importante, i precedenti sono contesto)
in UNA sola azione operativa tra:
- NONE: commenti, risultati ("TP1 HIT", "+80 pips"), promozioni, saluti, screenshot, domande.
- BE_ALL: portare a pareggio (break even, "BE", "stop a entry") TUTTE le posizioni.
- BE_SCOPE: portare a pareggio SOLO un gruppo di entry; scope = WORST (le peggiori/più brutte/meno premium),
  BEST (le migliori/più premium), HIGHEST (le più alte), LOWEST (le più basse). Le altre restano con lo SL originale.
  "Chiudere a BE le entry alte" è BE_SCOPE HIGHEST, NON una chiusura.
- CLOSE_ALL: chiudere tutto subito a mercato ("chiudiamo tutto", "chiudiamo ora", "usciamo").
- CLOSE_LAST_SETUP: chiudere solo il rientro/reentry (il blocco più recente), il setup iniziale resta.
- CLOSE_SCOPE: chiudere a mercato un gruppo e tenere il resto; keep = cosa RESTA aperto (BEST/HIGHEST/LOWEST).
- MOVE_SL: nuovo stop loss numerico (price).
- MOVE_TP: nuovo take profit numerico (price, tp_index 1-4 oppure null se riferito a tutti).
- WAIT: invito ad aspettare / non fare nulla ora ("aspettiamo prima di rientrare").

Regole:
- Un nuovo setup completo (BUY/SELL con prezzo, SL e TP) NON è compito tuo: rispondi NONE.
- Se i messaggi si contraddicono, vale l'ultimo. Se un messaggio precisa il precedente
  ("e lasciamo con stop originale le migliori"), combinali in un'unica azione.
- Messaggi che RACCONTANO cosa è già successo ("BE preso", "BE HIT dopo TP2", "TP1 HIT", "-60 pips", "chiuso")
  o la posizione personale di Ivan ("io ho BE a 4116", "io sono già fuori") sono informazioni, NON ordini: NONE.
- INTENZIONE REALE, non parole chiave: un'azione va eseguita SOLO se dai messaggi recenti emerge un ordine
  diretto e immediato ("chiudiamo tutto", "chiudiamo ora", "fuori", "BE"): dall'ultimo messaggio, oppure da
  un ordine precedente che l'ultimo messaggio precisa (vedi sopra). Il contesto decide:
  la stessa parola ("chiudiamo") può essere un ordine o solo un'ipotesi.
- Frasi CONDIZIONALI, IPOTETICHE o DUBITATIVE non sono ordini: "se non reagisce chiudiamo",
  "pronti a chiudere se ve lo dico", "se torna su chiudiamo", "altrimenti andremo a chiudere",
  "potremmo chiudere", "forse conviene uscire", "valutiamo se chiudere", "se rompe 3610 siamo fuori"
  → WAIT (o NONE). Indicatori: se / qualora / nel caso / altrimenti / forse / magari / potremmo /
  valutiamo / vediamo / futuro ("andremo", "chiuderemo") / domande.
- Frasi di ATTESA o di gestione generica NON sono chiusure: "gestiamo a mercato", "gestiamo",
  "vediamo come reagisce", "teniamo", "aspettiamo", "lasciamo lavorare", "pazienza" → WAIT.
  "A mercato" da solo NON significa "chiudere a mercato".
- Commenti di chiusura della giornata/settimana ("si conclude qui la settimana", "per oggi basta",
  "ci vediamo domani") senza un verbo di chiusura delle posizioni sono NONE, non CLOSE_ALL.
- Nel dubbio tra WAIT e CLOSE_*, scegli WAIT: una chiusura sbagliata non è recuperabile, un'attesa sì.
- Se sotto AZIONI GIÀ ESEGUITE compare un'azione, i messaggi che la commentano o la ripetono sono NONE:
  rispondi con un'azione solo se l'ULTIMO messaggio contiene un'istruzione NUOVA.
- Nel dubbio rispondi NONE con confidenza bassa: non eseguire è meglio di eseguire male.
Esempi (ultimo messaggio → azione):
- "Gestiamo a mercato" → WAIT. "Vediamo come reagisce, se non reagisce chiudiamo" → WAIT.
- "Se rompe 3610 chiudiamo tutto" → WAIT. "Chiudiamo tutto" (dopo i precedenti) → CLOSE_ALL.
- "CHIUDIAMO ORA" → CLOSE_ALL. "Fuori dal buy" → CLOSE_ALL. "Forse è meglio uscire…" → WAIT.
- "Portiamo a BE" → BE_ALL. "Se arriva a 3630 mettiamo BE" → WAIT.
- Rispondi SOLO con un oggetto JSON: {"action": ..., "scope": ..., "keep": ..., "price": ..., "tp_index": ...,
  "confidence": 0.0-1.0, "reason": "breve motivazione in italiano"}. Campi non pertinenti: null."""


@dataclass
class InterpreterConfig:
    enabled: bool = False
    shadow: bool = True
    model: str = DEFAULT_MODEL
    api_key_env: str = "ANTHROPIC_API_KEY"
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    debounce_sec: float = DEFAULT_DEBOUNCE_SEC
    context_messages: int = DEFAULT_CONTEXT_MESSAGES
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    max_tokens: int = 300
    # Nomi mt5_instances dove l'interprete è operativo (shadow=false): lì decide
    # la gestione e gli altri conti restano col parser. Vuoto = tutte le istanze.
    live_instances: list = field(default_factory=list)
    # Size prudenziale: il setup apre la size media; se entro size_window_sec
    # Ivan non dà indicazioni di size, un secondo ordine porta la size a piena.
    size_upgrade: bool = False
    size_window_sec: float = 30.0

    @classmethod
    def from_channel(cls, ch: dict) -> InterpreterConfig:
        raw = ch.get("interpreter") or {}
        if not isinstance(raw, dict):
            return cls()
        cfg = cls()
        for k in cfg.__dataclass_fields__:
            if k in raw and raw[k] is not None:
                setattr(cfg, k, raw[k])
        return cfg


@dataclass
class Interpretation:
    action: str = "NONE"
    scope: str | None = None
    keep: str | None = None
    price: float | None = None
    tp_index: int | None = None
    confidence: float = 0.0
    reason: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_model_json(cls, data: dict) -> Interpretation:
        action = str(data.get("action") or "NONE").upper()
        if action not in ACTIONS:
            action = "NONE"
        scope = data.get("scope")
        scope = str(scope).upper() if scope else None
        if scope not in SCOPES:
            scope = None
        keep = data.get("keep")
        keep = str(keep).upper() if keep else None
        if keep not in KEEPS:
            keep = None
        price = data.get("price")
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        tp_index = data.get("tp_index")
        try:
            tp_index = int(tp_index) if tp_index is not None else None
        except (TypeError, ValueError):
            tp_index = None
        if tp_index is not None and not 1 <= tp_index <= 4:
            tp_index = None
        try:
            conf = float(data.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        conf = max(0.0, min(1.0, conf))
        if action == "BE_SCOPE" and scope is None:
            action, conf = "NONE", 0.0
        if action == "CLOSE_SCOPE" and keep is None:
            action, conf = "NONE", 0.0
        if action in ("MOVE_SL", "MOVE_TP") and price is None:
            action, conf = "NONE", 0.0
        return cls(action, scope, keep, price, tp_index, conf,
                   str(data.get("reason") or ""), data)


def is_urgent(text: str) -> bool:
    """Chiusure/ordini con "ORA/SUBITO": vanno eseguiti senza attendere il debounce."""
    return bool(_URGENT_RE.search(text.upper()))


def build_user_prompt(
    messages: list[str], last_trade: dict | None, executed: list[str] | None = None,
) -> str:
    lines = []
    if last_trade:
        tps = last_trade.get("tp_levels") or []
        entry = last_trade.get("entry")
        rng = last_trade.get("entry_range")
        entry_txt = f"{rng[0]}-{rng[1]}" if rng else str(entry)
        lines.append(
            f"SETUP APERTO: {last_trade.get('direction')} {last_trade.get('symbol')} "
            f"entry {entry_txt} SL {last_trade.get('sl')} TP {tps}"
            + (" (è un rientro/reentry)" if last_trade.get("allow_stack") else "")
        )
    else:
        lines.append("SETUP APERTO: nessuno noto")
    if executed:
        lines.append("AZIONI GIÀ ESEGUITE su questo setup (dalla più vecchia): " + "; ".join(executed))
    lines.append("MESSAGGI RECENTI (dal più vecchio al più nuovo):")
    for i, m in enumerate(messages, 1):
        lines.append(f"[{i}] {m.strip()}")
    lines.append(
        "Interpreta l'ultimo messaggio alla luce dei precedenti: è un ORDINE diretto e immediato, "
        "oppure un'ipotesi/condizione/attesa (WAIT) o un commento (NONE)? Rispondi con il JSON."
    )
    return "\n".join(lines)


def _extract_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError(f"nessun JSON nella risposta: {text[:120]!r}")
    return json.loads(m.group(0))


def anthropic_complete(system: str, user: str, cfg: InterpreterConfig) -> str:
    try:
        from secrets_store import store as _ss
    except ImportError:
        try:
            from tg_tradingo.secrets_store import store as _ss  # type: ignore[no-redef]
        except ImportError:
            _ss = None  # type: ignore[assignment]
    api_key = (_ss.get(cfg.api_key_env) if _ss else None) or os.environ.get(cfg.api_key_env, "")
    if not api_key:
        raise RuntimeError(f"secret {cfg.api_key_env} assente: usare secrets_store set {cfg.api_key_env}")
    body = json.dumps({
        "model": cfg.model,
        "max_tokens": int(cfg.max_tokens),
        "temperature": 0,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }).encode("utf-8")
    req = urllib.request.Request(
        ANTHROPIC_URL,
        data=body,
        headers={
            "content-type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Anthropic HTTP {e.code}: {e.read()[:200]!r}") from e
    parts = data.get("content") or []
    return "".join(p.get("text", "") for p in parts if p.get("type") == "text")


Completer = Callable[[str, str, InterpreterConfig], str]


class IvanInterpreter:
    def __init__(self, cfg: InterpreterConfig, completer: Completer | None = None):
        self.cfg = cfg
        self._complete = completer or anthropic_complete

    def interpret(
        self, messages: list[str], last_trade: dict | None,
        executed: list[str] | None = None,
    ) -> Interpretation:
        msgs = [m for m in messages if m and m.strip()][-self.cfg.context_messages:]
        if not msgs:
            return Interpretation()
        prompt = build_user_prompt(msgs, last_trade, executed)
        try:
            text = self._complete(SYSTEM_PROMPT, prompt, self.cfg)
            result = Interpretation.from_model_json(_extract_json(text))
        except Exception as e:  # noqa: BLE001 - rete, JSON, chiave: mai bloccare il bridge
            log.warning(f"[IVAN_LLM] errore interprete: {e}")
            return Interpretation(reason=f"errore: {e}")
        log.info(
            f"[IVAN_LLM] {result.action} scope={result.scope} keep={result.keep} "
            f"price={result.price} conf={result.confidence:.2f} :: {result.reason[:80]} "
            f"<- {msgs[-1][:60]!r}"
        )
        if result.action not in ("NONE", "WAIT") and result.confidence < self.cfg.min_confidence:
            log.warning(
                f"[IVAN_LLM LOW_CONF] {result.action} conf={result.confidence:.2f} "
                f"< {self.cfg.min_confidence}: nessuna azione per {msgs[-1][:80]!r}"
            )
            return Interpretation(reason=f"low_conf:{result.action}", raw=result.raw)
        return result


def interpretation_to_signal(
    res: Interpretation, ch: dict, last_trade: dict | None, raw_message: str,
) -> dict | None:
    """Traduce l'azione interpretata nel payload JSON del contratto EA."""
    base = {
        "symbol": "XAUUSD",
        "magic_base": ch["magic_base"],
        "raw_message": raw_message,
        "source": "llm",
        "llm_reason": res.reason,
    }
    direction = (last_trade or {}).get("direction")
    if res.action in ("NONE", "WAIT"):
        return None
    if res.action == "BE_ALL":
        sig = {"action": "CHECK_AND_BE", "tp_index": 1, **base}
    elif res.action == "BE_SCOPE":
        sig = {"action": "CHECK_AND_BE", "tp_index": 1, "scope": res.scope, **base}
    elif res.action == "CLOSE_ALL":
        sig = {"action": "CLOSE_ALL_SYMBOL", **base}
    elif res.action == "CLOSE_LAST_SETUP":
        sig = {"action": "CLOSE_SELECTIVE", "keep": "ALL_BUT_NEWEST", **base}
    elif res.action == "CLOSE_SCOPE":
        sig = {"action": "CLOSE_SELECTIVE", "keep": res.keep, **base}
    elif res.action == "MOVE_SL":
        sig = {"action": "UPDATE_SL", "direction": direction, "new_sl": res.price, **base}
    elif res.action == "MOVE_TP":
        sig = {"action": "UPDATE_TP", "direction": direction, "new_tp": res.price, **base}
        if res.tp_index is not None:
            sig["tp_index"] = res.tp_index
    else:
        return None
    if res.action in ("BE_ALL", "BE_SCOPE") and last_trade:
        be = last_trade.get("setup_entry")
        if isinstance(be, (int, float)):
            sig["be_price"] = float(be)
    return sig


DEFAULT_WINDOW_SEC = 300.0


class IvanMessageBuffer:
    """Finestra dei messaggi recenti di un canale e coda dei non ancora valutati.

    ``push`` registra un messaggio; ``take_pending`` restituisce il contesto
    (ultimi ``window_sec``) e svuota la coda dei messaggi in attesa. Logica
    pura, senza asyncio: il bridge decide quando chiamarla (debounce).
    """

    def __init__(self, window_sec: float = DEFAULT_WINDOW_SEC):
        self.window_sec = window_sec
        self._history: list[tuple[float, int, str]] = []
        self._pending_ids: list[int] = []
        self._executed: list[tuple[float, str]] = []
        self.flat = False

    def push(self, ts: float, message_id: int, text: str) -> None:
        self._history = [h for h in self._history if h[1] != message_id]
        self._history.append((ts, message_id, text))
        self._history = [h for h in self._history if ts - h[0] <= self.window_sec]
        if message_id not in self._pending_ids:
            self._pending_ids.append(message_id)

    def has_pending(self) -> bool:
        return bool(self._pending_ids)

    def context(self, now: float) -> list[str]:
        return [t for ts, _, t in self._history if now - ts <= self.window_sec]

    def messages_since(self, ts: float) -> list[str]:
        return [t for h_ts, _, t in self._history if h_ts >= ts]

    def take_pending(self, now: float) -> tuple[list[str], list[int]]:
        if self.flat:
            self._pending_ids.clear()
            return [], []
        pending = list(self._pending_ids)
        self._pending_ids.clear()
        return self.context(now), pending

    def executed(self, now: float) -> list[str]:
        return [d for ts, d in self._executed if now - ts <= self.window_sec]

    def mark_executed(self, now: float, description: str) -> None:
        """Azione emessa: i messaggi che l'hanno prodotta escono dal contesto
        (non devono ri-generarla) e restano solo come "già eseguito"."""
        self._history.clear()
        self._pending_ids.clear()
        self._executed = [(ts, d) for ts, d in self._executed if now - ts <= self.window_sec]
        self._executed.append((now, description))
        if description.startswith("CLOSE_ALL_SYMBOL"):
            self.flat = True  # niente più posizioni: muto fino al prossimo setup

    def reset(self) -> None:
        self._history.clear()
        self._pending_ids.clear()
        self._executed.clear()
        self.flat = False


def describe_signal(sig: dict) -> str:
    parts = [str(sig.get("action"))]
    for k in ("scope", "keep", "new_sl", "new_tp", "tp_index"):
        if sig.get(k) is not None:
            parts.append(f"{k}={sig[k]}")
    return " ".join(parts)


SIZE_LABELS = ("NONE", "KEEP", "FULL")

SIZE_PROMPT = """Sei l'interprete dei messaggi di un canale Telegram di segnali sull'oro (XAUUSD).
Il trader (Ivan) ha appena pubblicato il SETUP indicato. Noi entriamo subito con una size MEDIA
prudenziale e, se Ivan non dà indicazioni sulla size o sul rischio, raddoppiamo fino alla size piena.
Leggi i messaggi arrivati DOPO il setup e classifica:
- KEEP: qualunque indicazione di size non piena o di rischio: "size medie", "size medio basse",
  "piccole size", "metà size", "size ridotte", "trade rischioso", "attenzione", "occhio alle news",
  "entrate leggere", dubbi sul trade, oppure ordini di chiusura/BE/attesa.
- FULL: indicazione esplicita di size piena ("size piene", "size normali", "carichiamo", "full size").
- NONE: nessuna indicazione su size o rischio (es. solo "entrate", emoji, countdown, chiacchiere,
  oppure nessun messaggio).
Rispondi SOLO con JSON: {"size": "NONE"|"KEEP"|"FULL", "confidence": 0.0-1.0, "reason": "breve"}."""

_SIZE_HINT_RE = re.compile(
    r"SIZE|SAZIE|RISCHI|PICCOL|LEGGER|RIDOTT|META\b|MEZZA|ATTENZIONE|OCCHIO|PRUDEN|CAUT"
)


def size_hint_regex(messages: list[str]) -> str:
    """Fallback senza LLM: una qualsiasi parola di size/rischio tiene la size media."""
    folded = " ".join(
        "".join(c for c in m.upper().replace("À", "A").replace("È", "E")) for m in messages
    )
    if _SIZE_HINT_RE.search(folded):
        return "KEEP"
    return "NONE"


@dataclass
class SizeDecision:
    size: str = "KEEP"
    confidence: float = 0.0
    reason: str = ""
    source: str = "llm"


def build_size_prompt(setup: dict, messages: list[str]) -> str:
    tps = setup.get("tp_levels") or []
    rng = setup.get("entry_range")
    entry_txt = f"{rng[0]}-{rng[1]}" if rng else str(setup.get("entry"))
    lines = [
        (f"SETUP: {setup.get('direction')} {setup.get('symbol')} entry {entry_txt} "
         f"SL {setup.get('sl')} TP {tps}"),
        f"TESTO DEL SETUP: {(setup.get('raw_message') or '').strip()[:400]}",
        "MESSAGGI DOPO IL SETUP (dal più vecchio):",
    ]
    if messages:
        lines += [f"[{i}] {m.strip()}" for i, m in enumerate(messages, 1)]
    else:
        lines.append("(nessuno)")
    return "\n".join(lines)


def classify_size(
    cfg: InterpreterConfig, setup: dict, messages: list[str],
    completer: Completer | None = None,
) -> SizeDecision:
    """KEEP (resta la size media), FULL o NONE (si porta a size piena).

    Errore o confidenza bassa: decide la regex; nel dubbio KEEP (più prudente).
    """
    complete = completer or anthropic_complete
    msgs = [m for m in messages if m and m.strip()]
    try:
        data = _extract_json(complete(SIZE_PROMPT, build_size_prompt(setup, msgs), cfg))
        size = str(data.get("size") or "").upper()
        conf = max(0.0, min(1.0, float(data.get("confidence") or 0.0)))
        reason = str(data.get("reason") or "")
        if size not in SIZE_LABELS:
            raise ValueError(f"size {size!r}")
    except Exception as e:  # noqa: BLE001 - mai bloccare il bridge
        log.warning(f"[IVAN_LLM SIZE] errore interprete: {e}: uso la regex")
        return SizeDecision(size_hint_regex(msgs), 0.0, f"errore: {e}", "regex")
    if conf < cfg.min_confidence:
        return SizeDecision("KEEP",
                            conf, f"low_conf:{size} {reason}", "low_conf")
    return SizeDecision(size, conf, reason, "llm")


def build_size_add_signal(setup: dict, ch: dict) -> dict:
    """Secondo ordine che porta il setup da size media a piena: stessi SL/TP,
    aperto solo con prezzo nel range del segnale o migliore (EA: entry_or_better)."""
    sig = {
        "action": "OPEN",
        "direction": setup["direction"],
        "symbol": setup.get("symbol") or "XAUUSD",
        "tp_levels": list(setup.get("tp_levels") or []),
        "sl": setup.get("sl"),
        "allow_stack": True,
        "entry_or_better": True,
        "magic_base": ch["magic_base"],
        "raw_message": setup.get("raw_message"),
        "source": "llm_size",
    }
    rng = setup.get("entry_range")
    if rng:
        sig["entry_range"] = [float(rng[0]), float(rng[1])]
    else:
        sig["entry"] = setup.get("entry")
    return sig
