"""
Browser adapter for the zoom-attendance-template pipeline.

Runs inside Pyodide, or in plain Python for tests. Conversion, matching,
QC, stats and page rendering are done by the pipeline's own code in tools/,
called as-is. This module only keeps the history workbook in memory, hands
the pipeline the files it expects, and turns its sys.exit() errors into
readable messages.

Adding sessions takes two calls, so a person can match attendees in between:
    prepare_batch  convert one or more Zoom files, match everyone it can, list the rest
    commit_batch   apply the person's choices, compile, add them all to the history

History workbook sheets (one file holds every meeting type):
    settings        key, value (dept_name, title, ...)
    meeting_types   name, topics, presenters, length, hidden, notes
    people_db       the pipeline's people registry columns
    dept_to_parent  department, parent_unit
    name_aliases    zoom_display_name, person_id, notes
    sessions        program, session_date, topic, presenter, length_minutes
    attendance_log  program + the pipeline's attendance_log columns
A history file from the earlier experiment (no settings sheet, no meeting
type options) still loads; the missing values get defaults.
"""

import contextlib
import csv
import difflib
import io
import json
import os
import re
import tempfile
from datetime import date as _date, datetime as _datetime

import pandas as pd

import init_workbook as iw
import normalize_to_participants_report as nz
import recompile_workbook as rw
import refresh_master as rm
from generate_aggregate_dashboard import compute_program, compute_aggregate, render_aggregate
from render_internal_page import build_roster, render_internal_page
from render_session_page import render_session_page
from session_stats import load_program_data, compute_session_stats

FORMAT_VERSION = "2"
DEFAULT_TITLE = "Program Attendance Overview"
DEFAULT_LENGTH = 60
STATUSES = ["staff", "student", "faculty", "postdoc", "external"]
SEED_DEPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "master_dept_to_parent.csv")

TYPE_COLS = ["name", "topics", "presenters", "length", "hidden", "notes"]
TOPIC_COLS = ["program", "session_date", "topic", "presenter", "length_minutes"]
LOG_COLS = ["program", "session_month", "session_date", "person_id", "name", "email", "total_minutes"]
SHEETS = {
    "meeting_types": TYPE_COLS,
    "people_db": iw.PEOPLE_COLS,
    "dept_to_parent": iw.DEPT_COLS,
    "name_aliases": iw.ALIAS_COLS,
    "sessions": TOPIC_COLS,
    "attendance_log": LOG_COLS,
}
# QC sections that are information only; anything else stops the save.
NOTE_ONLY = ("no parent_unit", "aliases learned")


class PipelineError(Exception):
    pass


@contextlib.contextmanager
def _pipeline_call():
    """The pipeline stops with sys.exit("ERROR: ...") and prints progress. Catch both."""
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            yield out
    except SystemExit as e:
        raise PipelineError(str(e.code).replace("ERROR: ", "")) from None


def _columns(df, cols):
    df = df.copy()
    for col in cols:
        if col not in df.columns:
            df[col] = ""
    return df[cols]


def _flag(value, default):
    text = str(value).strip().lower()
    return default if text == "" else text in ("yes", "true", "1", "y")


def _yn(value):
    return "yes" if value else "no"


# ---------------------------------------------------------------- history

def new_history(dept_name="", title=""):
    h = {name: pd.DataFrame(columns=cols) for name, cols in SHEETS.items()}
    if os.path.exists(SEED_DEPT):
        h["dept_to_parent"] = _columns(pd.read_csv(SEED_DEPT, dtype=str).fillna(""), iw.DEPT_COLS)
    h["settings"] = {"dept_name": dept_name.strip(), "title": title.strip() or DEFAULT_TITLE}
    return h


