"""
sheets.py — Read-only Google Sheets integration for smuHBLogs.
Reads the team attendance spreadsheet and parses each cell's status.

Sheet layout assumed:
  One tab per year, e.g. "Jan - Dec 2026", "Jan-Dec 2027" (see YEAR TABS).
  Row 1 (idx 0): header / instruction text
  Row 2 (idx 1): venue names per session
  Row 3 (idx 2): dates  e.g. "17 Mar, Tues"
  Row 4 (idx 3): warmup / report times
  Row 5+ (idx 4+): player name in col A, attendance values in date columns
"""

import re
import json
import logging
from datetime import date, datetime
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)

_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

# Row indices (0-based)
_VENUE_ROW      = 1
_DATE_ROW       = 2
_TIME_ROW       = 3
_DATA_ROW_START = 4
_NAME_COL       = 0

# Name-column values that aren't players (summary rows etc.)
_NON_PLAYER_ROWS = {"total"}

# How far down to scan for the positions-roster group header row
# (title/note rows may sit above it).
_MAX_HEADER_SCAN_ROWS = 10


# ──────────────────────────────────────────────────────────────
# CLIENT
# ──────────────────────────────────────────────────────────────

def _get_client(creds_path: str) -> gspread.Client:
    """
    Load credentials from either:
    - a file path (local dev): SHEET_CREDS=service_account.json
    - raw JSON string (deployment): SHEET_CREDS={"type":"service_account",...}
    """
    try:
        info = json.loads(creds_path)
        creds = Credentials.from_service_account_info(info, scopes=_SCOPES)
    except (json.JSONDecodeError, ValueError):
        creds = Credentials.from_service_account_file(creds_path, scopes=_SCOPES)
    return gspread.authorize(creds)


# ──────────────────────────────────────────────────────────────
# CELL PARSING
# ──────────────────────────────────────────────────────────────

def parse_cell(value: str) -> dict:
    """
    Parse a sheet cell into a structured dict.

    Examples:
      "1"                       → {status: "present"}
      "0"                       → {status: "absent"}
      "0(class)"                → {status: "absent",  reason: "class"}
      "1 (late, work, 7:45)"    → {status: "late",    reason: "work",  eta: "7:45"}
      "1 (late, class eta 730pm)"→ {status: "late",   reason: "class", eta: "730pm"}
      "tbc (submission)"        → {status: "tbc",     reason: "submission"}
      ""                        → {status: "no response"}
    """
    v = value.strip()
    if not v:
        return {"status": "no response"}

    # Extract bracketed note, if any
    note = ""
    note_m = re.search(r'\(([^)]+)\)', v)
    if note_m:
        note = note_m.group(1).strip()

    base = re.sub(r'\s*\([^)]*\)', '', v).strip().lower()

    if base == "1":
        if "late" in note.lower():
            # Extract ETA: "eta 730pm", "eta 8", "7:45", "8.20pm"
            eta_m = re.search(r'eta\s*([\d.:]+(?:pm|am)?)', note, re.IGNORECASE)
            if eta_m:
                eta = eta_m.group(1)
            else:
                bare_m = re.search(
                    r'\b(\d{1,2}[:.]\d{2}(?:pm|am)?|\d{1,2}(?:pm|am))\b',
                    note, re.IGNORECASE,
                )
                eta = bare_m.group(1) if bare_m else None

            # Reason = note parts that aren't "late" and aren't the eta
            parts = [p.strip() for p in note.split(',')]
            reason_parts = []
            for p in parts:
                pl = p.lower()
                if pl == 'late':
                    continue
                if re.match(r'^eta\s*[\d]', pl, re.IGNORECASE):
                    continue
                if eta and re.fullmatch(
                    r'\d{1,2}[:.]\d{2}(?:pm|am)?|\d{1,2}(?:pm|am)',
                    pl, re.IGNORECASE,
                ):
                    continue
                reason_parts.append(p)
            reason = ", ".join(reason_parts) if reason_parts else None
            return {"status": "late", "reason": reason, "eta": eta}

        return {"status": "present", "note": note if note else None}

    elif base == "0":
        return {"status": "absent", "reason": note if note else None}

    elif base == "tbc":
        return {"status": "tbc", "reason": note if note else None}

    else:
        return {"status": "unknown", "raw": v}


