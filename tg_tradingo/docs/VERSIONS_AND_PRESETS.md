# Versioni correnti e mappa preset → conto

Documento di riferimento rapido per chi riprende il lavoro (Cursor Cloud, agenti, deploy manuale).

## Branch canonico

Il branch di lavoro è **`main`**: contiene bridge, EA, preset, webapp, docs, test e script di deploy.

```bash
git fetch origin main && git checkout main && git pull
```

I branch `cursor/*` e `devin/*` sono di lavoro: allinearli a `main` prima di ripartire.

## Versioni

| Componente | Versione | Dove è dichiarata |
|---|---|---|
| Bridge Python | **2.34** | `BRIDGE_VERSION` in `tg_tradingo/tradingo_bridge.py` (banner di avvio e `start_tradingo.bat`) |
| EA MT5 | **2.36** | `#property version` + `#define EA_VERSION` in `tg_tradingo/mql5/TG_TradinGoEA.mq5` |
| EA MT4 | **1.15** | `#property version` + `#define EA_VERSION` in `tg_tradingo/mql4/TG_TradinGoEA.mq4` (stesso contratto JSON del bridge 2.24) |

Bridge ed EA MT5 si muovono insieme sul contratto JSON ([`EA_SPEC.md`](EA_SPEC.md)).
L’EA MT4 è un consumer aggiuntivo dello stesso JSON (nessun secondo parser).
Setup Contabo T4Trade + predisposizione path iFunds: [`MT4_T4TRADE_SETUP.md`](MT4_T4TRADE_SETUP.md).

**MT5 2.36 (Sertorio live su Vantage):** canale `sertorio` (`signal_ch_sertorio.json`, tag `SZ`, `InpLotSertorio`, `InpDdFloatSertorio`). I segnali li scrive `tools/sertorio_shadow.py` al tocco delle zone (`setups.shadow=false`, `live_instances=["Vantage"]`), non il bridge. Preset Vantage: `InpChannels` + `sertorio`, `InpLotSertorio=0.20`.

**2.40 / MT5 2.40 (Hybrid, non in produzione):** parser Hybrid: "low risk"/"rischio a metà" nel setup → `lot_factor` 0.5, dopo il setup → `REDUCE_RISK` (chiude metà di ogni gamba); "tagliamo lo stop a -N pips / -N R" → `UPDATE_SL` con `close_if_crossed`; "anticipiamo TP1/TP2/lo stop" e "chiudiamo qui/tutto" → `CLOSE_ALL_SYMBOL` (config canale `hybrid.anticipate_tp=close_leg` per il comportamento precedente); messaggi ipotetici ignorati; un solo TP incoerente scartato senza perdere il setup. EA: `InpPostTp1HybridGold/Fx` (`LEGACY` default, `NONE`, `BE`, `TRAIL_STEP`, `TRAIL_AT`). Interprete LLM Hybrid (`hybrid_interpreter.py`, config canale `interpreter`) solo shadow. Report `tools/hybrid_report.py`: R nostro per setup vs R provider.

**2.34 / MT5 2.35 (Hybrid):** (a) bridge: un OPEN Hybrid scartato dalla validazione (EURGBP 27/10: entry `0.73675` per refuso, TP incoerenti) viene dimenticato (`hybrid_forget_signal`), così l'EDIT correttivo del canale non è più "segnale già aperto" ma diventa `UPDATE_OPEN` e apre a mercato (con guard drift). (b) EA: `UPDATE_OPEN` annullato dal guard drift (`UPDATE_OPEN_CANCELLED`, >`InpUpdateOpenMaxDriftPctOfSl` della distanza SL) resta pendente per `InpRangeRetrySec` (300) e apre appena il prezzo rientra entro il drift massimo; scartato se tocca SL/TP1, scade o arriva un nuovo segnale sul canale (21/10 BUY 4130 e 27/10 BUY 4025: annullati a 46-48%, poi TP1/TP2). Preset Xlence e Ultima: `InpChannels` + `hybridgold,hybridfx`, `InpLotHybridGold/Fx=0.02` per gamba. Riportati in repo gli input della 2.34 che girava su Gamehosting dal 23/10 ma non erano mai arrivati su main: `InpLotIvanBtc`, `InpLotPerSignal` (lotto del preset = per segnale, diviso sulle gambe: Vantage 0.40 → 0.20 ×2 Hybrid), `lot_factor` dal JSON (`ChannelLotOverride`).

