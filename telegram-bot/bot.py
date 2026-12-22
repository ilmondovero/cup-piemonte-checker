"""Bot Telegram multiutente per CUP Piemonte: avvisa quando si libera una data prima della
prenotazione e, se l'utente tocca il pulsante (o ha attivato la conferma automatica), la sposta.

Ogni chat puo' seguire piu' "pratiche": una per ricetta (la propria, quella di un familiare...),
ciascuna con la sua area di ricerca, la sua conferma automatica e le sue offerte.

Configurazione da variabili d'ambiente (vedi .env.example):
    TELEGRAM_BOT_TOKEN   token di @BotFather                       (obbligatoria)
    CUP_BOT_KEY          chiave di cifratura: python store.py genkey (obbligatoria)
    DB_PATH              file SQLite (default: data/cup.db)
    ADMIN_CHAT_ID        chat PRIVATA di chi gestisce il bot: riceve gli errori imprevisti (facoltativa)
    CONTATTO_GESTORE     come contattare chi gestisce il bot, mostrato nell'informativa (consigliata)
    MAX_UTENTI           chat registrabili al massimo (default 30)
    MAX_PRATICHE         ricette per chat al massimo (default 0 = nessun limite)
    INTERVALLO_MIN       minuti tra due controlli della stessa ricetta (default 45, minimo 30)
    ADMIN_INTERVALLO_MIN intervallo solo per ADMIN_CHAT_ID (default come INTERVALLO_MIN, minimo 5)
    DISTANZA_PORTALE_S   secondi minimi tra due sessioni sul portale, fra tutti gli utenti (default 20)
    MODALITA_PROVA       1 = i pulsanti si fermano al riepilogo senza confermare (default 0)
    WEBAPP_URL           indirizzo HTTPS pubblico della Mini App (facoltativa; senza, niente Mini App)
    WEBAPP_PORTA         porta locale su cui ascolta la Mini App, dietro il reverse proxy (default 8095)
"""
import hashlib
import hmac
import json
import logging
import collections
import os
import queue
import random
import re
import secrets
import sys
import time
import traceback
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import cup_http
import impronte
import ricetta_pdf
import store as storemod
from store import REGISTRAZIONE, Store

log = logging.getLogger("cupbot")

TTL_OFFERTA = 20 * 60  # secondi: oltre, la sessione che tiene lo slot potrebbe essere scaduta
MAX_DOPPIONI = 15  # appuntamenti elencati (con il pulsante per disdirli) quando la ricetta e' prenotata piu' volte
AVVISA_ERRORI = (3, 12, 40)  # un timeout isolato del portale e' normale: avvisa solo se continua
ASSENZE_PAUSA = 3  # "nessuna prenotazione" di fila prima di sospendere: il portale a volte lo dice per errore
MIN_INTERVALLO = 30  # minuti: ogni controllo tiene bloccata una data per un po'
MIN_INTERVALLO_ADMIN = 5  # solo per chi gestisce il bot: come una persona che aggiorna la pagina
PASSATA_ORE = 2  # ore dopo l'inizio dell'appuntamento: poi la ricetta si archivia da sola
PAUSA_CONTROLLA = 15 * 60  # secondi tra due /controlla della stessa ricetta
MAX_RICERCHE_FALLITE = 5  # ricerche CF+NRE fallite per chat al giorno
MAX_RICERCHE_APP = 10  # ricerche dalla Mini App per chat al giorno, riuscite o no: ognuna e' una sessione sul portale
AZIONI_PER_GIRO = 20  # azioni della Mini App eseguite prima di tornare a Telegram e ai controlli
PAUSA_MESSAGGI = 1.5  # secondi minimi tra due messaggi della stessa chat
GIORNI = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
COMUNE_RE = re.compile(r"^[A-ZÀ-Ý][A-ZÀ-Ý' .-]{1,39}$")
STORICO_GIORNI = 7  # quanto indietro si tiene l'andamento delle date trovate
MAX_VISTE = 40  # date dell'ultimo controllo conservate per l'app
PANNELLO_COMPLETO = 6  # oltre, il pannello ha una riga e un pulsante per ricetta (Telegram: 4000 caratteri, 100 pulsanti)
MAX_DATE_CHAT = MAX_VISTE  # date con il pulsante Prenota in chat: tutte quelle conservate (Telegram ne regge 100)
MAX_RIGHE_DATE = MAX_VISTE  # date elencate in chat: tutte, finche' il testo sta in un messaggio
TESTO_DATE_MAX = 3500  # caratteri dell'elenco (Telegram ne accetta 4000; il resto e' per la nota finale)
MAX_PULSANTI = 90  # pulsanti in un messaggio (Telegram ne accetta 100)
MAX_LUOGHI = 80  # sedi viste nei controlli, per scegliere dove cercare dall'app
ATTESA_COMUNE = 10 * 60  # secondi: dopo "Un altro comune…" il prossimo testo vale come comune solo per poco
TZ = ZoneInfo("Europe/Rome")  # gli orari del portale sono italiani, anche se il server gira in UTC
ATTESA_MIN, ATTESA_BASE, ATTESA_MAX = 60, 90, 180  # secondi di attesa di una risposta lenta del portale
ATTESA_GIORNI = 7  # quanti giorni di controlli guardare per imparare l'attesa
MAX_RALLENTA = 60  # minuti: con il portale in difficolta' l'intervallo cresce fino a qui (o all'intervallo, se piu' lungo)
DISSERVIZIO_PAUSA = 2 * 3600  # secondi: un nuovo disservizio entro tanto dalla fine del precedente non riscrive agli utenti
# una pagina d'ingresso senza il suo modulo (cup_http.NonDisponibile) si segnala solo se dura: tanti secondi, almeno
# tanti controlli falliti e nessuno che l'abbia letta
GIU_DOPO = 30 * 60
GIU_CONTROLLI = 2
GIU_VECCHIO = 3 * 3600  # senza controlli falliti da tanto non si sa se dura ancora: non si segnala
GIU_SCADUTO = 24 * 3600  # e dopo tanto il disservizio si dimentica (nessuno legge piu' quella pagina)
AVVISO_SPOSTA = 24 * 3600  # "non trovo Sposta" per la stessa ricetta non si riscrive prima
GUASTO_MIN = 45  # minuti senza una sessione riuscita sul portale (con ricette da controllare): un avviso all'amministratore
RITARDO_GUASTO = 10 * 60  # secondi: un controllo in ritardo di tanto, senza successi da GUASTO_MIN, e' un guasto
RIEPILOGO_ORA = 9  # ora italiana del riepilogo giornaliero dei cambi minori del portale
STESSA_SEGNALAZIONE = 6 * 3600  # secondi: la stessa segnalazione (stesso testo) non si ripete prima
SEGNALAZIONI_GIRO = 5  # segnalazioni urgenti mandate al massimo in un giro del ciclo (il resto al giro dopo)
PAUSA_SEGNALAZIONI = 10 * 60  # secondi: Telegram non risponde, le segnalazioni aspettano tanto prima di riprovare
PASSI_PRENOTAZIONE = ("riepilogo", "conferma")  # passi delle sole prenotazioni, rare: una pagina non riconosciuta basta
BATTITO_MAX = 15 * 60  # secondi senza un giro del ciclo ne' una risposta del portale: il bot e' fermo
# stati che riguardano una sola ricetta: non passano a quella che la sostituisce
STATI_RICETTA = ("auto_sospesa", "assenze", "note", "doppioni")
ICS_DURATA = timedelta(hours=1)  # durata dell'evento nel calendario: il portale non dice quanto dura la visita
ICS_AVVISI = ("-P1D", "-PT2H")  # promemoria dell'evento: il giorno prima e due ore prima


def adesso():
    return datetime.now(TZ).replace(tzinfo=None)


def orario(ts):
    return datetime.fromtimestamp(ts, TZ)


def attesa_appresa(metriche, ora, base=ATTESA_BASE):
    """Secondi da aspettare una risposta lenta del portale in quest'ora, imparati dai controlli dei giorni
    scorsi alla stessa ora (e a quelle vicine): 1,5 volte le risposte piu' lente, e il massimo se in quella
    fascia il portale va spesso in timeout. Nessuna tabella di "ore di punta": se il portale cambia
    abitudini, l'attesa cambia con lui. metriche: [(ts, durata, riuscita, lenta, timeout)], dove lenta e' la
    risposta singola piu' lenta del controllo (le righe senza, di versioni precedenti, non contano).
    Un timeout vale come una risposta lunga almeno quanto l'attesa di allora: contare solo le risposte
    arrivate abbasserebbe l'attesa proprio quando serve di piu'. Gli altri errori non dicono nulla sui tempi.
    base: l'attesa con pochi dati (per un passo, quella imparata per tutta la sessione)."""
    h = orario(ora).hour
    fascia = [(lenta, ok, scaduta) for ts, _, ok, lenta, scaduta in metriche
              if lenta is not None and (orario(ts).hour - h) % 24 in (0, 1, 23)]
    tempi = sorted(d for d, ok, scaduta in fascia if ok or scaduta)
    attesa = 1.5 * tempi[int(0.9 * (len(tempi) - 1))] if len(tempi) >= 5 else base
    if len(fascia) >= 5 and sum(1 for *_, scaduta in fascia if scaduta) >= 0.3 * len(fascia):
        attesa = ATTESA_MAX  # a quest'ora il portale non risponde in tempo spesso: tutta la pazienza possibile
    return round(min(ATTESA_MAX, max(ATTESA_MIN, attesa)))


def attese_apprese(richieste, ora, base=ATTESA_BASE):
    """{passo: secondi}: l'attesa di ogni passo del portale (elenco, appuntamenti, estendi, riepilogo,
    conferma, verifica...), imparata come attesa_appresa dalle sue richieste. Un passo con pochi dati in
    quest'ora aspetta `base`. richieste: [(ts, passo, secondi, esito, codice)] (Store.metriche_passi)."""
    passi = {}
    for ts, passo, secondi, esito, _ in richieste:
        passi.setdefault(passo, []).append((ts, secondi, esito == "ok", secondi, esito == "timeout"))
    return {passo: attesa_appresa(righe, ora, base) for passo, righe in passi.items()}


PRIVACY = (
    "🔒 Informativa, prima di iniziare\n\n"
    "Questo bot controlla per te il portale CUP Piemonte (cup.isan.csi.it) e ti avvisa se si libera "
    "una data PRIMA della tua prenotazione. Se tocchi il pulsante che ti mando, sposta la prenotazione "
    "per te. Non sposta nulla senza un tuo tocco, a meno che tu non attivi la conferma automatica "
    "(/auto). Se la ricetta risulta prenotata piu' volte ti mando l'elenco e disdico solo l'appuntamento che "
    "scegli e confermi: se non rispondi non disdico nulla. Non e' un servizio della Regione Piemonte o di CSI.\n\n"
    "Per funzionare deve conservare, per ogni ricetta che segui:\n"
    "• codice fiscale e numero della ricetta (NRE);\n"
    "• data, ora e luogo della prenotazione, e le date che ti ha gia' segnalato;\n"
    "• solo se me li dai, un'email e un cellulare: li scrivo nel modulo di prenotazione del portale, perche' "
    "il CUP ti mandi la conferma, il promemoria e gli SMS (/contatti per cambiarli o toglierli).\n"
    "Servono solo a questo. Sono conservati cifrati e inviati solo al portale CUP. Le date e i luoghi "
    "che ti mando viaggiano su Telegram come messaggi normali e restano nella chat finche' non la cancelli.\n\n"
    "Base giuridica: il tuo consenso esplicito (sono dati sanitari). Puoi ritirarlo in ogni momento con "
    "/cancella, che elimina tutto; poi cancella anche la chat (\"Elimina per entrambi\"). Puoi vedere i "
    "dati con /dati e cambiarli con /modifica. Vengono cancellati da soli quando la ricetta non ha "
    "piu' appuntamenti futuri, o dopo 30 giorni di pausa.\n\n"
    "Il portale chiede solo codice fiscale e NRE: chiunque li abbia puo' gestire la prenotazione, anche "
    "da qui. Usa il bot solo per le tue ricette o per quelle di un familiare che ti ha autorizzato "
    "(/aggiungi).\n\n"
    "I messaggi in cui mi scrivi codice fiscale, NRE, email e cellulare li cancello dalla chat appena letti; "
    "si cancellano insieme a tutti gli altri dati della ricetta.")

AIUTO = (
    "📋 In alto nella chat trovi il pannello fissato con le tue ricette: prenotazione, dove cerco, "
    "conferma automatica ed esito dell'ultimo controllo. Si aggiorna da solo; i pulsanti sotto ogni "
    "ricetta cambiano dove cercare (🔎), la conferma automatica (⚡), la pausa (⏸) o controllano subito (🔄); "
    "📅 mostra le date trovate, da prenotare con un tocco.\n\n"
    "/stato – riporta il pannello in fondo alla chat\n"
    "/date – le date trovate dall'ultimo controllo, con il pulsante Prenota\n"
    "/calendario – la visita come evento per il calendario del telefono (con i controlli in pausa)\n"
    "/escluse – le sedi che non vuoi, da rimettere (le escludi dai messaggi con le date)\n"
    "/aggiungi – segui un'altra ricetta (per esempio di un familiare)\n"
    "/dati – i dati che conservo\n"
    "/contatti – email e cellulare a cui il CUP manda conferma, promemoria e SMS\n"
    "/modifica – cambia codice fiscale e ricetta\n"
    "/cancella – elimina una ricetta o tutti i dati\n"
    "/privacy – come tratto i tuoi dati\n\n"
    "Funzionano anche /sede, /auto, /pausa, /riprendi e /controlla.")

COMANDI = [("stato", "Il pannello delle tue ricette"), ("date", "Le date trovate, da prenotare"),
           ("calendario", "La visita nel calendario del telefono"), ("escluse", "Le sedi che hai escluso"),
           ("aggiungi", "Segui un'altra ricetta"), ("contatti", "Email e cellulare per il CUP"),
           ("help", "Come funziona"), ("privacy", "Come tratto i tuoi dati")]
PICCOLE = {"di", "da", "del", "della", "dei", "degli", "delle", "in", "per"}  # gli articoli no: nei nomi contano

AUTO_TESTO = (
    "⚡ Conferma automatica\n\n"
    "Se la attivi, quando trovo una data PRIMA della prenotazione la prenoto subito, senza aspettare il tuo "
    "tocco: le date buone spariscono in pochi minuti.\n\n"
    "Da sapere:\n"
    "• la prenotazione attuale viene sostituita: la data vecchia si perde;\n"
    "• se poi non si puo' andare, bisogna disdire o spostare almeno 2 giorni lavorativi prima, altrimenti si "
    "paga l'intera prestazione;\n"
    "• rispetto dove cercare (/sede) e i giorni no del calendario (📅 nell'app), e non prenoto mai per oggi;\n"
    "• ti scrivo subito data, ora e luogo della nuova prenotazione.\n\n"
    "La attivo?")
AUTO_TESTO_NUOVA = (
    "⚡ Conferma automatica\n\n"
    "Questa ricetta non e' ancora prenotata. Se la attivi, la prima data libera dove cerchi la prenoto subito, "
    "senza aspettare il tuo tocco: le date buone spariscono in pochi minuti. Poi continuo a cercare date prima.\n\n"
    "Da sapere:\n"
    "• se poi non si puo' andare, bisogna disdire o spostare almeno 2 giorni lavorativi prima, altrimenti si "
    "paga l'intera prestazione;\n"
    "• rispetto dove cercare (/sede) e i giorni no del calendario (📅 nell'app), e non prenoto mai per oggi;\n"
    "• ti scrivo subito data, ora e luogo della prenotazione.\n\n"
    "La attivo?")


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def fmt(d):
    if d >= SENZA_DATA:
        return "nessuna (da prenotare)"
    return f"{GIORNI[d.weekday()]} {d:%d/%m/%Y} ore {d:%H:%M}"


UID_KEY = b""


def versione(p):
    """Cambia a ogni (ri)registrazione: i pulsanti vecchi non valgono per la ricetta nuova."""
    return str(int(p.get("creato", 0)))[-6:]


def uid(chat_id):
    """Identificativo per i log che non espone l'id Telegram (HMAC con chiave: non reversibile)."""
    return "u" + hmac.new(UID_KEY, str(chat_id).encode(), "sha256").hexdigest()[:10]


def pren_to_dict(p):
    return {"quando": p.quando.isoformat(), "sede": p.luogo.sede, "ambulatorio": p.luogo.ambulatorio,
            "indirizzo": p.luogo.indirizzo, "cosa": p.cosa}


def pren_from_dict(d):
    return cup_http.Prenotazione(datetime.fromisoformat(d["quando"]),
                                 cup_http.Luogo(d["sede"], d["ambulatorio"], d["indirizzo"]), d["cosa"])


def attuale_di(p):
    return pren_from_dict(p["attuale"]) if p.get("attuale") else None


# Ricetta mai prenotata: al posto della prenotazione c'e' una data lontanissima, cosi' ogni data trovata
# e' "prima" e tutto il resto (zone, offerte, conferma automatica, date viste) funziona uguale. Dopo la
# prima prenotazione la data diventa quella vera e il bot cerca date ancora prima, come sempre.
SENZA_DATA = datetime(2100, 1, 1)


def da_prenotare(p):
    return bool(p.get("da_prenotare"))


def senza_prenotazione(cosa):
    return {"quando": SENZA_DATA.isoformat(), "sede": "", "ambulatorio": "", "indirizzo": "", "cosa": cosa or ""}


def luogo_di(d):
    """Il luogo di in_corso / incerta: {"sede" (o "luogo" in in_corso), "ambulatorio", "indirizzo"}."""
    return cup_http.Luogo(d.get("sede") or d.get("luogo") or "", d.get("ambulatorio") or "", d.get("indirizzo") or "")


def sospesa(p):
    """La prenotazione che il bot sta facendo (p["in_corso"]) o di cui aspetta la verifica (p["incerta"]):
    (tipo, data e ora, luogo, spiegazione) con tipo "in_corso" o "incerta"; None se non c'e' nulla in sospeso.
    La data nuova si mostra solo cosi': p["attuale"] cambia quando il portale la conferma."""
    ic, inc = p.get("in_corso"), p.get("incerta")
    if ic:
        q, luogo = datetime.fromisoformat(ic["quando"]), luogo_di(ic)
        verbo = "Prenoto" if ic.get("nuova") else "Sposto a"
        spiega = {"conferma": "Conferma inviata, aspetto la risposta del portale…",
                  "verifica": "Conferma inviata, verifico sul portale…"}.get(ic.get("fase"), "Sono sul portale CUP…")
        return "in_corso", f"{verbo} {fmt(q)}", luogo, spiega
    if inc:
        q = datetime.fromisoformat(inc["quando"])
        return ("incerta", f"Da verificare: {fmt(q)}", luogo_di(inc),
                "Ho inviato la conferma ma il portale non l'ha ancora mostrata: finché non la verifico vale la "
                "prenotazione qui sopra. " + ("Riprendi i controlli per verificarla." if p.get("stato") == "pausa"
                                             else "Verifico al prossimo controllo."))
    dis = p.get("disdetta_incerta")
    if dis:
        q = datetime.fromisoformat(dis["quando"])
        return ("incerta", f"Disdetta da verificare: {fmt(q)}", luogo_di(dis),
                "Ho inviato la disdetta ma il portale non l'ha confermata: la prenotazione potrebbe esistere ancora. "
                "Riprendi i controlli per verificarla.")
    return None


def riga_sospesa(p):
    """Per il pannello in chat: "⏳ Sposto a mer 28/10/2026 ore 08:30 – Ospedale, Via… · Conferma inviata…"."""
    s = sospesa(p)
    if not s:
        return ""
    tipo, quando, luogo, spiega = s
    dove = ", ".join(x for x in (titolo(luogo.sede), indirizzo(luogo)) if x)
    return f"{'⏳' if tipo == 'in_corso' else '⚠️'} {quando} – {dove}\n     {spiega}"


def righe_note(p):
    """Le note del CUP della prenotazione attuale (p["note"], salvate quando il bot l'ha fatta), solo se sono
    di quella data: dopo uno spostamento o una disdetta quelle vecchie non valgono."""
    n, att = p.get("note") or {}, attuale_di(p)
    return list(n.get("righe") or []) if att and n.get("quando") == att.quando.isoformat() else []


def testo_note(righe):
    return ("📝 Note del CUP (leggile prima dell'appuntamento):\n" + "\n".join(righe)) if righe else ""


def pezzi_note(righe, massimo=3500):
    """Le note intere, in messaggi da al massimo `massimo` caratteri (Telegram ne accetta 4096): si spezza tra
    una riga e l'altra, e una riga piu' lunga si spezza sugli spazi."""
    pezzi, corrente = [], ""
    for riga in righe:
        while len(riga) > massimo:
            taglio = riga.rfind(" ", 0, massimo)
            if taglio <= 0:
                taglio = massimo
            testa, riga = riga[:taglio], riga[taglio:].lstrip()
            if corrente:
                pezzi.append(corrente)
                corrente = ""
            pezzi.append(testa)
        if corrente and len(corrente) + 1 + len(riga) > massimo:
            pezzi.append(corrente)
            corrente = ""
        corrente = f"{corrente}\n{riga}" if corrente else riga
    if corrente:
        pezzi.append(corrente)
    return pezzi


def incerta_da(ic):
    """L'esito incerto di una prenotazione in corso (conferma partita): lo chiude il prossimo controllo."""
    luogo = luogo_di(ic)
    return {"quando": ic["quando"], "luogo": luogo.key(), "sede": luogo.sede, "ambulatorio": luogo.ambulatorio,
            "indirizzo": luogo.indirizzo}


def passata(p):
    """L'appuntamento c'e' ed e' finito da un po'. La ricetta puo' averne altri: prima di archiviarla si rilegge."""
    att = attuale_di(p)
    return bool(att) and not da_prenotare(p) and att.quando + timedelta(hours=PASSATA_ORE) < adesso()


def descrivi_prenotazione(att, titolo="Prenotazione"):
    if att.quando >= SENZA_DATA:
        return f"Ricetta da prenotare:\n🩺 {att.cosa or 'la prestazione della ricetta'}\n📅 non ancora prenotata"
    return f"{titolo}:\n🩺 {att.cosa}\n📅 {fmt(att.quando)}\n📍 {att.luogo}\n🗺 {maps_url(att.luogo)}"


def giorni_mancanti(attuale, oggi):
    """"oggi", "domani", "tra 9 giorni" (giorni di calendario); "" se la data e' passata o non c'e'."""
    if attuale >= SENZA_DATA:
        return ""
    n = (attuale.date() - oggi.date()).days
    return "" if n < 0 else "oggi" if n == 0 else "domani" if n == 1 else f"tra {n} giorni"


def risparmio(prima, attuale):
    """Giorni di calendario guadagnati dalla prima prenotazione: negativo se ora e' piu' tardi; None se una
    delle due non e' una data."""
    try:
        return (prima.date() - attuale.date()).days
    except (AttributeError, TypeError):
        return None


def data_vera(quando):
    """La data di un testo ISO ("2026-12-23T10:00:00" o "2026-12-23") se e' una prenotazione vera; None se
    manca, e' scritta male o e' la data lontanissima di una ricetta da prenotare."""
    try:
        q = datetime.fromisoformat(quando)
        return q if q < SENZA_DATA else None
    except (TypeError, ValueError):
        return None


def prima_di(p):
    """La prima prenotazione vista dal bot, {"quando": "2026-12-23T10:00:00" (o solo "2026-12-23"), "sede": nome
    della sede o ""}; None se non ce n'e' ancora una o se e' scritta male. Le ricette
    salvate prima che esistesse p["prima"] la ricavano dal punto piu' vecchio dell'andamento con una data,
    o dalla prenotazione attuale; con p["prima"] = None (ricetta nuova) vale solo la prenotazione attuale."""
    prima = p.get("prima")
    if prima:
        return prima if isinstance(prima, dict) and data_vera(prima.get("quando")) else None
    att = p.get("attuale") or {}
    storico = [] if "prima" in p else [v.get("r") for v in p.get("storico") or [] if isinstance(v, dict)]
    for quando in storico + [att.get("quando")]:
        if data_vera(quando):
            return {"quando": quando, "sede": att.get("sede", "") if quando == att.get("quando") else ""}
    return None


def giorni(n):
    return "1 giorno" if n == 1 else f"{n} giorni"


def confronto_prima(p, att, sede=False):
    """(giorni guadagnati, "gio 15/10/2026 ore 10:00, Ospedale X") rispetto alla prima prenotazione, con la
    sede se diversa da quella attuale; None se non c'e' nulla da confrontare. Con sede=True (messaggi) la sede
    sempre, e se ora o sede non sono note lo dice."""
    prima = prima_di(p)
    if not prima or att.quando >= SENZA_DATA:
        return None
    q = data_vera(prima["quando"])  # anche solo la data ("2026-12-23"): l'ora non si mostra
    n = risparmio(q, att.quando)
    if n is None:
        return None
    con_ora = "T" in prima["quando"]
    quando = fmt(q) if con_ora else f"{GIORNI[q.weekday()]} {q:%d/%m/%Y}"
    nome = prima.get("sede") if isinstance(prima.get("sede"), str) else ""
    dove = titolo(nome) if sede or nome != att.luogo.sede else ""
    ignote = [x for x, nota in (("ora", con_ora), ("sede", dove)) if not nota] if sede else []
    ignote = " e ".join(ignote) + (" non registrate" if len(ignote) > 1 else " non registrata") if ignote else ""
    return n, ", ".join(x for x in (quando, dove, ignote) if x)


def riga_risparmio(p, att):
    """"Anticipata di 5 giorni (prima: gio 15/10/2026 ore 10:00)"; "" se la data e' la stessa."""
    r = confronto_prima(p, att)
    if not r or not r[0]:
        return ""
    return f"{'Anticipata' if r[0] > 0 else 'Posticipata'} di {giorni(abs(r[0]))} (prima: {r[1]})"


def in_tutto(p, att):
    """Dopo uno spostamento: "In tutto hai anticipato di 5 giorni rispetto alla prima (…)", con la sede."""
    r = confronto_prima(p, att, sede=True)
    if not r or not r[0]:
        return ""
    return f"In tutto hai {'anticipato' if r[0] > 0 else 'posticipato'} di {giorni(abs(r[0]))} rispetto alla prima ({r[1]})."


def prima_con(f, attuale, stessa=False):
    """p["prima"] per la ricetta f (anche {} se nuova) che ora ha la prenotazione attuale (dict): resta
    se e' la stessa ricetta o la stessa prenotazione, altrimenti riparte da quella nuova."""
    vecchia = f.get("attuale") or {}
    if stessa or (vecchia.get("quando"), vecchia.get("sede")) == (attuale["quando"], attuale["sede"]):
        return prima_di(f)
    return prima_di({"prima": None, "attuale": attuale})


def descrivi(res):
    righe = [descrivi_prenotazione(res["attuale"]), "", "Date offerte dal CUP:"]
    if not res["slots"]:
        righe.append("nessuna")
    migliori = [x for x in res["slots"] if x in res["migliori"]]
    altre = [x for x in res["slots"] if x not in res["migliori"]]
    for x in (migliori + altre)[:10]:  # prima quelle che interessano
        righe.append(("✅ " if x in res["migliori"] else "▫️ ") + f"{fmt(x.quando)}\n    📍 {x.luogo}")
    if len(res["slots"]) > 10:
        righe.append(f"… e altre {len(res['slots']) - 10}")
    return "\n".join(righe)


def titolo(s):
    """"OSPEDALE DI ESEMPIO NORD" -> "Ospedale di Esempio Nord" (i nomi del portale sono in maiuscolo)."""
    parole = s.lower().split()
    # "a"/"e" di una sola lettera restano maiuscole: nei nomi sono piu' spesso sigle ("OSPEDALE A") che preposizioni
    return " ".join(w if i and w in PICCOLE and len(w) > 1 else w[:1].upper() + w[1:] for i, w in enumerate(parole))


PAROLINE = {"DI", "DA", "DEL", "DAL", "AL", "E", "ED", "CON", "PER", "IN", "NEL", "SU", "SUL", "TRA", "FRA",
            "DEI", "GLI", "LE", "LA", "IL", "LO", "UN", "UNA", "A", "O"}  # parole corte che non sono sigle


def indirizzo(luogo):
    """"VIA ROMA, 1 - TORINO (TO)" -> "Via Roma, 1 - Torino (TO)"."""
    m = re.match(r"^(.*?)\s*(\([A-Z]{2}\))?\s*$", luogo.indirizzo)
    return (titolo(m.group(1)) + (" " + m.group(2) if m.group(2) else "")).strip()