def format_cell_status(parsed: dict) -> str:
    """Human-readable one-liner for a parsed cell dict."""
    s = parsed.get("status", "?")
    if s == "present":
        note = parsed.get("note")
        return f"✅ Coming{f' ({note})' if note else ''}"
    if s == "absent":
        reason = parsed.get("reason")
        return f"❌ Absent{f' — {reason}' if reason else ''}"
    if s == "late":
        parts = []
        if parsed.get("reason"):
            parts.append(parsed["reason"])
        if parsed.get("eta"):
            parts.append(f"ETA {parsed['eta']}")
        detail = ", ".join(parts)
        return f"⏰ Late{f' ({detail})' if detail else ''}"
    if s == "tbc":
        reason = parsed.get("reason")
        return f"❓ TBC{f' ({reason})' if reason else ''}"
    if s == "no response":
        return "— No response"
    return f"? {parsed.get('raw', '')}"


# ──────────────────────────────────────────────────────────────
# YEAR TABS
# ──────────────────────────────────────────────────────────────
# Attendance lives in one tab per year, named like "Jan - Dec 2026" or
# "Jan-Dec 2027" (spacing varies). Each date is read from the tab for ITS
# year, and a header like "2 Jan, Fri" takes its year from the tab title —
# so the Jan 2026 columns in the 2026 tab are never mistaken for Jan 2027.
# The `sheet_name` argument (SHEET_NAME) is only a fallback, used when no tab
# title has a year in it (then the year is inferred as before).

_YEAR_TAB_RE   = re.compile(r'\bjan\s*-?\s*dec\s*(20\d{2})\b', re.IGNORECASE)
_DATE_HDR_RE   = re.compile(r'^\s*(\d{1,2})\s+([A-Za-z]{3})')
# One metadata call gives every tab's title AND its hidden columns.
_TABS_FIELDS   = "sheets(properties(sheetId,title),data(startColumn,columnMetadata(hiddenByUser)))"


def _open_spreadsheet(spreadsheet_id: str, creds_path: str) -> gspread.Spreadsheet:
    return _get_client(creds_path).open_by_key(spreadsheet_id)


def _tab_year(title: str) -> Optional[int]:
    m = _YEAR_TAB_RE.search(title or "")
    return int(m.group(1)) if m else None


def _attendance_tabs(spreadsheet: gspread.Spreadsheet, fallback_name: str) -> list[dict]:
    """
    Every year tab as {"title", "year", "hidden"} (hidden = 0-based hidden
    column indices). The fallback tab is included with year None only if
    its title has no year.
    """
    meta = spreadsheet.fetch_sheet_metadata(params={"fields": _TABS_FIELDS})
    tabs = []
    for sheet in meta.get("sheets", []):
        title = sheet.get("properties", {}).get("title", "")
        year  = _tab_year(title)
        if year is None and title != fallback_name:
            continue
        hidden = frozenset(
            grid.get("startColumn", 0) + offset
            for grid in sheet.get("data", [])
            for offset, col in enumerate(grid.get("columnMetadata", []))
            if col.get("hiddenByUser")
        )
        tabs.append({"title": title, "year": year, "hidden": hidden})
    return tabs


def _tabs_for_years(tabs: list[dict], years: set[int]) -> list[dict]:
    """The tab for each wanted year (first one wins); legacy fallback if none have a year."""
    chosen, seen = [], set()
    for t in tabs:
        if t["year"] in years and t["year"] not in seen:
            chosen.append(t)
            seen.add(t["year"])
    if not chosen and not any(t["year"] for t in tabs):
        chosen = [t for t in tabs if t["year"] is None][:1]
    return chosen


def _tab_rows(spreadsheet: gspread.Spreadsheet, title: str) -> list[list[str]]:
    """All cell values of a tab (rows may be ragged — callers bounds-check)."""
    quoted = "'" + title.replace("'", "''") + "'"
    return spreadsheet.values_get(quoted).get("values", [])