**MT5 2.34:** BE con `be_price` = il più largo tra nostro fill e entry del canale (BUY: il più basso), mai più stretto del fill (28/10: fill 4033.26, entry 4036 → SL 4036 chiudeva T3/T4 prima di TP3/TP4); se l'entry è oltre `InpBeSignalEntryMaxGapPoints` (ora 200, era 500) dal fill lo SL si ferma a fill ∓ 200 pts. Rimosso `InpBeSignalEntryMaxLoss`. Preset IVAN aggiornati a 200. (2) `InpRangeRetrySec` (300): un OPEN/UPDATE_OPEN scartato dal guard off-market (`SIGNAL_CANCELLED`) resta in attesa (`RANGE_RETRY_PENDING`) e viene aperto appena il prezzo torna entro range+tolleranza (`RANGE_RETRY_EXECUTE`); scartato se il prezzo supera lo SL pubblicato o tocca TP1, allo scadere della finestra o all'arrivo di un nuovo segnale sullo stesso canale (`RANGE_RETRY_DROPPED`). 29/10: SELL 4028-4033 postato con prezzo 4025.5 (205-249 pts oltre i 200 di tolleranza), rientrato in zona poco dopo e poi a TP3.

**2.33 / MT5 2.33:** interprete LLM (Anthropic) dei messaggi di gestione IVAN (`ivan_interpreter.py`, config canale `interpreter`, debounce 25 s sui messaggi consecutivi, modalità shadow/live); EA: con fill uguali "peggiori" = T2+T4 e "migliori" = T1+T3 per CHECK_AND_BE scope e CLOSE_SELECTIVE keep (prima BE su tutte / nessuna chiusura).

**2.32 / MT5 2.32:** unione su `main` della linea produzione Gamehosting (Hybrid, DD guard prop, STARK TP singolo, levels = MT5 2.30/2.31 + bridge 2.29) con i fix IVAN 2.30/2.31 (BE selettivo, stack rientro, UPDATE_OPEN, TP non numerico). Nessuna nuova funzionalità.

