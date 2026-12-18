"""Engine tests with made-up people only. Run: python3 tests/test_engine.py"""

import csv
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "engine")]

import web_engine as we  # noqa: E402

HEADER = ["Name (original name)", "Email", "Join time", "Leave time", "Duration (minutes)", "Guest"]


def participants(path, date, rows, meeting_block=False):
    """rows: (name, email, minutes). meeting_block: Zoom's 'export with meeting data' layout."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        if meeting_block:
            w.writerow(["Topic", "ID", "Host name", "Start time"])
            w.writerow(["Test meeting", "123", "Host", f"{date} 10:00:00 AM"])
            w.writerow([])
        w.writerow(HEADER)
        for name, email, minutes in rows:
            w.writerow([name, email, f"{date} 10:00:00 AM", f"{date} 11:00:00 AM", minutes, "No"])


def usage_report(path, date, rows):
    """The two-section usage report: no join or leave times."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Topic", "ID", "Start time", "End time"])
        w.writerow(["Test meeting", "123", f"{date} 10:00:00 AM", f"{date} 11:30:00 AM"])
        w.writerow([])
        w.writerow(["Name (original name)", "Email", "Total duration (minutes)", "Guest"])
        for name, email, minutes in rows:
            w.writerow([name, email, minutes, "No"])


