/* Godot noise resources: G4 FastNoiseLite (modules/noise/fastnoise_lite.cpp over Auburn FastNoiseLite 1.1.0, C port in
   third_party/noise) and G3 OpenSimplexNoise (modules/opensimplex, Godot's allocation-free open-simplex-noise.c).
   The Lua classes (engine/noise.lua) keep the properties and push them with fnl_cfg / osn_seed; sampling stays in C
   (float math like Godot's real_t). */
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lua.h"
#include "lauxlib.h"
#include "image.h"
#define FNL_IMPL
#include "../../third_party/noise/FastNoiseLite.h"
#include "../../third_party/noise/open-simplex-noise.c"

#define FNL_MT "gdrt.fnl"
#define OSN_MT "gdrt.osn"
typedef struct { fnl_state n, w; int warp; float ox, oy, oz; } FNL;
#define OSN_OCT 9
typedef struct { struct osn_context c[OSN_OCT]; } OSN;

static int l_fnl_new(lua_State *L) {
    FNL *f = lua_newuserdata(L, sizeof(FNL)); memset(f, 0, sizeof *f);
    f->n = fnlCreateState(); f->w = fnlCreateState();
    luaL_getmetatable(L, FNL_MT); lua_setmetatable(L, -2);
    return 1;
}
/* fnl_cfg(u, noise_type, seed, frequency, fractal_type, octaves, lacunarity, gain, weighted_strength, ping_pong,
   cell_dist, cell_ret, jitter, offset x, y, z, warp_enabled, warp_type, warp_amp, warp_freq, warp_fractal (Godot enum
   NONE/PROGRESSIVE/INDEPENDENT), warp_octaves, warp_lacunarity, warp_gain) */
static int l_fnl_cfg(lua_State *L) {
    FNL *f = luaL_checkudata(L, 1, FNL_MT);
    int a = 2;
#define NUM() ((float)luaL_checknumber(L, a++))
#define INT() ((int)luaL_checknumber(L, a++))
    f->n.noise_type = INT(); f->n.seed = INT(); f->n.frequency = NUM(); f->n.fractal_type = INT(); f->n.octaves = INT();
    f->n.lacunarity = NUM(); f->n.gain = NUM(); f->n.weighted_strength = NUM(); f->n.ping_pong_strength = NUM();
    f->n.cellular_distance_func = INT(); f->n.cellular_return_type = INT(); f->n.cellular_jitter_mod = NUM();
    f->ox = NUM(); f->oy = NUM(); f->oz = NUM();
    f->warp = lua_toboolean(L, a++);
    f->w.seed = f->n.seed; f->w.domain_warp_type = INT(); f->w.domain_warp_amp = NUM(); f->w.frequency = NUM();
    { int wf = INT(); f->w.fractal_type = wf == 1 ? FNL_FRACTAL_DOMAIN_WARP_PROGRESSIVE : wf == 2 ? FNL_FRACTAL_DOMAIN_WARP_INDEPENDENT : FNL_FRACTAL_NONE; }
    f->w.octaves = INT(); f->w.lacunarity = NUM(); f->w.gain = NUM();
#undef NUM
#undef INT
    return 0;
}
static float fnl_2d(FNL *f, float x, float y) {   /* Godot get_noise_2d: offset, optional warp, GetNoise */
    x += f->ox; y += f->oy;
    if (f->warp) fnlDomainWarp2D(&f->w, &x, &y);
    return fnlGetNoise2D(&f->n, x, y);
}
static float fnl_3d(FNL *f, float x, float y, float z) {
    x += f->ox; y += f->oy; z += f->oz;
    if (f->warp) fnlDomainWarp3D(&f->w, &x, &y, &z);
    return fnlGetNoise3D(&f->n, x, y, z);
}
static int l_fnl2(lua_State *L) {   /* (u, x, y) -> noise */
    FNL *f = luaL_checkudata(L, 1, FNL_MT);
    lua_pushnumber(L, fnl_2d(f, (float)luaL_checknumber(L, 2), (float)luaL_checknumber(L, 3)));
    return 1;
}
static int l_fnl3(lua_State *L) {
    FNL *f = luaL_checkudata(L, 1, FNL_MT);
    lua_pushnumber(L, fnl_3d(f, (float)luaL_checknumber(L, 2), (float)luaL_checknumber(L, 3), (float)luaL_checknumber(L, 4)));
    return 1;
}
static int l_fnl1(lua_State *L) {   /* get_noise_1d: offset.x + warp of (x, 0), then get_noise_2d(x, 0) (offset again, as Godot) */
    FNL *f = luaL_checkudata(L, 1, FNL_MT);
    float x = (float)luaL_checknumber(L, 2) + f->ox, yd = 0;
    if (f->warp) fnlDomainWarp2D(&f->w, &x, &yd);
    float y = 0.0f + f->oy; x += f->ox;
    if (f->warp) fnlDomainWarp2D(&f->w, &x, &y);
    lua_pushnumber(L, fnlGetNoise2D(&f->n, x, y));
    return 1;
}

