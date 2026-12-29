/* Image pixels: the algorithms of Godot's core/io/image.cpp (4.6; 3.x where it differs is noted), so that scripts read
   back the same bytes. Lua side: engine/image.lua. Every function takes the userdata made by img_push. */
#include "image.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include "lauxlib.h"

#define IMG_MT "gdrt.img"
#define IMG_MAX (1 << 24)   /* a side (4.x; 3.x stops at 16384: engine/image.lua valid) */
#define CLAMPV(v, a, b) ((v) < (a) ? (a) : (v) > (b) ? (b) : (v))
#define NUM(i) ((float)luaL_checknumber(L, i))
int img_arg(lua_State *L, int a) { lua_Number v = luaL_checknumber(L, a); return v > -1e9 ? v < 1e9 ? (int)v : 1000000000 : v <= -1e9 ? -1000000000 : 0; }
#define INT(i) img_arg(L, i)

static const uint8_t bpp[IMG_NFMT] = {1, 2, 1, 2, 3, 4, 2, 2, 4, 8, 12, 16, 2, 4, 6, 8};
int img_bpp(int fmt) { return fmt >= 0 && fmt < IMG_NFMT ? bpp[fmt] : 0; }
static int nch(int fmt) {   /* channels as stored, for the scalers (0: packed 16 bit) */
    static const uint8_t n[IMG_NFMT] = {1, 2, 1, 2, 3, 4, 0, 0, 1, 2, 3, 4, 1, 2, 3, 4};
    return n[fmt];
}
static size_t bytes_of(const Img *m) { return (size_t)m->w * m->h * bpp[m->fmt]; }
static int size_ok(int w, int h, int fmt) {   /* the one size check: no product of an Img's fields overflows after it */
    return w > 0 && h > 0 && w <= IMG_MAX && h <= IMG_MAX && img_bpp(fmt) && (uint64_t)w * h <= 1 << 28 && (uint64_t)w * h * bpp[fmt] <= IMG_MAXB;
}
size_t img_quota = 4 << 20, img_live, img_peak;
void (*img_relief)(void);
static size_t debt;
void img_pressure(lua_State *L, size_t n) {
    debt += n;
    if (!L) return;
#ifdef IMG_GC_STRESS   /* tests/runtime/image/fuzz.sh, GDRT_IMG_GC=n: whatever is dropped goes at every n-th allocation, inside the calls that hold pictures */
    static int every = -1, k; if (every < 0) { const char *e = getenv("GDRT_IMG_GC"); every = e ? atoi(e) : 0; }
    if (every > 0 && ++k % every == 0) { debt = 0; lua_gc(L, LUA_GCCOLLECT, 0); return; }
#endif
    size_t kb = (size_t)((uint64_t)lua_gc(L, LUA_GCCOUNT, 0) * debt / img_quota);   /* a whole cycle per img_quota bytes */
    if (kb) { debt = 0; lua_gc(L, LUA_GCSTEP, (int)(kb < 1 << 20 ? kb : 1 << 20)); }
}
void img_reclaim(lua_State *L) { if (L) { debt = 0; lua_gc(L, LUA_GCCOLLECT, 0); } if (img_relief) img_relief(); }
void *img_mem(lua_State *L, uint64_t n) {
    if (!n || n > IMG_MAXB) return NULL;
    void *p = malloc((size_t)n);
    if (!p && L) { img_reclaim(L); p = malloc((size_t)n); }
    return p;
}
Img *img_adopt(lua_State *L, uint8_t *px, int w, int h, int fmt) {
    Img *m = px && size_ok(w, h, fmt) ? malloc(sizeof *m) : NULL;
    if (!m) { free(px); return NULL; }
    m->refs = 1; m->w = w; m->h = h; m->fmt = fmt; m->mip = 0; m->px = px;
    img_live += bytes_of(m); if (img_live > img_peak) img_peak = img_live;
    return m;
}
static Img *alloc_raw(lua_State *L, int w, int h, int fmt) {
    if (!size_ok(w, h, fmt)) return NULL;
    size_t n = (size_t)w * h * bpp[fmt];
    img_pressure(L, n);
    return img_adopt(L, img_mem(L, n), w, h, fmt);
}
Img *img_alloc(lua_State *L, int w, int h, int fmt) { Img *m = alloc_raw(L, w, h, fmt); if (m) memset(m->px, 0, bytes_of(m)); return m; }
void img_unref(Img *m) { if (m && --m->refs <= 0) { img_live -= bytes_of(m); free(m->px); free(m); } }

/* ---- half floats (core/math/math_funcs.h half_to_float / make_half_float) ---- */
static float half2f(uint16_t h) {
    unsigned e = h >> 10 & 31, m = h & 1023; float f;
    if (e == 0) f = ldexpf((float)m, -24); else if (e == 31) f = m ? NAN : INFINITY; else f = ldexpf((float)(m | 1024), (int)e - 25);
    return h & 0x8000 ? -f : f;
}
static uint16_t f2half(float f) {
    union { float f; uint32_t u; } v = {f};
    uint32_t x = v.u, s = x >> 31, m = x & 0x7FFFFF, e = x & 0x7F800000;
    if (e >= 0x47800000) return (uint16_t)(s << 15 | 0x7C00 | (e == 0x7F800000 && m ? 0x3FF : 0));
    if (e <= 0x38000000) {
        if (e <= 0x33000000) return (uint16_t)(s << 15);
        return (uint16_t)(s << 15 | (0x800000 | m) >> ((0x38800000 - e) >> 23) >> 13);
    }
    return (uint16_t)(s << 15 | (e - 0x38000000) >> 13 | m >> 13);
}

