"""Prueft, dass die Erschliessung das Modell vermerkt, das geantwortet hat.

    .venv/bin/python -m wissen.erschliessen_test

Braucht kein Sprachmodell: die Aufrufe zum Motor sind ersetzt, der Index liegt
in einem Wegwerfordner.
"""
import asyncio
import tempfile
from pathlib import Path

from . import erschliessen, index


def modell_vermerkt():
    # Bis 28.12.2026 stand hier der eingestellte Name (konfig.LLM_MODEL). Nach
    # einem Modellwechsel war in der Tabelle nicht mehr zu erkennen, welche
    # Schlagwoerter von welchem Modell stammen.
    c = index.verbinden()
    index.dokument_setzen(c, "probe", "a.md", "Probe", "a.md", "2026-12-28", "f1",
                          [("Kopf", "Ein Probetext ueber Kaffeemaschinen und Filter.")])
    c.commit()
    c.close()
    e = asyncio.run(erschliessen.alles())
    assert e["erledigt"] == 1, e
    c = index.lesen()
    zeilen = c.execute("SELECT modell, woerter FROM erschliessung").fetchall()
    c.close()
    assert [tuple(z) for z in zeilen] == [("anderes-modell", "Kaffee, Filter")], \
        [tuple(z) for z in zeilen]


if __name__ == "__main__":
    erschliessen.modell_am_endpunkt = lambda: "anderes-modell"
    erschliessen.motor_bereit = lambda modell: None
    erschliessen.parallelitaet = lambda: 2
    erschliessen._einmal = lambda text, modell: "Kaffee, Filter"
    with tempfile.TemporaryDirectory() as t:
        index.DB = Path(t) / "index.db"
        modell_vermerkt()
    print("Erschliessung ok")
