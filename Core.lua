--[[
    MittenQuest - Core.lua
    Addon object, saved variables, event wiring, step cursor, slash commands.
    Step rules live in Steps.lua; parsing/validation in Parser.lua.

    Modern API only: C_QuestLog.*, C_AddOns.*, C_Map.*, C_TaxiMap.*, C_Item.* —
    no GetQuestLogTitle, no GetSpellInfo, no COMBAT_LOG_EVENT handlers.
]]

local ADDON_NAME, ns = ...

local FG = LibStub("AceAddon-3.0"):NewAddon(ADDON_NAME,
    "AceEvent-3.0", "AceConsole-3.0", "AceTimer-3.0")
ns.FG = FG
_G.MittenQuest = FG -- public handle for guide files and other addons

FG.version = C_AddOns.GetAddOnMetadata(ADDON_NAME, "Version") or "dev"

local HEARTH_SPELLS = { [8690] = true, [556] = true } -- Hearthstone, Astral Recall

---------------------------------------------------------------------------
-- Secret values
-- Midnight-era clients hand addons opaque "secret" values for some unit/position
-- APIs while in combat. Comparing or doing math on one throws, and code that runs
-- every frame or on every kill turns that into a flood of errors. Anything read
-- from the game in a hot path goes through these.
---------------------------------------------------------------------------
function ns.IsSecret(v)
    return issecretvalue ~= nil and v ~= nil and issecretvalue(v) == true
end

-- Player level, falling back to the last readable value while the client hides it.
local lastLevel = 1
function ns.PlayerLevel()
    local level = UnitLevel("player")
    if level == nil or ns.IsSecret(level) then
        return lastLevel
    end
    lastLevel = level
    return level
end

-- The guide covers 1-60. At max level the whole addon goes quiet (window, arrow, pins,
-- waypoints, quest automation) since there's nothing left to route.
ns.MAX_LEVEL = 60

function ns.AtMaxLevel()
    return ns.PlayerLevel() >= ns.MAX_LEVEL
end

---------------------------------------------------------------------------
-- Saved variables
---------------------------------------------------------------------------
local defaults = {
    profile = {
        frame = {
            point = "RIGHT", relPoint = "RIGHT", x = -60, y = 80,
            width = 320, height = 280,
            scale = 1.0, alpha = 0.80,
            locked = false, shown = true, minimized = false,
        },
        visibleSteps  = 6,
        fadeCompleted = true,
        skipGrey      = true,   -- auto-skip quests that are grey for your level
        autoWaypoint  = true,   -- also place a map pin (TomTom / built-in) for each step
        nearestFirst  = true,   -- arrow follows the nearest upcoming step you can do now
        routeNote     = true,   -- banner on quest windows: is this quest on my route?
        auto = {                -- quest automation (hold Shift to do it by hand)
            accept = true,      -- pick up quests on your route (never side quests)
            turnin = true,      -- hand in completed quests (stops at a reward choice)
            shared = true,      -- accept party-shared quests and join escorts
        },
        arrivalYards  = 10,
        pace = { show = true },   -- "On pace / behind" and grind warnings
        arrow = {
            enabled = true, locked = false, scale = 1.0,
            point = "TOP", relPoint = "TOP", x = 0, y = -120,
        },
        pins = {
            enabled = true,
            worldMap = true,
            minimap = true,
            showUnavailable = true, -- greyed pins for quests blocked by level/prereq
            showLowLevel = false,   -- hide trivial (grey) quests (Steps:TrivialGap decides)
            paths = true,           -- dotted walking routes of givers that patrol
            flightPoints = true,    -- your faction's flight masters on the world map
            zoneLevels = true,      -- zone level ranges at the top of the world map
        },
    },
    char = {
        activeGuide = nil,
        progress = {},  -- [guideName] = { index = n, done = { [stepIndex] = true } }
        knownFP = {},   -- [normalized taxi node name] = true (learned from taxi map)
        paceStart = {}, -- [guideName] = expected level carried in from the guide before (Pace:CarryInto)
    },
    global = {
        -- Quest givers / turn-in NPCs recorded while playing (shared by all characters).
        learnedQuests = {},   -- [questID] = { name, level, map, x, y, giver }
        learnedTurnins = {},  -- [questID] = { map, x, y, npc }
        -- Route quests whose giver didn't offer them when you talked to them (moved or
        -- removed in Forever): [questID] = { npc, level, map, x, y, guide, t }
        notOffered = {},
    },
}

---------------------------------------------------------------------------
-- Guide registry (guide files call MittenQuest:RegisterGuide at load time)
---------------------------------------------------------------------------
FG.guides, FG.guideOrder = {}, {}
FG.questNames = {} -- questID -> name, harvested from guide text (fallback for uncached titles)

function FG:RegisterGuide(name, rawText, meta)
    if self.guides[name] then return end
    self.guides[name] = { name = name, raw = rawText, meta = meta or {} }
    table.insert(self.guideOrder, name)
end

