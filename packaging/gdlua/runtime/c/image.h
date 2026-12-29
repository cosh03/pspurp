/* Pixel images (Godot's Image) for scripts, in C memory: image.c = pixel work without any engine state (also linked into
   the host gdlua, for noise baking at import), imgtex.c = textures <-> images and decoding. */
#ifndef GDRT_IMAGE_H
#define GDRT_IMAGE_H
#include <stddef.h>
#include <stdint.h>
#include "lua.h"
/* Image.Format, Godot 4 numbers (3.x is the same up to RGBE9995) */
enum { IMG_L8, IMG_LA8, IMG_R8, IMG_RG8, IMG_RGB8, IMG_RGBA8, IMG_RGBA4444, IMG_RGB565, IMG_RF, IMG_RGF, IMG_RGBF, IMG_RGBAF,
       IMG_RH, IMG_RGH, IMG_RGBH, IMG_RGBAH, IMG_NFMT };
/* shared between Image objects and the texture made from them; written only by a sole owner (img_own clones). mip: the
   Image says it has mipmaps, their pixels are not kept (nothing here samples them). */
typedef struct { int refs, w, h, fmt, mip; uint8_t *px; } Img;
Img *img_alloc(lua_State *L, int w, int h, int fmt);  /* zeroed; NULL = no memory / bad size */
Img *img_adopt(lua_State *L, uint8_t *px, int w, int h, int fmt);   /* takes malloc'ed pixels of exactly that size (freed when refused: NULL) */
void img_unref(Img *m);
/* Every picture buffer comes from here (0 or more than IMG_MAXB bytes: NULL). Lua's collector does not see C memory, so
   dropped pictures would pile up: each allocation runs the collector in proportion (img_pressure), and one that fails
   collects everything, gives the engine's caches back (img_relief) and tries once more. L NULL: a plain malloc. */
#define IMG_MAXB ((uint64_t)1 << 30)
void *img_mem(lua_State *L, uint64_t n);
void img_pressure(lua_State *L, size_t n);            /* n bytes made that a Lua object frees (textures, sounds) */
void img_reclaim(lua_State *L);                       /* the full collect + relief of a failed allocation */
extern void (*img_relief)(void);                      /* imgtex.c: collected textures, caches */
extern size_t img_quota, img_live, img_peak;          /* bytes made per collector cycle (fastpath.c: by the free heap); pixels alive, most */
int img_bpp(int fmt);                                 /* bytes per pixel, 0 = not a format kept here */
Img *img_check(lua_State *L, int a);                  /* the Img in argument a (error when it is empty) */
void img_push(lua_State *L, Img *m);                  /* takes the reference; NULL pushes nil */
uint8_t img_u8(float v);                              /* 0..1 -> byte, truncated exactly as Godot does it */
void img_rgba8(const Img *m, uint8_t *out);           /* as a texture shows it (grey, red, floats clamped) */
Img *img_resized(lua_State *L, const Img *m, int w, int h, int interp);
int img_arg(lua_State *L, int a);                     /* a whole number, clamped to +-1e9 (NaN: 0) */

int gdn_image_open(lua_State *L);                     /* functions into the table on top */
#endif