def maps_url(luogo):
    """Link a Google Maps per la sede e l'indirizzo di una prenotazione (ricerca per testo: il portale non da' coordinate)."""
    ricerca = ", ".join(x for x in (titolo(luogo.sede), indirizzo(luogo)) if x)
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote_plus(ricerca)


def ics_testo(s):
    """Un testo dentro un file .ics (RFC 5545): barra, punto e virgola, virgola e a capo con la barra davanti."""
    s = s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def ics_riga(riga):
    """Righe di al massimo 75 byte: le successive cominciano con uno spazio, mai a meta' di una lettera accentata."""
    pezzi, corrente, limite = [], "", 75
    for ch in riga:
        if len((corrente + ch).encode()) > limite:
            pezzi.append(corrente)
            corrente, limite = "", 74  # lo spazio in testa alla riga dopo conta
        corrente += ch
    return "\r\n ".join(pezzi + [corrente])


def ics_utc(d):
    """Ora italiana (come il portale) -> "20270216T080000Z": in UTC il file non ha bisogno del fuso."""
    return d.replace(tzinfo=TZ).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics_evento(p, ora=None):
    """Il file .ics della prenotazione attuale: indirizzo (LOCATION, il telefono lo apre nelle mappe), link a
    Google Maps e note del CUP. L'UID e' della ricetta e della data: lo stesso file riaperto non fa doppioni;
    una visita spostata e' un evento nuovo (Google Calendar ignora un UID gia' importato, anche cancellato, e
    l'evento aggiornato sparirebbe), e quello vecchio va cancellato a mano. Niente codice fiscale ne' NRE."""
    att = attuale_di(p)
    ora = time.time() if ora is None else ora
    stamp = datetime.fromtimestamp(ora, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cosa = prestazione(att.cosa, 70) or "Visita CUP"
    oggetto = f"{cosa} – {p['nome']}" if p.get("nome") else cosa
    dove = ", ".join(x for x in (titolo(att.luogo.sede), indirizzo(att.luogo)) if x)
    descr = [f"🩺 {att.cosa}", "📍 " + " – ".join(x for x in (titolo(att.luogo.sede), att.luogo.ambulatorio) if x),
             f"🗺 {maps_url(att.luogo)}"]
    if righe_note(p):
        descr += ["", "📝 Note del CUP:", *righe_note(p)]
    descr += ["", "Se la visita cambia, scarica di nuovo il file dal bot (/calendario)."]
    righe = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//cup-piemonte-checker//bot//IT", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "BEGIN:VEVENT",
             f"UID:cup-{p['id']}-{versione(p)}-{att.quando:%Y%m%d%H%M}@cup-piemonte-checker",
             f"SEQUENCE:{int(ora // 60)}", f"DTSTAMP:{stamp}", f"LAST-MODIFIED:{stamp}",
             f"DTSTART:{ics_utc(att.quando)}", f"DTEND:{ics_utc(att.quando + ICS_DURATA)}",
             f"SUMMARY:{ics_testo(oggetto)}", f"LOCATION:{ics_testo(dove)}",
             f"DESCRIPTION:{ics_testo(chr(10).join(descr))}", f"URL:{maps_url(att.luogo)}",
             "STATUS:CONFIRMED", "TRANSP:OPAQUE"]
    for prima in ICS_AVVISI:
        righe += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_testo(oggetto)}", f"TRIGGER:{prima}",
                  "END:VALARM"]
    righe += ["END:VEVENT", "END:VCALENDAR"]
    return ("\r\n".join(ics_riga(r) for r in righe) + "\r\n").encode()


def calendario_vecchio(p):
    """L'evento scaricato con /calendario non e' piu' la prenotazione attuale (spostata dopo)."""
    att = attuale_di(p)
    return bool(p.get("ics")) and bool(att) and not da_prenotare(p) and p["ics"] != att.quando.isoformat()


CALENDARIO_VECCHIO = ("🗓 Nel calendario del telefono c'è ancora la data vecchia: cancella quell'evento, metti in "
                      "pausa e scarica il file nuovo con /calendario.")


def riepilogo_visita(att):
    """Data, sede e indirizzo della visita, come li vede l'utente nei messaggi sul calendario."""
    return f"📅 {fmt(att.quando)}\n📍 {titolo(att.luogo.sede)}, {indirizzo(att.luogo)}"


def prestazione(cosa, massimo=45):
    """Nome della prestazione leggibile: sigle (RM, TC, ECG) maiuscole, taglio a fine parola."""
    parole = cosa.split(" - ")[0].split()
    testo = " ".join(w if len(w) <= 3 and w.isupper() and w.isalpha() and w not in PAROLINE else w.lower()
                     for w in parole)
    testo = testo[:1].upper() + testo[1:]
    return testo if len(testo) <= massimo else testo[:massimo + 1].rsplit(" ", 1)[0].rstrip(",") + "…"


def auto_descr(p):
    if not p.get("auto"):
        return "no, ti chiedo prima di prenotare"
    return "sì, nei giorni sì del calendario, mai per oggi" if calendario_di(p) else "sì, date da domani in poi"


def calendario_di(p):
    """Il calendario dei giorni si'/no della ricetta (vedi cup_http.giorno_si); None: tutti si'.
    Senza p["calendario"] lo si ricava dalle regole di prima, a ogni lettura: conferma automatica da un
    giorno ({"dal": iso}) o fra N giorni ({"giorni": N}) -> no fino al giorno prima; giorni_ok: giorni della
    settimana scelti -> gli altri no; date precise (quelle future) -> le sole si'. Fascia ed "entro" si perdono.
    Con "solo_prima" il bot anticipa soltanto, come faceva con quelle regole: una finestra "fra N giorni" che
    scorre ogni giorno, senza, rimanderebbe la prenotazione all'infinito."""
    if "calendario" in p:
        return p["calendario"] or None
    oggi = adesso().date()
    no, no_sett, fino, si_fino = [], [], None, ""
    a = p.get("auto") if isinstance(p.get("auto"), dict) else {}
    if a.get("dal"):
        fino = date.fromisoformat(a["dal"]) - timedelta(days=1)
    elif a.get("giorni"):
        fino = oggi + timedelta(days=int(a["giorni"]) - 1)
    g = p.get("giorni_ok") or {}
    tutte = sorted(g.get("date") or [])
    precise = [d for d in tutte if d >= oggi.isoformat()]
    if precise:
        prima, ultima = date.fromisoformat(precise[0]), date.fromisoformat(precise[-1])
        fino = max(fino, prima - timedelta(days=1)) if fino else prima - timedelta(days=1)
        no = [(prima + timedelta(days=i)).isoformat() for i in range((ultima - prima).days + 1)]
        no = [d for d in no if d not in precise]
        si_fino = ultima.isoformat()
    elif g.get("settimana"):
        no_sett = [i for i in range(7) if i not in g["settimana"]]
    elif tutte:
        si_fino = tutte[-1]  # c'erano solo date precise, tutte passate: nessun giorno va bene
    cal = {"no": no, "no_settimana": no_sett, "no_fino": fino.isoformat() if fino and fino >= oggi else "",
           "si_fino": si_fino}
    return {**cal, "solo_prima": True} if any(cal.values()) else None


def fissa_calendario(f):
    """Prima di cambiare automatica o calendario: il calendario ricavato dalle regole di prima diventa quello
    della ricetta (cosi' spegnere o riaccendere l'automatica non lo perde). Toglie le regole vecchie."""
    if "calendario" not in f:
        f["calendario"] = calendario_di(f) or {}
    f.pop("giorni_ok", None)
    if f.get("auto"):
        f["auto"] = {"on": True}


def _giorni_brevi(giorni):
    """["2026-10-21", ..., "2026-10-25", "2026-11-02"] -> ["21–25/10", "02/11"]: giorni consecutivi insieme."""
    pezzi, inizio, prec = [], None, None
    for d in sorted(date.fromisoformat(x) for x in giorni) + [None]:
        if inizio and (d is None or d != prec + timedelta(days=1)):
            if inizio == prec:
                pezzi.append(f"{inizio:%d/%m}")
            elif inizio.month == prec.month:
                pezzi.append(f"{inizio:%d}–{prec:%d/%m}")
            else:
                pezzi.append(f"{inizio:%d/%m}–{prec:%d/%m}")
            inizio = None
        if d and not inizio:
            inizio = d
        prec = d
    return pezzi


def descr_calendario(p, massimo=8):
    """"no: sab, dom, fino al 09/10, 21–25/10, dopo il 30/11" (solo i giorni da oggi in poi); "tutti i giorni"."""
    cal = calendario_di(p) or {}
    oggi = adesso().date().isoformat()
    pezzi = [GIORNI[i] for i in sorted(cal.get("no_settimana") or [])]
    if (cal.get("no_fino") or "") >= oggi:
        pezzi.append(f"fino al {date.fromisoformat(cal['no_fino']):%d/%m}")
    singoli = [d for d in cal.get("no") or [] if d >= oggi and cup_http.giorno_si(
        date.fromisoformat(d), {**cal, "no": []})]  # quelli gia' no per settimana o "fino al" non si ripetono
    brevi = _giorni_brevi(singoli)
    pezzi += brevi[:massimo] + (["…"] if len(brevi) > massimo else [])
    if cal.get("si_fino"):
        pezzi.append("tutti" if cal["si_fino"] < oggi else f"dopo il {date.fromisoformat(cal['si_fino']):%d/%m}")
    return "no: " + ", ".join(pezzi) if pezzi else "tutti i giorni"


def migliori(p, res):
    """Le date da proporre e da prenotare da soli. Senza calendario quelle del client; con il calendario la
    stessa regola (cup_http.candidata) rifatta sulle date trovate, che puo' prenderne anche di piu' tarde."""
    cal = calendario_di(p)
    if not cal:
        return res["migliori"]
    att = None if da_prenotare(p) else res["attuale"]
    return [x for x in res["slots"] if cup_http.candidata(x, att, zona_di(p), cal, res.get("solo_proposta"))]


def gruppi_date(p, viste):
    """Le date viste divise per la chat (/date) e la Mini App: prima quelle buone, poi le altre."""
    if calendario_di(p):
        ok, dopo = "✅ Nei giorni che vuoi, dove cerchi", "Dove cerchi, ma non nei giorni che vuoi o più tardi"
    else:
        ok = "✅ Dove cerchi" if da_prenotare(p) else "✅ Prima della tua prenotazione, dove cerchi"
        dopo = "Dove cerchi, ma dopo la tua prenotazione"
    return [(ok, [v for v in viste if v["ok"]]), (dopo, [v for v in viste if v["area"] and not v["ok"]]),
            ("In altre zone", [v for v in viste if not v["area"]])]


def zona_di(p):
    """Dove cercare. Formati precedenti: stringa ("sede", "tutte"...) o stessa_sede si'/no."""
    z = p.get("zona")
    if z is None:
        z = p.get("stessa_sede", True)
    z = cup_http.zona_norm(z)
    z.pop("escludi", None)  # le escluse stanno in p["escluse"]: una copia dentro la zona non si puo' piu' togliere
    if p.get("escluse"):  # le sedi che l'utente non vuole valgono con qualunque zona
        z = cup_http.zona_norm({**z, "escludi": p["escluse"]})
    return z


def zona_svuotata(p, voce):
    """Escludere `voce` lascerebbe la zona di p senza nessuna sede possibile? (il bot non troverebbe piu' nulla)"""
    z = zona_di({**p, "escluse": None})
    tipo, v = z["tipo"], z["valore"]
    if tipo == "sede":
        att = attuale_di(p)
        rif = v or (att.luogo.sede if att else "")
        return bool(rif) and cup_http._norm(rif) == cup_http._norm(voce["sede"])
    if tipo == "sedi":
        fuori = {cup_http.chiave_sede(x["sede"], x["comune"]) for x in (p.get("escluse") or []) + [voce]}
        return bool(v) and all(cup_http.chiave_sede(x["sede"], x["comune"]) in fuori for x in v)
    return False


def tag_sede(x):
    """Un'etichetta corta per una sede esclusa: sta nel callback_data dei pulsanti (64 byte al massimo)."""
    return hashlib.sha1("|".join(cup_http.chiave_sede(x["sede"], x.get("comune", ""))).encode()).hexdigest()[:8]


def nomi_comuni(elenco, massimo=4):
    """Zona "comuni": "Torino e prima cintura" per il preset, altrimenti "Torino, Moncalieri e altri 2"."""
    if cup_http.e_cintura(elenco):
        return "Torino e prima cintura"
    nomi = [titolo(x) for x in elenco]
    resto = len(nomi) - massimo
    if resto <= 0:
        return ", ".join(nomi)
    return ", ".join(nomi[:massimo]) + (" e un altro" if resto == 1 else f" e altri {resto}")


def quante_sedi(elenco):
    return "1 sede scelta" if len(elenco) == 1 else f"{len(elenco)} sedi scelte"


def nomi_sedi(elenco):
    """Zona "sedi": i nomi delle sedi, col comune solo per quelle omonime ("Poliambulatorio (Alba)")."""
    uguali = collections.Counter(cup_http._norm(x["sede"]) for x in elenco)
    nomi = []
    for x in elenco:
        omonima = x["comune"] and uguali[cup_http._norm(x["sede"])] > 1
        nomi.append(titolo(x["sede"]) + (f" ({titolo(x['comune'])})" if omonima else ""))
    return nomi


def descr_zona(zona, att):
    z = cup_http.zona_norm(zona)
    testo = descr_zona_base(z, att)
    if z.get("escludi"):
        nomi = nomi_sedi(z["escludi"])
        testo += ", senza " + (", ".join(nomi) if len(nomi) <= 2 else f"{', '.join(nomi[:2])} e altre {len(nomi) - 2}")
    return testo


def descr_zona_base(zona, att):
    z = cup_http.zona_norm(zona)
    tipo, v = z["tipo"], z["valore"]
    if tipo == "sedi":
        if not v:
            return "in nessuna sede"
        nomi = nomi_sedi(v)
        elenco = ", ".join(nomi) if len(nomi) <= 3 else f"{', '.join(nomi[:2])} e altre {len(nomi) - 2}"
        return f"solo in {quante_sedi(v)}: {elenco}"
    if tipo == "comuni":
        return f"a {nomi_comuni(v)}" if v else "in nessun comune"
    if tipo == "sede":
        if v and att and att.luogo.sede and v != att.luogo.sede or v and not (att and att.luogo.sede):
            return f"solo nella sede {titolo(v)}"
        return f"solo in questa sede ({titolo(v or (att.luogo.sede if att else ''))})"
    if tipo == "comune":
        return f"solo nel comune di {titolo(v or (cup_http.comune(att.luogo) if att else ''))}"
    if tipo == "provincia":
        return f"in tutta la provincia ({v or (cup_http.provincia(att.luogo) if att else '')})"
    return "ovunque proponga il CUP"


def area_breve(zona, att):
    """Per il riepilogo del controllo: "18 date trovate in Piemonte, 0 a Torino"."""
    z = cup_http.zona_norm(zona)
    if z["tipo"] == "comune":
        return f"a {titolo(z['valore'] or (cup_http.comune(att.luogo) if att else ''))}"
    if z["tipo"] == "comuni":
        return f"a {nomi_comuni(z['valore'])}" if z["valore"] else ""
    if z["tipo"] == "sedi":
        return f"in {quante_sedi(z['valore'])}" if z["valore"] else ""
    if z["tipo"] == "provincia":
        return f"in provincia ({z['valore'] or (cup_http.provincia(att.luogo) if att else '')})"
    return ""


def maschera(s, visibili=4):
    return s[:3] + "•" * max(0, len(s) - 3 - visibili) + s[-visibili:] if s else "-"


# parte locale senza punti all'inizio o alla fine; etichette del dominio senza "-" all'inizio o alla fine
_ETICHETTA = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
EMAIL_RE = re.compile(r"^[a-z0-9_%+-](?:[a-z0-9._%+-]{0,62}[a-z0-9_%+-])?@(?:" + _ETICHETTA + r"\.)+[a-z]{2,24}$")
CELLULARE_MAX = 30  # caratteri scritti al massimo per un cellulare, spazi e prefisso compresi
CELLULARE_RE = re.compile(r"^3\d{8,9}$")  # cellulare italiano, senza prefisso
CONTATTI = ("email", "cellulare")  # facoltativi, per ricetta: il bot li scrive nel Riepilogo del portale


def norm_email(testo):
    """L'email scritta dall'utente, in minuscolo (gli spazi intorno si tolgono, quelli dentro no); None se non
    sembra un'email (al massimo 100 caratteri)."""
    email = str(testo).strip().lower()
    return email if len(email) <= 100 and EMAIL_RE.match(email) and ".." not in email else None


def norm_cellulare(testo):
    """Il cellulare senza spazi, punti, trattini, parentesi e prefisso +39/0039; None se non e' un cellulare
    italiano (inizia con 3, 9 o 10 cifre) o se il testo e' piu' lungo di CELLULARE_MAX."""
    testo = str(testo).strip()
    if len(testo) > CELLULARE_MAX:
        return None
    n = re.sub(r"^(?:\+39|0039)", "", re.sub(r"[\s.()-]", "", testo))
    return n if CELLULARE_RE.match(n) else None


def maschera_email(email):
    """"mario.rossi@gmail.com" -> "m***@gmail.com" ("a@x.it" -> "*@x.it"): mai l'email intera in chat, nella
    Mini App o nei log."""
    nome, _, dominio = (email or "").partition("@")
    if not dominio:
        return "-"
    return f"*@{dominio}" if len(nome) == 1 else f"{nome[:1]}***@{dominio}"


def maschera_cellulare(n):
    """"3331234567" -> "*** *** 4567": solo le ultime 4 cifre."""
    return f"*** *** {n[-4:]}" if n else "-"


def contatti_di(p):
    """{"email", "cellulare"} della ricetta, solo quelli che ci sono."""
    return {k: p[k] for k in CONTATTI if p.get(k)}


def descr_contatti(c):
    """I contatti mascherati in una riga: "m***@gmail.com · *** *** 4567" ("nessuno" se non ce ne sono)."""
    pezzi = ([maschera_email(c["email"])] if c.get("email") else []) + \
        ([maschera_cellulare(c["cellulare"])] if c.get("cellulare") else [])
    return " · ".join(pezzi) or "nessuno"


def contatti_da_altra(pratiche, pid):
    """I contatti dell'ultima altra ricetta della chat che ne ha (per "Usa gli stessi contatti"), o {}."""
    return next((contatti_di(x) for x in reversed(pratiche) if x["id"] != pid and contatti_di(x)), {})


def riga_contatti_inviati(contatti, inviati):
    """Dopo una prenotazione: a chi il CUP manda conferma e SMS. inviati: cup_http.CONTATTI (mai i valori)."""
    if inviati.get("rifiutati"):  # solo quelli che erano partiti
        quali = [x for x, k in (("l'email", "email"), ("il cellulare", "cellulare")) if inviati.get(k)]
        return (f"Il portale non ha accettato {' e '.join(quali) or 'i contatti'}: ho confermato senza, con i "
                "recapiti che aveva gia'. Controllali con /contatti.")
    pezzi = ([f"la conferma a {maschera_email(contatti['email'])}"] if inviati.get("email") and contatti.get("email")
             else []) + ([f"gli SMS al {maschera_cellulare(contatti['cellulare'])}"]
                         if inviati.get("cellulare") and contatti.get("cellulare") else [])
    return f"Il CUP mandera' {' e '.join(pezzi)}." if pezzi else ""