-- Parse lazily and keep only steps that apply to this character.
function FG:GetGuide(name)
    local g = self.guides[name]
    if g and not g.steps then
        local all, header, warnings = ns.Parser:Parse(g.raw, name)
        g.allSteps, g.header, g.warnings = all, header, warnings
        g.steps = {}
        for _, step in ipairs(all) do
            if step.questID and step.text and step.text ~= "" then
                self.questNames[step.questID] = self.questNames[step.questID] or step.text
            end
            if ns.Steps:Applies(step) then g.steps[#g.steps + 1] = step end
        end
    end
    return g
end

function FG:GetActiveGuide()
    local name = self.db.char.activeGuide
    return name and self:GetGuide(name)
end

---------------------------------------------------------------------------
-- Lifecycle
---------------------------------------------------------------------------
function FG:OnInitialize()
    self.db = LibStub("AceDB-3.0"):New("MittenQuestDB", defaults, true)
    self:RegisterChatCommand("mq", "HandleSlash")
    self:RegisterChatCommand("mittenquest", "HandleSlash")
end

-- Early test builds were called ForeverGuide. With both installed you get two windows and
-- two arrows following separate progress, so offer to turn the old one off.
local OLD_COPIES = { "ForeverGuide" }

function FG:CheckOldCopies()
    if not (C_AddOns and C_AddOns.IsAddOnLoaded) then return end
    local found = {}
    for _, name in ipairs(OLD_COPIES) do
        if C_AddOns.IsAddOnLoaded(name) then found[#found + 1] = name end
    end
    if #found == 0 then return end
    StaticPopupDialogs.MITTENQUEST_OLD_COPY = {
        text = "An old test version of this guide (" .. table.concat(found, ", ") .. ") is also running, "
            .. "so you see two guide windows and two arrows.\n\nTurn it off and reload now?",
        button1 = "Turn off & reload",
        button2 = "Not now",
        OnAccept = function()
            for _, name in ipairs(found) do C_AddOns.DisableAddOn(name) end
            if C_UI and C_UI.Reload then C_UI.Reload() else ReloadUI() end
        end,
        timeout = 0, whileDead = true, hideOnEscape = true, preferredIndex = 3,
    }
    StaticPopup_Show("MITTENQUEST_OLD_COPY")
end

function FG:OnEnable()
    self:CheckOldCopies()
    -- Max level: start nothing. The slash command and compartment button just say why.
    if ns.AtMaxLevel() then
        ns.dormant = true
        return
    end
    -- Quest flow
    self:RegisterEvent("PLAYER_ENTERING_WORLD")
    self:RegisterEvent("QUEST_ACCEPTED")
    self:RegisterEvent("QUEST_TURNED_IN")
    self:RegisterEvent("QUEST_REMOVED", "OnQuestListChanged")
    self:RegisterEvent("QUEST_LOG_UPDATE", "RequestAdvance")
    -- Drops / leveling
    self:RegisterEvent("BAG_UPDATE_DELAYED", "RequestAdvance")
    self:RegisterEvent("PLAYER_LEVEL_UP", "OnQuestListChanged")
    -- Travel / pathing
    self:RegisterEvent("TAXIMAP_OPENED")
    self:RegisterEvent("PLAYER_CONTROL_LOST")
    self:RegisterEvent("PLAYER_CONTROL_GAINED")
    -- Making an inn your home completes the "set hearth" step even if the guide's town
    -- name differs from the game's inn name.
    self:RegisterEvent("TRAINER_SHOW", function() self:CompleteCurrent("TRAIN") end)
    self:RegisterEvent("HEARTHSTONE_BOUND", function()
        self:CompleteCurrent("SETHEARTH")
        self:RequestAdvance()
    end)
    self:RegisterEvent("UNIT_SPELLCAST_SUCCEEDED")
    -- Map pins
    self:RegisterEvent("ZONE_CHANGED_NEW_AREA", function() ns.QuestPins:OnZoneChanged() end)
    -- Registering an event the client doesn't know is an error, so check first.
    if C_EventUtils and C_EventUtils.IsEventValid and C_EventUtils.IsEventValid("QUESTLINE_UPDATE") then
        self:RegisterEvent("QUESTLINE_UPDATE", function() ns.QuestPins:OnQuestLinesUpdated() end)
    end

    -- Each module starts independently so one failure can't take the others down,
    -- and failures are reported in chat even with Lua errors hidden.
    self:SafeInit("window", function() ns.Frame:Create(self.db.profile.frame) end)
    self:SafeInit("arrow", function() ns.Arrow:Create() end)
    self:SafeInit("map pins", function() ns.QuestPins:Enable() end)
    self:SafeInit("map extras", function() ns.MapLayers:Enable() end)
    self:SafeInit("pace", function() ns.Pace:Enable() end)  -- also refreshes the window on XP gain
    self:SafeInit("route check", function() ns.RouteCheck:Init() end)
    self:SafeInit("auto quest", function() ns.AutoQuest:Init() end)
end

-- Hit max level mid-session: tear down everything that's showing and stop listening.
-- Saved settings (window shown, arrow enabled, pins) are left alone so an alt still gets them.
function FG:GoDormant()
    if ns.dormant then
        return
    end
    ns.dormant = true
    self:UnregisterAllEvents()
    self:CancelAllTimers()
    self:SafeInit("shutdown: waypoints", function() ns.Navigation:Clear() end)
    self:SafeInit("shutdown: window", function() if ns.Frame.f then ns.Frame.f:Hide() end end)
    self:SafeInit("shutdown: arrow", function() if ns.Arrow.f then ns.Arrow.f:Hide() end end)
    self:SafeInit("shutdown: map pins", function() ns.QuestPins:Refresh() end)
    self:SafeInit("shutdown: map extras", function() ns.MapLayers:Refresh() end)
    self:Print(("Level %d, congrats! The leveling guide is done, so MittenQuest has turned itself off.")
        :format(ns.PlayerLevel()))
end

function FG:SafeInit(name, fn)
    local ok, err = pcall(fn)
    if not ok then
        self:Print(("|cffff5555%s failed to start:|r %s"):format(name, tostring(err)))
    end
end

---------------------------------------------------------------------------
-- Step state
--
-- Completion is DERIVED from the game every pass, never stored as a one-way flag:
--   * Quest/state steps (accept, complete, turn in, flight path, level, dungeon)
--     are done exactly when the game says so. Abandon a quest and its accept
--     step un-completes; the cursor moves back on its own.
--   * Movement steps (go to, fly, hearth, set hearth) can't be read back from the
--     game, so they count as done when you arrived/landed/cast while they were
--     current ("arrived"), OR when the next quest step after them is already done
--     (you clearly got there). They un-complete with that quest step too.
--   * A manual skip (checkbox / /mq next) overrides any step and is reversible.
-- The current step is simply the first step that isn't done.
---------------------------------------------------------------------------
-- TRAIN is optional by nature: it completes when you open your trainer, and counts as done
-- once you move on to the next quest step.
local MOVEMENT = { GOTO = true, FLY = true, HEARTH = true, SETHEARTH = true, TRAIN = true }
FG.MOVEMENT = MOVEMENT

function FG:GetProgress(guideName)
    guideName = guideName or self.db.char.activeGuide
    if not guideName then return nil end
    local p = self.db.char.progress[guideName]
    if not p or not p.arrived then
        -- (older saves stored one-way "done" flags; those are discarded)
        p = { index = 1, arrived = {}, skip = {} }
        self.db.char.progress[guideName] = p
    end
    p.done = p.done or {}
    p.undo = p.undo or {} -- stack of { indices = {...}, label = "..." } skip actions
    p.force = p.force or {} -- [index] = true: do this step even though it's grey
    return p
end

function FG:GetActiveSteps()
    local g = self:GetActiveGuide()
    return g and g.steps, self:GetProgress()
end

function FG:GetCurrentStep()
    local steps, p = self:GetActiveSteps()
    return steps and steps[p.index], p and p.index
end

function FG:ChooseGuide(name)
    self.db.char.guidePinned = true -- picked by hand: don't auto-switch away
    -- A finished guide picked by hand stays open (to review it, un-skip steps or start it
    -- over) instead of chaining straight on to its #next. Cleared once it has a step to do.
    self.viewFinished = name
    self:LoadGuide(name)
end

function FG:LoadGuide(name)
    if not self.guides[name] then
        self:Print(("Unknown guide: %s"):format(tostring(name)))
        return
    end
    self.db.char.activeGuide = name
    if ns.RouteCheck then ns.RouteCheck:Invalidate() end
    local g = self:GetGuide(name)
    if #g.warnings > 0 then
        self:Print(("%d parse warning(s) in '%s' - /mq check"):format(#g.warnings, name))
    end
    self:Advance(true)
    ns.QuestPins:RequestRefresh() -- route highlighting follows the active guide
end

-- Why a step counts as done: "game", "arrived", "implied", "skipped" or nil.
function FG:Evaluate(steps, p)
    local reason = {}
    local guide = self:GetActiveGuide()
    local S = ns.Steps
    local passed = S:ChainPassed(guide)
    local taken = S:ExclusiveTaken(guide)
    local missing = S:NotOffered(guide, self.db.global.notOffered)
    local skipGrey = self.db.profile.skipGrey
    local held = S:HeldRuns(steps, p.force)
    local nextQuestDone = false
    for i = #steps, 1, -1 do
        local s = steps[i]
        local r
        if p.skip[i] then
            r = "skipped"
        elseif MOVEMENT[s.type] then
            if s.type == "SETHEARTH" and S:IsSatisfied(s) then r = "game"
            elseif p.arrived[i] then r = "arrived"
            elseif nextQuestDone then r = "implied" end
        elseif S:IsSatisfied(s) then
            r = "game"
        elseif (s.type == "COMPLETE" or s.type == "TURNIN") and s.questID
            and not C_QuestLog.GetLogIndexForQuestID(s.questID) then
            -- You don't have this quest (picked up in an earlier guide you skipped, or
            -- abandoned). Nothing to do here; if its pick-up step is earlier and undone,
            -- the cursor stops there first anyway.
            r = "notinlog"
        elseif s.type == "DUNGEON" and s.quests and #s.quests > 0 and not S:CarriesAny(s.quests) then
            -- None of this run's quests are in your log (skipped or never picked up): the
            -- arrow mustn't send you into the dungeon for them.
            r = "notinlog"
        elseif held[i] then
            -- A dungeon run (or a step of it) planned for well above your level: you're
            -- behind the route's pace. It comes back once you've caught up.
            r = "underleveled"
        elseif s.questID and taken[s.questID] then
            r = "exclusive"  -- you took the other version / the other choice of this quest
        elseif s.questID and missing[s.questID] then
            r = "notoffered" -- its giver didn't offer it when you talked to them
        elseif s.questID and passed[s.questID] then
            r = "chain"      -- a later quest in its chain is already started/done
        elseif skipGrey and not p.force[i] and S:IsOutleveled(s, guide) then
            r = "outleveled" -- never started and now grey for your level
        end
        reason[i] = r
        if not MOVEMENT[s.type] then nextQuestDone = (r ~= nil) end
    end
    return reason
end

-- Recompute every step's state and move the cursor (forward or back).
function FG:Advance(forceWaypoint)
    local steps, p = self:GetActiveSteps()
    if not steps then
        ns.Frame:Update()
        return ns.Navigation:SetFromStep(nil)
    end

    local before = p.done or {}
    p.done = self:Evaluate(steps, p)

    -- Pace log: record steps that just completed through play. The first evaluation of a
    -- guide in each session only sets the baseline, so steps already done when you log
    -- in (or when a guide loads) aren't recorded at your current level.
    local gname = self.db.char.activeGuide
    self.paceBaseline = self.paceBaseline or {}
    local tracking = self.paceBaseline[gname]
    if tracking then
        local newly = {}
        for idx, why in pairs(p.done) do
            if why and not before[idx] then newly[#newly + 1] = idx end
        end
        if #newly > 0 then
            table.sort(newly)
            ns.Pace:RecordSteps(gname, steps, newly, p.done)
        end
    else
        self.paceBaseline[gname] = true
    end

    -- Say when a dungeon run is held back for your level, and when it comes back.
    for idx, s in ipairs(steps) do
        if s.type == "DUNGEON" and s.minLevel then
            local now, was = p.done[idx] == "underleveled", before[idx] == "underleveled"
            if now and not was then
                self:Print(("Holding %s for now: it's planned for level %d and you're %d. The guide comes back to it once you catch up (click it to go anyway).")
                    :format(s.text or "the dungeon", s.minLevel, ns.PlayerLevel()))
            elseif was and not now and not p.done[idx] then
                self:Print(("%s is back on: you're level %d now."):format(s.text or "The dungeon", ns.PlayerLevel()))
            end
        end
    end

    local i = 1
    while steps[i] and p.done[i] do i = i + 1 end

    local changed = (p.index ~= i)
    if tracking then self:ReportJump(steps, before, p.index, i) end
    p.index = i

    -- Chain into the next guide when this one is finished.
    local g = self:GetActiveGuide()
    if steps[i] and self.viewFinished == gname then
        self.viewFinished = nil -- unfinished again: finishing it chains on as usual
    end
    if not steps[i] and self.viewFinished ~= gname and g.header.next and self.guides[g.header.next] then
        self:Print("Guide complete - loading " .. g.header.next)
        ns.Pace:CarryInto(g.header.next)
        return self:LoadGuide(g.header.next)
    end

    ns.Frame:Update()
    if changed or forceWaypoint then
        ns.Navigation:SetFromStep(steps[i])
    end
end

-- The cursor stops at the first step not done, so a block further on that was already done
-- (on an older route that ran in a different order, or quests you picked up elsewhere) is
-- passed in one leap once you finish the step before it. Say so, or it looks like the guide
-- lost your place.
local JUMP_NOTICE = 3   -- at least this many already-done steps passed at once

function FG:ReportJump(steps, before, from, to)
    if not from or to <= from + 1 then return end
    local count, places, seen = 0, {}, {}
    for idx = from + 1, to - 1 do
        if before[idx] then
            count = count + 1
            local place = steps[idx] and steps[idx].place
            if place and not seen[place] and #places < 3 then
                seen[place] = true
                places[#places + 1] = place
            end
        end
    end
    if count < JUMP_NOTICE then return end
    local where = #places > 0 and (" (" .. table.concat(places, ", ") .. ")") or ""
    self:Print(("Moved ahead past %d steps you already did earlier or don't need%s."):format(count, where))
end

-- Several events fire in bursts (bags, quest log); coalesce into one pass.
function FG:RequestAdvance()
    if self.advanceTimer then return end
    self.advanceTimer = self:ScheduleTimer(function()
        self.advanceTimer = nil
        self:Advance()
    end, 0.3)
end

function FG:RequestRefresh()
    ns.Frame:Update()
end

-- Movement steps: the game event happened while this step was current.
function FG:CompleteCurrent(stepType)
    local step, index = self:GetCurrentStep()
    if step and step.type == stepType then
        self:GetProgress().arrived[index] = true
        self:Advance()
    end
end

---------------------------------------------------------------------------
-- Skipping (buttons, checkbox, right-click menu) with an undo history
---------------------------------------------------------------------------
local function StepLabel(step)
    return step and (step.text ~= "" and step.text or step.type) or "?"
end

-- Skip a set of steps as ONE undoable action.
function FG:SkipSteps(indices, label)
    local _, p = self:GetActiveSteps()
    if not p then return end
    local newly = {}
    for _, i in ipairs(indices) do
        if not p.done[i] and not p.skip[i] then
            p.skip[i] = true
            newly[#newly + 1] = i
        end
    end
    if #newly == 0 then return end
    table.insert(p.undo, { indices = newly, label = label })
    while #p.undo > 50 do table.remove(p.undo, 1) end
    self:Advance(true)   -- re-aim the arrow now, even when the cursor didn't move
end

-- Where the next undo comes from. Normally the active guide's own history. When that's
-- empty, the guide that chains into this one: a skip that finished it auto-loaded this
-- guide, and its history stayed behind. Returns progress, guide name (nil = active guide).
function FG:UndoSource()
    local _, p = self:GetActiveSteps()
    if not p then return nil end
    if p.undo[#p.undo] then return p, nil end
    local active = self.db.char.activeGuide
    -- Only guides with saved undo history; GetGuide parses lazily, so don't touch the rest.
    for name, prev in pairs(self.db.char.progress) do
        if name ~= active and self.guides[name] and prev.undo and prev.undo[#prev.undo] then
            local header = self:GetGuide(name).header
            if header and header.next == active then return prev, name end
        end
    end
    return nil
end

function FG:CanUndo()
    local p, guideName = self:UndoSource()
    local last = p and p.undo[#p.undo]
    if not last then return nil end
    if guideName then
        return { indices = last.indices, label = ("%s (back to %s)"):format(last.label, guideName) }
    end
    return last
end

function FG:UndoSkip()
    local p, guideName = self:UndoSource()
    local action = p and table.remove(p.undo)
    if not action then return end
    for _, i in ipairs(action.indices) do p.skip[i] = nil end
    if guideName then
        -- The un-skipped step makes that guide unfinished again, so it stays loaded.
        self:Print("Undo - back to " .. guideName)
        return self:LoadGuide(guideName)
    end
    self:Advance(true)
end

-- Forget a step in any undo entries (it was un-skipped some other way).
local function DropFromUndo(p, index)
    for a = #p.undo, 1, -1 do
        local list = p.undo[a].indices
        for k = #list, 1, -1 do if list[k] == index then table.remove(list, k) end end
        if #list == 0 then table.remove(p.undo, a) end
    end
end

-- The step the skip buttons act on: the one the arrow is pointing at. That's usually the
-- current step, but the arrow can pick a nearer upcoming step ("nearest step first"), and
-- skipping the current step then left the arrow on the quest you wanted gone.
function FG:GetTargetStep()
    local step, index = self:GetCurrentStep()
    local nav = ns.Navigation
    local picked = nav and nav.pickStep
    if picked and picked ~= step then
        local steps, p = self:GetActiveSteps()
        for i, s in ipairs(steps or {}) do
            if s == picked then
                if not p.done[i] then return picked, i end
                break
            end
        end
    end
    return step, index
end

function FG:SkipCurrentStep()
    local step, index = self:GetTargetStep()
    if step then self:SkipSteps({ index }, "step: " .. StepLabel(step)) end
end

-- All steps (any type) belonging to a quest.
function FG:QuestStepIndices(questID)
    local steps = self:GetActiveSteps()
    local out = {}
    for i, s in ipairs(steps or {}) do
        if s.questID == questID then out[#out + 1] = i end
    end
    return out
end

-- Quests later in the guide that need questID (directly or through a chain).
function FG:DependentQuests(questID)
    local steps = self:GetActiveSteps()
    local blocked, order = { [questID] = true }, {}
    local changed = true
    while changed do
        changed = false
        for _, s in ipairs(steps or {}) do
            if s.type == "ACCEPT" and s.questID and not blocked[s.questID] then
                for _, pre in ipairs(s.pre or {}) do
                    if blocked[pre] then
                        blocked[s.questID] = true
                        order[#order + 1] = s.questID
                        changed = true
                        break
                    end
                end
            end
        end
    end
    return order
end

function FG:SkipQuests(questIDs, label)
    local indices = {}
    for _, q in ipairs(questIDs) do
        for _, i in ipairs(self:QuestStepIndices(q)) do indices[#indices + 1] = i end
    end
    self:SkipSteps(indices, label)
end

-- Skip a whole quest; if other quests depend on it, ask whether to skip them too.
function FG:RequestSkipQuest(questID)
    if not questID then return end
    local name = ns.Steps:QuestName(questID)
    local deps = self:DependentQuests(questID)
    if #deps == 0 then
        return self:SkipQuests({ questID }, "quest: " .. name)
    end
    local depNames = {}
    for _, q in ipairs(deps) do depNames[#depNames + 1] = ns.Steps:QuestName(q) end
    StaticPopupDialogs.MITTENQUEST_SKIP_QUEST = {
        text = "Skip \"%s\"?\n\nThese later quests need it and can't be done without it:\n%s",
        -- Escape/Cancel must never skip anything, so "only this quest" is the alt button.
        button1 = "Skip all",
        button2 = CANCEL,
        button3 = "Only this quest",
        OnAccept = function()
            local all = { questID }
            for _, q in ipairs(deps) do all[#all + 1] = q end
            self:SkipQuests(all, ("quest: %s (+%d dependent)"):format(name, #deps))
        end,
        OnAlt = function()
            self:SkipQuests({ questID }, "quest: " .. name)
        end,
        timeout = 0, whileDead = true, hideOnEscape = true,
    }
    StaticPopup_Show("MITTENQUEST_SKIP_QUEST", name, table.concat(depNames, "\n"))
end

-- Checkbox: skip / un-skip / undo arrival. Game-completed steps can't be toggled
-- (they'd just re-complete) - undo those in game, e.g. by abandoning the quest.
function FG:ToggleStep(index)
    local steps, p = self:GetActiveSteps()
    if not steps or not steps[index] then return end
    local why = p.done[index]
    if why == "game" then
        self:Print("That step is done in-game; undo it in-game (e.g. abandon the quest).")
        ns.Frame:Update()
    elseif why == "implied" or why == "chain" then
        self:Print("That step counts as done because you're already past it in the quest chain.")
        ns.Frame:Update()
    elseif why == "exclusive" then
        self:Print("That step counts as done because you have the other version of this quest (or took the other choice).")
        ns.Frame:Update()
    elseif why == "notoffered" then
        -- Bring it back: forget the record for this quest (and what its follow-ups hang on).
        -- Clear the quest's own record and any on the chain before it (A -> B -> C: clicking
        -- C when A wasn't offered).
        local rec = self.db.global.notOffered
        local preOf = {}
        for _, s in ipairs(steps) do
            if s.type == "ACCEPT" and s.questID then preOf[s.questID] = s.pre end
        end
        local todo, seen = { steps[index].questID }, {}
        while #todo > 0 do
            local q = table.remove(todo)
            if q and not seen[q] then
                seen[q] = true
                rec[q] = nil
                for _, p in ipairs(preOf[q] or {}) do todo[#todo + 1] = p end
            end
        end
        self:Advance(true)
    elseif why == "outleveled" or (why == "underleveled" and steps[index].type == "DUNGEON") then
        p.force[index] = true          -- do it anyway; click again to go back to skipping
        self:Advance(true)
    elseif p.force[index] then
        p.force[index] = nil
        self:Advance(true)
    elseif why == "skipped" or why == "arrived" then
        p.skip[index], p.arrived[index] = nil, nil
        DropFromUndo(p, index)
        self:Advance(true)
    else
        self:SkipSteps({ index }, "step: " .. StepLabel(steps[index]))
    end
end

-- Quest events just trigger a re-evaluation; state comes from the quest log.
function FG:MarkQuest()
    self:Advance()
end

---------------------------------------------------------------------------
-- Events
---------------------------------------------------------------------------
function FG:PLAYER_ENTERING_WORLD(_, isInitialLogin, isReloadingUi)
    self:CheckGuideFit()
    -- Quest log data may not be ready immediately after load.
    self:ScheduleTimer("Advance", (isInitialLogin or isReloadingUi) and 1.0 or 0.2, true)
    ns.QuestPins:OnZoneChanged()
end

function FG:QUEST_ACCEPTED(_, questID)
    -- Offered after all (another giver, or the wrong call earlier): forget the record.
    if questID and self.db.global.notOffered[questID] then
        self.db.global.notOffered[questID] = nil
    end
    self:MarkQuest(questID, "ACCEPT")
    ns.QuestPins:RequestRefresh()
end

function FG:QUEST_TURNED_IN(_, questID, xpReward)
    ns.Pace:OnQuestTurnedIn(xpReward)
    self:MarkQuest(questID, "TURNIN")
    ns.QuestPins:RequestRefresh()
end

-- Abandons and level-ups change both the step cursor and which pins are available.
function FG:OnQuestListChanged(event)
    if event == "PLAYER_LEVEL_UP" then
        -- UnitLevel updates a moment after the event fires.
        self:ScheduleTimer(function()
            if ns.AtMaxLevel() then
                self:GoDormant()
                return
            end
            self:CheckGuideFit()
            self:Advance()
        end, 0.5)
    end
    self:RequestAdvance()
    ns.QuestPins:RequestRefresh()
end

-- Record every flight path the character knows whenever a flight master is opened.
function FG:TAXIMAP_OPENED()
    local mapID = GetTaxiMapID and GetTaxiMapID()
    local nodes = mapID and C_TaxiMap.GetAllTaxiNodes(mapID) or {}
    for _, node in ipairs(nodes) do
        if node.state == Enum.FlightPathState.Current or node.state == Enum.FlightPathState.Reachable then
            ns.Steps:RecordFlightNode(node.name)
        end
    end
    -- Talking to the flight master the guide sent you to counts as learning that path,
    -- even if the guide's town name doesn't exactly match the game's node name.
    local step = self:GetCurrentStep()
    if step and step.type == "GETFP" and step.node then
        ns.Steps:RecordFlightNode(step.node)
    end
    self:Advance()
end

-- Flight completion: control is lost on takeoff and regained on landing.
function FG:PLAYER_CONTROL_LOST()
    self:ScheduleTimer(function() if UnitOnTaxi("player") then self.onTaxi = true end end, 0.5)
end

function FG:PLAYER_CONTROL_GAINED()
    if self.onTaxi then
        self.onTaxi = false
        self:CompleteCurrent("FLY")
    end
end

function FG:UNIT_SPELLCAST_SUCCEEDED(_, unit, _, spellID)
    -- Midnight-era APIs can return secret values; never compare those.
    if ns.IsSecret(unit) or ns.IsSecret(spellID) then
        return
    end
    if unit ~= "player" then
        return
    end
    if HEARTH_SPELLS[spellID] then self:CompleteCurrent("HEARTH") end
end

---------------------------------------------------------------------------
-- Slash commands
---------------------------------------------------------------------------
local HELP = {
    "|cff33ccff/mq|r show | hide | toggle",
    "|cff33ccff/mq|r lock | unlock | reset",
    "|cff33ccff/mq|r skip | back        - skip the step the arrow points at / undo the last skip",
    "|cff33ccff/mq|r notoffered [clear] - quests a giver didn't offer you (skipped by the guide)",
    "|cff33ccff/mq|r unskip             - clear all manual skips",
    "|cff33ccff/mq|r restart            - start this guide over (skips and arrivals)",
    "|cff33ccff/mq|r debug              - print step/arrow state (for bug reports)",
    "|cff33ccff/mq|r list               - list registered guides",
    "|cff33ccff/mq|r load <guide name>  - switch guide",
    "|cff33ccff/mq|r arrow              - toggle the direction arrow",
    "|cff33ccff/mq|r pins | minimap | lowlevel - toggle quest pins / minimap pins / trivial quests",
    "|cff33ccff/mq|r check              - validate route (prereqs, flight paths, dungeons, drops)",
}

-- /mq notoffered: list the quests the guide skips because their giver didn't offer them
-- (send these in a bug report: they become route corrections), or "clear" to forget them.
function FG:NotOfferedCommand(arg)
    local rec = self.db.global.notOffered
    if arg and arg:lower() == "clear" then
        wipe(rec)
        self:Print("Forgot every quest recorded as not offered.")
        return self:Advance(true)
    end
    local ids = {}
    for q in pairs(rec) do ids[#ids + 1] = q end
    table.sort(ids)
    if #ids == 0 then return self:Print("No quests recorded as not offered.") end
    for _, q in ipairs(ids) do
        local r = rec[q]
        self:Print(("%d %s - %s didn't offer it at level %s (%s %.1f, %.1f)"):format(
            q, ns.Steps:QuestName(q), tostring(r.npc), tostring(r.level),
            tostring(r.map), r.x or 0, r.y or 0))
    end
end

function FG:HandleSlash(input)
    if ns.dormant then
        self:Print(("MittenQuest is off at level %d; the leveling guide ends there."):format(ns.MAX_LEVEL))
        return
    end
    local cmd = self:GetArgs(input or "", 1)
    cmd = cmd and cmd:lower() or ""
    local F = ns.Frame
    local cfg = self.db.profile.frame

    if cmd == "" or cmd == "toggle" then F:SetShown(not F:IsShown())
    elseif cmd == "show" then F:SetShown(true)
    elseif cmd == "hide" then F:SetShown(false)
    elseif cmd == "lock" then cfg.locked = true;  self.db.profile.arrow.locked = true;  F:ApplyLock()
    elseif cmd == "unlock" then cfg.locked = false; self.db.profile.arrow.locked = false; F:ApplyLock()
    elseif cmd == "reset" then
        self:ResetFrame()
    elseif cmd == "next" or cmd == "skip" then
        self:SkipCurrentStep()
    elseif cmd == "skipquest" then
        local step = self:GetTargetStep()
        if step and step.questID then self:RequestSkipQuest(step.questID) end
    elseif cmd == "prev" or cmd == "back" or cmd == "undo" then
        self:UndoSkip()
    elseif cmd == "unskip" then
        self:ClearSkips()
    elseif cmd == "restart" then
        self:RestartGuide()
    elseif cmd == "notoffered" then
        self:NotOfferedCommand(select(2, self:GetArgs(input or "", 2)))
    elseif cmd == "debug" then
        self:PrintDebug()
    elseif cmd == "list" then
        for _, name in ipairs(self.guideOrder) do self:Print(name) end
    elseif cmd == "load" then
        self:ChooseGuide(input:match("^%s*%S+%s+(.-)%s*$"))
    elseif cmd == "arrow" then
        ns.Arrow:SetEnabled(not self.db.profile.arrow.enabled)
        ns.Navigation:SetFromStep(self:GetCurrentStep()) -- re-route TomTom/super-track handoff
    elseif cmd == "pins" or cmd == "minimap" or cmd == "lowlevel" then
        local pc = self.db.profile.pins
        local key = (cmd == "pins" and "enabled") or (cmd == "minimap" and "minimap") or "showLowLevel"
        pc[key] = not pc[key]
        self:Print(("%s %s"):format(cmd, pc[key] and "on" or "off"))
        ns.QuestPins:Refresh()
    elseif cmd == "check" then
        self:CheckRoute()
    else
        for _, line in ipairs(HELP) do self:Print(line) end
    end
end

---------------------------------------------------------------------------
-- Diagnostics
---------------------------------------------------------------------------
function FG:PrintDebug()
    local step, index = self:GetCurrentStep()
    local g = self:GetActiveGuide()
    self:Print(("guide=%s step=%s/%s"):format(tostring(g and g.name), tostring(index), tostring(g and #g.steps)))
    if step then
        self:Print(("  type=%s quest=%s text=%s coords=%s"):format(step.type, tostring(step.questID), tostring(step.text),
            step.coords and ("%.1f,%.1f map %d"):format(step.coords.x, step.coords.y, step.coords.mapID) or "none"))
    end
    local a = ns.Arrow.f
    self:Print(("  arrow: enabled=%s created=%s shown=%s visible=%s"):format(tostring(self.db.profile.arrow.enabled),
        tostring(a ~= nil), tostring(a and a:IsShown()), tostring(a and a:IsVisible())))
    local active = ns.Navigation:GetActive()
    if active then
        local angle, dist = ns.Navigation:VectorTo(active.point)
        self:Print(("  target(%s): %.1f,%.1f map %d  dist=%s"):format(active.kind, active.point.x, active.point.y,
            active.point.mapID, dist and ("%d yd"):format(dist) or "n/a (other continent/instance)"))
    else
        self:Print("  target: none - this step has no location")
    end
    local stats = ns.QuestPins:Stats()
    self:Print(("  pins: enabled=%s known quests=%d (learned %d) on this map=%d available=%d locked=%d"):format(
        tostring(self.db.profile.pins.enabled), stats.total, stats.learned, stats.onMap, stats.available, stats.locked))
    local mapID = C_Map.GetBestMapForUnit("player")
    self:Print(("  player map=%s facing=%s indoors=%s"):format(tostring(mapID), tostring(GetPlayerFacing()), tostring(IsIndoors())))
end

---------------------------------------------------------------------------
-- Actions shared by the gear menu, addon-compartment button and slash commands
---------------------------------------------------------------------------
function FG:ResetFrame()
    self.db.profile.frame = CopyTable(defaults.profile.frame)
    self.db.profile.arrow = CopyTable(defaults.profile.arrow)
    ns.Frame:ApplySettings(self.db.profile.frame)
    ns.Arrow:ApplySettings()
end

function FG:ClearSkips()
    local p = self:GetProgress()
    if p then wipe(p.skip); wipe(p.undo); self:Advance(true) end
end

-- Start the active guide over: forget skips, arrivals and forced steps. Steps the game
-- says are done (quests accepted/turned in, flight paths, level) stay done.
function FG:RestartGuide()
    local p = self:GetProgress()
    if not p then
        self:Print("No guide loaded.")
        return
    end
    wipe(p.skip); wipe(p.undo); wipe(p.arrived); wipe(p.force)
    self.viewFinished = self.db.char.activeGuide -- don't chain away if it's still all done
    self:Print("Started " .. tostring(self.db.char.activeGuide) .. " over.")
    self:Advance(true)
end

function FG:CheckRoute()
    local g = self:GetActiveGuide()
    if not g then return self:Print("No guide loaded.") end
    local issues = ns.Parser:Validate(g.allSteps, g.header, g.name)
    for _, w in ipairs(g.warnings) do self:Print("|cffff5555parse|r " .. w) end
    for _, w in ipairs(issues) do self:Print("|cffffd100route|r " .. w) end
    if #issues + #g.warnings == 0 then self:Print("Route looks clean.") end
end

-- Addon compartment (the addon list button by the minimap): click to show/hide.
function MittenQuest_OnCompartmentClick()
    if ns.dormant then
        return FG:HandleSlash("")
    end
    ns.Frame:SetShown(not ns.Frame:IsShown())
end

function MittenQuest_OnCompartmentEnter(_, button)
    GameTooltip:SetOwner(button, "ANCHOR_LEFT")
    GameTooltip:AddLine("MittenQuest")
    if ns.dormant then
        GameTooltip:AddLine(("Off at level %d."):format(ns.MAX_LEVEL), 1, 1, 1)
    else
        GameTooltip:AddLine("Click to show or hide the guide.", 1, 1, 1)
    end
    GameTooltip:Show()
end

function MittenQuest_OnCompartmentLeave()
    GameTooltip:Hide()
end

---------------------------------------------------------------------------
-- Guide selection for the character's level / faction / race
---------------------------------------------------------------------------
local function PlayerRaceIn(raceSet)
    local _, raceFile = UnitRace("player")
    return raceSet[(raceFile or ""):upper()] and true or false
end

function FG:GuideFitsPlayer(g)
    local h = g.header
    if h.faction and h.faction:upper() ~= (UnitFactionGroup("player") or ""):upper() then return false end
    if h.raceSet and not PlayerRaceIn(h.raceSet) then
        -- A #fallback starter also takes races with no starter of their own.
        return h.fallback ~= nil and self:MissingStarterGuide(true)
    end
    return true
end

-- "fits", "below" (you've outleveled it), "above" (too high) or "unknown"
function FG:GuideLevelState(g)
    local h, level = g.header, ns.PlayerLevel()
    if not h.levelMax then return "unknown" end
    if level > h.levelMax then return "below" end
    if h.levelMin and level < h.levelMin then return "above" end
    return "fits"
end

-- True when the faction has race starter guides but none names this character's race (a race
-- added after the guides were built, like Forever's Skyborne). Unless ignoreFallback is set,
-- a #fallback starter counts as covering the race.
function FG:MissingStarterGuide(ignoreFallback)
    local faction = (UnitFactionGroup("player") or ""):upper()
    local hasStarter, hasFallback = false, false
    for _, name in ipairs(self.guideOrder) do
        local h = self:GetGuide(name).header
        if h.raceSet and (h.faction or ""):upper() == faction then
            hasStarter = true
            if PlayerRaceIn(h.raceSet) then return false end
            if h.fallback ~= nil then hasFallback = true end
        end
    end
    return hasStarter and (ignoreFallback or not hasFallback)
end

-- Best guide: matching faction/race, level range containing yours;
-- otherwise the next guide above your level. A race without a starter guide gets nothing
-- until it reaches the shared route, rather than a guide set on another continent.
function FG:BestGuideForPlayer()
    local best, bestMin, highest, highestMax
    local noStarter = self:MissingStarterGuide()
    for _, name in ipairs(self.guideOrder) do
        local g = self:GetGuide(name)
        if self:GuideFitsPlayer(g) then
            local state = self:GuideLevelState(g)
            if state == "fits" then return name end
            if state == "above" and not noStarter and (not bestMin or g.header.levelMin < bestMin) then
                best, bestMin = name, g.header.levelMin
            end
            if state == "below" and (not highestMax or g.header.levelMax > highestMax) then
                highest, highestMax = name, g.header.levelMax
            end
        end
    end
    -- Past every guide (e.g. level 60): stay on the last one rather than restarting at 1.
    return best or highest
end

-- On login / level-up: start the right guide, or move on from an outleveled one.
function FG:CheckGuideFit()
    local current = self:GetActiveGuide()
    local best = self:BestGuideForPlayer()
    if not current then
        if best then
            self:LoadGuide(best)
        elseif self.guideOrder[1] and not self:MissingStarterGuide() then
            self:LoadGuide(self.guideOrder[1])
        end
        return
    end
    if self.db.char.guidePinned or not best or best == current.name then return end
    if self:GuideLevelState(current) == "below" or not self:GuideFitsPlayer(current) then
        self:Print(("Switched to |cffffd100%s|r for your level. Change guides in the gear menu."):format(best))
        self:LoadGuide(best)
    end
end

-- One-line status shown at the top of the guide window (nil when all is well).
function FG:GuideBanner()
    local g = self:GetActiveGuide()
    if not g then
        if self:MissingStarterGuide() then
            local first
            for _, name in ipairs(self.guideOrder) do
                local cand = self:GetGuide(name)
                if self:GuideFitsPlayer(cand) and cand.header.levelMin
                    and (not first or cand.header.levelMin < first) then
                    first = cand.header.levelMin
                end
            end
            return ("No guide for your starting zone yet. Quest pins are on the map; the guide starts at level %d.")
                :format(first or 12)
        end
        return "No guide for your character yet."
    end
    local steps, p = self:GetActiveSteps()
    local h = g.header
    if not self:GuideFitsPlayer(g) then
        return "This guide is for a different faction or race."
    end
    if self:GuideLevelState(g) == "below" then
        return ("You're level %d - this guide covers %d-%d. Grey quests are skipped; pick another guide in the gear menu.")
            :format(ns.PlayerLevel(), h.levelMin or 1, h.levelMax)
    end
    if steps and p.index > #steps then return "Guide complete!" end
    return ns.Pace:Banner()
end
