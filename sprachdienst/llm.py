"""Anbindung an Ornith (vLLM).

Das Modell gilt als MOEGLICHERWEISE ABWESEND. Diese Maschine ist auch ein
Modell-Pruefstand; jedes `model-switch` nimmt dem Assistenten fuer ein bis zwei
Minuten das Gehirn. Der Dienst muss das aushalten, ohne stumm zu werden --
Aufzeichnung und Transkription laufen weiter, der Monitor zeigt es an.
"""
import asyncio, json, logging, re, threading, urllib.error, urllib.request
from . import konfig

log = logging.getLogger("kihiwi.llm")

# Der Name, unter dem der Server das Modell gerade anbietet. Wird bei einem
# 404 einmal nachgeschlagen.
#
# **Warum das noetig ist.** Auf dieser Maschine teilen sich mehrere
# Anwendungen ein Modell, und wer umschaltet, aendert damit den
# `served-model-name`. Der Sprachdienst laeuft dabei durch -- er merkte den
# Wechsel bisher NICHT und lief in einen 404 auf jede Anfrage, bis jemand ihn
# neu startete. Am 14.09.2026 stand er so sechs Tage lang, ohne dass es
# auffiel; gemeldet wurde es erst, als jemand mit ihm sprach.
#
# Die Pruefung beim Start (dienste.sh) reicht nicht: der Wechsel passiert
# waehrend des Betriebs.
_MODELL_JETZT: str | None = None


def _modellname() -> str:
    return _MODELL_JETZT or konfig.LLM_MODEL


def _modell_nachschlagen() -> str | None:
    """Den angebotenen Namen holen. None, wenn nichts zu holen ist."""
    global _MODELL_JETZT
    try:
        with urllib.request.urlopen(f"{konfig.LLM_URL}/models", timeout=5) as a:
            neu = json.load(a)["data"][0]["id"]
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as e:
        log.warning("Modellname nicht abrufbar: %r", e)
        return None
    if neu != _modellname():
        log.warning("Modell hat gewechselt: %r -> %r", _modellname(), neu)
        _MODELL_JETZT = neu
        return neu
    return None


# Modelle, die ihr Denken nach `reasoning_content` schreiben, statt gleich zu
# antworten. Sie brauchen den Denkschalter, sonst verbrauchen sie `max_tokens`
# im Nachdenken und liefern HTTP 200 mit LEEREM `content` -- kein Fehler, nur
# nichts. Gemessen am 14.09.2026:
#
#   Qwen3.8-Flash-Next  ohne Schalter: keine Antwort auf Wissensfragen
#                       mit  Schalter: 5,2 s bis zum ersten Satz
#   GLM-5.3-Flash       ohne Schalter: 15,1 s, Antwort abgeschnitten
#                       mit  Schalter: 5,7 s
#   Kolibri-1           ohne Schalter: keine Antwort auf vier von vier
#                       mit  Schalter: 1,4-3,3 s (06.10.2026) -- die
#                       Vorlage denkt ungefragt auf Stufe "high"
#   Muse Glimmer 1.5    ohne Schalter: 24 s, 600 Token nur Denken, keine Antwort
#                       enable_thinking: 18,6 s -- wird ueberhoert
#                       reasoning_effort low: 4,3 s, 98 Token (19.12.2026)
#                       Es kennt nur Stufen (low bis xhigh, Vorgabe xhigh),
#                       keinen Ausschalter; low ist die niedrigste.
#
# Nach dem Namen und nicht nach einer Probe: eine Probe kostet einen Aufruf
# bei jedem Start, und der Name steht ohnehin fest. Wer ein Modell findet,
# das hier fehlt, traegt es ein -- oder setzt KIHIWI_LLM_ZUSATZ von Hand,
# das hat Vorrang. Der Schluessel ist ein Teil des Modellnamens, der Wert
# das, was als chat_template_kwargs mitgeht.
_AUS = {"enable_thinking": False}
_DENKSCHALTER = (("glm-", _AUS), ("qwen3.8-flash", _AUS), ("kolibri", _AUS),
                 ("muse-glimmer", {"reasoning_effort": "low"}))

