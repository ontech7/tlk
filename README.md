<p align="center"><img src="docs/assets/tlk.svg" alt="TLK" width="360"></p>

```
████████╗██╗     ██╗  ██╗
╚══██╔══╝██║     ██║ ██╔╝
   ██║   ██║     █████╔╝
   ██║   ██║     ██╔═██╗
   ██║   ███████╗██║  ██╗
   ╚═╝   ╚══════╝╚═╝  ╚═╝
```

> **English summary.** `tlk` is an unofficial, cross-platform (Windows, macOS, Linux) terminal tool to read, configure and diagnose Teltonika GPS devices over USB. It is an alternative to the Teltonika Configurator (a Windows program) for people who work from a terminal: a mouse-friendly TUI for people, and a headless mode with JSON output for scripts and AI agents. It needs no .NET runtime. Every write is previewed, confirmed, backed up and read back. So far it has been tested only on macOS with a GH5200. Not affiliated with or endorsed by Teltonika. The interface and the docs are in Italian. Licensed under Apache-2.0.

# tlk

`tlk` legge, configura e diagnostica i dispositivi Teltonika collegati via USB, da terminale.

È un'alternativa **non ufficiale** al Teltonika Configurator, un programma per Windows. Il Configurator resta lo strumento di riferimento; `tlk` serve a chi lavora da terminale o su macOS e Linux, e a chi vuole automatizzare. In breve:

- **multipiattaforma**: Windows, macOS e Linux, senza runtime .NET;
- **TUI** per le persone, utilizzabile anche con il mouse;
- **modalità headless** con uscita JSON per gli script e per gli agenti AI.

Il progetto non è affiliato a Teltonika né approvato da loro: vedi [NOTICE](NOTICE).

## Stato

| Sistema | Stato |
|---|---|
| macOS | provato su un GH5200 (firmware 55.02.03, configurazione 7.0.47) |
| Windows | prova in corso |
| Linux | da confermare, non ancora provato su un dispositivo. Il rilevamento è lo stesso degli altri sistemi (pyserial, VID/PID e interfaccia `:1.0`); di specifico per Linux c'è solo il messaggio sui permessi della porta. Per ModemManager e udev vedi [Problemi frequenti](#problemi-frequenti) |

Altri modelli Teltonika con lo stesso collegamento USB potrebbero funzionare, ma non sono stati provati. Se lo provi con il tuo modello, segnala com'è andata.

## Installazione

Servono:

