"""CLI: python -I -m apidb versions | lookup <ver> <Class>[.member] | diff <verA> <verB> [Class...] | renames [table] [name]"""
import json, sys

import apidb

a = sys.argv[1:]
if not a or a[0] in ("-h", "--help"):
    print(__doc__); sys.exit(0)
if a[0] == "versions":
    print(" ".join(apidb.versions()))
elif a[0] == "lookup":
    db = apidb.load(a[1]); cls, _, mem = a[2].partition(".")
    if mem:
        r = db.member(cls, mem) or (db.global_func(mem) and ("global", "", db.global_func(mem)))
        print(db.version, json.dumps(r))
    else:
        c = db.classes.get(cls) or db.builtins.get(cls)
        print(db.version, cls, "->", " < ".join(db.bases(cls)[1:]) or "-")
        for sec in ("props", "methods", "signals"):
            print(" %s: %s" % (sec, " ".join(sorted((c or {}).get(sec, {})))))
elif a[0] == "diff":
    d = apidb.diff(a[1], a[2])
    only = set(a[3:])
    if not only:
        print("added classes (%d): %s" % (len(d["added_classes"]), " ".join(d["added_classes"])))
        print("removed classes (%d): %s" % (len(d["removed_classes"]), " ".join(d["removed_classes"])))
    for c, ch in d["changed"].items():
        if not only or c in only:
            print("%s: +%s -%s" % (c, " ".join(ch["added"]), " ".join(ch["removed"])))
elif a[0] == "renames":
    r = apidb.renames()
    if len(a) == 1:
        print(" ".join("%s=%d" % (k, len(v)) for k, v in sorted(r.items())))
    else:
        for row in r[a[1]]:
            if len(a) < 3 or a[2] in row[:2]:
                print(" -> ".join(row[:2]) + ("  # " + row[2] if len(row) > 2 and row[2] else ""))
else:
    print(__doc__); sys.exit(2)