# Token, die ein Modell trotz Denkschalter noch fuers Nachdenken braucht. Sie
# kommen auf jedes `max_tokens` obendrauf, weil das Denken gegen dieses Budget
# zaehlt. Glimmer kennt keinen Ausschalter; auf `low` verbrauchte es am
# 27.12.2026 bei einer Wissensfrage mit langen Fundstellen (rund 3.700 Token
# Prompt) die ganzen 200 Token der Schlussantwort fuers Denken: zwei von drei
# Antworten leer, die dritte nach dem ersten Satz abgeschnitten. Der erste Ton
# kommt dadurch nicht frueher -- erst wenn das Denken vorbei ist --, aber er
# kommt.
_DENKZUSCHLAG = (("muse-glimmer", 400),)


def denkschalter_fuer(rumpf: dict, modell: str) -> None:
    """Bei einem Reasoning-Modell das Nachdenken abschalten oder, wo das
    nicht geht, ihm Platz im Budget lassen.

    Oeffentlich, weil die Stapelwerkzeuge ihre Anfragen selbst bauen und
    diesen Weg nicht gehen. Am 16.09.2026 lief die Erschliessung ohne den
    Schalter gegen Qwen3.8-Flash-Next: 56 Abschnitte "ohne Ertrag", weil das
    Nachdenken die 120 Token verbrauchte und nichts uebrig blieb. Der Schalter
    gehoert an jede Anfrage, nicht nur an die des Sprachdienstes.

    Der Zuschlag gilt auch bei einer Vorgabe von Hand: die aendert, wie das
    Modell denkt, nicht dass es denkt. Er gilt nicht fuer Proben, die nur
    die Wahrscheinlichkeiten der ersten Token lesen (`logprobs`, etwa die
    Endpunkt-Probe `p_fertig`): dort waere er nur Wartezeit.
    """
    name = (modell or "").lower()
    if "max_tokens" in rumpf and not rumpf.get("logprobs"):
        for teil, zuschlag in _DENKZUSCHLAG:
            if teil in name:
                rumpf["max_tokens"] += zuschlag
                break
    if konfig.LLM_ZUSATZ:          # Vorgabe von Hand schlaegt die Automatik
        return
    for teil, schalter in _DENKSCHALTER:
        if teil in name:
            rumpf["chat_template_kwargs"] = dict(schalter)
            return


def _denkschalter(rumpf: dict) -> None:
    denkschalter_fuer(rumpf, _modellname())


