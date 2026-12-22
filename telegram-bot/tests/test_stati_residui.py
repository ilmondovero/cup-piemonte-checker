"""Stati rimasti da una ricetta o da una scelta di prima: non devono riaccendere la conferma automatica ne' dare
esiti sbagliati. E dati validi che il bot rifiutava o accettava senza dirlo."""
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod  # noqa: E402
import cup_http as c  # noqa: E402
import ricetta_pdf  # noqa: E402
from test_bot import ATT, CF3, NRE3, NUOVA_TO, b, cq, inviati, msg, pratica, registra, scegli_sede  # noqa: E402,F401
from test_webapp import app, post  # noqa: E402,F401

INCERTA = {"quando": datetime(2027, 1, 1, 9, 0).isoformat(), "luogo": "OSPEDALE X"}
RESIDUI = {"incerta": INCERTA, "disdetta_incerta": INCERTA, "auto_sospesa": {"on": True}, "assenze": 2,
           "note": {"quando": ATT.quando.isoformat(), "righe": ["digiuno"]}}
CF_OMOCODICO = "RSSMRA80A01L21VH"  # RSSMRA80A01L219X con l'ultima cifra sostituita (9 -> V)


def con_residui(b, **altri):
    p = pratica(b)
    p.update({**RESIDUI, **altri})
    b.salva(p, *RESIDUI, *altri)
    return pratica(b)


def test_modifica_in_chat_non_porta_stati_della_ricetta_vecchia(b):
    registra(b)
    b.esegui("modifica", con_residui(b))
    assert [k for k in RESIDUI if k in pratica(b)] == []


def test_modifica_dall_app_non_porta_stati_della_ricetta_vecchia(app):
    b = app.bot
    p = con_residui(b)
    b.cerca_da_app(1, p["id"], "t" * 16, CF3, NRE3, "", "modifica", chiesta=1.0)
    assert pratica(b)["cf"] == CF3 and [k for k in RESIDUI if k in pratica(b)] == []


def test_disdetta_riuscita_spegne_davvero_l_automatica(b, monkeypatch):
    registra(b)
    con_residui(b, auto=None)
    p = pratica(b)
    p.pop("disdetta_incerta")
    b.salva(p, "disdetta_incerta")
    monkeypatch.setattr(c, "disdici", lambda *a, **k: "Prenotazione disdetta.")
    assert b.disdici(pratica(b), ATT.quando.isoformat(), ATT.luogo.key()) == "ok"
    b.chiudi_incerta(pratica(b), ATT)  # la conferma di prima risulta non fatta
    assert not pratica(b).get("auto")  # il messaggio della disdetta dice "la conferma automatica e' spenta"


def test_automatica_spenta_dall_utente_non_si_riaccende_in_chat(b):
    registra(b)
    p = con_residui(b, auto=None)
    b.on_callback(cq(1, f"auto:{p['id']}:{botmod.versione(p)}:0"))
    b.chiudi_incerta(pratica(b), ATT)
    assert not pratica(b).get("auto")


def test_automatica_spenta_dall_utente_non_si_riaccende_dall_app(app):
    p = con_residui(app.bot, auto=None)
    assert post(app, f"/ui/r/{p['id']}/auto", {"on": "0"})[0] == 200
    app.bot.chiudi_incerta(pratica(app.bot), ATT)
    assert not pratica(app.bot).get("auto")


def test_disdetta_non_riuscita_dice_che_l_automatica_resta_spenta(b):
    registra(b)
    p = pratica(b)
    p.update(auto=None, auto_sospesa={"on": True}, disdetta_incerta={"quando": ATT.quando.isoformat(),
                                                                       "luogo": ATT.luogo.key()})
    b.salva(p, "auto", "auto_sospesa", "disdetta_incerta")
    assert b.chiudi_disdetta_incerta(pratica(b), ATT)
    assert "automatica resta spenta" in inviati(b)[-1]
    assert not pratica(b).get("auto") and "auto_sospesa" not in pratica(b)


def test_sospensione_vecchia_non_vale_per_un_esito_incerto_nuovo(b):
    """Resta da un doppione non risolto; poi l'utente prenota a mano, con l'automatica spenta, e l'esito e' incerto."""
    registra(b)
    p = pratica(b)
    p.update(auto=None, auto_sospesa={"on": True})
    b.salva(p, "auto", "auto_sospesa")
    b.sospendi_auto(pratica(b))
    p = pratica(b)
    p["incerta"] = INCERTA
    b.salva(p, "incerta")
    b.chiudi_incerta(pratica(b), ATT)
    assert not pratica(b).get("auto")


def test_disdetta_solo_nel_luogo_mostrato(b, monkeypatch):
    registra(b)
    visti = []
    monkeypatch.setattr(c, "disdici", lambda *a, **k: visti.append(k.get("luogo")) or "Prenotazione disdetta.")
    b.disdici(pratica(b), ATT.quando.isoformat(), ATT.luogo.key())
    assert visti == [ATT.luogo]


def test_codice_fiscale_omocodico():
    assert c.CF_RE.match(CF_OMOCODICO) and ricetta_pdf.cf_valido(CF_OMOCODICO)
    assert not c.CF_RE.match("RSSMRA80A01L21AH")  # A non e' una lettera di omocodia
    assert c._id("x:" + CF_OMOCODICO) == "?"
    assert ricetta_pdf.analizza(f"*{CF_OMOCODICO}*\n")["cf"] == CF_OMOCODICO