**2.31 (bridge):** casi IVAN del 14/10. (1) `TP4: swing` veniva letto come TP=4.0 (il "4"
di "TP4") e il setup intero scartato ("TP levels incoherent"): nessun trade aperto su nessun
conto. Ora un TP non numerico (`swing`, `open`, `?`) è uno slot vuoto e il trade si apre
comunque: ultimo TP mancante = precedente + 300 pips (30 $ oro, `IVAN_TP_FALLBACK_PIPS`),
intermedio = metà tra precedente e successivo, primo = metà tra entry e successivo (log
`TP_FALLBACK`). (2) "Aspettiamo **ora prima di** rientrare" era un rientro a mercato
(bloccato dall'EA solo per il drift 210 %): "prima di rientrare/entrare" e "aspettiamo
ora/adesso" sono attese, non ordini.

**2.30 / MT5 2.30:** casi IVAN dell'8-12/10. Bridge: (1) "mettiamo a BE le entrate più
brutte" / "chiudere a BE le entry più alte" → `CHECK_AND_BE` con `scope`
(WORST/BEST/HIGHEST/LOWEST), SL al fill sulle gambe indicate, non più `CLOSE_SELECTIVE` a
mercato; "lasciamo normali con SL quelle più alte" non è una chiusura. (2) Setup completo che
si dichiara rientro ("SELL 4171 … Reentry, si") → `OPEN` con `allow_stack=true` (nuovo
blocco, "piccole size" → `lot_factor=0.5`); l'EDIT dello stesso rientro non stacka due volte.
(3) "CHIUDIAMO ORA LA REENTRY SOLO" / "chiudo il rientro" → `CLOSE_SELECTIVE
keep=ALL_BUT_NEWEST` (prima `CLOSE_ALL_SYMBOL`: chiuse le 4 posizioni base). EA: (4)
`CHECK_AND_BE scope`; (5) `UPDATE_OPEN` non riapre una gamba già chiusa (TP/SL/BE) dello
stesso `signal_id` (storico deal, `InpUpdateFillHistoryHours`); (6) coda BE ritentata ogni
`InpBePendingRetrySec` (5 s) senza ripetere i log; (7) `InpBeMode=BE_SIGNAL_ENTRY`: BE alla
entry del canale anche se peggiore del fill, entro `InpBeSignalEntryMaxLoss` (5 $/oz).

**MT5 2.30 (bridge 2.29 invariato):** regole prop Agorà. (1) Guard DD giornaliero
`InpDdDailyPct`: riferimento = max(saldo, equity) al reset delle `InpDdDailyResetHourNY`
(17:00 New York, ora legale USA gestita), salvato in GlobalVariable `TG_TRADINGO_DDD_*` così
sopravvive ai riavvii nello stesso giorno. Sotto `InpDdDailyBlockNewAtPct` % del limite blocca
i nuovi ingressi, sotto `InpDdDailyCloseAtPct` % chiude tutte le posizioni TG
(`KILLSWITCH_DAILY_DD`) e blocca fino al reset successivo (non serve reset manuale).
(2) `InpDdTrailEod`: a ogni reset il riferimento del DD massimo sale al max(saldo, equity) se
più alto (floor trailing di fine giornata). Con 0 / false tutto come 2.29.

**2.29 / MT5 2.29 / MT4 1.15:** casi IVAN del 02/10. (1) EA: il guard off-market
(`InpMaxLevelDeviationPct` / `max_level_deviation_pct`) controlla solo entry e SL, non più
il TP: `SELL 4199 TP4 4110` (2,1 % dal prezzo) aveva annullato la sola T4 su tutti i conti
(`CANCELLED_OFF_MARKET`) mentre T1-T3 aprivano; un TP lontano non impedisce l'apertura, il
canale lo corregge se sbagliato. (2) Bridge: rientro negato ignorato — "Ci stava rientrare
da sopra ma **non me la sono sentita**" era diventato un `OPEN` a mercato (bloccato dall'EA
solo per il drift 77 %). Una negazione che precede il verbo di rientro nella stessa frase
(non/no/mai/neanche/senza) o una rinuncia esplicita ("non me la sento", "niente rientro",
"lasciamo stare", "non ne vale") viene trattata come non operativa.

**2.28 / MT5 2.28 / MT4 1.14:** BE al livello più protettivo tra fill ed entry del
segnale (`BeTargetForPosition`/`BeTargetForOrder`): fill migliore → BE al fill (log
`BE_FILL_BETTER`), fill peggiore → entry del segnale; fallback al fill oltre 500 punti o se
il livello non è legale, invariati. Bridge: il BE di IVAN (VIP e BTC) riconosce tutte le forme operative del
canale ("Mettiamo BE x free risk", "Spostiamo stop a BE", "Portiamo lo stop a BE",
"Siamo free risk"), solo con verbo coniugato: "se spostare a BE", "riuscito a mettere BE"
e gli annunci per dopo ("Come tocca TP 1 mettiamo stop a BE", "quando/appena") non
emettono `CHECK_AND_BE`. Il 17/09 "Mettiamo BE x free risk" non era stato riconosciuto.

