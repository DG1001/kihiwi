"""Prueft den Denkschalter je Modell.

    .venv/bin/python -m sprachdienst.llm_test

Braucht weder Modell noch Dienst: nur die Namensregeln in llm.py.
"""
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


if __name__ == "__main__":
    regeln()
    handvorgabe_hat_vorrang()
    print("Denkschalter ok")