static int l_osn_new(lua_State *L) {
    OSN *o = lua_newuserdata(L, sizeof(OSN)); memset(o, 0, sizeof *o);
    luaL_getmetatable(L, OSN_MT); lua_setmetatable(L, -2);
    return 1;
}
static int l_osn_seed(lua_State *L) {   /* (u, seed, signed): Godot _init_seeds: octave i uses seed + i * 2; signed: Godot < 3.3 */
    OSN *o = luaL_checkudata(L, 1, OSN_MT); int seed = (int)luaL_checknumber(L, 2);
    osn_signed_mod = lua_toboolean(L, 3);
    for (int i = 0; i < OSN_OCT; i++) open_simplex_noise((int64_t)seed + i * 2, &o->c[i]);
    return 0;
}
static float osn_at(OSN *o, int dims, int oct, float period, float pers, float lac, float x, float y, float z, float w) {
    if (oct < 1) oct = 1;
    if (oct > OSN_OCT) oct = OSN_OCT;
    x /= period; y /= period; z /= period; w /= period;
    float amp = 1.0f, max = 1.0f, sum;
#define OCT(i) (dims == 2 ? (float)open_simplex_noise2(&o->c[i], x, y) : dims == 3 ? (float)open_simplex_noise3(&o->c[i], x, y, z) : (float)open_simplex_noise4(&o->c[i], x, y, z, w))
    sum = OCT(0);
    int i = 0;
    while (++i < oct) {
        x *= lac; y *= lac; z *= lac; w *= lac;
        amp *= pers; max += amp;
        sum += OCT(i) * amp;
    }
#undef OCT
    return sum / max;
}
/* osn(u, dims, octaves, period, persistence, lacunarity, x, y[, z[, w]]): OpenSimplexNoise::get_noise_{2,3,4}d */
static int l_osn(lua_State *L) {
    OSN *o = luaL_checkudata(L, 1, OSN_MT);
    int dims = (int)luaL_checknumber(L, 2), oct = (int)luaL_checknumber(L, 3);
    float period = (float)luaL_checknumber(L, 4), pers = (float)luaL_checknumber(L, 5), lac = (float)luaL_checknumber(L, 6);
    float x = (float)luaL_checknumber(L, 7), y = (float)luaL_checknumber(L, 8);
    float z = (float)luaL_optnumber(L, 9, 0), w = (float)luaL_optnumber(L, 10, 0);
    lua_pushnumber(L, osn_at(o, dims, oct, period, pers, lac, x, y, z, w));
    return 1;
}

