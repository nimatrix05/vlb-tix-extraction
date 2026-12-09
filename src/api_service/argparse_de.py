"""argparse texts in German for the api_service commands (the fact store must not import bild_service)."""
_ARGPARSE_DE = {
    "usage: ": "Aufruf: ", "options": "Optionen", "optional arguments": "Optionen",
    "positional arguments": "Positionsargumente", "show this help message and exit": "diese Hilfe anzeigen und beenden",
    "%(prog)s: error: %(message)s\n": "%(prog)s: Fehler: %(message)s\n",
    "the following arguments are required: %s": "folgende Argumente fehlen: %s",
    "unrecognized arguments: %s": "unbekannte Argumente: %s",
    "invalid choice: %(value)r (choose from %(choices)s)": "ungültige Auswahl: %(value)r (möglich: %(choices)s)",
    "argument %(argument_name)s: %(message)s": "Argument %(argument_name)s: %(message)s",
    "invalid %(type)s value: %(value)r": "ungültiger %(type)s-Wert: %(value)r",
    "expected one argument": "ein Argument erwartet", "expected at least one argument": "mindestens ein Argument erwartet",
    "one of the arguments %s is required": "eines der Argumente %s ist erforderlich",
    "not allowed with argument %s": "nicht zusammen mit Argument %s erlaubt",
    "ambiguous option: %(option)s could match %(matches)s": "mehrdeutige Option: %(option)s passt zu %(matches)s",
}


def german_argparse() -> None:
    import argparse
    argparse._ = lambda s: _ARGPARSE_DE.get(s, s)
