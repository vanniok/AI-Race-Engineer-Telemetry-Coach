local clock = os.preciseClock or os.clock
local requestId, pendingUntil, nextSend = 0, 0, 0
local connected = false
local endpoint = 'http://127.0.0.1:18740'
local sequence = 0
local status = 'Waiting for local viewer'
local subtitle = ''
local hudText, hudExpiry, hudState = '', 0, 'waiting'
local pitText, pitHudState = '', 'waiting'
local gotVersion, cspVersion = pcall(function() return ac.getPatchVersion() end)

local function offline(message)
  connected, pendingUntil, nextSend = false, 0, clock() + 3
  status, subtitle, hudText, pitText = tostring(message), '', '', ''
end

local function read(car, key)
  local ok, value = pcall(function() return car[key] end)
  if ok and (type(value) == 'boolean' or type(value) == 'string') then return value end
  if ok and (type(value) == 'number' or type(value) == 'cdata') then
    local converted, number = pcall(tonumber, value)
    if converted and number and number == number and math.abs(number) < math.huge then return number end
  end
  return nil
end

-- Count contact starts even when they fall between two telemetry sends.
local vehicleContacts, contactOther = 0, nil
local contactListener
if type(ac.onCarCollision) == 'function' then
  local opened, page = pcall(ac.writeMemoryMappedFile, 'MilyunACWallCollision1', 'uint32_t sequence;')
  local singleCollision = opened and page or nil
  local nextWallLog = 0
  local function publishSingleCollision(car)
    if not car or read(car, 'collidedWith') ~= 0 then return end
    local sim = ac.getSim()
    if read(sim, 'raceSessionType') ~= 1 or read(sim, 'carsCount') ~= 1
        or read(car, 'isInPit') or read(car, 'isInPitlane') or read(car, 'isAIControlled')
        or read(sim, 'isInMainMenu') or read(sim, 'isPaused')
        or read(sim, 'isReplayActive') or read(sim, 'isOnlineRace') then return end
    singleCollision.sequence = (tonumber(singleCollision.sequence) + 1) % 4294967296
    if ac.log and clock() >= nextWallLog then
      nextWallLog = clock() + 1
      ac.log('Milyun single: track collision contact')
    end
  end
  local ok, listener = pcall(ac.onCarCollision, 0, function()
    if not connected and not singleCollision then return end
    local car = ac.getCar(0)
    if singleCollision then pcall(publishSingleCollision, car) end
    if not connected then return end
    local other = car and read(car, 'collidedWith')
    if type(other) == 'number' and other > 0 then
      vehicleContacts, contactOther = vehicleContacts + 1, other
    end
  end)
  if ok then contactListener = listener end
end

-- This optional page is independent of the race radio connection.
local opened, surfacePage = pcall(function()
  return ac.writeMemoryMappedFile('MilyunACSurface1', 'uint32_t sequence; float wetness; float water;')
end)
local surfaceSequence, nextSurface = 0, 0

local function publishSurface(now)
  if not opened or not surfacePage or now < nextSurface then return end
  nextSurface = now + 0.25
  local wetness, water = -1, -1
  local ok, active = pcall(function() return ac.isModuleActive(ac.CSPModuleID.RainFX) end)
  if ok and active then
    local sim = ac.getSim()
    if not read(sim, 'isInMainMenu') and not read(sim, 'isReplayActive') then
      wetness = read(sim, 'rainWetness') or -1
      water = read(sim, 'rainWater') or -1
    end
  end
  surfacePage.sequence = surfaceSequence + 1
  surfacePage.wetness, surfacePage.water = wetness, water
  surfaceSequence = (surfaceSequence + 2) % 4294967296
  surfacePage.sequence = surfaceSequence
end

local function vector(car, key)
  local ok, value = pcall(function() return car[key] end)
  if not ok or not value then return nil end
  local x, y, z = read(value, 'x'), read(value, 'y'), read(value, 'z')
  if x and y and z then return {x, y, z} end
end