**2.31 / MT5 2.31:** canali `CH_HYBRIDGOLD` (Hybrid | Setup Gold, magic 15000,
`signal_ch_hybridgold.json`, tag `HG`) e `CH_HYBRIDFX` (Hybrid | Setup Forex, magic 16000,
`signal_ch_hybridfx.json`, tag `HF`), parser `hybrid`. Input `InpLotHybridGold`/`InpLotHybridFx`,
`InpDdFloatHybridGold`/`InpDdFloatHybridFx`. La gestione (anticipo TP, SL spostato, stop preso,
chiusura) arriva come reply al segnale: il bridge passa `reply_to_msg_id` al parser. Le analisi dei
canali non generano segnali. Solo Vantage: `InpChannels=gold,forex,stark,ivan,ivanbtc,hybridgold,hybridfx`.

**2.27 / MT5 2.27:** canale `CH_IVANBTC` (IvanTrades - BTC, magic 18000,
`signal_ch_ivanbtc.json`, parser `ivan_btc`). Opera SOLO su BTCUSD/XAGUSD con stato per
simbolo (`ivan_btc_trades`), separato da quello del VIP oro: i setup BTC ripubblicati nel
VIP e i commenti su XAU/SOL nel canale BTC sono ignorati. Prezzi letti per simbolo
("78.800" BTC = 78800, "64.365" XAG = 64,365 $) con range di plausibilità; niente
riparazione typo/zone dell'oro. Lotti fissi 0.01 per posizione (4 TP = 4x0.01, `TP: OPEN`
= 1x0.01). Rientri con prezzo senza simbolo assegnati al setup a cui il prezzo è vicino.
EA: il payload può portare `max_level_deviation_pct` (dal config `execution`), che
sostituisce `InpMaxLevelDeviationPct` (2 %) per quel canale: i TP BTC al 10-30 % dal
prezzo non vengono più annullati come off-market. Solo Vantage: `InpChannels=forex,ivan,ivanbtc`.

**2.26 / MT5 2.26 / MT4 1.13:** casi IVAN del 14/09 e 16/09. (1) Bridge: "Su btc
abbiamo preso ieri sera una super Reentry" apriva un rientro BUY XAUUSD: un rientro che
nomina un altro mercato (BTC, ETH, indici, coppie forex, argento) o racconta un rientro
già fatto (passato, "ieri", "stamattina") viene ignorato (`REENTRY_OTHER_MARKET`).
(2) Bridge: `XAUUSD SELL 4313 | SL: 4327` senza TP veniva scartato e si entrava solo
sull'EDIT 2,5 minuti dopo a 7 $ di distanza: il setup con solo SL apre subito
(`OPEN` con `tp_levels=[]`, un trade a `fixed_lot_single`), i TP arrivano con
l'`UPDATE_OPEN`. (3) EA: `UPDATE_OPEN` senza posizioni aperte passa dallo stesso guard di
drift dei rientri (`InpUpdateOpenMaxDriftPctOfSl`, 40 % della distanza entry→SL,
`UPDATE_OPEN_CANCELLED`). (4) BE all'entry del segnale: `CHECK_AND_BE` porta `be_price`
(entry pubblicato dal setup base, ereditato dai rientri); l'EA mette lo SL lì se il
livello è legale e entro `InpBeSignalEntryMaxGapPoints` (500) dal fill, altrimenti
ricade sul fill (`BE_SIGNAL_ENTRY_ILLEGAL` / `BE_SIGNAL_ENTRY_TOO_FAR`), resta in coda
`BE_PENDING` se nemmeno il fill è legale e non peggiora mai uno SL già più stretto
(`BE_SKIPPED_WORSE_THAN_CURRENT_SL`). `InpBeUseSignalEntry=false` ripristina il BE al fill.

