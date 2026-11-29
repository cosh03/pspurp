-- Minimal Lua 5.1 stand-in for LÖVE's built-in utf8 module (enough for most games)
local utf8 = {}
utf8.charpattern = "[%z\1-\127\194-\244][\128-\191]*"
function utf8.char(...)
  local out = {}
  for i, c in ipairs({...}) do
    if c < 0x80 then out[i] = string.char(c)
    elseif c < 0x800 then out[i] = string.char(0xC0 + math.floor(c / 0x40), 0x80 + c % 0x40)
    elseif c < 0x10000 then out[i] = string.char(0xE0 + math.floor(c / 0x1000), 0x80 + math.floor(c / 0x40) % 0x40, 0x80 + c % 0x40)
    else out[i] = string.char(0xF0 + math.floor(c / 0x40000), 0x80 + math.floor(c / 0x1000) % 0x40, 0x80 + math.floor(c / 0x40) % 0x40, 0x80 + c % 0x40) end
  end
  return table.concat(out)
end
function utf8.codes(s)
  local i = 1
  return function()
    if i > #s then return nil end
    local start = i
    local c = s:byte(i)
    local n = c < 0x80 and 1 or c < 0xE0 and 2 or c < 0xF0 and 3 or 4
    local cp = n == 1 and c or c % (2 ^ (7 - n))
    for k = 1, n - 1 do cp = cp * 64 + (s:byte(i + k) or 0x80) % 64 end
    i = i + n
    return start, cp
  end
end
function utf8.len(s, i, j)
  local n = 0
  for _ in (s:sub(i or 1, j or -1)):gmatch(utf8.charpattern) do n = n + 1 end
  return n
end
function utf8.offset(s, n, i)
  i = i or (n >= 0 and 1 or #s + 1)
  if n > 0 then
    local count = 0
    for p in s:gmatch("()" .. utf8.charpattern) do
      if p >= i then count = count + 1; if count == n then return p end end
    end
    return n == count + 1 and #s + 1 or nil
  end
  local starts = {}
  for p in s:gmatch("()" .. utf8.charpattern) do if p < i then starts[#starts + 1] = p end end
  return starts[#starts + n + 1]
end
function utf8.codepoint(s, i, j)
  local out = {}
  for _, cp in utf8.codes(s:sub(i or 1, j or i or 1)) do out[#out + 1] = cp end
  return unpack(out)
end
return utf8
