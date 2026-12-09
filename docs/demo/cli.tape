# Senza interfaccia: testo per le persone, JSON per gli script.
Output docs/assets/cli.gif
Source docs/demo/comune.tape
Set Height 560

Hide
Type "export TLK_DATA_DIR=$(mktemp -d /tmp/tlk-demo.XXXX) && uv run -q python docs/demo/demo.py prepara $TLK_DATA_DIR >/dev/null && alias tlk='uv run -q tlk --finto tests/fixtures' && clear" Enter
Sleep 4s
Show

Type "tlk info" Sleep 300ms Enter
Sleep 2s
Type "tlk leggi 2004 2005" Sleep 300ms Enter
Sleep 2s
Type "tlk scrivi 2005=99999" Sleep 300ms Enter
Sleep 2.5s
Type "tlk scrivi 2005=5027 --conferma" Sleep 300ms Enter
Sleep 4s
Type "clear" Enter
Type "tlk stato --json | jq '.dati | {operator, signal, gprs, battery_pct}'" Sleep 300ms Enter
Sleep 4s
