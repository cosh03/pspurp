-- Precompile a staged game's Lua (gd/**/*.lua: scripts, scenes, resources, manifest; cs/**/*.lua: C# games) to PSP bytecode, in place:
--   gdlua runtime/tools/mkgamebc.lua <stage dir> [sizet=4] [list file of loose gd/**/*.lua]
-- Rewrites every *.lua entry of <stage>/psp_assets.pak (LPAK v1, importer/gdimport/pak.py) and every loose gd/**/*.lua
-- file. The runtime loads both with loadstring, which takes binary chunks as they are; a binary chunk keeps the chunk
-- name it was compiled with, so scripts get "@<res path>" (G.load_script's name, from the manifest) and everything else
-- "@<path in the game dir>" (G.data_file / boot.lua). Line info is kept (tracebacks and error lines stay the same).
-- Runs on the host gdlua (same float32 Lua 5.1 as the PSP); lbc.lua rewrites size_t for the target.
local stage, st = arg[1], tonumber(arg[2] or "4")
assert(stage, "usage: mkgamebc.lua <stage dir> [sizet=4]")
local resize = dofile((arg[0]:match("^(.*[/\\])") or "./") .. "lbc.lua")
local function rd(p) local f = io.open(p, "rb"); if not f then return nil end local s = f:read("*a"); f:close(); return s end
local function wr(p, s) local f = assert(io.open(p, "wb")); f:write(s); f:close() end
local function u32(n) return string.char(n % 256, math.floor(n / 256) % 256, math.floor(n / 65536) % 256, math.floor(n / 16777216) % 256) end
local function u16(n) return string.char(n % 256, math.floor(n / 256) % 256) end
local function g32(s, p) local a, b, c, d = s:byte(p, p + 3); return a + b * 256 + c * 65536 + d * 16777216 end
local function g16(s, p) local a, b = s:byte(p, p + 1); return a + b * 256 end

-- psp_assets.pak, read and written sequentially: Lua numbers here are float32, exact only up to 2^24, so a pak over 16 MB
-- got wrong member offsets / string.sub positions (Project Kat at drawn-size textures, 21 MB: the manifest read from the
-- middle of a PNG, "unexpected symbol" at boot, 12-20). Offsets are kept as (hi, lo) 16-bit halves; data in file order.
local pakp = stage .. "/psp_assets.pak"
local ents   -- {rel, data} in index order; nil = no pak
do
  local f = io.open(pakp, "rb")
  if f then
    local h = f:read(16) or ""
    assert(h:sub(1, 4) == "LPAK" and g32(h, 5) == 1, "psp_assets.pak: not LPAK v1")
    local n, ib = g32(h, 9), g32(h, 13)
    local idx, p = f:read(ib) or "", 1
    ents = {}
    for i = 1, n do
      local nl = g16(idx, p + 8)
      ents[i] = {idx:sub(p + 10, p + 9 + nl), nil, lo = g16(idx, p), hi = g16(idx, p + 2), len = g32(idx, p + 4)}
      p = p + 10 + nl
    end
    local order = {}
    for i = 1, n do order[i] = ents[i] end
    -- an empty member starts where the next one does: it comes first (table.sort leaves equal offsets in any order)
    table.sort(order, function(a, b)
      if a.hi ~= b.hi then return a.hi < b.hi end
      if a.lo ~= b.lo then return a.lo < b.lo end
      return a.len < b.len
    end)
    local hi, lo = math.floor((16 + ib) / 65536), (16 + ib) % 65536   -- file position
    for _, e in ipairs(order) do
      local gap = (e.hi - hi) * 65536 + (e.lo - lo)
      assert(gap >= 0, "psp_assets.pak: overlapping members at " .. e[1])
      if gap > 0 then f:read(gap) end
      e[2] = e.len > 0 and f:read(e.len) or ""
      assert(#e[2] == e.len, "psp_assets.pak: short member " .. e[1])
      lo = e.lo + e.len; hi = e.hi + math.floor(lo / 65536); lo = lo % 65536
    end
    f:close()
  end
end
local byname = {}
for _, e in ipairs(ents or {}) do byname[e[1]] = e end
local function file(rel) -- pak first (as the runtime), else loose
  if byname[rel] then return byname[rel][2] end
  return rd(stage .. "/" .. rel)
end
-- chunk names: manifest res entries with a script file -> "@res://..." (the manifest itself is plain data)
local names = {}
do
  local src = file("gd/manifest.lua")
  local f = src and src:sub(1, 1) ~= "\27" and loadstring(src)
  local ok, m = pcall(f or error)
  if ok and type(m) == "table" and type(m.res) == "table" then
    for res, e in pairs(m.res) do
      if type(e) == "table" and type(e.f) == "string" and e.f:match("%.gd%.lua$") then
        if names[e.f] and names[e.f] ~= res then names[e.f] = false else names[e.f] = res end   -- false: ambiguous
      end
    end
  end
end
local nbc, nsrc = 0, 0
local function compile(rel, src)
  if src:sub(1, 1) == "\27" then return src end   -- already bytecode
  local name = names[rel]
  if name == false then return src end            -- two res paths share the file: keep the source (name comes from the loader)
  local f, err = loadstring(src, "@" .. (name or rel))
  if not f then io.stderr:write("mkgamebc: keeping source of " .. rel .. ": " .. tostring(err) .. "\n"); nsrc = nsrc + 1; return src end
  nbc = nbc + 1
  return resize(string.dump(f), st)
end
if ents then
  for _, e in ipairs(ents) do if e[1]:match("%.lua$") then e[2] = compile(e[1], e[2]) end end
  local ib = 0
  for _, e in ipairs(ents) do ib = ib + 10 + #e[1] end
  local idx, hi, lo = {}, math.floor((16 + ib) / 65536), (16 + ib) % 65536
  for i, e in ipairs(ents) do
    idx[i] = u16(lo) .. u16(hi) .. u32(#e[2]) .. u16(#e[1]) .. e[1]
    lo = lo + #e[2]; hi = hi + math.floor(lo / 65536); lo = lo % 65536
  end
  local f = assert(io.open(pakp, "wb"))
  f:write("LPAK", u32(1), u32(#ents), u32(ib), table.concat(idx))
  for _, e in ipairs(ents) do f:write(e[2]) end
  f:close()
end
-- loose gd/**/*.lua and C# cs/**/*.lua: from a list file (arg 3, one relative path per line: gdconvert writes it, so no
-- `find` is needed on Windows), else find (test stages: Kat's 3.9 MB of cs/ source compiled on the PSP at every boot)
local fl = arg[3] and assert(io.open(arg[3], "r")) or assert(io.popen('cd "' .. stage .. '" && find gd cs -name "*.lua" -type f 2>/dev/null'))
for rel in fl:lines() do
  rel = rel:gsub("\r$", "")
  local s = rd(stage .. "/" .. rel)
  if s then local b = compile(rel, s); if b ~= s then wr(stage .. "/" .. rel, b) end end
end
fl:close()
print(string.format("mkgamebc: %d chunks compiled, %d kept as source (size_t %d)", nbc, nsrc, st))
