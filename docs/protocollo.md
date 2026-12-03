# Il protocollo USB, come lo usa tlk

Questo documento descrive quello che `tlk` manda sulla porta USB di un dispositivo e quello che riceve, così come si vede collegando un GH5200 (firmware 55.02.03, configurazione 7.0.47). Non è una specifica ufficiale: altri modelli e altri firmware possono comportarsi in modo diverso. Le parti che tlk non usa non sono descritte.

## Collegamento USB

- Il dispositivo si presenta come porta seriale USB (CDC-ACM) composta, con **VID `0x0E8D`** e **PID `0x0023`**.
- Ha più interfacce: tlk usa solo l'**interfaccia 0**, dove passano sia i comandi sia il log del dispositivo.
  - Windows: la porta COM il cui ID hardware contiene `MI_00`.
  - macOS: `/dev/cu.usbmodem<posizione><interfaccia>`, l'ultima cifra è l'interfaccia (per esempio `…100`).
  - Linux: `/dev/ttyACM*`, l'interfaccia si legge dalla posizione USB (`…:1.0`).
- Parametri: 115200 baud, 8N1, DTR e RTS accesi. Su USB la velocità è nominale. tlk prova ad aprire la porta fino a 4 volte, a 0,3 s di distanza.
- Non c'è nessun handshake né password: l'unica protezione è la keyword di configurazione, se è impostata (vedi `:sec_status`).

## Comandi testuali

- I comandi sono testo ASCII chiuso da `\r` (0x0D).
- Le risposte sono righe chiuse da `\r`. Non hanno CRC né ACK: l'esito si legge dal contenuto.
- Sulla stessa porta il dispositivo scrive il suo **log**. Le righe di log hanno la forma `[AAAA.MM.GG hh:mm:ss]-[CATEGORIA]\t…`, con l'ora del dispositivo in UTC; le righe che le continuano iniziano con un tab.
- Prima di ogni comando tlk spegne il log e lo riaccende dopo, solo se qualcuno lo sta ascoltando. Qualche riga può comunque finire dentro una risposta: tutti i parser di tlk saltano le righe che non riconoscono.

### Log: `.log:0` e `.log:1`

| Comando | Effetto | Risposta osservata |
|---|---|---|
| `.log:0\r` | spegne il log | `Log Disabled for UART[2]` |
| `.log:1\r` | accende il log | `Log Enabled for UART[2]` |

Un dispositivo appena collegato può già mandare il log.

### Informazioni: `:cfg_info:?`

Non entra in modalità configurazione. La risposta è una riga per voce, `cfg_info:<n>:<valore>\r`. Il valore può contenere `:` (`cfg_info:2:GH52:1`): si divide solo ai primi due. tlk usa queste voci:

| `n` | Significato | Esempio |
|---|---|---|
| 0 | versione del firmware | `55.02.03` |
| 1 | versione della configurazione | `7.0.47` |
| 2 | hardware (modello) | `GH52:1` |
| 3 | IMEI | 15 cifre |
| 5 / 6 | stato della SIM 1 / 2 | `WORKING`, `ABSENT` |
| 11 | SpecId | `1` |
| 13 | revisione del firmware | `05` |

Le altre voci compaiono in `DeviceInfo.raw`.

### Keyword: `:sec_status`

Risposta: `<SECSTAT>a,b,c,d,e`, cioè esito, protetto, autorizzato, bloccato, tentativi rimasti (`1` = sì). Se il dispositivo è protetto e non autorizzato, tlk non entra in modalità configurazione e non prova mai a sbloccarlo: restano possibili solo `info`, `stato`, `diagnosi` e `log`.

### Modalità configurazione: `:cfg_connect` e `:cfg_disconnect`

- `:cfg_connect\r` → `<CFG_CONNECT>\r`. Da qui il dispositivo accetta lettura, scrittura e salvataggio della configurazione.
- `:cfg_disconnect\r` chiude la modalità configurazione; tlk non aspetta una risposta. La manda sempre, anche dopo un errore, un cavo staccato o Ctrl+C.

