"""WhatsApp enquiry assistant engine: one customer message in, one checked reply out.

The LLM (Gemini via Google AI Studio) writes the reply and extracts lead fields as JSON.
This code decides everything else: which slots may be offered, when to hand over, and
whether the reply is safe to send (guard). See business/systems/whatsapp_assistant.md.

Usage:
  python tools/assistant_engine.py chat [--installer demo] [--now "2026-10-28 09:00"]
      Chat as a customer in the terminal. /voice simulates a voice note, /photo <caption>
      a photo, /photo <image file> [caption] sends a real bill photo, /state prints the lead,
      /quit ends. Saved to .tmp/assistant/.

Needs GEMINI_API_KEY in .env (Google AI Studio). Optional: ASSISTANT_MODEL,
ASSISTANT_FALLBACK_MODELS, OPENROUTER_API_KEY (free OpenRouter models answer once the Gemini
models are used up; any model can be named "openrouter:<id>", e.g. ASSISTANT_MODEL).
"""
import argparse
import base64
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_darija import load_avoid  # noqa: E402
from sheets_client import load_env  # noqa: E402
from solar_estimator import DEFAULT_YIELD, range_for  # noqa: E402
from solar_estimator import estimate as solar_estimate  # noqa: E402
from solar_estimator import estimate_from_kwh  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ASSISTANT = ROOT / "business" / "systems" / "assistant"
TRANSCRIBE_PROMPT = ASSISTANT / "transcribe_prompt.md"
BILL_PROMPT = ASSISTANT / "bill_read_prompt.md"
MAX_BILL_MONTHS = 12  # a bill photo covering more months is "à vérifier"
SUSPECT_AMOUNT_DT = 3000  # a home bill above this is flagged to the installer as probably wrong
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
OPENROUTER_EXAMPLES = ASSISTANT / "examples_small_models.md"  # reply prompt add-on, OpenRouter only
TMP = ROOT / ".tmp" / "assistant"
CALLS = TMP / "gemini_calls.jsonl"  # one line per Gemini HTTP request, read by tools/assistant_qa.py
DEFAULT_MODEL = "gemini-3.5-flash"  # fastest reliable free model in the 2026-10-27 check (~14s)
# Free tier = 20 requests/day per model. When the main model's day is used up (or it stays
# overloaded), the next one answers. Never used when a caller names a model (tests).
# 2026-11-11: gemini-3.8-flash dropped: 0 answers in 47 calls (400/503/timeouts), it cost the
# customer ~50 s each time the chain went through it.
FALLBACK_MODELS = ["gemini-3.5-flash-lite"]
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# OpenRouter: a model named "openrouter:<id>" goes there instead of Gemini. Free ":free" models
# share one account-wide quota (50 requests/day, 1000 once $10 of credit was ever bought;
# 20/min), reset at midnight UTC. Added after the Gemini chain when OPENROUTER_API_KEY is set.
OPENROUTER = "openrouter:"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# JSON mode + images. 2026-11-08: Nemotron passed tenant_arabizi + subsidy; Gemma's free
# provider was rate-limited upstream (429 "Provider returned error")
OPENROUTER_FALLBACKS = ["openrouter:nvidia/nemotron-3.5-super-vl:free",
                        "openrouter:google/gemma-4-31b-it:free"]
# Tunisia is UTC+1 all year (no DST); avoids needing tzdata on Windows
TUNIS = timezone(timedelta(hours=1))

FIELDS = ["steg_bill", "bill_months", "city", "governorate", "owner", "owner_agrees", "housing",
          "roof_access", "timeline", "prosol_interest", "chosen_slot",
          # 2026-11-11 (founder): name asked at booking; shared roof for apartments; a time the
          # customer insisted on that the team doesn't have, passed on as a request
          "customer_name", "roof_shared", "neighbours_agree", "wished_slot",
          # read by code only (tunisian_phone), never taken from the model
          "customer_phone"]
# Onboarding answers per installer (whatsapp_assistant.md §9). A missing setting takes the
# value that promises nothing: no free visit, no confirmed booking, silence after handover.
SETTING_DEFAULTS = {"tenant_with_owner_agreement": False, "visit_free": None,
                    "steg_bill_months": None, "after_handoff": "silent",
                    "booking_status": "slot_requested",
                    # apartment with a shared roof: False = ask and note it for the installer;
                    # True = neighbours/syndic must agree, "no" means not qualified
                    "shared_roof_needs_agreement": False,
                    # PROSOL question: False = hand over at once; True = say the team helps with
                    # the dossier, finish the qualification (bill, place, housing), then hand over
                    # with a ready file (Volt & Solar 2026-11-30)
                    "prosol_collect": False}
# required field name in config -> lead fields that satisfy it
REQUIRED_MAP = {"steg_bill": ["steg_bill"], "region": ["city", "governorate"],
                "owner": ["owner"], "housing_roof": ["housing"]}
HANDOFF_REASONS = {"price", "subsidy", "financing", "technical", "complaint", "asks_human",
                   "out_of_scope", "region_not_served", "scheduling", "safety"}
# How fast a person must pick up a handed-over conversation (spec §4.3 "Escalation levels").
# immediate: call now (safety, or a complaint that threatens public posts or legal action);
# urgent: same day; standard: next working day is fine.
HANDOFF_PRIORITY = {"safety": "immediate", "complaint": "urgent", "asks_human": "urgent",
                    "scheduling": "urgent"}
THREAT_WORDS = ("facebook", "fb", "avocat", "tribunal", "plainte", "mahkma", "محكمة", "محامي",
                "شكاية", "nchaki", "nechki", "chikaya", "n7otha", "nfadh7")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAYS_FR = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