def load_history(path):
    xl = pd.ExcelFile(path)
    missing = [s for s in SHEETS if s not in xl.sheet_names]
    if missing:
        raise PipelineError("This doesn't look like an attendance history file "
                            f"(missing sheets: {', '.join(missing)}).")
    h = {name: _columns(xl.parse(name, dtype=str).fillna(""), cols) for name, cols in SHEETS.items()}
    h["attendance_log"]["total_minutes"] = pd.to_numeric(h["attendance_log"]["total_minutes"],
                                                         errors="coerce").fillna(0)
    types = h["meeting_types"]
    types["topics"] = types["topics"].map(lambda v: _yn(_flag(v, True)))
    types["presenters"] = types["presenters"].map(lambda v: _yn(_flag(v, True)))
    types["hidden"] = types["hidden"].map(lambda v: _yn(_flag(v, False)))
    types["length"] = types["length"].map(lambda v: v if str(v).strip().isdigit() else str(DEFAULT_LENGTH))
    settings = {}
    if "settings" in xl.sheet_names:
        s = xl.parse("settings", dtype=str).fillna("")
        if {"key", "value"} <= set(s.columns):
            settings = dict(zip(s["key"], s["value"]))
    h["settings"] = {"dept_name": settings.get("dept_name", ""), "title": settings.get("title") or DEFAULT_TITLE}
    return h


def save_history(h, path):
    rows = {**h["settings"], "format_version": FORMAT_VERSION, "saved_on": _date.today().isoformat(),
            "made_by": "zoom-attendance-web"}
    settings = pd.DataFrame({"key": list(rows), "value": list(rows.values())})
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        settings.to_excel(writer, sheet_name="settings", index=False)
        for name in SHEETS:
            h[name].to_excel(writer, sheet_name=name, index=False)


def set_settings(h, dept_name, title):
    h["settings"] = {"dept_name": dept_name.strip(), "title": title.strip() or DEFAULT_TITLE}


def _type_index(h, name):
    match = h["meeting_types"].index[h["meeting_types"]["name"] == name]
    if not len(match):
        raise PipelineError(f"Unknown meeting type '{name}'.")
    return match[0]


def _name_taken(h, name, skip=None):
    names = h["meeting_types"]["name"]
    if skip is not None:
        names = names[names != skip]
    return name.strip().lower() in set(names.str.strip().str.lower())


def add_meeting_type(h, name, topics=True, presenters=True):
    name = name.strip()
    if not name:
        raise PipelineError("Type a name for the meeting type.")
    if _name_taken(h, name):
        raise PipelineError(f"There is already a meeting type called '{name}' (it may be hidden).")
    row = {"name": name, "topics": _yn(topics), "presenters": _yn(presenters),
           "length": str(DEFAULT_LENGTH), "hidden": "no", "notes": ""}
    h["meeting_types"] = pd.concat([h["meeting_types"], pd.DataFrame([row])], ignore_index=True)


def update_meeting_type(h, name, new_name, topics, presenters, hidden):
    """Rename and change options. A rename also moves its sessions and topics to the new name."""
    i = _type_index(h, name)
    new_name = new_name.strip()
    if not new_name:
        raise PipelineError("Type a name for the meeting type.")
    if new_name != name and _name_taken(h, new_name, skip=name):
        raise PipelineError(f"There is already a meeting type called '{new_name}'.")
    types = h["meeting_types"]
    types.at[i, "name"] = new_name
    types.at[i, "topics"], types.at[i, "presenters"] = _yn(topics), _yn(presenters)
    types.at[i, "hidden"] = _yn(hidden)
    if new_name != name:
        for sheet in ("attendance_log", "sessions"):
            df = h[sheet]
            df.loc[df["program"] == name, "program"] = new_name


def _type_row(h, name):
    return h["meeting_types"].loc[_type_index(h, name)]


def summary(h):
    log = h["attendance_log"]
    types = []
    for _, t in h["meeting_types"].iterrows():
        rows = log[log["program"] == t["name"]]
        dates = sorted(rows["session_date"].unique())
        types.append({"name": t["name"], "topics": _flag(t["topics"], True),
                      "presenters": _flag(t["presenters"], True), "hidden": _flag(t["hidden"], False),
                      "length": int(t["length"]), "sessions": len(dates),
                      "people": int(rows["person_id"].nunique()),
                      "first": dates[0] if dates else None, "last": dates[-1] if dates else None,
                      "dates": dates})
    return {"types": types, "people": len(h["people_db"]), "aliases": len(h["name_aliases"]),
            "settings": h["settings"]}


# ---------------------------------------------------------------- adding a session

_YMD = re.compile(r"(?<!\d)(\d{4})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)")
_MDY = re.compile(r"(?<!\d)(\d{1,2})[-_.](\d{1,2})[-_.](\d{4}|\d{2})(?!\d)")