/* ---- one pixel as Color ---- */
static void get_px(const Img *m, size_t i, float c[4]) {
    const uint8_t *p = m->px + i * bpp[m->fmt]; uint16_t u;
    const float *f = (const float *)p; const uint16_t *hf = (const uint16_t *)p;
    c[0] = c[1] = c[2] = 0; c[3] = 1;
    switch (m->fmt) {
    case IMG_LA8: c[3] = p[1] / 255.0f;   /* fallthrough */
    case IMG_L8: c[0] = c[1] = c[2] = p[0] / 255.0f; break;
    case IMG_RGBA8: c[3] = p[3] / 255.0f;   /* fallthrough */
    case IMG_RGB8: c[2] = p[2] / 255.0f;   /* fallthrough */
    case IMG_RG8: c[1] = p[1] / 255.0f;   /* fallthrough */
    case IMG_R8: c[0] = p[0] / 255.0f; break;
    case IMG_RGBA4444: u = *hf; c[0] = (u >> 12) / 15.0f; c[1] = (u >> 8 & 15) / 15.0f; c[2] = (u >> 4 & 15) / 15.0f; c[3] = (u & 15) / 15.0f; break;
    case IMG_RGB565: u = *hf; c[0] = (u >> 11) / 31.0f; c[1] = (u >> 5 & 63) / 63.0f; c[2] = (u & 31) / 31.0f; break;
    case IMG_RGBAF: c[3] = f[3];   /* fallthrough */
    case IMG_RGBF: c[2] = f[2];   /* fallthrough */
    case IMG_RGF: c[1] = f[1];   /* fallthrough */
    case IMG_RF: c[0] = f[0]; break;
    case IMG_RGBAH: c[3] = half2f(hf[3]);   /* fallthrough */
    case IMG_RGBH: c[2] = half2f(hf[2]);   /* fallthrough */
    case IMG_RGH: c[1] = half2f(hf[1]);   /* fallthrough */
    case IMG_RH: c[0] = half2f(hf[0]); break;
    }
}
/* uint8_t(CLAMP(v * 255.0, 0, 255)): Godot multiplies in double and truncates (the product of a float is exact there, so
   k / 255 can come back as k - 1); done on the mantissa, the PSP has no double unit */
uint8_t img_u8(float v) {
    if (!(v > 0)) return 0;
    if (v >= 1) return 255;
    union { float f; uint32_t u; } b = {v};
    int sh = 150 - (int)(b.u >> 23);
    return sh >= 32 ? 0 : (uint8_t)((((b.u & 0x7FFFFF) | 0x800000) * 255u) >> sh);
}
#define u8 img_u8
static unsigned un(float v, float k) { return (unsigned)CLAMPV(v * k, 0, k); }
static void put_px(Img *m, size_t i, const float c[4]) {
    uint8_t *p = m->px + i * bpp[m->fmt];
    float *f = (float *)p, v; uint16_t *hf = (uint16_t *)p;
    switch (m->fmt) {
    case IMG_LA8: p[1] = u8(c[3]);   /* fallthrough */
    case IMG_L8: v = c[0] > c[1] ? c[0] : c[1]; p[0] = u8(v > c[2] ? v : c[2]); break;
    case IMG_RGBA8: p[3] = u8(c[3]);   /* fallthrough */
    case IMG_RGB8: p[2] = u8(c[2]);   /* fallthrough */
    case IMG_RG8: p[1] = u8(c[1]);   /* fallthrough */
    case IMG_R8: p[0] = u8(c[0]); break;
    case IMG_RGBA4444: *hf = (uint16_t)(un(c[0], 15) << 12 | un(c[1], 15) << 8 | un(c[2], 15) << 4 | un(c[3], 15)); break;
    case IMG_RGB565: *hf = (uint16_t)(un(c[2], 31) | un(c[1], 63) << 5 | un(c[0], 31) << 11); break;
    case IMG_RGBAF: f[3] = c[3];   /* fallthrough */
    case IMG_RGBF: f[2] = c[2];   /* fallthrough */
    case IMG_RGF: f[1] = c[1];   /* fallthrough */
    case IMG_RF: f[0] = c[0]; break;
    case IMG_RGBAH: hf[3] = f2half(c[3]);   /* fallthrough */
    case IMG_RGBH: hf[2] = f2half(c[2]);   /* fallthrough */
    case IMG_RGH: hf[1] = f2half(c[1]);   /* fallthrough */
    case IMG_RH: hf[0] = f2half(c[0]); break;
    }
}
void img_rgba8(const Img *m, uint8_t *o) {
    size_t n = (size_t)m->w * m->h; const uint8_t *p = m->px;
    if (m->fmt == IMG_RGBA8) { memcpy(o, p, n * 4); return; }
    for (size_t i = 0; i < n; i++, o += 4) switch (m->fmt) {
        case IMG_L8: o[0] = o[1] = o[2] = p[i]; o[3] = 255; break;
        case IMG_LA8: o[0] = o[1] = o[2] = p[i * 2]; o[3] = p[i * 2 + 1]; break;
        case IMG_RGB8: o[0] = p[i * 3]; o[1] = p[i * 3 + 1]; o[2] = p[i * 3 + 2]; o[3] = 255; break;
        default: { float c[4]; get_px(m, i, c); for (int k = 0; k < 4; k++) o[k] = u8(c[k] + 0.0005f); }
    }
}

/* What the game's engine did: before 4.1 grey was the plain average, before 4.5 nearest and cubic resizes sampled the
   source pixel's corner instead of its middle. img_ver(major * 100 + minor); default: the newest. */