DAYS_AR = ["الإثنين", "الثلاثاء", "الإربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
DAYS_ARABIZI = [["thnin", "ethnin", "lethnin", "lthnin", "letnin", "tnin"],
                ["thleth", "tlatha", "thletha", "tletha", "ethleth", "tleta"],
                ["arb3a", "larb3a", "erb3a", "lerb3a", "arba"],
                ["5mis", "khmis", "el5mis", "lkhmis", "l5mis", "5emis", "khemis"],
                ["nhar jem3a", "nhar el jem3a", "nhar ejjem3a", "nhar jom3a", "nhar el jom3a"],  # "jem3a" alone also means "week"
                ["sebt", "essebt", "sbet", "ssebt", "lsebt"],
                ["a7ad", "ahad", "la7ad", "l7ad", "el a7ad"]]
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
SLOT_HORIZON_DAYS = 14  # a customer may name any free slot up to two weeks ahead
SCRIPTS = ("arabizi", "arabic", "french")
PROSOL = re.compile(r"pro\s?sol|بروسول|برو سول", re.I)

ARABIC = re.compile(r"[؀-ۿ]")
# "Are you a robot?" always gets the fixed truthful message, never a model-written one...
ROBOT_Q = re.compile(r"robot|\bbot\b|chatbot|\bia\b|intelligence artificielle|vraie? (?:personne|humain)"
                     r"|bnadem|روبو|بوت|ذكاء اصطناعي|بنادم|إنسان|انسان")
# ...unless the customer asks to talk to someone: that is a handover (asks_human)
TALK_TO = re.compile(r"parler|kallem|kalem|nkalem|t7ad?ath|نحكي|نكلم|نتكلم|تكلم|يكلم|نحكيو")
# "talk to" + a person: handed over at any time without asking the model
# (not "mola el dar": a tenant talking to their landlord is not a handover)
PERSON = re.compile(r"\b(?:[ée]quipe|personne|quelqu.un|humain|responsable|patron|conseiller"
                    r"|wa7ed|7ad|bnadem|3abd|الإيكيب|الايكيب|حد|واحد|بنادم|عبد|إنسان|انسان|مسؤول)\b")
# Ownership said in plain words: read by the code so no model asks "owner or tenant?" again.
# A negated tenant phrase ("mouch nekri") counts as owner and is removed before the tenant check.
NOT_TENANT = re.compile(r"\b(?:mouch|mich|moch|ma)\s+(?:n[ei]kri\w*|kari|keri\w*)\b|pas locataire"
                        r"|(?:موش|مش|مانيش)\s+(?:نكري|كاري)")
OWNER = re.compile(r"\b(?:dar|dari|darna|bit|appart\w*|villa)\s+(?:mte3i|mta3i|mt3i|mte3na|mta3na)\b"
                   r"|\bdar(?:i|na)\b|\bena (?:mola|moulet?) el dar\b|propri[ée]taire|\bma (?:propre )?maison\b"
                   r"|\bnotre maison\b|دار(?:ي|نا)?\s+متاع(?:ي|نا)|(?<!\w)دار(?:ي|نا)(?!\w)|ملكي|انا مولى الدار"
                   r"|أنا مولى الدار")
TENANT = re.compile(r"\bn[ei]kri(?:w|ha)?\b|\bkari\b|\bkeriha\b|\bkriha\b|locataire|en location|\bje loue\b"
                    r"|pas propri[ée]taire|non[- ]propri[ée]taire|nekriw|"
                    r"(?:dar|bit|appart\w*|maison|villa)\s+(?:mouch|mich|moch|ma\w*ch)\s+(?:mte3i|mta3i|mt3i)"
                    r"|n'est pas (?:à moi|la mienne)|نكري|كاري|كراء|(?:الدار|دار)\s+(?:موش|مش|ماهيش)\s+متاعي")
# Technical questions only the team can answer (roof type, panel count, battery, inverter...)
TECHNICAL = re.compile(r"onduleur|inverseur|inverter|batter(?:ie|y)|بطاري|أوندولور|اوندولور"
                       r"|9[ae]rmoud|tuiles?\b|قرمود|charpente|toit en bois|s9af (?:bois|7atab)"
                       r"|9add?ech (?:men )?panneau|kadech (?:men )?panneau|combien de panneaux|قداش من (?:بلاك|بانو)"
                       r"|off.?grid|hybride|ynajem yetrakeb|ynajmou yrakbou|possible d.installer sur"
                       r"|peut.on (?:installer|poser)|يتركب في|ينجم يتركب")
# The "didn't understand" message lists numbered options; this reads a reply that picks one
OPTION_PICK = re.compile(r"^\s*([1-4١-٤])\s*[.)]?\s*$")
OPTION_HUMAN = 4  # the option that hands over to the team
# Durations ("en 24h", "fi 48h", "24h/24", "7j/7") are not visit times for the slot check
DURATION = re.compile(r"\b(?:en|dans(?: les)?|sous|moins de|fi|f|khilel|9bal|avant)\s+\d{1,3}\s?h(?:eures?)?\b"
                      r"|\b\d{1,2}\s?h\s?/\s?\d{1,2}\b|\b\d{1,2}\s?j\s?/\s?7\b|\b24\s?/\s?7\b")
# What the visit costs: "free" only if the installer said so, "paid" never (no price given)
VISIT_FREE = re.compile(r"gratuit|\bfree\b|\bb-?\s?blech\b|ببلاش|مجان|غراتوي")
VISIT_PAID = re.compile(r"payante?s?\b|\bpayer la visite|visite (?:co[uû]te|est [àa] \d)|الزيارة بالفلوس")
# A booking described as confirmed (when the installer must approve the slot first)
BOOKING_CONFIRMED = re.compile(r"✅|confirmée?s?\b|réservée?s?\b|c'est noté|mconfirm|tconfirma|مأكد|تأكد")
# A message made only of greetings gets a fixed reply after a handover (after_handoff)
GREETINGS = {"aslema", "asslema", "aslama", "salam", "salem", "slm", "salut", "bonjour", "bonsoir",
             "cc", "coucou", "hello", "hi", "hey", "ahla", "ahlan", "marhba", "sba7", "msa",
             "اسلام", "سلام", "السلام", "اسلامة", "عسلامة", "صباح", "مساء", "اهلا", "أهلا", "مرحبا"}
GREETING_FILLERS = {"el", "l", "5ir", "l5ir", "lkhir", "w", "wa", "alaykom", "alaykoum", "aleykoum",
                    "3alaykom", "3likom", "alikom", "3lik", "tout", "le", "monde", "عليكم", "الخير",
                    "النور", "و"}
# A message made only of thanks / goodbye after the booking gets a fixed reply (founder 2026-11-11)
THANKS = {"merci", "mercii", "merciii", "mrc", "y3aychek", "3aychek", "ya3aychek", "y3ichek", "3ichek",
          "ya3tik", "yatik", "saha", "sa7a", "essa7a", "bslama", "besslama", "beslema", "bslema",
          "chokran", "choukran", "shukran", "thanks", "thank", "thx", "au", "revoir", "tchao", "ciao",
          "شكرا", "عيشك", "يعيشك", "يعطيك", "الصحة", "بسلامة", "مرسي"}
THANKS_FILLERS = {"bien", "beaucoup", "bcp", "bonne", "soirée", "soiree", "journée", "journee", "nuit",
                  "fin", "de", "semaine", "bon", "à", "a", "vous", "toi", "you", "ok", "okay", "d'accord",
                  "behi", "barcha", "yesser", "mrigel", "w", "el", "ya", "khouya", "brabi", "rabi",
                  "y3aychek", "ysalmek", "allah", "inchallah", "nchallah", "برشا", "باهي", "و",
                  "ربي", "يسلمك", "خويا", "ان", "شاء", "الله"}
# Typos the model makes in Darija, fixed by code before the guard (founder 2026-11-09)
TYPO_FIXES = {"mte3e3k": "mte3ek"}
# Guard problems that fixed text can fix: once slots may be offered, the customer gets the
# standard slot message instead of a handover. Price, promise, PROSOL and visit-price
# problems still go to a person.
SOFT_VIOLATIONS = {"script_mix", "slot_not_allowed", "too_long", "non_tunisian_word"}
TIMEOUT = 45  # seconds; past this the customer gets the fallback message (reply < 1 min)
# 2026-11-11: a model that still has another one behind it in the chain gets a shorter timeout
# and no retry when busy (503/429): the next model answers instead of the customer waiting.
FAST_TIMEOUT = 25
FAST_SKIP = 60  # seconds a busy model is skipped after a fast fail
MAX_WORDS = 80


# ---------- loading ----------

def load_installer(installer_id):
    path = ASSISTANT / "installers" / f"{installer_id}.json"
    if not path.exists():
        sys.exit(f"ERROR: installer config not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_templates():
    return json.loads((ASSISTANT / "templates.json").read_text(encoding="utf-8"))


def load_prompt():
    text = (ASSISTANT / "system_prompt.md").read_text(encoding="utf-8")
    return text.split("\n---\n", 1)[1].strip()


def template(templates, key, script, **values):
    return templates[key][script].format(**values)


def setting(config, key):
    return config.get(key, SETTING_DEFAULTS[key])


# ---------- conversation state ----------

def new_state(installer_id, customer="local"):
    return {"installer_id": installer_id, "customer": customer, "messages": [],
            "fields": {f: None for f in FIELDS}, "status": "qualifying", "script": None,
            "handoff": False, "handoff_reason": None, "offered_slots": [], "slot_rounds": 0,
            "errors": 0, "clarify_sent": False,
            "bill": None, "bill_photo_retries": 0}


def script_signal(text):
    """arabic / arabizi / french when the message itself shows it, else None.
    "jeudi 10h" or "ok" carry no signal: the conversation keeps its script."""
    letters = re.findall(r"[^\W\d_]", text or "")
    if not letters:
        return None
    if sum(bool(ARABIC.match(c)) for c in letters) / len(letters) > 0.5:
        return "arabic"
    # times and dates ("15h", "15h30", "29/10") are not Arabizi digits-as-letters
    low = re.sub(r"\b\d{1,2}h\d{0,2}\b|\b\d{1,2}/\d{1,2}\b", " ", text.lower())
    if re.search(r"[a-z][3579]|[3579][a-z]", low) or re.search(
            r"\b(aslema|salam|chnowa|9adech|n7eb|famma|behi|barcha|taw|mte3i|mta3|ena|enti|ey|wala|ama)\b", low):
        return "arabizi"
    # "la" and "ma" are both French and Darija ("de la fumée" / "ma fhemtech"): neither list has them.
    # QA 2026-11-09: a French safety message was answered in Darija, an Arabizi one in French.
    if re.search(r"[éèêàçù]|\b(je|vous|bonjour|bonsoir|salut|est-ce|merci|voudrais|mon|suis|il y a|est|une)\b", low):
        return "french"
    return None


def detect_script(text):
    """arabic / arabizi / french, from the customer's own message (Arabizi when unclear)."""
    return script_signal(text) or "arabizi"


def is_robot_question(text):
    low = (text or "").lower()
    return bool(ROBOT_Q.search(low)) and not TALK_TO.search(low)


def asks_for_person(text):
    """True for "I want to talk to someone from the team" in any script."""
    low = (text or "").lower()
    return bool(TALK_TO.search(low)) and bool(PERSON.search(low))


def stated_owner(text):
    """ "owner" / "tenant" when the customer says it plainly, else None (both or neither)."""
    low = (text or "").lower()
    owner = bool(OWNER.search(low)) or bool(NOT_TENANT.search(low))
    tenant = bool(TENANT.search(NOT_TENANT.sub(" ", low)))
    return None if owner == tenant else "owner" if owner else "tenant"


def asks_technical(text):
    return bool(TECHNICAL.search((text or "").lower()))


# Danger reported (spec §4.3b): handed over by code before anything else, never left to the model
SAFETY = re.compile(r"fum[ée]e|\bfeu\b|incendie|[ée]tincelle|br[uû]l[ée]|odeur de br|choc [ée]lectrique"
                    r"|[ée]lectrocut|\bdkhan|\bdo[5k]h?an|\b7ri9a|tkahrabt|darbetni el kahraba"
                    r"|دخان|حريق|شرارة|ضربتني الكهرباء|تكهربت")


def is_safety_report(text):
    return bool(SAFETY.search((text or "").lower()))


# Repeat detection (spec §4.3, QA 2026-11-09: small models answer a repeated question again
# instead of handing over). Question words, greetings and fillers don't count as content.
QUESTION_MARK = re.compile(r"\?|؟|\b(9add?ech|chnowa|chnou|kifech|wa9tech|win|3lech|chkoun|wala le|wala la"
                           r"|combien|comment|quand|pourquoi|est-ce|قداش|شنوة|كيفاش|وقتاش|وين|علاش)\b")
REPEAT_IGNORE = {"el", "l", "w", "fi", "b", "bel", "fil", "3la", "3al", "men", "ma", "la", "le", "de", "des",
                 "les", "un", "une", "et", "est", "il", "y", "a", "ce", "que", "ama", "wala", "ya3ni", "salam",
                 "aslema", "bonjour", "bonsoir", "svp", "brabi", "behi", "ok", "fhemtech", "fhemtch",
                 "9add", "9adech", "chnowa", "kifech", "wa9tech", "win", "3lech", "chkoun", "combien",
                 "comment", "quand", "pourquoi", "compris", "pas", "je", "j", "ai", "n", "vous", "و", "في",
                 "ال", "قداش", "شنوة", "كيفاش", "وقتاش", "وين", "علاش", "ما", "فهمتش"}


def content_words(text):
    return {w for w in re.findall(r"[^\W_]+", (text or "").lower()) if w not in REPEAT_IGNORE}


def is_repeat_question(state):
    """True when the customer asks again what they asked in their previous message, and the
    assistant already answered in between: hand over instead of answering a third time."""
    msgs = state["messages"]
    if len(msgs) < 3 or msgs[-1]["role"] != "customer" or msgs[-2]["role"] != "assistant":
        return False
    prev = next((m["text"] for m in reversed(msgs[:-2]) if m["role"] == "customer"), None)
    now_text = msgs[-1]["text"]
    if not prev or not (QUESTION_MARK.search(prev.lower()) and QUESTION_MARK.search(now_text.lower())):
        return False
    a, b = content_words(prev), content_words(now_text)
    shared = a & b
    return len(shared) >= 2 and len(shared) >= 0.5 * min(len(a), len(b))


def clarify_options(templates, script):
    """{number: label} from the numbered lines of the "clarify" message."""
    lines = template(templates, "clarify", script, installer_name="").splitlines()
    return {int(m[1]): m[2].strip() for m in (re.match(r"^(\d)\.\s*(.+)$", l) for l in lines) if m}


def picked_option(text):
    """The option number if the message is only "1".."4" (Latin or Arabic digits), else None."""
    m = OPTION_PICK.match(text or "")
    return m and int(m[1].translate(str.maketrans("١٢٣٤", "1234")))


def is_greeting(text):
    """True for a message that is only a greeting ("aslema", "Bonjour 👋", "السلام عليكم")."""
    words = re.sub(r"[^\w\s']", " ", (text or "").lower()).split()
    return (bool(words) and any(w in GREETINGS for w in words)
            and all(w in GREETINGS or w in GREETING_FILLERS for w in words))


def is_thanks(text):
    """True for a message that is only thanks or goodbye ("merci bien bonne soirée", "3aychek", "شكرا")."""
    words = re.sub(r"[^\w\s']", " ", (text or "").lower()).split()
    return (bool(words) and any(w in THANKS for w in words)
            and all(w in THANKS or w in THANKS_FILLERS for w in words))


def missing_required(state, config):
    f = state["fields"]
    return [req for req in config["qualification"]["required"]
            if not any(f.get(k) for k in REQUIRED_MAP.get(req, [req]))]


def tenant_block(state, config):
    """None if the customer may book, else the status to keep: "not_qualified" (tenant, no
    exception or the owner disagrees) or "qualifying" (owner's agreement not known yet)."""
    f = state["fields"]
    if not (config.get("owner_required") and f.get("owner") == "tenant"):
        return None
    if not setting(config, "tenant_with_owner_agreement"):
        return "not_qualified"
    agrees = str(f.get("owner_agrees") or "").lower()
    return None if agrees == "yes" else "not_qualified" if agrees == "no" else "qualifying"


APARTMENT = re.compile(r"appart|apartment|flat|immeuble|r[ée]sidence|شقة|شقه|apart", re.I)
# "mch f appartement", "pas un appart": the customer says it is NOT an apartment
NOT_APARTMENT = re.compile(r"(?:mch|mech|mouch|moch|machi|pas|non|موش|مش|ماهيش)\s+(?:f|fi|un|une|en|dans|d'|في)?\s*"
                           r"(?:un\s+)?(?:appart\w*|apartment|immeuble|شقة|شقه)", re.I)
# Étage de villa (founder 2026-11-30): a floor of a house, very common in Tunisia. Not an
# apartment, but the roof may be shared with whoever lives below, so the roof question is asked.
FLOOR = re.compile(r"[ée]tage|\b(?:1|2|3)\s*(?:er|[eè]me|eme)\b|rdc|rez|طابق|طبقة|ايتاج|إيتاج", re.I)


# "dari wa7di", "wa7adha", "independante": the home (and its roof) is theirs alone (founder demo
# 2026-11-30). Not "wa7ed" (one / someone).
ALONE = re.compile(r"wa7d(?:i|ek|ha|ou|o|na|kom)\b|wa7adh?(?:a|i)\b|\bseul|ind[ée]pendant|وحدي|وحدها|وحدنا|وحدك|مستقل", re.I)


def roof_alone(state, text):
    """roof_shared = "no" when an apartment/étage customer says the home is theirs alone."""
    f = state["fields"]
    if housing_kind(state) and not f.get("roof_shared") and (
            ALONE.search(text or "") or ALONE.search(str(f.get("housing") or ""))):
        f["roof_shared"] = "no"


def housing_kind(state):
    """"apartment", "floor" (étage de villa) or None (villa, house), from the housing field."""
    housing = str(state["fields"].get("housing") or "")
    if APARTMENT.search(NOT_APARTMENT.sub(" ", housing)):
        return "apartment"
    return "floor" if FLOOR.search(housing) else None


def shared_roof_pending(state):
    """The shared-roof question still to ask for an apartment or an étage de villa, else None
    (founder 2026-11-11, étage de villa 2026-11-30)."""
    f = state["fields"]
    if not housing_kind(state):
        return None
    shared = str(f.get("roof_shared") or "").lower()
    if not shared:
        return "roof_shared"
    if shared == "yes" and not f.get("neighbours_agree"):
        return "neighbours_agree"
    return None


def shared_roof_block(state, config):
    """"not_qualified" if the installer needs the neighbours' agreement and they said no."""
    f = state["fields"]
    if (setting(config, "shared_roof_needs_agreement") and str(f.get("roof_shared") or "").lower() == "yes"
            and str(f.get("neighbours_agree") or "").lower() == "no"):
        return "not_qualified"
    return None


def roof_access_pending(state):
    """Roof access still to ask before the visit times (founder 2026-11-16): asked alone once the
    housing is known, then the full slot message. Asked once: any answer closes it."""
    f = state["fields"]
    if not f.get("housing") or state.get("roof_answered"):
        return False
    return str(f.get("roof_access") or "").lower() not in ("easy", "difficult")


def can_offer_slots(state, config):
    return (not missing_required(state, config) and not tenant_block(state, config)
            and not shared_roof_pending(state) and not shared_roof_block(state, config)
            and not roof_access_pending(state))


def bill_amount(steg_bill):
    """The bill in DT if steg_bill is an amount (not a photo or a STEG reference), else None."""
    s = str(steg_bill or "")
    if re.search(r"photo|r[ée]f", s, re.I):
        return None
    m = re.search(r"\d+(?:[.,]\d+)?", s)
    amount = m and float(m.group().replace(",", "."))
    return amount if amount and 5 <= amount <= 5000 else None


def bill_period(state, config):
    """Months a typed bill amount covers: the installer's setting, else what the customer said
    (1 only if they gave the amount per month), else 2. A home (low voltage) gets a STEG bill
    every two months; monthly bills are for professional customers (steg.com.tn, checked
    2026-11-16)."""
    for v in (setting(config, "steg_bill_months"), state["fields"].get("bill_months")):
        if str(v).strip() in ("1", "2"):
            return int(str(v).strip())
    return 2


def bill_estimates(state, config):
    """Indicative size for the customer's bill (a list of one). Empty unless the bill is a
    read photo, or a DT amount and the installer shows price ranges."""
    pr = config.get("price_ranges", {})
    bill = state.get("bill") or {}
    if bill.get("estimate_ok"):
        # Bill photo with checked meter indices: the size comes from the real kWh, even when
        # the installer shows no price ranges (the range is then None)
        kwc = estimate_from_kwh(bill["kwh_month"], DEFAULT_YIELD)["kwc_recommended"]
        return [{"kwh_month": bill["kwh_month"], "months": bill["months"], "kwc": kwc,
                 "price_range": range_for(kwc, pr), "source": "photo"}]
    amount = bill_amount(state["fields"].get("steg_bill"))
    if not (pr.get("enabled") and amount):
        return []
    months = bill_period(state, config)
    kwc = solar_estimate(amount, months, kva=4, yield_kwh=DEFAULT_YIELD)["kwc_recommended"]
    return [{"bill_dt": amount, "months": months, "kwc": kwc, "price_range": range_for(kwc, pr)}]


def region_served(state, config):
    """False if a known city/governorate is outside regions_served, None if unknown."""
    served = {governorate(r) or norm(r) for r in config["regions_served"]}
    gov, city = state["fields"].get("governorate"), state["fields"].get("city")
    gov = gov and governorate(gov)
    if gov:
        return gov in served
    # an unrecognized governorate (other spelling, typo) is unknown, not "outside"
    return True if city and (governorate(city) or norm(city)) in served else None


def norm(s):
    s = s.lower().strip()
    for a, b in (("é", "e"), ("è", "e"), ("ê", "e"), ("à", "a"), ("â", "a")):
        s = s.replace(a, b)
    return s


def norm_ar(s):
    """Arabic spelling variants: hamza forms, ta marbuta, leading article."""
    s = re.sub("[أإآ]", "ا", s.strip()).replace("ة", "ه").replace("ى", "ي")
    return re.sub(r"^ال", "", re.sub(r"^ولاي[هة]\s+", "", s))


# The 24 governorates: French name -> other spellings the model or customer may use
GOVERNORATES = {
    "tunis": ["تونس"], "ariana": ["أريانة"], "ben arous": ["بن عروس"],
    "manouba": ["la manouba", "منوبة"], "nabeul": ["نابل"], "zaghouan": ["زغوان"],
    "bizerte": ["بنزرت"], "beja": ["باجة"], "jendouba": ["جندوبة"],
    "kef": ["le kef", "el kef", "الكاف"], "siliana": ["سليانة"], "sousse": ["سوسة"],
    "monastir": ["المنستير"], "mahdia": ["المهدية"], "sfax": ["صفاقس"],
    "kairouan": ["القيروان"], "kasserine": ["القصرين"], "sidi bouzid": ["سيدي بوزيد"],
    "gabes": ["قابس"], "medenine": ["مدنين"], "tataouine": ["تطاوين"],
    "gafsa": ["قفصة"], "tozeur": ["توزر"], "kebili": ["قبلي"],
}
_GOV_LOOKUP = {}
for _name, _alts in GOVERNORATES.items():
    for _s in [_name] + _alts:
        _GOV_LOOKUP[norm_ar(_s) if ARABIC.search(_s) else norm(_s)] = _name


def governorate(s):
    """Canonical French governorate name for any known spelling, else None."""
    s = re.sub(r"^(gouvernorat|governorate|wilayet)\s+(de\s+|d')?", "", norm(s))
    return _GOV_LOOKUP.get(norm_ar(s) if ARABIC.search(s) else s)


def next_slots(config, now, count=2, skip=0):
    """The next `count` free slots from availability, after min notice, skipping `skip`."""
    av = config["availability"]
    t = now + timedelta(hours=av["min_notice_hours"])
    slots, day = [], t.date()
    while len(slots) < count + skip:
        if DAYS[day.weekday()] in av["days"]:
            for hhmm in av["times"]:
                h, m = map(int, hhmm.split(":"))
                dt = datetime(day.year, day.month, day.day, h, m, tzinfo=TUNIS)
                if dt >= t:
                    slots.append(dt)
        day += timedelta(days=1)
    return slots[skip:skip + count]


def team_slots(config, now, days=SLOT_HORIZON_DAYS):
    """Every free visit slot in the next `days` days: what the team can take."""
    av = config["availability"]
    count = len(av["days"]) * len(av["times"]) * (days // 7 + 2)
    end = now + timedelta(days=days)
    return [d for d in next_slots(config, now, count=count) if d <= end]


def named_slot_parts(text, now):
    """The days and hours the customer names in a message: (day tests, hours).
    Days: weekday names (French, Arabic, Arabizi), "29/10" dates, tomorrow. Hours: "15h",
    "15:00", "l sa3a 3", "الساعة 3" (3 means 15h: no visit happens at 3 in the morning)."""
    low = (text or "").lower().translate(AR_DIGITS)
    days = []
    for i in range(7):
        words = [DAYS_FR[i], DAYS_AR[i], DAYS_AR[i].removeprefix("ال")] + DAYS_ARABIZI[i]
        if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", low) for w in words):
            days.append(lambda d, i=i: d.weekday() == i)
    for day, month in re.findall(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])", low):
        days.append(lambda d, a=int(day), b=int(month): (d.day, d.month) == (a, b))
    if re.search(r"(?<!\w)(ghodwa|8odwa|ghoudwa|demain|غدوة|غدا)(?!\w)", low):
        tomorrow = (now + timedelta(days=1)).date()
        days.append(lambda d: d.date() == tomorrow)
    hours = {int(h) for h in re.findall(r"(?<![\w/])(\d{1,2})(?:h\d*|:\d\d)(?![\w/])", low)}
    hours |= {int(h) for h in re.findall(r"(?:sa3a|الساعة)\s*(\d{1,2})(?!\d)", low)}
    hours |= {h + 12 for h in hours if 1 <= h <= 7}
    return days, hours


def customer_named_slot(text, dt, now):
    """True if the customer's message names this slot: at least a day or an hour, and
    everything named fits it ("dimanche 15h" never books lundi 15h)."""
    days, hours = named_slot_parts(text, now)
    if not days and not hours:
        return False
    if days and not any(test(dt) for test in days):
        return False
    return not hours or dt.hour in hours


def spread_days(dts, n=2):
    """n slots, on different days when possible (founder 2026-11-10: not mercredi 10h / mercredi 15h)."""
    out = []
    for d in dts:
        if len(out) < n and all(d.date() != o.date() for o in out):
            out.append(d)
    return out + [d for d in dts if d not in out][:n - len(out)]


PHONE_RUN = re.compile(r"\+?\d[\d\s.\-]*\d")


def tunisian_phone(text):
    """(number, seen): number = "+216XXXXXXXX" if the message holds a Tunisian number (optional
    +216 / 00216 / 216, then 8 digits starting 2, 3, 4, 5, 7 or 9; spaces, dots, dashes and Arabic
    digits allowed), else None. seen = the message holds some 4+ digit number (founder 2026-11-11)."""
    seen = False
    for run in PHONE_RUN.findall((text or "").translate(AR_DIGITS)):
        d = re.sub(r"\D", "", run)
        if len(d) < 4:
            continue
        seen = True
        if d.startswith("00216"):
            d = d[5:]
        elif d.startswith("216") and len(d) == 11:
            d = d[3:]
        if len(d) == 8 and d[0] in "234579":
            return "+216" + d, True
    return None, seen


ROOF_Q = {"roof_shared": re.compile(r"wa7dek|commun|jiran|وحدك|الجيران|seul|immeuble|te7tek|تحتك|dessous", re.I),
          "neighbours_agree": re.compile(r"jiran|syndic|الجيران|السانديك|copropri|te7tek|تحتك|dessous", re.I)}


def drop_questions(reply):
    """The reply without its questions (sentences ending in ? or ؟)."""
    lines = []
    for line in reply.splitlines():
        kept = [s for s in re.split(r"(?<=[.!?؟])\s+", line) if not s.rstrip().endswith(("?", "؟"))]
        if " ".join(kept).strip():
            lines.append(" ".join(kept))
    return "\n".join(lines).strip()


def roof_template(pending, kind):
    key = "ask_roof_shared" if pending == "roof_shared" else "ask_neighbours_agree"
    return key + "_floor" if kind == "floor" else key


def ask_shared_roof(reply, pending, templates, script, kind="apartment"):
    """The apartment's roof question must be this message's question. STATE is built before the
    model call, so on the turn that reveals the apartment the model didn't know (QA 2026-11-11).
    An étage de villa gets the "whoever lives below" wording (founder 2026-11-30)."""
    if ROOF_Q[pending].search(reply):
        return reply
    q = template(templates, roof_template(pending, kind), script)
    rest = drop_questions(reply)
    return f"{rest}\n{q}" if rest else q


REQUIRED_QUESTION = {"steg_bill": "ask_steg_bill", "region": "ask_region", "owner": "ask_owner",
                     "housing_roof": "ask_housing_roof"}


def missing_question(state, config):
    """The fixed question for the first thing still needed before a visit can be offered, or None
    when the customer can't book (tenant or neighbours refused). Used when the model offered times
    too early: ask what is missing instead of handing over (founder demo 2026-11-30)."""
    if tenant_block(state, config) == "not_qualified" or shared_roof_block(state, config):
        return None
    missing = missing_required(state, config)
    if missing:
        return REQUIRED_QUESTION.get(missing[0])
    if tenant_block(state, config) == "qualifying":
        return "ask_owner_agreement"
    pending = shared_roof_pending(state)
    if pending:
        return roof_template(pending, housing_kind(state))
    if roof_access_pending(state):
        return "ask_roof_access"
    return None


ROOF_ACCESS_Q = re.compile(r"sta7|s9af|سطح|toit", re.I)


OWNER_AGREES_Q = re.compile(r"mwafe9|موافق|d'accord|accord", re.I)


def ask_owner_agreement(reply, templates, script):
    """A tenant whose landlord's agreement is still unknown, at an installer that accepts tenants:
    the agreement question, never the "tenant" refusal (founder demo 2026-11-30, Volt & Solar)."""
    questions = [q for q in re.split(r"(?<=[.!?؟])\s+|\n", reply) if q.rstrip().endswith(("?", "؟"))]
    if (len(questions) == 1 and OWNER_AGREES_Q.search(questions[0])
            and "lazem el dar tkoun" not in reply and "doit appartenir" not in reply):
        return reply
    return template(templates, "ask_owner_agreement", script)


def ask_roof_access(reply, templates, script):
    """The roof-access question is this message's only question (founder 2026-11-16)."""
    questions = [s for s in re.split(r"(?<=[.!?؟])\s+|\n", reply) if s.rstrip().endswith(("?", "؟"))]
    if len(questions) == 1 and ROOF_ACCESS_Q.search(questions[0]):
        return reply
    q = template(templates, "ask_roof_access", script)
    rest = drop_questions(reply)
    return f"{rest}\n{q}" if rest else q


def wished_label(text):
    """The day/time words of a customer's message ("ena n7eb dimanche 10h" -> "dimanche 10h")."""
    low = (text or "").lower().translate(AR_DIGITS)
    words = [w for i in range(7) for w in [DAYS_FR[i], DAYS_AR[i], DAYS_AR[i].removeprefix("ال")] + DAYS_ARABIZI[i]]
    pattern = "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))
    found = re.findall(rf"(?<!\w)(?:{pattern})(?!\w)|(?<![\d/])\d{{1,2}}/\d{{1,2}}(?![\d/])|"
                       r"(?<![\w/])\d{1,2}(?:h\d*|:\d\d)(?![\w/])|(?:sa3a|الساعة)\s*\d{1,2}|"
                       r"ghodwa|8odwa|demain|غدوة", low)
    return " ".join(dict.fromkeys(found)) or (text or "").strip()[:40]


def slot_label(dt, script):
    date = f"{dt.day}/{dt.month}"
    mins = f"{dt.minute:02d}" if dt.minute else ""
    if script == "arabic":
        return f"{DAYS_AR[dt.weekday()]} {date} على الساعة {dt.hour}" + (f":{mins}" if mins else "")
    if script == "french":
        return f"{DAYS_FR[dt.weekday()]} {date} à {dt.hour}h{mins}"
    return f"{DAYS_FR[dt.weekday()]} {date} {dt.hour}h{mins}"


# ---------- LLM ----------

def build_system(config, templates, state, slots, alt_slots, can_offer, team=None):
    state_block = {
        "now_known_fields": state["fields"],
        "missing_required": missing_required(state, config),
        "status": state["status"],
        "already_greeted": any(m["role"] == "assistant" for m in state["messages"]),
        "can_offer_slots": can_offer,
        "offered_slots": slots,
        "alternative_slots_if_refused": alt_slots,
        # every slot the team can take: checks a day/time the customer names
        "team_available_slots": team or slots + alt_slots,
        # a read photo, or a typed amount if the installer shows price ranges
        "bill_estimate": est[0] if (est := bill_estimates(state, config)) else None,
        # apartments: "roof_shared" or "neighbours_agree" = ask this next (one question)
        "ask_shared_roof": shared_roof_pending(state),
        # true = ask whether the roof is easy to reach, alone, before any visit time
        "ask_roof_access": roof_access_pending(state),
    }
    tpl = {k: v for k, v in templates.items() if not k.startswith("_")}
    cfg = {k: v for k, v in config.items() if not k.startswith("_")}
    return "\n\n".join([
        load_prompt(),
        "## INSTALLER CONFIG\n" + json.dumps(cfg, ensure_ascii=False, indent=1),
        "## REFERENCE MESSAGES\n" + json.dumps(tpl, ensure_ascii=False, indent=1),
        "## STATE (written by the system for this turn)\n"
        "If already_greeted is true, do not greet or thank for the message again. "
        "If can_offer_slots is false, do not propose a visit yet. "
        "Only ever offer the exact slot strings listed here (offered_slots first; "
        "team_available_slots when the customer asks for another day or time).\n"
        + json.dumps(state_block, ensure_ascii=False, indent=1),
    ])


def gemini_body(system, contents):
    gen = {"responseMimeType": "application/json", "temperature": 0.3,
           # newer models think by default and can take over a minute; keep replies fast
           "thinkingConfig": {"thinkingLevel": os.environ.get("ASSISTANT_THINKING", "minimal")}}
    return {"system_instruction": {"parts": [{"text": system}]}, "contents": contents,
            "generationConfig": gen}


def call_gemini(system, messages, model=None, retries=2):
    """Returns (parsed_json, usage). Raises RuntimeError on failure."""
    contents = [{"role": "user" if m["role"] == "customer" else "model",
                 "parts": [{"text": m["text"]}]} for m in messages]
    return gemini_post(gemini_body(system, contents), model=model, retries=retries, examples=True)


def transcribe_audio(audio, mime, script=None, model=None):
    """Voice note -> {"text", "language": "darija"|"french", "clear"}. Its own request, so
    the reply prompt never changes. Raises RuntimeError like call_gemini."""
    if not audio:
        return {"text": "", "language": "darija", "clear": False}
    system = TRANSCRIBE_PROMPT.read_text(encoding="utf-8").replace("{script}", script or "arabizi")
    contents = [{"role": "user", "parts": [{"inline_data": {
        "mime_type": mime, "data": base64.b64encode(audio).decode("ascii")}}]}]
    out, _ = gemini_post(gemini_body(system, contents), model=model)
    out = out if isinstance(out, dict) else {}
    text = str(out.get("text") or "").strip()
    language = out.get("language") if out.get("language") in ("darija", "french") else "darija"
    return {"text": text, "language": language, "clear": bool(text) and out.get("clear") is not False}


def read_bill(image, mime, model=None):
    """Bill photo -> the model's raw JSON (bill_read_prompt.md). Its own request, like
    transcribe_audio, so the reply prompt never changes. Raises RuntimeError."""
    contents = [{"role": "user", "parts": [{"inline_data": {
        "mime_type": mime, "data": base64.b64encode(image).decode("ascii")}}]}]
    out, _ = gemini_post(gemini_body(BILL_PROMPT.read_text(encoding="utf-8"), contents), model=model)
    return out if isinstance(out, dict) else {}


def _num(v):
    """A printed number as float ("1 234,5" too), None if missing or not a number."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[\s\u00a0]", "", str(v)).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def check_bill(raw):
    """The model's reading of a bill photo -> the installer's summary, checked by code.
    outcome: checked (meter indices add up to the kWh, 1-12 months), read_unchecked (read, but
    something doesn't add up or is missing), unreadable, not_a_bill. Personal details
    (name, address) are never kept; the STEG reference is (whatsapp_assistant.md §4.5)."""
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("is_steg_bill") is False:
        return {"outcome": "not_a_bill"}
    old, new, kwh = _num(raw.get("old_index")), _num(raw.get("new_index")), _num(raw.get("kwh"))
    amount, months = _num(raw.get("amount_to_pay")), _num(raw.get("months"))
    if raw.get("readable") is False or (kwh is None and amount is None and (old is None or new is None)):
        return {"outcome": "unreadable"}
    mult = _num(raw.get("multiplier")) or 1
    problems = []
    estimate = bool(raw.get("is_estimate"))
    if estimate:
        # 2026-11-08 (4th real bill): estimated bills are common; their kWh is STEG's guess
        problems.append("facture estimée (pas de relevé réel) : kWh estimés par la STEG")
    elif old is not None and new is None:
        problems.append("nouvel index absent (facture estimée ?)")
    elif old is None or new is None:
        problems.append("index non lus")
    elif kwh is None:
        problems.append("consommation (kWh) non imprimée ou non lue")
        kwh = (new - old) * mult if new >= old else None
    elif abs((new - old) * mult - kwh) > 1:
        problems.append(f"les index ({(new - old) * mult:g} kWh) ne donnent pas la consommation "
                        f"imprimée ({kwh:g} kWh)")
    # STEG reads home meters every 4 months in towns and 6 in the countryside, and every other
    # two-monthly bill is estimated (steg.com.tn "Auto relève", checked 2026-11-16). Real bills
    # seen 2026-11-08: 2 (estimated), 4 (reading) and 8 months (a reading after missed ones)
    if months is None or months != int(months) or not 1 <= months <= MAX_BILL_MONTHS:
        problems.append("nombre de mois non lu" if months is None
                        else f"{months:g} mois (attendu 1 à {MAX_BILL_MONTHS})")
        months = None
    kwh_month = math.ceil(kwh / months) if kwh is not None and months else None
    if kwh_month is not None and not 5 <= kwh_month <= 5000:
        problems.append(f"{kwh_month} kWh/mois hors plage")
    arrears, kva = _num(raw.get("arrears")), _num(raw.get("kva"))
    paid = _num(raw.get("previous_payments"))
    flags = []
    # 2026-11-08: the viral 2019 Dehiba bill (old index 0, 171 872 DT) was a reading error
    if old == 0:
        flags.append("ancien index à 0 : compteur neuf ou erreur de relevé")
    if amount and amount > SUSPECT_AMOUNT_DT and raw.get("category") != "commercial":
        flags.append(f"montant anormal (> {SUSPECT_AMOUNT_DT} DT) : facture probablement erronée")
    if months and months > 6:  # up to 6 is a normal reading cycle (4 urban, 6 rural)
        flags.append(f"période longue ({months:g} mois) : relevé réel après des factures estimées ?")
    if paid:
        flags.append(f"paiements précédents déduits ({paid:g} DT) : le montant sous-estime la consommation")
    if arrears and arrears >= 5:  # a few millimes left over is not worth a warning
        flags.append(f"arriérés inclus ({arrears:g} DT) : le montant est gonflé")
    if raw.get("has_gas"):
        flags.append("gaz sur la facture")
    solar = {k: _num(raw.get(k)) for k in ("injection_kwh", "report_kwh", "solde_kwh", "existing_kwc",
                                           "prosol_installment", "prosol_remaining")}
    if raw.get("solar_lines") or solar["existing_kwc"]:
        kwc = f" de {solar['existing_kwc']:g} kWc" if solar["existing_kwc"] else ""
        flags.append(f"déjà équipé : installation solaire{kwc} (extension ?)")
    if raw.get("prosol_credit_line"):
        left = f", {solar['prosol_remaining']:g} échéances restantes" if solar["prosol_remaining"] else ""
        amt = f" : {solar['prosol_installment']:g} DT par facture" if solar["prosol_installment"] else ""
        flags.append(f"crédit PROSOL ELEC en cours{amt}{left}")
    if raw.get("category") == "commercial":
        flags.append("client non résidentiel (tarif commercial)")
    if kva is None:
        flags.append("puissance (kVA) non lue")
    ref = re.sub(r"\D", "", str(raw.get("steg_reference") or ""))
    outcome = "read_unchecked" if problems else "checked"
    return {"outcome": outcome, "months": int(months) if months else None, "is_estimate": estimate,
            "period_start": raw.get("period_start"), "period_end": raw.get("period_end"),
            "old_index": old, "new_index": new, "kwh": kwh, "kwh_month": kwh_month, "kva": kva,
            "category": raw.get("category"), "amount_to_pay": amount, "arrears": arrears,
            "previous_payments": paid,
            "has_gas": bool(raw.get("has_gas")), "solar_lines": bool(raw.get("solar_lines")), **solar,
            "prosol_credit_line": bool(raw.get("prosol_credit_line")),
            "steg_reference": ref or None, "problems": problems, "flags": flags,
            "unclear_fields": [str(f) for f in raw.get("unclear_fields") or []],
            # an existing installation's bill shows net kWh: no size for the customer
            "estimate_ok": outcome == "checked" and not raw.get("solar_lines") and not solar["existing_kwc"]}


def bill_steg_field(bill):
    """The steg_bill lead field for a read bill photo, e.g. 'photo: 159.952 DT, 600 kWh / 2 mois'."""
    parts = [f"{bill['amount_to_pay']:g} DT" if bill.get("amount_to_pay") is not None else None,
             f"{bill['kwh']:g} kWh / {bill['months']:g} mois"
             if bill.get("kwh") is not None and bill.get("months") else None]
    label = "photo" if bill["outcome"] == "checked" else "photo (à vérifier)"
    return f"{label}: {', '.join(p for p in parts if p)}" if any(parts) else label


def apply_bill(state):
    """Lead fields owned by the code once a bill photo is read: steg_bill, and the months
    when the reading checks out."""
    bill = state.get("bill")
    if bill:
        state["fields"]["steg_bill"] = bill_steg_field(bill)
        if bill["outcome"] == "checked":
            state["fields"]["bill_months"] = bill["months"]


def bill_summary_text(bill):
    """Short French summary of a read bill for the installer (demo panel; later the lead
    notification and the Leads sheet row)."""
    if not bill or bill.get("outcome") not in ("checked", "read_unchecked"):
        return "Facture STEG : pas lue"
    fmt = lambda v: "?" if v is None else f"{v:g}"
    head = "vérifiée ✓" if bill["outcome"] == "checked" else "à vérifier : " + "; ".join(bill["problems"])
    lines = [f"Facture STEG (photo) : {head}"]
    period = f" ({bill['period_start']} → {bill['period_end']})" if bill.get("period_start") else ""
    lines.append(f"Période : {fmt(bill.get('months'))} mois{period}")
    lines.append(f"Index : {fmt(bill.get('old_index'))} → {fmt(bill.get('new_index'))} = "
                 f"{fmt(bill.get('kwh'))} kWh pris au réseau ({fmt(bill.get('kwh_month'))} kWh/mois)")
    if any(bill.get(k) is not None for k in ("injection_kwh", "report_kwh", "solde_kwh")):
        lines.append(f"Solaire existant : injecté {fmt(bill.get('injection_kwh'))} kWh, report "
                     f"{fmt(bill.get('report_kwh'))} kWh, solde {fmt(bill.get('solde_kwh'))} kWh")
    cat = {"domestic": "domestique", "commercial": "non résidentiel"}.get(bill.get("category"), "?")
    lines.append(f"Puissance : {fmt(bill.get('kva'))} kVA · Catégorie : {cat}")
    lines.append(f"Montant à payer : {fmt(bill.get('amount_to_pay'))} DT"
                 + (f" (dont arriérés {fmt(bill['arrears'])} DT)" if bill.get("arrears") else ""))
    if bill.get("steg_reference"):
        lines.append(f"Référence STEG : {bill['steg_reference']}")
    if bill.get("flags"):
        lines.append("À noter : " + " ; ".join(bill["flags"]))
    return "\n".join(lines)


class ModelUnavailable(RuntimeError):
    """Daily quota used up or overloaded after retries: another model may still answer."""


def unreachable(model, e):
    """Timeout or no connection: skip this model for 5 min and let the chain try the next one.
    2026-11-08: gemini-3.8-flash timed out on every bill photo, and the chain used to stop there."""
    log_call(model, type(e).__name__)
    _used_up[model] = time.time() + 300
    raise ModelUnavailable(f"{model} unreachable: {type(e).__name__}") from e


_used_up = {}  # model -> time to try it again: quota reset, or 5 min when overloaded (this process only)


def gemini_post(body, model=None, retries=2, examples=False):
    """Sends one request; returns (parsed_json, usage), usage["model"] = the model that
    answered. Without a named model, falls back down the chain. Raises RuntimeError.
    examples=True (reply requests): OpenRouter models also get the worked examples."""
    load_env()
    if model:
        return post_model(body, model, retries, examples)
    fallbacks = os.environ.get("ASSISTANT_FALLBACK_MODELS")
    chain = [os.environ.get("ASSISTANT_MODEL", DEFAULT_MODEL)]
    if fallbacks is not None:
        chain += [m.strip() for m in fallbacks.split(",") if m.strip()]
    else:
        chain += FALLBACK_MODELS + (OPENROUTER_FALLBACKS if os.environ.get("OPENROUTER_API_KEY") else [])
    def blocked(m):  # OpenRouter's free daily quota is one pool for the account, kept under "openrouter:"
        return max(_used_up.get(m, 0), _used_up.get(OPENROUTER, 0) if m.startswith(OPENROUTER) else 0) > time.time()
    error = None
    chain = list(dict.fromkeys(chain))
    for i, m in enumerate(chain):
        if blocked(m):
            error = error or RuntimeError(f"{m} unavailable (quota used up or overloaded)")
            continue
        fast = any(not blocked(n) for n in chain[i + 1:])  # another model can still answer
        try:  # each model gets its own copy: post_model may drop thinkingConfig
            return post_model({**body, "generationConfig": dict(body["generationConfig"])}, m, retries,
                              examples, fast=fast)
        except ModelUnavailable as e:
            error = e
    raise error


def log_call(model, status, until=None):
    """Quota bookkeeping: the free tier counts requests per model per day. Never breaks a reply."""
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")
    try:
        CALLS.parent.mkdir(parents=True, exist_ok=True)
        with open(CALLS, "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": iso(time.time()), "model": model, "status": status,
                                "until": iso(until) if until else None}) + "\n")
    except OSError:
        pass


def parse_json(text):
    """The JSON object in a reply; models without JSON mode may wrap it in ``` fences or prose."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        return json.loads(text[start:end + 1])


def openai_messages(body):
    """A Gemini request body -> OpenAI-style chat messages (system, text, image, audio)."""
    msgs = [{"role": "system", "content": body["system_instruction"]["parts"][0]["text"]}]
    for c in body["contents"]:
        parts = []
        for p in c["parts"]:
            if "text" in p:
                parts.append({"type": "text", "text": p["text"]})
            elif "inline_data" in p:
                mime, data = p["inline_data"]["mime_type"], p["inline_data"]["data"]
                if mime.startswith("image/"):
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
                else:
                    fmt = mime.split("/")[-1].split(";")[0].replace("mpeg", "mp3").replace("x-wav", "wav")
                    parts.append({"type": "input_audio", "input_audio": {"data": data, "format": fmt}})
        text_only = len(parts) == 1 and parts[0]["type"] == "text"
        msgs.append({"role": "assistant" if c["role"] == "model" else "user",
                     "content": parts[0]["text"] if text_only else parts})
    return msgs


def next_utc_midnight():
    now = datetime.now(timezone.utc)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def post_openrouter(body, model, retries, examples=False, fast=False):
    """Same contract as the Gemini path of post_model, for an "openrouter:<id>" model."""
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        raise ModelUnavailable("OPENROUTER_API_KEY missing in .env (create one at openrouter.ai/keys)")
    model_id = model[len(OPENROUTER):]
    messages = openai_messages(body)
    if examples and OPENROUTER_EXAMPLES.exists():
        add_on = OPENROUTER_EXAMPLES.read_text(encoding="utf-8").split("\n---\n", 1)[-1].strip()
        messages[0]["content"] += "\n\n" + add_on
    req = {"model": model_id, "messages": messages,
           "temperature": body["generationConfig"].get("temperature", 0.3),
           "response_format": {"type": "json_object"}}
    for attempt in range(retries + 1):
        try:
            r = requests.post(OPENROUTER_URL, json=req, timeout=FAST_TIMEOUT if fast else TIMEOUT,
                              headers={"Authorization": f"Bearer {key}", "X-Title": "Scalqo assistant"})
        except (requests.Timeout, requests.ConnectionError) as e:
            unreachable(model, e)
        except requests.RequestException as e:
            raise RuntimeError(f"OpenRouter request failed: {type(e).__name__}") from e
        try:  # errors can also come back with HTTP 200 and an "error" object
            data = r.json()
        except ValueError:
            data = {}
        err = data.get("error") if isinstance(data, dict) else None
        status = (err.get("code") if isinstance(err, dict) and isinstance(err.get("code"), int) else None) \
            or r.status_code
        detail = (err.get("message") if isinstance(err, dict) else None) or r.text
        if status == 429 and "per-day" in r.text:
            # the account's free daily quota: every free OpenRouter model is used up until reset
            reset = (r.headers or {}).get("X-RateLimit-Reset", "")
            until = int(reset) / 1000 if reset.isdigit() else next_utc_midnight()
            log_call(model, 429, until=until)
            _used_up[OPENROUTER] = until
            raise ModelUnavailable(f"OpenRouter free daily quota reached, resets in "
                                   f"~{max(0, int(until - time.time())) // 3600}h")
        log_call(model, status)
        if status == 400 and "response_format" in req and re.search(r"response_format|json", detail, re.I):
            req.pop("response_format")  # model has no JSON mode: ask anyway, parse_json copes
            continue
        if fast and status in (429, 502, 503):
            _used_up[model] = time.time() + FAST_SKIP  # busy: the next model answers now
            raise ModelUnavailable(f"OpenRouter HTTP {status} ({model_id}), trying the next model")
        if status in (429, 502, 503) and attempt < retries:
            time.sleep(5)  # per-minute limit or the free provider busy upstream
            continue
        if status != 200 or err:
            if status in (404, 429, 502, 503):  # busy, or no provider for this model/input (audio)
                _used_up[model] = time.time() + 300
                raise ModelUnavailable(f"OpenRouter HTTP {status} ({model_id}): {detail[:500]}")
            raise RuntimeError(f"OpenRouter HTTP {status} ({model_id}): {detail[:500]}")
        try:
            text = data["choices"][0]["message"]["content"]
            u = data.get("usage") or {}
            return parse_json(text), {"promptTokenCount": u.get("prompt_tokens", 0),
                                      "candidatesTokenCount": u.get("completion_tokens", 0), "model": model}
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
            if attempt == retries:
                raise RuntimeError(f"Bad model output: {e}: {str(data)[:300]}")
    raise RuntimeError("OpenRouter: retries exhausted")


def post_model(body, model, retries, examples=False, fast=False):
    """fast=True: another model follows in the chain, so give up quickly (FAST_TIMEOUT, no busy retry)."""
    if model.startswith(OPENROUTER):
        return post_openrouter(body, model, retries, examples, fast)
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing in .env (create one in Google AI Studio)")
    gen = body["generationConfig"]
    for attempt in range(retries + 1):
        try:
            r = requests.post(API_URL.format(model=model), json=body, timeout=FAST_TIMEOUT if fast else TIMEOUT,
                              headers={"x-goog-api-key": key})
        except (requests.Timeout, requests.ConnectionError) as e:
            unreachable(model, e)
        except requests.RequestException as e:
            raise RuntimeError(f"Gemini request failed: {type(e).__name__}") from e
        daily = r.status_code == 429 and "PerDay" in r.text
        if not daily:
            log_call(model, r.status_code)
        if r.status_code == 400 and "thinking" in r.text.lower() and "thinkingConfig" in gen:
            gen.pop("thinkingConfig")  # model doesn't accept this setting: retry without it
            continue
        if daily:
            # daily quota: waiting won't help, fail now with the useful part of the message
            retry = re.search(r'"retryDelay":\s*"(\d+)s"', r.text)
            seconds = int(retry.group(1)) if retry else 3600
            log_call(model, r.status_code, until=time.time() + seconds)
            _used_up[model] = time.time() + seconds
            raise ModelUnavailable(f"Gemini daily quota reached for {model}, resets in ~{seconds // 3600}h")
        if fast and r.status_code in (429, 500, 503):
            _used_up[model] = time.time() + FAST_SKIP  # busy: the next model answers now
            raise ModelUnavailable(f"Gemini HTTP {r.status_code} ({model}), trying the next model")
        if r.status_code == 429 and attempt < retries:
            time.sleep(20)  # per-minute rate limit: wait and retry
            continue
        if r.status_code in (500, 503) and attempt < retries:
            time.sleep(5)  # "high demand" overload on Google's side, usually brief
            continue
        if r.status_code != 200:
            try:  # the message itself, not the first 300 chars of JSON padding
                detail = r.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                detail = r.text
            if r.status_code not in (429, 500, 503):
                raise RuntimeError(f"Gemini HTTP {r.status_code} ({model}): {detail[:500]}")
            _used_up[model] = time.time() + 300  # still busy after retries: skip it for 5 min
            raise ModelUnavailable(f"Gemini HTTP {r.status_code} ({model}): {detail[:500]}")
        data = r.json()
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text), {**data.get("usageMetadata", {}), "model": model}
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            if attempt == retries:
                raise RuntimeError(f"Bad model output: {e}: {str(data)[:300]}")
    raise RuntimeError("Gemini: retries exhausted")


# ---------- guard ----------

def number_variants(n):
    n = int(n)
    return {str(n), f"{n:,}".replace(",", " "), f"{n:,}".replace(",", "."), f"{n:,}"}


DEFAULT_PRICE_LABEL = "à confirmer lors de la visite"


def price_labels(config):
    """All accepted price labels. `price_ranges.label` is a string or {script: label};
    any of them counts, since the model may keep the French one in a Darija reply."""
    lbl = config.get("price_ranges", {}).get("label") or DEFAULT_PRICE_LABEL
    return [l for l in (lbl.values() if isinstance(lbl, dict) else [lbl]) if l]


def guard(reply, script, config, state, allowed_slots, can_offer):
    """Code check of a reply before sending. Returns a list of violations (empty = safe)."""
    v = []
    low = reply.lower()
    words = len(reply.split())
    if words > MAX_WORDS:
        v.append(f"too_long:{words}_words")

    # Darija: banned words from the glossary "Avoid" table
    for w in load_avoid():
        if re.search(rf"\b{re.escape(w)}\b", low):
            v.append(f"non_tunisian_word:{w}")

    # One script per message (the price labels and brand words are allowed).
    # The patterns are normalized like the reply, or "à" in the label never matches.
    labels = price_labels(config)
    stripped = re.sub("|".join(re.escape(norm(l)) for l in labels) + r"|steg|prosol|elec|dt|kw|"
                      + re.escape(norm(config["installer_name"])), "", norm(reply))
    if script == "arabic":
        if len(re.findall(r"[a-z]{3,}", stripped)) > 2:
            v.append("script_mix:latin_in_arabic")
    elif ARABIC.search(reply):
        v.append("script_mix:arabic_in_latin")

    # Money: only configured range amounts (with the label) or the customer's own bill.
    # Once the bill is a DT amount, only the size estimated from it.
    pr = config.get("price_ranges", {})
    items = pr.get("items", []) if pr.get("enabled") else []
    estimates = bill_estimates(state, config)
    if estimates:
        items = [e["price_range"] for e in estimates if e["price_range"]]
    allowed_amounts = set()
    for item in items:
        allowed_amounts |= number_variants(item["from_dt"])
    bill_nums = re.findall(r"\d+", state["fields"].get("steg_bill") or "")
    for b in bill_nums:
        allowed_amounts |= number_variants(b)
    money = re.findall(r"(\d[\d .,]*\d|\d)\s*(?:dt|tnd|dinars?|دينار|د\.ت|mille|alf|ألف)", low)
    for amt in money:
        amt = amt.strip()
        if amt not in allowed_amounts:
            v.append(f"price_not_allowed:{amt}")
        elif amt not in bill_nums and not any(norm(l) in norm(reply) for l in labels):
            v.append("price_without_label")
    allowed_kw = set()
    for kwc in [i["kwc"] for i in items] + [e["kwc"] for e in estimates]:
        allowed_kw |= {f"{kwc:g}", f"{kwc:g}".replace(".", ",")}
    for kw in re.findall(r"(\d+(?:[.,]\d+)?)\s*(?:kw|kwc|كيلوات)", low):
        if kw not in allowed_kw:
            v.append(f"kw_not_allowed:{kw}")
    if re.search(r"\d+\s*%", reply):
        v.append("percentage_figure")
    # PROSOL is never brought up by the assistant: only after the customer named it
    # (founder 2026-11-09: the topic is first discussed with each installer)
    if PROSOL.search(reply) and not any(m["role"] == "customer" and PROSOL.search(m["text"])
                                        for m in state.get("messages", [])):
        v.append("prosol_not_raised_by_customer")

    # Promises that always need a person
    # (subsidy amounts and savings figures are caught by the money and % checks above)
    for pat, name in [(r"garanti|ضمان|guarantee", "guarantee"),
                      (r"cr[ée]dit|ta9sit|تقسيط|plusieurs fois", "financing")]:
        if re.search(pat, low):
            v.append(f"promise:{name}")
    # The visit's price: "free" only if the installer said so; otherwise nothing at all
    if VISIT_FREE.search(low) and setting(config, "visit_free") is not True:
        v.append("visit_price:free")
    if VISIT_PAID.search(low):
        v.append("visit_price:paid")

    # Slots: any time mentioned must be one the engine computed
    # (times, dates and day names must all come from those slots)
    low = DURATION.sub(" ", low)
    times = re.findall(r"\b\d{1,2}\s?h(?:\d{2})?\b|\b\d{1,2}:\d{2}\b|الساعة\s*\d{1,2}", low)
    dates = re.findall(r"\b\d{1,2}/\d{1,2}\b", low)
    days = [d for d in DAYS_FR + DAYS_AR if re.search(rf"(?<!\w){d}(?!\w)", low)]
    if times or dates:
        if not can_offer:
            v.append("slots_offered_too_early")
        # booking confirmations are fixed messages; the model never calls a slot confirmed
        # when the installer approves slots first
        if setting(config, "booking_status") != "booked" and BOOKING_CONFIRMED.search(low):
            v.append("promise:booking_confirmed")
        allowed_text = " ".join(allowed_slots).lower().replace(" ", "")
        for t in times + dates + days:
            if t.replace(" ", "") not in allowed_text:
                v.append(f"slot_not_allowed:{t}")
    return v


def fix_typos(reply):
    for wrong, right in TYPO_FIXES.items():
        reply = re.sub(rf"\b{wrong}\b", right, reply, flags=re.I)
    return reply


def add_bill_size(reply, state, config, templates, script):
    """After a checked bill photo, the size must reach the customer (founder demo 2026-11-10:
    the model only said "thanks for the bill"). If the reply doesn't give it, code adds the fixed
    size line (and the price line when the installer shows ranges) before the reply's question."""
    est = bill_estimates(state, config)
    if len(est) != 1 or est[0].get("source") != "photo":
        return reply
    kwc = f"{est[0]['kwc']:g}"
    low = re.sub(r"(?<=\d),(?=\d)", ".", reply.lower())  # "2,5 kWc" -> "2.5 kwc"
    if re.search(rf"(?<![\d.]){re.escape(kwc)}(?:\.0)?\s*(?:kw|كيلو)", low):
        return reply  # the model already gave it
    shown = kwc.replace(".", ",") if script == "french" else kwc
    lines = [template(templates, "bill_size_line", script, kwc=shown)]
    pr = est[0].get("price_range")
    if pr:
        lines.append(template(templates, "price_range_line", script, kwc=pr["kwc"], from_dt=pr["from_dt"]))
    size = " ".join(lines)
    parts = re.split(r"(?<=[.!?؟])\s+", reply.strip())
    if len(parts) > 1 and parts[-1].rstrip().endswith(("?", "؟")):
        return " ".join(parts[:-1]) + "\n" + size + "\n" + parts[-1]
    return f"{reply.strip()}\n{size}"


# ---------- one turn ----------

def handle_message(state, text, config, templates, now=None, kind="text", model=None, audio=None,
                   image=None):
    """Process one customer message. Mutates state; returns a result dict (reply may be None).
    A voice note is kind="audio" with audio=(bytes, mime); without audio it gets "please type".
    A photo is kind="image" with image=(bytes, mime): it is read as a STEG bill. Without the
    image (caption only) it stays "[Photo envoyée]" as before."""
    now = now or datetime.now(TUNIS)
    name = config["installer_name"]
    # The conversation keeps its script unless this message itself shows another one:
    # "jeudi 10h" or "4" in an Arabizi conversation stays Arabizi
    signal = script_signal(text) if kind != "audio" else None
    first_message = not state["script"]
    from_voice = False  # set once a voice note is transcribed
    if signal:
        state["script"] = signal
    script = state["script"] or "arabizi"
    caption = text
    if kind == "image":
        text = f"[Photo envoyée] {text}".strip()
    elif kind == "audio":
        text = "[Message vocal]"
    state["messages"].append({"role": "customer", "text": text, "ts": now.isoformat()})
    result = {"reply": None, "violations": [], "raw_reply": None, "usage": {}, "error": None,
              "transcript": None, "bill": None}

    def finish(reply, clarify=False):
        state["clarify_sent"] = clarify
        if reply:
            state["messages"].append({"role": "assistant", "text": reply, "ts": now.isoformat()})
        result.update(reply=reply, status=state["status"], fields=dict(state["fields"]),
                      handoff=state["handoff"], handoff_reason=state["handoff_reason"],
                      script=script)
        log_turn(state, result)
        return result

    def hand_over(reason):
        priority = HANDOFF_PRIORITY.get(reason, "standard")
        if reason == "complaint" and any(w in text.lower() for w in THREAT_WORDS):
            priority = "immediate"  # threat of a public post or legal action
        state.update(handoff=True, handoff_reason=reason, handoff_priority=priority, status="handoff")
        result["handoff_priority"] = priority
        # Complaint and safety get their own fixed wording; every other reason the default
        key = f"handoff_{reason}" if f"handoff_{reason}" in templates else "handoff"
        return finish(template(templates, key, script, installer_name=name))

    def clarify():
        # Not understood: ask again with numbered options instead of handing over
        return finish(template(templates, "clarify", script, installer_name=name), clarify=True)

    def fail(e):
        # Technical failure: alert the team, but don't lock the conversation; the next
        # message tries the model again. Send the fallback once, not on every failed turn.
        result["error"] = str(e)
        state["errors"] = state.get("errors", 0) + 1
        fallback = template(templates, "fallback_error", script, installer_name=name)
        already_sent = any(m["role"] == "assistant" and m["text"] == fallback
                           for m in state["messages"][-3:])
        return finish(None if already_sent else fallback)

    if state["handoff"]:
        # A person has the conversation now: the model is never called again. If the
        # installer chose it, the robot question and plain greetings get fixed text.
        if setting(config, "after_handoff") == "robot_and_greetings" and kind == "text":
            if is_robot_question(text):
                return finish(template(templates, "robot", script, installer_name=name))
            if is_greeting(text):
                return finish(template(templates, "handoff_greeting", script, installer_name=name))
        return finish(None)
    if kind == "audio":
        if audio is None:
            return finish(template(templates, "voice_note", script))
        try:
            heard = transcribe_audio(audio[0], audio[1], script=state["script"], model=model)
        except RuntimeError as e:
            # Founder demo 2026-12-01: the free Gemini quota ran out and no fallback model takes
            # audio, so the voice note got fallback_error ("the team will answer"), read as a
            # handover. Ask the customer to type instead: the next text message still works.
            result["error"] = str(e)
            state["errors"] = state.get("errors", 0) + 1
            return finish(template(templates, "voice_unavailable", script))
        if not heard["clear"]:
            state["messages"][-1]["text"] = "[Message vocal] (inaudible)"
            return clarify()  # asking again beats a confident reply to a wrong guess
        # Speech has no script: the conversation keeps its own, a first voice note sets it
        if not state["script"]:
            # founder demo 2026-11-10: a Darija voice note transcribed in Arabic letters set
            # "arabizi", the model answered in Arabic script and the guard handed over at once
            state["script"] = ("arabic" if script_signal(heard["text"]) == "arabic"
                               else "french" if heard["language"] == "french" else "arabizi")
        script = state["script"]
        text = result["transcript"] = heard["text"]
        state["messages"][-1]["text"] = f"[Message vocal] {text}"
        kind = "text"  # from here on the transcript is handled like typed text
        from_voice = True
    prev_bill = state["fields"].get("steg_bill")
    photo_read = False
    if kind == "image" and image:
        try:
            bill = check_bill(read_bill(image[0], image[1], model=model))
        except RuntimeError as e:
            result["error"] = f"bill photo not read: {e}"  # the reply still goes through
            bill = {"outcome": "error"}
        result["bill"] = bill
        if bill["outcome"] in ("checked", "read_unchecked"):
            state["bill"] = bill
            apply_bill(state)
            photo_read = True
            state["messages"][-1]["text"] = f"[Photo facture STEG lue] {caption}".strip()
        elif bill["outcome"] == "unreadable":
            state["messages"][-1]["text"] = f"[Photo envoyée] (facture illisible) {caption}".strip()
            if not state.get("bill_photo_retries"):
                # ask once for a clearer photo or the STEG reference; next time, carry on
                state["bill_photo_retries"] = 1
                return finish(template(templates, "bill_photo_unclear", script))
    option = kind == "text" and state.get("clarify_sent") and picked_option(text)
    if option == OPTION_HUMAN or (kind == "text" and asks_for_person(text)):
        return hand_over("asks_human")  # the customer can reach a person at any time
    if option:
        # The model sees the option's wording, not a bare number
        label = clarify_options(templates, script).get(option)
        if label:
            state["messages"][-1]["text"] = f"{state['messages'][-1]['text'].strip()} ({label})"
    if is_robot_question(text):
        # Honesty is a hard rule, so the answer is fixed text, not the model's. Fields
        # in this message are still read next turn: the model sees the whole history.
        return finish(template(templates, "robot", script, installer_name=name))
    if kind == "text" and is_safety_report(text):
        if first_message and not signal:
            script = state["script"] = detect_script(text)  # a French first message gets French
        return hand_over("safety")
    if kind == "text" and asks_technical(text):
        return hand_over("technical")  # feasibility needs the visit; no model guesses it
    if kind == "text" and is_repeat_question(state):
        return hand_over("asks_human")  # asked again after an answer: the answer didn't help
    owner = stated_owner(text)
    if owner:
        # Said in plain words: the code records it, so no model asks again. A tenant's
        # owner-agreement question still goes through the model (owner_agrees).
        state["fields"]["owner"] = owner

    can_offer = can_offer_slots(state, config)
    prev_chosen = state["fields"].get("chosen_slot")
    team_dts = team_slots(config, now)
    slots = [slot_label(d, script) for d in team_dts[:2]]
    alt = [slot_label(d, script) for d in spread_days(team_dts[2:])]
    team = [slot_label(d, script) for d in team_dts]
    # any label of a free slot, in any script -> its time (the script may change below)
    slot_dt = {slot_label(d, s): d for d in team_dts for s in SCRIPTS}
    shown = {slot_dt[s] for s in state.get("offered_slots", []) if s in slot_dt}

    def thank_by_name():
        state["name_done"] = True
        key = "confirm_slot_named" if state["status"] == "booked" else "request_slot_named"
        text_ = template(templates, key, script, installer_name=name, name=state["fields"].get("customer_name") or "")
        return finish(re.sub(r" {2,}", " ", text_))  # no name given: "Ya3tik essa7a 🙏"

    if state.get("phone_asked_again") and not state.get("name_done") and kind == "text":
        # The answer to the 2nd (last) phone question: code only, no model call
        number, _ = tunisian_phone(text)
        if number:
            state["fields"]["customer_phone"] = number
        else:
            state["phone_missing"] = True  # the installer's summary says "pas de téléphone"
        return thank_by_name()
    if kind == "text" and can_offer and not state["fields"].get("wished_slot"):
        # A day/time the team doesn't have: the 1st time the model declines and offers free
        # slots; the 2nd time we stop proposing and pass the customer's time on as a request
        days, hours = named_slot_parts(text, now)
        if (days or hours) and not any(customer_named_slot(text, d, now) for d in team_dts):
            state["busy_named"] = state.get("busy_named", 0) + 1
            if state["busy_named"] >= 2:
                wished = state["fields"]["wished_slot"] = wished_label(text)
                state["status"] = "slot_requested"
                return finish(template(templates, "request_wished_slot", script,
                                       installer_name=name, slot=wished))

    if (kind == "text" and state["status"] in ("booked", "slot_requested") and is_thanks(text)
            and (state.get("name_done") or not state.get("name_asked"))):
        # A thank-you after the booking needs no model: saves a request and can't fail
        # (founder demo 2026-11-11: the whole chain failed on "merci bien bonne soiree")
        return finish(template(templates, "thanks_after_booking", script))

    try:
        out, usage = call_gemini(build_system(config, templates, state, slots, alt, can_offer, team),
                                 state["messages"], model=model)
    except RuntimeError as e:
        return fail(e)
    result["usage"] = usage
    reply = (out.get("reply") or "").strip()
    result["raw_reply"] = reply
    reply = fix_typos(reply)

    for k, val in (out.get("fields") or {}).items():
        if k in FIELDS and k != "customer_phone" and val not in (None, "", "null"):
            state["fields"][k] = val
    apply_bill(state)  # read from the photo by code: the model's "photo" never overwrites it
    roof_alone(state, text)
    if state.get("roof_asked") and kind in ("text", "audio"):
        state["roof_answered"] = True  # asked once: whatever the answer, the visit comes next
    # The model may tell Arabizi from French better than the regex, never Arabic from Latin,
    # and only when this message shows a Latin script (or it is the first one)
    if (out.get("script") in ("arabizi", "french") and script != "arabic"
            and (signal in ("arabizi", "french") or (first_message and kind == "text"))):
        script = state["script"] = out["script"]

    if state.get("name_asked") and not state.get("name_done") and kind == "text":
        # The answer to the booking message's name + phone question. The name is asked once;
        # a missing or invalid number is asked once more (founder 2026-11-11)
        number, seen = tunisian_phone(text)
        if number:
            state["fields"]["customer_phone"] = number
        if out.get("handoff") or state["status"] not in ("booked", "slot_requested"):
            state["name_done"] = True
        elif state["fields"].get("customer_phone"):
            return thank_by_name()
        else:
            state["phone_asked_again"] = True
            return finish(template(templates, "ask_phone_invalid" if seen else "ask_phone_missing", script))

    # Engine rules: the code, not the model, has the last word
    if out.get("unclear"):
        return clarify()
    if out.get("handoff"):
        reason = out.get("handoff_reason")
        if reason not in HANDOFF_REASONS or reason == "out_of_scope":
            return clarify()
        customer_named_prosol = any(m["role"] == "customer" and PROSOL.search(m["text"])
                                    for m in state.get("messages", []))
        if (reason == "subsidy" and setting(config, "prosol_collect") and customer_named_prosol
                and region_served(state, config) is not False):
            # The installer prepares PROSOL dossiers: collect what is missing first, then hand over
            key = missing_question(state, config)
            if key:
                if key == "ask_roof_access":
                    state["roof_asked"] = True
                state["fields"]["prosol_interest"] = "yes"
                state["status"] = "qualifying"
                q = template(templates, key, script)
                if state.get("prosol_intro_sent"):
                    return finish(q)
                state["prosol_intro_sent"] = True
                return finish(template(templates, "prosol_collect", script, installer_name=name) + "\n" + q)
        return hand_over(reason)
    if region_served(state, config) is False:
        return hand_over("region_not_served")

    voice_bill = state["fields"].get("steg_bill")
    if (from_voice and voice_bill and voice_bill != prev_bill
            and state["status"] not in ("booked", "slot_requested")):
        # Founder demo 2026-12-01: a voice note saying 300 DT was transcribed as 500 DT, and the
        # size and price would rest on it. An amount heard in a voice note is read back first;
        # the customer's answer (yes, or the right amount) goes to the model as usual.
        line = template(templates, "confirm_voice_bill", script, bill=voice_bill)
        if first_message:
            line = template(templates, "greeting", script, installer_name=name) + "\n" + line
        return finish(line)

    can_offer = can_offer_slots(state, config)
    # Any free team slot may be offered, from the first offer on (a "jeudi ma najemch"
    # before any offer gets other days straight away)
    allowed = [slot_label(d, script) for d in team_dts]
    chosen = state["fields"].get("chosen_slot")
    # A booking is a slot the customer was shown and picked, or a day/time the customer
    # named themselves that the team has free. The model's word alone never books.
    chosen_dt = slot_dt.get(chosen) if chosen else None
    if chosen and (chosen_dt is None or not can_offer or (
            chosen_dt not in shown and not customer_named_slot(text, chosen_dt, now))):
        state["fields"]["chosen_slot"] = chosen = None
    elif chosen:
        chosen = state["fields"]["chosen_slot"] = slot_label(chosen_dt, script)
    if chosen and chosen_dt != slot_dt.get(prev_chosen):  # same slot in another script: not a new booking
        # The booking message is fixed text: "booked" or only "slot requested", as the
        # installer decided. The model's own confirmation is never sent.
        state["status"] = setting(config, "booking_status")
        key = "confirm_slot" if state["status"] == "booked" else "request_slot"
        given = state["fields"].get("customer_name")
        if given and state["fields"].get("customer_phone"):
            key += "_named"
        else:
            state["name_asked"] = True  # the booking message asks name + phone (founder 2026-11-11)
        return finish(template(templates, key, script, installer_name=name, slot=chosen, name=given or ""))

    violations = guard(reply, script, config, state, allowed, can_offer)
    result["violations"] = violations
    if (violations and can_offer and not chosen and len(allowed) >= 2
            and all(v.split(":")[0] in SOFT_VIOLATIONS for v in violations)):
        # Gentler than a handover: the standard slot message (fixed text, always safe).
        # Slots already shown -> two others, with "not free then" if the customer named a time.
        offered = state.get("offered_slots") or []
        if not offered:
            reply = template(templates, "propose_slots", script, slot_a=allowed[0], slot_b=allowed[1])
            pair = allowed[:2]
        else:
            fresh = [s for s in allowed if s not in offered]
            pair = fresh[:2] if len(fresh) >= 2 else allowed[:2]
            line = template(templates, "propose_slots", script,
                            slot_a=pair[0], slot_b=pair[1]).splitlines()[-1]
            days, hours = named_slot_parts(text, now)
            reply = (template(templates, "slot_unavailable", script) + "\n" + line
                     if days or hours else line)
        result["guard_fallback"] = True
        if pair != offered:
            state["slot_rounds"] += 1
        state["status"] = "slots_proposed"
        state["offered_slots"] = pair
        return finish(reply)
    names = {v.split(":")[0] for v in violations}
    if "slots_offered_too_early" in names and names <= SOFT_VIOLATIONS | {"slots_offered_too_early"}:
        # Times offered before everything is known: the fixed question for what is missing
        # (founder demo 2026-11-30: an étage de villa was handed over instead of asked)
        key = missing_question(state, config)
        if key:
            if key == "ask_roof_access":
                state["roof_asked"] = True
            result["guard_fallback"] = True
            state["status"] = "qualifying"
            return finish(template(templates, key, script))
    if violations or not reply:
        return hand_over("guard:" + ",".join(violations or ["empty_reply"]))

    if photo_read:
        reply = add_bill_size(reply, state, config, templates, script)
    block = tenant_block(state, config) or shared_roof_block(state, config)
    pending = shared_roof_pending(state)
    if block == "qualifying":  # tenant, landlord's agreement not known yet
        reply = ask_owner_agreement(reply, templates, script)
    elif pending and not block:
        reply = ask_shared_roof(reply, pending, templates, script, housing_kind(state))
    elif not block and roof_access_pending(state):
        reply = ask_roof_access(reply, templates, script)
        state["roof_asked"] = True
    if block:
        state["status"] = block
    elif chosen:
        state["status"] = setting(config, "booking_status")
    elif can_offer and not state.get("offered_slots") and not any(s in reply for s in allowed):
        # Everything required is known but the model didn't offer slots (small models write
        # "the team will call you" instead): the slot message is added by code, with its
        # "next step: a technician comes" lead-in, and the model's own questions are dropped
        # so the times are the only question (founder 2026-11-16)
        full = template(templates, "propose_slots", script,
                        slot_a=allowed[0], slot_b=allowed[1]).splitlines()
        rest = drop_questions(reply)
        reply = "\n".join([rest] + full[1:]) if rest else "\n".join(full)
        state["slot_rounds"] += 1
        state["status"] = "slots_proposed"
        state["offered_slots"] = allowed[:2]
    elif any(s in reply for s in allowed):
        offered = [s for s in allowed if s in reply]
        if offered != state.get("offered_slots"):
            state["slot_rounds"] += 1  # each new set of slots is one more round
        state["status"] = "slots_proposed"
        state["offered_slots"] = offered
    return finish(reply)


def log_turn(state, result):
    """Conversation logs stay local in .tmp/ (personal data never goes to git)."""
    TMP.mkdir(parents=True, exist_ok=True)
    with open(TMP / "turns.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"customer": state["customer"], "installer": state["installer_id"],
                            "in": state["messages"][-2 if result.get("reply") else -1]["text"],
                            **{k: result.get(k) for k in ("reply", "status", "handoff_reason",
                                                          "violations", "error")},
                            "model": result.get("usage", {}).get("model"),
                            "bill": (result.get("bill") or {}).get("outcome")},
                           ensure_ascii=False) + "\n")


# ---------- CLI ----------

def parse_now(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=TUNIS) if s else None


def chat(args):
    config, templates = load_installer(args.installer), load_templates()
    state = new_state(args.installer)
    now = parse_now(args.now)
    load_env()
    model = args.model or os.environ.get("ASSISTANT_MODEL", DEFAULT_MODEL)
    print(f"Chatting as a customer of {config['installer_name']} (model: {model}). "
          "/voice /photo <caption> /state /quit")
    while True:
        try:
            text = input("\nVous> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text == "/quit":
            break
        if text == "/state":
            print(json.dumps({k: state.get(k) for k in ("fields", "status", "handoff_reason", "bill",
                                                    "offered_slots")}, ensure_ascii=False, indent=1))
            continue
        kind = "audio" if text == "/voice" else "image" if text.startswith("/photo") else "text"
        image = None
        if kind == "image":
            text = text[len("/photo"):].strip()
            first = text.split(" ", 1)[0]
            path = Path(first)
            if path.suffix.lower() in IMAGE_MIME:
                if not path.is_file():
                    print(f"(no such image: {path})")
                    continue
                image = (path.read_bytes(), IMAGE_MIME[path.suffix.lower()])
                text = text[len(first):].strip()
        start = time.time()
        r = handle_message(state, text, config, templates, now=now, kind=kind, model=args.model,
                           image=image)
        if r.get("bill"):
            summary = bill_summary_text(r["bill"]).replace("\n", "\n[installer] ")
            print(f"\n[installer] {summary}")
        silence = "(silence: handed over to the team)" if r["handoff"] \
            else "(silence: technical error again, team alerted)"
        print(f"\nAssistant> {r['reply'] or silence}")
        meta = f"[{time.time() - start:.1f}s status={r['status']}"
        meta += f" handoff={r['handoff_reason']}" if r["handoff"] else ""
        meta += f" guard={r['violations']}" if r["violations"] else ""
        meta += f" error={r['error']}" if r["error"] else ""
        print(meta + "]")
    TMP.mkdir(parents=True, exist_ok=True)
    out = TMP / f"chat_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nSaved {out}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chat")
    c.add_argument("--installer", default="demo")
    c.add_argument("--now", help='fixed "YYYY-MM-DD HH:MM" (Tunis time) for repeatable slots')
    c.add_argument("--model")
    args = p.parse_args()
    if args.cmd == "chat":
        chat(args)


if __name__ == "__main__":
    main()
