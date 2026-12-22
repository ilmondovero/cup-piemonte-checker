"""Ricetta con piu' appuntamenti, il primo gia' passato: si segue il primo futuro e si archivia solo se non ce ne sono."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod  # noqa: E402
import cup_http as c  # noqa: E402
from test_bot import b, blocco, inviati, pratica, registra, tutti_pulsanti  # noqa: E402,F401

OGGI = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)  # l'ora che scrive blocco()
IERI, IERI_L_ALTRO = OGGI - timedelta(days=1), OGGI - timedelta(days=2)
DOMANI, POI = OGGI + timedelta(days=20), OGGI + timedelta(days=50)
ILLEGGIBILE = None
check_vero, cerca_vera, prenota_vera = c.check, c.cerca, c.prenota
MESI = {n: m for m, n in c.MESI.items()}


def riga(quando, stato="PRENOTATO", cosa="SEDUTA - 93.11"):
    testo = f"Lunedì {quando.day} {MESI[quando.month].capitalize()} {quando.year}" if quando else "data da definire"
    return f"<span>Stato:</span> {stato} " + blocco(testo, "OSPEDALE A", "AMB 1", cosa=cosa)


@pytest.fixture
def portale(b, monkeypatch):
    """Il vero CupSession.attuale su un elenco finto; sposta: le righe su cui si e' aperto "Sposta"."""
    class P:
        righe, sposta, letture = [], [], 0

    class Form:
        def __init__(self, *a):
            pass

        def post(self, dati):
            P.letture += 1
            if isinstance(P.righe, Exception):
                raise P.righe
            return "".join(P.righe) or "Nessun record trovato"
    P.sposta = []
    registra(b)
    monkeypatch.setattr(c, "_Form", Form)
    monkeypatch.setattr(c, "_get", lambda *a, **k: None)
    monkeypatch.setattr(c, "check", check_vero)
    monkeypatch.setattr(c, "cerca", cerca_vera)
    monkeypatch.setattr(c.CupSession, "alternative", lambda self, estendi=0: P.sposta.append(self.riga) or [])
    return P


def seguiva(b, quando, **altri):
    p = pratica(b)
    p.update(attuale=botmod.pren_to_dict(c.Prenotazione(quando, c.Luogo("OSPEDALE A", "AMB 1", "Via Roma, 1 - TORINO (TO)"),
                                                        "SEDUTA - 93.11")), auto={"on": True}, **altri)
    p.pop("da_prenotare", None)
    b.store.save(p)
    return pratica(b)


def pulisci(b):
    b.ultima_pulizia = 0
    b.pulizia()


def data(p):
    return botmod.attuale_di(p).quando.date()


@pytest.mark.parametrize("prima", [IERI, DOMANI])  # data gia' passata nel database, o letta passata solo ora
def test_resta_una_seduta_futura_si_segue_quella(b, portale, prima):
    portale.righe = [riga(IERI), riga(DOMANI)]
    b.controlla(seguiva(b, prima))
    p = pratica(b)
    assert data(p) == DOMANI.date() and p["stato"] == "attivo" and portale.sposta == [1]  # "Sposta" della riga giusta
    if prima == IERI:
        assert not p["auto"] and p["prima"]["quando"][:10] == f"{DOMANI:%Y-%m-%d}"
        [t] = [x for x in inviati(b) if "ora seguo questo" in x]
        assert botmod.fmt(botmod.attuale_di(p).quando) in t and "Ho spento la conferma automatica" in t
    b.controlla(pratica(b))
    assert len([x for x in inviati(b) if "ora seguo questo" in x]) == (1 if prima == IERI else 0)


def test_tutte_passate_archivia_senza_aprire_sposta(b, portale):
    portale.righe = [riga(IERI_L_ALTRO), riga(IERI)]
    b.controlla(seguiva(b, IERI))
    assert not b.store.della_chat(1) and portale.sposta == [] and "ho archiviato" in inviati(b)[-1]


def test_passata_e_non_piu_attiva_archivia(b, portale):
    portale.righe = [riga(IERI, "EROGATO")]
    b.controlla(seguiva(b, IERI))
    assert not b.store.della_chat(1)


@pytest.mark.parametrize("stato", ["attivo", "pausa"])
@pytest.mark.parametrize("righe", [[riga(IERI), riga(ILLEGGIBILE)], [riga(ILLEGGIBILE), riga(IERI)], [],
                                   requests.ConnectionError("giu'")])
def test_nel_dubbio_non_archivia(b, portale, stato, righe):
    portale.righe = righe
    p = seguiva(b, IERI, stato=stato, pausa_da=botmod.time.time())
    pulisci(b) if stato == "pausa" else b.controlla(p)
    assert portale.letture == 1 and pratica(b)["stato"] == stato and data(pratica(b)) == IERI.date()


