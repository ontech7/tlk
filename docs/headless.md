# tlk senza interfaccia: contratto per gli script e per gli agenti

`tlk <sottocomando> --json` fa una cosa sola, non chiede mai niente e risponde con **una** busta JSON su stdout. È il modo in cui uno script o un agente AI usa tlk (vedi anche [`AI-GUIDE.md`](../AI-GUIDE.md)). Senza `--json` lo stesso comando scrive testo in italiano per le persone. Senza sottocomando parte l'interfaccia a schermo (TUI); con `--json` e senza sottocomando, invece, tlk esce con `2` (`input_mancante`): un agente non resta mai fermo davanti a una schermata.

## La busta

```json
{"ok": true, "comando": "info", "dati": {…}, "errore": null}
{"ok": false, "comando": "scrivi", "dati": null, "errore": {"codice": "valore_non_valido", "messaggio": "…"}}
```

- Una sola busta per chiamata, su una riga, in UTF-8 (`ensure_ascii` spento: le lettere accentate restano tali).
- Unica eccezione: `log --segui --json` scrive un oggetto JSON per riga, uno per evento (vedi sotto).
- Con un errore `dati` è di solito `null`. Fanno eccezione:
  - scrittura fallita (`scrittura_fallita`, `rilettura_diversa`): `dati` è il resoconto della scrittura (`WriteReport`), così si sa cosa è stato scritto e dove sta il backup;
  - più dispositivi collegati senza `--porta`: `dati = {"dispositivi": [DeviceCandidate…]}`.
- `dati`, quando è un oggetto e il comando è riuscito, ha sempre la chiave `"avvisi"`: un elenco (spesso vuoto) di frasi da riferire alla persona, le stesse che senza `--json` compaiono come righe `Attenzione: …`. Per esempio: modello del profilo non verificabile, metadati mancanti, scrittura con uscita dalla modalità configurazione non confermata o con parametri inviati senza conferma, configurazione non letta nella diagnosi.
- Anche gli argomenti sbagliati (sottocomando sconosciuto, opzione mancante) danno una busta, con codice `input_mancante`, quando nella riga di comando c'è `--json`; `comando` è il sottocomando riconosciuto nella riga, se c'è.
- Le opzioni si scrivono per intero: `--conf` non vale `--conferma` (codice `2`).
- In caso di errore interno di tlk (un difetto del programma) la busta ha codice `errore_interno`, uscita `1`, e i dettagli tecnici vanno su stderr.

Senza `--json` un errore è una riga sola su stderr (`Errore: …`), mai un traceback; gli avvisi sono righe `Attenzione: …` su stdout.

## Codici di uscita

| Codice | `errore.codice` | Quando |
|---|---|---|
| `0` | (busta con `ok: true`) | fatto |
| `1` | `errore`, `errore_interno`, `porta_senza_permessi` | errore del sistema operativo o difetto di tlk; su Linux e macOS `porta_senza_permessi` se l'utente non può aprire la porta (Linux: gruppo `dialout`, vedi il README) |
| `2` | `input_mancante`, `comando_vietato` | argomenti mancanti o non validi, file illeggibile, più dispositivi senza `--porta`, IMEI diverso senza `--imei-diverso`, modello diverso |
| `10` | `nessun_dispositivo` | nessun dispositivo collegato: il messaggio elenca i controlli (cavo, acceso, driver su Windows) |
| `11` | `porta_occupata` | la porta la usa un altro programma (Configurator, un altro tlk, screen) |
| `12` | `dispositivo_protetto` | il dispositivo ha la keyword: sono possibili solo `info`, `stato`, `diagnosi`, `log` |
| `20` | `valore_non_valido` | valore fuori tipo o limiti, con `;` `:` o a capo, o parametro che il dispositivo non ha. Niente è stato inviato |
| `30` | `scrittura_fallita`, `errore_protocollo`, `collegamento_perso` | scrittura interrotta, risposta inattesa, cavo staccato |
| `31` | `rilettura_diversa` | la configurazione riletta dopo la scrittura è diversa |
| `40` | `metadati_mancanti` | riservato: oggi nessun sottocomando lo usa. Senza metadati (o con un file dei metadati danneggiato) `scrivi`, `applica` e `ripristina` proseguono con `"metadati": false` e un avviso, cioè controllando solo i caratteri dei valori. Nell'interfaccia, invece, senza metadati i compiti «Collega a un server» e «Applica un profilo» non scrivono (leggono e mostrano le differenze); backup, ripristino e modalità esperto scrivono |
| `130` | `interrotto` | Ctrl+C. La porta è chiusa e la modalità configurazione è già stata chiusa |