local function damage(car)
  local ok, values = pcall(function()
    local result = {}
    for i = 0, 3 do result[i + 1] = tonumber(car.damage[i]) end
    return result
  end)
  return ok and values or nil
end

local function sessionDetails(sim)
  local index = read(sim, 'currentSessionIndex')
  local ok, session = pcall(function() return index and ac.getSession(index) end)
  local trackOK, track = pcall(function() return ac.getTrackFullID() end)
  return {
    index = index, type = read(sim, 'raceSessionType'), flag = read(sim, 'raceFlagType'),
    flag_cause = read(sim, 'raceFlagCause'), started = read(sim, 'isSessionStarted'),
    finished = read(sim, 'isSessionFinished'), to_start_ms = read(sim, 'timeToSessionStart'),
    paused = read(sim, 'isPaused'), menu = read(sim, 'isInMainMenu'),
    replay = read(sim, 'isReplayActive'), online = read(sim, 'isOnlineRace'),
    timed = read(sim, 'isTimedRace'), last_lap_flag = read(sim, 'timeRaceLastLap'),
    total_laps = ok and session and read(session, 'laps') or nil,
    track_m = read(sim, 'trackLengthM'), track_id = trackOK and track or nil,
    pit_limit_kmh = read(sim, 'speedLimitKmh')
  }
end