### Lettura della configurazione: `:cfg_getcfg`

Solo in modalità configurazione. La risposta è tutta la configurazione:

```
<GET_PARAMS_START>\r
<id>:<valore>\r          ← una riga per parametro
…
<GET_PARAMS_END>:<N>\r
17 1C 14 00 0D           ← cinque byte che chiudono la risposta
```

- `N` è il numero di righe `id:valore`: tlk lo confronta con quelle lette e, se non coincide, la lettura è un errore.
- Tutti i valori sono testo.
- Un GH5200 con la configurazione 7.0.47 manda 6173 parametri. Se la lettura fallisce, tlk riprova fino a 3 volte.
- Non c'è un comando per leggere un parametro solo: tlk legge tutto e filtra.

### Scrittura: `:cfg_setparam` e `:cfg_save`

Solo in modalità configurazione.

1. `:cfg_setparam:<id>:<valore>;<id>:<valore>…\r`
   - Le coppie sono separate da `;`, senza `;` finale.
   - Ogni comando resta sotto i 1024 caratteri: tlk divide le coppie in più comandi.
   - I valori sono ASCII stampabile senza `;` né `:`, perché il protocollo non ha un modo per includerli.
   - Risposta: `<SETPARAM_RESULT>:<n>\r`, dove `n` è il numero di coppie accettate e deve essere uguale a quelle mandate.
2. `:cfg_save\r` rende permanenti i valori.
   - Risposta: `<SAVE_CFG_RESULT>:1\r` (salvato); un altro numero vuol dire che il salvataggio non è riuscito.
   - Sul GH5200 la risposta arriva dopo circa 1,25 s; tlk aspetta fino a 30 s.

Dopo il salvataggio tlk rilegge tutta la configurazione e confronta ogni valore scritto.

## Stato binario (frame FMBX)

Lo stato del dispositivo (rete, record, batteria, GNSS) viaggia in frame binari, sulla stessa porta e anche fuori dalla modalità configurazione.

### Il frame

Tutti i campi sono big-endian.

```
offset  byte  campo
0       4     "FMBX" (46 4D 42 58)
4       4     RequestId, u32
8       2     CommandId (richiesta) / ResponseId (risposta), u16
10      2     PayloadLength, u16
12      N     payload
12+N    2     CRC, u16
```

- Il CRC è **CRC-16/ARC**: polinomio riflesso 0xA001, valore iniziale 0, nessuno XOR finale (il CRC di `"123456789"` è 0xBB3D). Si calcola su tutto quello che segue `"FMBX"`, cioè da RequestId alla fine del payload.
- La risposta riporta il RequestId della richiesta. tlk parte da 1 e aumenta di uno a ogni richiesta; un frame con un RequestId diverso viene scartato.

### Richiesta di stato (0x0002)

1. tlk manda una richiesta 0x0002 con payload vuoto. Con RequestId 1: `46 4D 42 58 00 00 00 01 00 02 00 00 00 9C`.
2. Il dispositivo risponde con un **Ack** (ResponseId 0x0001), il cui payload di 1, 2 o 4 byte è il numero di frame che seguono. Per esempio, un Ack che annuncia 7 frame: `46 4D 42 58 00 00 00 01 00 01 00 01 07 7F 40`.
3. Seguono i frame annunciati, con ResponseId 0x0003 e lo stesso RequestId. Una risposta 0x0014 è un errore.

Sul GH5200 arrivano 7 frame, per circa 600 ID in tutto. Nessun ID si ripete tra un frame e l'altro: tlk li decodifica uno per uno e li unisce. Un dispositivo che non risponde ai frame FMBX entro pochi secondi viene letto dal log.

### Il payload di stato

Il primo byte si salta. Poi segue una serie di elementi: `id` (u16), `tipo` (1 byte), eventualmente una lunghezza, il valore.

