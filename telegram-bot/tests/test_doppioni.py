"""Ricetta prenotata piu' volte: il bot avvisa, elenca data e luogo e disdice solo l'appuntamento che l'utente sceglie
e conferma. Senza risposta non disdice mai nulla."""
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod  # noqa: E402
import cup_http as c  # noqa: E402
from test_bot import CF2, NRE2, b, cq, inviati, pratica, registra, tutti_pulsanti  # noqa: E402,F401
from test_webapp import app, get, post  # noqa: E402,F401

check_vero, disdici_vero = c.check, c.disdici


def seduta(settimane, sede="OSPEDALE A"):
    return c.Prenotazione(datetime(2030, 12, 2, 9, 0) + timedelta(weeks=settimane),
                          c.Luogo(sede, "AMB 1", "Via Roma, 1 - TORINO (TO)"), "SEDUTA - 93.11")


@pytest.fixture
def portale(b, monkeypatch):
    """L'elenco del portale (righe) e le disdette arrivate; il controllo e' quello vero."""
    registra(b)

    class P:
        righe, disdette = [seduta(i) for i in range(5)], []
    P.disdette = []

    class S:
        def __init__(self, cf, nre):
            self.prenotate, self.n_prenotate, self.note_attuale = list(P.righe), len(P.righe), []
            self.gia_fatte = set()

        def attuale(self):
            return self.prenotate[0]

        def alternative(self, estendi=0):
            return []

    def disdici(cf, nre, quando, dry_run=True, luogo=None, **k):
        P.disdette.append((quando, luogo))
        P.righe = [x for x in P.righe if (x.quando, x.luogo) != (quando, luogo)]
        return "Prenotazione disdetta."
    monkeypatch.setattr(c, "check", check_vero)
    monkeypatch.setattr(c, "CupSession", S)
    monkeypatch.setattr(c, "disdici", disdici)
    return P


def avvisi(b):
    return [x for x in inviati(b) if "Questa ricetta risulta prenotata" in x]


def tocca(b, inizio, chat=1):
    [dato] = [x for x in tutti_pulsanti(b) if x.startswith(inizio)] or [None]
    b.on_callback(cq(chat, dato))


def test_ciclo_di_sedute_senza_risposta_nessuna_disdetta_e_un_solo_avviso(b, portale):
    p = pratica(b)
    p["auto"] = {"on": True}
    b.salva(p, "auto")
    for _ in range(6):
        b.controlla(pratica(b))
    assert portale.disdette == [] and len(portale.righe) == 5 and b.chiamate == []
    [t] = avvisi(b)
    assert "5 volte" in t and "Se non rispondi non disdico nulla" in t
    for x in portale.righe:
        assert botmod.fmt(x.quando) in t and str(x.luogo) in t
    assert len([x for x in tutti_pulsanti(b) if x.startswith("dd:")]) == 5
    assert "prenotata 5 volte" in b.scheda(pratica(b))


def test_un_appuntamento_in_meno_non_riavvisa_uno_nuovo_si(b, portale):
    b.controlla(pratica(b))
    portale.righe = portale.righe[1:]  # la prima seduta e' stata fatta
    b.controlla(pratica(b))
    assert len(avvisi(b)) == 1
    portale.righe = portale.righe + [seduta(30)]
    b.controlla(pratica(b))
    assert len(avvisi(b)) == 2


def test_controlla_ora_rimanda_l_elenco(b, portale):
    b.controlla(pratica(b))
    b.controlla(pratica(b), manuale=True)
    assert len(avvisi(b)) == 2 and portale.disdette == []


