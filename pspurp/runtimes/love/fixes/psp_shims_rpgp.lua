-- RPG Pocket: general PSP shims for LÖVE games on the LOVE-WrapLua native backend.
-- Appended to the end of the game's main.lua as  require("psp_shims_rpgp")  so the game's own callbacks exist.
--  1. love.window / love.mouse calls the wrapper lacks, a refresh rate for games that derive their step from it,
--     and love.resize(480, 272) for a game that asked for another window size
--  2. a game that stops the garbage collector (manual GC on PC) gets it back: 32 MB can't afford that
--  3. canvases too big for the PSP's VRAM are drawn straight to the screen, fitted: the common
--     "render to a low-res canvas, then draw it scaled up" pattern fills the 480x272 screen (1.5x for 320x180)
--     or shows every pixel 1:1 (pixel_perfect=1 in psp.ini next to the EBOOT; Select toggles and saves it)
local SW, SH = 480, 272
local lg = love.graphics

-- 1. window / mouse ------------------------------------------------------------------------------
love.window = love.window or {}
local nop = function() end
local getMode = love.window.getMode
love.window.getMode = function()
    local w, h, flags
    if getMode then w, h, flags = getMode() end
    flags = flags or {}
    flags.refreshrate = flags.refreshrate or 60
    flags.fullscreen = true
    return w or SW, h or SH, flags
end
love.window.setMode = love.window.setMode or function() return true end
love.window.updateMode = love.window.updateMode or function() return true end
love.window.getFullscreen = love.window.getFullscreen or function() return true, "desktop" end
love.window.setFullscreen = love.window.setFullscreen or function() return true end
love.window.getDesktopDimensions = love.window.getDesktopDimensions or function() return SW, SH end
love.window.getDPIScale = love.window.getDPIScale or function() return 1 end
love.window.setTitle = love.window.setTitle or nop
love.window.setIcon = love.window.setIcon or function() return true end
love.window.isOpen = love.window.isOpen or function() return true end
love.window.hasFocus = love.window.hasFocus or function() return true end
love.window.isVisible = love.window.isVisible or function() return true end
love.window.showMessageBox = love.window.showMessageBox or function() return 1 end
love.window.toPixels = love.window.toPixels or function(x, y) return x, y end
love.window.fromPixels = love.window.fromPixels or function(x, y) return x, y end
love.mouse = love.mouse or {}
for _, k in ipairs({ "setVisible", "setGrabbed", "setRelativeMode", "setCursor", "setPosition", "setX", "setY" }) do
    love.mouse[k] = love.mouse[k] or nop
end
love.mouse.getPosition = love.mouse.getPosition or function() return -1, -1 end
love.mouse.getX = love.mouse.getX or function() return -1 end
love.mouse.getY = love.mouse.getY or function() return -1 end
love.mouse.isDown = love.mouse.isDown or function() return false end
love.mouse.isVisible = love.mouse.isVisible or function() return false end
love.mouse.isGrabbed = love.mouse.isGrabbed or function() return false end
love.mouse.newCursor = love.mouse.newCursor or function() return {} end
love.mouse.getSystemCursor = love.mouse.getSystemCursor or function() return {} end
-- A game that asks for a window size other than the PSP's (setMode / updateMode, e.g. push.lua's 640x352) gets
-- what a desktop would send when the window ends up another size: love.resize(480, 272) once love.load is done, so
-- resolution libraries recompute their scale for the real screen instead of drawing past its edges. The wrapper
-- records the request in love.window._asked (libraries keep their own reference to setMode, so no wrapping here).
-- On the engine's virtual screen (a fixed window larger than the PSP, scaled to fit) the game's size is the screen
-- it sees, so a request for that size needs no resize.
local function resizeIfAsked()
    local a = love.window._asked
    if a and love.resize then
        love.window._asked = nil
        local cw, ch = lg.getDimensions()
        if a[1] ~= cw or a[2] ~= ch then love.resize(cw, ch) end
    end
end
local load = love.load
love.load = function(...)
    if load then load(...) end
    resizeIfAsked()
end
local update = love.update
love.update = function(...)   -- setMode later (a settings menu): resize before the next frame
    resizeIfAsked()
    if update then return update(...) end
end
love.keyboard = love.keyboard or {}
love.keyboard.setKeyRepeat = love.keyboard.setKeyRepeat or nop
love.keyboard.setTextInput = love.keyboard.setTextInput or nop
love.keyboard.hasTextInput = love.keyboard.hasTextInput or function() return false end

-- 2. garbage collector ---------------------------------------------------------------------------
local rawcollect = collectgarbage
collectgarbage = function(opt, ...)
    if opt == "stop" then
        rawcollect("restart")
        rawcollect("setpause", 150)
        return 0
    end
    return rawcollect(opt, ...)
end
rawcollect("restart")

-- 3. oversized canvases → the screen ---------------------------------------------------------------
local INI = "psp.ini"
local function readIni()
    local f = io.open(INI, "r")
    if not f then return false end
    local t = f:read("*a") or ""
    f:close()
    return t:match("pixel_perfect%s*=%s*1") ~= nil
end
local pixelPerfect = readIni()
local function savePixelPerfect()
    local f = io.open(INI, "w")
    if f then f:write("pixel_perfect=", pixelPerfect and "1" or "0", "\n"); f:close() end
end

local virtual = setmetatable({}, { __mode = "k" })   -- canvas object -> {w, h} for canvases the VRAM can't hold
local newCanvas = lg.newCanvas
lg.newCanvas = function(w, h, ...)
    local c = newCanvas(w, h, ...)
    if type(c) == "table" and rawget(c, "_null") then
        virtual[c] = { w = c.w or (type(w) == "number" and w) or lg.getWidth(), h = c.h or (type(h) == "number" and h) or lg.getHeight() }
    end
    return c
end
local setCanvas, pushed = lg.setCanvas, false
local function unwrap(c)
    if type(c) == "table" and lg._Canvas and getmetatable(c) ~= lg._Canvas then return c[1] end
    return c
end
lg.setCanvas = function(c, ...)
    if pushed then
        lg.pop()
        lg.setScissor()
        pushed = false
    end
    setCanvas(c, ...)
    local v = virtual[unwrap(c)]
    if v then
        local sw, sh = lg.getDimensions()   -- 480x272, or the game's size on the engine's virtual screen
        local s = pixelPerfect and 1 or math.min(sw / v.w, sh / v.h)
        local ox, oy = math.floor((sw - v.w * s) / 2), math.floor((sh - v.h * s) / 2)
        lg.push()
        lg.translate(ox, oy)
        lg.scale(s, s)
        lg.setScissor(ox, oy, math.floor(v.w * s), math.floor(v.h * s))
        pushed = true
    end
end
local draw = lg.draw
lg.draw = function(obj, ...)
    if type(obj) == "table" and virtual[obj] then return end   -- already on the screen
    return draw(obj, ...)
end
local present = lg.present
if present then
    lg.present = function(...)
        if pushed then lg.pop(); lg.setScissor(); pushed = false end
        return present(...)
    end
end

-- Select (gamepad "back") toggles pixel-perfect; the game's own handler still runs.
local gp = love.gamepadpressed
love.gamepadpressed = function(js, button, ...)
    if button == "back" then
        pixelPerfect = not pixelPerfect
        savePixelPerfect()
    end
    if gp then return gp(js, button, ...) end
end
