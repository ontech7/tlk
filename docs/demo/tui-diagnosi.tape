# Log in diretta, in italiano, poi «Perché non si collega?».
Output docs/assets/tui-diagnosi.gif
Source docs/demo/comune.tape

Hide
Type "export TLK_DATA_DIR=$(mktemp -d /tmp/tlk-demo.XXXX) && uv run -q python docs/demo/demo.py prepara $TLK_DATA_DIR >/dev/null && alias tlk='uv run -q python docs/demo/demo.py tui --senza-animazione' && clear" Enter
Sleep 4s
Show

Type "tlk" Sleep 400ms Enter
Sleep 3s
Type "6"
Sleep 7s
Escape
Sleep 1s
Type "5"
Sleep 11s