static int ver = 406;
/* ---- Image.convert: byte formats copy channels (grey = REC.709), the others go through Color ---- */
static Img *converted(lua_State *L, const Img *s, int fmt) {
    Img *d = alloc_raw(L, s->w, s->h, fmt);
    if (!d) return NULL;
    d->mip = s->mip;
    size_t n = (size_t)s->w * s->h;
    if (s->fmt > IMG_RGBA8 || fmt > IMG_RGBA8) { for (size_t i = 0; i < n; i++) { float c[4]; get_px(s, i, c); put_px(d, i, c); } return d; }
    int sb = bpp[s->fmt], db = bpp[fmt], grey = s->fmt <= IMG_LA8, dgrey = fmt <= IMG_LA8;
    int sa = s->fmt == IMG_LA8 || s->fmt == IMG_RGBA8, da = fmt == IMG_LA8 || fmt == IMG_RGBA8, sc = sb - sa, dc = db - da;
    const uint8_t *p = s->px; uint8_t *q = d->px;
    for (size_t i = 0; i < n; i++, p += sb, q += db) {
        uint8_t c[4] = {0, 0, 0, sa ? p[sc] : 255};
        if (grey) c[0] = c[1] = c[2] = p[0]; else for (int k = 0; k < sc; k++) c[k] = p[k];
        if (dgrey && ver < 401) q[0] = (uint8_t)((c[0] + c[1] + c[2]) / 3);
        else if (dgrey) q[0] = (uint8_t)((13938u * c[0] + 46869u * c[1] + 4729u * c[2] + 32768u) >> 16);
        else for (int k = 0; k < dc; k++) q[k] = c[k];
        if (da) q[dc] = c[3];
    }
    return d;
}

/* ---- Image.resize: _scale_nearest / _scale_bilinear / _scale_cubic / _scale_lanczos ---- */
static float chan(const Img *m, size_t i) {   /* value i of the channel array */
    return m->fmt <= IMG_RGBA8 ? m->px[i] : m->fmt <= IMG_RGBAF ? ((const float *)m->px)[i] : half2f(((const uint16_t *)m->px)[i]);
}
static void put_chan(Img *m, size_t i, float v) {
    if (m->fmt <= IMG_RGBA8) { long k = lrintf(v); m->px[i] = (uint8_t)CLAMPV(k, 0, 255); }   /* Math::fast_ftoi */
    else if (m->fmt <= IMG_RGBAF) ((float *)m->px)[i] = v;
    else ((uint16_t *)m->px)[i] = f2half(v);
}
static void fp_axis(int i, int sn, int dn, uint32_t *a, uint32_t *b, uint32_t *f) {   /* pixel centres, 8 fraction bits */
    uint32_t p = (uint32_t)((uint64_t)(2 * i + 1) * sn * 128 / dn);   /* (i + 0.5) * sn * 256 / dn */
    *a = p >= 128 ? (p - 128) >> 8 : 0; *b = (p + 128) >> 8; if (*b >= (uint32_t)sn) *b = sn - 1;
    p &= 255; *f = p >= 128 ? p - 128 : p + 128;
}
static float cub(float x) { x = fabsf(x); return x <= 1 ? (1.5f * x - 2.5f) * x * x + 1 : x < 2 ? ((-0.5f * x + 2.5f) * x - 4) * x + 2 : 0; }
static float sincn(float x) { x *= (float)M_PI; return x == 0 ? 1 : sinf(x) / x; }
static float lanc(float x) { return fabsf(x) >= 3 ? 0 : sincn(x) * sincn(x / 3); }
static int lanczos(lua_State *L, const Img *s, Img *d, int C) {
    float *buf = img_mem(L, (uint64_t)s->h * d->w * C * sizeof *buf), *k = NULL;
    if (!buf) return 0;
    for (int pass = 0; pass < 2; pass++) {
        int sn = pass ? s->h : s->w, dn = pass ? d->h : d->w, other = pass ? d->w : s->h;
        float sc = (float)sn / dn, fac = sc > 1 ? sc : 1; int half = (int)(3 * fac);
        k = img_mem(L, (uint64_t)half * 2 * sizeof *k);
        if (!k) { free(buf); return 0; }
        for (int i = 0; i < dn; i++) {
            float x = (i + 0.5f) * sc; int a = (int)x - half + 1, b = (int)x + half;
            if (a < 0) a = 0;
            if (b > sn - 1) b = sn - 1;
            for (int t = a; t <= b; t++) k[t - a] = lanc((t + 0.5f - x) / fac);
            for (int o = 0; o < other; o++) {
                float px[4] = {0}, w = 0;
                for (int t = a; t <= b; t++) {
                    float l = k[t - a]; w += l;
                    for (int c = 0; c < C; c++) px[c] += (pass ? buf[((size_t)t * d->w + o) * C + c] : chan(s, ((size_t)o * s->w + t) * C + c)) * l;
                }
                for (int c = 0; c < C; c++) if (pass) put_chan(d, ((size_t)i * d->w + o) * C + c, px[c] / w); else buf[((size_t)o * d->w + i) * C + c] = px[c] / w;
            }
        }
        free(k);
    }
    free(buf);
    return 1;
}
Img *img_resized(lua_State *L, const Img *s, int w, int h, int interp) {   /* 0 nearest, 1 bilinear, 2 cubic, 3 trilinear, 4 lanczos */
    int C = nch(s->fmt), b = bpp[s->fmt];
    Img *d = alloc_raw(L, w, h, s->fmt);
    if (!d) return NULL;
    if (!C) interp = 0;
    if (interp == 4) { if (!lanczos(L, s, d, C)) { img_unref(d); return NULL; } return d; }
    if (interp == 2) {
        float xf = (float)s->w / w, yf = (float)s->h / h, half = ver < 405 ? 0 : 0.5f;
        for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
            float ox = (x + half) * xf - 0.5f, oy = (y + half) * yf - 0.5f; int x1 = (int)ox, y1 = (int)oy;
            float dx = ox - x1, dy = oy - y1, c[4] = {0};
            for (int n = -1; n < 3; n++) {
                float k1 = cub(dy - n); int yy = CLAMPV(y1 + n, 0, s->h - 1);
                for (int m = -1; m < 3; m++) {
                    float k2 = k1 * cub(m - dx); size_t o = ((size_t)yy * s->w + CLAMPV(x1 + m, 0, s->w - 1)) * C;
                    for (int i = 0; i < C; i++) c[i] += chan(s, o + i) * k2;
                }
            }
            for (int i = 0; i < C; i++) put_chan(d, ((size_t)y * w + x) * C + i, c[i]);
        }
        return d;
    }
    uint32_t *ax = img_mem(L, (uint64_t)w * 3 * sizeof *ax);   /* the columns' source positions, once */
    if (!ax) { img_unref(d); return NULL; }
    int mid = ver < 405 ? 0 : 1;
    for (int x = 0; x < w; x++) {
        if (interp) fp_axis(x, s->w, w, ax + x * 3, ax + x * 3 + 1, ax + x * 3 + 2);
        else ax[x * 3] = (uint32_t)((uint64_t)(2 * x + mid) * s->w / (2 * w));
    }
    for (int y = 0; y < h; y++) {
        uint32_t ya, yb, yf; fp_axis(y, s->h, h, &ya, &yb, &yf);
        uint32_t ny = (uint32_t)((uint64_t)(2 * y + mid) * s->h / (2 * h));
        for (int x = 0; x < w; x++) {
            uint32_t xa = ax[x * 3], xb = ax[x * 3 + 1], xf = ax[x * 3 + 2];
            if (!interp) { memcpy(d->px + ((size_t)y * w + x) * b, s->px + ((size_t)ny * s->w + xa) * b, b); continue; }
            size_t u = (size_t)ya * s->w, v = (size_t)yb * s->w, o = ((size_t)y * w + x) * C;
            if (s->fmt <= IMG_RGBA8) for (int c = 0; c < C; c++) {   /* unsigned wrap-around as in Godot */
                uint32_t p00 = s->px[(u + xa) * C + c] << 8, p10 = s->px[(u + xb) * C + c] << 8, p01 = s->px[(v + xa) * C + c] << 8, p11 = s->px[(v + xb) * C + c] << 8;
                uint32_t up = p00 + (((p10 - p00) * xf) >> 8), dn = p01 + (((p11 - p01) * xf) >> 8);
                d->px[o + c] = (uint8_t)((up + (((dn - up) * yf) >> 8)) >> 8);
            } else for (int c = 0; c < C; c++) {
                float fx = xf / 256.0f, fy = yf / 256.0f, p00 = chan(s, (u + xa) * C + c), p01 = chan(s, (v + xa) * C + c);
                float up = p00 + (chan(s, (u + xb) * C + c) - p00) * fx, dn = p01 + (chan(s, (v + xb) * C + c) - p01) * fx;
                put_chan(d, o + c, up + (dn - up) * fy);
            }
        }
    }
    free(ax);
    return d;
}