def _infer_date(cell: str, ref: date) -> Optional[date]:
    """Legacy (no year in tab title): first matching date on/after ref."""
    m = _DATE_HDR_RE.match(cell or "")
    if not m:
        return None
    for year in (ref.year, ref.year + 1):
        try:
            d = datetime.strptime(f"{int(m.group(1))} {m.group(2)} {year}", "%d %b %Y").date()
        except ValueError:
            continue
        if d >= ref:
            return d
    return None


def _header_date(cell: str, year: Optional[int], ref: date) -> Optional[date]:
    """Date of a "2 Jan, Fri"-style header in a tab for `year`."""
    if year is None:
        return _infer_date(cell, ref)
    m = _DATE_HDR_RE.match(cell or "")
    if not m:
        return None
    try:
        return datetime.strptime(f"{int(m.group(1))} {m.group(2)} {year}", "%d %b %Y").date()
    except ValueError:
        return None


def _visible_columns(spreadsheet_id: str, sheet_name: str, creds_path: str,
                     years: set[int], ref: date):
    """Yield (rows, col_idx, date) for every visible date column in the tabs for `years`."""
    spreadsheet = _open_spreadsheet(spreadsheet_id, creds_path)
    for tab in _tabs_for_years(_attendance_tabs(spreadsheet, sheet_name), years):
        rows = _tab_rows(spreadsheet, tab["title"])
        if len(rows) <= _DATE_ROW:
            continue
        for i, cell in enumerate(rows[_DATE_ROW]):
            if i in tab["hidden"]:
                continue  # hidden column = no training that day
            d = _header_date(cell, tab["year"], ref)
            if d:
                yield rows, i, d


def list_attendance_tabs(spreadsheet_id: str, sheet_name: str, creds_path: str) -> list[str]:
    """Titles of the tabs the bot reads attendance from (for the /admin sheet check)."""
    spreadsheet = _open_spreadsheet(spreadsheet_id, creds_path)
    return [t["title"] for t in _attendance_tabs(spreadsheet, sheet_name)]


def _session_from_column(rows: list[list[str]], col_idx: int, target_date: date) -> dict:
    """Build the get_attendance()-shaped dict for one date column."""
    def _col(row):
        return row[col_idx].strip() if len(row) > col_idx else ""

    attendance = {}
    for row in rows[_DATA_ROW_START:]:
        name = row[_NAME_COL].strip() if len(row) > _NAME_COL else ""
        if not name or name.lower() in _NON_PLAYER_ROWS:
            continue
        attendance[name] = parse_cell(_col(row))

    return {
        "date":       target_date,
        "venue":      _col(rows[_VENUE_ROW]) if len(rows) > _VENUE_ROW else "",
        "time":       _col(rows[_TIME_ROW])  if len(rows) > _TIME_ROW  else "",
        "attendance": attendance,
    }


# ──────────────────────────────────────────────────────────────
# READ FUNCTIONS
# ──────────────────────────────────────────────────────────────

def get_sessions_in_range(
    spreadsheet_id: str,
    sheet_name: str,
    creds_path: str,
    start: date,
    end: date,
) -> list[dict]:
    """
    Every visible training dated start..end (inclusive), each shaped like
    get_attendance()'s result, sorted by date. A range crossing New Year
    reads both year tabs. Hidden columns are skipped (= no training).
    """
    found: dict[date, dict] = {}
    for rows, i, d in _visible_columns(spreadsheet_id, sheet_name, creds_path,
                                       {start.year, end.year}, start):
        if start <= d <= end and d not in found:
            found[d] = _session_from_column(rows, i, d)
    return [found[d] for d in sorted(found)]


def get_upcoming_sessions(
    spreadsheet_id: str,
    sheet_name: str,
    creds_path: str,
    limit: int = 3,
    today: Optional[date] = None,
) -> list[dict]:
    """
    Return the next `limit` visible training sessions from today onwards
    (this year's tab, then next year's). Each entry: {"date", "venue", "time"}.
    """
    today = today or date.today()
    found: dict[date, dict] = {}
    for rows, i, d in _visible_columns(spreadsheet_id, sheet_name, creds_path,
                                       {today.year, today.year + 1}, today):
        if d >= today and d not in found:
            venue_row = rows[_VENUE_ROW] if len(rows) > _VENUE_ROW else []
            time_row  = rows[_TIME_ROW]  if len(rows) > _TIME_ROW  else []
            found[d] = {
                "date":  d,
                "venue": venue_row[i].strip() if i < len(venue_row) else "",
                "time":  time_row[i].strip()  if i < len(time_row)  else "",
            }
    return [found[d] for d in sorted(found)][:limit]


