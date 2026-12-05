# GameMaker itch sampler: list games, download Windows build, parse data.win header, delete. Usage: sample.py <outdir> <list|run> [n]
import json,sys,re,os,io,struct,zipfile,subprocess,urllib.request,urllib.parse,http.cookiejar,time,random,html,threading,concurrent.futures as cf
OUT=sys.argv[1]; DL=os.path.join(OUT,"dl"); os.makedirs(DL,exist_ok=True)
UA="Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
MAXB=600<<20
import tempfile
def opener():
    return tempfile.mktemp(prefix="cj",dir=DL)
def get(op,url,data=None,hdr={}):
    cmd=["curl","-sfL","--max-time","60","-A",UA,"-b",op,"-c",op]
    if data is not None: cmd+=["-H","X-Requested-With: XMLHttpRequest","--data",urllib.parse.urlencode(data)]
    r=subprocess.run(cmd+[url],capture_output=True)
    if r.returncode: raise RuntimeError("curl %d %s"%(r.returncode,url[:80]))
    return r.stdout
def listing():
    gf=os.path.join(OUT,"games.json"); seen=json.load(open(gf)) if os.path.exists(gf) else {}; op=opener()
    for p in range(1,121):
        u="https://itch.io/games/made-with-gamemaker/platform-windows?format=json&page=%d"%p
        try: d=json.loads(get(op,u))
        except Exception as e: print("list fail",p,e,flush=True); time.sleep(5); continue
        for cell in d["content"].split('class="game_cell ')[1:]:
            m=re.search(r'href="(https://[^"/]+\.itch\.io/[^"]+)" class="title',cell)
            if m and "icon-windows8" in cell and "price_value" not in cell: seen.setdefault(m.group(1),p)
        print(p,len(seen),flush=True); time.sleep(1.5)
    json.dump(seen,open(os.path.join(OUT,"games.json"),"w"),indent=0)
SZ={"bytes":1,"kB":1e3,"MB":1e6,"GB":1e9}
def uploads(page):
    ups=[]
    for blk in re.split(r'<div class="upload">',page)[1:]:
        m=re.search(r'data-upload_id="(\d+)"',blk)
        if not m: continue
        name=re.search(r'class="name" title="([^"]+)"',blk); size=re.search(r'class="file_size"><span>([\d.]+) (bytes|kB|MB|GB)',blk)
        ups.append(dict(id=m.group(1),name=html.unescape(name.group(1)) if name else "",win="icon-windows8" in blk,lin="icon-tux" in blk,
            size=int(float(size.group(1))*SZ[size.group(2)]) if size else None))
    return ups
def pick(ups):
    w=[u for u in ups if u["win"]] or [u for u in ups if re.search(r'win|\.exe$',u["name"],re.I)]
    w.sort(key=lambda u:(u["size"] or 1e12)); return w[0] if w else None
def fetch(game):
    op=opener()
    try: return fetch2(game,op)
    finally:
        if os.path.exists(op): os.remove(op)
def fetch2(game,op):
    pg=get(op,game).decode("utf8","replace")
    csrf=re.search(r'name="csrf_token" value="([^"]+)"',pg); csrf=csrf.group(1) if csrf else ""
    ups=uploads(pg); key=None
    if not ups or 'class="button buy_btn' in pg and "data-upload_id" not in pg:
        j=json.loads(get(op,game+"/download_url",{"csrf_token":csrf}))
        dpage=get(op,j["url"]).decode("utf8","replace"); ups=uploads(dpage)
        key=j["url"].rstrip("/").split("/")[-1]
        c2=re.search(r'name="csrf_token" value="([^"]+)"',dpage); csrf=c2.group(1) if c2 else csrf
    u=pick(ups)
    if not u: os.path.exists(op) and os.remove(op); return dict(status="no-windows-upload",uploads=len(ups))
    if u["size"] and u["size"]>MAXB: os.path.exists(op) and os.remove(op); return dict(status="too-big",upload=u)
    q="?source=game_download"
    j=json.loads(get(op,game+"/file/"+u["id"]+q,{"csrf_token":csrf}))
    if "url" not in j: return dict(status="no-url",resp=str(j)[:200],upload=u)
    path=os.path.join(DL,u["id"]+".bin")
    r=subprocess.run(["curl","-sfL","--max-time","900","--max-filesize",str(MAXB),"-A",UA,"-o",path,j["url"]])
    if r.returncode: 
        if os.path.exists(path): os.remove(path)
        return dict(status="dl-fail",code=r.returncode,upload=u)
    n=os.path.getsize(path)
    try: res=analyze(path,u["name"]); res["upload"]=u; res["dlbytes"]=n; return res
    finally:
        os.remove(path)
        if os.path.exists(op): os.remove(op)