def test_comune_sbagliato_in_chat_si_richiede(b):
    registra(b)
    prima = pratica(b)["zona"]
    p = pratica(b)
    b.esegui("sede", p)
    scegli_sede(b, 1, "altro")
    b.ultimo_msg.clear()
    b.on_message(msg(1, "Torin"))  # nessuna sede ci sarebbe mai: ricerca muta per sempre
    assert pratica(b)["zona"] == prima and "Torin" in inviati(b)[-1]
    b.ultimo_msg.clear()
    b.on_message(msg(1, "Mondovi"))
    assert pratica(b)["zona"] == {"tipo": "comune", "valore": "MONDOVI"}


def test_comune_sbagliato_dall_app(app):
    p = pratica(app.bot)
    stato, _, corpo = post(app, f"/ui/r/{p['id']}/dove", {"tipo": "altro", "comune": "Torin"})
    assert stato == 400 and "Torin" in corpo.decode() and pratica(app.bot)["zona"] == p["zona"]


def test_comune_mostrato_dal_portale_vale_anche_se_non_e_nell_elenco_istat(app):
    p = pratica(app.bot)
    p["luoghi"] = [{"sede": "OSPEDALE Q", "comune": "COMUNE FUSO", "prov": "BI"}]
    app.bot.salva(p, "luoghi")
    assert post(app, f"/ui/r/{p['id']}/dove", {"tipo": "altro", "comune": "Comune Fuso"})[0] == 200


def test_stessa_ricetta_reinserita_dall_app_tiene_l_esito_incerto(app):
    """Portale in ritardo dopo una Conferma: la ricetta reinserita risulta ancora da prenotare, ma non si riprenota."""
    b = app.bot
    p = pratica(b)
    b.cerca_da_app(1, p["id"], "t" * 16, CF3, NRE3, "", "modifica", chiesta=1.0)
    p = con_residui(b)
    assert p["da_prenotare"]
    b.cerca_da_app(1, p["id"], "u" * 16, CF3, NRE3, "", "modifica", chiesta=1.0)
    p = pratica(b)
    assert {k: p.get(k) for k in RESIDUI} == RESIDUI
    assert b.prenota(p, NUOVA_TO, None) == "fallita" and b.chiamate == []


def modifica_in_chat(b, *ricette):
    """/modifica e poi le ricette scritte una dopo l'altra: [(cf, nre)]."""
    b.esegui("modifica", con_residui(b))
    for cf, nre in ricette:
        b.on_message(msg(1, cf, mid=50))
        b.on_message(msg(1, nre, mid=51))
    return pratica(b)


def test_stessa_ricetta_reinserita_in_chat_tiene_l_esito_incerto(b):
    registra(b, cf=CF3, nre=NRE3, zona="tutte")
    p = modifica_in_chat(b, (CF3, NRE3))
    assert {k: p.get(k) for k in RESIDUI} == RESIDUI and "da_modifica" not in p
    assert b.prenota(p, NUOVA_TO, None) == "fallita" and b.chiamate == []


def test_stessa_ricetta_in_chat_dopo_un_numero_sbagliato_tiene_l_esito_incerto(b, monkeypatch):
    registra(b, cf=CF3, nre=NRE3, zona="tutte")
    vera = b.cerca_ricetta

    def cerca(cf, nre):
        if nre != NRE3:
            raise c.NonTrovata("Numero ricetta elettronica non valido")
        return vera(cf, nre)
    monkeypatch.setattr(b, "cerca_ricetta", cerca)
    p = modifica_in_chat(b, (CF3, "010A00000000777"), (CF3, NRE3))
    assert any("non accetta questa ricetta" in x for x in inviati(b))
    assert {k: p.get(k) for k in RESIDUI} == RESIDUI


def test_ricetta_diversa_in_chat_non_eredita_l_esito_incerto(b):
    registra(b)
    p = modifica_in_chat(b, (CF3, NRE3))
    assert p["nre"] == NRE3 and [k for k in (*RESIDUI, "da_modifica") if k in p] == []


@pytest.mark.parametrize("come", ["nuova dall'app", "cambio dall'app", "nuova in chat"])
def test_ricetta_lasciata_a_meta_di_modifica_e_aggiunta_altrove_tiene_l_esito_incerto(app, come):
    """/modifica in chat mette da parte l'esito incerto: aggiungere la stessa ricetta per un'altra via non lo aggira."""
    b = app.bot
    p = pratica(b)
    b.cerca_da_app(1, p["id"], "t" * 16, CF3, NRE3, "", "modifica", chiesta=1.0)
    b.esegui("modifica", con_residui(b))
    prima = {x["id"] for x in b.store.tutte()}
    if come == "nuova dall'app":
        b.cerca_da_app(1, None, "u" * 16, CF3, NRE3, "Zia", "nuova", chiesta=1.0)
    elif come == "cambio dall'app":
        altra = next(x for x in b.store.tutte() if x["id"] != p["id"] and x["stato"] in ("attivo", "pausa"))
        b.cerca_da_app(altra["chat_id"], altra["id"], "u" * 16, CF3, NRE3, "", "modifica", chiesta=1.0)
    else:
        n = b.store.new(1, stato="nre", cf=CF3)
        b.ricevi_nre(b.store.get(n["id"] if isinstance(n, dict) else n), NRE3)
    [q] = [x for x in b.store.tutte() if x.get("nre") == NRE3]
    assert q["id"] != p["id"] and (come == "cambio dall'app" or q["id"] not in prima)
    assert q["incerta"] == INCERTA and q["disdetta_incerta"] == INCERTA and not q.get("auto_sospesa")
    assert b.prenota(q, NUOVA_TO, None) == "fallita" and b.chiamate == []