def test_disdice_solo_quello_scelto_e_solo_dopo_la_conferma(b, portale):
    scelto = portale.righe[2]
    b.controlla(pratica(b))
    [dato] = [x for x in tutti_pulsanti(b) if x.startswith("dd:") and x.endswith(":2")]
    b.on_callback(cq(1, dato))
    assert portale.disdette == [] and botmod.fmt(scelto.quando) in inviati(b)[-1] and str(scelto.luogo) in inviati(b)[-1]
    [conferma] = [x for x in tutti_pulsanti(b) if x.startswith("ds:")]
    b.on_callback(cq(1, conferma))
    assert portale.disdette == [(scelto.quando, scelto.luogo)] and len(portale.righe) == 4
    assert "✅ Disdetta" in inviati(b)[-1]
    b.on_callback(cq(1, conferma))  # doppio tocco: l'elenco non vale piu'
    b.on_callback(cq(1, dato))
    assert len(portale.disdette) == 1 and "non è più valido" in inviati(b)[-1]
    b.controlla(pratica(b))  # ne restano quattro: un elenco aggiornato, una volta
    b.controlla(pratica(b))
    assert len(avvisi(b)) == 2 and "4 volte" in avvisi(b)[-1] and len(portale.disdette) == 1


def test_no_non_disdice_e_non_riavvisa(b, portale):
    b.controlla(pratica(b))
    tocca(b, "dn:")
    b.controlla(pratica(b))
    assert portale.disdette == [] and "non disdico nulla" in inviati(b)[-1] and len(avvisi(b)) == 1


def test_un_altra_chat_non_puo_disdire(b, portale):
    b.controlla(pratica(b))
    token = pratica(b)["doppioni"]["token"]
    registra(b, chat=2, cf=CF2, nre=NRE2)
    b.on_callback(cq(2, f"ds:{pratica(b)['id']}:{token}:0"))
    assert portale.disdette == []


def test_disdetta_la_prenotazione_attuale_segue_quella_che_resta(b, portale):
    portale.righe = [seduta(0), seduta(5)]
    b.controlla(pratica(b))
    token = pratica(b)["doppioni"]["token"]
    b.on_callback(cq(1, f"ds:{pratica(b)['id']}:{token}:0"))
    assert botmod.attuale_di(pratica(b)) == seduta(5) and pratica(b)["prossimo"] <= botmod.time.time()
    b.controlla(pratica(b))  # una sola: si torna a cercare
    assert len(avvisi(b)) == 1 and "doppioni" not in pratica(b)["riassunto"]


def test_prestazioni_diverse_prenotate_piu_volte_l_elenco_dice_quale(b, portale):
    altra = [c.Prenotazione(x.quando + timedelta(days=1), x.luogo, "ECO ADDOME - 88.76") for x in portale.righe[:2]]
    portale.righe = portale.righe[:2] + altra
    b.controlla(pratica(b))
    [t] = avvisi(b)
    assert t.count("🩺 ECO ADDOME") == 2 and t.count("    🩺 SEDUTA") == 2


def test_esito_incerto_non_ritenta_da_solo_e_rielenca(b, portale, monkeypatch):
    p = pratica(b)
    p["auto"] = {"on": True}
    b.salva(p, "auto")
    b.controlla(pratica(b))
    tentativi = []

    def incerta(*a, **k):
        tentativi.append(1)
        raise c.CupError("Disdetta inviata, esito incerto: la prenotazione risulta non verificabile.")
    monkeypatch.setattr(c, "disdici", incerta)
    p = pratica(b)
    b.on_callback(cq(1, f"ds:{p['id']}:{p['doppioni']['token']}:0"))
    assert any("🚨" in x and "esito incerto" in x for x in inviati(b))
    b.controlla(pratica(b))
    assert len(tentativi) == 1 and len(avvisi(b)) == 2 and not pratica(b).get("auto")


def test_avviso_non_arrivato_si_riprova(b, portale, monkeypatch):
    tg = b.tg
    monkeypatch.setattr(b, "tg", lambda metodo, **d: {} if metodo == "sendMessage" else tg(metodo, **d))
    b.controlla(pratica(b))
    monkeypatch.setattr(b, "tg", tg)
    b.controlla(pratica(b))
    assert len(avvisi(b)) == 1 and pratica(b)["doppioni"]


def test_conferma_incerta_che_ha_creato_il_doppione_risulta_fatta(b, portale):
    x = portale.righe[1]
    p = pratica(b)
    p["incerta"] = {"quando": x.quando.isoformat(), "luogo": x.luogo.key()}
    b.salva(p, "incerta")
    b.controlla(pratica(b))
    assert not pratica(b).get("incerta") and any("andata a buon fine" in t for t in inviati(b)) and len(avvisi(b)) == 1


