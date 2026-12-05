# CH_GOLDCLUB — GOLD CLUB ITALY (VIP)

| Campo | Valore |
|---|---|
| Telegram ID | `-1004374612489` (il canale free "GOLD CLUB ITALY" è un altro ID, non agganciato) |
| Parser | `gold_club` (`parser_gold_club` in `tradingo_bridge.py`) |
| Signal file | `signal_ch_goldclub.json` → chiave EA `goldclub`, tag commento `GOLDCLUB` |
| Magic base | `20000` (gambe `20001..20004`) |
| Target | demo Vantage `TradinGo_Local` (login 24988286), poi reale FPG `Gamehosting_FPG_MT5` (oggi `enabled=false`) |
| Storico | `docs/fixtures/goldclub_history.jsonl` — 819 messaggi dal 31/08 al 04/12/2026 |
| Replay | `python tools/goldclub_replay.py --from 2026-11-28 --to 2026-12-04 --all` → [`GOLDCLUB_REPLAY.md`](GOLDCLUB_REPLAY.md) |

## Come è stato letto lo storico

Il canale non era in config, quindi `fetch_date_range.py` (che filtra i canali configurati) non era
utilizzabile. Sulla VPS Gamehosting: copia fisica di `C:\TelegramBridge\telegram_bridge_session.session`
in `C:\agent_out\`, `TelegramClient(copia, receive_updates=False)` e solo `iter_messages` (nessun
handler, nessun consumo di update), poi copia cancellata. Il bridge live e la sua sessione non sono
stati toccati. Il file salvato contiene solo id, date, reply, tipo di media e testo dei post del
canale (nessun utente, link o numero).

Telegram restituisce solo l'ultima versione di un messaggio editato: 609 messaggi su 819 hanno un
edit (mediana 4 minuti dopo l'invio, 10% oltre 2,5 ore), quindi il replay vede i setup già nella
forma finale.

## Formato dei setup

```
XAUUSD BUY NOW 3575        EURUSD SELL NOW 1.09641     USDCAD SELL 1.42490
TP1 3580                   TP1 1.09453                 TP1 1.42377
TP2 3585                   TP2 1.09251                 TP2 1.42263
TP3 3591                   SL 1.09850                  SL 1.42613
SL 3564                                                📊setup di rimbalzo su resistenza
```

- Oro (prevalente, 144/160 setup): entry singola a mercato (`NOW`, a volte assente), TP1-TP3 a
  +5/+10/+16 $ circa, SL a 11-13 $. Ogni tanto `TP4 <prezzo>` o `TP3/TP4 open` (gamba runner).
- Forex (EURUSD dal 27/10, USDCAD/USDJPY/USDCHF dal 02/12 con descrizione `📊setup di ...`): TP1-TP2, SL a 12-25 pip; a volte SL prima del TP e `TP` senza numero.
- Nessun range, nessun pendente, nessuna size nel messaggio. Indicazione lotti nel post fissato
  (oro: 0.01-0.02 fino a 500 €, da 0.05 sopra 1000 €; forex: 0.10-0.20 con 250 €).
- Varianti gestite: `SL — 4160`, `?SL`, `STOP LOSS`, `Sl`, `TP 1`, `TP` non numerati, prezzi con
  spazio interno (`41 75`), setup spezzato su più messaggi (`XAUUSD SELL NOW 3996` / `Tp1 3991` /
  `Tp2 3987` / `SL 4004`, oppure `... Sl` e il prezzo nel messaggio dopo, entro 5 min).

## Correzioni

| Messaggio reale | Azione |
|---|---|
| EDIT del setup con SL/TP diversi | `UPDATE_OPEN levels_only` (mai una seconda apertura) |
| EDIT di un setup mai visto, inviato da meno di 10 min | `OPEN` (es. setup completato via edit) |
| EDIT di un setup vecchio mai visto (dopo restart) | ignorato |
| `Editato / Tp1 3971 / Tp2 3967`, `SL 4004 editato`, `Stop loss editato a 3910` | `UPDATE_OPEN levels_only` sull'ultimo setup (reply o entro 60 min) |
| `Per chi volesse holdare aggiungo anche tp4 4148` | `UPDATE_OPEN` con TP4 in lista (l'EA aggiorna solo le gambe aperte) |
| `USDJPY modifichiamo il target finale al prezzo di 159.955` | `UPDATE_OPEN` con ultimo TP sostituito |
| Setup incoerente (`BUY 3599 … SL 3603`, `USDJPY … SL = entry`) | scartato `LEVELS_INCOHERENT`; un `Era a 3609 prezzo di ingresso` entro 5 min lo riapre, dopo no |
| `Era a 3609 prezzo di ingresso` su posizione già aperta | ignorato (il fill c'è già) |

## Gestione

| Messaggio | Interpretazione | Azione bridge |
|---|---|---|
| `TP1 HIT 50 PIPS🔥`, `TP3 SFONDATO`, `Stoppati ragazzi`, `SL preso ❌` | resoconto: TP/SL sono già sul broker | nessuna |
| `BE RAGAZZI`, `Mettete a BE`, `Stop a BE`, `TP2 HIT … BE ragazzi` | istruzione a tutti | `CHECK_AND_BE` con `be_price` = entry e `be_symbol_only` (EA 2.40: BE solo sul simbolo del setup, mai uno stop peggiore di quello attuale) |
| `Be per chi vuole`, `chi vuole può mettere a BE`, `chi non vuole rischiare …`, `consigliamo … di mettere a BE`, `… se avete trade aperti` | facoltativo / consiglio: Daniele (05/12) li vuole sempre eseguiti | `CHECK_AND_BE` come sopra |
| `TP1 raggiunto, spostiamo lo stop loss al prezzo di ingresso oppure chiusura totale se soddisfatti` (forex, in reply) | BE obbligatorio, chiusura facoltativa | `CHECK_AND_BE` sul simbolo del reply |
| `CHIUDETE TUTTO`, `chiudete ora a be o quasi`, `chiudere ora a metà stop`, `chiudete adesso per chi non ha chiuso prima a TP1` | chiusura di quanto resta | `CLOSE_ALL_SYMBOL` |
| `Chi vuole può chiudere`, `per chi vuole portare a casa profit può chiudere` | facoltativo | nessuna |
| `USDJPY e USDCAD chiusura totale se siete ancora dentro` | chiusura su due simboli | `CLOSE_ALL_SYMBOL` con `symbols="USDJPY,USDCAD"` (EA 2.40; idem BE multi-simbolo) |
| `chiudete le entry peggiori`, `chiudiamo la re-entry`, `BE sulle entrate più brutte` | solo una parte dei setup aperti | `CLOSE_SELECTIVE keep=…` / `CHECK_AND_BE scope=…` (stessa logica di Ivan) |
| News (`FOMC`, `NFP`, `CPI`: "valutate se chiudere", "size ridotte") | avviso | nessuna |
| `Ragazzi prezzo quasi a BE`, `siamo ancora sul BE` | descrittivo | nessuna |

Due setup aperti sullo stesso simbolo condividono i magic `20001..`: chiusure e correzioni valgono
per tutti e due, salvo qualificatori nel testo come sopra (scelta di Daniele, 05/12).

BE e chiusure si applicano al setup in reply (reply a un setup scartato o sconosciuto: nessuna
azione) o, senza reply, all'ultimo setup del simbolo citato (o all'ultimo in assoluto) delle
ultime 12 ore. I setup aperti sono salvati in `state/bridge_state.json` (`gc_trades`, 24 h), così
l'EDIT di un setup già eseguito resta un `UPDATE_OPEN` anche dopo un riavvio del bridge. Ogni nuovo setup ha `allow_stack=true`: il canale
pubblica spesso un nuovo setup sullo stesso simbolo mentre il precedente è ancora aperto a BE, e
senza stack l'EA modificherebbe SL/TP delle posizioni vecchie.

## Lotti per conto

Stesso EA (2.40) su tutti i terminali; per conto cambiano solo `InpChannels` e `InpLotGoldClub`
(lotto per gamba, o per segnale con `InpLotPerSignal=true`). Con `InpLotGoldClub=0` vale il lotto
del bridge (`fixed_lot_per_tp` 0.01).

| Conto | Preset | `InpChannels` | `InpLotGoldClub` |
|---|---|---|---|
| Vantage demo (24988286) | `TG_TradinGo_Vantage_Demo.set` | + `goldclub` | 0.10 (oro 3 × 0.10, SL 11-13 $ ≈ 330-390 $ a setup) |
| FPG reale (da aprire) | `TG_TradinGo_FPG_Reale_GOLDCLUB.set` | `goldclub` | 0.01 (≈ 35-40 $ a setup) |
| Axi, Agorà, altri | invariati | senza `goldclub` | 0 |

## Deploy (solo dopo ok di Daniele)

1. Copiare `tradingo_bridge.py` in `C:\TG_TradinGo\` e aggiungere il blocco `CH_GOLDCLUB` di
   `tradingo_config.example.json` in `C:\TG_TradinGo\tradingo_config.json`.
2. Riavviare il bridge (~10 s).
3. EA 2.40 (`mql5/TG_TradinGoEA.mq5`) compilato e installato uguale su tutti i terminali; su
   Vantage `InpChannels` + `goldclub` e `InpLotGoldClub` dal preset. Gli altri conti non cambiano
   comportamento (input nuovi a 0 / canale non selezionato).
4. FPG: quando il conto esiste, sostituire `<FPG_DATA_DIR>`, `enabled=true`, EA con
   `InpChannels=goldclub`.