def _anfragen(rumpf: dict, timeout: int):
    """Eine Anfrage an den Motor. Bei 404 einmal mit frisch geholtem Namen.

    Der Modellwechsel ist der einzige Fehler, der sich von hier aus heilen
    laesst -- und der einzige, der sonst tagelang unbemerkt bleibt. Alle
    Anfragen laufen durch diese Stelle, damit es nur eine gibt, die heilt.
    """
    basis = rumpf.get("max_tokens")
    for letzter in (False, True):
        rumpf["model"] = _modellname()
        if basis is not None:      # sonst stapelt sich der Denkzuschlag
            rumpf["max_tokens"] = basis
        _denkschalter(rumpf)
        req = urllib.request.Request(
            f"{konfig.LLM_URL}/chat/completions",
            data=json.dumps(rumpf).encode(),
            headers={"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if letzter or e.code != 404 or not _modell_nachschlagen():
                raise
            log.info("Modellname aktualisiert, wiederhole die Anfrage")


# Satzende: Punkt/Frage/Ausruf gefolgt von Leerraum oder Textende. Die
# Abkuerzungen davor abzufangen lohnt nicht -- ein zu frueh geschnittener Satz
# klingt in der Sprachausgabe nur nach einer Atempause.
# Nicht nach einer Ziffer trennen: "der 28. August" und "die 3. Messung" sind
# Ordnungszahlen, keine Satzenden. Ungetrennt klingt hoechstens ein Satz zu
# lang; falsch getrennt hoert man die Luecke mitten im Datum.
_SATZENDE = re.compile(r'(?<![0-9]\.)(?<=[.!?])\s+')
# Nur fuer den ERSTEN Brocken: auch an Komma, Semikolon oder Gedankenstrich
# trennen. Der erste Brocken bestimmt die gefuehlte Latenz -- er soll kurz
# sein, die folgenden duerfen ganze Saetze bleiben. Gemessen kostete ein
# 96-Zeichen-Satz 346 ms im LLM plus 268 ms im TTS, bevor der erste Ton kam.
_TEILSATZ = re.compile(r'(?<=[,;:—–])\s+')
_WERKZEUG_ROH = re.compile(r'<tool_call>\s*(.*?)\s*</tool_call>', re.S)
# Token fuer die Werkzeugrunde. Sie entscheidet nur, OB ein Werkzeug laeuft
# und mit welchen Argumenten -- ihr Text wird in jedem Fall verworfen: bei
# einem Aufruf ohnehin, und ohne Aufruf wird die Antwort neu gestreamt, weil
# der Werkzeug-Prompt keinen Sprechstil traegt.
#
# Sie lief frueher mit denselben 200 Token wie eine echte Antwort. Das kostete
# nichts, solange ein Werkzeug gerufen wurde (der Lauf endet dann bei
# `tool_calls`, rund 1 s) -- aber 5,3 s, wenn das Modell stattdessen Prosa
# schrieb, die gleich darauf im Papierkorb landete.
#
# 80 und nicht weniger: bei 40 Token brach ein Rechercheauftrag mitten im
# Argument ab (`finish_reason: length`, unvollstaendiges JSON), und aus einem
# abgeschnittenen Aufruf wird ein Werkzeug mit leeren Argumenten. Kuerzer
# gemessen bringt ohnehin nichts -- ein echter Aufruf dauert bei 40 wie bei
# 200 Token rund eine Sekunde.
#
# TEST 06.12.2026 (Qwen4-35B-A3B): 400 statt 80. Qwen4 schreibt Rechercheauftraege
# mit bis zu 283 Token Argument; bei 80 brach jeder ab (0 von 9), bei 160 gelang
# die Haelfte (4 von 9), bei 400 alle (9 von 9). Zurueck auf 80, wenn ein anderes
# Modell der Vorgabe wird und die Prosa-Absage in der Werkzeugrunde wieder teuer ist.
WERKZEUG_TOKEN = 400

ERSTER_MIN = 25          # kuerzer klingt abgehackt
ERSTER_MAX = 60          # laenger kostet unnoetig Zeit


def _strom(nachrichten, max_tokens, temperatur, schieb, werkzeuge=None, timeout=60):
    """schieb(x) legt x threadsicher in die asyncio.Queue des Aufrufers.

    Geschoben wird ("text", stueck) oder ("werkzeug", teilstueck). Werkzeug-
    aufrufe kommen bei vLLM stueckweise: erst Name und Kennung, dann die
    Argumente als JSON-Fragmente ueber mehrere Deltas.
    """
    try:
        rumpf = {**konfig.LLM_ZUSATZ, "stream": True,
                 "max_tokens": max_tokens, "temperature": temperatur,
                 "messages": nachrichten}
        if werkzeuge:
            rumpf["tools"] = werkzeuge
            rumpf["tool_choice"] = "auto"
        for roh in _anfragen(rumpf, timeout):
            zeile = roh.decode().strip()
            if not zeile.startswith("data: ") or zeile.endswith("[DONE]"):
                continue
            delta = json.loads(zeile[6:])["choices"][0]["delta"]
            for w in (delta.get("tool_calls") or []):
                schieb(("werkzeug", w))
            d = delta.get("content")
            if d:
                schieb(("text", d))
    except urllib.error.HTTPError as e:
        # Stillschweigend zu scheitern hat schon einmal eine halbe Stunde
        # gekostet: der Dienst antwortete einfach nicht mehr.
        try:
            log.error("vLLM %s: %s", e.code, e.read().decode()[:400])
        except Exception:
            log.error("vLLM %s", e.code)
    except (urllib.error.URLError, OSError, TimeoutError, KeyError,
            json.JSONDecodeError) as e:
        log.error("LLM-Strom abgebrochen: %r", e)
    except BaseException as e:
        log.exception("LLM-Strom unerwartet: %r", e)
    finally:
        schieb(None)


async def antwort_text(system: str, frage: str, max_tokens: int = 400,
                        temperatur: float = 0.2, timeout: int = 60) -> str:
    """Gibt die vollstaendige Antwort UNVERAENDERT zurueck.

    Fuer erzeugte Dokumente. antwort_saetze* zerlegt in Saetze -- das ist im
    Sprachpfad genau richtig und in Markdown falsch: beim Wiederzusammensetzen
    gehen Zeilenumbrueche verloren und Aufzaehlungen laufen auf eine Zeile.

    timeout gilt je Lesevorgang. Bei langen Eingaben kommt das erste Byte erst,
    wenn der Motor alles eingelesen hat -- beim Lagebild mit Qwen3.8-Flash
    (rund 500 Token/s) dauert das Minuten.
    """
    teile = []
    async for stueck in _roh([{"role": "system", "content": system},
                              {"role": "user", "content": frage}],
                             max_tokens, temperatur, timeout):
        teile.append(stueck)
    return "".join(teile).strip()


async def _roh(nachrichten, max_tokens, temperatur, timeout=60):
    """Liefert die Token-Stuecke, wie sie kommen."""
    schleife = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    schieb = lambda x: schleife.call_soon_threadsafe(q.put_nowait, x)
    threading.Thread(target=_strom, args=(nachrichten, max_tokens, temperatur, schieb,
                                          None, timeout),
                     daemon=True).start()
    while True:
        stueck = await q.get()
        if stueck is None:
            return
        if stueck[0] == "text":
            yield stueck[1]


async def antwort_saetze_roh(system: str, frage: str, max_tokens: int = 400,
                             temperatur: float = 0.2):
    """Wie antwort_saetze, aber mit eigenem System-Prompt und ohne Verlauf.

    Gebraucht vom Dokumentationspfad: dessen Aufgaben (Korrektur,
    Zusammenfassung) haben nichts mit dem Sprachassistenten zu tun, und
    konfig.SYSTEM_PROMPT ist auf gesprochene Kurzantworten getrimmt --
    "hoechstens zwei Saetze" waere fuer ein Protokoll fatal.
    """
    async for satz in _saetze([{"role": "system", "content": system},
                               {"role": "user", "content": frage}],
                              max_tokens, temperatur):
        yield satz


async def antwort_saetze(frage: str, verlauf=None, max_tokens: int = 160):
    """Liefert die Antwort SATZWEISE, sobald ein Satz vollstaendig ist.

    Das ist der Grund, warum die gefuehlte Latenz nur bis zum ERSTEN Satz
    zaehlt: waehrend das Modell weiterschreibt, spricht Piper schon.
    """
    nachrichten = [{"role": "system", "content": konfig.SYSTEM_PROMPT}]
    nachrichten += list(verlauf or [])
    nachrichten.append({"role": "user", "content": frage})
    async for satz in _saetze(nachrichten, max_tokens, 0.3):
        yield satz


async def _saetze(nachrichten, max_tokens, temperatur):
    # Der Thread SCHIEBT, die Schleife fragt nicht ab -- sonst haengt er auf
    # einer leeren Queue, wenn die Antwort abgebrochen wird, und blockiert das
    # Beenden des Dienstes um 120 Sekunden.
    schleife = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    schieb = lambda x: schleife.call_soon_threadsafe(q.put_nowait, x)
    threading.Thread(target=_strom, args=(nachrichten, max_tokens, temperatur, schieb),
                     daemon=True).start()

    puffer = ""
    erster = True
    while True:
        posten = await q.get()
        if posten is None:
            break
        if posten[0] != "text":
            continue
        stueck = posten[1]
        puffer += stueck

        if erster and len(puffer) >= ERSTER_MIN:
            teile = _TEILSATZ.split(puffer, maxsplit=1)
            if len(teile) == 2 and ERSTER_MIN <= len(teile[0]) <= ERSTER_MAX:
                kopf, puffer = teile[0].strip(), teile[1]
                erster = False
                if kopf:
                    yield kopf
                    continue

        while True:
            teile = _SATZENDE.split(puffer, maxsplit=1)
            if len(teile) < 2:
                break
            satz, puffer = teile[0].strip(), teile[1]
            if satz:
                erster = False
                yield satz
    if puffer.strip():
        yield puffer.strip()


# Absagen des Modells. Stehen sie im Verlauf, wiederholt es sie -- eine
# einzelne falsche Antwort wird zur Vorlage fuer alle folgenden. Fuer die
# Werkzeugrunde werden sie deshalb ausgeblendet; in der Schlussantwort duerfen
# sie bleiben, dort richten sie keinen Schaden an.
_ABSAGE = re.compile(
    r"kann (ich|das)?\s*(leider\s*)?nicht|kann keine|nicht möglich|"
    r"ausserhalb meiner|außerhalb meiner|habe keinen zugriff|"
    r"bin (nur|lediglich) ein", re.I)


def ist_absage(text: str) -> bool:
    """Weist die Antwort eine Faehigkeit zurueck, die der Assistent hat?"""
    return bool(_ABSAGE.search(text or ""))


def ohne_absagen(verlauf):
    """Verlauf ohne die Absagen des Modells (und die Fragen davor)."""
    aus = []
    for n in (verlauf or []):
        if n.get("role") == "assistant" and _ABSAGE.search(n.get("content") or ""):
            if aus and aus[-1].get("role") == "user":
                aus.pop()          # die Frage dazu ebenfalls, sonst wirkt sie unbeantwortet
            continue
        aus.append(n)
    return aus


class _Teiler:
    """Zerlegt einen Token-Strom satzweise, ersten Brocken frueher.

    Ausgelagert, weil Dialog und Werkzeugschleife dieselbe Logik brauchen:
    der erste Brocken bestimmt die gefuehlte Latenz und wird schon am Komma
    getrennt, die folgenden erst am Satzende.
    """

    def __init__(self):
        self.puffer = ""
        self.erster = True

    def dazu(self, stueck: str):
        self.puffer += stueck
        if self.erster and len(self.puffer) >= ERSTER_MIN:
            teile = _TEILSATZ.split(self.puffer, maxsplit=1)
            if len(teile) == 2 and ERSTER_MIN <= len(teile[0]) <= ERSTER_MAX:
                kopf, self.puffer = teile[0].strip(), teile[1]
                self.erster = False
                if kopf:
                    yield kopf
                    return
        while True:
            teile = _SATZENDE.split(self.puffer, maxsplit=1)
            if len(teile) < 2:
                break
            satz, self.puffer = teile[0].strip(), teile[1]
            if satz:
                self.erster = False
                yield satz

    def rest(self):
        r, self.puffer = self.puffer.strip(), ""
        return r


def _einmal(nachrichten, max_tokens, temperatur, werkzeuge, timeout=60):
    """Eine Runde OHNE Streaming. Gibt (text, rufe) zurueck.

    Der Streaming-Pfad von vLLM stellt sich mit mehreren Werkzeugen tot: mit
    einem Werkzeug lief er, mit dreien blieb die Antwort komplett aus, ohne
    Fehler und ohne dass die Anfrage im vLLM-Protokoll auftauchte. Halbierung
    am 27.08.2026 belegt. Der ungestreamte Pfad ist davon nicht betroffen.
    """
    rumpf = {**konfig.LLM_ZUSATZ, "max_tokens": max_tokens,
             "temperature": temperatur, "messages": nachrichten}
    if werkzeuge:
        rumpf["tools"] = werkzeuge
        rumpf["tool_choice"] = "auto"
    a = json.load(_anfragen(rumpf, timeout))
    m = a["choices"][0]["message"]
    text = m.get("content") or ""
    rufe = m.get("tool_calls") or []
    # Der Parser laesst gelegentlich seine Rohmarkierung im Text stehen. Ohne
    # das Herausschneiden spricht der Assistent woertlich "tool call" aus.
    # Der Parser laesst seine Rohmarkierung gelegentlich im Text stehen; ohne
    # Herausschneiden spricht der Assistent woertlich "tool call" aus. Nur
    # entfernen, nicht daraus Aufrufe rekonstruieren -- ein Versuch, das zu
    # bergen, hat die Werkzeugschleife zum Haengen gebracht.
    text = _WERKZEUG_ROH.sub("", text).strip()
    return text, rufe


async def antwort_mit_werkzeugen(frage: str, verlauf, werkzeuge, ausfuehren,
                                 system: str | None = None,
                                 system_antwort: str | None = None,
                                 max_tokens: int = 200, runden: int = 3):
    """Wie antwort_saetze, aber das Modell darf Werkzeuge aufrufen.

    Liefert ("satz", text) fuer Sprachausgabe und ("werkzeug", name, args,
    ergebnis) nach jeder Ausfuehrung. `ausfuehren(name, args)` ist eine
    Korutine des Aufrufers -- der Sprachdienst weiss, wie man aufzeichnet,
    dieses Modul nicht.

    `runden` bremst die Schleife: ohne Deckel koennte das Modell endlos
    Werkzeuge aufrufen.

    **Zwei Prompts, nicht einer.** `system` gilt fuer die Werkzeugrunden,
    `system_antwort` fuer die Schlussantwort. Gemessen am 27.08.2026: mit dem
    Sprechstil-Prompt ("hoechstens zwei Saetze") im Werkzeugaufruf rief das
    Modell in 0 von 3 Faellen ein Werkzeug, ohne ihn in 3 von 3. Es folgt der
    Anweisung, kurz zu ANTWORTEN -- und antwortet eben, statt zu handeln. Der
    Sprechstil gehoert deshalb nur an die Antwort.
    """
    # Fuer die Werkzeugentscheidung ohne Absagen: sie sind der haeufigste Grund,
    # warum das Modell ein vorhandenes Werkzeug nicht mehr benutzt.
    nachrichten = [{"role": "system", "content": system or konfig.SYSTEM_PROMPT}]
    nachrichten += ohne_absagen(verlauf)
    nachrichten.append({"role": "user", "content": frage})

    # Ergebnisse der Werkzeuge, als reiner Text gesammelt.
    befunde: list[str] = []

    def _antwortlauf():
        """Saubere Nachrichtenfolge fuer die Schlussantwort.

        Die Werkzeug-Strukturen (tool_calls, role=tool) werden NICHT
        mitgeschleppt: ein Aufruf ohne `tools`, aber mit solchen Eintraegen in
        der Vorgeschichte, lieferte eine leere Antwort -- ohne Fehler, ohne
        Protokollzeile. Stattdessen stehen die Befunde als Text in der Frage.
        """
        frage_mit_befunden = frage
        if befunde:
            frage_mit_befunden = (
                "Das haben deine Werkzeuge geliefert:\n\n"
                + "\n\n".join(befunde)
                + f"\n\nBeantworte damit: {frage}")
        return ([{"role": "system", "content": system_antwort or system
                  or konfig.SYSTEM_PROMPT}]
                + list(verlauf or [])
                + [{"role": "user", "content": frage_mit_befunden}])

    # Ohne Werkzeuge gibt es nichts zu entscheiden: direkt antworten. Der
    # Aufrufer nutzt das, wenn er die Unterlagen schon selbst durchsucht hat
    # -- dann ist die Runde reiner Aufwand. Gemessen am 16.09.2026 mit
    # Qwen3.8-Flash-Next: 5,3 s fuer eine Runde, die in zwoelf Laeufen kein
    # einziges Mal ein Werkzeug rief, weil die Fundstellen schon im Prompt
    # standen.
    if not werkzeuge:
        async for satz in _saetze(_antwortlauf(), max_tokens, 0.3):
            yield ("satz", satz)
        return

    for runde in range(runden):
        try:
            text, rufe = await asyncio.to_thread(
                _einmal, nachrichten, WERKZEUG_TOKEN, 0.3, werkzeuge)
        except urllib.error.HTTPError as e:
            # Den Text mitnehmen: "HTTP 500" allein sagt niemandem, was los
            # war, und der Dienst schwieg dazu bisher ganz.
            try:
                grund = e.read().decode()[:200]
            except Exception:
                grund = ""
            log.error("Werkzeugrunde gescheitert: HTTP %s %s", e.code, grund)
            yield ("fehler", f"Der Motor hat einen Fehler gemeldet ({e.code}).")
            return
        except Exception as e:
            log.error("Werkzeugrunde gescheitert: %r", e)
            yield ("fehler", "Ich konnte das Modell nicht erreichen.")
            return

        if not rufe:
            # Schlussantwort IMMER neu und gestreamt, mit dem Antwort-Prompt.
            # Den Text aus der Werkzeugrunde zu uebernehmen sparte zwar einen
            # Durchlauf, brachte aber Aufzaehlungen und Fettschrift in die
            # Sprachausgabe -- die Werkzeugrunde traegt bewusst keinen
            # Sprechstil, sonst ruft das Modell keine Werkzeuge auf.
            async for satz in _saetze(_antwortlauf(), max_tokens, 0.3):
                yield ("satz", satz)
            return

        nachrichten.append({"role": "assistant", "content": text or "",
                            "tool_calls": rufe})
        for i, r in enumerate(rufe):
            f = r.get("function") or {}
            try:
                args = json.loads(f.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            # Erst ankuendigen, dann ausfuehren: eine Dokumentensuche dauert
            # ueber eine Sekunde, ein Rechercheauftrag Minuten. Wer nicht weiss,
            # welchen Weg der Assistent nimmt, wartet ins Leere.
            yield ("werkzeug_beginnt", f.get("name", ""), args)
            ergebnis = await ausfuehren(f.get("name", ""), args)
            befunde.append(str(ergebnis))
            yield ("werkzeug", f.get("name", ""), args, ergebnis)
            nachrichten.append({"role": "tool",
                                "tool_call_id": r.get("id") or f"ruf{i}",
                                "content": str(ergebnis)})

    # Runden aufgebraucht, ohne dass eine Antwort kam: das Modell hat sich in
    # Suchen verrannt. Statt zu schweigen einmal ohne Werkzeuge antworten
    # lassen -- es hat inzwischen genug Material gesehen.
    try:
        async for satz in _saetze(_antwortlauf(), max_tokens, 0.3):
            yield ("satz", satz)
    except Exception as e:
        log.error("Schlussantwort gescheitert: %r", e)


async def erzwinge_werkzeug(frage: str, verlauf, werkzeuge, name: str,
                            system: str | None = None, timeout: float = 20.0):
    """Zwingt das Modell, genau dieses Werkzeug aufzurufen, und gibt die
    Argumente zurueck (oder None).

    Gebraucht als Nachfassen: das Modell behauptet gelegentlich eine Aenderung,
    ohne das Werkzeug aufgerufen zu haben. Statt nur zu widersprechen, wird der
    Aufruf hier nachgeholt -- der Nutzer bekommt, worum er gebeten hat.
    """
    nachrichten = [{"role": "system", "content": system or konfig.SYSTEM_PROMPT}]
    nachrichten += list(verlauf or [])
    nachrichten.append({"role": "user", "content": frage})

    def _p():
        a = json.load(_anfragen({
            **konfig.LLM_ZUSATZ, "max_tokens": 80, "temperature": 0,
            "messages": nachrichten, "tools": werkzeuge,
            "tool_choice": {"type": "function", "function": {"name": name}},
        }, timeout))
        rufe = a["choices"][0]["message"].get("tool_calls") or []
        for r in rufe:
            if r["function"]["name"] == name:
                return json.loads(r["function"]["arguments"] or "{}")
        return None

    try:
        return await asyncio.to_thread(_p)
    except Exception:
        return None


async def erreichbar(timeout: float = 2.0) -> bool:
    """Antwortet der Motor -- und bietet er das an, womit wir sprechen?

    Verglichen wird gegen _modellname(), NICHT gegen konfig.LLM_MODEL. Der
    Unterschied ist der zwischen "beim Start eingestellt" und "gerade in
    Benutzung": bei einem Modellwechsel zieht _modell_nachschlagen() den
    Namen nach, und die Anfragen laufen weiter. Diese Pruefung tat das bis
    zum 21.09.2026 nicht und verglich weiter gegen die Startkonfiguration.
    Ergebnis: Der Dienst ANTWORTETE einwandfrei und meldete dabei
    "Modell nicht erreichbar" -- der unangenehmste Fehlerzustand, weil die
    Anzeige luegt und alles andere stimmt.
    """
    # Nachziehen auch hier, nicht nur bei einem 404: der kommt erst mit der
    # ersten Anfrage. Nach einem Wechsel ohne Gespraech stand sonst wieder
    # "Modell nicht erreichbar" in der Anzeige (17.10.2026, nemo35super).
    def _p():
        with urllib.request.urlopen(f"{konfig.LLM_URL}/models", timeout=timeout) as r:
            if _modellname() in r.read().decode():
                return True
        return _modell_nachschlagen() is not None
    try:
        return await asyncio.to_thread(_p)
    except Exception:
        return False


async def p_fertig(text: str, timeout: float = 5.0) -> float:
    """P(Aeusserung abgeschlossen) fuer das lexikalische Endpointing.

    Punkt und Komma werden entfernt, das Fragezeichen NICHT: Whisper haengt
    immer ein Satzzeichen an, auch mitten im Satz (der erfundene Punkt hob
    "Schreib ins Protokoll" von P=0,010 auf 0,731), das Fragezeichen dagegen
    stammt aus der Intonation und traegt echtes Signal.
    """
    import math
    text = text.rstrip().rstrip(".,;:…").rstrip()
    if not text:
        return 0.0
    sys_p = ("Du bekommst ein laufendes Transkript eines Sprechers. Entscheide, ob "
             "er seinen Satz abgeschlossen hat oder ob er mitten im Satz Luft holt. "
             "Antworte ausschliesslich mit FERTIG oder WEITER.")

    def _p():
        a = json.load(_anfragen(
            {**konfig.LLM_ZUSATZ, "max_tokens": 1,
             "temperature": 0, "logprobs": True, "top_logprobs": 20,
             "messages": [{"role": "system", "content": sys_p},
                          {"role": "user", "content": text}]}, timeout))
        top = a["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
        pf = pw = 0.0
        for t in top:
            # Erstes Token ist "WE" bzw. "FER", nicht das ganze Wort.
            tok = t["token"].strip().upper(); p = math.exp(t["logprob"])
            if tok and "FERTIG".startswith(tok): pf += p
            elif tok and "WEITER".startswith(tok): pw += p
        return pf / (pf + pw) if (pf + pw) > 0 else 0.0

    try:
        return await asyncio.to_thread(_p)
    except Exception:
        # Kein LLM erreichbar -> keine Aussage. Der Aufrufer faellt auf die
        # Decke zurueck, statt vorschnell abzuschneiden.
        return 0.0
