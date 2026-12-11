local type = PSP_RAW_TYPE or type   -- the real type(): the game sees LÖVE objects as "userdata" (boot.lua)
local string = PSP_STRING or string   -- the real string library: the game may replace string.* (boot.lua)
-- Loads the pure-Lua modules the wrapper shares with every backend (love.math, love.data) over the native
-- backend, and keeps the C engine's fast paths where it has one:
--   love.math.random / setRandomSeed   the C library's generator (one call), not the Lua L'Ecuyer in math/random.lua
--   love.data.encode / decode          base64 through native.b64encode / b64decode
--   love.data.compress / decompress    native.deflate / inflate for every format and container (zlib, raw deflate,
--                                      gzip; 'lz4' is raw deflate, like the shared Lua; old EBOOTs: zlib strings only)
-- Everything else (noise, triangulate, bezier, Transform, RandomGenerator, colour helpers, hash, pack, unpack,
-- ByteData, gzip and raw deflate) is the shared Lua. The files sit under LOVE-WrapLua/ next to the EBOOT.

local N = native

lv1lua = lv1lua or {}
lv1lua.mode = lv1lua.mode or "PSPNative"
lv1lua.dataloc = lv1lua.dataloc or ""
lv1lua.screenWidth, lv1lua.screenHeight = 480, 272
dofile(lv1lua.dataloc .. "LOVE-WrapLua/core/loader.lua")
lv1lua.loadOnce("LOVE-WrapLua/core/util.lua")

-- ── love.math ────────────────────────────────────────────────────
local nativeRandom, nativeSeed = math.random, math.randomseed
love.math = {}
lv1lua.load("LOVE-WrapLua/math.lua")
love.math.random, love.math.setRandomSeed = nativeRandom, nativeSeed

-- ── love.data ────────────────────────────────────────────────────
local old = love.data or {}
lv1lua.load("LOVE-WrapLua/data.lua")
local data = love.data
local sharedEncode, sharedDecode = data.encode, data.decode
local sharedCompress, sharedDecompress = data.compress, data.decompress

local function hex(s) return (string.gsub(s, ".", function(c) return string.format(("%02x"), string.byte(c)) end)) end
local function unhex(s) return (string.gsub(s, "%x%x", function(h) return string.char(tonumber(h, 16)) end)) end

-- a Data object (compress / newByteData output) is used by its bytes; a 'data' container gets a ByteData back
local function bytes(raw) if type(raw) == "table" and raw.getString then return raw:getString() end return raw end
local function boxed(containerType, s)
    if containerType == "data" then return data.newByteData(s) end
    return s
end

function data.encode(containerType, format, raw, linelength)
    if (containerType == "string" or containerType == "data") and linelength == nil then
        raw = bytes(raw)
        if type(raw) == "string" then
            if format == "base64" then return boxed(containerType, N.b64encode(raw)) end
            if format == "hex" then return boxed(containerType, hex(raw)) end
        end
    end
    return sharedEncode(containerType, format, raw, linelength)
end

function data.decode(containerType, format, raw)
    if containerType == "string" or containerType == "data" then
        raw = bytes(raw)
        if type(raw) == "string" then
            if format == "base64" then return boxed(containerType, N.b64decode(raw)) end
            if format == "hex" then return boxed(containerType, unhex(raw)) end
        end
    end
    return sharedDecode(containerType, format, raw)
end

-- LÖVE format -> zlib mode. 'lz4' has no encoder here: raw deflate, the same bytes the shared Lua writes, so saves
-- made by either path read back (not byte-compatible with a desktop lz4 save; neither is the shared Lua).
local ZMODE = { zlib = "zlib", deflate = "raw", gzip = "gzip", lz4 = "raw" }

function data.compress(containerType, format, raw, level)
    raw = bytes(raw)
    local mode = ZMODE[format or "zlib"]
    if type(raw) == "string" and (containerType == "string" or containerType == "data") then
        if N.zformats and mode then
            local lv = (type(level) == "number" and level >= 0 and level <= 9) and math.floor(level) or -1
            local out = N.deflate(raw, lv, mode)
            if out then return boxed(containerType, out) end
        elseif mode == "zlib" then
            return boxed(containerType, N.deflate(raw))
        end
    end
    return sharedCompress(containerType, format, raw, level)
end

function data.decompress(containerType, format, raw)
    raw = bytes(raw)
    local mode = ZMODE[format or "zlib"]
    if type(raw) == "string" and (containerType == "string" or containerType == "data") then
        if N.zformats and mode then
            local out = N.inflate(raw, mode)
            -- a gzip save written by the shared Lua is raw deflate (data.lua): read it back too
            if not out and mode == "gzip" then out = N.inflate(raw, "raw") end
            if out then return boxed(containerType, out) end
            error("love.data.decompress: could not decompress the " .. tostring(format or "zlib") .. " data", 2)
        elseif mode == "zlib" then
            return boxed(containerType, N.inflate(raw))
        end
    end
    return sharedDecompress(containerType, format, raw)
end

-- The EBOOT is built with single precision Lua numbers (24 exact bits, the fast build), and sha2.lua needs 53.
-- Until the engine gets its own hash functions, love.data.hash says so instead of failing inside the library.
local EXACT53 = ((2 ^ 52 + 1) - 2 ^ 52) == 1

-- sha2.lua picks its FFI code path when it sees `jit` and a loadable `ffi`. The backend ships an ffi shim for
-- games written for LuaJIT, and that shim has no int64_t, so the hash library is loaded with both hidden and
-- falls back to its pure Lua path. The choice is made once, on load.
local hashLoaded = false
local sharedHash = data.hash
function data.hash(hashFunction, raw)
    if not EXACT53 then
        error("love.data.hash needs 53-bit Lua numbers; this build uses single precision (lua tools/lovepsp.lua build --double)", 2)
    end
    if hashLoaded then return sharedHash(hashFunction, raw) end
    local savedJit, savedLoaded, savedPreload = jit, package.loaded.ffi, package.preload.ffi
    jit, package.loaded.ffi, package.preload.ffi = nil, nil, nil
    local ok, result = pcall(sharedHash, hashFunction, raw)
    jit, package.loaded.ffi, package.preload.ffi = savedJit, savedLoaded, savedPreload
    hashLoaded = true
    if not ok then error(result, 0) end
    return result
end

package.loaded["love.math"] = love.math
package.loaded["love.data"] = love.data
