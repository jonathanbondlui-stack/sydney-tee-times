"""Turn a booking platform's live times off or back on, keeping its courses in the directory.

  python backend/pause.py miclub off    its clubs become booking links and are never read
  python backend/pause.py miclub on     its clubs are read again

Off sets enabled=false and "paused" on each club that was being read, and gives it a booking link if
it has none. On undoes exactly that, so clubs that were off for another reason stay off. The next
refresh also takes the paused clubs' times out of the published files (drop_paused in build_feed.py).
Only turn a platform back on with its permission, and check its conditions first.
"""
import json, os, sys
from build_feed import ROOT, miclub_calendar_url

LINKS = {"miclub": lambda c: miclub_calendar_url(c, "DATE").replace("DATE", "{iso_date}")}

def pause(courses, platform):
    n = 0
    for c in courses:
        if c.get("platform") == platform and c.get("enabled"):
            c["enabled"] = False
            c["paused"] = True
            if not c.get("book_url"):
                c["book_url"] = LINKS[platform](c)
            n += 1
    return n

def resume(courses, platform):
    n = 0
    for c in courses:
        if c.get("platform") == platform and c.pop("paused", False):
            c["enabled"] = True
            if c.get("book_url") == LINKS[platform](c):
                del c["book_url"]
            n += 1
    return n

if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in LINKS or sys.argv[2] not in ("on", "off"):
        sys.exit(__doc__)
    path = os.path.join(ROOT, "data", "courses.json")
    with open(path, encoding="utf-8") as fh:
        cs = json.load(fh)
    n = (resume if sys.argv[2] == "on" else pause)(cs, sys.argv[1])
    text = json.dumps(cs, indent=1, ensure_ascii=False) + "\n"
    for p in (path, os.path.join(ROOT, "site", "courses.json")):
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    print(f"{sys.argv[1]} {sys.argv[2]}: {n} courses changed")
