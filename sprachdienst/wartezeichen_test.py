"""Prueft das Wartezeichen: leises "tue-dup", wenn nach WARTEZEICHEN_S noch kein Ton kam.

    .venv/bin/python -m sprachdienst.wartezeichen_test          # nur die Regeln
    .venv/bin/python -m sprachdienst.wartezeichen_test --live   # dazu gegen den laufenden Dienst

Die Regeln brauchen weder Modell noch Dienst: eine Attrappe faengt ab, was der
Dienst an den Client schicken wuerde. Der Live-Teil stellt eine Plauderfrage und
eine Wissensfrage und prueft, dass das Zeichen genau dann kommt, wenn der erste
Ton merklich laenger auf sich warten laesst als WARTEZEICHEN_S.
"""
import asyncio
import json
import sys

from . import konfig
from .gateway import Sitzung


class Attrappe:
    def __init__(self):
        self.gesendet = []

    async def send(self, x):
        self.gesendet.append(json.loads(x) if isinstance(x, str) else x)


def _sitzung(vorlesen=True, ton=False):
    s = object.__new__(Sitzung)          # ohne __init__: kein VAD, kein Rekorder
    s.ws = Attrappe()
    s.vorlesen = vorlesen
    s.ton_gesendet = ton
    return s


async def _lauf(s, warte_s, nach_s, abbrechen=False):
    alt = konfig.WARTEZEICHEN_S
    konfig.WARTEZEICHEN_S = warte_s
    try:
        t = asyncio.create_task(s._wartezeichen())
        await asyncio.sleep(nach_s)
        if abbrechen:
            t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    finally:
        konfig.WARTEZEICHEN_S = alt
    return s.ws.gesendet


def regeln():
    # Kein Ton bis zum Ablauf: genau ein Zeichen
    assert asyncio.run(_lauf(_sitzung(), 0.05, 0.3)) == [{"typ": "warten"}]
    # Ton war schon da: nichts
    assert asyncio.run(_lauf(_sitzung(ton=True), 0.05, 0.3)) == []
    # Stumm geschaltet: nichts
    assert asyncio.run(_lauf(_sitzung(vorlesen=False), 0.05, 0.3)) == []
    # Antwort vor Ablauf fertig (Aufgabe abgebrochen): nichts
    assert asyncio.run(_lauf(_sitzung(), 0.5, 0.05, abbrechen=True)) == []
    # 0 schaltet ab
    assert asyncio.run(_lauf(_sitzung(), 0, 0.2)) == []


def live():
    from .lagebild_gespraech_test import frage
    grenze = konfig.WARTEZEICHEN_S
    for text in ("Hallo, wie geht es dir?", "Was ist ein Wehneltzylinder?"):
        r = frage(text)
        ton = r["erster_ton_s"]
        assert ton is not None, r["gesagt"]
        namen = [m.get("typ") for m in r["nachrichten"]]
        gewartet = "warten" in namen
        if ton > grenze + 0.7:
            assert gewartet, (text, ton, namen)
            assert namen.index("warten") < namen.index("ton"), (text, namen)
        elif ton < grenze - 0.7:
            assert not gewartet, (text, ton, namen)
        print(f"  {text!r}: erster Ton {ton:.1f} s, Wartezeichen: {'ja' if gewartet else 'nein'}")


if __name__ == "__main__":
    regeln()
    print("Regeln ok")
    if "--live" in sys.argv:
        live()
        print("live ok")