Un Ctrl+C durante una scrittura diventa `scrittura_fallita` (codice `30`) con il resoconto in `dati`.

## Opzioni comuni

Valgono prima o dopo il sottocomando (`tlk --json info` = `tlk info --json`).

| Opzione | Cosa fa |
|---|---|
| `--json` | uscita JSON (la busta) |
| `--porta PORTA` | usa questa porta seriale; serve quando sono collegati più dispositivi |
| `--finto DIR` | nessuna porta vera: un dispositivo finto che risponde con i file di `DIR` (per esempio `tests/fixtures`) |
| `--esperto` | solo per la TUI: apre la schermata esperto |

Senza `--porta` tlk cerca i dispositivi Teltonika collegati (interfaccia USB 0): con nessuno esce con `10`, con più di uno esce con `2` e l'elenco.

## Oggetti in `dati`

Gli oggetti del nucleo compaiono con i nomi dei loro campi (in inglese, come nel codice); le altre chiavi sono in italiano. Questo elenco è il contratto: i campi non cambiano nome. Le chiavi dei dizionari sono testo (`"2005"`), i percorsi sono testo, i byte sono esadecimali.

| Oggetto | Campi |
|---|---|
| `DeviceInfo` | `firmware`, `cfg_version`, `hardware` (`"GH52:1"`), `imei`, `spec_id`, `fw_revision`, `sim1`, `raw` (tutte le voci di `:cfg_info`, per numero) |
| `DeviceStatus` | `modem`, `sim`, `operator`, `signal` (0-4), `gprs`, `records_sent`, `last_record`, `last_server_response` (secondi epoch UTC), `battery_pct`, `voltage_mv`, `gnss_fix`, `satellites`, `source` (`"fmbx"` o `"log"`); `null` = sconosciuto |
| `Change` | `id`, `label` (nome italiano o `Parametro N`), `current` (valore attuale, `null` se manca), `target`, `include` |
| `WriteReport` | `backup` (percorso del `.cfg` di prima, `null` se non è cambiato niente), `written` (`{id: valore}` scritti e confermati), `uncertain` (inviati senza conferma: forse applicati), `verified` (`{id: true/false}` dopo la rilettura), `error` (messaggio, oppure `null`) |
| `Finding` | `severity` (`"problema"`, `"attenzione"`, `"ok"`), `title`, `detail` |
| `DeviceCandidate` | `port`, `description`, `vid`, `pid`, `interface` |
| `ModelKey` | `hw`, `cfg_version`, `fm_type` |
| evento del log (oggetto di tlk, non `LogEvent`) | `ora`, `categoria`, `messaggio`, `suggerimento`; `grezzo` solo con `--grezzo` |

Attenzione a `WriteReport` restituito con `ok: true`: se `error` non è `null` la scrittura è stata salvata e riletta uguale, ma l'uscita dalla modalità configurazione non è stata confermata; se `uncertain` non è vuoto, quei parametri potrebbero essere stati applicati. Va detto alla persona, non trattato come un successo pulito (le stesse cose sono anche in `avvisi`).

### Valori riservati

I valori di `2002` (utente dell'APN), `2003` (password dell'APN), `802` (PIN Bluetooth), `3003` (login degli SMS) e `3004` (password degli SMS) compaiono come `"(riservato)"`, sia nel JSON sia nel testo, a meno che l'ID sia scritto esplicitamente nella riga di comando (`leggi 2003`, `scrivi 2003=…`). Vale per `leggi` senza ID, per le anteprime e i resoconti di `ripristina` e `applica` (`Change.current`, `Change.target`, `WriteReport.written`, `WriteReport.uncertain`, anche nella busta di una scrittura fallita) e per `confronta`. Un argomento `ID=VALORE` malformato non viene mai ripetuto nel messaggio d'errore, e nemmeno un valore riservato rifiutato perché fuori tipo o fuori dai limiti. La keyword (`10`) non si legge e non si scrive mai: `leggi` la toglie dall'elenco e `leggi 10` è rifiutato con codice `2`.

## Sottocomandi

Gli esempi usano il dispositivo finto e si lanciano dalla cartella del repository; con un dispositivo vero basta togliere `--finto tests/fixtures`. Il profilo degli esempi è [`examples/profilo-esempio.yaml`](../examples/profilo-esempio.yaml). Gli esempi con un file `.cfg` (`ripristina`) sono illustrativi: al posto del nome usa un backup che hai fatto con `tlk backup`. Le uscite sono accorciate (`…`), percorsi e date cambiano.

