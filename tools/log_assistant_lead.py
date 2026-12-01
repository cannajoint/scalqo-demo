"""Log assistant leads to the installer's Google Sheet: one row per conversation, updated
after every turn, so the owner sees each lead and what to do with it.

The bot writes only the first columns (BOT_COLS). The team's columns after them (called,
visit done, quote, result, notes) are never touched, even when the row is updated.
Rows are matched on "Lead ID", so sorting or filtering the sheet by hand is fine.

Usage (normally imported by tools/assistant_web.py --sheet):
  python tools/log_assistant_lead.py --setup     # create/format the sheet, print its URL
Spreadsheet ID in .env as ASSISTANT_LEADS_SHEET_ID (created on first run).
Auth: credentials.json + token.json, see workflows/google_sheets_export.md.
"""
import argparse
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from assistant_engine import bill_summary_text  # noqa: E402
from sheets_client import get_tab, open_spreadsheet  # noqa: E402

ENV_KEY = "ASSISTANT_LEADS_SHEET_ID"
TITLE = "Scalqo - Leads assistant (démo)"
TAB = "Leads"
STATUS = {
    "qualifying": "En cours (assistant)",
    "slots_proposed": "Créneaux proposés",
    "slot_requested": "Visite demandée",
    "booked": "Visite réservée",
    "not_qualified": "Non qualifié",
    "handoff": "À reprendre",
}
# What the owner should do next, per status (empty = the assistant is still on it)
ACTION = {
    "slot_requested": "Appeler pour confirmer le créneau et l'adresse",
    "booked": "Appeler pour confirmer l'adresse",
    "handoff": "Répondre au client sur WhatsApp",
}
REASON = {
    "price": "Veut un prix exact / devis", "subsidy": "Question subvention",
    "financing": "Question financement", "technical": "Question technique",
    "complaint": "Réclamation", "asks_human": "Demande à parler à l'équipe",
    "out_of_scope": "Hors sujet", "region_not_served": "Région hors zone",
    "scheduling": "Aucun créneau ne convient", "safety": "Sécurité (danger signalé)",
}
# How fast a person must pick up (engine HANDOFF_PRIORITY)
PRIORITY = {"immediate": "Appeler maintenant", "urgent": "Aujourd'hui", "standard": "Prochain jour ouvré"}
FIELD_COLS = [("Ville", "city"), ("Gouvernorat", "governorate"), ("Facture STEG", "steg_bill"),
              ("Période facture (mois)", "bill_months"), ("Propriétaire / locataire", "owner"),
              ("Accord du propriétaire", "owner_agrees"), ("Logement", "housing"),
              ("Accès au toit", "roof_access"), ("Délai", "timeline"), ("Intérêt PROSOL", "prosol_interest")]
# The engine stores some answers as English codes; the installer reads French
VALUE_FR = {"owner": "Propriétaire", "tenant": "Locataire", "yes": "Oui", "no": "Non", "unsure": "Hésite",
            "easy": "Facile", "difficult": "Difficile", "unknown": "Inconnu", "photo": "Photo envoyée"}
BOT_COLS = (["Lead ID", "Premier message", "Dernier message", "Client", "Statut", "Urgence", "À faire",
             "Créneau demandé", "Raison du transfert"]
            + [c for c, _ in FIELD_COLS] + ["Facture (photo)", "Messages", "Conversation"])
TEAM_COLS = ["Appelé ?", "Visite faite ?", "Devis envoyé ?", "Résultat", "Notes"]
YES_NO = ["Oui", "Non"]
RESULTS = ["Gagné", "Perdu", "En attente"]
MAX_CELL = 45000  # Sheets allows 50,000 characters per cell


def when(ts):
    return datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def reason_label(reason):
    if not reason:
        return ""
    if reason.startswith("guard:"):
        return "Réponse de l'IA bloquée par le contrôle"
    return REASON.get(reason, reason)


def client_label(state):
    """Name and phone asked at booking (founder 2026-11-11), in the existing "Client" column."""
    f = state["fields"]
    name = f.get("customer_name") or state.get("customer_name")
    phone = f.get("customer_phone") or ("pas de téléphone" if state.get("phone_missing") else None)
    return " · ".join(x for x in (name, phone) if x) or state["customer"]


def lead_row(state):
    """The bot's columns for one conversation, in BOT_COLS order."""
    msgs = state["messages"]
    f = state["fields"]
    convo = "\n".join(f"[{when(m['ts'])[11:]}] {'Client' if m['role'] == 'customer' else 'Assistant'}: {m['text']}"
                      for m in msgs)
    if len(convo) > MAX_CELL:
        convo = "…" + convo[-MAX_CELL:]
    priority = state.get("handoff_priority") if state.get("handoff") else None
    row = [state["customer"], when(msgs[0]["ts"]) if msgs else "", when(msgs[-1]["ts"]) if msgs else "",
           client_label(state), STATUS.get(state["status"], state["status"]),
           PRIORITY.get(priority, priority or ""),
           "Appeler le client maintenant" if priority == "immediate" else ACTION.get(state["status"], ""),
           f.get("chosen_slot") or "",
           reason_label(state.get("handoff_reason"))]
    row += [VALUE_FR.get(str(f.get(k)).lower(), str(f.get(k))) if f.get(k) not in (None, "") else ""
            for _, k in FIELD_COLS]
    bill = bill_summary_text(state["bill"]) if state.get("bill") else ""
    return row + [bill, str(sum(m["role"] == "customer" for m in msgs)), convo]