- [uv](https://docs.astral.sh/uv/), che installa anche Python;
- git, che uv usa per scaricare da GitHub.

Installare uv:

- macOS e Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh` (oppure `brew install uv` su macOS);
- Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`.

Installare git:

- macOS: `xcode-select --install` oppure Homebrew;
- Windows: Git for Windows;
- Linux: il pacchetto `git` della distribuzione.

Poi installa `tlk`:

```
uv tool install git+https://github.com/ontech7/tlk
```

Se dopo l'installazione `tlk` non viene trovato, esegui `uv tool update-shell` e riapri il terminale.

- Aggiornare: `uv tool upgrade tlk`.
- Disinstallare: `uv tool uninstall tlk`. I dati (sotto) restano.

## Primo uso: le descrizioni dei parametri

Per mostrare nomi, tipi e limiti dei parametri, `tlk` usa i metadati del modello. Non sono nel repository: si ricavano dalla **tua copia** del Teltonika Configurator.

1. Scarica il Configurator da Teltonika (pagina dei download del tuo modello su <https://wiki.teltonika-gps.com>), secondo le loro condizioni. Serve una versione che comprenda la versione di configurazione del tuo dispositivo (`tlk info` la mostra).
2. Esegui `tlk importa-configurator <percorso>`, con lo zip oppure con il file `.exe`.

Il comando legge il file localmente e salva le tabelle dei parametri nella cartella dati. Non lo installa, non lo esegue, non carica niente in rete. Lo zip poi si può tenere o cancellare.

Le tabelle salvate in `modelli/` vengono dalla tua copia del Configurator e contengono le descrizioni di Teltonika: tienile per te, non condividerle e non metterle in un repository.

Senza questo passo `tlk` funziona lo stesso, ma controlla solo i caratteri dei valori e non i limiti, e lo dice:

- nella TUI, «Collega a un server» e «Applica un profilo» mostrano le differenze ma non scrivono;
- da riga di comando, le scritture proseguono con un avviso e `"metadati": false`.

`tlk modelli` elenca i modelli importati.

### Dove stanno i dati

Modelli importati, backup, log e profili stanno nella cartella dati dell'utente:

| Sistema | Cartella |
|---|---|
| macOS | `~/Library/Application Support/tlk` |
| Windows | `%LOCALAPPDATA%\tlk\tlk` |
| Linux | `~/.local/share/tlk` (o `$XDG_DATA_HOME/tlk`) |

La variabile `TLK_DATA_DIR` ne indica un'altra. Dentro ci sono `modelli/`, `backup/`, `log/`, `profili/` e, se lo crei, `server.yaml`.

## Uso

### Interfaccia a schermo (TUI)

`tlk` senza argomenti apre l'interfaccia. All'avvio la scritta `TLK` si compone e compare una riga per ogni controllo davvero finito (porta, modello, parametri, collegamento). Si salta con Invio, Esc, spazio o un clic. `--senza-animazione` (o `TLK_SENZA_ANIMAZIONE=1`) la toglie; `TLK_MOVIMENTO_RIDOTTO=1` la rende statica.

La prima schermata elenca i compiti, da scegliere con il numero o con un clic:

| Tasto | Compito |
|---|---|
| `1` | Collega a un server (APN, server, porta) |
| `2` | Applica un profilo |
| `3` | Confronta con un profilo |
| `4` | Backup e ripristino |
| `5` | Perché non si collega? (diagnosi) |
| `6` | Log in diretta, in italiano |
| `9` | Modalità esperto: tutti i parametri per sezione e per ID (anche con `tlk --esperto`) |

Altri tasti:

- dappertutto: `l` log, `Esc` indietro, `q` esci;
- nella modalità esperto: `/` cerca, `w` scrivi, `u` annulla, `r` rileggi;
- nel log: spazio pausa, `s` salva, `o` riga originale, `Fine` torna in fondo.

I pulsanti dei server del compito 1 vengono da `server.yaml` nella cartella dati:

```yaml
- nome: Server di prova
  server: server.example.com
  porta: 5027
  protocollo: 0   # facoltativo: 0 TCP (predefinito), 1 UDP
  nota: facoltativa
```

I profili (compiti 2 e 3, `tlk applica`, `tlk confronta`) sono file YAML:

```yaml
modello: GH52:1
nome: Esempio
parametri:
  - id: 2005
    valore: 5027
    nota: facoltativa
```

Un profilo non può contenere la keyword (`10`) né i parametri della SIM o del singolo dispositivo: `2001`–`2003`, `801`, `802`, `4000`–`4199` e `6000`–`6009`. Un valore che YAML leggerebbe come un altro numero o come vero/falso (`010`, `0x1F`, `yes`) va tra virgolette.

### Senza interfaccia (script e agenti)

Ogni sottocomando con `--json` fa una cosa sola, non chiede niente e risponde con una busta JSON:

```
tlk rileva --json                 # dispositivi collegati
tlk info --json                   # modello, firmware, IMEI
tlk stato --json                  # rete, record, batteria, GNSS
tlk leggi 2004 2005 --json        # server e porta
tlk scrivi 2005=5027 --json       # anteprima; con --conferma scrive davvero
tlk backup --json                 # salva la configurazione in un .cfg
tlk diagnosi --secondi 60 --json  # cosa non va, dal più grave
tlk log --segui --secondi 30      # eventi del log, in italiano
```

Codici di uscita principali:

| Codice | Significato |
|---|---|
| `0` | fatto |
| `1` | errore del sistema o di tlk, permessi sulla porta |
| `2` | argomenti mancanti o non validi |
| `10` | nessun dispositivo |
| `11` | porta occupata |
| `12` | dispositivo protetto da keyword |
| `20` | valore non valido: niente è stato inviato |
| `30` / `31` | scrittura fallita / rilettura diversa |
| `130` | interrotto (Ctrl+C) |

Il contratto completo, con tutti i sottocomandi e i campi, è in [docs/headless.md](docs/headless.md). Per un agente AI c'è [AI-GUIDE.md](AI-GUIDE.md).

## Sicurezza

- **Elenco chiuso dei comandi.** Sulla porta escono solo i comandi di un elenco chiuso (`assert_allowed` in [`src/tlk/commands.py`](src/tlk/commands.py)): qualsiasi altro è bloccato prima di toccare la porta. `tlk` non manda mai:
  - il ripristino dei valori di fabbrica;
  - operazioni sul PIN della SIM;
  - bootloader o aggiornamento del firmware;
  - login, impostazione o rimozione della keyword;
  - il riavvio;
  - comandi del Bluetooth.

  Il protocollo è descritto in [docs/protocollo.md](docs/protocollo.md).
- **Conferma.** Ogni scrittura mostra prima l'elenco delle modifiche e chiede conferma: nella TUI con un dialogo, da riga di comando con `--conferma`.
- **Backup.** Ogni scrittura che cambia qualcosa parte da un backup `.cfg` nella cartella `backup/`. Il backup si ripristina con `tlk ripristina` o dalla TUI.
- **Rilettura.** Dopo il salvataggio la configurazione viene riletta e ogni valore confrontato. Se è diversa, la TUI propone di ripristinare il backup.
- **Keyword.** Un dispositivo protetto da keyword si può solo leggere (`info`, `stato`, `diagnosi`, `log`). `tlk` non prova mai a sbloccarlo.
- **Segreti nascosti.** Compaiono come `(riservato)`, salvo che l'ID sia chiesto esplicitamente:
  - `2002` e `2003`: utente e password dell'APN;
  - `802`: PIN Bluetooth;
  - `3003` e `3004`: login e password degli SMS.

  Anche nel log le credenziali sono mascherate, salvo `--grezzo`.

## Problemi frequenti

- **Nessun dispositivo (`10`).** Usa un cavo dati, non solo di ricarica, e controlla che il dispositivo sia acceso. Su Windows installa il driver USB di Teltonika (pagina dei driver su <https://wiki.teltonika-gps.com>).
- **Porta occupata (`11`).** Chiudi il Configurator o qualsiasi programma che usa la porta (un altro `tlk`, `screen`).
- **Linux, permessi.** Se `tlk` non ha i permessi sulla porta (`porta_senza_permessi`), aggiungi l'utente al gruppo `dialout` (su Arch e Fedora `uucp`) con `sudo usermod -aG dialout $USER`, poi esci dalla sessione e rientra.
- **Linux, ModemManager.** Può aprire da solo `/dev/ttyACM*` e mandarci comandi. Fermalo mentre usi `tlk` (`sudo systemctl stop ModemManager`) oppure escludi il dispositivo con una regola udev: `ATTRS{idVendor}=="0e8d", ATTRS{idProduct}=="0023", ENV{ID_MM_DEVICE_IGNORE}="1"`.
- **Windows.** Per la TUI usa Windows Terminal.
- **Segnalare un problema.** Allega i file di `log/` nella cartella dati: `tlk.log`, il registro della TUI, e `tlk-errori.log`, i dettagli di un errore interno. Non allegare i backup `.cfg`: contengono APN e credenziali.

## Sviluppo

```
git clone https://github.com/ontech7/tlk
cd tlk
uv sync
uv run pytest
```

- I test usano un dispositivo finto (`FakeDevice`, `src/tlk/fake.py`) con le risposte di `tests/fixtures`: non serve hardware. La suite completa dura circa 9 minuti.
- Senza dispositivo si prova tutto con `--finto tests/fixtures`, per esempio `uv run tlk --finto tests/fixtures info --json`.

Struttura:

| Percorso | Cosa contiene |
|---|---|
| `src/tlk/commands.py` | i comandi e l'elenco chiuso di quelli ammessi |
| `src/tlk/transport.py`, `router.py` | porta seriale, rilevamento, smistamento di risposte, log e frame |
| `src/tlk/textproto.py`, `fmbx.py` | risposte testuali e frame binari di stato |
| `src/tlk/session.py` | operazioni sul dispositivo: info, lettura, scrittura con backup e rilettura |
| `src/tlk/cfgfile.py`, `profiles.py` | file `.cfg` e profili YAML |
| `src/tlk/diagnosis.py`, `logparse.py` | diagnosi e traduzione del log in italiano |
| `src/tlk/metadata/` | importazione dei metadati dalla copia locale del Configurator |
| `src/tlk/cli.py` | sottocomandi e busta JSON |
| `src/tlk/tui/` | interfaccia a schermo (Textual) |
| `src/tlk/names_it.yaml` | nomi italiani dei parametri, scritti da noi |
| `tests/` | test e fixture (dati di esempio, nessun dato reale) |

### Aggiungere un modello

I metadati non si scrivono a mano: `tlk importa-configurator` crea una tabella per ogni modello e versione di configurazione che trova nella copia locale del Configurator. Per un modello nuovo:

1. importa un Configurator che lo comprenda;
2. controlla con `tlk info` e `tlk leggi` che il dispositivo risponda come descritto in [docs/protocollo.md](docs/protocollo.md);
3. se serve, aggiungi i nomi italiani in `src/tlk/names_it.yaml` e le sezioni in `SECTION_NAMES` (`src/tlk/tui/expert.py`);
4. segnala com'è andata, con modello, firmware e sistema operativo, per la tabella [Stato](#stato).

### Contribuire

- Issue e pull request sono benvenute.
- Nessun file, codice o testo di Teltonika nel repository: niente XML del Configurator, niente descrizioni copiate, niente dump con dati reali (IMEI, ICCID, numeri di telefono, coordinate, credenziali). Le fixture devono essere sintetiche o ripulite.
- Un comando nuovo verso il dispositivo passa sempre dall'elenco chiuso di `src/tlk/commands.py`, con un test.
- Testi dell'interfaccia in italiano, commenti nel codice in inglese.

## Licenza

[Apache-2.0](LICENSE). Vedi anche [NOTICE](NOTICE): il progetto non è affiliato a Teltonika; "Teltonika" e i nomi dei prodotti sono marchi dei rispettivi titolari, usati solo per indicare i dispositivi compatibili.