### `rileva`

Elenca i dispositivi collegati, senza aprire la porta. `dati = {"dispositivi": [DeviceCandidate…]}`; nessuno → `10`.

```
$ tlk rileva --json
{"ok": true, "comando": "rileva", "dati": {"dispositivi": [{"port": "/dev/cu.usbmodem1100", "description": "…", "vid": 3725, "pid": 35, "interface": 0}]}, "errore": null}
```

### `info`

Modello, firmware, IMEI e SIM; non entra mai in modalità configurazione. `dati` = `DeviceInfo` più `"protetto": bool` (keyword attiva e non autorizzata).

```
$ tlk --finto tests/fixtures info --json
{"ok": true, "comando": "info", "dati": {"firmware": "55.02.03", "cfg_version": "7.0.47", "hardware": "GH52:1", "imei": "350000000000001", …, "protetto": false}, "errore": null}
```

### `stato`

Lo stato attuale dal dispositivo (FMBX); se il dispositivo non risponde, dal log. `dati` = `DeviceStatus` (più `avvisi`). Non entra in modalità configurazione e funziona anche su un dispositivo con keyword.

```
$ tlk --finto tests/fixtures stato --json
{"ok": true, "comando": "stato", "dati": {"modem": 1, "sim": 0, "operator": 22210, "signal": 4, "gprs": 1, …, "source": "fmbx"}, "errore": null}
```

### `leggi [ID…]`

Legge la configurazione (entra ed esce dalla modalità configurazione da solo). Senza ID la legge tutta. `dati = {"parametri": {"id": "valore"}, "mancanti": [id…]}`. Senza ID i valori riservati (`2002`, `2003`, `802`, `3003`, `3004`) sono `"(riservato)"`; chiesti per ID si vedono. Dispositivo con keyword → `12`.

```
$ tlk --finto tests/fixtures leggi 2004 2005 --json
{"ok": true, "comando": "leggi", "dati": {"parametri": {"2004": "server.example.com", "2005": "5070"}, "mancanti": []}, "errore": null}
```

### `scrivi ID=VALORE… [--conferma]`

Ogni coppia si divide al primo `=` (`2004=a=b` scrive `a=b`). L'ID `10` (keyword) non si scrive mai (`2`). I valori si controllano con i metadati del modello, se importati, altrimenti solo nei caratteri; un valore non valido esce con `20` **prima** di entrare in modalità configurazione, anche senza `--conferma`. Anche un ID che il dispositivo non ha esce con `20`.

- Senza `--conferma`: anteprima, niente viene scritto. `dati = {"modifiche": [Change…], "scritto": false, "metadati": bool, "senza_metadati": [id…]}`.
- Con `--conferma`: backup `.cfg`, scrittura, salvataggio, rilettura. `dati` = `WriteReport` più `metadati` e `senza_metadati`.

`metadati: false` vuol dire che i limiti non sono stati controllati (modello non importato); `senza_metadati` elenca gli ID controllati solo nei caratteri.

```
$ tlk --finto tests/fixtures scrivi 13050=40 --json
{"ok": true, "comando": "scrivi", "dati": {"modifiche": [{"id": 13050, "label": "Volume", "current": "100", "target": "40", "include": true}], "scritto": false, "metadati": false, "senza_metadati": [13050]}, "errore": null}

$ tlk --finto tests/fixtures scrivi 13050=40 --conferma --json
{"ok": true, "comando": "scrivi", "dati": {"backup": "…/backup/GH52_1-0001_2026-12-02_15-04.cfg", "written": {"13050": "40"}, "uncertain": {}, "verified": {"13050": true}, "error": null, "metadati": false, "senza_metadati": [13050]}, "errore": null}

$ tlk --finto tests/fixtures scrivi 2005=70000 --json      # con i metadati importati
{"ok": false, "comando": "scrivi", "dati": null, "errore": {"codice": "valore_non_valido", "messaggio": "Parametro 2005: 70000 è fuori dai limiti (0–65535)"}}
```

Scrittura fallita (cavo staccato, rilettura diversa): codice `30` o `31`, `dati` = `WriteReport`, il messaggio dice cosa è stato scritto e dove sta il backup.

### `confronta PROFILO|FILE.cfg`

Confronta la configurazione del dispositivo con un profilo YAML o con un file `.cfg` (la keyword `10` non si confronta mai). Non scrive niente. `dati = {"modifiche": [Change…], "uguali": n, "origine": "percorso"}`; in `Change` `current` è il valore del dispositivo e `target` quello del file.