/* ---- Lua ---- */
typedef struct { Img *m; } Box;
static Box *box(lua_State *L, int a) { return (Box *)luaL_checkudata(L, a, IMG_MT); }
Img *img_check(lua_State *L, int a) { Box *b = box(L, a); if (!b->m) luaL_error(L, "image is empty"); return b->m; }
void img_push(lua_State *L, Img *m) {
    if (!m) { lua_pushnil(L); return; }
    Box *b = lua_newuserdata(L, sizeof *b); b->m = m;
    luaL_getmetatable(L, IMG_MT); lua_setmetatable(L, -2);
}
static int l_gc(lua_State *L) { Box *b = box(L, 1); img_unref(b->m); b->m = NULL; return 0; }
static void put(Box *b, Img *m) { img_unref(b->m); b->m = m; }
/* Pictures across an allocation: any allocation may run the collector, which frees every Img nobody holds. The argument boxes hold theirs for
   the call; only own() and put() take a box's picture away. A second pointer to it (the same Image passed twice, or a duplicate's shared pixels)
   needs a reference of its own before them. */
static Img *own_or(lua_State *L, int a) {   /* for writing: a private copy when a texture or duplicate shares the pixels; NULL: no memory */
    Box *b = box(L, a); Img *m = img_check(L, a);
    if (m->refs > 1) {
        Img *c = alloc_raw(L, m->w, m->h, m->fmt);
        if (!c) return NULL;
        c->mip = m->mip; memcpy(c->px, m->px, bytes_of(m)); put(b, c); m = c;
    }
    return m;
}
static Img *own(lua_State *L, int a) { Img *m = own_or(L, a); if (!m) luaL_error(L, "out of memory: image copy"); return m; }
#define OK(v) do { lua_pushboolean(L, (v)); return 1; } while (0)
static int l_new(lua_State *L) { Img *m = img_alloc(L, INT(1), INT(2), INT(3)); if (m) m->mip = lua_toboolean(L, 4); img_push(L, m); return 1; }
static size_t chain(const Img *m) {   /* bytes with the mipmaps down to 1x1 */
    size_t n = bytes_of(m); int w = m->w, h = m->h;
    if (m->mip) while (w > 1 || h > 1) { w = w > 1 ? w / 2 : 1; h = h > 1 ? h / 2 : 1; n += (size_t)w * h * bpp[m->fmt]; }
    return n;
}
static int l_from(lua_State *L) {   /* img_from(w, h, fmt, mip, string | byte array): NULL unless the data has exactly the size, mipmaps included (those bytes are dropped) */
    int w = INT(1), h = INT(2), f = INT(3); size_t n = 0;
    if (!size_ok(w, h, f)) { lua_pushnil(L); return 1; }
    Img want_ = {1, w, h, f, lua_toboolean(L, 4), NULL}; size_t want = bytes_of(&want_); const char *s = lua_tolstring(L, 5, &n);
    if (lua_istable(L, 5)) { lua_getfield(L, 5, "n"); n = lua_isnumber(L, -1) && lua_tonumber(L, -1) > 0 ? (size_t)lua_tonumber(L, -1) : lua_objlen(L, 5); lua_pop(L, 1); }
    Img *m = n == chain(&want_) ? alloc_raw(L, w, h, f) : NULL;
    if (!m) { lua_pushnil(L); return 1; }
    m->mip = want_.mip;
    if (s) memcpy(m->px, s, want);
    else if (lua_istable(L, 5)) for (size_t i = 0; i < want; i++) {
        lua_rawgeti(L, 5, (int)i + 1);
        if (!lua_isnumber(L, -1)) { lua_pop(L, 1); img_unref(m); lua_pushnil(L); return 1; }
        m->px[i] = (uint8_t)(int)lua_tonumber(L, -1); lua_pop(L, 1);
    } else { img_unref(m); lua_pushnil(L); return 1; }
    img_push(L, m); return 1;
}
static int l_dup(lua_State *L) { Img *m = img_check(L, 1); m->refs++; img_push(L, m); return 1; }
static int l_info(lua_State *L) {
    Img *m = img_check(L, 1);
    lua_pushnumber(L, m->w); lua_pushnumber(L, m->h); lua_pushnumber(L, m->fmt); lua_pushboolean(L, m->mip); return 4;
}
static int l_mip(lua_State *L) { own(L, 1)->mip = lua_toboolean(L, 2); return 0; }
static int l_get(lua_State *L) {
    Img *m = img_check(L, 1); int x = INT(2), y = INT(3); float c[4];
    if (x < 0 || y < 0 || x >= m->w || y >= m->h) return 0;
    get_px(m, (size_t)y * m->w + x, c); for (int k = 0; k < 4; k++) lua_pushnumber(L, c[k]);
    return 4;
}
static int l_set(lua_State *L) {
    Img *m = own(L, 1); int x = INT(2), y = INT(3); float c[4] = {NUM(4), NUM(5), NUM(6), NUM(7)};
    if (x < 0 || y < 0 || x >= m->w || y >= m->h) OK(0);
    put_px(m, (size_t)y * m->w + x, c); OK(1);
}
static int l_fill(lua_State *L) {   /* (u, r, g, b, a [, x, y, w, h]) */
    Img *m = own(L, 1); float c[4] = {NUM(2), NUM(3), NUM(4), NUM(5)}; int x0 = 0, y0 = 0, x1 = m->w, y1 = m->h, b = bpp[m->fmt];
    if (lua_isnumber(L, 6)) {   /* sums of clamped arguments fit; a negative size counts backwards (Rect2i.abs) */
        x0 = INT(6); y0 = INT(7); x1 = x0 + INT(8); y1 = y0 + INT(9);
        int t; if (x1 < x0) { t = x0; x0 = x1; x1 = t; } if (y1 < y0) { t = y0; y0 = y1; y1 = t; }
    }
    x0 = CLAMPV(x0, 0, m->w); x1 = CLAMPV(x1, 0, m->w); y0 = CLAMPV(y0, 0, m->h); y1 = CLAMPV(y1, 0, m->h);
    if (x0 >= x1 || y0 >= y1) return 0;
    size_t o = (size_t)y0 * m->w + x0; put_px(m, o, c); uint8_t *p = m->px + o * b;
    for (int x = 1; x < x1 - x0; x++) memcpy(p + x * b, p, b);
    for (int y = 1; y < y1 - y0; y++) memcpy(p + (size_t)y * m->w * b, p, (size_t)(x1 - x0) * b);
    return 0;
}
static int l_convert(lua_State *L) {
    Img *m = img_check(L, 1); int f = INT(2);
    if (!img_bpp(f)) OK(0);
    if (m->fmt != f) { Img *d = converted(L, m, f); if (!d) OK(0); put(box(L, 1), d); }
    OK(1);
}
static int l_resize(lua_State *L) {
    Img *m = img_check(L, 1); int w = INT(2), h = INT(3);
    if (w == m->w && h == m->h) OK(1);
    Img *d = img_resized(L, m, w, h, luaL_optint(L, 4, 1)); if (!d) OK(0);
    d->mip = m->mip; put(box(L, 1), d); OK(1);
}
static Img *region(lua_State *L, const Img *m, int x, int y, int w, int h) {   /* outside the image: zero (crop_from_point); x, y: +-1e9 */
    Img *d = img_alloc(L, w, h, m->fmt); int b = bpp[m->fmt];
    if (!d) return NULL;
    int x0 = x < 0 ? 0 : x, x1 = x + w > m->w ? m->w : x + w;
    if (x1 > x0) for (int j = 0; j < h; j++) if (y + j >= 0 && y + j < m->h)
        memcpy(d->px + ((size_t)j * w + x0 - x) * b, m->px + ((size_t)(y + j) * m->w + x0) * b, (size_t)(x1 - x0) * b);
    return d;
}
static int l_region(lua_State *L) { img_push(L, region(L, img_check(L, 1), INT(2), INT(3), INT(4), INT(5))); return 1; }
static int l_crop(lua_State *L) {
    Img *m = img_check(L, 1), *d = region(L, m, 0, 0, INT(2), INT(3)); if (!d) OK(0);
    d->mip = m->mip; put(box(L, 1), d); OK(1);
}
static int l_turn(lua_State *L) {   /* op: 0 flip_x, 1 flip_y, 2 180 degrees, 3 90 clockwise, 4 90 counter-clockwise */
    Img *m = img_check(L, 1); int op = INT(2), b = bpp[m->fmt], w = m->w, h = m->h;
    Img *d = op >= 3 ? alloc_raw(L, h, w, m->fmt) : alloc_raw(L, w, h, m->fmt); if (!d) OK(0);
    d->mip = m->mip;
    for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
        int X = x, Y = y;
        if (op == 0 || op == 2) X = w - 1 - x;
        if (op == 1 || op == 2) Y = h - 1 - y;
        if (op == 3) { X = h - 1 - y; Y = x; }
        if (op == 4) { X = y; Y = w - 1 - x; }
        memcpy(d->px + ((size_t)Y * d->w + X) * b, m->px + ((size_t)y * w + x) * b, b);
    }
    put(box(L, 1), d); OK(1);
}
static Img *shrunk(lua_State *L, const Img *m) {   /* the next mipmap (_generate_po2_mipmap); NULL: a packed format, no memory */
    int C = nch(m->fmt), w = m->w > 1 ? m->w / 2 : 1, h = m->h > 1 ? m->h / 2 : 1;
    Img *d = C ? alloc_raw(L, w, h, m->fmt) : NULL; if (!d) return NULL;
    int rx = m->w == 1 ? 0 : 1, ry = m->h == 1 ? 0 : 1; d->mip = m->mip;
    for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) for (int c = 0; c < C; c++) {
        size_t a = ((size_t)(y * 2) * m->w + x * 2) * C + c, r = rx * C, dn = (size_t)ry * m->w * C, o = ((size_t)y * w + x) * C + c;
        if (m->fmt <= IMG_RGBA8) d->px[o] = (uint8_t)((m->px[a] + m->px[a + r] + m->px[a + dn] + m->px[a + dn + r] + 2) >> 2);
        else put_chan(d, o, (chan(m, a) + chan(m, a + r) + chan(m, a + dn) + chan(m, a + dn + r)) * 0.25f);
    }
    return d;
}
static int l_shrink(lua_State *L) { Img *d = shrunk(L, img_check(L, 1)); if (!d) OK(0); put(box(L, 1), d); OK(1); }
static int l_ver(lua_State *L) { ver = INT(1); return 0; }
/* blit(dst, src, sx, sy, sw, sh, dx, dy, blend [, mask]): Godot's clipping; blend = Color.blend per pixel; mask: only where
   its alpha is not 0 */