class Bot:
    def __init__(self, store, token, admin=None, max_utenti=30, intervallo=45, distanza=20, prova=False, contatto="",
                 admin_intervallo=None, max_pratiche=0, webapp_url=""):
        global UID_KEY
        UID_KEY = store.hkey
        self.store, self.admin, self.token, self.contatto = store, str(admin or ""), token, contatto
        self.api = f"https://api.telegram.org/bot{token}/"
        self.max_utenti, self.max_pratiche = max_utenti, max_pratiche
        self.intervallo = max(MIN_INTERVALLO, intervallo)
        # ogni controllo blocca una data: l'intervallo breve vale solo per chi gestisce il bot, non per tutti
        self.admin_intervallo = max(MIN_INTERVALLO_ADMIN, admin_intervallo or self.intervallo)
        self.distanza, self.prova = distanza, prova
        self.ricerche_fallite = {}  # chat_id -> [timestamp]
        self.ricerche_app = {}      # chat_id -> [timestamp]: tutte le ricerche chieste dalla Mini App
        self.cancellate = {}        # chat_id -> ora in cui ha cancellato tutti i dati (ricerche piu' vecchie: scartate)
        self.ultimo_msg = {}        # chat_id -> timestamp
        self.ultima_pulizia = 0.0
        self.offerte = {}   # id pratica -> {"token", "ts", "sessione", "slots"}: in memoria, come le sessioni del portale
        self.ultimo_portale = 0.0
        self.offset = None
        self.webapp_url = webapp_url
        self.coda = queue.Queue(maxsize=200)  # azioni chieste dalla Mini App: le esegue questo thread
        self.risultati = {}  # esiti delle ricerche chieste dalla Mini App: token -> {"chat", "ts", "pid" | "errore"}
        self.sessioni = {}   # id pratica -> {"ts", "sessione", "slots"}: l'ultimo controllo, per prenotare una data vista
        self.metriche = collections.deque(maxlen=5000)  # (ora, secondi, riuscita, lenta, timeout) di ogni sessione
        self.pazienza = {}  # id pratica -> secondi: dopo un timeout la sua ricerca aspetta di piu', fino al successo
        self.date_mostrate = {}  # id pratica -> {"token", "ts", "chiavi", "att"}: le date con Prenota in chat
        self._attesa = (0.0, ATTESA_BASE)  # (quando e' stata calcolata, secondi): ricalcolata ogni 10 minuti
        self._attese = (0.0, {})  # (quando, {passo: secondi}): l'attesa di ogni passo, ricalcolata ogni 10 minuti
        # sorveglianza del portale e del ciclo (in memoria: un avviso all'amministratore per episodio)
        self.ultimo_ok = time.time()  # ultima sessione riuscita sul portale (all'avvio: l'avvio)
        self.primo_ko = None  # prima sessione fallita dopo l'ultima riuscita
        self.ko_di_fila = 0
        self.guasto = None  # inizio del guasto gia' segnalato
        self.ok_vista = False  # da quando e' partito il bot, una sessione e' riuscita
        self.battito = time.time()  # ultimo giro del ciclo principale (lo guarda la Mini App, da un altro thread)
        self.cambiato = {}  # passo -> sessioni di fila in cui il bot non ha riconosciuto la pagina (cup_http.Cambiato)
        self.rapporti_giu = {}  # pagina non disponibile -> rapporto dell'ultimo controllo fallito
        self.riuscite_dopo_sospensione = {}  # passo -> sessioni che l'hanno superato da quando ha sospeso l'auto
        self.segnalazioni_pausa = 0.0  # epoch prima del quale non si riprova a mandare segnalazioni
        self.sospensione_detta = set()  # (id pratica, sospensione): l'utente sa gia' che l'automatico e' sospeso
        self.versione = impronte.versione_bot(os.path.dirname(os.path.abspath(__file__)))

    def piena(self, n):
        """Una chat con n ricette puo' aggiungerne un'altra? Con max_pratiche 0 sempre."""
        return bool(self.max_pratiche) and n >= self.max_pratiche

    # --- Telegram -----------------------------------------------------------------------
    def redact(self, e):
        return str(e).replace(self.token, "***")

    def tg(self, method, attesa_tg=40, files=None, **data):
        """files: {"document": (nome, bytes, tipo)} per mandare un file (multipart al posto del JSON)."""
        try:
            if files:  # nel multipart i campi annidati (reply_markup) vanno in JSON
                campi = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in data.items()}
                r = requests.post(self.api + method, data=campi, files=files, timeout=attesa_tg).json()
            else:
                r = requests.post(self.api + method, json=data, timeout=attesa_tg).json()
        except (requests.RequestException, ValueError) as e:
            log.warning("Telegram %s fallito: %s", method, self.redact(e))
            return {}
        # l'utente ha bloccato il bot o cancellato l'account: i suoi dati non servono piu'
        if r.get("error_code") == 403 and data.get("chat_id") and str(data["chat_id"]) != self.admin:
            self.dimentica(data["chat_id"], "bot bloccato")
        return r

    def dimentica(self, chat_id, motivo):
        pratiche = self.store.della_chat(chat_id)
        if pratiche:
            for p in pratiche:
                self.scarta(p["id"])
            self.store.delete_chat(chat_id)
            log.info("utente %s cancellato: %s", uid(chat_id), motivo)

    def send(self, chat_id, text, buttons=None):
        data = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}  # niente anteprime di Maps
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        return bool(self.tg("sendMessage", **data).get("ok"))

    def alert_admin(self, text, rapporto="", nome_file="rapporto", icona="⚙️"):
        """Solo testo generico: mai dati degli utenti ne' testo di eccezioni. rapporto: il file da allegare,
        con cio' che serve per correggere il bot (gia' senza dati personali). True se e' arrivato tutto; se
        Telegram non risponde, False e niente ripiego (si riprova piu' tardi). Se Telegram rifiuta il file, il
        solo testo con una nota: un file rifiutato non passerebbe nemmeno dopo."""
        if not self.admin:
            return False
        if not rapporto:
            return self.send(self.admin, f"{icona} {text}")
        r = self.tg("sendDocument", chat_id=self.admin, caption=f"{icona} {text}"[:1000],
                    files={"document": (f"{nome_file}-{adesso():%Y%m%d-%H%M}.txt", rapporto.encode(), "text/plain")})
        if r.get("ok"):
            return True
        if not r:  # nessuna risposta: Telegram irraggiungibile
            return False
        log.warning("Telegram ha rifiutato il rapporto: %s", r.get("error_code"))
        return self.send(self.admin, f"{icona} {text}\n\n(Il rapporto non e' partito: Telegram l'ha rifiutato.)")

    def segnala_errore(self, e, contesto, testo, sessione=False, chi=None):
        """Un errore imprevisto: va all'amministratore (dal ciclo, manda_segnalazioni) con lo stack e, se e'
        successo in una sessione sul portale (sessione=True), il suo diario. testo e' uguale per tutti gli utenti
        (lo stesso errore non si ripete per ognuno): chi lo ha incontrato va nel rapporto. Non fa mai fallire chi
        lo chiama."""
        if not self.admin:
            return  # nessuno lo leggerebbe: resta nel log
        rapporto = ""
        try:
            diario, richieste = (list(cup_http.DIARIO), list(cup_http.RICHIESTE)) if sessione else ((), ())
            rapporto = impronte.rapporto_errore(e, contesto + (f" (utente {chi})" if chi else ""), diario, richieste,
                                                self.versione)
            self.store.cambio_portale(time.time(), "bot", "errore", testo, rapporto)
        except Exception as e2:  # il database non risponde: almeno il messaggio
            log.warning("segnalazione non salvata: %s", type(e2).__name__)
            try:
                self.alert_admin(testo, rapporto, "errore")
            except Exception:
                pass

    def manda_segnalazioni(self, ora=None):
        """Manda all'amministratore le segnalazioni in coda: urgenti, errori e riprese subito (la stessa non prima
        di STESSA_SEGNALAZIONE), i cambi minori in un riepilogo al giorno dopo RIEPILOGO_ORA. Se Telegram non
        risponde si riprova dopo PAUSA_SEGNALAZIONI: il ciclo dei controlli non deve aspettarlo a ogni giro."""
        if not self.admin:
            return
        ora = ora or time.time()
        if ora < self.segnalazioni_pausa:
            return
        coda = self.store.segnalazioni(da_inviare=True, livelli=(impronte.URGENTE, impronte.RIPRESA, "errore"),
                                       limite=SEGNALAZIONI_GIRO * 4)
        recenti = {(s["origine"], s["testo"]) for s in self.store.segnalazioni(limite=200, senza_rapporto=True)
                   if s["inviata"] and ora - s["inviata"] < STESSA_SEGNALAZIONE} if coda else set()
        inviate = 0
        for s in coda:
            if inviate >= SEGNALAZIONI_GIRO:
                break
            if (s["origine"], s["testo"]) not in recenti:
                urgente, ripresa = s["livello"] == impronte.URGENTE, s["livello"] == impronte.RIPRESA
                testo = f"Portale CUP cambiato ({s['origine']}): {s['testo']}" if urgente else s["testo"]
                if urgente and self.auto_sospeso():
                    testo += "\n\nHo sospeso le prenotazioni automatiche: /automatico per vedere e riattivarle."
                if s["origine"] == "app":
                    testo = "Segnalazione dall'app desktop: " + testo
                icona = "🚨" if urgente else "✅" if ripresa else "⚙️"
                if not self.alert_admin(testo, s["rapporto"], "cambio" if urgente else "errore", icona):
                    self.segnalazioni_pausa = ora + PAUSA_SEGNALAZIONI  # si riprova dopo, nell'ordine
                    return
                recenti.add((s["origine"], s["testo"]))
                inviate += 1
            self.store.segna_inviate([s["id"]], ora)
        oggi = orario(ora)
        if oggi.hour < RIEPILOGO_ORA or self.store.valore("riepilogo_cambi") == f"{oggi:%Y-%m-%d}":
            return
        info = self.store.segnalazioni(da_inviare=True, livelli=(impronte.INFO,), limite=200)
        if info:
            righe = [f"• {s['origine']}: {s['testo']}" for s in info]
            testo = (f"Riepilogo dei cambi minori del portale CUP ({len(info)}):\n" + "\n".join(righe[:20]) +
                     (f"\n... e altri {len(righe) - 20}" if len(righe) > 20 else ""))
            rapporto = "\n\n".join(f"===== {orario(s['ts']):%d/%m %H:%M} =====\n{s['rapporto']}" for s in info)
            if not self.alert_admin(testo, rapporto, "cambi", "ℹ️"):
                self.segnalazioni_pausa = ora + PAUSA_SEGNALAZIONI
                return
            self.store.segna_inviate([s["id"] for s in info], ora)
        self.store.imposta("riepilogo_cambi", f"{oggi:%Y-%m-%d}")

    def comando_automatico(self, chat, testo):
        """/automatico: stato delle prenotazioni automatiche; "/automatico si" le riattiva, "no" le sospende."""
        arg = (testo.split()[1:] or [""])[0].lower()
        if arg in ("si", "sì", "on", "riattiva"):
            impronte.riattiva_tutto(self.store)
            log.info("conferma automatica riattivata dall'amministratore")
            self.send(chat, "✅ Prenotazioni automatiche riattivate.")
        elif arg in ("no", "off", "sospendi"):
            impronte.sospendi(self.store, time.time(), "amministratore", "sospese a mano", riprende=False)
            log.info("conferma automatica sospesa dall'amministratore")
            self.send(chat, "⏸ Prenotazioni automatiche sospese per tutti. /automatico si per riattivarle.")
        else:
            c = impronte.cause(self.store)
            if c:
                righe = [f"• dal {orario(ts):%d/%m alle %H:%M}, {origine}: {testo}" +
                         ("" if riprende else " (aspetta te)") for origine, (ts, testo, riprende) in c.items()]
                self.send(chat, "⏸ Prenotazioni automatiche sospese.\n" + "\n".join(righe) +
                          "\n\nQuelle senza \"(aspetta te)\" ripartono da sole quando il portale torna come prima. "
                          "/automatico si per riattivarle subito.")
            else:
                self.send(chat, "✅ Prenotazioni automatiche attive. /automatico no per sospenderle per tutti.")

    def auto_sospeso(self):
        """Il motivo della sospensione delle prenotazioni automatiche (per tutti), o None. Senza amministratore non
        c'e' sospensione: nessuno la vedrebbe ne' la toglierebbe. Se non si legge, per prudenza si e' sospesi."""
        if not self.admin:
            return None
        try:
            return self.store.valore("auto_sospeso")
        except Exception:
            return "0 database: stato della sospensione non leggibile"

    def osserva_pagine(self, errore):
        """Dopo ogni sessione sul portale: impronte delle sue pagine e conto, per passo, delle pagine non
        riconosciute di fila. Un passo superato (pagina letta, e la sessione e' andata oltre o e' finita bene)
        azzera il suo conto e conta per la ripresa delle prenotazioni automatiche sospese per quel passo."""
        schema = ""
        passo_ko = cup_http.PASSO if isinstance(errore, cup_http.Cambiato) else None
        # una pagina d'ingresso senza modulo, in lettura: disservizio finche' non dura (durante una prenotazione
        # invece vale come ogni pagina non riconosciuta)
        giu = errore.pagina if isinstance(errore, cup_http.NonDisponibile) and passo_ko not in PASSI_PRENOTAZIONE else None
        try:
            pagine = list(cup_http.PAGINE)
            for passo, origine, testo, cookie, server in pagine:
                chiave = f"sessione/{passo}:{impronte.nome(origine, True)}"
                for livello, _ in impronte.osserva(self.store, chiave, testo, cookie, server):
                    if livello == impronte.DEGRADATA:
                        self.avvisa_utenti_disservizio("mostra pagine incomplete", incompleta=True)
                    elif livello in (impronte.RECUPERATA, impronte.ACCETTATA):
                        self.avvisa_utenti_ripresa(muto=livello == impronte.ACCETTATA)
            if passo_ko and pagine:
                schema = impronte.scheletro(pagine[-1][2], pubblica=False)
        except Exception as e:
            log.warning("impronte: errore imprevisto %s", type(e).__name__)
        finally:
            cup_http.PAGINE.clear()  # contengono dati personali: non restano oltre la sessione
        for pagina in set(cup_http.LETTE) - {giu}:
            self.pagina_tornata(pagina)
        if errore is None or passo_ko:  # un errore di rete non dice nulla sulle pagine
            superati = {r[1] for r in cup_http.RICHIESTE if r[3] == "ok"} - {passo_ko}
            for passo in superati:
                self.cambiato.pop(passo, None)
            self.riprendi_passi(superati)
        if not passo_ko:
            return
        if giu:
            self.cambiato.pop(passo_ko, None)  # interrompe la serie di pagine sconosciute "di fila"
            self.pagina_giu(giu, passo_ko, errore, schema)
            return
        self.cambiato[passo_ko] = self.cambiato.get(passo_ko, 0) + 1
        antibot = isinstance(errore, cup_http.Antibot)
        # una verifica antibot o una pagina sconosciuta in prenotazione si segnalano alla prima; per il resto serve
        # che si ripeta
        di_fila = 1 if antibot or passo_ko in PASSI_PRENOTAZIONE else impronte.CAMBIATO_DI_FILA
        log.warning("portale: pagina non riconosciuta al passo %s (%d di fila)", passo_ko, self.cambiato[passo_ko])
        gia = impronte.cause(self.store).get(f"sessione/{passo_ko}")
        # una volta per serie; un antibot dopo pagine sconosciute gia' segnalate si dice lo stesso
        if self.cambiato[passo_ko] != di_fila and not (antibot and self.admin and (not gia or gia[2])
                                                       and self.cambiato[passo_ko] > di_fila):
            return
        try:
            testo = (f"il portale chiede una verifica antibot (passo {passo_ko})" if antibot else
                     f"il bot non riconosce piu' la pagina al passo {passo_ko}")
            rapporto = self.rapporto_pagina(f"Pagina non riconosciuta {di_fila} volte di fila al passo {passo_ko}",
                                            errore, schema)
            self.store.cambio_portale(time.time(), f"sessione/{passo_ko}", impronte.URGENTE, testo, rapporto)
            # un captcha aspetta l'amministratore; una pagina non riconosciuta riprende da sola (riprendi_passi)
            if self.admin:
                impronte.sospendi(self.store, time.time(), f"sessione/{passo_ko}", testo, riprende=not antibot)
        except Exception as e:
            log.warning("segnalazione non salvata: %s", type(e).__name__)

    def rapporto_pagina(self, titolo_rapporto, errore, schema):
        """Il rapporto per l'amministratore su una pagina del portale: niente testo libero ne' dati personali."""
        # del messaggio solo la parte fissa scritta dal bot e, se c'e', la struttura della pagina
        fisso, _, resto = str(errore).partition(": ")
        struttura = resto if impronte.diario_sicuro([f"dopo la ricerca: {resto}, carrello 0"])[0].startswith(
            "dopo la ricerca: sezioni") else ""
        return "\n".join([
            titolo_rapporto,
            f"Versione del bot: {self.versione or '?'}",
            f"Errore: {type(errore).__name__}: {impronte.pulisci(fisso)[:300]}" + (f": {struttura}" if struttura else ""),
            "", "== Stack ==", impronte.stack(errore), "",
            "== Diario della sessione (solo righe strutturali) ==", *impronte.diario_sicuro(cup_http.DIARIO), "",
            "== Schema dell'ultima pagina (solo nomi, mai valori) ==", schema or "(nessuna pagina)", "",
            "== Richieste al portale (passo, secondi, esito, codice) ==",
            *impronte.righe_richieste(cup_http.RICHIESTE)])

    # --- pagine d'ingresso non disponibili ----------------------------------------------
    def pagine_giu(self):
        """{pagina: {"da", "ultimo", "n", "detta"}}: sta nel database, un riavvio non azzera i 30 minuti."""
        try:
            return json.loads(self.store.valore("pagine_giu") or "{}")
        except ValueError:
            return {}

    def salva_pagine_giu(self, giu):
        self.store.imposta("pagine_giu", json.dumps(giu) if giu else None)

    def pagina_giu(self, pagina, passo, errore, schema, ora=None):
        """Un controllo in piu' senza il modulo di `pagina`."""
        ora = ora or time.time()
        try:
            giu = self.pagine_giu()
            s = giu.get(pagina)
            if not s or (not s.get("detta") and ora - s["ultimo"] > GIU_VECCHIO):
                s = {"da": ora, "ultimo": ora, "n": 0, "detta": None}
            s.update(ultimo=ora, n=s["n"] + 1)
            giu[pagina] = s
            self.salva_pagine_giu(giu)
            self.rapporti_giu[pagina] = self.rapporto_pagina(
                f"Pagina {pagina} non disponibile (passo {passo})", errore, schema)
            log.warning("portale: pagina %s non disponibile (%d controlli di fila)", pagina, s["n"])
        except Exception as e:
            log.warning("pagina non disponibile non registrata: %s", type(e).__name__)
        self.segnala_pagine_giu(ora)

    def segnala_pagine_giu(self, ora=None):
        """Un disservizio che dura: un avviso all'amministratore e uno a chi ha controlli attivi. Gira anche dal
        ciclo del bot: con gli errori i controlli si diradano, e l'avviso non deve aspettare il prossimo."""
        ora = ora or time.time()
        try:
            giu, cambiato = self.pagine_giu(), False
            for pagina, s in list(giu.items()):
                if ora - s["ultimo"] > GIU_SCADUTO:
                    giu.pop(pagina)
                    cambiato = True
                    self.salva_pagine_giu(giu)
                    if s.get("detta"):
                        self.store.cambio_portale(
                            ora, f"sessione/{pagina}", impronte.RIPRESA,
                            f"nessun controllo della pagina {pagina} da 24 ore: chiudo il guasto senza conferma", "")
                        self.avvisa_utenti_ripresa(muto=True)
                    continue
                if (s.get("detta") or s["n"] < GIU_CONTROLLI or ora - s["da"] < GIU_DOPO
                        or ora - s["ultimo"] > GIU_VECCHIO):
                    continue
                s["detta"] = ora
                cambiato = True
                self.salva_pagine_giu(giu)
                self.store.cambio_portale(
                    ora, f"sessione/{pagina}", "errore",
                    f"La pagina {pagina} del CUP non e' disponibile da {(ora - s['da']) / 60:.0f} minuti "
                    f"({s['n']} controlli falliti): guasto prolungato o cambio del sito",
                    self.rapporti_giu.get(pagina, ""))
                self.avvisa_utenti_disservizio("non mostra una pagina che mi serve", incompleta=True)
            if cambiato:
                self.salva_pagine_giu(giu)
        except Exception as e:
            log.warning("pagine non disponibili non segnalate: %s", type(e).__name__)

    def pagina_tornata(self, pagina):
        try:
            giu = self.pagine_giu()
            s = giu.pop(pagina, None)
            if not s:
                return
            self.salva_pagine_giu(giu)
            self.rapporti_giu.pop(pagina, None)
            if s.get("detta"):
                ora = time.time()
                self.store.cambio_portale(ora, f"sessione/{pagina}", impronte.RIPRESA,
                                          f"la pagina {pagina} del CUP e' di nuovo disponibile "
                                          f"dopo {(ora - s['da']) / 60:.0f} minuti", "")
                self.avvisa_utenti_ripresa()
        except Exception as e:
            log.warning("ritorno di una pagina non registrato: %s", type(e).__name__)

    def riprendi_passi(self, superati):
        """Le sospensioni per una pagina non riconosciuta finiscono da sole dopo CAMBIATO_DI_FILA sessioni che hanno
        superato quel passo (era una manutenzione, o il portale e' tornato come prima)."""
        try:
            for origine in [o for o in impronte.cause(self.store) if o.startswith("sessione/")]:
                passo = origine.split("/", 1)[1]
                if passo not in superati:
                    continue
                self.riuscite_dopo_sospensione[passo] = self.riuscite_dopo_sospensione.get(passo, 0) + 1
                if self.riuscite_dopo_sospensione[passo] >= impronte.CAMBIATO_DI_FILA:
                    self.riuscite_dopo_sospensione.pop(passo)
                    impronte.riprendi(self.store, origine, time.time(),
                                      f"{impronte.CAMBIATO_DI_FILA} sessioni hanno superato di nuovo il passo {passo}")
        except Exception as e:
            log.warning("ripresa delle prenotazioni automatiche: %s", type(e).__name__)

    # --- pratiche -----------------------------------------------------------------------
    def nome(self, p):
        return p.get("nome") or "La mia ricetta"

    def dire(self, p, testo, buttons=None):
        """Messaggio su una pratica: con piu' ricette nella chat porta il nome davanti."""
        if len(self.store.della_chat(p["chat_id"])) > 1:
            testo = f"[{self.nome(p)}] {testo}"
        return self.send(p["chat_id"], testo, buttons)

    def in_registrazione(self, chat):
        return next((p for p in self.store.della_chat(chat) if p["stato"] in REGISTRAZIONE), None)

    def della_chat(self, chat, pid):
        """La pratica solo se appartiene davvero a questa chat."""
        try:
            p = self.store.get(int(pid))
        except (TypeError, ValueError):
            return None
        return p if p and p["chat_id"] == chat else None

    # --- portale: una sessione alla volta, distanziate ---------------------------------
    def attesa(self, pid=None):
        """Secondi di pazienza con il portale ora: imparati dagli ultimi ATTESA_GIORNI giorni, di piu' per
        una ricetta la cui ricerca e' andata in timeout di recente. Solo dal thread del bot."""
        ora = time.time()
        if ora - self._attesa[0] > 600:
            try:
                metriche = self.store.metriche(ora - ATTESA_GIORNI * 86400)[0]
            except Exception as e:
                log.warning("metriche non lette: %s", type(e).__name__)
                metriche = list(self.metriche)
            self._attesa = (ora, attesa_appresa(metriche, ora))
        return max(self._attesa[1], self.pazienza.get(pid, 0))

    def attese_passi(self, pid=None, paziente=False):
        """{passo: secondi} per cup_http.ATTESE. Una ricetta con pazienza extra aspetta almeno quella in ogni
        passo. Una prenotazione aspetta il massimo (LENTO) in tutti i passi tranne la verifica dopo la
        Conferma, che deve stare nei suoi tempi (cup_http.VERIFICA_MAX) e usa quella imparata."""
        ora = time.time()
        if ora - self._attese[0] > 600:
            try:
                righe = self.store.metriche_passi(ora - ATTESA_GIORNI * 86400)
            except Exception as e:
                log.warning("metriche dei passi non lette: %s", type(e).__name__)
                righe = []
            self._attese = (ora, attese_apprese(righe, ora, self.attesa()))
        attese = self._attese[1]
        if paziente:
            return {"verifica": attese.get("verifica") or attese.get("elenco") or self.attesa()}
        extra = self.pazienza.get(pid, 0)
        return {passo: max(v, extra) for passo, v in attese.items()}

    def meno_paziente(self, pid):
        """Dopo un successo la pazienza extra di una ricetta cala piano, e mai sotto 1,5 volte la risposta piu'
        lenta appena misurata (una ricerca sempre lenta non torna a scadere), fino al valore imparato."""
        if pid in self.pazienza:
            meno = min(self.pazienza[pid], max(round(self.pazienza[pid] / 1.25), round(1.5 * cup_http.PIU_LENTA)))
            if meno <= self._attesa[1]:
                self.pazienza.pop(pid)
            else:
                self.pazienza[pid] = meno

    def portale(self, fn, *args, pid=None, paziente=False, **kwargs):
        """Una sessione sul portale. paziente: per le prenotazioni, rare e preziose, tutta l'attesa possibile.
        Una prenotazione parte subito, senza la distanza dalla sessione precedente: la data trovata (spesso
        dal controllo appena finito) va presa prima che la prenda qualcun altro."""
        attesa = self.distanza - (time.time() - self.ultimo_portale)
        if attesa > 0 and not paziente:
            time.sleep(attesa)
        # un solo thread parla col portale: l'attesa vale per questa sessione
        cup_http.LENTO = pazienza = ATTESA_MAX if paziente else self.attesa(pid)
        cup_http.ATTESE = self.attese_passi(pid, paziente)
        cup_http.PIU_LENTA, cup_http.AREA_INCOMPLETA = 0.0, False
        cup_http.DIARIO.clear()
        cup_http.RICHIESTE.clear()
        cup_http.PAGINE.clear()
        cup_http.LETTE.clear()
        self.battito = time.time()
        inizio, riuscita, lenta, scaduta = time.time(), False, 0.0, False
        errore = None
        guasto = False  # errore del portale (rete, codice HTTP, timeout), non della ricetta o della pagina
        try:
            risultato = fn(*args, **kwargs)
            riuscita = True
            if cup_http.AREA_INCOMPLETA:  # date lette solo in parte: come un timeout per la pazienza
                scaduta, lenta = True, pazienza
                if pid is not None and not paziente:
                    self.pazienza[pid] = min(ATTESA_MAX, round(pazienza * 1.5))
            else:
                self.meno_paziente(pid)
            return risultato
        except (cup_http.NonTrovata, cup_http.NonAttiva):
            riuscita = True  # il portale ha risposto: e' la ricetta che non va
            self.meno_paziente(pid)
            raise
        except cup_http.Cambiato as e:
            errore = e
            raise
        except requests.RequestException as e:
            guasto = True
            # il portale c'e' ma e' lento: la prossima volta un po' piu' di pazienza. Se invece non risponde
            # proprio (connessione rifiutata o assente), aspettare di piu' non servirebbe
            if cup_http.tipo_errore(e) == "timeout":  # anche a pagina iniziata (per requests ConnectionError)
                scaduta, lenta = True, pazienza  # quella risposta ci avrebbe messo almeno tanto
                if pid is not None and not paziente:  # una prenotazione aspetta gia' il massimo
                    self.pazienza[pid] = min(ATTESA_MAX, round(pazienza * 1.5))
            raise
        finally:
            self.ultimo_portale = self.battito = time.time()
            self.osserva_pagine(errore if errore is not None or riuscita else "rete")
            if riuscita:
                self.ultimo_ok, self.primo_ko, self.ko_di_fila = self.ultimo_portale, None, 0
                self.ok_vista = True

            elif guasto:  # per la sorveglianza contano solo i guasti del portale, non le risposte applicative
                self.primo_ko, self.ko_di_fila = self.primo_ko or inizio, self.ko_di_fila + 1
            lenta = round(max(lenta, cup_http.PIU_LENTA), 1)
            if cup_http.DIARIO:  # solo conteggi e id di form e pulsanti: per capire i flussi ancora da osservare
                log.info("portale %s %s: %s", f"pratica {pid}" if pid is not None else "ricerca", fn.__name__,
                         " | ".join(impronte.diario_sicuro(cup_http.DIARIO)))
            self.metriche.append((inizio, self.ultimo_portale - inizio, riuscita, lenta, scaduta))
            try:  # sopravvive ai riavvii
                self.store.metrica(inizio, self.ultimo_portale - inizio, riuscita, lenta, scaduta)
                self.store.metrica_passi(list(cup_http.RICHIESTE))
            except Exception as e:
                log.warning("metrica non salvata: %s", type(e).__name__)

    def sorveglia(self, ora=None):
        """Un solo avviso all'amministratore quando il portale fallisce in tutte le sessioni da piu' di
        GUASTO_MIN minuti, o nessuna sessione riesce da GUASTO_MIN minuti mentre ci sono controlli in ritardo;
        poi un avviso quando torna normale. Solo testo generico, mai dati degli utenti."""
        ora = ora or time.time()
        if self.guasto is None:
            fallisce = self.primo_ko is not None and ora - self.primo_ko > GUASTO_MIN * 60
            fermo = ora - self.ultimo_ok > GUASTO_MIN * 60 and bool(self.store.due(ora - RITARDO_GUASTO))
            if fallisce or fermo:
                self.guasto = ora
                log.warning("sorveglianza: portale in difficolta' (%d sessioni fallite di fila)", self.ko_di_fila)
                self.alert_admin(f"Portale CUP: nessuna sessione riuscita da {(ora - self.ultimo_ok) / 60:.0f} minuti"
                                 + (f" ({self.ko_di_fila} fallite di fila)." if self.ko_di_fila else
                                    ", con controlli in ritardo.") +
                                 " Ti riscrivo quando torna normale.")
                self.avvisa_utenti_disservizio("non risponde", ora)
        elif self.ultimo_ok >= self.guasto:
            durata = (self.ultimo_ok - self.guasto) / 60 + GUASTO_MIN
            self.guasto = None
            log.info("sorveglianza: portale di nuovo normale")
            self.alert_admin(f"✅ Portale CUP di nuovo normale: una sessione e' riuscita alle "
                             f"{orario(self.ultimo_ok):%H:%M} (guasto di circa {durata:.0f} minuti).")
            self.avvisa_utenti_ripresa()
        if self.guasto is None and self.ok_vista and self.store.valore("disservizio_utenti"):
            self.avvisa_utenti_ripresa()  # anche dopo un riavvio durante il disservizio

    def chat_con_controlli(self):
        """Le chat che hanno almeno una ricetta con i controlli attivi."""
        return sorted({p["chat_id"] for p in self.store.tutte() if p["stato"] == "attivo"}, key=str)

    def avvisa_utenti_disservizio(self, cosa, ora=None, incompleta=False):
        """Un solo messaggio a chi ha controlli attivi quando il portale va in disservizio: non e' il bot e non e'
        la loro ricetta. Il segno resta nel database (sopravvive ai riavvii) finche' il portale non torna normale.
        Se un disservizio finisce e ne ricomincia un altro entro DISSERVIZIO_PAUSA secondi, il segno si rimette
        ma gli utenti non ricevono altri messaggi (un portale che va e viene non e' una raffica di avvisi)."""
        ora = ora or time.time()
        try:
            if self.store.valore("disservizio_utenti"):
                return
            fine = float(self.store.valore("disservizio_fine") or 0)
            muto = ora - fine < DISSERVIZIO_PAUSA
            self.store.imposta("disservizio_utenti", f"{ora:.0f}" + (" muto" if muto else ""))
            if muto:
                return
            ripiego = "Riprovo da solo, piu' di rado finche' non si riprende." if not incompleta else (
                "Riprovo da solo.")
            testo = (f"⚠️ Alle {orario(ora):%H:%M} del {orario(ora):%d/%m} il portale del CUP {cosa}. "
                     "Non e' un problema del bot e non riguarda la tua ricetta: e' il sito della Regione.\n"
                     f"{ripiego} Le prenotazioni gia' fatte restano come sono. "
                     "Ti scrivo una volta sola quando torna normale.")
            for chat in self.chat_con_controlli():
                self.send(chat, testo)
        except Exception as e:
            log.warning("avviso di disservizio non mandato: %s", type(e).__name__)

    def avvisa_utenti_ripresa(self, muto=False):
        """Il disservizio e' finito (nessun guasto e nessuna pagina ancora incompleta): un messaggio, una volta.
        muto: il segno si toglie senza scrivere (pagina incompleta accettata come il portale e' adesso)."""
        try:
            if self.guasto is not None or impronte.incomplete(self.store) or any(
                    s.get("detta") for s in self.pagine_giu().values()):
                return
            da = self.store.valore("disservizio_utenti")
            if not da:
                return
            ora = time.time()
            self.store.imposta("disservizio_utenti", None)
            self.store.imposta("disservizio_fine", f"{ora:.0f}")
            if muto or "muto" in da:
                return
            minuti = max(1, round((ora - float(da.split()[0])) / 60))
            durata = f"{minuti // 60} h {minuti % 60} min" if minuti >= 60 else f"{minuti} min"
            testo = (f"✅ Il portale del CUP funziona di nuovo (alle {orario(ora):%H:%M} del {orario(ora):%d/%m}, "
                     f"dopo circa {durata}). Va tutto come prima.")
            for chat in self.chat_con_controlli():
                self.send(chat, testo)
        except Exception as e:
            log.warning("avviso di ripresa non mandato: %s", type(e).__name__)

    # --- controllo periodico ------------------------------------------------------------
    def intervallo_di(self, chat_id):
        return self.admin_intervallo if self.admin and str(chat_id) == self.admin else self.intervallo

    def scarta(self, pid):
        """Offerta aperta e sessione dell'ultimo controllo di una ricetta: via insieme (contengono i dati
        della ricetta e tengono una sessione sul portale)."""
        self.offerte.pop(pid, None)
        self.sessioni.pop(pid, None)
        self.pazienza.pop(pid, None)
        self.date_mostrate.pop(pid, None)

    def salva(self, p, *campi):
        """Scrive solo i campi indicati sopra la versione attuale nel database: un controllo lungo non
        cancella le modifiche fatte nel frattempo dalla Mini App (zona, automatica, pausa...)."""
        nuovi = {k: p[k] for k in campi if k in p}
        tolti = [k for k in campi if k not in p]

        def applica(fresca):
            fresca.update(nuovi)
            for k in tolti:
                fresca.pop(k, None)
        aggiornata = self.store.modifica(p["id"], applica)
        if aggiornata:
            p.clear()
            p.update(aggiornata)
        return aggiornata

    def fissa_prima(self, p):
        """Scrive p["prima"] la prima volta che c'e' una prenotazione: poi non cambia piu'. Decide sulla ricetta
        riletta dal database (la Mini App puo' averla sostituita nel frattempo) e in p copia solo "prima"."""
        if p.get("prima") or not prima_di(p):
            return

        def fissa(f):
            prima = None if f.get("prima") else prima_di(f)
            if prima:
                f["prima"] = prima
        fresca = self.store.modifica(p["id"], fissa)
        if fresca and "prima" in fresca:
            p["prima"] = fresca["prima"]

    def offerta_valida(self, pid):
        o = self.offerte.get(pid)
        return bool(o) and time.time() - o["ts"] <= TTL_OFFERTA

    def sessione_viva_stesso_cf(self, p):
        """Un'altra ricetta dello stesso codice fiscale ha una sessione sul portale ancora valida (un'offerta aperta
        o l'ultimo controllo, da cui l'utente puo' ancora scegliere una data): le date che tiene bloccate le libera
        una sessione nuova per lo stesso paziente, cioe' un altro controllo. Per questo i controlli di un codice
        fiscale vanno uno alla volta: la prossima ricetta aspetta che l'altra sessione scada (TTL_OFFERTA)."""
        ora = time.time()
        vive = {pid for pid, o in self.offerte.items() if ora - o["ts"] <= TTL_OFFERTA}
        vive |= {pid for pid, s in self.sessioni.items() if ora - s["ts"] <= TTL_OFFERTA}
        for pid in vive:
            if pid != p["id"]:
                altra = self.store.get(pid)
                if altra and altra.get("cf") == p.get("cf"):
                    return True
        return False

    def errore_controllo(self, p, e, manuale, *campi):
        chat = p["chat_id"]
        if not isinstance(e, (cup_http.CupError, requests.RequestException)):
            log.error("controllo %s: errore imprevisto %s\n%s", uid(chat), type(e).__name__,
                      "".join(traceback.format_tb(e.__traceback__)))
            self.segnala_errore(e, "controllo di una ricetta",
                                f"Errore imprevisto nel controllo di una ricetta: {type(e).__name__}", sessione=True,
                                chi=uid(chat))
        p["errori"] = p.get("errori", 0) + 1
        p["ultimo"] = {"ts": time.time(), "testo": f"errore: {cup_http.descrivi(e)}"}
        p["riassunto"] = {**(p.get("riassunto") or {}), "ts": time.time(), "errore": True}
        # errori di fila: controlli sempre piu' radi (fino a MAX_RALLENTA), per non insistere su un portale
        # in difficolta' e riprovare quando e' piu' probabile che risponda. Al primo successo, ritmo normale
        iv = self.intervallo_di(chat)
        rallenta = min(max(MAX_RALLENTA, iv), iv * 2 ** min(p["errori"] - 1, 10))
        dopo = time.time() + rallenta * 60 * random.uniform(0.9, 1.1)
        def rallenta_(f):
            if f.get("errori", 0) == 0 and (f.get("prossimo") or 0) <= time.time():
                return  # ripresa dalla Mini App durante il controllo: vale la sua scelta
            f["prossimo"] = max(f.get("prossimo") or 0, dopo)
        self.store.modifica(p["id"], rallenta_)
        self.salva(p, "errori", "ultimo", "riassunto", *campi)  # rilegge anche prossimo
        self.aggiorna_pannello(chat)
        log.info("controllo %s/%s: errore %d: %s (prossimo tra %d min)", uid(chat), p["id"],
                 p["errori"], type(e).__name__, (p.get("prossimo", dopo) - time.time()) / 60)
        if manuale or (p["errori"] in AVVISA_ERRORI and not self.store.valore("disservizio_utenti")):
            if cup_http.tipo_errore(e) == "timeout":
                motivo = "il portale CUP e' lento e non risponde in tempo"
            elif isinstance(e, requests.RequestException) and cup_http.sovraccarico(e):
                motivo = "il portale CUP e' sovraccarico e non risponde"
            elif isinstance(e, requests.RequestException):
                motivo = "il portale CUP ha dato una risposta inattesa"
            else:
                motivo = str(e)
            quando = f"{orario(p.get('prossimo', dopo)):%H:%M}"
            if manuale:
                coda = ""
            elif "assenze" in campi:
                coda = f" Il prossimo controllo verso le {quando}."
            else:
                coda = (f" (da {p['errori']} controlli di fila). Riprovo da solo, piu' di rado finche' non si "
                        f"riprende: il prossimo controllo verso le {quando}.")
            self.dire(p, f"⚠️ {motivo[0].upper()}{motivo[1:]}{coda}")
        return None

    def archivia_passata(self, p):
        """Appuntamento finito: il portale non ne mostra altri futuri: via la ricetta e un avviso con data, ora e luogo."""
        att = attuale_di(p)
        self.scarta(p["id"])
        self.store.delete(p["id"])
        log.info("pratica %s/%s archiviata: appuntamento passato", uid(p["chat_id"]), p["id"])
        self.dire(p, f"✅ L'appuntamento di {self.nome(p)} ({fmt(att.quando)} – {titolo(att.luogo.sede)}, "
                     f"{indirizzo(att.luogo)}) e' passato: ho archiviato la ricetta e i suoi controlli.\n"
                     "Per seguirne un'altra: /aggiungi.")
        self.aggiorna_pannello(p["chat_id"])

    def segui_prossimo(self, p, att):
        """L'appuntamento seguito e' passato ma la ricetta ne ha un altro futuro (un ciclo di sedute, un'altra
        prestazione): da qui si segue quello. Offerte e scelte di prima riguardavano l'appuntamento passato."""
        vecchio, auto = attuale_di(p), bool(p.get("auto"))
        p["attuale"] = pren_to_dict(att)
        p.update(notificati={}, ignorati=[], tentati_auto=[], auto=None, prima=prima_con({}, p["attuale"]))
        for k in ("auto_sospesa", "ics", "assenze", "non_trovata"):
            p.pop(k, None)
        self.scarta(p["id"])
        self.salva(p, "attuale", "notificati", "ignorati", "tentati_auto", "auto", "prima", "auto_sospesa", "ics", "assenze",
                   "non_trovata")
        log.info("pratica %s/%s: appuntamento passato, seguo il prossimo", uid(p["chat_id"]), p["id"])
        self.dire(p, f"L'appuntamento del {fmt(vecchio.quando)} è passato. " +
                  descrivi_prenotazione(att, "La ricetta ne ha un altro e ora seguo questo") +
                  ("\n\nHo spento la conferma automatica: se vuoi, riattivala con /auto." if auto else "") +
                  ("\n\nI controlli restano in pausa: ▶️ Riprendi per farli ripartire." if p["stato"] == "pausa" else ""))
        self.aggiorna_pannello(p["chat_id"])

    def verifica_passata(self, p):
        """Ricetta in pausa con l'appuntamento passato: si rilegge l'elenco (senza aprire "Sposta") e si archivia solo
        se non ce ne sono di futuri. Nel dubbio resta: si riprova alla prossima pulizia."""
        if self.sessione_viva_stesso_cf(p):
            return  # una sessione nuova libererebbe la data offerta per l'altra ricetta
        try:
            att = self.portale(cup_http.cerca, p["cf"], p["nre"], pid=p["id"])
        except cup_http.NonAttiva:  # erogata o disdetta: nessuna prenotazione attiva
            return self.archivia_passata(p)
        except cup_http.NonTrovata:  # il portale a volte lo dice per errore
            p["assenze"] = p.get("assenze", 0) + 1
            if p["assenze"] >= ASSENZE_PAUSA:
                return self.archivia_passata(p)
            return self.salva(p, "assenze")
        if att.quando >= adesso():
            self.segui_prossimo(p, att)
        else:
            self.archivia_passata(p)

    def senza_sposta(self, p, res, manuale, disservizio):
        """La prenotazione si legge ma sulla sua riga manca "Sposta": si aggiorna la prenotazione, niente date.
        L'utente lo sa una volta (non di nuovo prima di AVVISO_SPOSTA, anche se va e viene), l'amministratore
        riceve la struttura dell'elenco."""
        chat, att, ora = p["chat_id"], res["attuale"], time.time()
        self.scarta(p["id"])  # non ci sono date da prenotare
        if p.get("errori", 0) >= AVVISA_ERRORI[0] and not (disservizio or self.store.valore("disservizio_utenti")):
            self.dire(p, f"✅ Il portale CUP risponde di nuovo: torno a controllare ogni "
                         f"{self.intervallo_di(chat)} minuti.")
        ripresa = bool(p.get("errori"))
        if ripresa:
            p["prossimo"] = min(p.get("prossimo") or float("inf"), ora + self.intervallo_di(chat) * 60)
        avvisa = not p.get("senza_sposta") and ora - (p.get("senza_sposta_avviso") or 0) >= AVVISO_SPOSTA
        p.pop("assenze", None)
        p.update(errori=0, attuale=pren_to_dict(att), senza_sposta=True, viste=[],
                 ultimo={"ts": ora, "testo": f"{descrivi_prenotazione(att)}\n\nNon trovo il pulsante «Sposta "
                                             "appuntamento»: non posso cercare date."},
                 riassunto={"ts": ora, "senza_sposta": True, "viste": 0, "area": 0, "migliori": 0,
                            "estesa": False, "prima_area": ""})
        if avvisa:
            p["senza_sposta_avviso"] = ora
        self.salva(p, "errori", "assenze", "attuale", "ultimo", "riassunto", "viste", "senza_sposta",
                   "senza_sposta_avviso",
                   *(("prossimo",) if ripresa else ()))
        self.fissa_prima(p)
        self.chiudi_incerta(p, att)
        self.chiudi_disdetta_incerta(p, att)
        self.aggiorna_note(p, att, res.get("note"))
        log.info("controllo %s/%s: %s", uid(chat), p["id"], res["senza_sposta"])
        if avvisa or manuale:
            self.dire(p, f"⚠️ Ho letto la prenotazione, ma non trovo il pulsante «Sposta appuntamento», quindi per "
                         f"ora non posso cercare date prima.\n\n{descrivi_prenotazione(att)}\n\nPuoi guardare sul "
                         "sito del CUP (Recupera Prenotazioni) se il pulsante c'e': basta guardare, senza premerlo "
                         "(premerlo blocca una data). Continuo a controllare.")
        if avvisa and self.admin:
            nostro = re.search(r"pulsanti \[[^\]]*sposta", res["senza_sposta"], re.I)
            testo = "Pulsante «Sposta» non trovato su una prenotazione" + (
                ": nell'elenco c'e' un pulsante Sposta che il bot non associa alla riga (possibile errore del bot)"
                if nostro else ": nell'elenco non vedo pulsanti Sposta")
            rapporto = "\n".join([testo, f"Versione del bot: {self.versione or '?'}", "",
                                  *impronte.diario_sicuro([res["senza_sposta"]])])
            try:
                self.store.cambio_portale(ora, "bot/sposta", "errore", testo, rapporto)
            except Exception as e:
                log.warning("segnalazione non salvata: %s", type(e).__name__)
        self.aggiorna_pannello(chat)

    def controlla(self, p, manuale=False):
        chat = p["chat_id"]
        nuova = da_prenotare(p)
        disservizio = self.store.valore("disservizio_utenti")  # prima della sessione, che puo' chiuderlo
        try:
            if nuova:
                try:
                    res = self.portale(cup_http.check_nuova, p["cf"], p["nre"], zona_di(p), pid=p["id"])
                except cup_http.GiaPrenotata:
                    # prenotata fuori dal bot (a mano, al telefono...): da qui si anticipa quella. Se non si
                    # riesce a leggerla, l'errore segue la strada degli errori normali (contati, avvisi radi)
                    self.diventa_prenotata(p)
                    return None
            else:
                res = self.portale(cup_http.check, p["cf"], p["nre"], zona_di(p), pid=p["id"])
        except (cup_http.NonTrovata, cup_http.NonAttiva) as e:
            forse_sbaglia = isinstance(e, cup_http.NonTrovata) and p.get("assenze", 0) + 1 < ASSENZE_PAUSA
            if passata(p) and not forse_sbaglia:  # finito, e il portale non mostra altre prenotazioni attive
                self.archivia_passata(p)
                return None
            if nuova and not forse_sbaglia:
                p.pop("assenze", None)
                p.update(stato="pausa", pausa_da=time.time(), libera=True)
                self.salva(p, "stato", "pausa_da", "libera", "assenze")
                self.aggiorna_pannello(chat)
                motivo = f"Il portale non accetta piu' questa ricetta ({e}): forse e' scaduta o e' gia' stata usata."
                self.dire(p, f"{motivo} Ho sospeso i controlli.\n/modifica per un'altra ricetta, /riprendi per "
                             "riprovare, /cancella per eliminarla.")
                return None
            definitiva = isinstance(e, cup_http.NonTrovata) and p.get("assenze", 0) + 1 >= ASSENZE_PAUSA
            if p.get("disdetta_incerta") and (definitiva or (isinstance(e, cup_http.NonAttiva) and e.solo_disdette())):
                # la disdetta di prima risulta partita: la ricetta torna da prenotare, come dopo una disdetta riuscita
                p.pop("assenze", None)
                togli = self.dopo_disdetta(p, attuale_di(p))
                self.dire(p, "✅ Verificato: la disdetta di prima è andata a buon fine. I controlli di questa ricetta "
                             "sono in pausa. Per prenotare di nuovo: ▶️ Riprendi." + togli)
                self.aggiorna_pannello(chat)
                return None
            if forse_sbaglia:
                # il portale ha risposto "nessun record" per prenotazioni che esistevano, e ha rifiutato per una
                # notte una ricetta mai prenotata che era valida: si riprova a controlli radi e si sospende solo
                # se lo ripete ASSENZE_PAUSA volte di fila
                p["assenze"] = p.get("assenze", 0) + 1
                dubbia = cup_http.CupError(f"il portale dice «{e}» per questa ricetta, ma a volte sbaglia: "
                                           f"non sospendo, riprovo piu' tardi ({p['assenze']}/{ASSENZE_PAUSA - 1})")
                return self.errore_controllo(p, dubbia, manuale, "assenze")
            p.pop("assenze", None)
            p.update(stato="pausa", pausa_da=time.time(), libera=True, non_trovata=True)
            self.salva(p, "stato", "pausa_da", "libera", "assenze", "non_trovata")
            self.aggiorna_pannello(chat)
            self.dire(p, f"Non trovo piu' una prenotazione attiva per questa ricetta ({e}): forse e' stata "
                         "disdetta, spostata altrove o gia' effettuata. Ho sospeso i controlli.\n"
                         "/modifica per un'altra ricetta, /riprendi per riprovare, /cancella per eliminarla.")
            return None
        except Exception as e:
            return self.errore_controllo(p, e, manuale)

        if nuova:  # nessuna prenotazione: il riferimento resta la data lontanissima, con la prestazione letta
            p["attuale"] = {**senza_prenotazione(""), **(p.get("attuale") or {}), "quando": SENZA_DATA.isoformat()}
            if res.get("cosa"):
                p["attuale"]["cosa"] = res["cosa"]
            res["attuale"] = attuale_di(p)
        att = res["attuale"]
        if not nuova and attuale_di(p) and attuale_di(p).quando < adesso() <= att.quando:
            self.segui_prossimo(p, att)
        elif not nuova and attuale_di(p) and attuale_di(p).quando != att.quando and (p.get("auto") or p.get("auto_sospesa")):
            # un altro appuntamento (cambiato altrove, o un'altra riga dell'elenco): il consenso era per quello di prima
            auto = p.get("auto")
            p["auto"] = None
            p.pop("auto_sospesa", None)  # nemmeno la verifica di un esito incerto la riaccende
            self.salva(p, "auto", "auto_sospesa")
            if auto:
                self.dire(p, descrivi_prenotazione(att, "La prenotazione seguita è cambiata: ora risulta") +
                          "\n\nHo spento la conferma automatica: se vuoi, riattivala con /auto.")
        if res.get("doppioni"):
            self.avvisa_doppioni(p, res, manuale)
            return None
        res["migliori"] = migliori(p, res)  # da qui in poi (avvisi, automatica, app) valgono solo queste
        self.sessioni[p["id"]] ={"ts": time.time(), "sessione": res["sessione"], "slots": res["slots"]}
        if att.quando < adesso():
            # passato anche durante il controllo: si archivia solo se l'elenco letto non ha altro di futuro o illeggibile
            elenco = res["sessione"]
            future = [x for x in elenco.prenotate if x.quando >= adesso()]
            if elenco.n_prenotate != len(elenco.prenotate):
                return self.errore_controllo(p, cup_http.CupError("un'altra prenotazione della ricetta ha la data non "
                                                                  "leggibile"), manuale)
            p["attuale"] = pren_to_dict(att)
            if future:
                self.segui_prossimo(p, min(future, key=lambda x: x.quando))
                return None
            self.archivia_passata(p)
            return None
        if res.get("senza_sposta"):
            self.senza_sposta(p, res, manuale, disservizio)
            return None
        p.pop("senza_sposta", None)
        zona = zona_di(p)
        nell_area = [x for x in res["slots"] if cup_http.ammesso(x, att, zona)]
        self.fissa_prima(p)  # prima di registra_viste: una ricetta di prima la ricava dall'andamento
        self.registra_viste(p, res, nell_area)
        # aveva avvisato: ora lo dice (se non lo dice gia' l'avviso di disservizio finito)
        if p.get("errori", 0) >= AVVISA_ERRORI[0] and not (disservizio or self.store.valore("disservizio_utenti")):
            self.dire(p, f"✅ Il portale CUP risponde di nuovo: torno a controllare ogni "
                         f"{self.intervallo_di(chat)} minuti.")
        ripresa = bool(p.get("errori"))
        if ripresa:  # dopo errori di fila i controlli si erano diradati: di nuovo al ritmo normale
            p["prossimo"] = min(p.get("prossimo") or float("inf"), time.time() + self.intervallo_di(chat) * 60)
        p.pop("assenze", None)
        p.update(errori=0, attuale=pren_to_dict(att), ultimo={"ts": time.time(), "testo": descrivi(res)},
                 riassunto={"ts": time.time(), "viste": len(res["slots"]), "area": len(nell_area),
                            "migliori": len(res["migliori"]), "estesa": bool(cup_http.estensioni(zona)),
                            "prima_area": fmt(nell_area[0].quando) if nell_area else ""})
        log.info("controllo %s/%s: %d date, %d migliori", uid(chat), p["id"], len(res["slots"]), len(res["migliori"]))
        notificati = p.get("notificati") or {}  # data -> quando e' stata offerta l'ultima volta
        if isinstance(notificati, list):
            notificati = dict.fromkeys(notificati, 0)
        ignorati = set(p.get("ignorati", []))
        self.salva(p, "errori", "assenze", "attuale", "ultimo", "riassunto", "viste", "luoghi", "storico",
                   "senza_sposta", *(("prossimo",) if ripresa else ()))
        self.fissa_prima(p)
        self.chiudi_incerta(p, att)
        self.chiudi_disdetta_incerta(p, att)
        self.aggiorna_note(p, att, res.get("note"))
        auto = p.get("auto")  # appena riletta: se nel frattempo l'hanno spenta dall'app, niente prenotazione da solo
        sospeso = self.auto_sospeso() if auto else None  # un cambio del portale: niente prenotazioni da solo
        if auto and sospeso and res["migliori"]:
            if (p["id"], sospeso) not in self.sospensione_detta:
                self.sospensione_detta.add((p["id"], sospeso))
                self.dire(p, "⚡ La conferma automatica e' sospesa per un controllo sul portale CUP: per ora le "
                             "date migliori te le propongo col pulsante.")
            log.info("conferma automatica %s/%s: sospesa per un cambio del portale", uid(chat), p["id"])
        if auto and not sospeso:
            # un solo tentativo automatico per data; le date gia' offerte col pulsante valgono comunque
            tentati = set(p.get("tentati_auto", []))
            oggi = adesso().date()  # mai per oggi: il giorno minimo lo decide il calendario
            candidati = [x for x in res["migliori"] if x.luogo.sede and x.quando.date() > oggi and x.key() not in tentati]
            if candidati:
                slot = candidati[0]  # la piu' vicina tra quelle ammesse
                p["tentati_auto"] = sorted(tentati | {slot.key()})
                self.salva(p, "tentati_auto")
                piu_tardi = not nuova and slot.quando > att.quando  # la prenotazione e' in un giorno no
                if self.auto_sospeso():  # sospese proprio adesso (dalla sonda): niente annuncio, la data va col pulsante
                    p["tentati_auto"] = sorted(tentati)
                    self.salva(p, "tentati_auto")
                    candidati = []
            if candidati:
                self.dire(p, f"⚡ Conferma automatica: ho trovato una data"
                             f"{'' if nuova else ' nei giorni che vuoi' if piu_tardi else ' prima'}.\n\n" + descrivi(res) +
                          "\n\n" + self.regola(p))
                esito = self.prenota(p, slot, res["sessione"], automatica=True,
                                     trovata=self.sessioni.get(p["id"], {}).get("ts"))
                if esito not in ("fallita", "sospesa"):
                    return res
                p = self.store.get(p["id"])
                if p and esito == "sospesa":  # nessun tentativo: la data si potra' riprovare da sola piu' avanti
                    p["tentati_auto"] = sorted(set(p.get("tentati_auto", [])) - {slot.key()})
                    self.salva(p, "tentati_auto")
                elif p and p.get("auto") and nuova and " + " in (res.get("cosa") or ""):
                    # piu' prestazioni: ogni tentativo tiene occupate date per niente, meglio non ripeterlo da solo
                    p["auto"] = None
                    self.salva(p, "auto")
                    self.dire(p, "Questa ricetta ha piu' prestazioni e il tentativo automatico non e' riuscito: "
                                 "ho disattivato la conferma automatica, per non tenere occupate altre date a "
                                 "ogni tentativo. Le date trovate te le propongo col pulsante; /auto per riattivarla.")
                    log.info("conferma automatica %s/%s disattivata: piu' prestazioni", uid(chat), p["id"])
                if not p or p["stato"] != "attivo" or da_prenotare(p) != nuova:
                    # nel frattempo e' risultata prenotata: le date (e la sessione) di questo controllo erano
                    # della prenotazione nuova e non valgono per spostare quella attuale
                    return res
        # si ripropone una data se la sua offerta e' scaduta o persa (es. riavvio), non se l'utente l'ha ignorata
        # (con "Controlla ora" anche se l'ultima offerta e' di pochi minuti fa: l'utente le sta chiedendo)
        ora = time.time()
        nuove = [x for x in res["migliori"] if x.key() not in ignorati
                 and (manuale or ora - notificati.get(x.key(), 0) > TTL_OFFERTA)]
        if nuove and self.offri(p, res, ignorati):
            notificati.update({x.key(): ora for x in res["migliori"]})
            p["notificati"] = notificati
            self.salva(p, "notificati")
        elif manuale:
            vedi = [[{"text": "📅 Vedi e prenota le date trovate", "callback_data": f"sc:date:{p['id']}:{versione(p)}"}]]
            self.dire(p, descrivi(res) + "\n\n" + self.regola(p), vedi if res["slots"] else None)
        self.aggiorna_pannello(chat)
        return res

    def registra_viste(self, p, res, nell_area):
        """Per la Mini App: date dell'ultimo controllo, sedi viste finora e andamento della prima data utile."""
        migliori = {x.key() for x in res["migliori"]}
        area = {x.key() for x in nell_area}
        p["viste"] = [{"q": x.quando.isoformat(), "sede": x.luogo.sede, "amb": x.luogo.ambulatorio,
                       "ind": x.luogo.indirizzo, "area": x.key() in area, "ok": x.key() in migliori,
                       "k": x.key(), "sel": bool(x.proposta or (x.seleziona_id and not res.get("solo_proposta")))}
                      for x in res["slots"][:MAX_VISTE]]
        # per sede e comune: ci sono sedi omonime in comuni diversi ("POLIAMBULATORIO")
        luoghi = {(l["sede"], l.get("comune", "")): l for l in p.get("luoghi", [])}
        for x in res["slots"]:
            luoghi[(x.luogo.sede, cup_http.comune(x.luogo))] = {
                "sede": x.luogo.sede, "comune": cup_http.comune(x.luogo), "prov": cup_http.provincia(x.luogo)}
        con_comune = {s for s, co in luoghi if co}  # la stessa sede senza comune (vista prima) e' un doppione
        p["luoghi"] = [l for (s, co), l in luoghi.items() if co or s not in con_comune][-MAX_LUOGHI:]
        ora = time.time()
        self.registra_sedi([luoghi[(x.luogo.sede, cup_http.comune(x.luogo))] for x in res["slots"]], ora)
        voce = {"t": ora, "a": nell_area[0].quando.isoformat() if nell_area else None,
                "r": res["attuale"].quando.isoformat()}
        storico = [v for v in p.get("storico", []) if v["t"] > ora - STORICO_GIORNI * 86400]
        # si aggiunge un punto quando qualcosa cambia, o almeno una volta l'ora
        if not storico or (storico[-1]["a"], storico[-1]["r"]) != (voce["a"], voce["r"]) or ora - storico[-1]["t"] > 3600:
            storico.append(voce)
        p["storico"] = storico[-400:]

    def registra_sedi(self, luoghi, visto):
        """Registro globale delle sedi viste (per "Questi comuni" nella Mini App): solo sede e comune del
        portale, niente dati della ricetta. Le sedi senza comune leggibile restano fuori."""
        righe = {(cup_http._chiave_comune(l["comune"]), l["comune"], l["sede"])
                 for l in luoghi if l.get("comune") and l.get("sede")}
        if righe:
            try:  # solo un aiuto per la Mini App: un errore qui non ferma il controllo
                self.store.registra_sedi(sorted(righe), visto)
            except Exception as e:
                log.warning("registro sedi non aggiornato: %s", type(e).__name__)

    def riprendi_in_corso(self):
        """All'avvio: una prenotazione rimasta "in corso" (crash o riavvio). Se la Conferma era partita
        (fase conferma o verifica) l'esito e' incerto: lo chiude il prossimo controllo, anticipato. Altrimenti
        la Conferma non e' mai stata inviata: la prenotazione non e' cambiata."""
        try:
            pratiche = [p for p in self.store.tutte() if p.get("in_corso")]
        except Exception as e:
            log.warning("prenotazioni in corso non lette: %s", type(e).__name__)
            return
        for p in pratiche:
            ic = p.pop("in_corso")
            q, luogo = fmt(datetime.fromisoformat(ic["quando"])), luogo_di(ic)
            dove = f"📅 {q}\n📍 {luogo}\n🗺 {maps_url(luogo)}"
            if ic.get("fase") in ("conferma", "verifica"):
                p["incerta"] = incerta_da(ic)
                if p["stato"] == "attivo":
                    p["prossimo"] = min(p.get("prossimo") or float("inf"), time.time() + 60)
                self.salva(p, "in_corso", "incerta", "prossimo")
                cosa = "la prenotazione" if ic.get("nuova") else "lo spostamento"
                self.dire(p, f"🚨 Il bot si e' riavviato mentre confermava {cosa}:\n{dove}\n\nLa conferma "
                             "potrebbe essere arrivata al portale: lo verifico al prossimo controllo, fra pochi minuti."
                             f" Intanto puoi controllare su {cup_http.LISTA_URL} o al "
                             f"{cup_http.CALL_CENTER}.")
                if p["stato"] != "attivo":
                    self.dire(p, "I controlli di questa ricetta sono in pausa: riprendili (▶️ Riprendi) per "
                                 "verificare com'e' andata.")
                self.sospendi_auto(p)
                self.alert_admin(f"Riavvio durante una conferma: esito incerto per {uid(p['chat_id'])}")
            else:
                self.salva(p, "in_corso")
                self.dire(p, f"ℹ️ Il bot si e' riavviato prima di confermare:\n{dove}\n\nLa prenotazione non e' "
                             "cambiata.")
            log.info("prenotazione in corso %s/%s ripresa dopo il riavvio: fase %s", uid(p["chat_id"]), p["id"],
                     ic.get("fase"))
            self.aggiorna_pannello(p["chat_id"])

    def semina_sedi(self):
        """All'avvio: nel registro anche le sedi gia' salvate nelle ricette (controlli di versioni precedenti).
        Un errore non ferma l'avvio: il registro si riempie comunque con i controlli."""
        try:
            for p in self.store.tutte():
                self.registra_sedi(p.get("luoghi", []), (p.get("ultimo") or {}).get("ts", 0))
        except Exception as e:
            log.warning("registro sedi non seminato: %s", type(e).__name__)

    def offri(self, p, res, ignorati=()):
        """Messaggio con un pulsante per ogni data migliore (max 3). La sessione del controllo resta
        in memoria: e' lei che tiene bloccata la data proposta."""
        token = secrets.token_hex(4)
        zona = zona_di(self.store.get(p["id"]) or p)  # l'utente puo' aver escluso una sede durante il controllo
        slots = [x for x in res["migliori"] if x.luogo.sede and x.key() not in ignorati
                 and cup_http.ammesso(x, res.get("attuale"), zona)][:3]
        if not slots:
            return False
        pid = p["id"]
        buttons = [[{"text": f"✅ Prenota {fmt(x.quando)}", "callback_data": f"p:{pid}:{token}:{i}"}]
                   for i, x in enumerate(slots)]
        prime = {}  # una sede proposta due volte ha un solo pulsante per escluderla
        for x in slots:
            prime.setdefault(tag_sede({"sede": x.luogo.sede, "comune": cup_http.comune(x.luogo)}), x)
        buttons += [[{"text": f"🚫 Non voglio {titolo(x.luogo.sede)}"[:60], "callback_data": f"ex:{pid}:{tag}"}]
                    for tag, x in prime.items()]
        if self.webapp_url:  # l'app si apre gia' su questa ricetta, col pulsante Prenota di Telegram in basso
            u = urllib.parse.urlsplit(self.webapp_url)
            url = u._replace(query=f"{u.query}&r={pid}" if u.query else f"r={pid}").geturl()
            buttons.append([{"text": "📱 Apri nell'app", "web_app": {"url": url}}])
        buttons.append([{"text": "Ignora", "callback_data": f"x:{pid}:{token}"}])
        prova = "\n(MODALITA' PROVA: il pulsante si ferma al riepilogo, non conferma)" if self.prova else ""
        nuova = da_prenotare(p)
        insieme = ("\n\nLa ricetta ha piu' prestazioni: le prenoto tutte nello stesso appuntamento. Se il portale le "
                   "mette in date diverse non confermo e te lo dico." if nuova and " + " in (res.get("cosa") or "") else "")
        piu_tardi = not nuova and any(x.quando > res["attuale"].quando for x in slots)  # prenotazione in un giorno no
        ok = self.dire(p, ("🎉 C'e' una data libera!" if nuova else "🎉 C'e' una data nei giorni che vuoi!" if piu_tardi
                           else "🎉 C'e' una data PRIMA!") + "\n\n" + descrivi(res) +
                       "\n\n" + self.regola(p) + insieme + f"\n\nTocca per {'prenotare' if nuova else 'spostare la prenotazione'} "
                       f"(valido {TTL_OFFERTA // 60} minuti).{prova}", buttons)
        if ok:
            self.offerte[pid] = {"token": token, "ts": time.time(), "sessione": res["sessione"], "slots": slots}
        return ok

    def prenota_vista(self, p, chiave, attuale_vista=""):
        """Una data scelta dall'utente tra quelle viste (Mini App), anche fuori da dove cerca o piu' tardi.
        attuale_vista: la prenotazione che l'utente aveva sullo schermo quando ha confermato."""
        if (p.get("attuale") or {}).get("quando") != attuale_vista:
            self.dire(p, "La prenotazione è cambiata nel frattempo: riapri le date e scegli di nuovo.")
            return "fallita"
        s = self.sessioni.get(p["id"])
        if not s or time.time() - s["ts"] > TTL_OFFERTA:
            self.dire(p, "Quelle date sono di un controllo di più di 20 minuti fa: tocca 🔄 Controlla ora e riprova.")
            return "fallita"
        uguali = [x for x in s["slots"] if x.key() == chiave]
        if len(uguali) != 1 or not (uguali[0].proposta or uguali[0].seleziona_id):
            self.dire(p, "Questa data non è più prenotabile dal controllo di prima: tocca 🔄 Controlla ora e riprova.")
            return "fallita"
        slot = uguali[0]
        if slot.quando == attuale_di(p).quando:
            self.dire(p, "Questa data è alla stessa ora della prenotazione attuale: non la sposto.")
            return "fallita"
        self.scarta(p["id"])
        return self.prenota(p, slot, s["sessione"], libera=True, trovata=s["ts"])

    def avvisa_doppioni(self, p, res, manuale=False):
        """La stessa prestazione della ricetta e' prenotata in piu' appuntamenti: all'utente l'elenco con data e luogo e
        un pulsante per ciascuno. Si disdice solo quello che sceglie e conferma; senza risposta, niente. L'avviso non si
        ripete a ogni controllo: solo se compare un appuntamento nuovo, dopo una disdetta o con "Controlla ora".
        Se un appuntamento della stessa prestazione e' gia' passato e' un ciclo di sedute: solo l'elenco, nessun invito."""
        chat, voci, ora = p["chat_id"], res["doppioni"], time.time()
        self.scarta(p["id"])  # offerte e date di prima: finche' non sceglie non si cerca
        for campo, chiudi in (("incerta", self.chiudi_incerta), ("disdetta_incerta", self.chiudi_disdetta_incerta)):
            inc = p.get(campo) or {}
            x = next((v for v in voci if (v.quando.isoformat(), v.luogo.key()) == (inc.get("quando"), inc.get("luogo"))), None)
            if x:  # l'esito da verificare e' uno di questi appuntamenti: c'e'
                chiudi(p, x)
        att = res["attuale"] if res["attuale"].quando >= adesso() else voci[0]
        if p.get("errori"):  # dopo errori di fila i controlli si erano diradati: di nuovo al ritmo normale
            p["prossimo"] = min(p.get("prossimo") or float("inf"), ora + self.intervallo_di(chat) * 60)
            self.salva(p, "prossimo")
        p.pop("assenze", None)
        cose = list(dict.fromkeys(x.cosa for x in voci))
        elenco = "\n".join(f"{n}. 📅 {fmt(x.quando)}\n    📍 {x.luogo}" + (f"\n    🩺 {x.cosa}" if len(cose) > 1 else "")
                           for n, x in enumerate(voci[:MAX_DOPPIONI], 1))
        p.update(errori=0, attuale=pren_to_dict(att), viste=[],
                 ultimo={"ts": ora, "testo": f"{len(voci)} appuntamenti prenotati:\n{elenco}"},
                 riassunto={"ts": ora, "doppioni": len(voci), "ciclo": bool(res.get("ciclo")), "viste": 0, "area": 0, "migliori": 0, "estesa": False,
                            "prima_area": ""})
        self.salva(p, "errori", "assenze", "attuale", "viste", "ultimo", "riassunto")
        self.fissa_prima(p)
        log.info("controllo %s/%s: prenotata %d volte", uid(chat), p["id"], len(voci))
        gia = {(v["quando"], pren_from_dict(v).luogo.key()) for v in (p.get("doppioni") or {}).get("voci", [])}
        if manuale or not {(x.quando.isoformat(), x.luogo.key()) for x in voci} <= gia:
            token = secrets.token_hex(4)
            righe = [[{"text": f"🗑 Disdici {n}: {fmt(x.quando)}, {titolo(x.luogo.sede)}"[:60],
                       "callback_data": f"dd:{p['id']}:{token}:{n - 1}"}] for n, x in enumerate(voci[:MAX_DOPPIONI], 1)]
            righe.append([{"text": "Non disdire nulla", "callback_data": f"dn:{p['id']}"}])
            altri = f"\n… e altri {len(voci) - MAX_DOPPIONI}" if len(voci) > MAX_DOPPIONI else ""
            if res.get("ciclo"):
                detto = self.dire(p, f"🗓 Questa ricetta ha ancora {len(voci)} appuntamenti:\n🩺 {' + '.join(cose)}\n\n{elenco}"
                                     f"{altri}\n\nSembra un ciclo di sedute: restano tutti com'erano. Finché ce n'è più di "
                                     "uno non cerco altre date.")
            else:
                detto = self.dire(p, f"⚠️ Questa ricetta risulta prenotata {len(voci)} volte:\n🩺 {' + '.join(cose)}\n\n{elenco}{altri}\n\n"
                                     "Se vuoi disdirne uno, toccalo qui sotto: ti chiedo conferma. Se non rispondi non "
                                     "disdico nulla. Finché ce n'è più di uno non cerco altre date.", righe)
            if detto:
                # solo se l'avviso e' arrivato: altrimenti ci riprova il controllo dopo
                p["doppioni"] = {"token": token, "voci": [pren_to_dict(x) for x in voci]}
                self.salva(p, "doppioni")
        self.aggiorna_pannello(chat)

    def doppione_scelto(self, p, token, indice):
        """L'appuntamento numero `indice` dell'ultimo elenco di doppioni mandato, o None (e lo dice)."""
        d = p.get("doppioni") or {}
        if (p["stato"] not in ("attivo", "pausa") or not token or d.get("token") != token or not indice.isdecimal()
                or int(indice) >= len(d["voci"])):
            self.dire(p, "Questo elenco non è più valido: tocca 🔄 Controlla ora per quello nuovo. Non ho disdetto nulla.")
            return None
        return pren_from_dict(d["voci"][int(indice)])

    def chiedi_conferma_doppione(self, p, token, indice):
        x = self.doppione_scelto(p, token, indice)
        if x:
            self.dire(p, f"Disdico questo appuntamento di {self.nome(p)}?\n\n🩺 {x.cosa}\n📅 {fmt(x.quando)}\n📍 {x.luogo}\n🗺 "
                         f"{maps_url(x.luogo)}\n\nIl CUP lo libera e non si torna indietro. Gli altri restano.",
                      [[{"text": "✅ Sì, disdici", "callback_data": f"ds:{p['id']}:{token}:{indice}"},
                        {"text": "No", "callback_data": f"dn:{p['id']}"}]])

    def disdici_doppione(self, p, token, indice):
        """Disdice l'appuntamento che l'utente ha scelto e confermato. Ritorna "ok", "fallita" o "incerta"."""
        x = self.doppione_scelto(p, token, indice)
        if not x:
            return "fallita"
        chat, dove = p["chat_id"], f"📅 {fmt(x.quando)}\n📍 {x.luogo}"
        # l'elenco vale per una disdetta sola: se ne restano altri, il prossimo controllo ne manda uno aggiornato
        p.pop("doppioni")
        self.salva(p, "doppioni")
        self.scarta(p["id"])
        self.dire(p, f"Disdico:\n{dove}…")
        try:
            restano = self.portale(cup_http.disdici_doppione, p["cf"], p["nre"], x.quando, x.luogo, dry_run=self.prova,
                                   pid=p["id"], paziente=True)
        except (cup_http.CupError, requests.RequestException) as e:
            incerta = "Disdetta inviata" in str(e)
            self.dire(p, ("🚨 " if incerta else "❌ Non disdetta: ") + cup_http.descrivi(e) +
                      ("\nCome è andata te lo dice il prossimo controllo: se l'appuntamento c'è ancora ti rimando l'elenco."
                       if incerta else "\nGli appuntamenti restano com'erano: te li rielenco al prossimo controllo."))
            if incerta:
                self.alert_admin(f"Esito incerto dopo la disdetta di un doppione per {uid(chat)}")
                if p.get("auto"):  # nessuna verifica la riaccenderebbe: la riattiva l'utente
                    p["auto"] = None
                    self.salva(p, "auto")
                    self.dire(p, "Per sicurezza ho disattivato la conferma automatica: riattivala tu con /auto.")
            log.info("doppione %s/%s non disdetto%s: %s", uid(chat), p["id"], " (esito incerto)" if incerta else "",
                     type(e).__name__)
            return "incerta" if incerta else "fallita"
        if self.prova:
            self.dire(p, "🧪 Prova: arrivato al dialogo di conferma, non ho disdetto.")
            return "ok"
        att = attuale_di(p)
        if not att or (att.quando, att.luogo.key()) == (x.quando, x.luogo.key()):
            p["attuale"] = pren_to_dict(restano[0])
        p.update(notificati={}, ignorati=[], tentati_auto=[], prossimo=time.time())
        self.salva(p, "attuale", "notificati", "ignorati", "tentati_auto", "prossimo")
        log.info("doppione %s/%s disdetto dall'utente", uid(chat), p["id"])
        self.dire(p, f"✅ Disdetta:\n{dove}\n\nResta prenotata:\n" +
                  "\n".join(f"📅 {fmt(r.quando)}\n📍 {r.luogo}\n🗺 {maps_url(r.luogo)}" for r in restano[:MAX_DOPPIONI]))
        self.aggiorna_pannello(chat)
        return "ok"

    def disdici(self, p, attuale_vista="", luogo_visto=""):
        """Disdice la prenotazione di p, quella che l'utente aveva sullo schermo (attuale_vista, ISO, e luogo_visto,
        Luogo.key()) quando ha confermato. Ritorna "ok", "fallita" o "incerta" (disdetta inviata ma esito non verificato). Dopo la
        disdetta la ricetta torna "da prenotare" e in pausa: niente prenotazione automatica al posto della
        disdetta, riprende solo quando l'utente la riattiva."""
        att = attuale_di(p)
        if p.get("disdetta_incerta"):
            self.dire(p, "C'è già una disdetta da verificare: riprendi i controlli e aspetta l'esito prima di riprovare.")
            return "fallita"
        if da_prenotare(p) or not att or (att.quando.isoformat(), att.luogo.key()) != (attuale_vista, luogo_visto):
            self.dire(p, "La prenotazione è cambiata nel frattempo: riapri la ricetta e riprova.")
            return "fallita"
        dove = f"📅 {fmt(att.quando)}\n📍 {att.luogo}\n🗺 {maps_url(att.luogo)}"
        self.scarta(p["id"])  # un'offerta aperta riguarda una prenotazione che sta per sparire
        self.dire(p, f"Disdico la prenotazione:\n{dove}…")
        restano = []  # gli altri appuntamenti della ricetta (sedute, doppioni)
        try:
            self.portale(cup_http.disdici, p["cf"], p["nre"], att.quando, dry_run=self.prova, luogo=att.luogo,
                         restano=restano, pid=p["id"], paziente=True)
        except (cup_http.CupError, requests.RequestException) as e:
            incerta = "Disdetta inviata" in str(e)
            self.dire(p, ("🚨 " if incerta else "❌ Non disdetta: ") + cup_http.descrivi(e) +
                      ("" if incerta else "\nLa prenotazione resta com'era."))
            if incerta:
                self.alert_admin(f"Esito incerto dopo la disdetta per {uid(p['chat_id'])}")
                self.sospendi_auto(p)
                # come per la prenotazione: il prossimo controllo che legge il portale dice com'e' andata; intanto
                # in pausa e con la disdetta "da verificare", senza toccare p["attuale"]
                p["disdetta_incerta"] = incerta_da({"quando": att.quando.isoformat(), "sede": att.luogo.sede,
                                                    "ambulatorio": att.luogo.ambulatorio, "indirizzo": att.luogo.indirizzo})
                p.update(stato="pausa", pausa_da=time.time())
                self.salva(p, "disdetta_incerta", "stato", "pausa_da")
                self.aggiorna_pannello(p["chat_id"])
            log.info("disdetta %s/%s fallita%s: %s", uid(p["chat_id"]), p["id"], " (esito incerto)" if incerta else "",
                     type(e).__name__)
            return "incerta" if incerta else "fallita"
        if self.prova:
            self.dire(p, "🧪 Prova: arrivato al dialogo di conferma, non ho disdetto.")
            return "ok"
        togli = self.dopo_disdetta(p, att, restano)
        log.info("disdetta %s/%s riuscita", uid(p["chat_id"]), p["id"])
        if restano:
            self.dire(p, f"✅ Prenotazione disdetta:\n{dove}\n\nResta prenotata:\n" +
                      "\n".join(f"📅 {fmt(x.quando)}\n📍 {x.luogo}" for x in restano[:MAX_DOPPIONI]) +
                      "\n\nI controlli di questa ricetta sono in pausa e la conferma automatica è spenta. Per farli "
                      "ripartire: ▶️ Riprendi." + togli)
            self.aggiorna_pannello(p["chat_id"])
            return "ok"
        self.dire(p, f"✅ Prenotazione disdetta:\n{dove}\n\nI controlli di questa ricetta sono in pausa e la conferma "
                     "automatica è spenta. Per prenotare di nuovo: ▶️ Riprendi." + togli)
        self.aggiorna_pannello(p["chat_id"])
        return "ok"

    def dopo_disdetta(self, p, att, restano=()):
        """La prenotazione att non c'e' piu': la ricetta va in pausa e torna da prenotare, o segue il primo degli
        altri appuntamenti se ne ha (restano). Un p["incerta"] di una
        conferma precedente resta: la chiude il primo controllo che legge il portale. Ritorna la riga da
        aggiungere al messaggio se l'evento era stato scaricato con /calendario ("" se no)."""
        togli = (f"\n\n🗓 Cancella dal calendario del telefono l'evento del {fmt(att.quando)}: la visita non c'è più."
                 if p.pop("ics", None) else "")
        p["attuale"] = senza_prenotazione(att.cosa)
        p.update(da_prenotare=True, stato="pausa", pausa_da=time.time(), libera=True, auto=None, notificati={},
                 ignorati=[], tentati_auto=[])
        if restano:
            p["attuale"] = pren_to_dict(restano[0])
            p.pop("da_prenotare")
        p.pop("doppioni", None)  # l'elenco mandato non vale piu': il prossimo controllo ne manda uno aggiornato
        p.pop("disdetta_incerta", None)
        p.pop("auto_sospesa", None)  # spenta davvero: la verifica di una conferma di prima non la riaccende
        p.pop("note", None)
        self.salva(p, "attuale", "da_prenotare", "stato", "pausa_da", "libera", "auto", "notificati", "ignorati",
                   "tentati_auto", "disdetta_incerta", "auto_sospesa", "note", "ics", "doppioni")
        return togli

    def chiudi_disdetta_incerta(self, p, att):
        """Dopo una disdetta con esito incerto, se il portale mostra ancora quella prenotazione la disdetta non e'
        partita: all'utente data, ora e luogo. True se l'ha chiusa."""
        inc = p.get("disdetta_incerta")
        if not inc:
            return False
        p.pop("disdetta_incerta")
        # chi voleva disdire non deve ritrovarsi l'appuntamento spostato da solo: l'automatica la riaccende lui
        spenta = p.pop("auto_sospesa", None) and not p.get("auto")
        self.salva(p, "disdetta_incerta", "auto_sospesa")
        coda = "\n\n⚡ La conferma automatica resta spenta: riattivala con /auto se vuoi." if spenta else ""
        if att.quando.isoformat() == inc["quando"] and att.luogo.key() == inc["luogo"]:
            self.dire(p, descrivi_prenotazione(att, "ℹ️ Verificato: la disdetta di prima non è andata a buon fine, "
                                                    "la prenotazione resta") + coda)
        else:  # la prenotazione e' un'altra: la vecchia non c'e' piu'
            self.dire(p, descrivi_prenotazione(att, "ℹ️ Verificato: la prenotazione che volevi disdire non c'è più. "
                                                    "Ora risulta") + coda)
        log.info("disdetta incerta %s/%s verificata", uid(p["chat_id"]), p["id"])
        return True

    def prenota(self, p, slot, sessione, automatica=False, libera=False, trovata=None):
        """Ritorna "ok", "fallita", "incerta" (conferma inviata ma esito non verificato) o "sospesa" (automatica,
        ma le prenotazioni automatiche sono sospese per un cambio del portale: nessun tentativo). Durante la
        prenotazione p["in_corso"] dice a pannello e Mini App cosa sta succedendo; alla fine si toglie sempre.
        trovata: quando il controllo ha trovato la data (per i tempi nella pagina dell'amministratore)."""
        inizio, esito, finita = time.time(), "fallita", False
        cup_http.TEMPI.clear()  # le riempie cup_http.prenota: vuote se non si arriva al portale
        try:
            esito = self._prenota(p, slot, sessione, automatica, libera)
            finita = True
            return esito
        except Exception:
            finita = True
            raise
        finally:
            # di solito gia' tolta appena finita la sessione: qui per ogni imprevisto. Se il processo si ferma
            # (KeyboardInterrupt, SystemExit) dopo la partenza della Conferma resta nel database: al riavvio
            # riprendi_in_corso la trasforma in esito incerto
            if finita or (p.get("in_corso") or {}).get("fase") not in ("conferma", "verifica"):
                self.togli_in_corso(p)
            if cup_http.TEMPI:
                try:
                    self.store.tempo_prenotazione(inizio, esito, round(inizio - trovata, 1) if trovata else None,
                                                  dict(cup_http.TEMPI))
                except Exception as e:
                    log.warning("tempi della prenotazione non salvati: %s", type(e).__name__)

    def togli_in_corso(self, p):
        """Fine della sessione di prenotazione: via p["in_corso"] (anche dal pannello). Ritorna com'era ({})."""
        ic = p.pop("in_corso", None)
        if ic:
            try:
                self.salva(p, "in_corso")
                self.aggiorna_pannello(p["chat_id"])
            except Exception as e:
                log.warning("prenotazione in corso non tolta: %s", type(e).__name__)
        return ic or {}

    def fase(self, p, nome):
        """Callback di cup_http.prenota: aggiorna la fase della prenotazione in corso. Il pannello in chat si
        aggiorna solo dalla verifica: prima della Conferma ogni secondo conta (Telegram puo' essere lento)."""
        if not p.get("in_corso"):
            return
        vecchia = p["in_corso"]
        p["in_corso"] = {**vecchia, "fase": nome, "ts": time.time()}
        try:
            salvata = self.salva(p, "in_corso")
        except Exception:
            salvata = None
        if not salvata:  # per "conferma" cup_http non invia la Conferma: lo stato deve dire il vero
            p["in_corso"] = vecchia
            raise cup_http.CupError("stato della prenotazione non salvato")
        if nome == "verifica":
            self.aggiorna_pannello(p["chat_id"], rapido=True)

    def _prenota(self, p, slot, sessione, automatica=False, libera=False):
        chat = p["chat_id"]
        if automatica and self.auto_sospeso():  # sospese mentre il controllo finiva: si propone col pulsante
            log.info("conferma automatica %s/%s: sospesa prima di prenotare", uid(chat), p["id"])
            return "sospesa"
        self.sessioni.pop(p["id"], None)  # la sessione va al Riepilogo: nessun'altra data la riusa
        nuova = da_prenotare(p)
        if nuova and p.get("incerta"):  # una conferma di prima potrebbe essere andata: prima si verifica quella
            self.dire(p, "Una conferma di prima ha ancora un esito incerto: aspetto la verifica del prossimo controllo "
                         "per non prenotare due volte.")
            return "fallita"
        self.dire(p, f"{'Prenoto' if nuova else 'Sposto la prenotazione a'}:\n📅 {fmt(slot.quando)}\n📍 {slot.luogo}\n🗺 {maps_url(slot.luogo)}…")
        attuale_db = self.store.get(p["id"])
        if not attuale_db:
            log.info("prenotazione %s/%s annullata: dati cancellati nel frattempo", uid(chat), p["id"])
            return "fallita"
        if automatica and (not attuale_db.get("auto") or attuale_db["stato"] != "attivo"):
            self.dire(p, "Nel frattempo hai spento la conferma automatica o messo in pausa: non prenoto da solo.")
            return "fallita"
        # calendario appena riletto: un'offerta aperta prima di cambiarlo non lo scavalca
        calendario = None if libera else calendario_di(attuale_db)
        p["in_corso"] = {"quando": slot.quando.isoformat(), "luogo": slot.luogo.sede,
                         "ambulatorio": slot.luogo.ambulatorio, "indirizzo": slot.luogo.indirizzo,
                         "fase": "riepilogo", "ts": time.time(), "nuova": nuova}
        # la Mini App lo legge subito dal database; il pannello in chat si aggiorna dalla verifica (Telegram
        # puo' metterci fino a 40 s, e prima della Conferma ogni secondo conta)
        self.salva(p, "in_corso")
        ic, note = {}, []
        contatti = contatti_di(attuale_db)  # riletti come la zona: cambiati dalla Mini App valgono subito
        cup_http.CONTATTI.clear()
        try:
            try:
                esito = self.portale(cup_http.prenota, p["cf"], p["nre"], slot, sessione=sessione,
                                     zona=zona_di(p), dry_run=self.prova, libera=libera, nuova=nuova,
                                     calendario=calendario, fase=lambda nome: self.fase(p, nome),
                                     contatti=contatti, attesa=None if nuova else attuale_di(p).quando,
                                     pid=p["id"], paziente=True)
            except Exception:
                ic = self.togli_in_corso(p)  # prima di ogni messaggio: scheda e pannello non la mostrano piu'
                raise
            # (KeyboardInterrupt, SystemExit: in_corso resta, vedi prenota)
            note, inviati = list(cup_http.NOTE), dict(cup_http.CONTATTI)
            ic = self.togli_in_corso(p)
        except cup_http.GiaPrenotata as e:
            self.dire(p, f"❌ Non prenotata: {e}.")
            try:
                self.diventa_prenotata(p)
            except (cup_http.CupError, requests.RequestException):
                pass  # ci riprova il prossimo controllo
            return "fallita"
        except cup_http.Separerebbe as e:
            # il portale sposterebbe una sola delle prestazioni prenotate insieme: ogni controllo terrebbe
            # bloccata una data per niente, quindi pausa finche' l'utente non decide
            p.update(stato="pausa", pausa_da=time.time(), libera=True)
            self.salva(p, "stato", "pausa_da", "libera")
            self.dire(p, f"❌ Non spostata: {e}.\n\nQuesta prenotazione ha piu' prestazioni nello stesso "
                         "appuntamento e il portale non le sposterebbe tutte insieme: da qui non posso anticiparla "
                         "senza rischiare di separarle. Ho messo in pausa i controlli per non tenere occupate date.\n"
                         f"Per spostarla: {cup_http.LISTA_URL} o il {cup_http.CALL_CENTER}. /riprendi per riprovare.")
            self.aggiorna_pannello(chat)
            log.info("prenotazione %s/%s fallita: Separerebbe", uid(chat), p["id"])
            return "fallita"
        except (cup_http.CupError, requests.RequestException) as e:
            # la Conferma e' partita (lo dice cup_http o la fase): mai "non spostata"
            urgente = "Conferma inviata" in str(e) or ic.get("fase") in ("conferma", "verifica")
            if urgente and "Conferma inviata" not in str(e):
                self.dire(p, f"🚨 Conferma inviata per il {fmt(slot.quando)}, {titolo(slot.luogo.sede)}, ma l'esito "
                             f"non e' verificato ({cup_http.descrivi(e)}). Lo verifico al prossimo controllo; intanto "
                             f"controlla su {cup_http.LISTA_URL} o al {cup_http.CALL_CENTER}.")
            elif isinstance(e, requests.RequestException):
                # prima della Conferma: niente e' cambiato. Il testo di requests ha l'indirizzo, qui non serve
                motivo = ("il portale CUP e' sovraccarico e non ha risposto in tempo" if cup_http.sovraccarico(e)
                          else "il portale CUP ha dato una risposta inattesa")
                self.dire(p, f"❌ Non {'prenotata' if nuova else 'spostata'} al {fmt(slot.quando)}, "
                             f"{titolo(slot.luogo.sede)}: {motivo}. La prenotazione resta com'era.")
            else:
                sparita = not urgente and "non piu' disponibile" in str(e)
                self.dire(p, ("🚨 " if urgente else ("❌ Non prenotata: " if nuova else "❌ Non spostata: ")) + str(e) +
                          ("\n\n🔎 Cerco subito un'altra data." if sparita else ""))
                if sparita:  # la data e' stata presa da altri: il prossimo controllo parte ora, non tra qualche minuto
                    p["prossimo"] = time.time()
                    self.salva(p, "prossimo")
            if urgente:
                self.alert_admin(f"Esito incerto dopo la conferma per {uid(chat)}")
                self.sospendi_auto(p)
                # il prossimo controllo che legge la prenotazione dice com'e' andata; intanto scheda e pannello
                # mostrano la data nuova come "da verificare", senza toccare p["attuale"]
                p["incerta"] = incerta_da(ic or {"quando": slot.quando.isoformat(), "luogo": slot.luogo.sede,
                                                 "ambulatorio": slot.luogo.ambulatorio,
                                                 "indirizzo": slot.luogo.indirizzo})
                if cup_http.NOTE:  # se la prenotazione risulta fatta, le note servono comunque
                    p["incerta"]["note"] = list(cup_http.NOTE)
                self.salva(p, "incerta")
                self.aggiorna_pannello(chat)
            # il motivo (date, sedi, passi del portale) serve a capire i flussi nuovi: mai CF e NRE nel log
            motivo = cup_http.descrivi(e)
            for dato in (p.get("cf"), p.get("nre")):
                motivo = motivo.replace(dato, "***") if dato else motivo
            # anche se il portale li riscrive a modo suo: qualunque cosa abbia la forma di un CF o di un NRE
            motivo = impronte.NRE_RE.sub("***", impronte.CF_RE.sub("***", motivo))
            log.info("prenotazione %s/%s fallita: %s%s: %s", uid(chat), p["id"], type(e).__name__,
                     " (esito incerto)" if urgente else "", motivo)
            return "incerta" if urgente else "fallita"
        except Exception as e:
            log.error("prenotazione %s: errore imprevisto %s\n%s", uid(chat), type(e).__name__,
                      "".join(traceback.format_tb(e.__traceback__)))
            self.dire(p, f"🚨 Errore imprevisto durante la prenotazione ({type(e).__name__}). Verifica subito su "
                         f"{cup_http.LISTA_URL} o al {cup_http.CALL_CENTER}.")
            self.segnala_errore(e, "prenotazione", f"Errore imprevisto in una prenotazione: {type(e).__name__}",
                                sessione=True, chi=uid(chat))
            self.sospendi_auto(p)
            if ic.get("fase") in ("conferma", "verifica"):  # la Conferma era partita: la chiude un controllo
                p["incerta"] = incerta_da(ic)
                self.salva(p, "incerta")
                self.aggiorna_pannello(chat)
            return "incerta"
        log.info("prenotazione %s/%s riuscita%s%s", uid(chat), p["id"], " (automatica)" if automatica else "",
                 " (prova)" if self.prova else "")
        if self.prova:
            self.dire(p, "🧪 " + esito)
            return "ok"
        # la nuova data diventa il riferimento dei prossimi controlli
        self.fissa_prima(p)
        p.update(notificati={}, ignorati=[], tentati_auto=[])
        p["attuale"] = {**p.get("attuale", {}), "quando": slot.quando.isoformat(), "sede": slot.luogo.sede,
                        "ambulatorio": slot.luogo.ambulatorio, "indirizzo": slot.luogo.indirizzo}
        p["prossimo"] = time.time() + self.intervallo_di(chat) * 60
        p.pop("da_prenotare", None)  # da qui e' una prenotazione come le altre: si cercano date prima
        p.pop("incerta", None)  # un esito incerto di prima non vale piu': ora la prenotazione e' questa
        if note:
            p["note"] = {"quando": slot.quando.isoformat(), "righe": note}
        else:
            p.pop("note", None)
        self.salva(p, "notificati", "ignorati", "tentati_auto", "attuale", "prossimo", "da_prenotare", "incerta", "note")
        self.fissa_prima(p)  # la prima prenotazione fatta dal bot: da qui si contano i giorni guadagnati
        anticipo = "" if nuova else in_tutto(p, attuale_di(p))
        recapiti = riga_contatti_inviati(contatti, inviati)
        self.dire(p, f"✅ Prenotazione {'fatta' if nuova else 'spostata'}{' (conferma automatica)' if automatica else ''}!\n"
                     f"📅 {fmt(slot.quando)}\n📍 {slot.luogo}\n🗺 {maps_url(slot.luogo)}\n\n" +
                     (recapiti + "\n" if recapiti else "") +
                     "Arriveranno SMS/email dal CUP con il nuovo promemoria; controlla anche il codice di "
                     "pagamento del ticket. Se non si puo' andare, disdire o spostare almeno 2 giorni lavorativi "
                     "prima. Continuo a cercare date ancora prima.\n\n" + (anticipo + "\n\n" if anticipo else "") +
                     (CALENDARIO_VECCHIO + "\n\n" if calendario_vecchio(p) else "") + self.regola(p))
        self.invia_note(p, note)
        self.aggiorna_pannello(chat)
        return "ok"

    def diventa_prenotata(self, p):
        """Una ricetta da prenotare risulta prenotata fuori dal bot: da qui si anticipa quella prenotazione.
        CupError se la prenotazione non si legge (il chiamante lo tratta come un errore del portale)."""
        try:
            att = self.portale(cup_http.cerca, p["cf"], p["nre"])
        except (cup_http.NonTrovata, cup_http.NonAttiva) as e:
            raise cup_http.CupError(f"la ricetta risulta gia' prenotata, ma non trovo la prenotazione attiva ({e})")
        if self.chiudi_incerta(p, att):  # era la prenotazione del bot con esito incerto: gia' detto tutto
            p["attuale"] = pren_to_dict(att)
            p.pop("da_prenotare", None)
            p.update(notificati={}, ignorati=[], tentati_auto=[])
            self.scarta(p["id"])
            self.salva(p, "attuale", "da_prenotare", "notificati", "ignorati", "tentati_auto")
            self.fissa_prima(p)
            self.aggiorna_pannello(p["chat_id"])
            return
        auto = bool(p.get("auto"))
        p["attuale"] = pren_to_dict(att)
        p.pop("da_prenotare", None)
        # una prenotazione fatta a mano non si sposta da sola: la conferma automatica la riaccende l'utente
        p.update(notificati={}, ignorati=[], tentati_auto=[], auto=None)
        self.scarta(p["id"])
        self.salva(p, "attuale", "da_prenotare", "notificati", "ignorati", "tentati_auto", "auto")
        self.fissa_prima(p)
        self.dire(p, descrivi_prenotazione(att, "La ricetta risulta prenotata") +
                  "\n\nDa ora cerco date prima di questa." +
                  ("\nHo spento la conferma automatica: se vuoi, riattivala con /auto." if auto else "") +
                  "\n\n" + self.regola(p))
        self.aggiorna_pannello(p["chat_id"])

    def chiudi_incerta(self, p, att):
        """Dopo un esito incerto, la prima prenotazione letta dal portale dice com'e' andata: all'utente
        data, ora e luogo. True se era proprio la data tentata."""
        inc = p.get("incerta")
        if not inc:
            return False
        p.pop("incerta")
        self.salva(p, "incerta")
        fatta = att.quando.isoformat() == inc["quando"] and att.luogo.key() == inc["luogo"]
        if fatta:
            p.pop("auto_sospesa", None)  # prenotata: la conferma automatica non serve piu', la riaccende l'utente
            if inc.get("note"):
                p["note"] = {"quando": att.quando.isoformat(), "righe": inc["note"]}
            else:
                p.pop("note", None)
            self.salva(p, "auto_sospesa", "note")
            anticipo = in_tutto(p, att)
            self.dire(p, descrivi_prenotazione(att, "✅ Verificato: la conferma di prima e' andata a buon fine") +
                      (f"\n\n{anticipo}" if anticipo else "") +
                      "\n\nArriveranno SMS/email dal CUP con il promemoria. La conferma automatica resta spenta: "
                      "riattivala con /auto se vuoi.")
            self.invia_note(p, inc.get("note") or [])
        else:
            self.dire(p, "ℹ️ Verificato: la conferma di prima non e' andata a buon fine.\n\n" +
                      descrivi_prenotazione(att, "La prenotazione resta") + self.ripristina_auto(p))
        log.info("esito incerto %s/%s verificato: %s", uid(p["chat_id"]), p["id"], "fatta" if fatta else "non fatta")
        return fatta

    def aggiorna_note(self, p, att, righe):
        """Le note che il portale mostra per la prenotazione attuale (lette dall'elenco a ogni controllo): se sono
        nuove o cambiate si salvano e si mandano intere; quelle di un'altra data non valgono piu'.
        righe None: il controllo non le ha lette, non si tocca niente."""
        if righe is None:
            return
        quando, vecchie = att.quando.isoformat(), p.get("note") or {}
        if righe and vecchie != {"quando": quando, "righe": righe}:
            p["note"] = {"quando": quando, "righe": righe}
            self.salva(p, "note")
            self.invia_note(p, righe)
        elif not righe and vecchie and vecchie.get("quando") != quando:
            p.pop("note", None)
            self.salva(p, "note")

    def invia_note(self, p, righe):
        """Le note del CUP per intero, in un messaggio a parte (o piu' d'uno se sono lunghe)."""
        pezzi = pezzi_note(righe)
        for n, pezzo in enumerate(pezzi):
            intestazione = "📝 Note del CUP (leggile prima dell'appuntamento)" + (f" [{n + 1}/{len(pezzi)}]" if len(pezzi) > 1 else "")
            self.dire(p, f"{intestazione}:\n{pezzo}")

    def sospendi_auto(self, p):
        """Dopo un esito incerto niente altri tentativi automatici: decide l'utente."""
        if p.get("auto"):
            p["auto_sospesa"] = p["auto"]  # se la verifica dice che non e' successo nulla, si rimette com'era
            p["auto"] = None
            self.salva(p, "auto", "auto_sospesa")
            self.dire(p, "Per sicurezza ho disattivato la conferma automatica. Se la verifica mostra che non è "
                         "cambiato niente la riattivo da solo; altrimenti riattivala tu con /auto.")
        elif p.get("auto_sospesa") and not p.get("incerta"):  # resto di un episodio chiuso: ora l'automatica e' spenta
            p.pop("auto_sospesa")
            self.salva(p, "auto_sospesa")

    def ripristina_auto(self, p):
        """Dopo un esito incerto verificato "non fatto": la conferma automatica che l'utente aveva acceso torna
        com'era, se nel frattempo non l'ha cambiata lui. Ritorna il testo da aggiungere al messaggio, o ""."""
        prima = p.pop("auto_sospesa", None)
        if prima and not p.get("auto"):
            p["auto"] = prima
            self.salva(p, "auto", "auto_sospesa")
            return "\n\n⚡ Ho riattivato la conferma automatica."
        self.salva(p, "auto_sospesa")
        return ""

    # --- registrazione di una pratica ---------------------------------------------------
    def chiedi_cf(self, p, domanda=True):
        # se poi la ricetta riscritta e' la stessa, ricevi_nre rimette questi stati: un esito incerto blocca una
        # seconda prenotazione. Dopo una ricerca fallita si ripassa di qui senza nre: vale quello gia' messo da parte
        if p.get("nre"):
            p["da_modifica"] = {k: p[k] for k in ("nre", "incerta", "disdetta_incerta", *STATI_RICETTA) if k in p}
        p.pop("nre", None)  # la coppia CF+NRE si riforma solo a ricerca riuscita
        p.pop("attende_comune", None)
        p.pop("viste", None)  # le date e le sedi trovate erano della ricetta vecchia
        p.pop("luoghi", None)
        p.pop("incerta", None)  # l'esito incerto era della ricetta vecchia
        p.pop("disdetta_incerta", None)
        for k in STATI_RICETTA:
            p.pop(k, None)
        p.pop("ics", None)  # l'evento nel calendario e' della ricetta vecchia
        p.pop("non_trovata", None)
        p.pop("senza_sposta", None)
        p.pop("senza_sposta_avviso", None)
        self.scarta(p["id"])
        p.pop("libera", None)
        p.update(stato="cf", creato=time.time(), auto=None, notificati={}, ignorati=[], tentati_auto=[])
        self.store.save(p)
        if domanda:
            self.send(p["chat_id"], "Mandami il codice fiscale della persona a cui e' intestata la ricetta "
                                    "(16 caratteri, come sul promemoria). Oppure mandami il promemoria in PDF.")

    def esiti_da_parte(self, nre, pid=None):
        """Gli esiti incerti di questa ricetta messi da parte da un /modifica non finito di un'altra pratica: chi la
        aggiunge di nuovo li eredita, perche' bloccano una seconda prenotazione finche' il portale non e' verificato."""
        for x in self.store.tutte():
            vecchia = x.get("da_modifica") or {}
            if x["id"] != pid and vecchia.get("nre") == nre:
                esiti = {k: vecchia[k] for k in ("incerta", "disdetta_incerta") if k in vecchia}
                if esiti:
                    return esiti
        return {}

    def ricevi_cf(self, p, testo):
        cf = "".join(testo.split()).upper()
        if not cup_http.CF_RE.match(cf):
            self.send(p["chat_id"], "Non sembra un codice fiscale valido (16 caratteri, es. RSSMRA80A01L219X). Riprova.")
            return
        p.update(cf=cf, stato="nre")
        self.store.save(p)
        self.send(p["chat_id"], "Ora il numero della ricetta elettronica (NRE): 15 caratteri, di solito inizia con "
                                "010A. Lo trovi sotto il codice a barre della ricetta o sul promemoria della prenotazione.")

    def ricevi_nre(self, p, testo):
        chat = p["chat_id"]
        nre = "".join(testo.split()).upper()
        if not cup_http.NRE_RE.match(nre):
            self.send(chat, "Il numero ricetta deve avere 15 caratteri (es. 010A12345678901). Riprova.")
            return
        recenti = [t for t in self.ricerche_fallite.get(chat, []) if t > time.time() - 86400]
        self.ricerche_fallite[chat] = recenti
        if len(recenti) >= MAX_RICERCHE_FALLITE:
            self.send(chat, "Troppe ricerche non riuscite oggi. Riprova domani.")
            return
        self.send(chat, "Cerco la ricetta sul portale CUP…")
        try:
            att, cosa = self.cerca_ricetta(p["cf"], nre)
        except cup_http.NonAttiva as e:
            recenti.append(time.time())
            self.send(chat, f"La prenotazione di questa ricetta non e' attiva ({e}).")
            self.chiedi_cf(p)
            return
        except cup_http.NonTrovata as e:
            recenti.append(time.time())
            self.send(chat, f"Il portale non accetta questa ricetta con questo codice fiscale ({e}).")
            self.chiedi_cf(p)
            return
        except (cup_http.CupError, requests.RequestException) as e:
            self.send(chat, f"Il portale CUP non risponde ({cup_http.descrivi(e)}). Rimandami il numero ricetta tra "
                            "qualche minuto.")
            return
        altre = [x for x in self.store.della_chat(chat) if x["id"] != p["id"]]
        attuale = pren_to_dict(att) if att else senza_prenotazione(cosa)
        # i contatti si chiedono una volta per ricetta: dopo /modifica non si richiedono (si cambiano con /contatti)
        chiedi = not p.get("contatti_chiesti")
        vecchia = p.pop("da_modifica", None) or {}
        p.update(vecchia if vecchia.get("nre") == nre else self.esiti_da_parte(nre, p["id"]))
        p.update(nre=nre, prima=prima_con(p, attuale), attuale=attuale,
                 stato="email" if chiedi else "nome" if altre and not p.get("nome") else "sede")
        if chiedi:
            p["contatti_chiesti"] = True
        if att:
            p.pop("da_prenotare", None)
        else:
            p["da_prenotare"] = True
        try:
            self.store.save(p)
        except storemod.GiaRegistrata:
            self.send(chat, "Questa ricetta e' gia' seguita dal bot (in questa o in un'altra chat).")
            self.chiedi_cf(self.store.get(p["id"]))
            return
        if att:
            self.send(chat, descrivi_prenotazione(att, "Ho trovato la prenotazione"))
        else:
            self.send(chat, f"Ho trovato la ricetta: non e' ancora prenotata.\n🩺 {cosa or 'la prestazione della ricetta'}\n\n"
                            "Cerco il primo appuntamento libero e ti avviso con il pulsante Prenota. Dopo la "
                            "prenotazione continuo a cercare date ancora prima.")
        if p["stato"] == "email":
            self.chiedi_email(p)
        elif p["stato"] == "nome":
            self.send(chat, "Come chiamo questa ricetta nei messaggi? Per esempio: Papà, Mamma, Nonna.")
        else:
            self.chiedi_sede(p, attuale_di(p))

    # --- contatti per il CUP (facoltativi): email e cellulare del modulo di prenotazione --------------
    def pulsanti_contatto(self, p, stessi=False):
        """Salta (e "Usa gli stessi contatti"): portano il passo, un pulsante di un passo gia' superato non vale."""
        pv = f"{p['id']}:{versione(p)}"
        righe = []
        altri = contatti_da_altra(self.store.della_chat(p["chat_id"]), p["id"]) if stessi else {}
        if altri:
            righe.append([{"text": f"Usa gli stessi contatti ({descr_contatti(altri)})",
                           "callback_data": f"ct:{pv}:stessi:{p['stato']}"}])
        righe.append([{"text": "Salta", "callback_data": f"ct:{pv}:salta:{p['stato']}"}])
        return righe

    def chiedi_email(self, p):
        self.send(p["chat_id"], "📧 Facoltativo: un indirizzo email a cui il CUP ti manda la conferma e il promemoria "
                                "della visita. Lo scrivo nel modulo di prenotazione del portale e lo conservo cifrato; "
                                "il messaggio lo cancello dalla chat. Scrivimelo, oppure tocca Salta.",
                  self.pulsanti_contatto(p, stessi=True))

    def chiedi_cellulare(self, p):
        self.send(p["chat_id"], "📱 Facoltativo: un cellulare per gli SMS del CUP (conferma e promemoria). Lo metto "
                                "nel modulo di prenotazione al posto del numero che propone il portale. Scrivimelo "
                                "(es. 333 123 4567), oppure tocca Salta.", self.pulsanti_contatto(p))

    def ricevi_email(self, p, testo):
        email = norm_email(testo)
        if not email:
            self.send(p["chat_id"], "Non sembra un indirizzo email valido (es. nome@gmail.com). Riscrivilo, oppure "
                                    "tocca Salta.", self.pulsanti_contatto(p, stessi=True))
            return
        p.update(email=email, stato="cellulare")
        self.store.save(p)
        self.send(p["chat_id"], f"Ok, email salvata: {maschera_email(email)} (ho tolto il messaggio dalla chat).")
        self.chiedi_cellulare(p)

    def ricevi_cellulare(self, p, testo):
        cellulare = norm_cellulare(testo)
        if not cellulare:
            self.send(p["chat_id"], "Non sembra un cellulare italiano (inizia con 3, es. 333 123 4567). Riscrivilo, "
                                    "oppure tocca Salta.", self.pulsanti_contatto(p))
            return
        p["cellulare"] = cellulare
        self.send(p["chat_id"], f"Ok, cellulare salvato: {maschera_cellulare(cellulare)} (ho tolto il messaggio "
                                "dalla chat).")
        self.chiedi_nome_o_sede(p)

    def chiedi_nome_o_sede(self, p):
        """Dopo i contatti la registrazione continua come prima: il nome (se nella chat ci sono altre ricette)
        e dove cercare."""
        altre = [x for x in self.store.della_chat(p["chat_id"]) if x["id"] != p["id"]]
        p["stato"] = "nome" if altre and not p.get("nome") else "sede"
        self.store.save(p)
        if p["stato"] == "nome":
            self.send(p["chat_id"], "Come chiamo questa ricetta nei messaggi? Per esempio: Papà, Mamma, Nonna.")
        else:
            self.chiedi_sede(p, attuale_di(p))

    def mostra_contatti(self, p):
        pv = f"{p['id']}:{versione(p)}"
        c = contatti_di(p)
        righe = [[{"text": "✏️ Email", "callback_data": f"ct:{pv}:email"},
                  {"text": "✏️ Cellulare", "callback_data": f"ct:{pv}:cell"}]]
        togli = ([{"text": "🗑 Togli l'email", "callback_data": f"ct:{pv}:viaemail"}] if c.get("email") else []) + \
            ([{"text": "🗑 Togli il cellulare", "callback_data": f"ct:{pv}:viacell"}] if c.get("cellulare") else [])
        if togli:
            righe.append(togli)
        self.dire(p, "📇 Contatti per il CUP\n"
                     f"📧 Email: {maschera_email(c['email']) if c.get('email') else 'nessuna'}\n"
                     f"📱 Cellulare: {maschera_cellulare(c['cellulare']) if c.get('cellulare') else 'nessuno'}\n\n"
                     "Li scrivo nel modulo di prenotazione del portale: il CUP ci manda la conferma, il promemoria e "
                     "gli SMS. Senza, il CUP usa i recapiti che ha gia'.", righe)

    def ricevi_contatto(self, p, testo):
        """Email o cellulare nuovi, scritti dopo "✏️" in /contatti (il messaggio e' gia' cancellato)."""
        campo = p["attende_contatto"]["campo"]
        valore = norm_email(testo) if campo == "email" else norm_cellulare(testo)
        if not valore:
            self.dire(p, "Non sembra un indirizzo email valido (es. nome@gmail.com): riscrivilo." if campo == "email"
                      else "Non sembra un cellulare italiano (inizia con 3, es. 333 123 4567): riscrivilo.")
            return
        p[campo] = valore
        p.pop("attende_contatto", None)
        self.salva(p, campo, "attende_contatto")
        self.dire(p, "Fatto: " + (f"email {maschera_email(valore)}" if campo == "email" else
                                  f"cellulare {maschera_cellulare(valore)}") +
                  ". La uso dalla prossima prenotazione (ho tolto il messaggio dalla chat).")

    def on_contatti(self, p, azione, passo=None):
        """Pulsanti "ct": Salta e "Usa gli stessi contatti" nella registrazione (solo nel passo in cui sono stati
        mandati), cambia e togli da /contatti."""
        if azione in ("email", "cell") and self.in_registrazione(p["chat_id"]):
            self.dire(p, "Completa prima la registrazione della ricetta (o /cancella per annullarla), poi /contatti.")
            return
        if azione in ("salta", "stessi") and p["stato"] in ("email", "cellulare") and passo == p["stato"]:
            if azione == "stessi" and p["stato"] == "email":
                altri = contatti_da_altra(self.store.della_chat(p["chat_id"]), p["id"])
                if altri:
                    p.update(altri)
                    self.send(p["chat_id"], f"Ok, uso gli stessi contatti: {descr_contatti(altri)}.")
                    self.chiedi_nome_o_sede(p)
                    return
            if p["stato"] == "email":
                p["stato"] = "cellulare"
                self.store.save(p)
                self.chiedi_cellulare(p)
            else:
                self.chiedi_nome_o_sede(p)
        elif azione in ("email", "cell") and p["stato"] in ("attivo", "pausa"):
            campo = "email" if azione == "email" else "cellulare"
            p["attende_contatto"] = {"campo": campo, "ts": time.time()}
            self.salva(p, "attende_contatto")
            self.dire(p, "Scrivimi la nuova email (es. nome@gmail.com)." if campo == "email" else
                      "Scrivimi il nuovo cellulare (es. 333 123 4567).")
        elif azione in ("viaemail", "viacell") and p["stato"] in ("attivo", "pausa"):
            campo = "email" if azione == "viaemail" else "cellulare"
            p.pop(campo, None)
            self.salva(p, campo)
            self.dire(p, ("Ho tolto l'email" if campo == "email" else "Ho tolto il cellulare") +
                      ": nel modulo del portale resta quello che propone il CUP.")

    def cerca_ricetta(self, cf, nre):
        """(prenotazione, None) se la ricetta ha un appuntamento attivo; (None, prestazione) se e' da prenotare.
        NonTrovata se il portale non accetta la ricetta. Per una ricetta da prenotare si fa solo il passo
        "Ricerca" della prenotazione nuova: non apre gli appuntamenti, non blocca date."""
        try:
            return self.portale(cup_http.cerca, cf, nre), None
        except cup_http.NonAttiva as e:
            if not e.solo_disdette():
                raise  # erogata o in un altro stato: non e' una ricetta da prenotare
            nessuna = e
        except cup_http.NonTrovata as e:
            nessuna = e
        try:
            return None, self.portale(cup_http.nuova, cf, nre)
        except cup_http.GiaPrenotata:
            # il portale la considera gia' prenotata ma non c'e' una prenotazione attiva da spostare
            raise cup_http.NonTrovata(f"la ricetta risulta gia' usata, ma senza una prenotazione attiva: {nessuna}")

    def ricevi_nome(self, p, testo):
        nome = " ".join(testo.split())[:20]
        compatto = "".join(nome.split()).upper()
        if not nome or nome.startswith("/") or cup_http.CF_RE.match(compatto) or cup_http.NRE_RE.match(compatto):
            self.send(p["chat_id"], "Scrivi un nome breve, per esempio: Papà.")
            return
        p.update(nome=nome, stato="sede")
        self.store.save(p)
        self.chiedi_sede(p, attuale_di(p))

    def chiedi_sede(self, p, att):
        pv = f"{p['id']}:{versione(p)}"
        if da_prenotare(p):  # nessuna sede di riferimento: un comune scelto o dove propone il CUP
            self.dire(p, "Dove cerco il primo appuntamento?\n(Con un comune allargo la ricerca con \"Estendi area\" "
                         "del portale: il controllo e' piu' lento ma vede anche le altre aziende sanitarie. \"Dove "
                         "propone il CUP\" guarda le sedi che il portale propone per questa ricetta.)",
                      [[{"text": "Un comune…", "callback_data": f"sede:{pv}:altro"}],
                       [{"text": "Torino e prima cintura", "callback_data": f"sede:{pv}:cintura"}],
                       [{"text": "Dove propone il CUP", "callback_data": f"sede:{pv}:tutte"}]])
            return
        righe = [[{"text": f"Solo {att.luogo.sede}", "callback_data": f"sede:{pv}:sede"}]]
        if cup_http.comune(att.luogo):
            righe.append([{"text": f"Solo il comune di {cup_http.comune(att.luogo).title()}", "callback_data": f"sede:{pv}:comune"}])
        if cup_http.provincia(att.luogo):
            righe.append([{"text": f"Solo la provincia ({cup_http.provincia(att.luogo)})", "callback_data": f"sede:{pv}:provincia"}])
        righe.append([{"text": "Un altro comune…", "callback_data": f"sede:{pv}:altro"}])
        righe.append([{"text": "Torino e prima cintura", "callback_data": f"sede:{pv}:cintura"}])
        righe.append([{"text": "Qualsiasi sede proposta dal CUP", "callback_data": f"sede:{pv}:tutte"}])
        self.dire(p, "Dove cerco le date?\n(Comune e provincia allargano la ricerca con \"Estendi area\" del "
                     "portale: il controllo e' piu' lento ma vede anche le altre aziende sanitarie.)", righe)

    def posto_libero(self, chat):
        """Una chat nuova si attiva solo se c'e' posto (il limite si ricontrolla all'attivazione)."""
        gia_attiva = any(x["stato"] in ("attivo", "pausa") for x in self.store.della_chat(chat))
        return gia_attiva or self.store.chat_count() < self.max_utenti

    def imposta_zona(self, p, zona):
        att = attuale_di(p)
        nuova = p["stato"] in REGISTRAZIONE
        if nuova and not self.posto_libero(p["chat_id"]):
            self.dire(p, "Mi dispiace, nel frattempo i posti sono finiti: al momento non accetto nuovi utenti.")
            return
        p["zona"] = zona
        p.pop("stessa_sede", None)
        p.pop("attende_comune", None)
        if nuova:
            p.update(stato="attivo", prossimo=time.time() + 60)
            p.pop("guida", None)  # attivata dalla chat: il percorso guidato dell'app non vale piu'
        self.salva(p, "zona", "stessa_sede", "attende_comune", "stato", "prossimo", "guida")
        quale = "data libera" if da_prenotare(p) else f"data prima del {fmt(att.quando)}"
        self.dire(p, f"Ok: cerco {descr_zona(zona, att)}." +
                  (f"\n\nFatto! Controllo ogni {self.intervallo_di(p['chat_id'])} minuti e ti scrivo appena esce una "
                   f"{quale}.\n\n{AIUTO}" if nuova else ""))
        self.aggiorna_pannello(p["chat_id"], nuovo=nuova)

    def ricevi_comune(self, p, testo):
        comune = " ".join(testo.split()).upper()
        if not COMUNE_RE.match(comune):
            self.send(p["chat_id"], "Scrivi solo il nome del comune, per esempio: Torino.")
            return
        if not cup_http.comune_noto(comune, p.get("luoghi", [])):
            self.send(p["chat_id"], f"Non trovo «{titolo(comune)}» tra i comuni del Piemonte: controlla come è scritto "
                                    "e riscrivilo.")
            return
        self.imposta_zona(p, {"tipo": "comune", "valore": comune})

    def chiedi_auto(self, p):
        pv = f"{p['id']}:{versione(p)}"
        righe = [[{"text": "✅ Attiva", "callback_data": f"auto:{pv}:1"},
                  {"text": "Disattiva" if p.get("auto") else "Lascia disattivata", "callback_data": f"auto:{pv}:0"}]]
        self.dire(p, (AUTO_TESTO_NUOVA if da_prenotare(p) else AUTO_TESTO) + f"\n\nStato attuale: {auto_descr(p)}.", righe)

    def privacy(self):
        return PRIVACY + (f"\n\nGestore del bot: {self.contatto}" if self.contatto else "")

    # --- azioni su una pratica (dopo la scelta, se ce n'e' piu' d'una) ------------------
    AZIONI = ("sede", "auto", "pausa", "riprendi", "modifica", "cancella", "controlla", "date", "menu", "calendario",
              "calpausa", "escluse", "contatti")

    def esegui(self, azione, p):
        if azione == "sede":
            if p.get("attuale"):
                self.chiedi_sede(p, attuale_di(p))
        elif azione == "auto":
            self.chiedi_auto(p)
        elif azione == "pausa":
            p.update(stato="pausa", pausa_da=time.time())
            self.salva(p, "stato", "pausa_da")
            self.aggiorna_pannello(p["chat_id"])
        elif azione == "controlla":
            self.controlla_ora(p)
        elif azione in ("calendario", "calpausa"):  # calpausa: "Metti in pausa e scarica"
            if azione == "calpausa" and p["stato"] == "attivo" and not self.niente_calendario(p):
                self.esegui("pausa", p)
            self.manda_calendario(p)
        elif azione == "date":
            self.mostra_date(p)
        elif azione == "escluse":
            self.mostra_escluse(p)
        elif azione == "contatti":
            self.mostra_contatti(p)
        elif azione == "menu":  # dal pannello compatto: la scheda di una ricetta con i suoi pulsanti
            self.dire(p, self.scheda(p), self.pulsanti_ricetta(p))
        elif azione == "riprendi":
            p.update(stato="attivo", prossimo=time.time(), errori=0)
            p.pop("libera", None)
            p.pop("non_trovata", None)  # il prossimo controllo rilegge la prenotazione
            try:
                self.salva(p, "stato", "prossimo", "errori", "libera", "non_trovata")
            except storemod.GiaRegistrata:
                self.dire(p, "Nel frattempo questa ricetta e' stata registrata da un'altra chat: non posso riattivarla.")
                return
            self.aggiorna_pannello(p["chat_id"])
        elif azione == "modifica":
            self.scarta(p["id"])
            self.chiedi_cf(p)
        elif azione == "cancella":
            self.dire(p, f"Cancello i dati di questa ricetta ({self.nome(p)})? I suoi controlli si fermano.",
                      [[{"text": "Si', cancella", "callback_data": f"del:{p['id']}:{versione(p)}:1"},
                        {"text": "No", "callback_data": f"del:{p['id']}:{versione(p)}:0"}]])

    # --- sedi escluse ---------------------------------------------------------------------
    def _cambia_escluse(self, p, cambia):
        """Cambia l'elenco delle escluse dentro la transazione (la Mini App scrive lo stesso campo) e riallinea p."""
        def fn(fresca):
            nuove = cambia(list(fresca.get("escluse") or []))
            if nuove:
                fresca["escluse"] = nuove
            else:
                fresca.pop("escluse", None)
        self.store.modifica(p["id"], fn)
        fresca = self.store.get(p["id"]) or {}
        if fresca.get("escluse"):
            p["escluse"] = fresca["escluse"]
        else:
            p.pop("escluse", None)

    def sede_da_tag(self, p, tag):
        """La sede {"sede", "comune"} con questa etichetta tra quelle che il bot ha visto per p (anche senza offerta)."""
        viste = [{"sede": l["sede"], "comune": l.get("comune", "")} for l in p.get("luoghi", [])]
        att = attuale_di(p)
        if att and att.luogo.sede:
            viste.append({"sede": att.luogo.sede, "comune": cup_http.comune(att.luogo)})
        o = self.offerte.get(p["id"])
        viste += [{"sede": x.luogo.sede, "comune": cup_http.comune(x.luogo)} for x in (o["slots"] if o else [])]
        return next((x for x in viste if tag_sede(x) == tag), None)

    def escludi_sede(self, p, sede, comune=""):
        """Da ora le date in questa sede non si propongono ne' si prenotano da soli, qualunque sia la zona.
        True se l'ha esclusa."""
        voce = {"sede": sede, "comune": comune}
        gia = p.get("escluse") or []
        if any(tag_sede(x) == tag_sede(voce) for x in gia):
            self.dire(p, f"{titolo(sede)} è già tra le sedi escluse. /escluse per vederle.")
            return False
        if len(gia) >= cup_http.ESCLUSE_MAX:
            self.dire(p, f"Puoi escludere al massimo {cup_http.ESCLUSE_MAX} sedi: /escluse per rimetterne qualcuna.")
            return False
        if zona_svuotata(p, voce):
            self.dire(p, f"{titolo(sede)} è proprio dove cerco: se la escludo non trovo più date. Se non ci vuoi "
                         "andare, cambia prima dove cerco (🔎 Dove cerco).")
            return False
        self._cambia_escluse(p, lambda elenco: cup_http.coppie_sedi_norm(
            [x for x in elenco if tag_sede(x) != tag_sede(voce)] + [voce], cup_http.ESCLUSE_MAX))
        self.dire(p, f"🚫 Non ti propongo più date in {titolo(sede)}" + (f" ({titolo(comune)})" if comune else "") +
                  f" per {self.nome(p)}. Per rimetterla o vedere le altre: /escluse.",
                  [[{"text": "↩️ Rimettila", "callback_data": f"es:{p['id']}:{tag_sede(voce)}"}]])
        self.aggiorna_pannello(p["chat_id"])
        return True

    def rimetti_sede(self, p, tag):
        voce = next((x for x in p.get("escluse") or [] if tag_sede(x) == tag), None)
        if not voce:
            self.dire(p, "Questa sede non è più tra quelle escluse.")
            return
        self._cambia_escluse(p, lambda elenco: [x for x in elenco if tag_sede(x) != tag])
        self.dire(p, f"↩️ Ho rimesso {titolo(voce['sede'])}: dal prossimo controllo ti propongo anche le sue date.")
        self.aggiorna_pannello(p["chat_id"])

    def mostra_escluse(self, p):
        gia = p.get("escluse") or []
        if not gia:
            self.dire(p, f"Nessuna sede esclusa per {self.nome(p)}. Quando ti propongo una data, tocca "
                         "🚫 Non voglio… per non vedere più quella sede.")
            return
        nomi = nomi_sedi(gia)
        elenco = "\n".join(f"• {n}" for n in nomi)
        self.dire(p, f"🚫 Sedi escluse · {self.nome(p)}\nNon ti propongo né prenoto da solo date in:\n{elenco}",
                  [[{"text": f"↩️ Rimetti {n}"[:60], "callback_data": f"es:{p['id']}:{tag_sede(x)}"}]
                   for n, x in zip(nomi, gia)][:MAX_PULSANTI])

    def niente_calendario(self, p):
        """Perche' la prenotazione non va nel calendario ("" se ci va, pausa a parte): non c'e', il portale non
        la trova piu', e' passata o c'e' un esito da verificare (che solo i controlli attivi chiudono)."""
        att = attuale_di(p)
        if not att or da_prenotare(p):
            return "🗓 Non c'è ancora una prenotazione da mettere nel calendario."
        quando = riepilogo_visita(att)
        if p.get("non_trovata"):
            return ("🗓 Il portale non trova più questa prenotazione: non la metto nel calendario. /riprendi per "
                    f"riprovare a leggerla.\n\nL'ultima che ho visto:\n{quando}")
        if att.quando <= adesso():
            return f"🗓 Questa visita è già passata:\n{quando}"
        if sospesa(p):
            return ("🗓 Prima va verificata la prenotazione in sospeso: " +
                    ("riprendi i controlli e, dopo la verifica, rimetti in pausa e scarica il file."
                     if p["stato"] == "pausa" else "la verifico al prossimo controllo, poi potrai scaricare il file.") +
                    f"\n\nLa prenotazione verificata:\n{quando}")
        return ""

    def manda_calendario(self, p):
        """Il file .ics della prenotazione, da aprire sul telefono. Solo con i controlli in pausa: finche' il bot
        cerca puo' spostare la visita, e l'evento nel calendario resterebbe con la data vecchia."""
        fresca = self.store.get(p["id"])  # la pausa riletta: la Mini App puo' aver appena ripreso i controlli
        if fresca is None:  # la ricetta e' stata cancellata nel frattempo: niente file per una chat che non la segue piu'
            return
        p = fresca
        motivo = self.niente_calendario(p)
        if motivo:
            self.dire(p, motivo)
            return
        att = attuale_di(p)
        quando = riepilogo_visita(att)
        if p["stato"] != "pausa":
            self.dire(p, "🗓 Il file per il calendario lo scarichi solo con i controlli in pausa: finché cerco date "
                         "migliori posso spostare la visita, e nel calendario resterebbe la data vecchia.\n\n"
                         f"La prenotazione adesso:\n{quando}",
                      [[{"text": "⏸ Metti in pausa e scarica", "callback_data": f"sc:calpausa:{p['id']}:{versione(p)}"}]])
            return
        didascalia = (f"🗓 La visita per il calendario:\n{quando}\n\nApri il file e aggiungi l'evento: ha indirizzo, "
                      "link a Maps e note del CUP. Se riprendi i controlli e la visita si sposta, metti in pausa e "
                      "scarica il file nuovo e cancella l'evento vecchio.")
        if len(self.store.della_chat(p["chat_id"])) > 1:
            didascalia = f"[{self.nome(p)}] {didascalia}"
        r = self.tg("sendDocument", chat_id=p["chat_id"], caption=didascalia[:1000],
                    files={"document": (f"visita-{att.quando:%Y-%m-%d-%H%M}.ics", ics_evento(p), "text/calendar")})
        if not r.get("ok"):
            self.dire(p, "🗓 Non sono riuscito a mandarti il file: riprova tra poco con /calendario.")
            return
        p["ics"] = att.quando.isoformat()
        self.salva(p, "ics")
        self.aggiorna_pannello(p["chat_id"])

    def mostra_date(self, p):
        """Le date dell'ultimo controllo in chat, ognuna con Prenota: come "Date disponibili" della Mini App,
        per chi non la usa. Si prenota solo dopo una conferma con data, ora e luogo (e se e' fuori zona o
        dopo la prenotazione attuale, lo dice)."""
        viste = p.get("viste") or []
        if not viste:
            self.dire(p, "Nessuna data trovata finora: arrivano con il prossimo controllo.")
            return
        r = p.get("riassunto") or {}
        s = self.sessioni.get(p["id"])
        fresche = bool(s) and time.time() - s["ts"] <= TTL_OFFERTA
        att, token = attuale_di(p), secrets.token_hex(4)
        gruppi = gruppi_date(p, viste)
        testo, bottoni, chiavi, elencate = [f"📅 Date trovate · {self.nome(p)}"], [], [], 0
        pieno = False  # il testo non ci sta piu': le altre date restano solo nei pulsanti
        for nome_gruppo, voci in gruppi:
            if not voci:
                continue
            if not pieno:
                testo += ["", nome_gruppo]
            for v in voci:
                q = datetime.fromisoformat(v["q"])
                luogo = cup_http.Luogo(v["sede"], v["amb"], v["ind"])
                riga = f"• {fmt(q)} · {titolo(v['sede'])}, {indirizzo(luogo)}"
                pieno = pieno or elencate >= MAX_RIGHE_DATE or sum(len(x) + 1 for x in testo) + len(riga) > TESTO_DATE_MAX
                if not pieno:
                    testo.append(riga)
                    elencate += 1
                if fresche and v.get("sel") and v.get("k") and q != att.quando and len(chiavi) < MAX_DATE_CHAT:
                    bottoni.append([{"text": f"Prenota {fmt(q)} · {titolo(v['sede'])}"[:60],
                                     "callback_data": f"vd:{p['id']}:{token}:{len(chiavi)}"}])
                    chiavi.append(v["k"])
        if len(viste) > elencate:
            testo.append(f"…e altre {len(viste) - elencate}" + (", nei pulsanti qui sotto." if fresche else "."))
        quando = f" delle {orario(r['ts']):%H:%M}" if r.get("ts") else ""
        if fresche:
            testo += ["", f"Dal controllo{quando}: per ogni sede la prima data che il CUP propone. Si possono "
                          f"prenotare fino alle {orario(s['ts'] + TTL_OFFERTA):%H:%M}: tocca una data, ti chiedo conferma."]
            self.date_mostrate[p["id"]] = {"token": token, "ts": s["ts"], "chiavi": chiavi,
                                           "att": (p.get("attuale") or {}).get("quando")}
        else:
            testo += ["", f"Dal controllo{quando}: sono passati più di {TTL_OFFERTA // 60} minuti e il CUP potrebbe "
                          "averle già date ad altri. Per prenotarne una serve un controllo nuovo."]
            bottoni.append([{"text": "🔄 Controlla ora", "callback_data": f"sc:controlla:{p['id']}:{versione(p)}"}])
        self.dire(p, "\n".join(testo), bottoni or None)

    def data_mostrata(self, p, token, indice):
        """La data numero `indice` dell'ultimo elenco in chat, se l'elenco e' ancora quello e ancora valido."""
        d = self.date_mostrate.get(p["id"])
        if not d or d["token"] != token or not indice.isdecimal() or int(indice) >= len(d["chiavi"]):
            self.dire(p, "Questo elenco non e' piu' valido: /date per quello nuovo.")
            return None, None
        s = self.sessioni.get(p["id"])
        if not s or s["ts"] != d["ts"]:
            self.dire(p, "Nel frattempo c'e' stato un controllo nuovo: /date per le date aggiornate.")
            return None, None
        if time.time() - d["ts"] > TTL_OFFERTA:
            self.dire(p, "Queste date sono di un controllo di più di 20 minuti fa: tocca 🔄 Controlla ora e riprova.")
            return None, None
        chiave = d["chiavi"][int(indice)]
        v = next((x for x in p.get("viste") or [] if x.get("k") == chiave), None)
        if not v:
            self.dire(p, "Questa data non c'e' piu' tra quelle trovate: /date per l'elenco nuovo.")
            return None, None
        return d, v

    def chiedi_conferma_data(self, p, token, indice):
        d, v = self.data_mostrata(p, token, indice)
        if not v:
            return
        q, att = datetime.fromisoformat(v["q"]), attuale_di(p)
        luogo = cup_http.Luogo(v["sede"], v["amb"], v["ind"])
        dove = f"📅 {fmt(q)}\n📍 {titolo(v['sede'])}, {indirizzo(luogo)}\n🗺 {maps_url(luogo)}"
        fuori = "\n\n⚠️ È fuori dalla zona in cui cerchi." if not v["area"] else ""
        if da_prenotare(p):
            testo = (f"Prenoto {self.nome(p)} qui?\n\n{dove}{fuori}\n\nSe poi non si può andare, va disdetta almeno 2 "
                     "giorni lavorativi prima.")
        else:
            rispetto = "PRIMA" if q < att.quando else "⚠️ DOPO"
            testo = (f"Sposto la prenotazione di {self.nome(p)} qui?\n\n{dove}\n\nÈ {rispetto} della data attuale "
                     f"({fmt(att.quando)}), che si perde.{fuori}")
        self.dire(p, testo, [[{"text": "✅ Sì, prenota" if da_prenotare(p) else "✅ Sì, sposta",
                                "callback_data": f"vs:{p['id']}:{token}:{indice}"},
                               {"text": "No", "callback_data": f"vn:{p['id']}"}]])

    def conferma_data(self, p, token, indice):
        d, v = self.data_mostrata(p, token, indice)
        if not v:
            return
        if p["stato"] not in ("attivo", "pausa"):
            self.dire(p, "Registrazione non completa: non posso prenotare.")
            return
        self.date_mostrate.pop(p["id"], None)  # niente doppie prenotazioni dallo stesso elenco
        self.prenota_vista(p, v["k"], d["att"])

    def controlla_ora(self, p):
        ultimo = (p.get("ultimo") or {}).get("ts", 0)
        pausa = min(PAUSA_CONTROLLA, self.intervallo_di(p["chat_id"]) * 60)
        if self.offerta_valida(p["id"]):
            self.dire(p, "C'e' un'offerta aperta: usa i suoi pulsanti (o Ignora) prima di un nuovo controllo.")
        elif time.time() - ultimo < pausa:
            # ogni controllo tiene bloccata una data: niente controlli a raffica
            self.dire(p, f"Ultimo controllo alle {orario(ultimo):%H:%M}: il prossimo e' possibile dalle "
                         f"{orario(ultimo + pausa):%H:%M}.")
        else:
            self.dire(p, "Controllo in corso…")
            self.controlla(p, manuale=True)

    # --- pannello fissato: una sola vista, aggiornata sul posto -------------------------
    def regola(self, p):
        """La regola con cui il bot sta cercando, ripetuta in ogni avviso."""
        att = attuale_di(p)
        z = descr_zona(zona_di(p), att)
        return (f"🔎 {z[0].upper()}{z[1:]} · ⚡ " + ("prenoto da solo" if p.get("auto") else "decidi tu") +
                (f" · 📅 {descr_calendario(p)}" if calendario_di(p) else ""))

    def riassunto(self, p):
        r = p.get("riassunto")
        if p["stato"] == "pausa":
            return "⏸ Controlli in pausa"
        if not r:
            return "⏱ Primo controllo tra poco"
        ora = orario(r["ts"]).strftime("%H:%M")
        if r.get("errore"):
            return f"⏱ {ora} · il portale non ha risposto, riprovo da solo"
        if r.get("doppioni") and r.get("ciclo"):
            return f"⏱ {ora} · {r['doppioni']} appuntamenti: non cerco altre date"
        if r.get("doppioni"):
            return (f"⏱ {ora} · ⚠️ prenotata {r['doppioni']} volte: non cerco date. Tocca 🔄 Controlla ora per scegliere "
                    "in chat quale disdire")
        if r.get("senza_sposta"):
            return f"⏱ {ora} · prenotazione letta, ma non trovo il pulsante «Sposta»"
        att, zona = attuale_di(p), zona_di(p)
        pezzi = [("1 data trovata" if r['viste'] == 1 else f"{r['viste']} date trovate") + (" in Piemonte" if r.get("estesa") else "")]
        if area_breve(zona, att):
            pezzi.append(f"{r['area']} {area_breve(zona, att)}")
        if da_prenotare(p):
            pezzi.append(f"✅ {r['migliori']} prenotabili dove cerchi" if r["migliori"] else "nessuna dove cerchi")
        elif r["migliori"]:
            pezzi.append(f"✅ {r['migliori']} " + ("nei giorni che vuoi" if calendario_di(p) else "prima della tua"))
        elif r.get("prima_area") and area_breve(zona, att):
            pezzi.append(f"la prima {area_breve(zona, att)} e' {r['prima_area']}, dopo la tua")
        else:
            pezzi.append("nessuna nei giorni che vuoi" if calendario_di(p) else "nessuna prima della tua")
        return f"⏱ {ora} · " + ", ".join(pezzi)

    def scheda(self, p):
        if p["stato"] in REGISTRAZIONE or not p.get("attuale"):
            return f"👤 {self.nome(p)}\n📝 Registrazione in corso"
        att = attuale_di(p)
        if da_prenotare(p):
            righe = [f"👤 {self.nome(p)} — {prestazione(att.cosa) or 'ricetta'}",
                     "📅 da prenotare: cerco il primo appuntamento libero",
                     f"🔎 Cerco: {descr_zona(zona_di(p), att)}"]
        else:
            mancano = giorni_mancanti(att.quando, adesso())
            anticipo = riga_risparmio(p, att) if mancano else ""
            righe = [f"👤 {self.nome(p)} — {prestazione(att.cosa)}",
                     f"📅 {fmt(att.quando)}" + (f" · {mancano}" if mancano else ""),
                     *([f"     {anticipo}"] if anticipo else []),
                     f"📍 {titolo(att.luogo.sede)}, {indirizzo(att.luogo)}",
                     f"🗺 {maps_url(att.luogo)}",
                     f"🔎 Cerco: {descr_zona(zona_di(p), att)}"]
        if riga_sospesa(p):
            righe.insert(len(righe) - 1, riga_sospesa(p))
        if righe_note(p):
            note = " ".join(righe_note(p))
            righe.insert(len(righe) - 1, "📝 Note: " + (note if len(note) <= 700 else note[:700].rsplit(" ", 1)[0] +
                                                      "… (intere nel messaggio di prenotazione e nella Mini App)"))
        if cup_http.estensioni(zona_di(p)):
            righe.append("     (allargo la ricerca a tutto il Piemonte, poi filtro)")
        righe.append(f"⚡ Prenoto da solo: {auto_descr(p)}")
        if calendario_di(p):
            righe.append(f"📅 Giorni {descr_calendario(p)}")
        if calendario_vecchio(p):
            righe.append(CALENDARIO_VECCHIO)
        righe.append(self.riassunto(p))
        return "\n".join(righe)

    def pulsanti_ricetta(self, p):
        """I pulsanti di una ricetta: due righe di due (con nomi interi quattro in fila non ci stanno sul
        telefono) e, se l'ultimo controllo ha trovato date, quello per vederle e prenotarle."""
        v = versione(p)
        righe = [[{"text": "🔎 Dove cerco", "callback_data": f"sc:sede:{p['id']}:{v}"},
                  {"text": "⚡ Prenoto da solo", "callback_data": f"sc:auto:{p['id']}:{v}"}],
                 [{"text": "▶️ Riprendi" if p["stato"] == "pausa" else "⏸ Pausa",
                   "callback_data": f"sc:{'riprendi' if p['stato'] == 'pausa' else 'pausa'}:{p['id']}:{v}"},
                  {"text": "🔄 Controlla ora", "callback_data": f"sc:controlla:{p['id']}:{v}"}]]
        if p.get("viste"):
            n = len(p["viste"])
            righe.append([{"text": f"📅 {n} {'data trovata' if n == 1 else 'date trovate'}: vedi e prenota",
                           "callback_data": f"sc:date:{p['id']}:{v}"}])
        if p.get("attuale") and not da_prenotare(p) and not p.get("non_trovata"):
            righe.append([{"text": "🗓 Aggiungi al calendario", "callback_data": f"sc:calendario:{p['id']}:{v}"}])
        return righe

    def testo_pannello(self, chat):
        pratiche = self.store.della_chat(chat)
        if not pratiche:
            return None, None
        attive = [p for p in pratiche if p["stato"] in ("attivo", "pausa")]
        righe = []
        if len(pratiche) > PANNELLO_COMPLETO:
            # tante ricette: una riga e un pulsante ciascuna, il pulsante apre la scheda con tutti i suoi pulsanti
            for p in attive:
                righe.append([{"text": f"👤 {self.nome(p)}", "callback_data": f"sc:menu:{p['id']}:{versione(p)}"}])
            schede = [f"👤 {self.nome(p)} · " + (self.riassunto(p) if p.get("attuale") and p["stato"] not in REGISTRAZIONE
                                                  else "📝 Registrazione in corso") for p in pratiche]
            sotto = "\n\nTocca una ricetta per i suoi pulsanti."
        else:
            for p in attive:
                if len(pratiche) > 1:  # con piu' ricette, una riga col nome sopra i suoi pulsanti
                    righe.append([{"text": f"👤 {self.nome(p)}", "callback_data": "pn:nome"}])
                righe += self.pulsanti_ricetta(p)
            schede, sotto = [self.scheda(p) for p in pratiche], ""
        righe = righe[:MAX_PULSANTI]
        if self.webapp_url:
            righe = [[{"text": "📱 Apri l'app", "web_app": {"url": self.webapp_url}}]] + righe
        testo = f"📋 Le tue ricette · aggiornato alle {adesso():%H:%M}\n\n" + "\n\n".join(schede)
        if len(testo) + len(sotto) > 4000:
            testo = testo[:3900 - len(sotto)].rsplit("\n", 1)[0] + "\n…"
        testo += sotto
        return testo, righe

    def aggiorna_pannello(self, chat, nuovo=False, rapido=False):
        """Aggiorna il messaggio fissato; con nuovo=True lo rimanda in fondo alla chat e lo fissa di nuovo.
        rapido: durante una prenotazione, solo la modifica sul posto e al massimo 5 secondi di attesa di
        Telegram (se non riesce, il pannello si aggiorna a fine prenotazione)."""
        testo, righe = self.testo_pannello(chat)
        mid = self.store.pannello(chat)
        if rapido:
            if mid and testo:
                self.tg("editMessageText", attesa_tg=5, chat_id=chat, message_id=mid, text=testo[:4000],
                        reply_markup={"inline_keyboard": righe or []})
            return
        if not testo:
            if mid:
                self.tg("unpinChatMessage", chat_id=chat, message_id=mid)
                self.store.set_pannello(chat, None)
            return
        markup = {"inline_keyboard": righe or []}
        if mid and not nuovo:
            r = self.tg("editMessageText", chat_id=chat, message_id=mid, text=testo[:4000], reply_markup=markup)
            if r.get("ok") or "not modified" in (r.get("description") or ""):
                return
        if mid:
            self.tg("deleteMessage", chat_id=chat, message_id=mid)
        r = self.tg("sendMessage", chat_id=chat, text=testo[:4000], reply_markup=markup)
        nuovo_id = (r.get("result") or {}).get("message_id")
        if nuovo_id:
            self.tg("pinChatMessage", chat_id=chat, message_id=nuovo_id, disable_notification=True)
        self.store.set_pannello(chat, nuovo_id)

    def scegli(self, chat, azione, pratiche):
        righe = [[{"text": self.nome(p), "callback_data": f"sc:{azione}:{p['id']}:{versione(p)}"}]
                 for p in pratiche][:MAX_PULSANTI]
        if azione == "cancella":
            righe.append([{"text": "Tutte, e tutti i miei dati", "callback_data": "del:tutte:1"}])
        self.send(chat, "Per quale ricetta?", righe)

    # --- messaggi e pulsanti ------------------------------------------------------------
    def scarica_file(self, file_id):
        """I byte di un file mandato alla chat (b"" se Telegram non lo da')."""
        try:
            percorso = self.tg("getFile", attesa_tg=20, file_id=file_id).get("result", {}).get("file_path")
            if not percorso:
                return b""
            r = requests.get(f"https://api.telegram.org/file/bot{self.token}/{percorso}", timeout=30)
            return r.content if r.ok else b""
        except requests.RequestException as e:
            log.warning("download file fallito: %s", self.redact(e))
            return b""

    def ricevi_documento(self, msg):
        """Il promemoria PDF della ricetta mandato in chat: ne ricava codice fiscale e NRE e prosegue la
        registrazione. Il messaggio col PDF si cancella dalla chat (ha dati personali) e il file non si conserva."""
        chat, doc = msg["chat"]["id"], msg["document"]
        pratiche = self.store.della_chat(chat)
        if not pratiche:
            self.send(chat, "Scrivi /start per iniziare: poi potrai mandarmi il promemoria in PDF.")
            return
        reg = next((p for p in pratiche if p["stato"] in REGISTRAZIONE), None)
        if reg and reg["stato"] not in ("cf", "nre"):
            self.send(chat, "Completa prima la registrazione della ricetta (o /cancella per annullarla).")
            self.riprendi_registrazione(reg)
            return
        if not reg and self.piena(len(pratiche)):
            self.send(chat, f"Puoi seguire al massimo {self.max_pratiche} ricette. /cancella per toglierne una.")
            return
        if doc.get("mime_type") != "application/pdf" and not doc.get("file_name", "").lower().endswith(".pdf"):
            self.send(chat, "Questo file non è un PDF. Mandami il promemoria della ricetta in PDF, oppure scrivi "
                            "codice fiscale e numero ricetta.")
            return
        if doc.get("file_size", 0) > ricetta_pdf.MAX_BYTE:
            self.send(chat, "Il PDF è troppo grande (al massimo 3 MB).")
            return
        dati = self.scarica_file(doc["file_id"])
        self.tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])
        try:
            letto = ricetta_pdf.leggi(dati)
        except ricetta_pdf.PdfNonLeggibile as ex:
            letto, errore = None, str(ex)
        except Exception:
            log.error("lettura PDF fallita")
            letto, errore = None, "Non riesco a leggere questo PDF."
        if not dati and letto is None:
            errore = "Non sono riuscito a scaricare il PDF: riprova tra poco."
        if letto is None or not letto["cf"]:
            self.send(chat, (errore if letto is None else "Nel PDF non trovo il codice fiscale.") +
                      " Scrivimi i dati a mano.")
            if not reg:
                self.send(chat, "Nuova ricetta da seguire: tua o di un familiare che ti ha autorizzato.")
                self.chiedi_cf(self.store.new(chat))
            return
        p = reg
        if not p:
            p = self.store.new(chat)
            self.chiedi_cf(p, domanda=False)
        if letto["nre"]:
            p.update(cf=letto["cf"], stato="nre")
            self.store.save(p)
            self.send(chat, "Ho letto codice fiscale e numero ricetta dal PDF (ho tolto il messaggio dalla chat).")
            self.ricevi_nre(p, letto["nre"])
        else:
            self.send(chat, "Dal PDF ho letto il codice fiscale ma non il numero ricetta (ho tolto il messaggio "
                            "dalla chat).")
            self.ricevi_cf(p, letto["cf"])

    def on_message(self, msg):
        if msg.get("chat", {}).get("type") == "private" and "document" in msg and "text" not in msg:
            self.ricevi_documento(msg)
            return
        if msg.get("chat", {}).get("type") != "private" or "text" not in msg:
            return
        chat = msg["chat"]["id"]
        testo = msg["text"].strip()
        cmd = testo.split()[0].split("@")[0].lower() if testo.startswith("/") else ""
        pratiche = self.store.della_chat(chat)
        reg = next((p for p in pratiche if p["stato"] in REGISTRAZIONE), None)
        compatto = "".join(testo.split()).upper()
        riservati = ("cf", "nre", "email", "cellulare")  # passi della registrazione con un dato da non lasciare in chat
        contatto = next((p for p in pratiche if p.get("attende_contatto")), None)
        # dopo la richiesta di un contatto il messaggio seguente si cancella sempre, anche se la richiesta e'
        # decaduta: puo' essere proprio il contatto
        tolto = bool(contatto and not cmd)
        if contatto and (cmd or reg or time.time() - contatto["attende_contatto"]["ts"] > ATTESA_COMUNE):
            contatto.pop("attende_contatto")  # un comando o troppo tempo: la richiesta del contatto decade
            self.salva(contatto, "attende_contatto")
            contatto = None
        if tolto or (not cmd and (cup_http.CF_RE.match(compatto) or cup_http.NRE_RE.match(compatto)) and
                     not (reg and reg["stato"] in riservati)):
            # un codice fiscale, una ricetta o un contatto scritti fuori dalla registrazione non restano in chat
            self.tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])
        if not cmd and not contatto and not (reg and reg["stato"] in riservati) and (
                norm_email(testo) or norm_cellulare(testo)):
            # un'email o un cellulare scritti fuori da ogni richiesta: via dalla chat, si cambiano con /contatti
            if not tolto:
                self.tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])
            self.send(chat, "Ho cancellato il messaggio: per i contatti usa /contatti.")
            return
        ora = time.time()
        if ora - self.ultimo_msg.get(chat, 0) < PAUSA_MESSAGGI and not reg:
            return  # raffica: ignorata
        self.ultimo_msg[chat] = ora

        if cmd == "/start":
            if reg:
                self.send(chat, "Riprendiamo la registrazione.")
                self.riprendi_registrazione(reg)
            elif pratiche:
                self.send(chat, "Sei gia' registrato.\n\n" + AIUTO)
            else:
                self.send(chat, self.privacy(), [[{"text": "Accetto", "callback_data": "consenso:1"},
                                                  {"text": "Non accetto", "callback_data": "consenso:0"}]])
            return
        if cmd == "/privacy":
            self.send(chat, self.privacy())
            return
        if cmd == "/help":
            self.send(chat, AIUTO)
            return
        if cmd == "/admin" and self.admin and str(chat) == self.admin:
            self.send(chat, f"Chat registrate: {self.store.chat_count()} / {self.max_utenti}. Ricette seguite: "
                            f"{self.store.count()}. Offerte aperte: {sum(self.offerta_valida(k) for k in list(self.offerte))}.")
            return
        if cmd == "/automatico" and self.admin and str(chat) == self.admin:
            self.comando_automatico(chat, testo)
            return
        if not pratiche:
            self.send(chat, "Scrivi /start per iniziare.")
            return
        attende = next((p for p in pratiche if p.get("attende_comune")), None)
        if attende and (cmd or time.time() - attende["attende_comune"] > ATTESA_COMUNE):
            attende.pop("attende_comune")  # un comando o troppo tempo: la richiesta del comune decade
            self.salva(attende, "attende_comune")
            attende = None
        if contatto:
            self.ricevi_contatto(contatto, testo)
            return
        if attende and not reg and not cmd:
            self.ricevi_comune(attende, testo)
            return
        if reg and not cmd:
            if reg["stato"] in riservati:
                # i dati personali non restano nella chat
                self.tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])
            {"cf": self.ricevi_cf, "nre": self.ricevi_nre, "email": self.ricevi_email,
             "cellulare": self.ricevi_cellulare, "nome": self.ricevi_nome,
             "comune": self.ricevi_comune}.get(reg["stato"], lambda p, t: self.riprendi_registrazione(p))(reg, testo)
            return
        if cmd == "/cancella":
            if reg:
                self.esegui("cancella", reg)
            elif len(pratiche) == 1:
                self.send(chat, "Vuoi davvero cancellare tutti i tuoi dati? I controlli si fermano.",
                          [[{"text": "Si', cancella tutto", "callback_data": "del:tutte:1"},
                            {"text": "No", "callback_data": "del:no"}]])
            else:
                self.scegli(chat, "cancella", pratiche)
            return
        if reg and cmd not in ("/stato", "/dati"):
            self.send(chat, "Completa prima la registrazione della ricetta (o /cancella per annullarla).")
            self.riprendi_registrazione(reg)
            return
        attive = [p for p in pratiche if p["stato"] not in REGISTRAZIONE]
        if cmd == "/aggiungi":
            if self.piena(len(pratiche)):
                self.send(chat, f"Puoi seguire al massimo {self.max_pratiche} ricette. /cancella per toglierne una.")
            else:
                self.send(chat, "Nuova ricetta da seguire: tua o di un familiare che ti ha autorizzato.")
                self.chiedi_cf(self.store.new(chat))
        elif cmd == "/dati":
            for p in pratiche:
                att = attuale_di(p)
                self.dire(p, f"Codice fiscale: {maschera(p.get('cf', ''))}\nRicetta (NRE): {maschera(p.get('nre', ''))}\n"
                             f"Dove cerco: {descr_zona(zona_di(p), att)}\n"
                             f"Controlli: {'in pausa' if p['stato'] == 'pausa' else f'ogni {self.intervallo_di(chat)} minuti'}\n"
                             f"Conferma automatica: {auto_descr(p)}\n"
                             f"Contatti per il CUP: {descr_contatti(contatti_di(p))} (/contatti)\n\n"
                             + (descrivi_prenotazione(att) if att else "Registrazione non completata."))
        elif cmd == "/stato":
            self.aggiorna_pannello(chat, nuovo=True)
        elif cmd == "/controlla":
            for p in attive:
                self.controlla_ora(p)
        elif cmd[1:] in self.AZIONI and cmd != "/calpausa":  # calpausa: solo dal pulsante
            if cmd == "/calendario":  # solo le ricette con una prenotazione
                attive = [p for p in attive if p.get("attuale") and not da_prenotare(p)] or attive
            if len(attive) == 1:
                self.esegui(cmd[1:], attive[0])
            else:
                self.scegli(chat, cmd[1:], attive)
        else:
            self.send(chat, AIUTO)

    def riprendi_registrazione(self, p):
        if p["stato"] == "cf":
            self.send(p["chat_id"], "Mandami il codice fiscale della persona a cui e' intestata la ricetta.")
        elif p["stato"] == "nre":
            self.send(p["chat_id"], "Mandami il numero della ricetta elettronica (NRE), 15 caratteri.")
        elif p["stato"] == "email":
            self.chiedi_email(p)
        elif p["stato"] == "cellulare":
            self.chiedi_cellulare(p)
        elif p["stato"] == "nome":
            self.send(p["chat_id"], "Come chiamo questa ricetta nei messaggi? Per esempio: Papà.")
        elif p["stato"] == "comune":
            self.send(p["chat_id"], "Scrivi il comune in cui cercare, per esempio: Torino.")
        elif p.get("attuale"):
            self.chiedi_sede(p, attuale_di(p))

    def on_callback(self, cq):
        self.tg("answerCallbackQuery", callback_query_id=cq["id"])
        msg = cq.get("message") or {}
        chat = cq["from"]["id"]
        if msg.get("chat", {}).get("id") != chat:  # solo chat private
            return
        parts = cq.get("data", "").split(":")
        pannello = msg.get("message_id") == self.store.pannello(chat)
        # i pulsanti del pannello fissato restano: si tolgono solo quelli dei messaggi a un solo uso
        togli_pulsanti = lambda: None if pannello else self.tg(
            "editMessageReplyMarkup", chat_id=chat, message_id=msg["message_id"], reply_markup={"inline_keyboard": []})
        kind = parts[0]
        if kind == "consenso":
            togli_pulsanti()
            if self.store.della_chat(chat):
                return
            if parts[1:] != ["1"]:
                self.send(chat, "Va bene, non ho conservato nulla. Se cambi idea scrivi /start.")
            elif self.store.chat_count() >= self.max_utenti:
                self.send(chat, "Mi dispiace, al momento non accetto nuovi utenti.")
            else:
                self.chiedi_cf(self.store.new(chat, consenso_ts=time.time()))
            return
        if parts[:3] == ["del", "tutte", "1"]:
            togli_pulsanti()
            if self.store.della_chat(chat):
                for p in self.store.della_chat(chat):
                    self.scarta(p["id"])
                mid = self.store.pannello(chat)
                if mid:
                    self.tg("unpinChatMessage", chat_id=chat, message_id=mid)
                self.store.delete_chat(chat)
                self.send(chat, "Fatto: ho cancellato tutti i tuoi dati. Se ti serve di nuovo, scrivi /start.")
            return
        if parts == ["del", "no"]:
            togli_pulsanti()
            return
        p = self.della_chat(chat, parts[2] if kind == "sc" and len(parts) > 2 else parts[1] if len(parts) > 1 else None)
        if not p:
            togli_pulsanti()
            return
        if kind in ("sc", "sede", "auto", "del", "ct"):
            # questi pulsanti portano la versione della ricetta: dopo /modifica i vecchi non valgono
            v = parts[3] if kind == "sc" and len(parts) > 3 else parts[2] if kind != "sc" and len(parts) > 2 else None
            if v != versione(p):
                togli_pulsanti()
                self.dire(p, "Questo pulsante e' di un messaggio vecchio: usa il comando di nuovo.")
                return
            parts = parts[:3] if kind == "sc" else [parts[0], parts[1]] + parts[3:]
        if kind == "sc" and len(parts) == 3 and parts[1] in self.AZIONI:
            togli_pulsanti()
            if p["stato"] not in REGISTRAZIONE or parts[1] == "cancella":
                self.esegui(parts[1], p)
        elif kind == "del" and len(parts) == 3:
            togli_pulsanti()
            if parts[2] == "1":
                self.scarta(p["id"])
                self.store.delete(p["id"])
                resto = self.store.della_chat(chat)
                self.send(chat, f"Fatto: ho cancellato i dati di \"{self.nome(p)}\"." +
                          ("" if resto else " Non seguo piu' nessuna ricetta: per ricominciare scrivi /start."))
                self.aggiorna_pannello(chat)
        elif kind == "sede" and len(parts) == 3 and p.get("attuale") and \
                p["stato"] in ("sede", "attivo", "pausa") and parts[2] in ("sede", "comune", "provincia", "tutte", "altro", "cintura"):
            togli_pulsanti()
            att = attuale_di(p)
            if parts[2] == "altro":
                if p["stato"] == "sede":
                    p["stato"] = "comune"  # ancora in registrazione
                else:
                    p["attende_comune"] = time.time()  # ricetta gia' attiva: cambia solo l'area, lo stato resta
                self.salva(p, "stato", "attende_comune")
                self.dire(p, "Scrivi il comune in cui cercare, per esempio: Torino.")
                return
            if parts[2] == "cintura":
                self.imposta_zona(p, {"tipo": "comuni", "valore": list(cup_http.CINTURA_TORINO)})
                return
            valore = {"sede": att.luogo.sede, "comune": cup_http.comune(att.luogo),
                      "provincia": cup_http.provincia(att.luogo), "tutte": ""}[parts[2]]
            if parts[2] != "tutte" and not valore:
                self.dire(p, "Non riesco a leggere questo dato dall'indirizzo della prenotazione: scegli un'altra opzione.")
                self.chiedi_sede(p, att)
                return
            self.imposta_zona(p, {"tipo": parts[2], "valore": valore})
        elif kind == "auto" and len(parts) == 3 and p["stato"] in ("attivo", "pausa") and \
                parts[2].isdecimal() and len(parts[2]) <= 2:
            togli_pulsanti()
            # 1 = attiva; i messaggi di prima avevano 1, 3 o 7 giorni: accendono anche quelli, 0 spegne
            attiva = int(parts[2]) > 0
            fissa_calendario(p)
            p["auto"] = {"on": True} if attiva else None
            p.pop("auto_sospesa", None)  # vale la scelta di adesso, non quella di prima di un esito incerto
            self.salva(p, "auto", "auto_sospesa", "calendario", "giorni_ok")
            if attiva:
                self.dire(p, ("⚡ Conferma automatica attiva: prenoto da solo la prima data libera dove cerchi.\n"
                              if da_prenotare(p) else
                              "⚡ Conferma automatica attiva: prenoto da solo la prima data prima di quella attuale.\n")
                             + self.regola(p))
            else:
                self.dire(p, "Conferma automatica disattivata: ti mando il pulsante e decidi tu.")
            self.aggiorna_pannello(chat)
        elif kind == "ct" and len(parts) in (3, 4):
            togli_pulsanti()
            self.on_contatti(p, parts[2], parts[3] if len(parts) == 4 else None)
        elif kind in ("p", "x"):
            self.on_offerta(p, parts, togli_pulsanti)
        elif kind == "ex" and len(parts) == 3:  # "Non voglio questa sede" su un'offerta
            voce = self.sede_da_tag(p, parts[2])
            if not voce:
                self.dire(p, "Non riconosco più questa sede: usa /escluse o la Mini App.")
                return
            if self.escludi_sede(p, voce["sede"], voce["comune"]):
                o = self.offerte.get(p["id"])  # se l'offerta aveva solo questa sede non c'e' piu' nulla da prenotare
                if o and all(tag_sede({"sede": x.luogo.sede, "comune": cup_http.comune(x.luogo)}) == parts[2]
                             for x in o["slots"]):
                    self.scarta(p["id"])
                    togli_pulsanti()
        elif kind == "es" and len(parts) == 3:
            togli_pulsanti()
            self.rimetti_sede(p, parts[2])
        elif kind == "vd" and len(parts) == 4:  # una data dell'elenco /date: prima la conferma
            self.chiedi_conferma_data(p, parts[2], parts[3])
        elif kind == "vs" and len(parts) == 4:
            togli_pulsanti()  # niente doppi tocchi
            self.conferma_data(p, parts[2], parts[3])
        elif kind == "vn":
            togli_pulsanti()
            self.dire(p, "Va bene, non prenoto.")
        elif kind == "dd" and len(parts) == 4:  # un appuntamento dell'elenco dei doppioni: prima la conferma
            self.chiedi_conferma_doppione(p, parts[2], parts[3])
        elif kind == "ds" and len(parts) == 4:
            togli_pulsanti()  # niente doppi tocchi
            self.disdici_doppione(p, parts[2], parts[3])
        elif kind == "dn":
            togli_pulsanti()
            self.dire(p, "Va bene, non disdico nulla.")

    def on_offerta(self, p, parts, togli_pulsanti):
        togli_pulsanti()  # niente doppi tocchi
        self.usa_offerta(p, parts[0], parts[2] if len(parts) > 2 else "", parts[3] if len(parts) > 3 else "")

    def usa_offerta(self, p, tipo, token, indice, chiave=None):
        """tipo "p" = prenota la data numero `indice`, "x" = ignora. Stessa strada per chat e Mini App.
        chiave: se data (Mini App), la data a quell'indice dev'essere proprio quella mostrata all'utente."""
        o = self.offerte.get(p["id"])
        valida = o and token == o["token"] and (
            tipo == "x" or (tipo == "p" and str(indice).isdecimal() and int(indice) < len(o["slots"])
                            and (chiave is None or o["slots"][int(indice)].key() == chiave)))
        if not valida:
            self.dire(p, "Questa offerta non e' piu' valida.")
            return
        del self.offerte[p["id"]]
        if tipo == "x":
            p["ignorati"] = sorted(set(p.get("ignorati", [])) | {x.key() for x in o["slots"]})
            self.salva(p, "ignorati")
            self.dire(p, "Ok, non ti ripropongo queste date.")
            return
        if time.time() - o["ts"] > TTL_OFFERTA:
            self.dire(p, "Offerta scaduta. Se la data c'e' ancora te la ripropongo al prossimo controllo.")
            return
        if p["stato"] not in ("attivo", "pausa"):
            self.dire(p, "Registrazione non completa: non posso prenotare.")
            return
        self.prenota(p, o["slots"][int(indice)], o["sessione"], trovata=o["ts"])

    def cerca_da_app(self, chat, pid, token, cf, nre, nome, modo, chiesta=0.0, consenso=False, contatti=None):
        """Nuova ricetta (modo "nuova") o cambio di ricetta (modo "modifica") chiesti dalla Mini App.
        Codice fiscale e NRE (e i contatti facoltativi di una ricetta nuova) arrivano solo in memoria; l'esito
        per l'app non li contiene."""
        def esito(**kw):
            self.risultati[token] = {"chat": chat, "ts": time.time(), **kw}
        ora = time.time()
        for k in [k for k, v in self.risultati.items() if v["ts"] < ora - 900]:
            self.risultati.pop(k, None)
        if self.cancellate.get(chat, 0) >= chiesta:
            return  # l'utente ha cancellato tutti i dati dopo aver chiesto la ricerca: cf e nre si buttano
        tutte = [t for t in self.ricerche_app.get(chat, []) if t > ora - 86400]
        if len(tutte) >= MAX_RICERCHE_APP:
            return esito(errore="Troppe ricerche oggi. Riprova domani.")
        self.ricerche_app[chat] = tutte + [ora]
        pratiche = self.store.della_chat(chat)
        if modo == "nuova":
            if not pratiche and self.store.chat_count() >= self.max_utenti:
                return esito(errore="Mi dispiace, al momento non accetto nuovi utenti.")
            if self.piena(len(pratiche)):
                return esito(errore=f"Puoi seguire al massimo {self.max_pratiche} ricette.")
        else:
            p = self.della_chat(chat, pid)
            if not p or p["stato"] not in ("attivo", "pausa"):
                return esito(errore="Ricetta non trovata.")
        recenti = [t for t in self.ricerche_fallite.get(chat, []) if t > ora - 86400]
        self.ricerche_fallite[chat] = recenti
        if len(recenti) >= MAX_RICERCHE_FALLITE:
            return esito(errore="Troppe ricerche non riuscite oggi. Riprova domani.")
        try:
            att, cosa = self.cerca_ricetta(cf, nre)
        except cup_http.NonAttiva as e:
            recenti.append(ora)
            return esito(errore=f"La prenotazione di questa ricetta non è attiva ({e}).")
        except cup_http.NonTrovata as e:
            recenti.append(ora)
            return esito(errore=f"Il portale non accetta questa ricetta con questo codice fiscale ({e}).")
        except (cup_http.CupError, requests.RequestException):
            return esito(errore="Il portale CUP non risponde: riprova tra qualche minuto.")
        nuovi = {"cf": cf, "nre": nre, "attuale": pren_to_dict(att) if att else senza_prenotazione(cosa),
                 "da_prenotare": not att, "auto": None, "notificati": {}, "ignorati": [],
                 "tentati_auto": [], "creato": time.time(), "errori": 0}
        esiti = self.esiti_da_parte(nre, pid)
        try:
            if modo == "nuova":
                p = {"chat_id": chat, "stato": "sede", "prossimo": 0, "nome": nome, **nuovi, "guida": True,
                     "prima": prima_con({}, nuovi["attuale"]), **contatti_di(contatti or {}), **esiti,
                     "contatti_chiesti": True}  # nel modulo dell'app c'erano i campi
                if consenso:
                    p["consenso_ts"] = ora
                self.store.save(p)  # "sede": l'app chiede subito dove cercare, poi diventa attiva
            else:
                def cambia(f):
                    z, vecchia, stessa = zona_di(f), attuale_di(f), f.get("nre") == nre
                    z.pop("escludi", None)  # le escluse restano in f["escluse"], non dentro la zona
                    if z["tipo"] in ("sede", "comune", "provincia") and not z["valore"] and vecchia:
                        # la zona era "quella della prenotazione": con la ricetta nuova vale quella di prima
                        z["valore"] = {"sede": vecchia.luogo.sede, "comune": cup_http.comune(vecchia.luogo),
                                       "provincia": cup_http.provincia(vecchia.luogo)}[z["tipo"]]
                    if not att and z["tipo"] not in ("tutte", "comuni", "sedi") and not z["valore"]:
                        z = {"tipo": "tutte", "valore": ""}  # senza prenotazione non c'e' una sede da cui ricavarla
                    f.update(nuovi, zona=z, prima=prima_con(f, nuovi["attuale"], stessa=stessa))
                    f.pop("guida", None)
                    for k in ("libera", "viste", "storico", "riassunto", "ultimo", "luoghi", "ics", "non_trovata",
                              "senza_sposta", "senza_sposta_avviso",
                              # la stessa ricetta reinserita li tiene: un esito incerto blocca una seconda prenotazione
                              *(() if stessa else ("incerta", "disdetta_incerta", *STATI_RICETTA))):
                        f.pop(k, None)
                    f.update(esiti)
                p = self.store.modifica(pid, cambia)
                self.scarta(pid)
        except storemod.GiaRegistrata:
            return esito(errore="Questa ricetta è già seguita dal bot (in questa o in un'altra chat).")
        log.info("ricetta %s/%s %s dalla Mini App", uid(chat), p["id"], "aggiunta" if modo == "nuova" else "cambiata")
        esito(pid=p["id"])
        self.aggiorna_pannello(chat)

    def esegui_coda(self):
        """Azioni arrivate dalla Mini App. Ognuna porta la chat che l'ha chiesta: si ricontrolla che la
        ricetta sia sua anche qui, non solo nella Mini App. Al massimo AZIONI_PER_GIRO per volta, poi si
        torna a Telegram e ai controlli."""
        ora = time.time()
        for diz in (self.ricerche_fallite, self.ricerche_app):  # niente crescita senza fine
            for k in [k for k, v in diz.items() if not v or v[-1] < ora - 86400]:
                diz.pop(k, None)
        for k in [k for k, t in self.cancellate.items() if t < ora - 3600]:
            self.cancellate.pop(k, None)
        for k in [k for k, v in self.sessioni.items() if ora - v["ts"] > TTL_OFFERTA and not self.offerta_valida(k)]:
            self.sessioni.pop(k, None)
        for _ in range(AZIONI_PER_GIRO):
            try:
                azione, chat, pid, *altro = self.coda.get_nowait()
            except queue.Empty:
                return
            if azione == "pannello":  # impostazioni cambiate dalla Mini App
                self.aggiorna_pannello(chat)
                continue
            if azione == "dimentica":  # ricetta cancellata dalla Mini App
                self.scarta(pid)
                self.aggiorna_pannello(chat)
                continue
            if azione == "sgancia":  # tutti i dati cancellati dalla Mini App: via anche il pannello fissato
                self.tg("unpinChatMessage", chat_id=chat, message_id=pid)
                self.tg("deleteMessage", chat_id=chat, message_id=pid)
                continue
            if azione == "cerca":
                try:
                    self.cerca_da_app(chat, pid, *altro)
                except Exception as e:
                    log.error("coda: errore imprevisto %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
                    self.risultati.setdefault(altro[0], {"chat": chat, "ts": time.time(), "errore": "Errore imprevisto: riprova."})
                continue
            p = self.della_chat(chat, pid)
            if not p or p["stato"] not in ("attivo", "pausa"):
                continue
            try:
                if azione == "controlla":
                    self.controlla_ora(p)
                elif azione == "offerta":
                    self.usa_offerta(p, *altro)
                elif azione == "vista":
                    self.prenota_vista(p, *altro)
                elif azione == "disdici":
                    self.disdici(p, *altro)
                elif azione == "ics":  # il file per il calendario, in chat: la pausa l'ha gia' messa la Mini App
                    self.esegui("calendario", p)
            except Exception as e:
                log.error("coda: errore imprevisto %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
                self.segnala_errore(e, "azione dalla Mini App",
                                    f"Errore imprevisto in un'azione dalla Mini App: {type(e).__name__}")

    # --- ciclo principale ---------------------------------------------------------------
    def poll(self, timeout):
        params = {"timeout": timeout, "allowed_updates": json.dumps(["message", "callback_query", "my_chat_member"])}
        if self.offset:
            params["offset"] = self.offset
        try:
            r = requests.get(self.api + "getUpdates", params=params, timeout=timeout + 15).json()
        except (requests.RequestException, ValueError) as e:
            log.warning("getUpdates: %s", self.redact(e))
            time.sleep(5)
            return
        if not r.get("ok"):
            log.warning("getUpdates fallito: %s", r.get("description"))
            time.sleep(15)
            return
        for upd in r.get("result", []):
            self.offset = upd["update_id"] + 1
            try:
                if "message" in upd:
                    self.on_message(upd["message"])
                elif "callback_query" in upd:
                    self.on_callback(upd["callback_query"])
                elif "my_chat_member" in upd:
                    m = upd["my_chat_member"]
                    if m.get("new_chat_member", {}).get("status") == "kicked":
                        self.dimentica(m["chat"]["id"], "bot bloccato")
            except Exception as e:
                log.error("update: errore imprevisto %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
                self.segnala_errore(e, "messaggio Telegram",
                                    f"Errore imprevisto nella gestione di un messaggio: {type(e).__name__}")

    def pulizia(self):
        if time.time() - self.ultima_pulizia < 3600:
            return
        self.ultima_pulizia = time.time()
        for p in self.store.tutte():  # quelle in pausa: le attive le archivia il controllo
            if p["stato"] == "pausa" and passata(p):
                try:
                    self.verifica_passata(p)
                except Exception as e:
                    log.warning("pratica %s/%s: appuntamento passato non verificato (%s)", uid(p["chat_id"]), p["id"],
                                type(e).__name__)
                    if isinstance(e, requests.RequestException):
                        break  # il portale non risponde: le altre alla prossima pulizia
        for pid, chat in self.store.pulizia(time.time()):
            self.scarta(pid)
            log.info("pratica %s/%s cancellata: registrazione incompleta o pausa oltre 30 giorni", uid(chat), pid)
            self.send(chat, "Ho cancellato una ricetta lasciata a meta' (o in pausa da oltre 30 giorni). "
                            "Per seguirla di nuovo: /aggiungi.")

    def controllo_pianificato(self):
        """Un solo controllo per giro, rispettando la distanza tra sessioni sul portale."""
        if time.time() - self.ultimo_portale < self.distanza:
            return False
        for pid in self.store.due(time.time()):
            if self.offerta_valida(pid):
                continue  # la sua sessione tiene la data offerta: un nuovo controllo non la vedrebbe
            p = self.store.get(pid)
            if self.sessione_viva_stesso_cf(p):
                continue  # resta in scadenza: parte appena la sessione dell'altra ricetta e' scaduta o scartata
            p["prossimo"] = time.time() + self.intervallo_di(p["chat_id"]) * 60 * random.uniform(0.9, 1.1)
            self.salva(p, "prossimo")
            self.controlla(p)
            return True
        return False

    def imposta_menu(self):
        """Menu dei comandi: per tutti, per le chat private e (con /admin) solo per chi gestisce il bot.
        Le app Telegram lo aggiornano quando si riapre la chat."""
        comandi = [{"command": c, "description": d} for c, d in COMANDI]
        for scope in ({"type": "default"}, {"type": "all_private_chats"}):
            self.tg("setMyCommands", commands=comandi, scope=scope)
        if self.admin:
            self.tg("setMyCommands", scope={"type": "chat", "chat_id": int(self.admin)},
                    commands=comandi + [{"command": "admin", "description": "Statistiche del bot"}])
        if self.webapp_url:
            self.tg("setChatMenuButton", menu_button={"type": "web_app", "text": "📱 App",
                                                       "web_app": {"url": self.webapp_url}})
        else:
            self.tg("setChatMenuButton", menu_button={"type": "commands"})

    def run(self):
        me = self.tg("getMe")
        if not me.get("ok"):
            raise SystemExit("Token Telegram non valido.")
        self.imposta_menu()
        log.info("Bot @%s avviato%s", me["result"]["username"], " in MODALITA' PROVA" if self.prova else "")
        while True:
            try:
                self.battito = time.time()
                self.sorveglia()
                try:  # una segnalazione che non parte non deve fermare controlli e prenotazioni
                    self.segnala_pagine_giu()
                    self.manda_segnalazioni()
                except Exception as e:
                    log.warning("segnalazioni non mandate: %s", type(e).__name__)
                self.pulizia()
                self.esegui_coda()
                fatto = self.controllo_pianificato()
                # con la Mini App il giro e' piu' corto: le sue azioni aspettano al massimo qualche secondo
                self.poll(1 if fatto or self.store.due(time.time()) or not self.coda.empty()
                          else 3 if self.webapp_url else 25)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log.error("ciclo: errore imprevisto %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
                try:
                    self.segnala_errore(e, "ciclo principale", f"Errore imprevisto nel ciclo del bot: {type(e).__name__}")
                except Exception:
                    pass
                time.sleep(10)


def main():
    os.umask(0o077)  # database e file creati dal bot leggibili solo dal suo utente
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Manca TELEGRAM_BOT_TOKEN")
    store = Store(os.environ.get("DB_PATH", "data/cup.db"), os.environ.get("CUP_BOT_KEY"))
    bot = Bot(store, token, admin=os.environ.get("ADMIN_CHAT_ID"), max_utenti=env_int("MAX_UTENTI", 30),
              intervallo=env_int("INTERVALLO_MIN", 45), distanza=env_int("DISTANZA_PORTALE_S", 20),
              prova=os.environ.get("MODALITA_PROVA", "0") == "1", contatto=os.environ.get("CONTATTO_GESTORE", ""),
              admin_intervallo=env_int("ADMIN_INTERVALLO_MIN", 0) or None, max_pratiche=env_int("MAX_PRATICHE", 0),
              webapp_url=os.environ.get("WEBAPP_URL", "").strip())
    bot.semina_sedi()
    bot.riprendi_in_corso()
    if bot.webapp_url:
        import webapp
        webapp.avvia(bot, os.environ.get("DB_PATH", "data/cup.db"), os.environ.get("CUP_BOT_KEY"),
                     porta=env_int("WEBAPP_PORTA", 8095))
    import sonda
    sonda.avvia(os.environ.get("DB_PATH", "data/cup.db"), os.environ.get("CUP_BOT_KEY"))
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("Fermato.")


if __name__ == "__main__":
    main()