def readn(s,n):
    b=s.read(n)
    while len(b)<n:
        c=s.read(n-len(b))
        if not c: break
        b+=c
    return b
def parse_win(s):
    h=readn(s,8)
    if h[:4]!=b"FORM": return dict(win_err="no FORM")
    total=struct.unpack("<I",h[4:])[0]; chunks={}; r=dict(win_size=total+8)
    while True:
        h=readn(s,8)
        if len(h)<8: break
        name=h[:4].decode("latin1"); n=struct.unpack("<I",h[4:])[0]; chunks[name]=n
        if name=="GEN8":
            g=readn(s,n); r["debugger_off"]=g[0]; r["bc"]=g[1]
            r["ver"]="%d.%d.%d.%d"%struct.unpack("<4I",g[44:60]); r["wh"]=list(struct.unpack("<2I",g[60:68]))
        elif name in("CODE","ROOM","OBJT","TXTR","SPRT"):
            b=readn(s,min(n,4)); 
            if len(b)==4: r[name.lower()+"_n"]=struct.unpack("<I",b)[0]
            rest=n-len(b)
            while rest>0: rest-=len(s.read(min(rest,1<<20)) or b"\0"*rest)
        else:
            rest=n
            while rest>0:
                c=s.read(min(rest,1<<20))
                if not c: rest=0
                rest-=len(c)
    r["chunks"]=chunks; r["kind"]="VM" if chunks.get("CODE",0)>0 else "YYC"
    return r
WINNAMES=re.compile(r'(^|/)(data\.win|game\.win)$',re.I)
def analyze(path,name):
    with open(path,"rb") as f: magic=f.read(8)
    if magic[:2]==b"PK":
        z=zipfile.ZipFile(path); names=z.namelist()
        w=[n for n in names if WINNAMES.search(n)]
        exes=[n for n in names if n.lower().endswith(".exe")]
        base=dict(status="ok",arch="zip",nfiles=len(names),exes=exes[:5])
        if w:
            with z.open(w[0]) as s: base.update(parse_win(s)); base["winpath"]=w[0]; return base
        inner=[n for n in names if n.lower().endswith((".zip",".7z",".rar"))]
        base["kind"]="exe-only" if exes else "no-gm-data"; base["inner"]=inner[:3]
        if exes: base.update(scan_exe(z.open(max(exes,key=lambda n:z.getinfo(n).file_size))))
        return base
    if magic[:6]==b"7z\xbc\xaf\x27\x1c" or magic[:4]==b"Rar!":
        names=subprocess.run(["bsdtar","-tf",path],capture_output=True,text=True).stdout.split("\n")
        w=[n for n in names if WINNAMES.search(n)]; base=dict(status="ok",arch="7z/rar",nfiles=len(names))
        if w:
            p=subprocess.Popen(["bsdtar","-xOf",path,w[0]],stdout=subprocess.PIPE)
            base.update(parse_win(p.stdout)); p.kill(); return base
        base["kind"]="exe-only" if any(n.lower().endswith(".exe") for n in names) else "no-gm-data"; return base
    if magic[:2]==b"MZ":
        r=dict(status="ok",arch="exe"); r["kind"]="exe-only"
        with open(path,"rb") as f: r.update(scan_exe(f)); return r
    return dict(status="ok",arch="other",kind="unknown",magic=magic.hex())
def scan_exe(f):
    d=f.read(MAXB); r={}
    if b"Nullsoft" in d or b"NullsoftInst" in d: r["installer"]="nsis"
    elif b"Inno Setup" in d: r["installer"]="inno"
    i=d.find(b"GEN8")
    if i>=8 and d[i-8:i-4]==b"FORM":
        r.update(parse_win(io.BytesIO(d[i-8:]))); r["embedded"]=True
    if b"GameMaker" in d or b"Game Maker" in d: r["gm_string"]=True
    return r
def run(n):
    games=json.load(open(os.path.join(OUT,"games.json"))); resf=os.path.join(OUT,"results.jsonl")
    done=set()
    if os.path.exists(resf): done={json.loads(l)["game"] for l in open(resf)}
    todo=[g for g in games if g not in done]; random.seed(1); random.shuffle(todo); todo=todo[:max(0,n-len(done))]
    lock=threading.Lock()
    def one(g):
        t=time.time()
        try: r=fetch(g)
        except Exception as e: r=dict(status="error",err=repr(e)[:200])
        r["game"]=g; r["src"]=games[g]; r["secs"]=round(time.time()-t,1)
        with lock:
            open(resf,"a").write(json.dumps(r)+"\n"); print(r.get("status"),r.get("kind"),r.get("bc"),g,flush=True)
        time.sleep(1)
    with cf.ThreadPoolExecutor(3) as ex: list(ex.map(one,todo))
if sys.argv[2]=="list": listing()
else: run(int(sys.argv[3]))
