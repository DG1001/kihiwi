"""Prueft den Denkaufwand des Rechercheagenten je Modell.

    .venv/bin/python -m wissen.recherche_test

Ohne Modell und ohne Dienst. Der Live-Teil ruft hermes mit dem berechneten Wert
auf und prueft, dass der Server ihn annimmt (kein HTTP 400):

    .venv/bin/python -m wissen.recherche_test --live
"""
import os
import subprocess
import sys
from pathlib import Path

from sprachdienst import konfig
from wissen.recherche import _auswerten, denkaufwand


def regeln():
    os.environ.pop("KIHIWI_RECHERCHE_DENKEN", None)
    assert denkaufwand("qwen4-35b-a3b") == "low"            # Qwen4 kennt kein medium
    assert denkaufwand("nemotron-3.5-super") == "medium"    # Standard
    assert denkaufwand("muse-glimmer-1.5") == "medium"      # Glimmer: low..xhigh
    assert denkaufwand("irgendein-neues-modell") == konfig.RECHERCHE_DENKEN_STANDARD
    os.environ["KIHIWI_RECHERCHE_DENKEN"] = "high"          # Umgebung gewinnt
    try:
        assert denkaufwand("qwen4-35b-a3b") == "high"
        assert denkaufwand("nemotron-3.5-super") == "high"
    finally:
        del os.environ["KIHIWI_RECHERCHE_DENKEN"]
    # Jeder Tabellenwert ist ein Wert, den hermes selbst kennt
    bekannt = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
    assert set(konfig.RECHERCHE_DENKEN_JE_MODELL.values()) | {konfig.RECHERCHE_DENKEN_STANDARD} <= bekannt



def auswertung():
    """hermes -Q: Antwort auf stdout, Sitzungskennung und Fehler auf stderr."""
    assert _auswerten("bereit\n", "\nsession_id: 20261219_161158_06e0ad\n", 0) == \
        ("bereit", "20261219_161158_06e0ad")
    # aeltere Fassungen schrieben die Kennung auf stdout
    assert _auswerten("session_id: abc\nbereit\n", "", 0) == ("bereit", "abc")
    # Fehler ohne Antwort: Hermes endet mit 0, die Meldung steht nur auf stderr.
    # Frueher wurde daraus ein leeres Ergebnis ("Das Ergebnis ist eine Aufstellung").
    try:
        _auswerten("", "Error: HTTP 400: unsupported reasoning_effort\n\nsession_id: x\n", 0)
    except RuntimeError as e:
        assert "HTTP 400" in str(e) and "session_id" not in str(e), e
    else:
        raise AssertionError("leere Antwort mit Fehler auf stderr muss scheitern")
    try:
        _auswerten("\n", "\nsession_id: x\n", 0)
    except RuntimeError as e:
        assert "keine Antwort" in str(e), e
    else:
        raise AssertionError("leere Antwort muss scheitern")


def live():
    modell = konfig.LLM_MODEL
    wert = denkaufwand(modell)
    arbeit = Path("/tmp/kihiwi-recherche-test")
    arbeit.mkdir(exist_ok=True)
    r = subprocess.run(
        [str(Path.home() / ".local/bin/hermes"), "chat", "-Q", "--no-restore-cwd",
         "--in", str(arbeit), "-m", modell, "--reasoning", wert,
         "-q", "Antworte nur mit dem Wort: bereit"],
        capture_output=True, text=True, timeout=180, cwd=str(arbeit))
    assert "HTTP 4" not in r.stdout + r.stderr, (modell, wert, r.stdout[-300:])
    assert "bereit" in r.stdout.lower(), (modell, wert, r.stdout[-300:])
    print(f"  {modell} mit --reasoning {wert}: angenommen")


if __name__ == "__main__":
    regeln()
    auswertung()
    print("Regeln ok")
    if "--live" in sys.argv:
        live()
        print("live ok")
