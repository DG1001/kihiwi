"""Rechercheaufträge: langlaufende Fragen an den Hermes-Agenten.

**Asynchron, weil eine Sprachschnittstelle nicht warten kann.** Ein gemessener
Auftrag brauchte 18,7 Sekunden, ein aufwendiger dauert Minuten. Der Assistent
nimmt den Auftrag an, sagt Bescheid und arbeitet im Hintergrund weiter; das
Ergebnis kommt, wenn es fertig ist.

**Höchstens einer gleichzeitig.** Hermes und der Sprachpfad teilen sich ein
Modell auf einer GPU; zwei parallele Aufträge würden die Sprachantworten
unbrauchbar träge machen. Der Assistent sagt stattdessen, dass er beschäftigt
ist.

Was zurückkommt, ist **abgeleitet** und wird als solches behandelt: mit
Zeitstempel und Quellenpflicht gespeichert, nie als Tatsache ins Protokoll.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sprachdienst import konfig

log = logging.getLogger("kihiwi.recherche")

HERMES = Path.home() / ".local" / "bin" / "hermes"
ORDNER = konfig.WURZEL / "recherchen"
# Eigenes Arbeitsverzeichnis fuer den Agenten. Ohne --in erbt Hermes das
# Verzeichnis des Sprachdienstes -- also das Repo -- und legt seine
# Zwischenergebnisse dort ab; ein Auftrag hinterliess eine 20-KB-HTML-Seite
# neben der Quelle. --no-restore-cwd hilft dagegen nicht, das betrifft nur
# fortgesetzte Sitzungen. Unter zustand/, weil das ohnehin nicht ins Repo
# gehoert und man trotzdem nachsehen kann, was der Agent gebaut hat.
ARBEIT = konfig.WURZEL / "zustand" / "hermes"
MAX_S = 420          # danach gilt der Auftrag als gescheitert
# Die eingelesenen Unterlagen. Hermes bekommt den Pfad mit, damit er bei
# breiten Auftraegen selbst weiterlesen kann -- acht Auszuege reichen fuer
# eine Einzelfrage, nicht fuer eine Projektzusammenfassung.
UNTERLAGEN = konfig.WURZEL / "wissen" / "repos"

# Werkzeuge des Rechercheagenten. `-t` ist eine POSITIVLISTE, also stehen hier
# alle ausser `computer_use`.
#
# **Warum computer_use raus muss.** Browser-Automation verlangt eine
# Genehmigung, und im nicht-interaktiven Modus (-Q) kommt nie eine: der Agent
# lief in einen Timeout ("Approval: computer_use: cua_browser_click -> timed
# out"), war danach verwirrt und fragte zurueck, ob GitHub Issues oder
# StackExchange gemeint seien -- obwohl acht passende Auszuege aus den eigenen
# Unterlagen im Auftrag standen. Websuche und Dateizugriff bleiben, nur das
# Klicken auf Webseiten faellt weg.
#
# Die Liste steht bewusst fest im Code und wird nicht aus ~/.hermes/config.yaml
# gelesen: eine Konfiguration ausserhalb des Repos, die still den Umfang
# aendert, ist genau die Fehlerklasse, die hier schon zweimal Zeit gekostet hat
# (der Modellname bei Hermes, der Modellname beim Stapellauf). Kommt ein neues
# Toolset dazu, das die Recherche braucht, gehoert es hierher.
WERKZEUGE = ("browser,clarify,code_execution,cronjob,file,memory,"
             "session_search,skills,terminal,todo,tts,vision,web")

AUFTRAG_ZUSATZ = (
    " Antworte auf Deutsch, höchstens acht Sätze. Nenne zu jeder Zahl und jeder "
    "Sachaussage die Quelle. Was du nicht belegen kannst, lässt du weg oder "
    "kennzeichnest es ausdrücklich als unsicher."
)

# Wie viele Auszuege aus den eigenen Unterlagen dem Auftrag vorangestellt
# werden. Acht wie bei `dokumente_suchen`; bei ~600 Zeichen je Auszug sind das
# rund 5 kB -- neben dem Kontext des Agenten unerheblich.
VORLAGE_TREFFER = 8


# Laufmeldungen des Agenten -- Protokoll, keine Antwort. Sie standen im
# Ergebnis und wurden vorgelesen: "Timeout, denying command. Auto-repaired tool
# name computer-use. Approval computer_use cua_browser_click, timed out."
# Wer eine Recherche hoert, will das Ergebnis, nicht die Werkzeugbuchfuehrung.
_STATUSZEILE = re.compile(
    r"^\s*(?:[⏱🔧⚠✓✗ℹ️🔍📎🌐]|"
    r"(?:Auto-repaired|Approval|Timeout|Warning|Denying)\b).*$", re.M)


def denkaufwand(modell: str) -> str:
    """Wert fuer `hermes --reasoning`: Umgebung vor Tabelle vor Standard.

    Steht bewusst im Repo und nicht in ~/.hermes/config.yaml: ein Modellwechsel
    soll nicht an einer Datei ausserhalb des Repos scheitern (Qwen4 verwirft
    "medium" mit HTTP 400).
    """
    ueberstimmt = os.environ.get("KIHIWI_RECHERCHE_DENKEN", "").strip()
    if ueberstimmt:
        return ueberstimmt
    for anfang, wert in konfig.RECHERCHE_DENKEN_JE_MODELL.items():
        if modell.startswith(anfang):
            return wert
    return konfig.RECHERCHE_DENKEN_STANDARD


def _ohne_statuszeilen(text: str) -> str:
    text = _STATUSZEILE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_SITZUNG = re.compile(r"^\s*session_id:\s*(\S+)\s*$", re.M)


def _auswerten(aus: str, fehler: str, rc: int) -> tuple[str, str]:
    """Antwort und Sitzungskennung aus der Ausgabe von `hermes chat -Q`.

    Hermes schreibt im Modus -Q die Antwort auf stdout, die Kennung und
    Fehlermeldungen auf stderr. Aeltere Fassungen schrieben die Kennung auf
    stdout, daher wird in beiden gesucht. **Ohne Antwort ist der Auftrag
    gescheitert, auch bei Rueckgabewert 0:** ein abgelehnter Aufruf (etwa
    HTTP 400) endet so, die Meldung steht nur auf stderr. Bis zum 19.12.2026
    wurde daraus ein leeres Ergebnis, und Kiwi sagte "Das Ergebnis ist eine
    Aufstellung".
    """
    treffer = _SITZUNG.search(fehler) or _SITZUNG.search(aus)
    sitzung = treffer.group(1) if treffer else ""
    text = _ohne_statuszeilen(_SITZUNG.sub("", aus))
    if text:
        return text, sitzung
    meldung = _SITZUNG.sub("", fehler).strip()
    fehlerzeilen = [z for z in meldung.splitlines() if z.lstrip().startswith("Error")]
    if fehlerzeilen:
        raise RuntimeError("\n".join(fehlerzeilen)[:300])
    if meldung:
        raise RuntimeError(f"Hermes endete mit {rc}: {meldung[-300:]}")
    raise RuntimeError(f"Hermes lieferte keine Antwort (Rueckgabewert {rc})")


def _unterlagen(frage: str) -> str:
    """Auszuege aus dem eigenen Index, die dem Auftrag vorangestellt werden.

    **Hermes kennt die Unterlagen sonst nicht.** Er laeuft in einem eigenen
    Arbeitsverzeichnis (damit er nicht ins Repo schreibt) und sieht von dort
    aus `wissen/repos/` nicht. Auf "stelle die geometrischen Angaben fuer die
    Saeule zusammen" durchsuchte er daraufhin seine eigene Sitzungshistorie und
    meldete, er finde nichts -- waehrend das Material im Index lag.

    Lesen KOENNTE er (er hat Datei- und Terminalwerkzeuge), aber er weiss
    nicht wo, und selbst dann waere `grep` ueber 5.635 Abschnitte schlechter
    als die vorhandene Suche aus Volltext und Vektoren. Also sucht der Dienst
    und gibt das Ergebnis mit -- wo eine Handlung deterministisch ist,
    entscheidet der Dienst.
    """
    try:
        from . import index as _index
        treffer = _index.suchen(frage, VORLAGE_TREFFER)
    except Exception as e:                            # pragma: no cover
        log.warning("Unterlagen fuer den Auftrag nicht lesbar: %r", e)
        return ""
    hinweis = (f"Die vollstaendigen Unterlagen des Labors liegen unter {UNTERLAGEN} "
               "(nur lesen, dort nichts aendern). Reichen die Auszuege nicht, lies "
               "dort selbst weiter." if UNTERLAGEN.is_dir() else "")
    if not treffer:
        return (hinweis + "\n\n---\n\nDein Auftrag: ") if hinweis else ""
    teile = []
    for t in treffer:
        auszug = _index.auszug(t.text, _index.begriffe(_index.aufbrechen(frage)))
        teile.append(f"[{t.quelle} — {t.titel}, Abschnitt: {t.ueberschrift}]\n{auszug}")
    return ("Aus den Unterlagen des Labors (bereits durchsucht, du musst das "
            "nicht wiederholen):\n\n" + "\n\n".join(teile)
            + (f"\n\n{hinweis}" if hinweis else "")
            + "\n\n---\n\nDein Auftrag: ")


@dataclass
class Auftrag:
    frage: str
    gestellt: float = field(default_factory=time.time)
    fertig: float | None = None
    ergebnis: str = ""
    fehler: str = ""
    hermes_sitzung: str = ""

    @property
    def dauer(self) -> float:
        return (self.fertig or time.time()) - self.gestellt


class Recherche:
    def __init__(self):
        self.laufend: Auftrag | None = None
        self._task: asyncio.Task | None = None
        # Der Kindprozess, damit ein Abbruch ihn wirklich beendet. Ohne die
        # Referenz laeuft hermes weiter, auch wenn die Aufgabe abgebrochen ist:
        # asyncio raeumt keine Fremdprozesse auf.
        self._proz = None

    @property
    def beschaeftigt(self) -> bool:
        return self.laufend is not None

    async def starten(self, frage: str, wenn_fertig, roh: bool = False) -> Auftrag | None:
        """Nimmt einen Auftrag an. Gibt None zurueck, wenn schon einer laeuft."""
        if self.beschaeftigt:
            return None
        a = Auftrag(frage=frage)
        self.laufend = a
        self._task = asyncio.create_task(self._lauf(a, wenn_fertig, roh))
        return a

    async def abbrechen(self) -> str | None:
        """Bricht den laufenden Auftrag ab. Gibt dessen Frage zurueck, sonst None.

        Gebraucht, weil es keinen Weg gab: ein Auftrag mit leerem Thema lief
        drei Minuten, blockierte den naechsten -- und auf "kannst du die
        Recherche abbrechen?" antwortete das Modell aus der Vorstellung
        ("ich habe keine laufenden Prozesse"). Ohne Werkzeug erfindet es eines.
        """
        a = self.laufend
        if a is None:
            return None
        p = self._proz
        if p is not None and p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass
        if self._task is not None:
            self._task.cancel()
        return a.frage

    async def _lauf(self, a: Auftrag, wenn_fertig, roh: bool = False):
        try:
            # roh=True ("Hermesaufgabe") laesst die Anweisung unveraendert --
            # ohne den Zusatz "hoechstens acht Saetze, Quellen", weil ein
            # Auftrag an den Agenten etwas anderes sein kann als eine Frage.
            # Die Unterlagen bekommt er trotzdem: bis zum 18.10.2026 ging die
            # Hermesaufgabe ohne sie hinaus, und eine Projektzusammenfassung
            # kam aus Allgemeinwissen und dem eigenen Arbeitsordner zurueck
            # ("kein Treffer"), waehrend der Index acht passende Auszuege
            # hatte. Eine Anweisung ohne die eigenen Unterlagen will hier
            # praktisch niemand.
            vorlage = await asyncio.to_thread(_unterlagen, a.frage)
            auftrag = vorlage + a.frage + ("" if roh else AUFTRAG_ZUSATZ)
            a.ergebnis, a.hermes_sitzung = await self._hermes(auftrag)
        except asyncio.CancelledError:
            a.fehler = "abgebrochen"
        except asyncio.TimeoutError:
            a.fehler = f"Zeitüberschreitung nach {MAX_S} s"
        except Exception as e:                        # pragma: no cover
            a.fehler = repr(e)
        finally:
            a.fertig = time.time()
            self.laufend = None
            try:
                self._ablegen(a)
            except OSError:
                pass
            try:
                await wenn_fertig(a)
            except Exception:
                pass

    async def _hermes(self, frage: str) -> tuple[str, str]:
        # -m ausdruecklich: ohne den Schalter nimmt Hermes das Modell aus
        # ~/.hermes/config.yaml, und dort stand Ornith fest. Beim Umschalten
        # auf ein anderes Modell scheiterte die Recherche mit
        # "HTTP 404: The model ornith-1.5-35b-a3b does not exist", waehrend
        # der Sprachpfad einwandfrei lief -- eine Abhaengigkeit auf eine
        # Datei ausserhalb des Repos, die nichts sichtbar machte.
        ARBEIT.mkdir(parents=True, exist_ok=True)
        # cwd= UND --in: der Schalter allein reicht nicht. Hermes stellt ein
        # gemerktes Arbeitsverzeichnis wieder her ("Shell cwd was reset to
        # ..."), und ein Auftrag legte seine HTML-Seite trotz --in wieder im
        # Repo ab. Das cwd des Kindprozesses kann er nicht ueberschreiben.
        p = await asyncio.create_subprocess_exec(
            str(HERMES), "chat", "-Q", "--no-restore-cwd",
            "--in", str(ARBEIT),
            "-m", konfig.LLM_MODEL, "--reasoning", denkaufwand(konfig.LLM_MODEL),
            "-t", WERKZEUGE, "-q", frage,
            cwd=str(ARBEIT),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._proz = p
        try:
            aus, fehler = await asyncio.wait_for(p.communicate(), timeout=MAX_S)
        except asyncio.TimeoutError:
            p.kill()
            raise
        except asyncio.CancelledError:
            # Abbruch von aussen: der Kindprozess muss trotzdem sterben.
            p.kill()
            raise
        finally:
            self._proz = None
        return _auswerten(aus.decode(errors="replace"),
                          fehler.decode(errors="replace"), p.returncode)

    @staticmethod
    def _ablegen(a: Auftrag) -> Path:
        ORDNER.mkdir(parents=True, exist_ok=True)
        stempel = datetime.fromtimestamp(a.gestellt, timezone.utc)
        ziel = ORDNER / f"{stempel.strftime('%Y%m%dT%H%M%SZ')}.md"
        ziel.write_text("\n".join([
            f"# Recherche: {a.frage}", "",
            f"Beauftragt {stempel.astimezone().strftime('%d.%m.%Y %H:%M')}, "
            f"gedauert {a.dauer:.0f} s"
            + (f", Hermes-Sitzung `{a.hermes_sitzung}`" if a.hermes_sitzung else ""),
            "",
            "> **Abgeleitet, nicht geprüft.** Von einem Agenten aus Internet- und",
            "> Dokumentenquellen erstellt. Vor Verwendung im Protokoll gegen die",
            "> genannten Quellen prüfen.", "",
            a.ergebnis or f"**Gescheitert:** {a.fehler}", "",
        ]) + "\n", encoding="utf-8")
        return ziel


def offene_ergebnisse(seit: float = 0.0) -> list[Path]:
    """Abgelegte Rechercheergebnisse, neueste zuerst."""
    if not ORDNER.is_dir():
        return []
    return sorted(ORDNER.glob("*.md"), reverse=True)