def test_modalita_prova_non_disdice(b, portale, monkeypatch):
    b.prova = True
    visti = []
    monkeypatch.setattr(c, "disdici", lambda *a, **k: visti.append(k["dry_run"]) or "PROVA")
    b.controlla(pratica(b))
    p = pratica(b)
    b.on_callback(cq(1, f"ds:{p['id']}:{p['doppioni']['token']}:0"))
    assert visti == [True] and "🧪" in inviati(b)[-1]


def test_informativa_dice_che_disdice_solo_la_scelta():
    assert "se non rispondi non disdico nulla" in botmod.PRIVACY and len(botmod.PRIVACY) < 3900


# --- "Disdici questa prenotazione" della Mini App con piu' appuntamenti ---------------------------------
@pytest.fixture
def finto_cup(monkeypatch):
    """Portale finto sotto il vero cup_http.disdici: righe prenotate e disdette arrivate."""
    class P:
        righe, disdette = [], []
    P.disdette = []

    class S:
        def __init__(self, cf, nre):
            self.prenotate, self.n_prenotate, self.search, self.lista = list(P.righe), len(P.righe), {}, self
            self.gia_fatte = set()

        def attuale(self):
            return self.prenotate[0]

        def disdici_dialogo(self, quando, luogo=None):
            [self.x] = [x for x in self.prenotate if x.quando == quando and x.luogo.key() == luogo.key()]
            return "si"

        def post(self, dati):
            P.disdette.append(self.x)
            P.righe.remove(self.x)
            return "Appuntamento disdettato con successo"
    monkeypatch.setattr(c, "check", check_vero)
    monkeypatch.setattr(c, "disdici", disdici_vero)
    monkeypatch.setattr(c, "CupSession", S)
    return P


def segue(b, x):
    p = pratica(b)
    p["attuale"] = botmod.pren_to_dict(x)
    p.pop("da_prenotare", None)
    b.salva(p, "attuale", "da_prenotare")
    return pratica(b)


def modulo_disdici(app, p):
    html = get(app, f"/ui/r/{p['id']}/altro")[2].decode()
    html = html[html.index(f"/ui/r/{p['id']}/disdici"):]
    return dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', html[:html.index("</form>")]))


def test_pagina_vecchia_stessa_ora_in_un_altro_ospedale_non_disdice(app, finto_cup):
    b, qui, altrove = app.bot, seduta(0), seduta(0, "OSPEDALE B")
    finto_cup.righe = [altrove]  # quello in A e' gia' stato disdetto dalla chat
    p = segue(b, qui)
    dati = modulo_disdici(app, p)
    segue(b, altrove)
    assert post(app, f"/ui/r/{p['id']}/disdici", dati)[0] == 409 and b.coda.empty()
    segue(b, qui)  # e se cambia mentre la richiesta e' in coda
    assert post(app, f"/ui/r/{p['id']}/disdici", dati)[0] == 200
    segue(b, altrove)
    b.esegui_coda()
    assert finto_cup.disdette == [] and "è cambiata nel frattempo" in inviati(b)[-1]


def test_disdetta_dalla_mini_app_di_una_seduta_le_altre_restano(app, finto_cup):
    b, sedute = app.bot, [seduta(i) for i in range(5)]
    finto_cup.righe = list(sedute)
    p = segue(b, sedute[0])
    b.controlla(pratica(b))  # l'elenco dei doppioni e' stato mandato
    assert post(app, f"/ui/r/{p['id']}/disdici", modulo_disdici(app, p))[0] == 200
    b.esegui_coda()
    p = pratica(b)
    assert finto_cup.disdette == [sedute[0]] and botmod.attuale_di(p) == sedute[1] and not botmod.da_prenotare(p)
    assert p["stato"] == "pausa" and not p.get("auto") and "doppioni" not in p
    testo = next(t for t in reversed(inviati(b)) if "Prenotazione disdetta" in t)
    assert all(botmod.fmt(x.quando) in testo for x in sedute[1:])
    assert botmod.fmt(sedute[1].quando) in b.scheda(p) and "da prenotare" not in b.scheda(p).lower()
