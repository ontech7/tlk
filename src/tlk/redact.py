"""Masking of log event messages that can carry credentials.

A server command (``setparam …``) and some device lines (``login: …, pass: …``)
can hold APN passwords. Both the headless ``log`` and the TUI log show the
masked message by default; the original line only on explicit request.
"""

import re

SERVER_COMMAND = "Comando ricevuto dal server"
CLI_HOW_TO_SEE = "usa --grezzo per vederlo"

_SETPARAM_TEXT = re.compile(r"(?i)(setparam\S*)\s.*")
_CREDENTIAL_TEXT = re.compile(r"(?i)\b(login|user(?:name)?|pass(?:word)?|pwd|psw)\s*([:=])\s*[^,;]*")


def safe_message(message: str, how_to_see: str = CLI_HOW_TO_SEE) -> str:
    """The event message without server command payloads and credentials.

    ``how_to_see`` tells the reader how to get the original line (it differs
    between the command line and the TUI).
    """
    if message.startswith(SERVER_COMMAND):
        return f"{SERVER_COMMAND} (contenuto nascosto perché può contenere password: {how_to_see})"
    message = _SETPARAM_TEXT.sub(r"\1 …", message)
    return _CREDENTIAL_TEXT.sub(lambda m: f"{m.group(1)}{m.group(2)} …", message)