/* ---- noise pictures ---- */
static uint8_t mix8(uint8_t bg, uint8_t fg, int a) { return (uint8_t)(((a + 1) * fg + (256 - a) * bg) >> 8); }   /* Noise::_alpha_blend */
static int skirt_a(int i, int n) {   /* 255 * (1 - smoothstep(0.1, 0.9, i / n)) */
    float s = ((float)i / (float)n - 0.1f) / (0.9f - 0.1f);
    s = s < 0 ? 0 : s > 1 ? 1 : s;
    return (int)(255 * (1 - s * s * (3.0f - 2.0f * s)));
}
/* fnl_img(u, w, h, invert, in_3d_space, normalize, skirt | nil, step = 1, z = 0, one slice (4.0) = false) -> grey image: Noise::_get_image, with a
   skirt _get_seamless_image (4.1-4.7 the same). step: every step-th point (a smaller picture of the same area). */
static int l_fnl_img(lua_State *L) {
    FNL *f = luaL_checkudata(L, 1, FNL_MT);
    int w = img_arg(L, 2), h = img_arg(L, 3), inv = lua_toboolean(L, 4), d3 = lua_toboolean(L, 5), norm = lua_toboolean(L, 6);
    int seam = lua_isnumber(L, 7); float skirt = (float)luaL_optnumber(L, 7, 0), step = (float)luaL_optnumber(L, 8, 1), z = (float)luaL_optnumber(L, 9, 0);
    if (w <= 0 || h <= 0) { lua_pushnil(L); return 1; }
    float qw = w * skirt, qh = h * skirt, top = 1 << 24;   /* img_alloc refuses what is too big, once it fits an int */
    int sw = seam ? qw < top ? (int)(qw > 0 ? qw : 0) : 1 << 24 : 0, sh = seam ? qh < top ? (int)(qh > 0 ? qh : 0) : 1 << 24 : 0;
    if (seam) { if (sw < 1) sw = 1; if (sh < 1) sh = 1; }
    int W = w + sw, H = h + sh;
    Img *s = img_alloc(L, W, H, IMG_L8); float *v = norm && s ? img_mem(L, (uint64_t)W * H * sizeof *v) : NULL;
    if (!s || (norm && !v)) { img_unref(s); lua_pushnil(L); return 1; }
    float lo = FLT_MAX, hi = -FLT_MAX; size_t i = 0;
    for (int y = 0; y < H; y++) for (int x = 0; x < W; x++, i++) {
        float n = d3 ? fnl_3d(f, x * step, y * step, z) : fnl_2d(f, x * step, y * step);
        if (norm) { v[i] = n; if (n > hi) hi = n; if (n < lo) lo = n; continue; }
        n = n * 127.5f + 127.5f; uint8_t b = (uint8_t)(n < 0 ? 0 : n > 255 ? 255 : n);
        s->px[i] = inv ? 255 - b : b;
    }
    /* a seamless picture in 3D: Godot makes the skirt's slices too (one, unless the skirt is 2 or more) and normalizes over all of them */
    if (norm && seam && d3 && !lua_toboolean(L, 10)) for (int k = 1, e = skirt < 1 ? 1 : skirt < 64 ? (int)skirt : 64; k <= e; k++)
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) { float n = fnl_3d(f, x * step, y * step, z + k); if (n > hi) hi = n; if (n < lo) lo = n; }
    if (norm) for (i = 0; i < (size_t)W * H; i++) {
        float n = hi == lo ? 0 : (v[i] - lo) / (hi - lo) * 255.f; uint8_t b = (uint8_t)(n < 0 ? 0 : n > 255 ? 255 : n);
        s->px[i] = inv ? 255 - b : b;
    }
    free(v);
    if (!seam) { img_push(L, s); return 1; }
    /* quadrants swapped, then the skirt (the strip past the edge) blended over the seams that this puts in the middle */
    Img *d = img_alloc(L, w, h, IMG_L8);
    if (!d) { img_unref(s); lua_pushnil(L); return 1; }
    int hw = w / 2, hh = h / 2, ex = hw + sw, ey = hh + sh;
