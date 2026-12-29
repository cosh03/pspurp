/* host builds of the PSP-patched Lua: the GC timing hook's symbols (lgc.c) */
unsigned psp_gc_us;
#ifdef _WIN32
#include <windows.h>
unsigned int sceKernelGetSystemTimeLow(void) {
    static LARGE_INTEGER f; LARGE_INTEGER c;
    if (!f.QuadPart) QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&c);
    return (unsigned)(c.QuadPart * 1000000ull / (unsigned long long)f.QuadPart);
}
#else
#include <time.h>
unsigned int sceKernelGetSystemTimeLow(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (unsigned)(t.tv_sec * 1000000u + t.tv_nsec / 1000); }
#endif