def date_from_name(name):
    """A date written in a file name, like 10-01-26, 10_01_2026 or 2026-10-01 (US month-day order).
    Returns YYYY-MM-DD only when the name holds exactly one clear date, otherwise None."""
    found = set()
    for m in _YMD.finditer(name):
        found.add((int(m[1]), int(m[2]), int(m[3])))
    for m in _MDY.finditer(name):
        year = int(m[3])
        found.add((year + 2000 if year < 100 else year, int(m[1]), int(m[2])))
    dates = set()
    for y, mo, d in found:
        try:
            dates.add(_date(y, mo, d).isoformat())
        except ValueError:
            pass
    return dates.pop() if len(dates) == 1 else None


def _attendee_list_only(rows):
    """Zoom's attendee table on its own: names and total minutes, but no join or leave
    times and no meeting-info block, so the file holds no date."""
    header = [c.strip() for c in rows[0]]
    has_blank = any(all(c.strip() == "" for c in row) for row in rows[:10])
    return ("Name (original name)" in header and "Join time" not in header and not has_blank
            and not ("Topic" in header and "Host name" in header)
            and any(c in header for c in ("Total duration (minutes)", "Duration (minutes)")))


def _convert(csv_path, tmp, session_date=""):
    """Any of the Zoom exports the pipeline knows -> Participants-report shape.
    The attendee-list-only layout needs session_date, since the file has none."""
    with _pipeline_call():
        rows = nz.read_raw_rows(csv_path)
        if not rows:
            raise SystemExit("The file is empty.")
        if _attendee_list_only(rows):
            # Put the date in a meeting-info block above the table, so the pipeline's
            # own usage-report converter reads it and estimates join and leave times.
            start = _datetime.strptime(session_date, "%Y-%m-%d").strftime("%m/%d/%Y 12:00:00 AM")
            framed = os.path.join(tmp, "with_date.csv")
            with open(framed, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerows([["Start time"], [start], []] + rows)
            shape, out = "attendee_list", nz.convert_two_section(framed)
        else:
            shape = nz.detect_shape(rows)
            header = [c.strip() for c in rows[0]]
            if shape == "meetinglistdetails" and "Name (original name)" not in header:
                shape = "two_section"  # a meeting-info block above the participant table, not a meeting list
            if shape == "meetinglistdetails":
                out = nz.convert_meetinglistdetails(csv_path)
            elif shape == "flat_participants":
                out = nz.convert_flat_participants(csv_path)
            else:
                out = nz.convert_two_section(csv_path)
    converted = os.path.join(tmp, "converted.csv")
    out[nz.OUT_COLS].to_csv(converted, index=False)
    approx = int((out["Notes"] == "approximated_from_usage_report").sum())
    return converted, shape, approx


def _people_choices(people_df):
    rows = people_df[people_df["person_id"].str.strip() != ""]
    return [{"id": r["person_id"], "name": r["name"], "email": r["email"], "department": r["department"]}
            for _, r in rows.sort_values("name", key=lambda s: s.str.lower()).iterrows()]


def _suggest(name, people_df, limit=3):
    """People whose name looks like this Zoom name, best first. Only a hint; nothing is assigned."""
    target = name.strip().lower()
    if not target:
        return []
    scored = []
    for _, r in people_df.iterrows():
        candidate = r["name"].strip().lower()
        if not candidate or not r["person_id"]:
            continue
        score = difflib.SequenceMatcher(None, target, candidate).ratio()
        if set(target.split()) & set(candidate.split()):
            score += 0.2
        if score >= 0.6:
            scored.append((score, r["person_id"]))
    return [pid for _, pid in sorted(scored, reverse=True)[:limit]]


def _load_file(path, name, session_date, tmp):
    """Read one Zoom file. Returns its rows and date, or None when it has no date
    and its file name has no clear one (the page then asks)."""
    date_source = None
    session_date = (session_date or "").strip()
    if session_date:
        try:
            session_date = _datetime.strptime(session_date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise PipelineError(f"Type the date for {name} as a full date, like 2026-10-01.") from None
        date_source = "typed"
    try:
        with _pipeline_call():
            rows = nz.read_raw_rows(path)
        if rows and _attendee_list_only(rows) and not session_date:
            session_date = date_from_name(name) or ""
            if not session_date:
                return None
            date_source = "file name"
        converted, shape, approx = _convert(path, tempfile.mkdtemp(dir=tmp), session_date)
        with _pipeline_call():
            session_df, file_date = iw.load_raw_session(converted)
    except PipelineError as e:
        text = str(e).replace(path, name)
        raise PipelineError(f"{name} could not be read: {text} "
                            "Check that it is one of the Zoom attendance exports listed above.") from None
    if shape != "attendee_list":
        session_date, date_source = file_date, None
    if session_date is None:
        raise PipelineError(f"Could not find a session date in {name}.")
    return {"file": name, "df": session_df, "date": session_date, "date_source": date_source,
            "shape": shape, "approximated": approx}


def prepare_batch(h, items, program, replace=False):
    """Convert and match one or more Zoom files for the same meeting type.
    items: [{"path", "name", "date"}]; date only for files the page asked about.
    Nothing is added to the history until commit_batch. If some files have no date,
    returns {"needs_dates": [file names]} so the page can ask."""
    t = _type_row(h, program)
    if not items:
        raise PipelineError("Choose at least one Zoom file.")
    loaded, missing = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for it in items:
            r = _load_file(it["path"], it.get("name") or os.path.basename(it["path"]), it.get("date", ""), tmp)
            if r is None:
                missing.append(it.get("name") or os.path.basename(it["path"]))
            else:
                loaded.append(r)
    if missing:
        return {"needs_dates": missing}
    loaded.sort(key=lambda r: r["date"])

    dates = [r["date"] for r in loaded]
    twice = sorted({d for d in dates if dates.count(d) > 1})
    if twice:
        names = [r["file"] for r in loaded if r["date"] in twice]
        raise PipelineError(f"These files are for the same date ({', '.join(twice)}): {', '.join(names)}. "
                            "Leave one of them out and read the files again.")
    log = h["attendance_log"]
    existing = set(log.loc[log["program"] == program, "session_date"])
    already = [d for d in dates if d in existing]
    if already and not replace:
        raise PipelineError(f"{program} already has a session on {', '.join(already)}. "
                            "Tick 'Replace' to load these files over them.")

    # Match file by file, carrying new people forward, so someone in several files
    # gets one ID and is asked about once.
    people_df = iw.assign_ids_to_people_db(h["people_db"])
    new_people_all, groups = [], {}
    for fi, r in enumerate(loaded):
        with _pipeline_call():
            resolved, new_people = iw.resolve_session(r["df"], people_df, h["name_aliases"], [])
        if new_people:
            people_df = pd.concat([people_df, pd.DataFrame(new_people)], ignore_index=True)
            new_people_all += new_people
        r["resolved"] = resolved.reset_index(drop=True)
        for idx, row in r["resolved"][r["resolved"]["person_id"].str.strip() == ""].iterrows():
            name = row["Name (original name)"].strip()
            key = name if name else f"(blank name, {r['file']} row {idx + 1})"
            g = groups.setdefault(key, {"key": key, "zoom_name": name, "rows": [], "minutes": 0.0, "dates": []})
            g["rows"].append([fi, int(idx)])
            g["minutes"] += float(row["Total duration (minutes)"])
            if r["date"] not in g["dates"]:
                g["dates"].append(r["date"])
    unmatched = [{**g, "minutes": round(g["minutes"], 1), "suggestions": _suggest(g["zoom_name"], people_df)}
                 for g in groups.values()]

    topics = h["sessions"]
    sessions = []
    for r in loaded:
        prior = topics[(topics["program"] == program) & (topics["session_date"] == r["date"])]
        prior = prior.iloc[0] if not prior.empty else None
        sessions.append({
            "file": r["file"], "date": r["date"], "date_source": r["date_source"], "shape": r["shape"],
            "approximated": r["approximated"], "rows": len(r["resolved"]), "replaced": r["date"] in existing,
            "defaults": {"topic": prior["topic"] if prior is not None else "",
                         "presenter": prior["presenter"] if prior is not None else "",
                         "length": (prior["length_minutes"] if prior is not None and prior["length_minutes"]
                                    else str(t["length"]))}})

    h["_pending"] = {"program": program, "people": people_df, "groups": groups,
                     "sessions": [{"date": r["date"], "resolved": r["resolved"], "replaced": r["date"] in existing}
                                  for r in loaded]}
    return {
        "program": program, "sessions": sessions,
        "new_people": [{"id": p["person_id"], "name": p["name"], "email": p["email"]} for p in new_people_all],
        "unmatched": unmatched,
        "people": _people_choices(people_df),
        "departments": sorted((set(h["dept_to_parent"]["department"]) | set(people_df["department"])) - {""},
                              key=str.lower),
        "statuses": sorted((set(STATUSES) | set(people_df["status"])) - {""}),
        "asks": {"topic": _flag(t["topics"], True), "presenter": _flag(t["presenters"], True)},
    }


def cancel_session(h):
    h.pop("_pending", None)


def commit_batch(h, choices):
    """choices: {"match": {group key: person_id or {"new": {name, department, status}}},
                 "details": {person_id: {department, status}}  (optional, for new people),
                 "sessions": [{"topic", "presenter", "length"}, ...] in the order prepare_batch gave}
    All the files are saved together, or none of them."""
    p = h.get("_pending")
    if not p:
        raise PipelineError("Read the Zoom files first.")
    program = p["program"]
    batch = [{**s, "resolved": s["resolved"].copy()} for s in p["sessions"]]
    people_df = p["people"].copy()
    match = choices.get("match", {})

    missing = [k for k in p["groups"] if not match.get(k)]
    if missing:
        raise PipelineError(f"Match or add every attendee first. Still open: {', '.join(missing)}.")

    known_ids = set(people_df["person_id"]) - {""}
    for key, choice in match.items():
        if key not in p["groups"]:
            continue
        if isinstance(choice, dict):
            info = choice.get("new", {})
            name = str(info.get("name", "")).strip()
            if not name:
                raise PipelineError(f"Type a name for the new person added for '{key}'.")
            pid = iw.next_person_id(known_ids)
            known_ids.add(pid)
            people_df = pd.concat([people_df, pd.DataFrame([{
                "person_id": pid, "email": "", "name": name,
                "department": str(info.get("department", "")).strip(),
                "status": str(info.get("status", "")).strip(), "title": "",
                "lookup_source": "added_in_web_page", "notes": ""}])], ignore_index=True)
        else:
            pid = str(choice).strip()
            if pid not in known_ids:
                raise PipelineError(f"'{key}' was matched to {pid}, who is not in the people list.")
        for fi, idx in p["groups"][key]["rows"]:
            batch[fi]["resolved"].at[idx, "person_id"] = pid

    for pid, info in (choices.get("details") or {}).items():
        rows = people_df.index[people_df["person_id"] == pid]
        for col in ("department", "status"):
            value = str(info.get(col, "")).strip()
            if value and len(rows):
                people_df.loc[rows, col] = value

    details = choices.get("sessions") or []
    if len(details) != len(batch):
        raise PipelineError("Fill in the details for every session.")
    for s, d in zip(batch, details):
        length = str(d.get("length", "")).strip()
        if not length.isdigit() or int(length) <= 0:
            raise PipelineError(f"Type the meeting length for {s['date']} as a whole number of minutes, like 60.")
        s["length"] = length

    qc = rw.QCReport()
    alias_df = h["name_aliases"]
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        cleanup = os.path.join(tmp, "cleanup.xlsx")
        with pd.ExcelWriter(cleanup, engine="openpyxl") as writer:
            people_df.to_excel(writer, sheet_name="people_db", index=False)
            h["dept_to_parent"].to_excel(writer, sheet_name="dept_to_parent", index=False)
            alias_df.to_excel(writer, sheet_name="name_aliases", index=False)
            for s in batch:
                s["resolved"].to_excel(writer, sheet_name=s["date"], index=False)
        xl = pd.ExcelFile(cleanup)
        with _pipeline_call():
            people_df = rw.load_people_db(xl, qc)
            rw.load_dept_to_parent(xl, qc)
            raws = {}
            for s in batch:
                attendance, metrics = rw.process_session(xl, s["date"], set(people_df["person_id"]), qc)
                results.append((s, attendance, metrics))
                raws[s["date"]] = xl.parse(s["date"], dtype=str).fillna("")
            alias_df = rw.harvest_new_aliases(raws, people_df, alias_df, qc)

    blocking = [title for title, _ in qc.sections if not any(k in title.lower() for k in NOTE_ONLY)]
    if blocking or any(a is None for _, a, _ in results):
        raise PipelineError("Nothing was saved because of these problems:\n" + qc.render())

    dates = [s["date"] for s in batch]
    log = h["attendance_log"]
    keep = ~((log["program"] == program) & log["session_date"].isin(dates))
    new_rows = []
    for _, attendance, _ in results:
        attendance = attendance.rename(columns={"Name (original name)": "name", "Email": "email"})
        attendance["program"] = program
        new_rows.append(attendance[LOG_COLS])
    log = pd.concat([log[keep]] + new_rows, ignore_index=True)
    # concat onto an empty frame leaves an object column in older pandas (Pyodide)
    log["total_minutes"] = pd.to_numeric(log["total_minutes"], errors="coerce").fillna(0)
    h["attendance_log"], h["people_db"], h["name_aliases"] = log, people_df, alias_df

    t = _type_row(h, program)
    topics = h["sessions"]
    keep = ~((topics["program"] == program) & topics["session_date"].isin(dates))
    rows = [{"program": program, "session_date": s["date"],
             "topic": str(d.get("topic", "")).strip() if _flag(t["topics"], True) else "",
             "presenter": str(d.get("presenter", "")).strip() if _flag(t["presenters"], True) else "",
             "length_minutes": s["length"]} for s, d in zip(batch, details)]
    h["sessions"] = pd.concat([topics[keep], pd.DataFrame(rows)], ignore_index=True)
    h["meeting_types"].at[_type_index(h, program), "length"] = batch[-1]["length"]  # the latest session's
    h.pop("_pending", None)

    notes = [f"{title} ({len(items)}): {', '.join(items)}" for title, items in qc.sections]
    return {"program": program, "notes": notes,
            "sessions": [{"date": s["date"], "replaced": s["replaced"], "attendees": m["total_attendees"],
                          "avg_minutes": m["avg_duration_minutes"]} for s, _, m in results]}


# ---------------------------------------------------------------- pages

def _sessions_summary(program_log):
    minutes = pd.to_numeric(program_log["total_minutes"], errors="coerce").fillna(0)
    g = minutes.groupby(program_log["session_date"])
    out = pd.DataFrame({"total_attendees": g.size(), "avg_duration_minutes": g.mean().round(1)}).reset_index()
    out["session_month"] = out["session_date"].str[:7].str.replace("-", "_")
    return out[["session_month", "session_date", "total_attendees", "avg_duration_minutes"]]


def _write_program_inputs(h, program, tmp):
    """Write the files the page code reads: a final workbook for this program,
    the people and department lists, and sessions.csv."""
    log = h["attendance_log"]
    program_log = log[log["program"] == program].drop(columns=["program"])
    if program_log.empty:
        raise PipelineError(f"{program} has no sessions in this history file yet.")
    workbook = os.path.join(tmp, f"{_type_index(h, program)}_final.xlsx")
    with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
        program_log.to_excel(writer, sheet_name="attendance_log", index=False)
        _sessions_summary(program_log).to_excel(writer, sheet_name="sessions_summary", index=False)
    paths = {"workbook": workbook,
             "people": os.path.join(tmp, "master_people_db.csv"),
             "dept": os.path.join(tmp, "master_dept_to_parent.csv"),
             "topics": os.path.join(tmp, "sessions.csv")}
    h["people_db"].to_csv(paths["people"], index=False)
    h["dept_to_parent"].to_csv(paths["dept"], index=False)
    h["sessions"].to_csv(paths["topics"], index=False)
    return paths


def session_page(h, program, session_date, internal=False):
    """internal=True adds the named roster (never publish that page)."""
    t = _type_row(h, program)
    with tempfile.TemporaryDirectory() as tmp, _pipeline_call():
        p = _write_program_inputs(h, program, tmp)
        log, summ, people, dept, topics = load_program_data(p["workbook"], p["people"], p["dept"],
                                                            p["topics"], program=program)
        all_dates = sorted(summ["session_date"].tolist())
        stats = compute_session_stats(session_date, log, summ, people, dept, topics)
        if not _flag(t["topics"], True):
            stats["topic"] = ""
        if not _flag(t["presenters"], True):
            stats["presenter"] = ""
        number, dept_name = all_dates.index(session_date) + 1, h["settings"]["dept_name"]
        if internal:
            roster = build_roster(session_date, log, people, dept)
            return render_internal_page(stats, roster, program, session_number=number,
                                        total_in_series=len(all_dates), dept_name=dept_name)
        return render_session_page(stats, program, session_number=number,
                                   total_in_series=len(all_dates), dept_name=dept_name)


def combined_dashboard(h, programs):
    if not programs:
        raise PipelineError("Pick at least one meeting type.")
    with tempfile.TemporaryDirectory() as tmp, _pipeline_call():
        computed, people, dept = [], None, None
        for name in programs:
            p = _write_program_inputs(h, name, tmp)
            loaded = load_program_data(p["workbook"], p["people"], p["dept"], p["topics"], program=name)
            people, dept = loaded[2], loaded[3]
            computed.append(compute_program(name, None, loaded, tmp))
        agg = compute_aggregate(computed, people, dept)
        return render_aggregate(agg, _date.today().strftime("%b %d, %Y").replace(" 0", " "),
                                dept_name=h["settings"]["dept_name"], title=h["settings"]["title"])


# ---------------------------------------------------------------- page API
# Thin JSON wrappers the web page calls; the history lives in this module.

_STATE = {"h": None}


def _ok(**data):
    return json.dumps({"ok": True, **data})


def _guard(fn):
    def wrapped(*args):
        try:
            return fn(*args)
        except PipelineError as e:
            return json.dumps({"ok": False, "error": str(e)})
        except Exception as e:  # unexpected: show it rather than fail silently
            return json.dumps({"ok": False, "error": f"Unexpected error: {type(e).__name__}: {e}"})
    return wrapped


def _h():
    if _STATE["h"] is None:
        raise PipelineError("Load a history file or start a new one first.")
    return _STATE["h"]


@_guard
def api_new(dept_name, title):
    _STATE["h"] = new_history(dept_name, title)
    return _ok(summary=summary(_STATE["h"]))


@_guard
def api_load(path):
    _STATE["h"] = load_history(path)
    return _ok(summary=summary(_STATE["h"]))


@_guard
def api_settings(dept_name, title):
    set_settings(_h(), dept_name, title)
    return _ok(summary=summary(_h()))


@_guard
def api_add_type(name, topics, presenters):
    add_meeting_type(_h(), name, bool(topics), bool(presenters))
    return _ok(summary=summary(_h()))


@_guard
def api_update_type(name, new_name, topics, presenters, hidden):
    update_meeting_type(_h(), name, new_name, bool(topics), bool(presenters), bool(hidden))
    return _ok(summary=summary(_h()))


@_guard
def api_prepare(items_json, program, replace):
    return _ok(review=prepare_batch(_h(), json.loads(items_json), program, bool(replace)))


@_guard
def api_cancel():
    cancel_session(_h())
    return _ok()


@_guard
def api_commit(choices_json):
    report = commit_batch(_h(), json.loads(choices_json))
    return _ok(report=report, summary=summary(_h()))


def mailing_list(h, path):
    """The pipeline's mailing list: every unique, valid email in the people list."""
    with tempfile.TemporaryDirectory() as tmp, _pipeline_call():
        people = os.path.join(tmp, "people.csv")
        h["people_db"].to_csv(people, index=False)
        return rm.write_mailing_list(people, path)


@_guard
def api_mailing_list(path):
    return _ok(stats=mailing_list(_h(), path))


@_guard
def api_save(path):
    save_history(_h(), path)
    return _ok()


@_guard
def api_session_page(program, session_date):
    return _ok(html=session_page(_h(), program, session_date))


@_guard
def api_internal_page(program, session_date):
    return _ok(html=session_page(_h(), program, session_date, internal=True))


@_guard
def api_dashboard(programs_json):
    return _ok(html=combined_dashboard(_h(), json.loads(programs_json)))