**MT5 2.25 / MT4 1.12 (solo EA):** casi IVAN del 10/09. (1) Tolleranza off-market
`InpRangeTolerancePoints` da 150 a 200 punti (default e tutti i preset): il setup
`BUY 4344-4340` con prezzo a 4345,73 (173 punti oltre la zona) veniva annullato.
(2) Break-even: quando SL=entry non è ancora legale (prezzo entro lo stops level
dell'apertura reale del ticket) il comando non viene più scartato
(`BE_SKIPPED_WORSE_THAN_ENTRY`): il ticket resta in coda (`BE_PENDING`) e lo SL viene
portato al prezzo di apertura appena il mercato lo consente (`BE_PENDING_APPLIED`),
senza mai clampare peggio dell'entry. `InpBePendingRetry=false` ripristina lo scarto.

**2.25 (solo bridge):** IVAN, casi del 09/09. (1) "Chiduamo questa" due minuti dopo
"Rientriamo con piccola size" chiudeva tutto il simbolo (setup base incluso, che poi ha
preso TP3): ora, con un rientro emesso da meno di 30 minuti e senza "tutto", il
dimostrativo singolare produce `CLOSE_SELECTIVE keep=ALL_BUT_NEWEST` (solo il rientro).
(2) Zona con typo "BUY 4401-3399" (per 4401-4399) veniva scartata come non plausibile e il
setup non apriva: se un estremo è dentro la forchetta SL→TP e l'altro no, quello fuori
viene riallineato copiando le cifre iniziali dell'estremo buono (`RANGE_TYPO_FIXED`).

**2.24 / MT5 2.24 / MT4 1.11:** un campo nullo nel payload non viene più letto come
l'array successivo. Il lettore JSON dell'EA cercava la chiave e poi il primo `[` del file:
con `"entry_range": null` prendeva `tp_levels`, quindi su ogni setup a prezzo singolo
(IVAN) TP1/TP2 diventavano la zona d'ingresso e il segnale veniva annullato per distanza
(31/08: `SIGNAL_CANCELLED CH_IVAN ... range=[4422.00,4425.00]` su entry 4429). Corretto su
due fronti: il bridge non scrive più i campi nulli (`payload_for_ea`, effetto immediato
senza ricompilare) e `JsonGetNumberArray` (MT5/MT4) pretende che il valore della chiave sia
esso stesso un array.

**2.23 / MT5 2.23 / MT4 1.10:** lo SL che allontana lo stop si esegue, con un tetto.
Allargare lo stop è una scelta legittima del canale (dare respiro al prezzo), ma la size
è stata calcolata sul rischio precedente: il nuovo livello viene applicato fino a
`GOLD_MAX_SL_WIDEN_FACTOR` / `InpMaxSlWidenFactor` volte quel rischio (default **2.0**),
oltre viene **fissato** al tetto invece di essere scartato. Parser GOLD: riferimento
l'entry o il centro della zona (`SL 4700` su un SELL con zona 4639-4645 e SL 4656 →
`UPDATE_SL 4670`). EA MT5/MT4: riferimento il prezzo di apertura reale della posizione e
lo SL corrente, quindi vale per tutti i canali (log `UPDATE_SL_WIDEN_CAPPED`).
`InpMaxSlWidenFactor = 0` segue il canale senza limite.

**2.22 / MT5 2.22 / MT4 1.09:** quattro difetti visti sulla giornata del 24/08.

- GOLD: `Canceled` / `Annullato` / `Anulado` / `Annulé` entro 30 minuti dal setup emette
  `CLOSE_ALL_SYMBOL`. Il 24/08 il canale ha annullato 21 secondi dopo l'apertura, il
  messaggio è rimasto `UNPARSED` e il trade è morto sullo stop (-350 EUR). Se il testo
  nomina un livello (`Annulliamo il TP3`) non è un annullamento del trade; senza setup
  recente non fa nulla.
- GOLD: un `SL` standalone che **allontana** lo stop veniva rifiutato (`SL 4660` su un
  SELL con SL 4656), nel parser e nell'EA su `UPDATE_SL`. Sostituito nella 2.23 dal
  tetto: lo spostamento si esegue, limitato al doppio del rischio precedente.
- GOLD: i messaggi compositi non vengono più ignorati per intero — `SL hit | | Sell gold
  now` esegue l'ordine che contiene.