def test_nessun_record_ripetuto_archivia(b, portale):
    seguiva(b, IERI, stato="pausa", pausa_da=botmod.time.time())
    for _ in range(botmod.ASSENZE_PAUSA):
        assert b.store.della_chat(1)
        pulisci(b)
    assert not b.store.della_chat(1)


def test_riga_illeggibile_ma_una_futura_si_segue_la_futura(b, portale):
    portale.righe = [riga(IERI), riga(ILLEGGIBILE), riga(DOMANI)]
    b.controlla(seguiva(b, IERI))
    assert data(pratica(b)) == DOMANI.date() and portale.sposta == [2]


def test_prima_passata_si_segue_la_futura_piu_vicina(b, portale):
    portale.righe = [riga(IERI), riga(POI, cosa="VISITA - 89.7"), riga(DOMANI)]
    b.controlla(seguiva(b, IERI))
    assert data(pratica(b)) == DOMANI.date() and portale.sposta == [2]


@pytest.mark.parametrize("stato", ["PRENOTATO", "EROGATO"])
def test_ciclo_di_sedute_elenco_neutro_e_automatica_spenta(b, portale, monkeypatch, stato):
    """Riprodotto dal revisore: ieri + due future con l'automatica accesa, poi ne resta una: non va spostata da sola."""
    slot = c.Slot(datetime.now() + timedelta(days=5), c.Luogo("OSPEDALE A", "AMB 1", "Via Roma, 1 - TORINO (TO)"), "id")
    monkeypatch.setattr(c.CupSession, "alternative", lambda self, estendi=0: [slot])
    portale.righe = [riga(IERI, stato), riga(DOMANI), riga(POI)]
    p = seguiva(b, IERI, notificati={"x": 1}, tentati_auto=["x"], zona={"tipo": "tutte", "valore": ""})
    b.out.clear()
    b.controlla(p)
    p = pratica(b)
    assert not p["auto"] and not p["notificati"] and not p["tentati_auto"] and p["prima"]["quando"][:10] == f"{DOMANI:%Y-%m-%d}"
    [t] = [x for x in inviati(b) if "ciclo di sedute" in x]
    quando = [f"{d.day}" for d in (DOMANI, POI)]
    assert all(q in t for q in quando) and "isdi" not in t and "isdi" not in b.riassunto(p)
    assert "dd:" not in str(b.out)
    b.controlla(pratica(b))
    assert len([x for x in inviati(b) if "ciclo di sedute" in x]) == 1  # non si ripete
    portale.righe = [riga(IERI, stato), riga(DOMANI)]
    b.controlla(pratica(b))
    assert b.chiamate == [] and data(pratica(b)) == DOMANI.date()


def test_doppione_senza_sedute_passate_propone_ancora_la_scelta(b, portale):
    portale.righe = [riga(IERI, "EROGATO", "VISITA - 89.7"), riga(DOMANI), riga(POI)]
    b.controlla(seguiva(b, DOMANI))
    assert any(x.startswith("dd:") for x in tutti_pulsanti(b)) and pratica(b)["auto"]


def test_spostamento_confermato_per_una_seduta_passata_non_tocca_la_successiva(b, portale, monkeypatch):
    monkeypatch.setattr(c, "prenota", prenota_vera)
    monkeypatch.setattr(c.CupSession, "riepilogo", lambda *a: pytest.fail("non deve scegliere nessuna data"))
    portale.righe = [riga(IERI), riga(DOMANI)]
    slot = c.Slot(datetime.now() + timedelta(days=5), c.Luogo("OSPEDALE A", "AMB 1", "Via Roma, 1 - TORINO (TO)"), "id")
    assert b.prenota(seguiva(b, IERI), slot, None, libera=True) == "fallita"
    assert portale.sposta == [] and any("non sposto" in x for x in inviati(b))


def test_seduta_passata_fra_la_lettura_e_il_ripiego_non_apre_sposta(b, portale, monkeypatch):
    lette = [c.Prenotazione(d, c.Luogo("OSPEDALE A", "AMB 1", ""), "SEDUTA - 93.11") for d in (IERI, DOMANI)]
    monkeypatch.setattr(c.CupSession, "attuale", lambda self: lette.pop(0))
    slot = c.Slot(datetime.now() + timedelta(days=5), c.Luogo("OSPEDALE A", "AMB 1", ""), "id")
    with pytest.raises(c.CupError, match="non sposto"):
        prenota_vera("CF", "NRE", slot, dry_run=False, libera=True, attesa=IERI)
    assert portale.sposta == [] and lette == []


def test_prima_riga_futura_non_cambia_nulla(b, portale):
    portale.righe = [riga(POI, cosa="VISITA - 89.7"), riga(DOMANI)]
    b.controlla(seguiva(b, POI))
    assert data(pratica(b)) == POI.date() and pratica(b)["auto"] and portale.sposta == [0]