```
$ tlk --finto tests/fixtures confronta examples/profilo-esempio.yaml --json
{"ok": true, "comando": "confronta", "dati": {"modifiche": [{"id": 13050, "label": "Volume", "current": "100", "target": "40", "include": true}], "uguali": 1, "origine": "examples/profilo-esempio.yaml"}, "errore": null}
```

### `applica PROFILO [--conferma]`

Come `scrivi`, con i parametri del profilo. Un profilo non può contenere la keyword né i parametri della SIM o del singolo dispositivo (`2001`–`2003`, `801`, `802`, `4000`–`4199`, `6000`–`6009`): esce con `20`. Se i metadati dicono che il profilo è per un altro modello esce con `2`; se non si può verificare, avvisa e prosegue. `dati` come per `scrivi`.

```
$ tlk --finto tests/fixtures applica examples/profilo-esempio.yaml --conferma --json
{"ok": true, "comando": "applica", "dati": {"backup": "…", "written": {"13050": "40"}, "uncertain": {}, "verified": {"13050": true}, "error": null, "metadati": false, "senza_metadati": [13050]}, "errore": null}
```

### `backup [FILE]`

Salva la configurazione in un `.cfg` del Configurator. Senza `FILE` va nella cartella dati di tlk, in `backup/`, con il nome `<modello>-<ultime 4 cifre dell'IMEI>_<AAAA-MM-GG_hh-mm>.cfg`, per esempio `GH52_1-0001_2026-12-02_15-04.cfg` (`<modello>` è il nome del modello dei metadati importati, se ci sono, altrimenti `GH52_1`; un secondo backup nello stesso minuto prende `_2`, `_3`…). Non sovrascrive mai un file che esiste (`2`). `dati = {"file": "percorso", "parametri": n}`.

```
$ tlk --finto tests/fixtures backup --json
{"ok": true, "comando": "backup", "dati": {"file": "…/backup/GH52_1-0001_2026-12-02_15-04.cfg", "parametri": 6173}, "errore": null}
```

### `ripristina FILE.cfg [--conferma] [--imei-diverso]`

Riporta il dispositivo ai valori di un `.cfg`. Scrive solo i parametri diversi, mai la keyword `10`; quelli del file che il dispositivo non ha sono ignorati e elencati.

- Il modello del file (`HwVersion`) deve essere quello del dispositivo, altrimenti `2`.
- Un `.cfg` non contiene l'IMEI: tlk lo ricava dal nome dei suoi backup (`…-<ultime 4 cifre>_<data>.cfg`). Se le cifre sono diverse da quelle del dispositivo, o il nome non è quello di un backup di tlk (file del Configurator, rinominato), serve `--imei-diverso`, altrimenti `2`.
- Con `--imei-diverso` e un file non di questo dispositivo, i parametri della SIM e del singolo dispositivo (`2001`–`2003`, `801`, `802`, `4000`–`4199`, `6000`–`6009`) non si scrivono e finiscono in `esclusi`.

`dati` come per `scrivi`, più `imei_file` (le 4 cifre o `null`), `stesso_dispositivo`, `esclusi`, `ignorati`.

```
$ tlk --finto tests/fixtures ripristina GH52_1-0001_2026-12-02_10-00.cfg --json
{"ok": true, "comando": "ripristina", "dati": {"modifiche": [{"id": 13050, …}], "scritto": false, "metadati": false, "senza_metadati": [13050], "imei_file": "0001", "stesso_dispositivo": true, "esclusi": [], "ignorati": []}, "errore": null}

$ tlk --finto tests/fixtures ripristina GH52_1-9999_2026-12-02_10-00.cfg --json
{"ok": false, "comando": "ripristina", "dati": null, "errore": {"codice": "input_mancante", "messaggio": "Il dispositivo ha IMEI che finisce per 0001 e il file è del dispositivo con IMEI che finisce per 9999. Per ripristinarlo lo stesso aggiungi --imei-diverso: …"}}
```

### `diagnosi [--secondi N] [--senza-configurazione]`

Ascolta il log del dispositivo per `N` secondi (60 se non indicato; lo accende e poi lo rispegne), legge lo stato e la configurazione e dice cosa non va, dal più grave. La configurazione (APN, server, sonno, quando generare i record) si legge con `getcfg`, in sola lettura: entra in modalità configurazione e ne esce sempre. Su un dispositivo con keyword non la legge e lo dice. Con `--senza-configurazione` non entra mai in modalità configurazione, ma allora non controlla APN, server, sonno e orario dei record, e lo dice.