- EA MT5: le chiusure usano il magic della posizione (`ClosePositionKeepMagic` /
  `ClosePartialKeepMagic`). `CTrade` mantiene il magic dell'ultimo ordine inviato, quindi
  i deal di uscita ereditavano il magic dell'ultima apertura: il 24/08 le quattro uscite
  IVAN sono finite su magic 14101 (ORO) e ogni report per canale era falsato di 218 EUR.
  Le posizioni chiuse erano quelle giuste (`IsOurPosition` era corretto): è un difetto
  contabile, non operativo.

**2.21 / MT5 2.21 / MT4 1.08:** su FOREX (CH3) l'apertura la dichiara il messaggio
`NUOVO ORDINE / NEW ORDER`, anche quando dice `No SL / No TP`: il parser emette subito
`OPEN` naked (`sl=None`, `tp_levels=[]`, lotto singolo) e registra il trade in stato.
Prima il nuovo ordine restava solo `pending` e l'apertura veniva emessa dal `Modified`
successivo: il 20/08 AUDUSD, EURJPY e USDCAD sono nati da una modifica del TP e quindi
strutturalmente senza stop. Ora un `Modified` su un trade già noto muove solo i livelli
(`UPDATE_TP` / `UPDATE_SL` / `UPDATE_OPEN` per TP+SL insieme) e non può più aprire.
Se il nuovo ordine porta già i livelli (`SL: 1.15400`, `TP: 1.14000`) l'`OPEN` li include;
`SL: 0.00000` / `TP: 0.00000` valgono come assenti. Nessuna modifica a EA, JSON o architettura.

**2.20 / MT5 2.21 / MT4 1.08:** spostamento di un singolo take profit su IVAN, dal
messaggio del 17/08 `Spostiamo TP 4 a 4376` (era `UNPARSED`, il TP4 restava a 4375).
Bridge: il parser IVAN emette `UPDATE_TP` con `tp_index` per le forme con verbo
("spostiamo / portiamo / modifichiamo il TP n a X", `Sposto TP4 a 4376`, `Move TP 3 to
4383`) e senza indice quando il messaggio parla dei TP al plurale; il prezzo abbreviato
("TP 4 a 76") viene espanso sull'ultimo entry e un prezzo dal lato sbagliato rispetto
all'entry non viene emesso. EA MT5/MT4: `UPDATE_TP` con `tp_index` modifica **solo** la
posizione di quello split (`magic_base + tp_index`) invece di riscrivere il TP su tutte,
e passa dal filtro `InpProtectExistingLevels` (un TP avverso non chiude più la posizione
a mercato). Senza `tp_index` il comportamento resta quello di prima (ORO, FOREX).

**2.19 / MT5 2.20 / MT4 1.07:** flusso naked GOLD e break-even, dalla sequenza del 14/08
(naked alle 07:42, zona col typo `4342 - 4450` alle 07:45 rifiutata, edit corretto alle 10:06:
2 posizioni senza SL per 24 minuti, poi chiuse a -234 da un comando di break-even).
EA: `InpNakedFallbackSlPoints` (default 1200 pt = 12 $ sull'oro) mette subito uno SL
provvisorio sull'apertura `OPEN_NOW`, sostituito dai livelli veri all'`UPDATE_OPEN`
(log `NAKED_FALLBACK_SL`); `InpBeNeverWorseThanEntry` (default true) fa saltare il
break-even quando SL=entry non è applicabile, invece di "clampare" lo stop oltre l'entry
e liquidare la posizione (log `BE_SKIPPED_WORSE_THAN_ENTRY`). Bridge: un `UPDATE_OPEN`
con zona inutilizzabile ma SL/TP coerenti fra loro non viene più scartato in blocco —
la zona viene rimossa e il payload marcato `levels_only: true`, così l'EA applica SL/TP
alle posizioni aperte e non apre nulla se non ce ne sono. Parser GOLD: riconosciute le
forme con `NOW` prima dell'asset ("Go sell now gold !") e le locuzioni francesi
(`en vente`, `a vendre`, `en achat`); l'edit che aggiunge al naked solo il prezzo
("Go sell now gold ! 4357", "4259 sell gold now") non emette più un `UPDATE_OPEN` senza
livelli — il naked resta in attesa del setup completo.

**2.18 / MT5 2.19 / MT4 1.06:** parser GOLD — il canale a volte ripubblica lo stesso
setup tradotto ("Gold on sale now", "Oro a la venta ahora", "Precio actual del oro",
"COMPRAR/VENTA XAUUSD") o scrive `Typ:` per `Tp:`, e decora i livelli con emoji
("ZONA ➡️ 4425 - 4422"): tutte queste forme ora emettono il setup, con `entry_range`
popolato anche dietro le label `ZONE/ZONA/PRECIO ACTUAL`. Quando il testo tradotto perde
la direzione, questa si ricava dalla posizione di SL e TP rispetto alla zona. Parser IVAN —
un'entry incoerente ma con SL e TP coerenti fra loro (`XAUUSD SELL 4326` con SL 4436 e TP
4420→4408, entry vera ~4427) non fa più scartare il segnale: si apre a mercato
(`entry=null`, log `ENTRY_TYPO_MARKET`). Lato EA nuovo `InpProtectExistingLevels`
(default true): quando un setup nuovo arriva con posizioni aperte e `allow_stack=false`,
l'EA ne modifica SL/TP ma non applica più un TP dal lato in perdita rispetto al prezzo di
apertura della posizione (`MODIFY_SKIPPED_ADVERSE_TP`) né uno SL già superato dal mercato
(`MODIFY_SKIPPED_CROSSED_SL`), che il 12/08 avevano chiuso un BUY GOLD a -86,77.