def test_in_pausa_la_pulizia_segue_la_prossima_e_resta_in_pausa(b, portale):
    portale.righe = [riga(IERI), riga(DOMANI)]
    seguiva(b, IERI, stato="pausa", pausa_da=botmod.time.time(), non_trovata=True)
    pulisci(b)
    p = pratica(b)
    assert "non_trovata" not in p and p["stato"] == "pausa" and data(p) == DOMANI.date() and portale.sposta == [] and "restano in pausa" in inviati(b)[-1]
    pulisci(b)  # ora e' futura: niente altre letture
    assert portale.letture == 1


def test_pulizia_non_tocca_le_attive(b, portale):
    seguiva(b, IERI)
    pulisci(b)
    assert b.store.della_chat(1) and portale.letture == 0


def con_una_data_prima(monkeypatch):
    """Il portale offre una data prima di ogni appuntamento: l'automatica accesa la prenderebbe."""
    slot = c.Slot(datetime.now() + timedelta(days=5), c.Luogo("OSPEDALE A", "AMB 1", "Via Roma, 1 - TORINO (TO)"), "id")
    monkeypatch.setattr(c.CupSession, "alternative", lambda self, estendi=0: [slot])


def riaccendi(b):
    p = pratica(b)
    p.update(auto={"on": True}, zona={"tipo": "tutte", "valore": ""})
    b.salva(p, "auto", "zona")


VISITA = "VISITA - 89.7"


@pytest.mark.parametrize("prima, dopo, resta", [
    ([riga(IERI), riga(POI, cosa=VISITA), riga(DOMANI)],  # A: prestazioni diverse, righe fuori ordine
     [riga(IERI, "EROGATO"), riga(POI, cosa=VISITA), riga(DOMANI)], None),
    ([riga(IERI), riga(POI), riga(DOMANI)],  # B: stesso ciclo, poi ne resta una
     [riga(IERI, "EROGATO"), riga(POI), riga(DOMANI)], [riga(IERI, "EROGATO"), riga(POI)]),
    ([riga(DOMANI, cosa=VISITA), riga(POI)],  # D: la prima riga futura e' stata disdetta altrove
     [riga(DOMANI, "DISDETTO", VISITA), riga(POI)], None)], ids="ABD")
def test_se_cambia_la_prenotazione_seguita_l_automatica_si_spegne(b, portale, monkeypatch, prima, dopo, resta):
    portale.righe = prima
    b.controlla(seguiva(b, IERI))
    assert data(pratica(b)) == DOMANI.date()
    riaccendi(b)
    con_una_data_prima(monkeypatch)
    for righe in (dopo, dopo, resta or dopo):
        portale.righe = righe
        b.controlla(pratica(b))
    assert b.chiamate == [] and not pratica(b)["auto"] and data(pratica(b)) == POI.date()
    assert len([x for x in inviati(b) if "La prenotazione seguita è cambiata" in x]) == 1


def test_stessa_prenotazione_l_automatica_resta_accesa(b, portale, monkeypatch):
    portale.righe = [riga(DOMANI)]
    b.controlla(seguiva(b, DOMANI))
    p = pratica(b)
    riaccendi(b)
    con_una_data_prima(monkeypatch)
    b.controlla(pratica(b))
    assert len(b.chiamate) == 1 and data(p) == DOMANI.date()


def test_automatica_sospesa_non_si_riaccende_su_un_altra_prenotazione(b, portale):
    portale.righe = [riga(POI)]
    p = seguiva(b, DOMANI, auto_sospesa={"on": True}, incerta={"quando": IERI.isoformat(), "luogo": "X"})
    p["auto"] = None
    b.salva(p, "auto")
    b.controlla(pratica(b))
    assert not pratica(b).get("auto") and "auto_sospesa" not in pratica(b) and "incerta" not in pratica(b)


@pytest.mark.parametrize("illeggibili", [0, 1])
def test_seduta_che_passa_durante_il_controllo_non_archivia_le_altre(b, portale, monkeypatch, illeggibili):
    """attuale() l'ha letta futura, ma a fine controllo e' passata."""
    p = seguiva(b, IERI)
    att = botmod.attuale_di(p)
    dopo = c.Prenotazione(DOMANI, att.luogo, VISITA)
    letta = SimpleNamespace(prenotate=[att] if illeggibili else [att, dopo], n_prenotate=2)
    monkeypatch.setattr(c, "check", lambda *a: {"attuale": att, "slots": [], "migliori": [], "sessione": letta})
    b.controlla(p)
    p = pratica(b)
    assert data(p) == (IERI if illeggibili else DOMANI).date() and p.get("errori", 0) == illeggibili