| Tipo | Valore | Sul GH5200 |
|---|---|---|
| 0 / 1 | u8 / i8 | visti |
| 2 / 3 | i16 / u16 | visti |
| 4 | i32 | supportato dal decoder, non visto sul GH5200 |
| 5, 17 | u32 | visti |
| 6 | i64 | supportato dal decoder, non visto sul GH5200 |
| 7 | u64 | visto |
| 8 / 9 | float32 / float64 | visti |
| 16 | testo ASCII, lunghezza in 1 byte | visto |
| 25, 32 | testo ASCII, lunghezza in 1 byte | supportati dal decoder, non visti sul GH5200 |
| 18 | 6 byte grezzi | supportato dal decoder, non visto sul GH5200 |
| 19 | byte grezzi, lunghezza in 1 byte | supportato dal decoder, non visto sul GH5200 |
| 21, 23 | esadecimale di 2, 8 byte | visti |
| 20, 22 | esadecimale di 1, 4 byte | supportati dal decoder, non visti sul GH5200 |
| 24 | esadecimale, lunghezza in 2 byte | visto |

Un tipo che tlk non conosce interrompe la decodifica con un errore.

### ID di stato letti da tlk

Sono i campi di `DeviceStatus`, con i valori osservati sul GH5200:

| ID | Campo | Valore |
|---|---|---|
| 512 | `modem` | 1 = modem in funzione |
| 513 | `sim` | codice dello stato della SIM |
| 514 | `operator` | codice numerico dell'operatore (MCC+MNC, per esempio 22210) |
| 515 | `signal` | livello del segnale, 0–4 |
| 516 | `gprs` | 1 = connessione dati attiva |
| 541 | `records_sent` | record inviati (contatore) |
| 542 | `last_record` | ultimo record inviato, secondi epoch UTC |
| 543 | `last_server_response` | ultima risposta del server, secondi epoch UTC |
| 773 | `voltage_mv` | tensione di alimentazione in mV (via USB circa 5100) |
| 775 | `battery_pct` | carica della batteria in % |
| 256 | `gnss_fix` | 0 = nessun fix |
| 273 | `satellites` | satelliti in uso |

## File `.cfg`

I backup di tlk sono file `.cfg` nello stesso formato di quelli salvati dal Configurator, quindi si aprono anche lì:

- un file gzip di testo latin-1, `chiave:valore;chiave:valore;…;` (con `;` finale);
- prima l'intestazione: `ConfigurationVersion` (`7.0.47`), `HwVersion` (`GH52_1`, con `_` al posto di `:`), `Title` (`CFG for FW 55.02.03++`), `FmType` (`GH5200`), `SpecId`;
- poi le coppie `id:valore`, come in `:cfg_setparam`.

Il nome di un backup di tlk è `<modello>-<ultime 4 cifre dell'IMEI>_<AAAA-MM-GG_hh-mm>.cfg`: il file non contiene l'IMEI, e il nome serve a riconoscere il dispositivo quando si ripristina.

## Comandi ammessi

Ogni byte diretto alla porta passa prima da `assert_allowed` (`src/tlk/commands.py`). Qualsiasi altra cosa è bloccata prima di toccare la porta. L'elenco è chiuso:

- `.log:0\r`, `.log:1\r`, `:cfg_info:?\r`, `:sec_status\r`, `:cfg_connect\r`, `:cfg_getcfg\r`, `:cfg_save\r`, `:cfg_disconnect\r`, esattamente così;
- `:cfg_setparam:` seguito da coppie `id:valore` ben formate, sotto i 1024 caratteri, mai con l'ID 10 (la keyword);
- frame FMBX ben formati (lunghezza coerente con PayloadLength) con CommandId 0x0002, la richiesta di stato. Nessun altro frame FMBX è ammesso.

Fuori dall'elenco, e quindi mai inviati: il ripristino dei valori di fabbrica, le operazioni sul PIN della SIM, la modalità bootloader e l'aggiornamento del firmware, il login, l'impostazione e la rimozione della keyword, il riavvio, il controllo del Bluetooth e qualsiasi frame FMBX diverso dalla richiesta di stato.