def get_attendance(
    spreadsheet_id: str,
    sheet_name: str,
    creds_path: str,
    target_date: Optional[date] = None,
) -> Optional[dict]:
    """
    Read attendance for target_date (defaults to today) from that year's tab.

    Returns {"date", "venue", "time", "attendance": {name: parsed_cell}}, or
    None if the date has no column there or its column is hidden.
    Raises on connection/auth errors.
    """
    if target_date is None:
        target_date = date.today()
    for rows, i, d in _visible_columns(spreadsheet_id, sheet_name, creds_path,
                                       {target_date.year}, target_date):
        if d == target_date:
            return _session_from_column(rows, i, d)
    return None


# ──────────────────────────────────────────────────────────────
# POSITIONS
# ──────────────────────────────────────────────────────────────

def _find_group_header_cols(row: list[str]) -> list[tuple[int, str]]:
    """Columns in a row that look like position group headers (skips blanks,
    jersey-number cells, and "No." columns)."""
    return [
        (i, cell.strip().title())
        for i, cell in enumerate(row)
        if cell.strip()
        and not cell.strip().isdigit()
        and cell.strip().lower().rstrip(".") != "no"
    ]


def _parse_columnar_positions(rows: list[list[str]]) -> dict[str, str]:
    """
    Parse the columnar roster layout (the "Positions" tab):

      header row : position group headers, e.g.  LEFT-BACK | No. | CENTERS | ...
                   (found by scanning past any title/note rows above it — a
                   row needs >=2 header-like cells to qualify; merged title
                   and note rows only yield one)
      below      : player names under each group header ("No." columns hold
                   jersey numbers and are skipped, as are numeric cells)

    Returns {name: Group} with group labels title-cased from the headers,
    inserted in column order (so dict.values() preserves group order).
    Returns {} if no row looks like group headers.
    """
    header_idx = None
    group_cols: list[tuple[int, str]] = []
    for idx, row in enumerate(rows[:_MAX_HEADER_SCAN_ROWS]):
        candidates = _find_group_header_cols(row)
        if len(candidates) >= 2:
            header_idx, group_cols = idx, candidates
            break
    if header_idx is None:
        return {}

    positions: dict[str, str] = {}
    for col, label in group_cols:
        for row in rows[header_idx + 1:]:
            cell = row[col].strip() if len(row) > col else ""
            if not cell or cell.isdigit() or cell.lower() in _NON_PLAYER_ROWS:
                continue
            # A name listed under two groups keeps the first (leftmost) one.
            positions.setdefault(cell, label)
    return positions


def _parse_legacy_positions(rows: list[list[str]]) -> dict[str, str]:
    """
    Parse the legacy roster layout (attendance-style tab, e.g. "Sheet 71"):
      rows 1-4 : header/instructions (skipped)
      row  5+  : col A = player name, col B = position
    """
    positions: dict[str, str] = {}
    for row in rows[_DATA_ROW_START:]:
        name = row[0].strip() if len(row) > 0 else ""
        pos  = row[1].strip() if len(row) > 1 else ""
        if name and pos and name.lower() not in _NON_PLAYER_ROWS:
            positions[name] = pos
    return positions


def get_positions(
    spreadsheet_id: str,
    sheet_name: str,
    creds_path: str,
) -> dict[str, str]:
    """
    Read the positions roster from the tab named by SHEET_POSNAME.

    Tries the columnar layout first (one column of names per position group);
    falls back to the legacy name/position row layout. Returns
    {player name: position group label}.
    """
    client = _get_client(creds_path)
    sheet  = client.open_by_key(spreadsheet_id).worksheet(sheet_name)
    rows   = sheet.get_all_values()
    if not rows:
        return {}

    return _parse_columnar_positions(rows) or _parse_legacy_positions(rows)