`dati = {"risultati": [Finding…], "stato": DeviceStatus, "eventi_letti": n, "configurazione_letta": bool, "protetto": bool}`. Le righe del log non compaiono mai nella diagnosi. Se la lettura della configurazione fallisce (risposta mancante o inattesa), la diagnosi esce lo stesso con `configurazione_letta: false` e un avviso. Su un dispositivo con keyword stato (FMBX) e log si leggono lo stesso.

```
$ tlk --finto tests/fixtures diagnosi --secondi 30 --json
{"ok": true, "comando": "diagnosi", "dati": {"risultati": [{"severity": "problema", "title": "…", "detail": "…"}], "stato": {…}, "eventi_letti": 42, "configurazione_letta": true, "protetto": false}, "errore": null}
```

### `log [--segui] [--secondi N] [--categorie c1,c2] [--grezzo]`

Gli eventi del log del dispositivo, in italiano. Categorie: `rete`, `record`, `modem`, `gps`, `comando`, `sonno`, `errore`, `altro`.

- Senza `--segui`: raccoglie per `N` secondi (10 se non indicato) e risponde con una busta, `dati = {"eventi": [evento…], "secondi": N}`.
- Con `--segui`: un evento per riga finché non premi Ctrl+C (uscita `0`), oppure per `N` secondi con `--secondi`. Con `--json` ogni riga è un oggetto JSON (JSON lines), senza busta; se il collegamento cade a metà, l'ultima riga è una busta di errore.

Un evento è `{"ora": "2026.12.02 10:18:22", "categoria": "rete", "messaggio": "…", "suggerimento": "…" | null}` (ora del dispositivo, UTC).

Senza `--grezzo`, `messaggio` è ripulito: i comandi ricevuti dal server diventano `Comando ricevuto dal server (contenuto nascosto …)`, il testo dopo `setparam` e i valori di `login`, `user`, `pass`, `password`, `pwd`, `psw` diventano `…`. Le righe che tlk non sa spiegare riportano comunque il loro testo originale (ripulito così).

**`--grezzo`** aggiunge `"grezzo"`, la riga del log così come arriva, e lascia `messaggio` senza pulizia. Può contenere credenziali (utente e password dell'APN, comandi dal server con i loro valori): usalo solo quando serve davvero e non incollarne l'uscita in posti condivisi.

```
$ tlk --porta /dev/cu.usbmodem1100 log --segui --categorie errore --json
{"ora": "2026.12.02 10:18:22", "categoria": "errore", "messaggio": "La rete ha rifiutato la connessione dati (APN), causa 3105", "suggerimento": "La rete rifiuta la connessione dati con questo APN. Con Vodafone in 2G usa web.omnitel.it (mobile.vodafone.it viene rifiutato)."}
```

### `modelli`

I modelli di cui sono stati importati i metadati. `dati = {"modelli": [ModelKey…]}`. Non usa il dispositivo.

```
$ tlk modelli --json
{"ok": true, "comando": "modelli", "dati": {"modelli": [{"hw": "GH52:1", "cfg_version": "7.0.47", "fm_type": "GH5200"}]}, "errore": null}
```

### `importa-configurator FILE`

Importa i metadati dei modelli dal Configurator di Teltonika (lo zip ufficiale o il suo `.exe`), nella cartella dati di tlk. `dati = {"modelli": [ModelKey…]}`. File mancante o non valido → `2`.

```
$ tlk importa-configurator ~/Downloads/Configurator.zip --json
{"ok": true, "comando": "importa-configurator", "dati": {"modelli": [{"hw": "GH52:1", "cfg_version": "7.0.47", "fm_type": "GH5200"}, …]}, "errore": null}
```

## Garanzie

- Escono dalla porta solo i comandi dell'elenco chiuso (`assert_allowed` in `src/tlk/commands.py`; il protocollo è in `docs/protocollo.md`).
- `info`, `stato`, `diagnosi --senza-configurazione` e `log` non entrano mai in modalità configurazione. `leggi`, `backup`, `confronta` e `diagnosi` ci entrano solo per leggere, ed escono sempre.
- La modalità configurazione si chiude sempre, anche su errore, cavo staccato o Ctrl+C.
- Ogni scrittura che cambia qualcosa parte da un backup `.cfg` e finisce con una rilettura completa; se non cambia niente, non c'è né backup né scrittura.
- Su un dispositivo con keyword tlk non prova mai a sbloccarlo.
