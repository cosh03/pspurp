# Summarize sample results.jsonl -> markdown tables. Usage: analyze.py results.jsonl
import json,sys,collections as C
R=[json.loads(l) for l in open(sys.argv[1])]
st=C.Counter(r["status"] for r in R); ok=[r for r in R if r["status"]=="ok"]
def era(r):
    ch=r.get("chunks",{})
    if not ch: return "-"
    if "UILR" in ch: return "2024.x+"
    if any(k in ch for k in("FEAT","PSEM","PSYS","FEDS")): return "2022.x–2023.x"
    if any(k in ch for k in("SEQN","TAGS","ACRV","EMBI")): return "2.3.x"
    if r.get("bc")==17: return "2.0–2.2"
    return "GMS1.x"
def pct(n,d): return "%d (%.0f %%)"%(n,100*n/d) if d else "0"
print("## Sample: %d games, %d analysed\n"%(len(R),len(ok)))
print("Status:",", ".join("%s %d"%kv for kv in st.most_common()),"\n")
kind=C.Counter(r.get("kind") for r in ok)
print("| Build kind | Games |\n|---|---|")
for k,n in kind.most_common(): print("| %s | %s |"%(k,pct(n,len(ok))))
gm=[r for r in ok if r.get("kind") in("VM","YYC")]
print("\nOf games with a data.win (%d): VM %s, YYC %s\n"%(len(gm),pct(sum(r["kind"]=="VM" for r in gm),len(gm)),pct(sum(r["kind"]=="YYC" for r in gm),len(gm))))
print("| Bytecode (WAD) | VM | YYC |\n|---|---|---|")
for bc in sorted({r.get("bc") for r in gm},key=lambda x:x or 0):
    print("| %s | %d | %d |"%(bc,sum(r.get("bc")==bc and r["kind"]=="VM" for r in gm),sum(r.get("bc")==bc and r["kind"]=="YYC" for r in gm)))
print("\n| Runtime era (chunk heuristic) | VM | YYC |\n|---|---|---|")
for e in["GMS1.x","2.0–2.2","2.3.x","2022.x–2023.x","2024.x+"]:
    print("| %s | %d | %d |"%(e,sum(era(r)==e and r["kind"]=="VM" for r in gm),sum(era(r)==e and r["kind"]=="YYC" for r in gm)))
vm=[r for r in gm if r["kind"]=="VM"]
def q(xs,p): xs=sorted(xs); return xs[min(len(xs)-1,int(p*len(xs)))] if xs else 0
MB=1e6
print("\nVM games, sizes (MB): data.win median %.1f / p75 %.1f / p90 %.1f; textures (TXTR) median %.1f / p90 %.1f; audio (AUDO) median %.1f / p90 %.1f"%(
 q([r["win_size"]/MB for r in vm],.5),q([r["win_size"]/MB for r in vm],.75),q([r["win_size"]/MB for r in vm],.9),
 q([r["chunks"].get("TXTR",0)/MB for r in vm],.5),q([r["chunks"].get("TXTR",0)/MB for r in vm],.9),
 q([r["chunks"].get("AUDO",0)/MB for r in vm],.5),q([r["chunks"].get("AUDO",0)/MB for r in vm],.9)))
small=[r for r in vm if r["win_size"]<16*MB]; tiny=[r for r in vm if r["chunks"].get("TXTR",0)<8*MB and r["win_size"]<24*MB]
print("\nVM games with data.win < 16 MB: %s; with textures < 8 MB and data.win < 24 MB: %s"%(pct(len(small),len(vm)),pct(len(tiny),len(vm))))
res=C.Counter()
for r in vm:
    w,h=(r.get("wh") or[0,0])
    res["<=480x272" if w<=480 and h<=272 else "<=960x544" if w<=960 and h<=544 else "<=1280x720" if w<=1280 and h<=720 else "larger"]+=1
print("\nWindow size (VM):",", ".join("%s %d"%kv for kv in res.most_common()))
ext=sum(1 for r in vm if r["chunks"].get("EXTN",0)>8); shd=sum(1 for r in vm if r["chunks"].get("SHDR",0)>64)
print("\nVM games using extensions (EXTN non-empty): %s; shaders (SHDR non-empty): %s"%(pct(ext,len(vm)),pct(shd,len(vm))))
oth=[r for r in ok if r.get("kind") not in("VM","YYC")]
print("\nNo data.win:",", ".join("%s %d"%kv for kv in C.Counter((r.get("kind"),r.get("arch"),r.get("installer","")) for r in oth).most_common(8)))
