# Compito 1: collega a un server con un preset, conferma, scrittura e rilettura.
Output docs/assets/tui-server.gif
Source docs/demo/comune.tape

Hide
Type "export TLK_DATA_DIR=$(mktemp -d /tmp/tlk-demo.XXXX) && uv run -q python docs/demo/demo.py prepara $TLK_DATA_DIR >/dev/null && alias tlk='uv run -q python docs/demo/demo.py tui' && clear" Enter
Sleep 4s
Show

Type "tlk" Sleep 400ms Enter
Sleep 4s
Type "1"
Sleep 2.5s
Tab Sleep 300ms Tab Sleep 300ms Tab
Sleep 1s
Enter
Sleep 2s
Type "w"
Sleep 3.5s
Tab
Sleep 800ms
Enter
Sleep 5s