def col_letter(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def setup(ws):
    """Header, frozen first row and column, dropdowns for the team's columns, status colors."""
    header = BOT_COLS + TEAM_COLS
    ws.update(values=[header], range_name="A1", value_input_option="RAW")
    sid, n_bot = ws.id, len(BOT_COLS)

    def col_range(i):
        return {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1}

    def dropdown(i, values):
        return {"setDataValidation": {"range": col_range(i), "rule": {
            "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in values]},
            "showCustomUi": True, "strict": False}}}

    def color(i, text, rgb):
        return {"addConditionalFormatRule": {"index": 0, "rule": {"ranges": [col_range(i)], "booleanRule": {
            "condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": text}]},
            "format": {"backgroundColor": dict(zip(("red", "green", "blue"), rgb))}}}}}

    status_i, prio_i = BOT_COLS.index("Statut"), BOT_COLS.index("Urgence")
    reqs = [
        {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {
            "frozenRowCount": 1, "frozenColumnCount": 1}}, "fields": "gridProperties(frozenRowCount,frozenColumnCount)"}},
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}, "wrapStrategy": "WRAP"}},
                        "fields": "userEnteredFormat(textFormat,wrapStrategy)"}},
        # team columns stand out from the bot's
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1,
                                  "startColumnIndex": n_bot, "endColumnIndex": n_bot + len(TEAM_COLS)},
                        "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": .95, "blue": .8}}},
                        "fields": "userEnteredFormat.backgroundColor"}},
        # long cells stay one line high; they are read by clicking the cell
        {"repeatCell": {"range": {"sheetId": sid, "startColumnIndex": BOT_COLS.index("Facture (photo)"),
                                  "endColumnIndex": len(BOT_COLS)},
                        "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP"}},
                        "fields": "userEnteredFormat.wrapStrategy"}},
        {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS",
                                                 "startIndex": 0, "endIndex": len(header)},
                                       "properties": {"pixelSize": 140}, "fields": "pixelSize"}},
    ]
    reqs += [dropdown(n_bot + i, YES_NO) for i in range(3)] + [dropdown(n_bot + 3, RESULTS)]
    reqs += [color(status_i, STATUS["handoff"], (.98, .8, .8)), color(status_i, STATUS["slot_requested"], (1, .9, .6)),
             color(status_i, STATUS["booked"], (.8, .94, .8)), color(status_i, STATUS["not_qualified"], (.9, .9, .9)),
             color(prio_i, PRIORITY["immediate"], (.95, .55, .55)), color(prio_i, PRIORITY["urgent"], (1, .85, .7))]
    ws.spreadsheet.batch_update({"requests": reqs})


class LeadLog:
    """Writes lead rows to the sheet. Opened once; calls are serialized so two turns of the
    same lead can't both append a row."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sh = open_spreadsheet(ENV_KEY, TITLE)
        self.ws = get_tab(self.sh, TAB, rows=200)
        if self.ws.row_values(1)[:len(BOT_COLS)] != BOT_COLS:
            setup(self.ws)

    @property
    def url(self):
        return self.sh.url

    def upsert(self, state):
        if not state["messages"]:
            return
        row = lead_row(state)
        with self.lock:
            ids = self.ws.col_values(1)
            if row[0] in ids:
                n = ids.index(row[0]) + 1
            else:
                n = max(len(ids), 1) + 1
                if n > self.ws.row_count:
                    self.ws.add_rows(100)
            self.ws.update(values=[row], range_name=f"A{n}:{col_letter(len(BOT_COLS))}{n}",
                           value_input_option="RAW")


class WebhookLeadLog:
    """Same interface as LeadLog, but writes through a Google Apps Script Web App bound to the
    spreadsheet (tools/assistant_web/leads_webhook.gs). Needs only `requests` and two env vars:
    LEADS_WEBHOOK_URL and LEADS_WEBHOOK_SECRET. No Google credentials on the host."""

    TIMEOUT = 20

    def __init__(self, url=None, secret=None):
        self.lock = threading.Lock()
        self._url = url or os.environ.get("LEADS_WEBHOOK_URL", "")
        self._secret = secret if secret is not None else os.environ.get("LEADS_WEBHOOK_SECRET", "")
        if not self._url:
            raise RuntimeError("LEADS_WEBHOOK_URL is not set")

    @property
    def url(self):
        return "Apps Script webhook"  # the real URL is a secret-grade capability, never shown

    def upsert(self, state):
        if not state["messages"]:
            return
        import requests
        payload = {"secret": self._secret, "row": lead_row(state), "ncols": len(BOT_COLS)}
        with self.lock:
            # Apps Script answers the POST with a 302 to script.googleusercontent.com; requests
            # re-issues it as a GET there, which is what Apps Script expects (response is JSON).
            try:
                r = requests.post(self._url, json=payload, timeout=self.TIMEOUT, allow_redirects=True)
                r.raise_for_status()
            except requests.RequestException as e:
                # requests puts the full URL in its messages; keep it out of the logs
                code = getattr(getattr(e, "response", None), "status_code", None)
                raise RuntimeError(f"leads webhook request failed ({type(e).__name__}"
                                   + (f", HTTP {code}" if code else "") + ")") from None
            try:
                data = r.json()
            except ValueError:
                raise RuntimeError("leads webhook returned a non-JSON answer (is the deployment set to 'Anyone'?)")
            if not data.get("ok"):
                raise RuntimeError(f"leads webhook refused: {data.get('error', 'unknown error')}")


def make_lead_log():
    """Webhook when LEADS_WEBHOOK_URL is set (hosted), else the gspread LeadLog (PC)."""
    return WebhookLeadLog() if os.environ.get("LEADS_WEBHOOK_URL") else LeadLog()


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--setup", action="store_true", help="create/format the sheet and print its URL")
    a = p.parse_args()
    if not a.setup:
        p.print_help()
        return
    log = LeadLog()
    setup(log.ws)
    print(f"Leads sheet ready: {log.url}")


if __name__ == "__main__":
    main()
