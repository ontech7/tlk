"""Errors raised by tlk. Messages are Italian, class names English.

Every error carries a short machine-readable ``code`` (snake_case, Italian)
and the ``exit_code`` used by the headless commands.
"""


class TlkError(Exception):
    code: str = "errore"
    exit_code: int = 1
    default_message: str = "Errore"

    def __init__(self, message: str | None = None):
        self.message = message or self.default_message
        super().__init__(self.message)


class MissingInput(TlkError):
    code = "input_mancante"
    exit_code = 2
    default_message = "Input mancante o non valido"


class InvalidValue(TlkError):
    code = "valore_non_valido"
    exit_code = 20
    default_message = "Valore fuori tipo o fuori dai limiti"


class NoDevice(TlkError):
    code = "nessun_dispositivo"
    exit_code = 10
    default_message = (
        "Nessun dispositivo trovato: controlla il cavo USB e, su Windows, il driver"
    )


class PortBusy(TlkError):
    code = "porta_occupata"
    exit_code = 11
    default_message = (
        "La porta è occupata da un altro programma (Configurator, un altro tlk, screen)"
    )


class PortPermission(TlkError):
    """POSIX: the user may not open the port (Linux: not in the dialout group)."""

    code = "porta_senza_permessi"
    exit_code = 1
    default_message = "Non hai i permessi per aprire la porta seriale"


class DeviceProtected(TlkError):
    code = "dispositivo_protetto"
    exit_code = 12
    default_message = "Il dispositivo è protetto da keyword: sono possibili solo info, stato, diagnosi e log"


class WriteFailed(TlkError):
    code = "scrittura_fallita"
    exit_code = 30
    default_message = "Scrittura della configurazione fallita"
    # The WriteReport of the write that failed (set by DeviceSession.write_config).
    report: object | None = None


class ReadbackMismatch(TlkError):
    code = "rilettura_diversa"
    exit_code = 31
    default_message = "La configurazione riletta è diversa da quella scritta"
    # The WriteReport of the write that failed (set by DeviceSession.write_config).
    report: object | None = None


class MetadataMissing(TlkError):
    code = "metadati_mancanti"
    exit_code = 40
    default_message = "Metadati del modello mancanti: importa il Configurator con 'tlk importa-configurator <zip>'"


class ForbiddenCommand(TlkError):
    code = "comando_vietato"
    exit_code = 2
    default_message = "Comando non ammesso: non è nell'elenco chiuso e non è stato inviato"


class ProtocolError(TlkError):
    code = "errore_protocollo"
    exit_code = 30
    default_message = "Risposta inattesa dal dispositivo"


class ConnectionLost(ProtocolError):
    """The port stopped working (cable pulled) or the session was closed."""

    code = "collegamento_perso"
    default_message = "Il dispositivo è stato scollegato: controlla il cavo USB e riprova"


class ResponseTimeout(ProtocolError):
    """The device sent no (complete) reply within the timeout."""
