"""Prueft den Denkschalter und den Denkzuschlag je Modell.

    .venv/bin/python -m sprachdienst.llm_test

Braucht weder Modell noch Dienst: nur die Namensregeln in llm.py.
"""
import io, json, urllib.error, urllib.request

from . import konfig, llm


def schalter(modell: str):
    rumpf: dict = {}
    llm.denkschalter_fuer(rumpf, modell)
    return rumpf.get("chat_template_kwargs")


def regeln():
    alt = konfig.LLM_ZUSATZ
    konfig.LLM_ZUSATZ = {}
    try:
        assert schalter("qwen3.8-flash-next") == {"enable_thinking": False}
        assert schalter("glm-5.3-flash") == {"enable_thinking": False}
        assert schalter("kolibri-1") == {"enable_thinking": False}
        # Glimmer kennt keinen Ausschalter, nur Stufen, und ueberhoert
        # enable_thinking: ohne Stufe denkt es auf xhigh.
        assert schalter("muse-glimmer-1.5") == {"reasoning_effort": "low"}
        assert schalter("qwen4-35b-a3b") is None       # denkt ohne Angabe nicht
        assert schalter("") is None
    finally:
        konfig.LLM_ZUSATZ = alt


def handvorgabe_hat_vorrang():
    alt = konfig.LLM_ZUSATZ
    konfig.LLM_ZUSATZ = {"chat_template_kwargs": {"reasoning_effort": "medium"}}
    try:
        assert schalter("muse-glimmer-1.5") is None
        assert schalter("qwen3.8-flash-next") is None
    finally:
        konfig.LLM_ZUSATZ = alt


def budget(modell: str, **rumpf):
    llm.denkschalter_fuer(rumpf, modell)
    return rumpf.get("max_tokens")


def denkzuschlag():
    """Ein denkendes Modell schreibt sein Nachdenken in `max_tokens`.

    Muse Glimmer 1.5 brauchte am 27.12.2026 auf `low` die ganzen 200 Token
    einer Schlussantwort nur fuers Denken (zwei von drei Laeufen leer). Es
    braucht also mindestens 200 Token Denken zusaetzlich zur Antwort.
    """
    alt = konfig.LLM_ZUSATZ
    konfig.LLM_ZUSATZ = {}
    try:
        assert budget("muse-glimmer-1.5", max_tokens=200) >= 400
        assert budget("qwen4-35b-a3b", max_tokens=200) == 200   # denkt nicht
        assert budget("muse-glimmer-1.5") is None   # kein Budget, keins erfinden
        # Die Endpunkt-Probe (p_fertig) liest nur die Wahrscheinlichkeiten des
        # ersten Tokens. Mit Zuschlag erzeugte Glimmer dort 92 Token statt
        # einem, rund 2 s vor jeder Antwort.
        assert budget("muse-glimmer-1.5", max_tokens=1, logprobs=True) == 1
        # Von Hand vorgegebener Schalter: das Modell denkt trotzdem.
        konfig.LLM_ZUSATZ = {"chat_template_kwargs": {"reasoning_effort": "medium"}}
        assert budget("muse-glimmer-1.5", max_tokens=200) >= 400
    finally:
        konfig.LLM_ZUSATZ = alt


def zuschlag_nur_einmal():
    """`_anfragen` wiederholt nach einem 404 mit frischem Modellnamen und
    wendet den Denkschalter dabei ein zweites Mal an. Der Zuschlag darf sich
    nicht stapeln."""
    gesendet = []

    def urlopen(req, timeout):
        gesendet.append(json.loads(req.data))
        if len(gesendet) == 1:
            raise urllib.error.HTTPError(req.full_url, 404, "weg", {}, None)
        return io.BytesIO(b"{}")

    alt = (urllib.request.urlopen, llm._modellname, llm._modell_nachschlagen,
           konfig.LLM_ZUSATZ)
    urllib.request.urlopen = urlopen
    llm._modellname = lambda: "muse-glimmer-1.5"
    llm._modell_nachschlagen = lambda: "muse-glimmer-1.5"
    konfig.LLM_ZUSATZ = {}
    try:
        llm._anfragen({"max_tokens": 200, "messages": []}, timeout=1)
    finally:
        (urllib.request.urlopen, llm._modellname, llm._modell_nachschlagen,
         konfig.LLM_ZUSATZ) = alt
    assert len(gesendet) == 2
    assert gesendet[0]["max_tokens"] >= 400
    assert gesendet[1]["max_tokens"] == gesendet[0]["max_tokens"]


if __name__ == "__main__":
    regeln()
    handvorgabe_hat_vorrang()
    denkzuschlag()
    zuschlag_nur_einmal()
    print("Denkschalter und Denkzuschlag ok")
