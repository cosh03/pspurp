/* host stand-in for pspsdk's pspmath.h (patched lmathlib uses vfpu_sinf/cosf under PSP_LUA_FLOAT) */
#include <math.h>
#define vfpu_sinf sinf
#define vfpu_cosf cosf