def attendee_list(path, rows):
    """The attendee table on its own: no times, no meeting block, so no date in the file."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Name (original name)", "Email", "Total duration (minutes)", "Guest"])
        for name, email, minutes in rows:
            w.writerow([name, email, minutes, "Yes" if not email else "No"])


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


def call(fn, *args):
    res = json.loads(fn(*args))
    if not res["ok"]:
        raise AssertionError(res["error"])
    return res


def items(*paths, dates=None):
    dates = dates or {}
    return json.dumps([{"path": p, "name": os.path.basename(p), "date": dates.get(os.path.basename(p), "")}
                       for p in paths])


def details(n, length="60", topic="", presenter=""):
    return [{"topic": topic, "presenter": presenter, "length": length} for _ in range(n)]


def main():
    tmp = tempfile.mkdtemp()
    p = lambda n: os.path.join(tmp, n)
    participants(p("s1.csv"), "09/10/2026", [
        ("Ada Example", "ada@example.edu", 55), ("Ben Example", "ben@example.edu", 40),
        ("Cy Phone", "", 30), ("Cy Phone", "", 20),          # reconnected, no email
        ("dee's iPad", "", 12)])
    participants(p("s2.csv"), "10/08/2026", [("Ada Example", "ada@example.edu", 60), ("Cy Phone", "", 45),
                                             ("Eve Example", "eve@example.edu", 10)], meeting_block=True)
    usage_report(p("s3.csv"), "10/22/2026", [("Ben Example", "ben@example.edu", 80), ("Ada E.", "", 20)])
    attendee_list(p("10-29-26 drop in.csv"), [("Fay Example", "fay@example.edu", 30), ("Cy Phone", "", 25)])
    attendee_list(p("no date.csv"), [("Gus Example", "gus@example.edu", 15)])
    participants(p("s1 copy.csv"), "09/10/2026", [("Ada Example", "ada@example.edu", 55)])
    with open(p("junk.csv"), "w") as f:
        f.write("Meeting summary\nnothing useful here\n")

    s = call(we.api_new, "Example Unit", "")["summary"]
    check(s["settings"] == {"dept_name": "Example Unit", "title": we.DEFAULT_TITLE}, "new history keeps settings")
    call(we.api_add_type, "Data Workshop", True, True)
    call(we.api_add_type, "Coding Club", False, False)
    check(not json.loads(we.api_add_type("data workshop", True, True))["ok"], "duplicate type name is refused")

    # --- a batch of two files: Cy is in both, so is asked about once
    r = call(we.api_prepare, items(p("s2.csv"), p("s1.csv")), "Data Workshop", False)["review"]
    check([x["date"] for x in r["sessions"]] == ["2026-09-10", "2026-10-08"], "batch sorted by date")
    keys = {u["key"]: u for u in r["unmatched"]}
    check(set(keys) == {"Cy Phone", "dee's iPad"}, "unmatched grouped by Zoom name across files")
    check(keys["Cy Phone"]["minutes"] == 95 and keys["Cy Phone"]["dates"] == ["2026-09-10", "2026-10-08"],
          "Cy's minutes and sessions added up across files")
    check(len(r["new_people"]) == 3, "people with email auto-added once each (Ada, Ben, Eve)")
    check(r["sessions"][0]["defaults"]["length"] == "60", "length defaults to 60")

    missing = json.loads(we.api_commit(json.dumps({"match": {"Cy Phone": {"new": {"name": "Cy Phone"}}},
                                                   "sessions": details(2)})))
    check(not missing["ok"] and "dee's iPad" in missing["error"], "save refused while someone is unmatched")

    ben = next(x["id"] for x in r["people"] if x["name"] == "Ben Example")
    ada = next(x["id"] for x in r["people"] if x["name"] == "Ada Example")
    bad = json.loads(we.api_commit(json.dumps({"match": {"Cy Phone": {"new": {"name": "Cy"}}, "dee's iPad": ben},
                                               "sessions": [{"length": "90"}, {"length": "x"}]})))
    check(not bad["ok"] and "2026-10-08" in bad["error"], "a bad length names its session")
    check(len(we._STATE["h"]["attendance_log"]) == 0, "nothing saved when one session has a problem")

    rep = call(we.api_commit, json.dumps({
        "match": {"Cy Phone": {"new": {"name": "Cy Phone", "department": "Example Dept", "status": "staff"}},
                  "dee's iPad": ben},
        "details": {ada: {"department": "Example Dept", "status": "student"}},
        "sessions": [{"topic": "Intro", "presenter": "Jo Example", "length": "90"},
                     {"topic": "Second", "presenter": "", "length": "45"}]}))
    report, s = rep["report"], rep["summary"]
    check([x["attendees"] for x in report["sessions"]] == [3, 3], "both sessions saved with the right counts")
    h = we._STATE["h"]
    cy = h["people_db"][h["people_db"]["name"] == "Cy Phone"]["person_id"].tolist()
    check(len(cy) == 1 and (h["attendance_log"]["person_id"] == cy[0]).sum() == 2, "Cy is one person in both")
    sep = h["attendance_log"][h["attendance_log"]["session_date"] == "2026-09-10"].set_index("person_id")
    check(sep.at[ben, "total_minutes"] == 52, "iPad minutes added to Ben")
    check(set(h["name_aliases"]["zoom_display_name"]) == {"Cy Phone", "dee's iPad"}, "Zoom names remembered")
    check(h["people_db"].set_index("person_id").at[ada, "status"] == "student", "optional details saved")
    topics = h["sessions"].set_index("session_date")
    check(topics.at["2026-09-10", "topic"] == "Intro" and topics.at["2026-10-08", "length_minutes"] == "45",
          "each session keeps its own topic and length")
    check(next(t for t in s["types"] if t["name"] == "Data Workshop")["length"] == 45,
          "the latest session's length is suggested next time")

    # --- refusals
    dup = json.loads(we.api_prepare(items(p("s2.csv")), "Data Workshop", False))
    check(not dup["ok"] and "already has" in dup["error"], "a date already saved is refused without Replace")
    twice = json.loads(we.api_prepare(items(p("s3.csv"), p("s1.csv"), p("s1 copy.csv")), "Coding Club", False))
    check(not twice["ok"] and "same date" in twice["error"], "two files for the same date are refused")
    junk = json.loads(we.api_prepare(items(p("s3.csv"), p("junk.csv")), "Coding Club", False))
    check(not junk["ok"] and "junk.csv" in junk["error"], "an unreadable file is named in the error")

    # --- dates: from the file name, or asked for
    r = call(we.api_prepare, items(p("no date.csv"), p("10-29-26 drop in.csv")), "Coding Club", False)["review"]
    check(r == {"needs_dates": ["no date.csv"]}, "only the file with no date anywhere is asked about")
    r = call(we.api_prepare, items(p("no date.csv"), p("10-29-26 drop in.csv"), p("s3.csv"),
                                   dates={"no date.csv": "2026-11-05"}), "Coding Club", False)["review"]
    by_file = {x["file"]: x for x in r["sessions"]}
    check(by_file["10-29-26 drop in.csv"]["date"] == "2026-10-29"
          and by_file["10-29-26 drop in.csv"]["date_source"] == "file name", "date taken from the file name")
    check(by_file["no date.csv"]["date"] == "2026-11-05" and by_file["no date.csv"]["date_source"] == "typed",
          "typed date used")
    check(by_file["s3.csv"]["shape"] == "two_section" and by_file["s3.csv"]["approximated"] == 2,
          "usage report converted")
    check([u["key"] for u in r["unmatched"]] == ["Ada E."], "Cy matched by remembered Zoom name")
    check(ada in r["unmatched"][0]["suggestions"], "suggestion offered for a look-alike name")
    check(r["asks"] == {"topic": False, "presenter": False}, "type without topics or presenters")
    call(we.api_commit, json.dumps({"match": {"Ada E.": ada}, "sessions": details(3, "30", topic="ignored")}))
    cc = h["sessions"][h["sessions"]["program"] == "Coding Club"]
    check(len(cc) == 3 and (cc["topic"] == "").all(), "topic not stored for a type without topics")

    # --- replace
    r = call(we.api_prepare, items(p("s2.csv")), "Data Workshop", True)["review"]
    check(r["sessions"][0]["replaced"] and r["sessions"][0]["defaults"]["topic"] == "Second",
          "replace shows the saved topic")
    call(we.api_commit, json.dumps({"match": {}, "sessions": details(1, "45", topic="Second, again")}))
    oct8 = h["attendance_log"][(h["attendance_log"]["session_date"] == "2026-10-08")
                               & (h["attendance_log"]["program"] == "Data Workshop")]
    check(len(oct8) == 3, "replacing does not duplicate rows")

    # --- pages
    page = call(we.api_session_page, "Data Workshop", "2026-09-10")["html"]
    check("Stayed &ge; 75 min" in page and "Example Unit" in page, "session page uses length and dept name")
    check("Cy Phone" not in page and "Ada Example" not in page, "no names on the session page")
    internal = call(we.api_internal_page, "Data Workshop", "2026-09-10")["html"]
    check("Cy Phone" in internal and "Internal use only" in internal, "internal page lists names, with warning")
    dash = call(we.api_dashboard, json.dumps(["Data Workshop", "Coding Club"]))["html"]
    check("Example Unit" in dash and "Ada Example" not in dash, "overview has dept name, no names")

    # --- rename and hide
    call(we.api_update_type, "Data Workshop", "Data Skills", True, True, False)
    check(set(h["attendance_log"]["program"]) == {"Data Skills", "Coding Club"}, "rename moves sessions")
    s = call(we.api_update_type, "Coding Club", "Coding Club", False, False, True)["summary"]
    check(next(t for t in s["types"] if t["name"] == "Coding Club")["hidden"], "hide saved")

    # --- mailing list
    ml = p("mailing_list.csv")
    st = call(we.api_mailing_list, ml)["stats"]
    with open(ml) as f:
        lines = f.read().split()
    check(lines[0] == "email" and set(lines[1:]) == {"ada@example.edu", "ben@example.edu", "eve@example.edu",
                                                    "fay@example.edu", "gus@example.edu"},
          "mailing list: unique emails only")
    check(st["no_email"] == 1, "mailing list counts the person with no email")

    # --- save and load
    out = p("history.xlsx")
    call(we.api_save, out)
    s = call(we.api_load, out)["summary"]
    check(s["settings"]["dept_name"] == "Example Unit" and s["aliases"] == 3, "round trip keeps everything")
    print("\nAll engine tests passed.")


if __name__ == "__main__":
    main()