static int l_blit(lua_State *L) {
    Img *s = img_check(L, 2), *d, *mk = lua_isuserdata(L, 10) ? img_check(L, 10) : NULL;
    int64_t sx = INT(3), sy = INT(4), sw = INT(5), sh = INT(6), dx = INT(7), dy = INT(8); int blend = lua_toboolean(L, 9);
    if (img_check(L, 1)->fmt != s->fmt || (mk && (mk->w != s->w || mk->h != s->h))) OK(0);
    /* own() allocates: the collector may drop the last other holder of the target's old pixels, which source and mask may be */
    int own_s = box(L, 1) == box(L, 2), own_m = mk && box(L, 1) == box(L, 10);   /* the target itself: read in place, as Godot */
    if (own_s) s = NULL; else s->refs++;
    if (own_m) mk = NULL; else if (mk) mk->refs++;
    d = own_or(L, 1);
    if (!d) { img_unref(s); img_unref(mk); return luaL_error(L, "out of memory: image copy"); }
    if (own_s) { s = d; d->refs++; }
    if (own_m) { mk = d; d->refs++; }
    if (sx < 0) { dx -= sx; sw += sx; sx = 0; }
    if (sy < 0) { dy -= sy; sh += sy; sy = 0; }
    if (dx < 0) { sx -= dx; sw += dx; dx = 0; }
    if (dy < 0) { sy -= dy; sh += dy; dy = 0; }
    if (sw > s->w - sx) sw = s->w - sx;
    if (sh > s->h - sy) sh = s->h - sy;
    if (sw > d->w - dx) sw = d->w - dx;
    if (sh > d->h - dy) sh = d->h - dy;
    int b = bpp[d->fmt];
    for (int y = 0; y < sh; y++) {
        size_t so = (size_t)(sy + y) * s->w + sx, o = (size_t)(dy + y) * d->w + dx;
        if (!blend && !mk) { if (sw > 0) memmove(d->px + o * b, s->px + so * b, (size_t)sw * b); continue; }
        for (int x = 0; x < sw; x++) {
            float c[4], e[4];
            if (mk) { get_px(mk, so + x, c); if (c[3] == 0) continue; }
            if (!blend) { memmove(d->px + (o + x) * b, s->px + (so + x) * b, b); continue; }
            get_px(s, so + x, c); if (c[3] == 0) continue;
            get_px(d, o + x, e);
            float ia = 1 - c[3], a = e[3] * ia + c[3];
            if (a == 0) e[0] = e[1] = e[2] = e[3] = 0;
            else { for (int k = 0; k < 3; k++) e[k] = (e[k] * e[3] * ia + c[k] * c[3]) / a; e[3] = a; }
            put_px(d, o + x, e);
        }
    }
    img_unref(s); img_unref(mk); OK(1);
}
static int has_alpha(int f) { return f == IMG_LA8 || f == IMG_RGBA8 || f == IMG_RGBAF || f == IMG_RGBAH || f == IMG_RGBA4444; }
static int l_used(lua_State *L) {
    Img *m = img_check(L, 1); int x0 = m->w, y0 = m->h, x1 = -1, y1 = -1;
    if (!has_alpha(m->fmt)) { x0 = y0 = 0; x1 = m->w - 1; y1 = m->h - 1; }
    else for (int y = 0; y < m->h; y++) for (int x = 0; x < m->w; x++) {
        size_t i = (size_t)y * m->w + x; int on;
        if (m->fmt == IMG_RGBA8) on = m->px[i * 4 + 3] != 0; else { float c[4]; get_px(m, i, c); on = c[3] > 0; }
        if (on) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; y1 = y; }
    }
    if (x1 < 0) x0 = y0 = 0, x1 = y1 = -1;
    lua_pushnumber(L, x0); lua_pushnumber(L, y0); lua_pushnumber(L, x1 - x0 + 1); lua_pushnumber(L, y1 - y0 + 1); return 4;
}
static int l_alpha(lua_State *L) {   /* detect_alpha (NONE 0, BIT 1, BLEND 2), all transparent?, all opaque? */
    Img *m = img_check(L, 1); int bit = 0, blend = 0, vis = m->fmt != IMG_LA8 && m->fmt != IMG_RGBA8;   /* Godot looks at no other format */
    if (!vis) for (size_t i = 0, n = (size_t)m->w * m->h; i < n; i++) {
        float c[4]; get_px(m, i, c);
        if (c[3] < 1.5f / 255) bit = 1; else if (c[3] < 253.5f / 255) blend = 1;   /* _detect_alpha: < 2, < 254 */
        if (c[3] > 0) vis = 1;
    }
    lua_pushnumber(L, blend ? 2 : bit); lua_pushboolean(L, !vis); return 2;
}