function script.update(dt)
  local now = clock()
  pcall(publishSurface, now)
  if now < nextSend or now < pendingUntil then return end
  requestId = requestId + 1
  local id = requestId
  if pendingUntil > 0 then offline('Viewer timeout'); return end
  nextSend = now + 0.10
  if not connected and web and type(web.get) == 'function' then
    -- Check for the receiver before sampling any cars (also while the V1 coach is in use).
    pendingUntil = now + 3
    local sent, err = pcall(web.get, endpoint .. '/state', function(e, response)
      if id ~= requestId then return end
      if e or not response or response.status ~= 200 then offline('Waiting for local viewer'); return end
      local ok, state = pcall(function() return JSON.parse(response.body) end)
      if not ok or type(state) ~= 'table' or not state.radio then offline('Waiting for V2 radio'); return end
      connected, pendingUntil = true, 0
    end)
    if not sent then offline(err) end
    return
  end
  local ok, packet = pcall(function()
    local sim = ac.getSim()
    local count = sim.carsCount
    local cars = {}
    for i = 0, count - 1 do
      local car = ac.getCar(i)
      if car then
        local entry = {id = i, speed_kmh = read(car, 'speedKmh'), spline = read(car, 'splinePosition'),
          position_xyz = vector(car, 'position'), look_xyz = vector(car, 'look'),
          side_xyz = vector(car, 'side'), velocity_xyz_ms = vector(car, 'velocity'),
          aabb_size_m = vector(car, 'aabbSize'),
          active = read(car, 'isActive'), race_position = read(car, 'racePosition'),
          lap_count = read(car, 'lapCount'), lap_ms = read(car, 'lapTimeMs'),
          last_lap_ms = read(car, 'previousLapTimeMs'), best_lap_ms = read(car, 'bestLapTimeMs'),
          in_pit = read(car, 'isInPit'), in_pit_lane = read(car, 'isInPitlane'),
          connected = read(car, 'isConnected'), ai = read(car, 'isAIControlled'),
          race_finished = read(car, 'isRaceFinished')}
        if i == 0 then
          local modelOK, model = pcall(ac.getCarID, i)
          entry.car_model = modelOK and model or nil
          entry.throttle = read(car, 'gas')
          entry.brake = read(car, 'brake')
          entry.steer_deg = read(car, 'steer')
          entry.last_lap_valid = read(car, 'isLastLapValid')
          entry.physics = read(car, 'physicsAvailable')
          entry.fuel_l = read(car, 'fuel')
          entry.fuel_per_lap_l = read(car, 'fuelPerLap')
          entry.cuts = read(car, 'lapCutsCount')
          entry.wheels_out = read(car, 'wheelsOutside')
          entry.lap_valid = read(car, 'isLapValid')
          entry.collision_depth = read(car, 'collisionDepth')
          entry.collided_with = read(car, 'collidedWith')
          if contactListener then
            entry.vehicle_contact_count = vehicleContacts
            entry.vehicle_contact_other = contactOther
          end
          entry.damage = damage(car)
          entry.penalty = read(car, 'currentPenaltyType')
        elseif entry.ai and entry.connected and entry.active and read(sim, 'isOnlineRace') == false then
          local nameOK, name = pcall(ac.getDriverName, i)
          local modelOK, model = pcall(ac.getCarID, i)
          entry.driver_name = nameOK and name or nil
          entry.car_model = modelOK and model or nil
          local displayOK, displayName = pcall(ac.getCarName, i, true)
          entry.car_display_name = displayOK and displayName or nil
          entry.last_lap_valid = read(car, 'isLastLapValid')
          entry.wheels_out = read(car, 'wheelsOutside')
          entry.last_lap_cuts = read(car, 'lastLapCutsCount')
          entry.physics = read(car, 'physicsAvailable')
          if entry.physics then
            entry.lap_valid = read(car, 'isLapValid')
            entry.throttle = read(car, 'gas')
            entry.brake = read(car, 'brake')
            entry.steer_deg = read(car, 'steer')
          end
        end
        cars[#cars + 1] = entry
      end
    end
    sequence = sequence + 1
    return JSON.stringify({source = 'csp', schema_version = 3, sequence = sequence,
      car_count = count, cars = cars, sim_ms = read(sim, 'time'), session = sessionDetails(sim),
      probe = {version = '0.5', csp = gotVersion and cspVersion or nil, hud = hudState, pit_hud = pitHudState}})
  end)
  if not ok then offline('Read error: ' .. tostring(packet)); return end
  pendingUntil = now + 3
  local started, err = pcall(function()
    web.post(endpoint .. '/csp', packet, function(e, response)
      if id ~= requestId then return end
      if e or not response or response.status ~= 200 then offline(e or 'Viewer unavailable')
      else
        connected, pendingUntil = true, 0
        status = 'Sent: ' .. tostring(sequence)
        local decoded, state = pcall(function() return JSON.parse(response.body) end)
        subtitle = decoded and type(state) == 'table' and type(state.subtitle) == 'string' and state.subtitle or ''
        hudText = decoded and type(state) == 'table' and type(state.hud_subtitle) == 'string' and state.hud_subtitle or ''
        pitText = decoded and type(state) == 'table' and type(state.pit_hud_subtitle) == 'string' and state.pit_hud_subtitle or ''
        hudExpiry = clock() + 0.8
      end
    end)
  end)
  if not started then offline(err) end
end

local function drawHud(text, keepMenuClear)
  local size = ac.getUI and ac.getUI().windowSize or ui.windowSize()
  local minLeft = keepMenuClear and 160 or 16
  local width = math.min(size.x - minLeft - 16, 960)
  if width < 180 then return false end
  local left, top = math.max(minLeft, (size.x - width) / 2), 16
  local fontSize = 24
  if ui.dwriteDrawTextClipped then
    local height = 20 + ui.measureDWriteText(text, fontSize, width - 36).y
    ui.drawRectFilled(vec2(left, top), vec2(left + width, top + height), rgbm(0.06, 0.06, 0.06, 0.84), 5)
    ui.dwriteDrawTextClipped(text, fontSize, vec2(left + 18, top), vec2(left + width - 18, top + height),
      ui.Alignment.Center, ui.Alignment.Center, true, rgbm(1, 1, 1, 1))
  else
    local textSize = ui.measureDWriteText(text, fontSize)
    fontSize = math.min(fontSize, fontSize * (width - 36) / math.max(textSize.x, 1))
    textSize = ui.measureDWriteText(text, fontSize)
    ui.drawRectFilled(vec2(left, top), vec2(left + width, top + 20 + textSize.y), rgbm(0.06, 0.06, 0.06, 0.84))
    ui.dwriteDrawText(text, fontSize, vec2(left + (width - textSize.x) / 2, top + 10), rgbm(1, 1, 1, 1))
  end
  return true
end

local function renderHud(state, text, expiry, keepMenuClear)
  if state == 'unavailable' or state == 'error' then return state end
  if state == 'waiting' then
    if not (ui and ui.drawRectFilled and ui.measureDWriteText and ui.pushDWriteFont and ui.popDWriteFont
        and (ui.dwriteDrawTextClipped or ui.dwriteDrawText)) then return 'unavailable' end
    state = 'ready'
  end
  if text == '' or clock() >= (expiry or hudExpiry) then return state end
  local pushed = pcall(ui.pushDWriteFont, 'Microsoft YaHei UI')
  if not pushed then return 'error' end
  local ok, drawn = pcall(drawHud, text, keepMenuClear)
  ui.popDWriteFont()
  if not ok then
    if ac.warn then ac.warn(tostring(drawn)) end
    return 'error'
  end
  return drawn and 'drawn' or 'ready', drawn
end

-- Single-driver speech uses local shared memory. It does not start the race radio.
local singlePage, singleAck, nextSingleOpen, nextAckOpen = nil, nil, 0, 0
local singleSequence, singleCaption, singleText = nil, 0, ''
local singleState, singleExpiry, singleMenuClear = 'waiting', 0, false

local function readSingle(now)
  if not singlePage then
    if now < nextSingleOpen or not (ac.readMemoryMappedFile and ffi and ffi.string) then return end
    nextSingleOpen = now + 0.25
    local ok, page = pcall(ac.readMemoryMappedFile, 'MilyunACSubtitle1',
      'uint32_t sequence; uint32_t caption; uint32_t length; uint32_t menuClear; uint8_t text[1024];')
    if ok and page ~= nil then singlePage = page end
    if not singlePage then return end
  end
  local sequence = tonumber(singlePage.sequence)
  if sequence == singleSequence or sequence % 2 ~= 0 then return end
  local caption, length = tonumber(singlePage.caption), tonumber(singlePage.length)
  local menuClear = tonumber(singlePage.menuClear) ~= 0
  local text = singleText
  if caption ~= singleCaption then
    text = caption ~= 0 and length > 0 and length <= 1024 and ffi.string(singlePage.text, length) or ''
  end
  if tonumber(singlePage.sequence) == sequence then
    singleSequence, singleCaption, singleText = sequence, caption, text
    singleExpiry, singleMenuClear = now + 0.8, menuClear
  end
end

local function drawSingle(menu)
  local now = clock()
  readSingle(now)
  if singleText == '' or now >= singleExpiry then return false end
  if not menu and read(ac.getSim(), 'isInMainMenu') then return false end
  local drawn
  singleState, drawn = renderHud(singleState, singleText, singleExpiry, menu or singleMenuClear)
  if drawn then
    if not singleAck and now >= nextAckOpen then
      nextAckOpen = now + 0.25
      local ok, page = pcall(ac.writeMemoryMappedFile, 'MilyunACSubtitleDrawn1', 'uint32_t caption;')
      if ok and page ~= nil then singleAck = page end
    end
    if singleAck then singleAck.caption = singleCaption end
  end
  return drawn
end

function script.raceHud()
  if pitText ~= '' and (pitHudState == 'ready' or pitHudState == 'drawn') and clock() < hudExpiry then return end
  local raceDrawn
  hudState, raceDrawn = renderHud(hudState, hudText)
  if not raceDrawn then drawSingle(false) end
end

-- The regular IN_GAME callback is not called while the garage menu is open.
-- Returning nil lets CSP continue drawing the rest of the game's UI.
if not (ui and ui.onExclusiveHUD) or not pcall(ui.onExclusiveHUD, function(mode)
  if mode == 'menu' then
    local raceDrawn
    pitHudState, raceDrawn = renderHud(pitHudState, pitText)
    if not raceDrawn then drawSingle(true) end
  end
end) then
  pitHudState = 'unavailable'
end

function script.windowMain(dt)
  ui.text('V2 test / schema 3')
  ui.text(status)
  if subtitle ~= '' then ui.textWrapped(subtitle) end
end
