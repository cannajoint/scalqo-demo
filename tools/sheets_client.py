"""Shared Google Sheets helpers: auth, opening the spreadsheet, reading/writing whole tabs.

Imported by the Sheets tools; not run directly. Auth uses credentials.json + token.json in
the project root (see workflows/google_sheets_export.md).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets",
          "https://www.googleapis.com/auth/drive.file"]
CI_AUTH_EXPIRED = ("GOOGLE_AUTH_EXPIRED: run a sheet tool on the PC to sign in again, "
                   "then update the GOOGLE_TOKEN_JSON secret.")


def load_env():
    if not ENV.exists():
        return
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def save_env(key, value):
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    lines = [l for l in lines if not l.startswith(f"{key}=")] + [f"{key}={value}"]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def get_client():
    import gspread
    from google.auth.exceptions import RefreshError

    load_env()
    sa_file = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    if sa_file and Path(sa_file).exists():
        return gspread.service_account(filename=sa_file, scopes=SCOPES)

    in_ci = bool(os.environ.get("CI"))
    creds = ROOT / "credentials.json"
    token = ROOT / "token.json"
    if in_ci:
        # Never open a browser or touch token.json in CI
        if not token.exists():
            sys.exit(CI_AUTH_EXPIRED)
    elif not creds.exists():
        sys.exit("ERROR: credentials.json missing in project root. See workflows/google_sheets_export.md.")
    try:
        return gspread.oauth(scopes=SCOPES, credentials_filename=str(creds),
                             authorized_user_filename=str(token))
    except (RefreshError, ValueError) as e:
        if in_ci:
            sys.exit(CI_AUTH_EXPIRED)
        if not isinstance(e, RefreshError):
            raise  # PC: unchanged, only RefreshError triggers re-sign-in
        # Testing-mode tokens expire after 7 days - drop it and sign in again
        print("Saved sign-in expired, opening browser to sign in again...", flush=True)
        token.unlink(missing_ok=True)
        return gspread.oauth(scopes=SCOPES, credentials_filename=str(creds),
                             authorized_user_filename=str(token))


def open_spreadsheet(env_key, title=None):
    """Open the spreadsheet whose ID is in .env[env_key]; create it if title is given."""
    gc = get_client()
    load_env()
    sheet_id = os.environ.get(env_key, "")
    if sheet_id:
        return gc.open_by_key(sheet_id)
    if not title:
        sys.exit(f"ERROR: {env_key} not set in .env. Run the leads export first.")
    sh = gc.create(title)
    save_env(env_key, sh.id)
    print(f"Created spreadsheet '{title}', ID saved to .env as {env_key}")
    return sh


def get_tab(sh, name, create=True, rows=100):
    import gspread
    try:
        return sh.worksheet(name)
    except gspread.WorksheetNotFound:
        if not create:
            sys.exit(f"ERROR: tab '{name}' not found in spreadsheet.")
        ws = sh.add_worksheet(name, rows=rows, cols=30)
        if sh.sheet1.title == "Sheet1" and not sh.sheet1.get_all_values():
            sh.del_worksheet(sh.sheet1)
        return ws


def read_tab(ws):
    """Return (header, rows as dicts). Short rows are padded with ''."""
    values = ws.get_all_values()
    if not values:
        return [], []
    header = values[0]
    return header, [dict(zip(header, v + [""] * (len(header) - len(v)))) for v in values[1:]]


def write_values(ws, values):
    """Replace the whole tab with values (header first), as RAW text."""
    ws.clear()
    ws.resize(rows=max(len(values), 2), cols=max(len(values[0]), 1))
    ws.update(values=values, range_name="A1", value_input_option="RAW")
    ws.freeze(rows=1)
    ws.format("1:1", {"textFormat": {"bold": True}})