#define S(x, y, mx, my) s->px[((x) + hw) % (mx) + (size_t)(((y) + hh) % (my)) * W]
#define D(x, y) d->px[(x) + (size_t)(y) * w]
    for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) D(x, y) = S(x, y, w, h);
    if (ex > w) ex = w;   /* skirt > 0.5: Godot writes past the row here */
    if (ey > h) ey = h;
    for (int x = hw; x < ex; x++) {
        int a = skirt_a(x - hw, sw);
        for (int y = 0; y < h; y++) if (y < hh || y >= ey) D(x, y) = mix8(D(x, y), S(x, y, W, h), a);
    }
    for (int y = hh; y < ey; y++) {
        int a = skirt_a(y - hh, sh);
        for (int x = 0; x < w; x++) if (x < hw || x >= ex) D(x, y) = mix8(D(x, y), S(x, y, w, H), a);
    }
    for (int y = hh; y < ey; y++) for (int x = hw; x < ex; x++) {
        int xa = skirt_a(x - hw, sw), ya = skirt_a(y - hh, sh);
        D(x, y) = mix8(mix8(S(x, y, w, h), S(x, y, W, h), xa), mix8(S(x, y, w, H), S(x, y, W, H), xa), ya);
    }
#undef S
#undef D
    img_unref(s); img_push(L, d); return 1;
}
/* osn_img(u, octaves, period, persistence, lacunarity, w, h, ox, oy, seamless, swap, step = 1) -> grey image:
   OpenSimplexNoise::get_image / get_seamless_image(w); swap: Godot < 3.4 samples (row, column) */
static int l_osn_img(lua_State *L) {
    OSN *o = luaL_checkudata(L, 1, OSN_MT); int oct = img_arg(L, 2), w = img_arg(L, 6), h = img_arg(L, 7);
    float per = (float)luaL_checknumber(L, 3), pers = (float)luaL_checknumber(L, 4), lac = (float)luaL_checknumber(L, 5), ox = (float)luaL_optnumber(L, 8, 0), oy = (float)luaL_optnumber(L, 9, 0);
    int seam = lua_toboolean(L, 10), swap = lua_toboolean(L, 11); float step = (float)luaL_optnumber(L, 12, 1), tau = 2 * (float)M_PI;
    if (w <= 0 || h <= 0) { lua_pushnil(L); return 1; }
    Img *s = img_alloc(L, w, h, IMG_L8); if (!s) { lua_pushnil(L); return 1; }
    for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
        float v;
        if (seam) {
            float ii = (float)i / h * tau, jj = (float)j / w * tau, r = w * step / tau;
            v = osn_at(o, 4, oct, per, pers, lac, r * sinf(jj), r * cosf(jj), r * sinf(ii), r * cosf(ii));
        } else v = swap ? osn_at(o, 2, oct, per, pers, lac, i * step, j * step, 0, 0) : osn_at(o, 2, oct, per, pers, lac, j * step + ox, i * step + oy, 0, 0);
        s->px[(size_t)i * w + j] = img_u8(v * 0.5f + 0.5f);
    }
    img_push(L, s); return 1;
}

int gdn_noise_open(lua_State *L) {   /* gdn table on top */
    luaL_newmetatable(L, FNL_MT); lua_pop(L, 1);
    luaL_newmetatable(L, OSN_MT); lua_pop(L, 1);
    static const luaL_Reg f[] = {{"fnl_new", l_fnl_new}, {"fnl_cfg", l_fnl_cfg}, {"fnl1", l_fnl1}, {"fnl2", l_fnl2}, {"fnl3", l_fnl3}, {"fnl_img", l_fnl_img}, {"osn_img", l_osn_img},
        {"osn_new", l_osn_new}, {"osn_seed", l_osn_seed}, {"osn", l_osn}, {NULL, NULL}};
    for (const luaL_Reg *r = f; r->name; r++) { lua_pushcfunction(L, r->func); lua_setfield(L, -2, r->name); }
    return 0;
}
