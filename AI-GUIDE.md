# AI-GUIDE: usare tlk da agente AI

Guida per un agente AI (assistente di programmazione, agente da terminale) che aiuta una persona a configurare o diagnosticare un dispositivo Teltonika con `tlk`. Il contratto completo è in [docs/headless.md](docs/headless.md): questa guida dice **come** usarlo senza fare danni.

Regola di fondo: **tu prepari, la persona decide.** Nessuna scrittura sul dispositivo senza un sì esplicito della persona.

## 1. Install

Servono [uv](https://docs.astral.sh/uv/) e git.

```
uv --version || curl -LsSf https://astral.sh/uv/install.sh | sh        # macOS, Linux
# Windows (PowerShell): powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
git --version
uv tool install git+https://github.com/ontech7/tlk
```

Se `tlk` non viene trovato: `uv tool update-shell`, poi un terminale nuovo. Aggiornare: `uv tool upgrade tlk`.

Installare software sul computer della persona è un'azione che va detta prima: chiedi il permesso se non te l'ha già dato.

## 2. Verify

```
tlk --version
tlk --help
tlk rileva --json
```

- `tlk --version` stampa la versione installata (`tlk 0.1.0`); `tlk --help` elenca i sottocomandi.
- `tlk rileva --json` elenca i dispositivi senza aprire la porta. Se esce con `10`, vedi [Troubleshooting](#11-troubleshooting).

## 3. Import metadata

Per controllare tipi e limiti dei valori, `tlk` vuole i metadati del modello, ricavati dalla copia del Teltonika Configurator che **la persona** scarica da Teltonika:

```
tlk modelli --json                                   # già importati?
tlk importa-configurator <percorso-zip-o-exe> --json
```

- Non scaricare tu il Configurator: chiedi alla persona dove ha messo il file.
- Il comando legge il file localmente; non lo esegue e non lo installa.
- Senza metadati le scritture vanno lo stesso, ma con `"metadati": false` e un avviso: dillo alla persona.

## 4. Headless contract

Ogni sottocomando con `--json` scrive **una** busta JSON su stdout, su una riga:

```json
{"ok": true,  "comando": "info",   "dati": {…, "avvisi": []}, "errore": null}
{"ok": false, "comando": "scrivi", "dati": null, "errore": {"codice": "valore_non_valido", "messaggio": "…"}}
```

- Leggi sempre `ok` e il codice di uscita.
- `dati.avvisi` è un elenco di frasi da **riferire alla persona** così come sono.
- I nomi dei campi sono stabili (contratto): `DeviceInfo`, `DeviceStatus`, `Change`, `WriteReport`, `Finding`, `DeviceCandidate`, `ModelKey`. Vedi la tabella in [docs/headless.md](docs/headless.md).
- Le opzioni vanno scritte per intero (`--conferma`, mai `--conf`).
- Eccezione: `tlk log --segui --json` scrive un oggetto JSON per riga, uno per evento, senza busta.

Codici di uscita:

| Codice | `errore.codice` | Cosa fare |
|---|---|---|
| `0` | — | fatto; controlla comunque `avvisi` |
| `1` | `errore`, `errore_interno`, `porta_senza_permessi` | errore del sistema o di tlk; su Linux, permessi (sotto) |
| `2` | `input_mancante`, `comando_vietato` | argomenti sbagliati, più dispositivi senza `--porta`, IMEI o modello diverso |
| `10` | `nessun_dispositivo` | cavo, accensione, driver |
| `11` | `porta_occupata` | chiudere il programma che tiene la porta |
| `12` | `dispositivo_protetto` | keyword attiva: solo `info`, `stato`, `diagnosi`, `log` |
| `20` | `valore_non_valido` | valore fuori tipo o limiti: **niente è stato inviato** |
| `30` | `scrittura_fallita`, `errore_protocollo`, `collegamento_perso` | `dati` è il `WriteReport`: riferisci cosa è stato scritto e dov'è il backup |
| `31` | `rilettura_diversa` | come `30`; proponi `ripristina` con il backup |
| `130` | `interrotto` | Ctrl+C; la modalità configurazione è già chiusa |

## 5. Safe workflow for a configuration change

1. **Rileva:** `tlk rileva --json`. Con più dispositivi, chiedi alla persona quale e usa `--porta`.
2. **Info:** `tlk info --json`. Riferisci modello (`hardware`), firmware, `cfg_version` e se è `protetto`. L'IMEI per intero non serve: bastano le ultime cifre.
3. **Stato:** `tlk stato --json` per vedere rete, record e batteria prima di cambiare qualcosa.
4. **Leggi:** `tlk leggi <id…> --json` per i parametri che interessano.
5. **Anteprima.** Esegui **senza** `--conferma` uno di questi:
   - `tlk scrivi ID=VALORE… --json`;
   - `tlk applica PROFILO --json`;
   - `tlk confronta PROFILO|FILE.cfg --json`, che non scrive mai.

   Ottieni `dati.modifiche` (`Change`: `id`, `label`, `current`, `target`).
6. **Mostra le modifiche alla persona**, una per riga (`id`, nome, valore attuale → nuovo), con gli avvisi, e chiedi un sì esplicito.
7. **Solo dopo il sì** rilancia lo stesso comando con `--conferma --json`. Se la persona cambia qualcosa, torna al passo 5.
8. **Riferisci il risultato:**
   - `written`: i valori scritti e confermati;
   - `verified`: l'esito della rilettura, `true`/`false` per ID;
   - `backup`: il percorso del `.cfg` di prima;
   - `uncertain`: valori forse applicati;
   - `error`: per esempio, l'uscita dalla modalità configurazione non confermata.

   Un `WriteReport` con `error` o `uncertain` non vuoti **non** è un successo pulito: dillo.

Un valore non valido (`20`) esce prima di toccare il dispositivo, anche senza `--conferma`: correggi e rifai l'anteprima.

## 6. Secrets

- Questi parametri compaiono come `"(riservato)"` se non li chiedi per ID:
  - `2002` e `2003`: utente e password dell'APN;
  - `802`: PIN Bluetooth;
  - `3003` e `3004`: login e password degli SMS.
- Non chiederli per ID e non usare `tlk log --grezzo` se la persona non lo chiede. Anche allora, non ripeterli in chat, nei log, nei commit o nelle issue.
- La keyword (`10`) non si legge e non si scrive mai.
- I backup `.cfg` contengono APN e credenziali: non allegarli e non incollarli da nessuna parte.
- Le tabelle in `modelli/` vengono dalla copia del Configurator della persona e contengono testi di Teltonika: non copiarle, non committarle, non incollarle.

## 7. Restore

```
tlk ripristina FILE.cfg --json              # anteprima
tlk ripristina FILE.cfg --conferma --json   # dopo il sì della persona
```

- Scrive solo i parametri diversi, mai la keyword.
- Il modello del file deve essere quello del dispositivo, altrimenti esce con `2`.
- tlk riconosce il dispositivo dalle ultime 4 cifre dell'IMEI nel nome del backup. Se non coincidono, o se il file non è un backup di tlk, esce con `2` e chiede `--imei-diverso`.
- **Non aggiungere `--imei-diverso` da solo.** Spiega alla persona che il file è di un altro dispositivo (o non riconoscibile) e aggiungilo solo se lo conferma. Con `--imei-diverso` i parametri della SIM e del singolo dispositivo non si scrivono e finiscono in `esclusi`.

## 8. Diagnosis and log

```
tlk diagnosi --secondi 60 --json
tlk diagnosi --senza-configurazione --json      # non entra in modalità configurazione
tlk log --secondi 10 --json                      # una busta con gli eventi
tlk log --segui --secondi 30 --json              # un evento JSON per riga
tlk log --segui --categorie errore,rete --json
```

- `diagnosi` restituisce `risultati` (`Finding`: `severity` = `problema`, `attenzione`, `ok`), già ordinati dal più grave: riferiscili in quest'ordine, con il `detail`.
- Gli eventi del log hanno `ora` (UTC del dispositivo), `categoria`, `messaggio` e `suggerimento`. Il suggerimento è già pensato per la persona.

## 9. Profiles and server.yaml

Le cartelle dati:

- macOS: `~/Library/Application Support/tlk`;
- Windows: `%LOCALAPPDATA%\tlk\tlk`;
- Linux: `~/.local/share/tlk`;
- oppure quella indicata da `TLK_DATA_DIR`.

Un profilo (`profili/<nome>.yaml`):

```yaml
modello: GH52:1
nome: Esempio
parametri:
  - id: 2005
    valore: 5027
    nota: facoltativa
```

- Niente keyword né parametri della SIM o del singolo dispositivo: `2001`–`2003`, `801`, `802`, `4000`–`4199`, `6000`–`6009`.
- I valori ambigui per YAML vanno tra virgolette (`"010"`, `"yes"`).

`server.yaml`, i pulsanti dei server nella TUI:

```yaml
- nome: Server di prova
  server: server.example.com
  porta: 5027
  protocollo: 0   # 0 TCP (predefinito), 1 UDP
```

## 10. Never

- Non usare `--conferma` (né `ripristina --conferma`, né `--imei-diverso`) senza un sì esplicito della persona per **quelle** modifiche.
- Non provare a sbloccare un dispositivo con keyword, né a resettarlo ai valori di fabbrica, aggiornarne il firmware o riavviarlo. tlk non lo permette: non cercare altre strade, rimanda la persona al Configurator di Teltonika.
- Non cancellare i backup.
- Non aprire la porta seriale con altri strumenti mentre tlk lavora.
- Non avviare la TUI (`tlk` senza sottocomando) da un agente. Con `--json` e senza sottocomando tlk esce con `2`.

## 11. Troubleshooting

| Codice | Cosa dire alla persona |
|---|---|
| `10` | Controlla il cavo (deve essere di dati, non solo di ricarica) e che il dispositivo sia acceso. Su Windows installa il driver USB di Teltonika e ricollega. |
| `11` | La porta è occupata: chiudi il Teltonika Configurator, un altro `tlk`, `screen` o simili. |
| `1` + `porta_senza_permessi` (Linux) | `sudo usermod -aG dialout $USER` (su Arch/Fedora `uucp`), poi esci dalla sessione e rientra. Se la porta risulta occupata appena collegata, può essere ModemManager: `sudo systemctl stop ModemManager`. |
| `12` | Il dispositivo è protetto da keyword: tlk può solo leggere info, stato, diagnosi e log. Per sbloccarlo serve il Configurator. |
| `2` con più dispositivi | `dati.dispositivi` elenca le porte: chiedi quale e ripeti con `--porta`. |

## 12. Dry runs with `--finto`

`--finto DIR` sostituisce la porta con un dispositivo finto che risponde con i file di `DIR`. Dal repository clonato:

```
uv run tlk --finto tests/fixtures info --json
uv run tlk --finto tests/fixtures scrivi 13050=40 --json
uv run tlk --finto tests/fixtures scrivi 13050=40 --conferma --json
```

Serve a provare uno script o un flusso senza toccare un dispositivo vero. Anche con `--finto`, una scrittura confermata crea un backup nella cartella dati: per non sporcarla, usa `TLK_DATA_DIR` con una cartella temporanea.