static int l_op(lua_State *L) {   /* whole-image operations by name */
    const char *op = luaL_checkstring(L, 2); Img *m = own(L, 1); size_t n = (size_t)m->w * m->h; int w = m->w, h = m->h; float c[4];
    if (!strcmp(op, "premul")) {
        if (m->fmt == IMG_RGBA8) for (size_t i = 0; i < n; i++) { uint8_t *p = m->px + i * 4; for (int k = 0; k < 3; k++) p[k] = (uint8_t)(((int)p[k] * (int)p[3] + 255) >> 8); }
    } else if (!strcmp(op, "s2l") || !strcmp(op, "l2s")) {
        uint8_t t[256]; int C = bpp[m->fmt];
        if (m->fmt != IMG_RGB8 && m->fmt != IMG_RGBA8) return 0;
        for (int i = 0; i < 256; i++) {   /* Godot's tables: cut, from doubles */
            double v = i / 255.0;
            v = op[0] == 's' ? (v < 0.04045 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4)) : v < 0.0031308 ? 12.92 * v : 1.055 * pow(v, 1 / 2.4) - 0.055;
            t[i] = (uint8_t)(v * 255 + 1e-6);
        }
        for (size_t i = 0; i < n; i++) for (int k = 0; k < 3; k++) m->px[i * C + k] = t[m->px[i * C + k]];
    } else if (!strcmp(op, "bcs")) {
        float br = NUM(3), co = NUM(4), sa = NUM(5);
        for (size_t i = 0; i < n; i++) {
            get_px(m, i, c); float ce = 0;
            for (int k = 0; k < 3; k++) { c[k] = 0.5f + (c[k] * br - 0.5f) * co; ce += c[k]; }
            ce /= 3; for (int k = 0; k < 3; k++) c[k] = ce + (c[k] - ce) * sa;
            put_px(m, i, c);
        }
    } else if (!strcmp(op, "edges")) {   /* fix_alpha_edges */
        if (m->fmt != IMG_RGBA8) return 0;
        uint8_t *s = img_mem(L, (uint64_t)n * 4); if (!s) return luaL_error(L, "out of memory: fix_alpha_edges");
        memcpy(s, m->px, n * 4);
        for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
            uint8_t *q = m->px + ((size_t)y * w + x) * 4; const uint8_t *best = NULL; int bd = 1 << 30;
            if (q[3] >= 20) continue;
            for (int k = y > 4 ? y - 4 : 0; k <= y + 4 && k < h; k++) for (int l = x > 4 ? x - 4 : 0; l <= x + 4 && l < w; l++) {
                int dd = (y - k) * (y - k) + (x - l) * (x - l); const uint8_t *p = s + ((size_t)k * w + l) * 4;
                if (dd < bd && p[3] >= 20) { bd = dd; best = p; }
            }
            if (best) memcpy(q, best, 3);
        }
        free(s);
    } else if (!strcmp(op, "bump")) {   /* bump_map_to_normal_map(scale) */
        float k = NUM(3); Img *d = alloc_raw(L, w, h, IMG_RGBA8); if (!d) return luaL_error(L, "out of memory: normal map");
        for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
            float r[4], a[4]; size_t i = (size_t)y * w + x; get_px(m, i, c);
            get_px(m, (size_t)y * w + (x + 1) % w, r); get_px(m, (size_t)((y + 1) % h) * w + x, a);
            float nx = -(r[0] - c[0]) * k, ny = -(c[0] - a[0]) * k, l = 1 / sqrtf(nx * nx + ny * ny + 1); uint8_t *q = d->px + i * 4;
            q[0] = (uint8_t)(127.5f + nx * l * 127.5f); q[1] = (uint8_t)(127.5f + ny * l * 127.5f); q[2] = (uint8_t)(127.5f + l * 127.5f); q[3] = 255;
        }
        put(box(L, 1), d);
    } else if (!strcmp(op, "ramp")) {   /* grey byte -> 256 RGBA entries (NoiseTexture2D.color_ramp) */
        size_t ln; const uint8_t *lut = (const uint8_t *)luaL_checklstring(L, 3, &ln);
        if (m->fmt != IMG_L8 || ln < 1024) return luaL_error(L, "ramp: grey image and 1024 bytes expected");
        Img *d = alloc_raw(L, w, h, IMG_RGBA8); if (!d) return luaL_error(L, "out of memory: colour ramp");
        for (size_t i = 0; i < n; i++) memcpy(d->px + i * 4, lut + m->px[i] * 4, 4);
        put(box(L, 1), d);
    } else return luaL_error(L, "img_op: %s", op);
    return 0;
}
/* img_grad(w, h, fill: 0 linear 1 radial 2 square, -1 = 1D, repeat, from x, y, to x, y, mode: 0 linear 1 constant,
   {offset, r, g, b, a, ...} sorted) */
