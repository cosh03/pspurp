-- Lua 5.1 binary chunk size_t rewrite (shared by mkrtpak.lua and mkgamebc.lua): return function(chunk, sizet[, nonames]) -> chunk
-- nonames: without the names of local variables and upvalues (12 + 4 bytes each in RAM + the strings; line numbers stay): an error
-- in the engine then says "attempt to index a nil value" with its file:line, not "local 'x'"

local function u32(n) return string.char(n % 256, math.floor(n / 256) % 256, math.floor(n / 65536) % 256, math.floor(n / 16777216) % 256) end
local function u16(n) return string.char(n % 256, math.floor(n / 256) % 256) end

-- Lua 5.1 binary chunk with the host's size_t -> the same chunk with size_t = st bytes (bytes copied, never decoded
-- as numbers: gdlua numbers are float32)
local function resize(s, st, nonames)
  assert(s:sub(1, 4) == "\27Lua" and s:byte(5) == 0x51 and s:byte(6) == 0 and s:byte(7) == 1, "not a little-endian Lua 5.1 chunk")
  local SI, SS, SIN, SN = s:byte(8), s:byte(9), s:byte(10), s:byte(11)
  assert(SI == 4 and SIN == 4, "int/Instruction must be 4 bytes")
  local o = {s:sub(1, 8), string.char(st), s:sub(10, 12)}
  local p = 13
  local function take(n) local r = s:sub(p, p + n - 1); assert(#r == n, "truncated chunk"); p = p + n; return r end
  local function emit(x) o[#o + 1] = x end
  local function int() local r = take(4); local a, b, c, d = r:byte(1, 4); return a + b * 256 + c * 65536 + d * 16777216 end
  local function size()
    local r = take(SS); local a, b, c, d = r:byte(1, 4)
    for i = 5, SS do assert(r:byte(i) == 0, "string over 4 GB?") end
    return a + b * 256 + c * 65536 + d * 16777216
  end
  local function str()
    local n = size(); emit(u32(n)); if st > 4 then emit(string.rep("\0", st - 4)) end
    if n > 0 then emit(take(n)) end
  end
  local function fn()
    str()                                    -- source (empty for nested functions of the same source)
    emit(take(4 + 4 + 4))                    -- linedefined, lastlinedefined, nups/numparams/is_vararg/maxstacksize
    local n = int(); emit(u32(n)); emit(take(4 * n))          -- code
    n = int(); emit(u32(n))                                   -- constants
    for _ = 1, n do
      local t = take(1); emit(t); t = t:byte()
      if t == 1 then emit(take(1)) elseif t == 3 then emit(take(SN)) elseif t == 4 then str() else assert(t == 0, "constant type " .. t) end
    end
    n = int(); emit(u32(n)); for _ = 1, n do fn() end         -- protos
    n = int(); emit(u32(n)); emit(take(4 * n))                -- lineinfo
    local out = o
    if nonames then o = {} end                                -- read over, written as none
    n = int(); emit(u32(n)); for _ = 1, n do str(); emit(take(8)) end   -- locvars: name, startpc, endpc
    n = int(); emit(u32(n)); for _ = 1, n do str() end        -- upvalue names
    if nonames then o = out; emit(u32(0)); emit(u32(0)) end
  end
  fn()
  assert(p == #s + 1, "trailing bytes after the chunk")
  return table.concat(o)
end
return resize
