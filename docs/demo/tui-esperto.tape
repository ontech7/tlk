# Modalità esperto: sezioni, un valore fuori dai limiti, la correzione e la scrittura.
Output docs/assets/tui-esperto.gif
Source docs/demo/comune.tape

Hide
Type "export TLK_DATA_DIR=$(mktemp -d /tmp/tlk-demo.XXXX) && uv run -q python docs/demo/demo.py prepara $TLK_DATA_DIR >/dev/null && alias tlk='uv run -q python docs/demo/demo.py tui --senza-animazione' && clear" Enter
Sleep 4s
Show

Type "tlk" Sleep 400ms Enter
Sleep 3s
Type "9"
Sleep 2.5s
Left Sleep 600ms Down Sleep 800ms Right
Sleep 800ms
Down@300ms 5
Sleep 1s
Enter
Sleep 800ms
Type "99999"
Enter
Sleep 2.5s
Backspace@120ms 5
Type "5027"
Enter
Sleep 1.5s
Type "w"
Sleep 3s
Tab
Sleep 800ms
Enter
Sleep 5s
