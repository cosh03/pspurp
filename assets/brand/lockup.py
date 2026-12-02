import numpy as np
from PIL import Image
PAL=np.array([(11,10,18),(59,17,112),(138,43,226),(224,56,154),(150,40,30),(255,122,26),(255,170,50),(255,201,60),(255,225,140),(255,240,180),(70,30,20)],np.uint8)
F811={'P':['1111111.','11111111','11....11','11....11','11....11','11111111','1111111.','11......','11......','11......','11......'],
'S':['.1111111','11111111','11......','11......','11111111','.1111111','......11','......11','......11','11111111','1111111.'],
'U':['11....11','11....11','11....11','11....11','11....11','11....11','11....11','11....11','11....11','11111111','.111111.'],
'R':['1111111.','11111111','11....11','11....11','11....11','11111111','1111111.','11..11..','11...11.','11....11','11....11']}
F35={'A':['010','101','111','101','101'],'C':['011','100','100','100','011'],'E':['111','100','110','100','111'],'I':['111','010','010','010','111'],'J':['001','001','001','101','010'],'L':['100','100','100','100','111'],'M':['101','111','111','101','101'],'O':['010','101','101','101','010'],'P':['110','101','110','100','100'],'R':['110','101','110','101','101'],'S':['011','100','010','001','110'],'T':['111','010','010','010','010'],'U':['101','101','101','101','111'],'V':['101','101','101','101','010'],' ':['0','0','0','0','0']}
CREAM=(216,198,255); LAV=(143,92,255); SHADOW=(74,42,138); OUT=(20,8,30); TAG=(123,63,228)
def text(s,font,gap,colf):
    h=len(font[s[0]]); W=sum(len(font[c][0]) for c in s)+gap*(len(s)-1)
    a=np.zeros((h,W,4),np.uint8); x=0
    for k,c in enumerate(s):
        for j,r in enumerate(font[c]):
            for i,b in enumerate(r):
                if b=='1': a[j,x+i]=(*colf(k),255)
        x+=len(font[c][0])+gap
    return a
def wordmark():
    t=text("PSPURP",F811,2,lambda k: CREAM if k<3 else LAV)
    h,w=t.shape[:2]; g=np.zeros((h+3,w+3,4),np.uint8)
    sh=t.copy(); sh[sh[...,3]>0,:3]=SHADOW
    def put(src,x,y):
        m=src[...,3]>0; g[y:y+src.shape[0],x:x+src.shape[1]][m]=src[m]
    put(sh,2,2); put(t,1,1)
    al=g[...,3]>0; ring=np.zeros_like(al)
    for dy in(-1,0,1):
        for dx in(-1,0,1): ring|=np.roll(np.roll(al,dy,0),dx,1)
    ring&=~al; g[ring]=(*OUT,255); return g
def mark(path):
    o=np.load(path); a=np.zeros((*o.shape,4),np.uint8); a[...,:3]=PAL[o]; a[...,3]=np.where(o>0,255,0); return a
def compose(parts,W,H):
    c=np.zeros((H,W,4),np.uint8)
    for a,x,y in parts:
        m=a[...,3]>0; c[y:y+a.shape[0],x:x+a.shape[1]][m]=a[m]
    return c
M=mark("phoenix-FINAL-64.npy"); WM=wordmark(); TG=text("PSP ULTIMATE REVIVAL PROJECT",F35,1,lambda k:TAG)
# wordmark at 2x pixel scale to sit next to the 64 mark
def up(a,s): return a.repeat(s,0).repeat(s,1)
WM2=up(WM,2); TG2=up(TG,1)
# horizontal
W=64+8+max(WM2.shape[1],TG.shape[1]*2)+2; H=64
hz=compose([(M,0,0),(WM2,72,10),(up(TG,2),74,10+WM2.shape[0]+6)],W,H)
# stacked
SW=max(64,WM2.shape[1],TG.shape[1]*2)+8; SH=64+4+WM2.shape[0]+4+10
st=compose([(M,(SW-64)//2,0),(WM2,(SW-WM2.shape[1])//2,68),(up(TG,2),(SW-TG.shape[1]*2)//2,68+WM2.shape[0]+4)],SW,SH)
Image.fromarray(hz,"RGBA").save("lockup-horizontal.png"); Image.fromarray(st,"RGBA").save("lockup-stacked.png")
print(hz.shape, st.shape)
