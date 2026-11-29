-- PSP shims for Spectral Slash on LOVE-WrapLua (native PSP backend; OneLua also works, slower).
-- Loaded at the end of main.lua. Canvases are stubs on the wrapper, so the
-- whole game is drawn straight to the 480x272 screen with transforms.

local SW, SH = 480, 272
-- this shim fits the game to the real 480x272 screen itself: no engine virtual screen (conf.lua asks for 960x540)
if love.graphics._setVirtual then love.graphics._setVirtual(nil) end
local FIT = math.min(SW / canvasWidth, SH / canvasHeight)    -- 1.5: 320x180 fills the screen
-- psp.ini next to the EBOOT: pixel_perfect=1 draws the game at exactly 1x (320x180, centred, black border).
-- Select toggles it while playing and saves the choice.
local INI = love._psp and "psp.ini" or (lv1lua.dataloc .. "game/psp.ini")
local function readIni()
    local f = io.open(INI, "r")
    if not f then return false end
    local t = f:read("*a") or ""; f:close()
    return t:match("pixel_perfect%s*=%s*1") ~= nil
end
local pixelPerfect = readIni()
local S, OX, OY
local function setScale()
    S = pixelPerfect and 1 or FIT
    OX = math.floor((SW - canvasWidth * S) / 2)
    OY = math.floor((SH - canvasHeight * S) / 2)
end
setScale()
local function togglePixelPerfect()
    pixelPerfect = not pixelPerfect
    setScale()
    local f = io.open(INI, "w")
    if f then f:write("pixel_perfect=", pixelPerfect and "1" or "0", "\n"); f:close() end
end

windowWidth, windowHeight = SW, SH

-- Particles and parallax stars halve the frame rate; off by default (saved
-- preferences, set in the game's Options menu, still win).
gamePreferences.particlesEnabled = false
gamePreferences.parallaxEnabled = false

-- APIs the wrapper lacks on OneLua that the game calls.
love.mouse = love.mouse or {}
local function nop() end
for _, k in ipairs({ "setVisible", "setGrabbed", "setRelativeMode", "setCursor" }) do
    love.mouse[k] = love.mouse[k] or nop
end
love.mouse.getPosition = love.mouse.getPosition or function() return 0, 0 end
love.mouse.isDown = love.mouse.isDown or function() return false end
love.window = love.window or {}
love.window.getMode = love.window.getMode or function() return SW, SH, {} end
do  -- main.lua derives its fixed step from flags.refreshrate
    local getMode = love.window.getMode
    love.window.getMode = function()
        local w, h, flags = getMode()
        flags = flags or {}
        flags.refreshrate = flags.refreshrate or 60
        return w, h, flags
    end
end
love.window.setMode = love.window.setMode or function() return true end
love.window.getFullscreen = love.window.getFullscreen or function() return true, "desktop" end
love.window.setFullscreen = love.window.setFullscreen or function() return true end

-- Lighting shader is not supported: skip it.
Lighting.sendShader = function() end
Lighting.clearShader = function() end

function love.draw()
    local c = global_pallete.secondary_color
    local w, h = canvasWidth * S, canvasHeight * S
    if pixelPerfect then
        love.graphics.clear(0, 0, 0, 1)
        love.graphics.setColor(c[1], c[2], c[3], 1)
        love.graphics.rectangle("fill", OX, OY, w, h)
    else
        love.graphics.clear(c[1], c[2], c[3], 1)
    end
    -- the camera can overrun the 320x180 view: keep everything inside the game area
    love.graphics.setScissor(OX, OY, w, h)

    love.graphics.push()
    love.graphics.translate(OX, OY)
    -- The camera works in render-resolution units (lowResScale x game pixels).
    love.graphics.scale(S / lowResScale, S / lowResScale)
    Camera.preDraw()
    love.graphics.scale(lowResScale, lowResScale)
    love.graphics.translate(stageCameraOffsetX, stageCameraOffsetY)
    love.graphics.setColor(1, 1, 1, 1)
    GameObjects.draw()
    Camera.postDraw()
    love.graphics.pop()

    love.graphics.push()
    love.graphics.translate(OX, OY)
    love.graphics.scale(S, S)
    love.graphics.setColor(1, 1, 1, 1)
    GameObjects.drawPostCamera()
    if gameState.paused then PauseMenu.draw() end
    love.graphics.pop()
    love.graphics.setScissor()
    love.graphics.setBlendMode('alpha')
end

-- PSP buttons arrive as keys named after an Xbox pad (Cross=a, Circle=b,
-- Square=x, Triangle=y, d-pad=up/down/left/right, Start=start, Select=back).
-- Route them to the game's gamepad bindings instead of its keyboard ones.
local DPAD = { up = "dpup", down = "dpdown", left = "dpleft", right = "dpright" }
local function pad(k) return DPAD[k] or k end
local gamepadpressed = love.gamepadpressed
function love.gamepadpressed(joystick, button)
    if button == "back" then togglePixelPerfect() return end   -- Select: unused by the game
    return gamepadpressed(joystick, button)
end
if not love._psp then   -- OneLua reports buttons as keys; the native backend sends gamepad events itself
    function love.keypressed(key)  love.gamepadpressed(nil, pad(key)) end
    function love.keyreleased(key) love.gamepadreleased(nil, pad(key)) end
end
Input.numJoysticksConnected = math.max(Input.numJoysticksConnected or 0, 1)
Input.controllerType = "PS4"
Input.activelyUsingController = true

-- Stats log: spectral.log next to the EBOOT (game/ on OneLua), one line every 5 s.
local origUpdate, origDraw = love.update, love.draw
local stat = { frames = 0, upd = 0, drw = 0, t0 = nil }
local clock = love.timer.getTime
local function logline(s)
    local f = io.open(love._psp and "spectral.log" or (lv1lua.dataloc .. "game/spectral.log"), "a")
    if f then f:write(s, "\n"); f:close() end
end
logline("--- boot " .. os.date() .. " backend=" .. (love._psp and "native" or "OneLua") .. " draw scale " .. S .. (pixelPerfect and " pixel_perfect" or ""))
love.update = function(dt)
    local t = clock()
    origUpdate(dt)
    stat.upd = stat.upd + (clock() - t)
end
love.draw = function()
    local t = clock()
    origDraw()
    local now = clock()
    stat.drw = stat.drw + (now - t)
    stat.frames = stat.frames + 1
    stat.t0 = stat.t0 or now
    if now - stat.t0 >= 5 then
        local n = stat.frames
        logline(string.format("t=%.0f fps=%.1f update=%.1fms draw=%.1fms mem=%.0fKB level=%s",
            now, n / (now - stat.t0), stat.upd / n * 1000, stat.drw / n * 1000,
            collectgarbage("count"), tostring(gameState.levelIndex)))
        stat.frames, stat.upd, stat.drw, stat.t0 = 0, 0, 0, now
    end
end

-- The game stops the collector in love.load (manual GC on PC); 32 MB cannot
-- afford that, so restart it with a moderate pause.
local origLoad = love.load
love.load = function(...)
    origLoad(...)
    collectgarbage("restart")
    collectgarbage("setpause", 150)
    Input.numJoysticksConnected = math.max(Input.numJoysticksConnected or 0, 1)
    Input.controllerType = "PS4"
    Input.activelyUsingController = true
    if monogram then
        logline(string.format("font check: monogram16 height=%s width(SKIP CARD)=%s (PC LOVE: 13 / 54)",
            tostring(monogram:getHeight()), tostring(monogram:getWidth("SKIP CARD"))))
    end
end