**2.17 / MT5 2.18 / MT4 1.05:** parser IVAN — i desiderativi ("vorrei rientrare",
"volevo rientrare", "mi piacerebbe rientrare") non aprono più il rientro, e i consuntivi
con verbo di chiusura ("E anche oggi chiudiamo in Profitto", "chiudiamo la settimana")
non emettono più `CLOSE_ALL_SYMBOL` — i comandi espliciti (`CHIUDIAMO ORA`, `USCIAMO`,
`chiudiamo tutto`) restano validi. Lato EA nuovo `InpReentryMaxDriftPctOfSl` (default 40):
un rientro eredita lo SL del setup originale, quindi se il mercato si è già mangiato più
di quella quota della distanza entry→SL il rientro viene scartato
(`REENTRY_CANCELLED`, stat `CANCELLED_REENTRY_DRIFT`). 0 = guard disattivato.

**MT5 2.17:** `InpDdRecoveryLot` — sotto la soglia `InpDdBlockNewAtPct` l'EA non blocca
più tutte le aperture: se l'input è > 0 continua a eseguire i segnali a quel lotto
(0,01 sui preset iFunds) finché l'equity non risale sopra la soglia. Bridge ed EA MT4
invariati (il guard DD esiste solo su MT5).

**2.16 / MT4 1.04:** parser IVAN — gli annunci condizionali di rientro ("se ritraccia
rientriamo", "zona reentry 56-53") non aprono più, "chiudo la rientry" emette
`CLOSE_SELECTIVE keep=ALL_BUT_NEWEST` (chiude solo l'ultimo blocco), "spostiamo lo stop a X"
emette `UPDATE_SL`; lato EA nuovo guard `InpMaxLevelDeviationPct` (scarta i segnali con
livelli fuori scala rispetto al prezzo) e `InpBatchWindowSec`.

**2.15 / MT4 1.03:** `OPEN_NOW` apre subito `tp_levels_expected` ticket (GOLD=2×`fixed_lot_per_tp`); `UPDATE_OPEN` fa fill per-magic senza close/reopen.

Contenuto della 2.14 rispetto alla 2.10 del bridge: parser post-audit (PR #21-#28) —
forme italiane GOLD/FOREX, dedup MSG+EDIT, chiusure selettive `CLOSE_SELECTIVE`,
rientri IVAN con filtro anti-frase-di-attesa — e lato EA guard DD statico su equity,
kill switch manuale, sizing dal serbatoio, cap sui lotti concorrenti, cooldown killswitch a 0.

## Preset → conto

Tutti in `tg_tradingo/mql5/presets/`, si caricano da `Inputs → Load` sul chart dell'EA.

| Preset | Conto | Guard DD | Sizing serbatoio | Canali | Note |
|---|---|---|---|---|---|
| `TG_TradinGo_Vantage_Demo.set` | Vantage demo (Gamehosting) | off | off | gold, forex, stark, ivan, ivanbtc | conto "misura i canali": riceve tutti i canali attivi, nessun guard altera i risultati. ORO VIP dismesso (10/2026) |
| `TG_TradinGo_Ultima_iFunds_Demo.set` | Ultima demo (Gamehosting) | 6%, start 10.000 → floor 9.400 | on, cap 0,05 | ivan, stark | prova delle regole iFunds; `InpMagicOffset=0` per non perdere le posizioni già aperte |
| `TG_TradinGo_Agora_50k_Prop.set` | Agorà Funds 50k Mixed (terminale Ultima, BlueChipBroker-Server) | giornaliero 4%: blocco 3%, chiusura 3,5%; massimo 6% trailing: blocco 3%, chiusura 4,2% | off | ivan 0.01 | suffisso `.ago`; TITANY sullo stesso conto (l'equity lo include, i guard chiudono solo posizioni TG) |
| `TG_TradinGo_iFunds_10k_dd6.set` | iFunds 10k reale | 6%, start 10.000 → floor 9.400 | on, cap 0,05 | ivan, stark | `InpMagicOffset=500000` |
| `TG_TradinGo_iFunds_50k_dd6.set` | iFunds 50k reale | 6%, start 50.000 → floor 47.000 | on, cap 0,25 | ivan, stark | scalata dopo il 10k |
| `TG_TradinGo_Reale_Personale.set` | conti reali personali | 10%, equity catturata al primo attach | off | ivan, stark (da scegliere) | template: lotti, suffisso simbolo e % vanno adattati al broker |
| `TG_TradinGo_Moneta_10k.set` | Moneta Funded 10k | off | off | ivan, stark | storico: piano abbandonato, lotti fissi 0,02/0,01 |
| `TG_TradinGo_Gamehosting_Demo.set` | demo su VPS amico | off | off | tutti e 5 | usa la junction `MQL5\Files\tradingo` |

Preset MT4 in `tg_tradingo/mql4/presets/`:

| Preset | Conto | Canali | Note |
|---|---|---|---|
| `TG_TradinGo_T4Trade_Reale.set` | T4Trade reale (Contabo) | tutti e 5 (editabili) | lotti 0.01; path `MQL4\Files\tradingo\` |

Dettaglio delle regole iFunds e procedure di test dei guard: [`IFUNDS_SETUP.md`](IFUNDS_SETUP.md).

## Cosa gira in produzione

| Macchina | Componente | Preset |
|---|---|---|
| Gamehosting `100.74.9.8` | bridge Python + terminale Vantage demo | `TG_TradinGo_Vantage_Demo.set` |
| Gamehosting `100.74.9.8` | terminale Xlence reale: **dismesso dal 16/11/2026** (conto azzerato, `Contabo_Xlence_MT5` `enabled=false` nel bridge) | `TG_TradinGo_Xlence_Reale_IVAN.set` (storico) |
| Gamehosting `100.74.9.8` | terminale Ultima Markets / Agorà demo (IVAN + Hybrid) | preset del terminale (Hybrid 0.02/gamba, vedi 2.34) |
| Gamehosting `100.74.9.8` | terminale Axi reale (solo IVAN) | `TG_TradinGo_Axi_Reale_IVAN.set` |
| Contabo `144.91.76.28` | offline da 10/2026: bridge e task MT5 devono restare disabilitati | — |

Il deploy non è automatico: `C:\StatArb\scripts\deploy_tg_tradingo_to_vps.ps1` per il bridge,
copia manuale del `.mq5` + compilazione in MetaEditor per l'EA.
