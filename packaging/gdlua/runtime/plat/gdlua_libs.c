/* gdlua = stock lua.c of the patched 5.1.5 plus the `bit` library, built with -DPSP_LUA_FLOAT (host tests match PSP numbers) */
#include "lua.h"
#include "lualib.h"
#include "lauxlib.h"
#include "../c/image.h"
int luaopen_bit(lua_State *L);
int gdn_noise_open(lua_State *L);
#undef luaL_openlibs
void gdlua_openlibs(lua_State *L) {
    luaL_openlibs(L);
    lua_pushcfunction(L, luaopen_bit); lua_pushstring(L, "bit"); lua_call(L, 1, 0);
    lua_newtable(L); gdn_noise_open(L); gdn_image_open(L); lua_setglobal(L, "gdnoise");   /* runtime/tools/noisebake.lua */
}