static int l_grad(lua_State *L) {   /* 11: colours rounded to 8 bits (Color.get_r8, 4.6), not cut */
    int w = INT(1), h = INT(2), fill = INT(3), rep = INT(4), mode = INT(9), rnd = lua_toboolean(L, 11); float fx = NUM(5), fy = NUM(6), dx = NUM(7) - fx, dy = NUM(8) - fy, l2 = dx * dx + dy * dy, ll = sqrtf(l2);
    luaL_checktype(L, 10, LUA_TTABLE); int n = (int)lua_objlen(L, 10) / 5; Img *m = alloc_raw(L, w, h, IMG_RGBA8);
    float *g = m && n > 0 ? img_mem(L, (uint64_t)n * 5 * sizeof *g) : NULL;
    if (!g) { if (m) img_unref(m); lua_pushnil(L); return 1; }
    for (int i = 0; i < n * 5; i++) { lua_rawgeti(L, 10, i + 1); g[i] = (float)lua_tonumber(L, -1); lua_pop(L, 1); }
    for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
        float px = w > 1 ? (float)x / (w - 1) : 0, py = h > 1 ? (float)y / (h - 1) : 0, o = 0;
        if (fill < 0) o = px;
        else if (ll > 0) {
            float qx = px - fx, qy = py - fy;
            if (fill == 0) {   /* Geometry2D::get_closest_point_to_segment_uncapped, then lengths: the same roundings */
                float t = l2 < 1e-20f ? 0 : (dx * qx + dy * qy) / l2, cx = fx + dx * t - fx, cy = fy + dy * t - fy;
                o = sqrtf(cx * cx + cy * cy) / ll; if (cx * dx + cy * dy < 0) o = -o;
            } else if (fill == 1) o = sqrtf(qx * qx + qy * qy) / ll;
            else if (fill == 2) o = fmaxf(fabsf(px - fx), fabsf(py - fy)) / fmaxf(fabsf(dx), fabsf(dy));
            if (rep == 0) o = CLAMPV(o, 0, 1);
            else if (rep == 1) { o = fmodf(o, 1); if (o < 0) o += 1; }
            else { o = fmodf(fabsf(o), 2); if (o > 1) o = 2 - o; }
        }
        int a = 0; while (a < n && g[a * 5] <= o) a++;   /* a = the first point after o */
        const float *q = g + (a ? a - 1 : 0) * 5, *r = g + (a < n ? a : n - 1) * 5; uint8_t *d = m->px + ((size_t)y * w + x) * 4;
        float t = mode == 1 || r[0] <= q[0] ? 0 : (o - q[0]) / (r[0] - q[0]);
        for (int k = 0; k < 4; k++) { float v = q[k + 1] + (r[k + 1] - q[k + 1]) * t; d[k] = !rnd ? img_u8(v) : !(v > 0) ? 0 : v >= 1 ? 255 : (uint8_t)(int)(v * 255.0f + 0.5f); }
    }
    free(g); img_push(L, m); return 1;
}
static int l_bytes(lua_State *L) { Img *m = img_check(L, 1); lua_pushlstring(L, (const char *)m->px, bytes_of(m)); return 1; }

static int l_size(lua_State *L) { lua_pushnumber(L, (lua_Number)chain(img_check(L, 1))); return 1; }
static int l_data(lua_State *L) {   /* {n =, t = "PB", bytes}: a PackedByteArray body, without a string in between; mipmaps are made here */
    Img *m = img_check(L, 1); int n = (int)chain(m), k = 0;
    lua_createtable(L, n, 2); m->refs++;
    for (;;) {
        for (int i = 0, b = (int)bytes_of(m); i < b; i++) { lua_pushnumber(L, m->px[i]); lua_rawseti(L, -2, ++k); }
        Img *d = k < n ? shrunk(L, m) : NULL;
        img_unref(m); if (!d) break;
        m = d;
    }
    for (; k < n; k++) { lua_pushnumber(L, 0); lua_rawseti(L, -2, k + 1); }   /* no memory for a level */
    lua_pushnumber(L, n); lua_setfield(L, -2, "n"); lua_pushliteral(L, "PB"); lua_setfield(L, -2, "t");
    return 1;
}

int gdn_image_open(lua_State *L) {
    luaL_newmetatable(L, IMG_MT); lua_pushcfunction(L, l_gc); lua_setfield(L, -2, "__gc"); lua_pop(L, 1);
    static const luaL_Reg f[] = {{"img_new", l_new}, {"img_from", l_from}, {"img_dup", l_dup}, {"img_info", l_info}, {"img_mip", l_mip},
        {"img_get", l_get}, {"img_set", l_set}, {"img_fill", l_fill}, {"img_convert", l_convert}, {"img_resize", l_resize},
        {"img_region", l_region}, {"img_crop", l_crop}, {"img_turn", l_turn}, {"img_shrink", l_shrink}, {"img_blit", l_blit},
        {"img_used", l_used}, {"img_alpha", l_alpha}, {"img_op", l_op}, {"img_bytes", l_bytes}, {"img_data", l_data}, {"img_size", l_size}, {"img_ver", l_ver}, {"img_grad", l_grad}, {NULL, NULL}};
    for (const luaL_Reg *r = f; r->name; r++) { lua_pushcfunction(L, r->func); lua_setfield(L, -2, r->name); }
    return 0;
}
