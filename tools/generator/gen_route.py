"""
1-60 route generator for MittenQuest (Horde or Alliance).

Usage : gen_route.py <work dir> <output dir> [Horde|Alliance]   (or set MQ_FACTION)
Input : QuestieDB Forever data (corrected), dumped to JSON by extract.py / support.py
Output: MittenQuest/Guides/<Faction>/*.lua

Method: simulate a character of that faction. At each point pick the cheapest next action on
the current map (accept / complete objectives / turn in), weighted by distance; leave
a zone when it has nothing worthwhile left for the current level and pick the zone
with the most available quest XP next. Quest XP comes from QuestieDB's XP table
(x1.5 for kill XP while questing). Flight paths are learned when passed.
"""
import json, math, re, sys, os, collections

SP, OUTDIR = sys.argv[1], sys.argv[2]
FACTION = os.environ.get('MQ_FACTION') or (sys.argv[3] if len(sys.argv) > 3 else 'Horde')
assert FACTION in ('Horde', 'Alliance'), FACTION

# Hand-made fixes that survive every regeneration (see corrections.json).
_corr_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'corrections.json')
CORR = json.load(open(_corr_path, encoding='utf-8')) if os.path.exists(_corr_path) else {}
CORR_SKIP = {int(q) for q in CORR.get('skip', {})}
CORR_NOTES = {int(q): t for q, t in CORR.get('notes', {}).items()}
# Quests that must be turned in first, which QuestieDB doesn't record (Forever's own chains).
CORR_PREREQS = {int(q): [int(p) for p in v['pre']] for q, v in CORR.get('prereqs', {}).items()}
CORR_NOT_MOBS = {int(n) for n in CORR.get('not_mobs', {})}   # NPCs that aren't hostile mobs
# Quests done on a dungeon run that QuestieDB files under another zone (an elite killed just
# outside the instance portal): quest -> the dungeon's sort.
CORR_DUNGEON_SORT = {int(q): int(v['sort']) for q, v in CORR.get('dungeon_sort', {}).items()}
Q = json.load(open(os.path.join(SP, 'out/Quest.json')))
N = json.load(open(os.path.join(SP, 'out/Npc.json')))
O = json.load(open(os.path.join(SP, 'out/Object.json')))
I = json.load(open(os.path.join(SP, 'out/Item.json')))
S = json.load(open(os.path.join(SP, 'out/support.json')))

# ---------------------------------------------------------------- constants
RACE_BITS = {'HUMAN': 1, 'ORC': 2, 'DWARF': 4, 'NIGHTELF': 8, 'SCOURGE': 16, 'TAUREN': 32, 'GNOME': 64, 'TROLL': 128,
             # Forever's Skyborne: one race, a separate race ID per faction (QuestieDB 95/96).
             'SKYBORNE_A': 1 << 32, 'SKYBORNE_H': 1 << 33}
SKYBORNE_BOTH = RACE_BITS['SKYBORNE_A'] | RACE_BITS['SKYBORNE_H']
ZEPHRAS_ISLE = 16593           # the Skyborne starting zone (both factions)
# Race file names as the client reports them (UnitRace second return).
RACE_NAME = {'ORC': 'Orc', 'SCOURGE': 'Scourge', 'TAUREN': 'Tauren', 'TROLL': 'Troll',
             'HUMAN': 'Human', 'DWARF': 'Dwarf', 'NIGHTELF': 'NightElf', 'GNOME': 'Gnome',
             # Unconfirmed client file name; the addon also offers this guide to any race
             # without a starter (see #fallback).
             'SKYBORNE_A': 'Skyborne', 'SKYBORNE_H': 'Skyborne'}
# Race file names not yet confirmed in game: their starters get #fallback so the addon offers
# them to any race of the faction without a starter. Remove once confirmed with
# /dump UnitRace("player") on a Skyborne character.
UNCONFIRMED_RACE_NAMES = {'Skyborne'}
HORDE = 2 | 16 | 32 | 128 | 1 << 33
ALLIANCE = 1 | 4 | 8 | 64 | 1 << 32
FMASK = HORDE if FACTION == 'Horde' else ALLIANCE
HORDE_CLASSIC, ALLIANCE_CLASSIC = HORDE & ~SKYBORNE_BOTH, ALLIANCE & ~SKYBORNE_BOTH
ENEMY_FLAG = 'A' if FACTION == 'Horde' else 'H'   # NPCs friendly only to the other faction
OWN_FLAG = 'H' if FACTION == 'Horde' else 'A'


def hostile(e):
    """An NPC that isn't friendly to this faction (mobs you fight, or that attack you)."""
    return OWN_FLAG not in (e.get('friendlyToFaction') or '')


def mob_level(e):
    """Highest level of a hostile mob, or None for friendly NPCs and level-scaling critters."""
    lo, hi = e.get('minLevel'), e.get('maxLevel') or e.get('minLevel')
    if not lo or not hostile(e) or hi - lo > 5:
        return None
    return hi


def townsfolk(e):
    """Forever adds many NPCs without faction data, so they read as hostile. One that sells,
    trains or gives quests is a townsperson, not a mob. Booty Bay's "Flipfin" (50) and Jenna
    (42) made it a level 42 spot, holding back most of Stranglethorn until then."""
    return (not e.get('friendlyToFaction') and not e.get('factionID')
            and bool(e.get('npcFlags') or e.get('questStarts') or e.get('questEnds')))


def elite_foe(e):
    """An elite-ranked NPC the player has to fight. Friendly NPCs that a quest only talks to
    (Forever ranks many quest NPCs elite, like guards) don't make it a group quest."""
    if (e.get('rank') or 0) not in (1, 2, 3):
        return False
    friendly = e.get('friendlyToFaction')
    return not friendly or friendly == ENEMY_FLAG
CLASS_BITS = {'WARRIOR': 1, 'PALADIN': 2, 'HUNTER': 4, 'ROGUE': 8, 'PRIEST': 16, 'SHAMAN': 64,
              'MAGE': 128, 'WARLOCK': 256, 'DRUID': 1024}
ALL_CLASS_BITS = sum(CLASS_BITS.values())


def class_specific(mask):
    """True for real class quests (one to three classes), not 'everyone but one class'."""
    return bool(mask) and bin(mask & ALL_CLASS_BITS).count('1') <= 3


XP_TO_LEVEL = [400, 900, 1400, 2100, 2800, 3600, 4500, 5400, 6500, 7600, 8800, 10100, 11400, 12900, 14400,
               16000, 17700, 19400, 21300, 23200, 25200, 27300, 29400, 31700, 34000, 36400, 38900, 41400,
               44300, 47400, 50800, 54500, 58600, 62800, 67100, 71600, 76100, 80800, 85700, 90700, 95800,
               101000, 106300, 111800, 117500, 123200, 129100, 135100, 141200, 147500, 153900, 160400,
               167100, 173900, 180800, 187900, 195000, 202300, 209800]
# Measured from real play by calibrate.py: {first level of band: factor}. Bands without
# data fall back to the built-in estimate below.
_cal_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calibration.json')
CALIBRATION = {int(k): v for k, v in
               (json.load(open(_cal_path)).get('kill_xp_factor', {}) if os.path.exists(_cal_path) else {}).items()}
CALIBRATION_BANDS = [1, 6, 10, 15, 20, 30, 40, 50]


def kill_xp_factor(L):
    """Quest XP x this ~= total XP while questing (mob kills on the way)."""
    band = max(lo for lo in CALIBRATION_BANDS if lo <= L)   # same bands as calibrate.py
    if band in CALIBRATION:
        return CALIBRATION[band]
    return 2.3 if L < 6 else 2.0 if L < 20 else 2.2
LOG_LIMIT = 20

# ---- time model (seconds). Used to judge whether a quest is worth its time, to decide
# when hearthing beats travelling, and to estimate /played. calibrate.py can check these
# against real step timings from the pace log.
YARDS_PER_MAP_UNIT = 35        # a zone map is roughly 3,500 yards across
RUN_SPEED, MOUNT_SPEED, MOUNT_LEVEL = 7.0, 11.2, 40
QUEST_NPC_SECONDS = 8          # talking to a quest giver / turning in
OBJECT_SECONDS = 12            # clicking one quest object
FLIGHT_SECONDS = 150           # average flight incl. landing
ZONE_WALK_SECONDS = 420        # running to a neighbouring zone without a flight path
CROSSING_SECONDS = 900         # boat / zeppelin incl. waiting
DUNGEON_SECONDS = 5400         # finding a group + the run
HEARTH_SECONDS = 10
HEARTH_COOLDOWN = 3600
RESPAWN_WAIT_SECONDS = 240     # expected wait on a target with only one or two spawn points
RESPAWN_SECONDS = 300          # normal mob respawn
FARM_RADIUS = 10               # map units: target spawns counted around the objective spot
CROWD_RADIUS = 3               # other hostile spawns counted around it
CROWD_FREE = 2                 # other mobs per target that cost nothing (normal mixed camps)
CROWD_CAP = 4                  # other mobs per target counted at most, above CROWD_FREE
CROWD_PULLS = 0.15             # extra fights per kill per other mob per target
FARM_ROUNDS = 3                # respawn waits counted at most
WORTH_RATIO = 0.55             # drop quests below this share of a typical quest's XP/hour


def seconds_per_kill(L):
    """Fight + loot + finding the next mob, solo, at your level."""
    return 14 + 0.2 * L


def kill_xp(L):
    return 45 + 5 * L          # same-level mob, Classic formula (unchanged in Forever)


def speed(L):
    return MOUNT_SPEED if L >= MOUNT_LEVEL else RUN_SPEED


def parse_count(text, name, default):
    """'Kill 10 Mottled Boars' -> 10 (number shortly before the name's last word)."""
    if name:
        m = re.search(r'(\d+)\s+(?:[\w\'-]+\s+){0,3}?' + re.escape(name.split(' ')[-1].rstrip('s')), text, re.I)
        if m and 0 < int(m.group(1)) <= 60 and m.group(1) not in name:
            return int(m.group(1))
    return default

ZONE_NAMES = {
    14: 'Durotar', 363: 'Valley of Trials', 215: 'Mulgore', 220: 'Red Cloud Mesa', 85: 'Tirisfal Glades',
    154: 'Deathknell', 130: 'Silverpine Forest', 17: 'The Barrens', 406: 'Stonetalon Mountains',
    331: 'Ashenvale', 267: 'Hillsbrad Foothills', 400: 'Thousand Needles', 405: 'Desolace', 45: 'Arathi Highlands',
    33: 'Stranglethorn Vale', 15: 'Dustwallow Marsh', 3: 'Badlands', 8: 'Swamp of Sorrows', 357: 'Feralas',
    47: 'The Hinterlands', 440: 'Tanaris', 51: 'Searing Gorge', 16: 'Azshara', 490: "Un'Goro Crater",
    361: 'Felwood', 46: 'Burning Steppes', 28: 'Western Plaguelands', 139: 'Eastern Plaguelands',
    618: 'Winterspring', 1377: 'Silithus', 4: 'Blasted Lands', 36: 'Alterac Mountains', 1497: 'Undercity',
    1637: 'Orgrimmar', 1638: 'Thunder Bluff', 493: 'Moonglade', 16593: 'Zephras Isle', 16651: 'Desolace',
    16611: 'Ruins of Lordaeron', 11: 'Wetlands', 10: 'Duskwood', 44: 'Redridge Mountains', 40: 'Westfall',
    38: 'Loch Modan', 1: 'Dun Morogh', 12: 'Elwynn Forest', 148: 'Darkshore', 141: 'Teldrassil', 25: 'Blackrock Mountain',
    1519: 'Stormwind City', 1537: 'Ironforge', 1657: 'Darnassus',
    16591: 'Riverglades',   # Forever, 38-44: southeast of the Badlands
    616: 'Mount Hyjal',     # Forever, 55-60
}
KALIMDOR = {14, 363, 215, 220, 17, 406, 331, 400, 405, 15, 357, 440, 16, 490, 361, 618, 1377, 1637, 1638, 493,
            16651, 148, 141, 1657, 616}
EASTERN = {85, 154, 130, 267, 45, 33, 8, 3, 47, 51, 46, 28, 139, 4, 36, 1497, 16611, 11, 10, 44, 40, 38, 1, 12, 25,
           1519, 1537, 16591}

# Flight master NPC -> taxi node town (prefix of the in-game node name)
FP_NODES_HORDE = {
    2861: 'Kargath', 6026: 'Stonard', 11899: 'Brackenwall Village', 8610: 'Valormok', 3615: 'Crossroads',
    10378: 'Camp Taurajo', 16227: 'Ratchet', 2858: 'Booty Bay', 1387: "Grom'gol", 2851: 'Hammerfall',
    13177: 'Flame Crest', 4314: 'Revantusk Village', 3305: 'Thorium Point', 2226: 'The Sepulcher',
    12636: "Light's Hope Chapel", 2389: 'Tarren Mill', 11901: "Zoram'gar Outpost", 12616: 'Splintertree Post',
    8020: 'Camp Mojache', 11900: 'Bloodvenom Post', 4317: 'Freewind Post', 6726: 'Shadowprey Village',
    4312: 'Sun Rock Retreat', 7824: 'Gadgetzan', 10583: "Marshal's Refuge", 12740: 'Moonglade',
    11139: 'Everlook', 15178: 'Cenarion Hold', 4551: 'Undercity', 3310: 'Orgrimmar', 2995: 'Thunder Bluff',
}
FP_NODES_ALLIANCE = {
    352: 'Stormwind', 1573: 'Ironforge', 3838: "Rut'theran Village", 523: 'Sentinel Hill', 1572: 'Thelsamar',
    3841: 'Auberdine', 931: 'Lakeshire', 2409: 'Darkshire', 1571: 'Menethil Harbor', 2432: 'Southshore',
    2835: 'Refuge Pointe', 4267: 'Astranaar', 4407: 'Stonetalon Peak', 6706: "Nijel's Point", 4321: 'Theramore',
    16227: 'Ratchet', 2859: 'Booty Bay', 8018: 'Aerie Peak', 4319: 'Thalanaar', 8019: 'Feathermoon Stronghold',
    7823: 'Gadgetzan', 2941: 'Thorium Point', 8609: 'Nethergarde Keep', 2299: "Morgan's Vigil",
    12577: 'Talrendis Point', 12578: 'Talonbranch Glade', 10583: "Marshal's Refuge", 11138: 'Everlook',
    10897: 'Moonglade', 12596: 'Chillwind Camp', 12617: "Light's Hope Chapel", 15177: 'Cenarion Hold',
}
FP_NODES = FP_NODES_HORDE if FACTION == 'Horde' else FP_NODES_ALLIANCE

# Per-faction route shape.
#   starters: (file key, race file names, display races, race mask, starting-zone areas, follow-up areas)
#   starter_until: starter guides run to this level, then hand over to the shared route,
#   which starts at shared_level at the shared_node flight master.
FACTION_CFG = {
    'Horde': {
        # Follow-ups include the home capital: early dungeon quests and chain turn-ins are there.
        'starters': [
            ('Orc', ['Orc', 'Troll'], 'Orc/Troll', 2 | 128, {14, 363}, {1637}),
            ('Tauren', ['Tauren'], 'Tauren', 32, {215, 220}, {1638}),
            ('Scourge', ['Scourge'], 'Undead', 16, {85, 154, 130}, {1497}),
            # Zephras Isle (Forever), then through the portal to Orgrimmar and Durotar.
            ('Skyborne', ['Skyborne'], 'Skyborne', 1 << 33, {16593}, {14, 1637}),
        ],
        'starter_until': 13, 'shared_level': 12, 'shared_node': 'Crossroads',
        'crossing': "take the zeppelin (Orgrimmar <-> Undercity / Grom'gol)",
    },
    'Alliance': {
        'starters': [
            # 10-20 is spread over the classic Alliance zones; one follow-up zone isn't enough XP.
            # Stormwind is in every Eastern Kingdoms starter: the Defias chain into The
            # Deadmines runs through it.
            ('Human', ['Human'], 'Human', 1, {12}, {40, 44, 38, 10, 1519}),
            ('Dwarf', ['Dwarf', 'Gnome'], 'Dwarf/Gnome', 4 | 64, {1}, {38, 40, 44, 10, 1537, 1519}),
            ('NightElf', ['NightElf'], 'Night Elf', 8, {141}, {148, 331, 406, 1657}),
            # Zephras Isle (Forever), then the Skyborne Portal to Stormwind and the Human zones.
            ('Skyborne', ['Skyborne'], 'Skyborne', 1 << 32, {16593}, {12, 40, 44, 10, 1519}),
        ],
        'starter_until': 20, 'shared_level': 19, 'shared_node': 'Menethil Harbor',
        'crossing': 'take the boat (Auberdine <-> Menethil Harbor, Theramore <-> Menethil Harbor)',
    },
}
CFG = FACTION_CFG[FACTION]
# Zones/sorts never routed: battlegrounds, raids, PvP island, profession writs, holiday sorts (<0)
SKIP_SORTS = {3277, 3358, 2597, 2717, 3428, 3456, 2677, 3429, 2159, 1977, 16941, 16606, 1583}
MAX_DUNGEON_QUEST_LEVEL = 58
# Lowest level a group usually runs each dungeon at (the bottom of its usual range). QuestieDB
# has too few spawns inside instances to work this out. A run waits until you're within a level
# of it: Blueleaf Tubers (level 26) used to send you into Razorfen Kraul's level 30 mobs at 25.
# Forever's own dungeons (City of Dalaran, Ruins of Lordaeron...) aren't listed and go by
# their quests' levels.
DUNGEON_MIN_LEVEL = {
    'Ragefire Chasm': 13, 'Wailing Caverns': 17, 'The Deadmines': 17, 'Shadowfang Keep': 22,
    'Blackfathom Deeps': 24, 'The Stockade': 24, 'Gnomeregan': 29, 'Razorfen Kraul': 29,
    'Scarlet Monastery': 30, 'Razorfen Downs': 37, 'Uldaman': 41, "Zul'Farrak": 44, 'Maraudon': 46,
    "The Temple of Atal'Hakkar": 50, 'Blackrock Depths': 52, 'Dire Maul': 55, 'Blackrock Spire': 55,
    'Scholomance': 56, 'Stratholme': 56,
}

# Each faction's home zones. The other faction's route never takes quests there, not even
# from neutral givers (Ratchet's quests are the Horde's Barrens content). Dungeons whose
# entrance is there still get run for your own side's quests (Scarlet Monastery in Tirisfal).
TERRITORY = {
    'Horde': {14, 363, 215, 220, 85, 154, 130, 17, 1637, 1638, 1497, 16611},
    'Alliance': {12, 1, 141, 40, 38, 148, 44, 10, 11, 1519, 1537, 1657},
}
ENEMY_TERRITORY = TERRITORY['Alliance' if FACTION == 'Horde' else 'Horde']
# Dungeon quests are a priority: pickups count this much more when choosing the next zone,
# and they skip the "is the turn-in zone busy" and worth-the-time checks.
DUNGEON_WEIGHT = 2.0
FEEDER_DEPTH = 14              # chain steps leading to a dungeon quest count as dungeon work
RETRY_LATE = (0, 2, 4)         # a retried dropped chain step is taken this many levels past its own
RETRY_SLOWER = 1.02            # a retry may cost at most 2% more /played
FEEDER_ERRAND_AGE = 3          # carried this many levels: go do a dungeon chain step's objectives
HANDIN_SLOT = 0.4              # handing in a finished dungeon quest frees a log slot worth this share
HANDIN_STALE = 5               # of a level, when the log is nearly full or it's been carried this long
ERRAND_MIN = 0.15              # leave a zone to collect dungeon quests worth this share of a level
# Dungeons are bonus XP: their quests and the run itself don't raise the simulated level, so
# the route's levels (and xl=) come from solo questing alone. Players who skip a run, or whose
# group wipes or splits early, aren't left levels behind the quests that follow; players who
# run them get ahead. Set True to restore the old model that assumed every run was done.
DUNGEON_XP_COUNTS = False
DUNGEON_RUN_XP = 0.5           # share of a level one run gives (only with DUNGEON_XP_COUNTS)


def idx(v, i):
    """QuestieDB sparse arrays arrive as lists or {"i": ...} dicts."""
    if isinstance(v, list):
        return v[i - 1] if len(v) >= i else None
    if isinstance(v, dict):
        return v.get(str(i))
    return None


def area_map(area):
    a = str(area)
    m = S['area2mapOverride'].get(a)
    if m is None:
        m = S['area2map'].get(a)
    return m if m else None


def dungeon_name(sort):
    d = S['dungeons'].get(str(sort))
    if d is None:
        for k, v in S['dungeons'].items():
            alts = idx(v, 2) or []
            if sort in alts:
                d = v
                break
    return idx(d, 1) if d else None


def dungeon_entrance(sort):
    d = S['dungeons'].get(str(sort))
    if not d:
        for v in S['dungeons'].values():
            if sort in (idx(v, 2) or []):
                d = v
                break
    if not d:
        return None
    locs = idx(d, 4) or []
    if isinstance(locs, dict):
        locs = list(locs.values())
    for loc in locs:
        area, x, y = loc[0], loc[1], loc[2]
        m = area_map(area)
        if m:
            return (m, x, y, area)
    return None


def entity_dungeon(e):
    """(dungeon name, area id) when an NPC/object lives only inside a dungeon, else None.
    NPCs friendly only to the other faction don't count."""
    if not e or e.get('friendlyToFaction') == ENEMY_FLAG:
        return None
    found = None
    for area, _ in area_items(e.get('spawns')):
        dn = dungeon_name(int(area))
        if not dn:
            return None     # also lives outdoors
        found = found or (dn, int(area))
    return found


def inside_dungeon(by, items=False, sort=None):
    """Where a quest starts/ends inside a dungeon: (dungeon, area id, who) or None.
    `by` is startedBy/finishedBy; with items=True a start item dropped in a dungeon counts
    (An Unholy Alliance's Small Scroll from Charlga Razorflank in Razorfen Kraul). When the
    item's droppers have no spawn data at all and the quest's own zone (`sort`) is a dungeon,
    the item drops there (Excavation Site: Wetlands' Titan Relic from the Relic Guardian)."""
    for kind, src in ((1, N), (2, O)):
        for eid in idx(by or {}, kind) or []:
            e = src.get(str(eid))
            d = entity_dungeon(e)
            if d:
                return d + (clean(e.get('name')),)
    if items:
        for iid in idx(by or {}, 3) or []:
            it = I.get(str(iid)) or {}
            for nid in it.get('npcDrops') or []:
                e = N.get(str(nid))
                d = entity_dungeon(e)
                if d:
                    return d + (f"{clean(it.get('name'))}, which {clean(e.get('name'))} drops",)
            for oid in it.get('objectDrops') or []:
                e = O.get(str(oid))
                d = entity_dungeon(e)
                if d:
                    return d + (f"{clean(it.get('name'))} from {clean(e.get('name'))}",)
        dn = dungeon_name(sort) if sort else None
        if dn:
            for iid in idx(by or {}, 3) or []:
                it = I.get(str(iid)) or {}
                droppers = ([N.get(str(n)) for n in it.get('npcDrops') or []]
                            + [O.get(str(o)) for o in it.get('objectDrops') or []])
                if droppers and not any(e and e.get('spawns') for e in droppers):
                    who = next((clean(e.get('name')) for e in droppers if e and e.get('name')), None)
                    return (dn, int(sort), f"{clean(it.get('name'))}, which {who} drops"
                            if who else clean(it.get('name')))
    return None


def area_items(v):
    """Area-keyed tables: dicts, or lists when the area IDs happened to be 1..n."""
    if isinstance(v, dict):
        return v.items()
    if isinstance(v, list):
        return [(str(i + 1), x) for i, x in enumerate(v)]
    return []


def spawns_of(entity):
    """[(map, x, y, area)] for an NPC/object record (outdoor maps only)."""
    out = []
    for area, pts in area_items(entity.get('spawns')):
        m = area_map(area)
        if not m or not isinstance(pts, list):
            continue
        for p in pts:
            if isinstance(p, list) and len(p) >= 2 and p[0] is not None and p[0] >= 0:
                out.append((m, p[0], p[1], int(area)))
    return out


def densest(points):
    """Centre of the densest cluster: best 6x6 map-unit cell, then its mean."""
    if not points:
        return None
    by_map = collections.Counter(p[0] for p in points)
    best_map = by_map.most_common(1)[0][0]
    pts = [p for p in points if p[0] == best_map]
    cells = collections.Counter((int(p[1] // 6), int(p[2] // 6)) for p in pts)
    (cx, cy), _ = cells.most_common(1)[0]
    near = [p for p in pts if abs(p[1] - (cx * 6 + 3)) <= 6 and abs(p[2] - (cy * 6 + 3)) <= 6]
    x = sum(p[1] for p in near) / len(near)
    y = sum(p[2] for p in near) / len(near)
    # snap to the nearest real spawn so the arrow never points at empty ground
    p = min(near, key=lambda p: (p[1] - x) ** 2 + (p[2] - y) ** 2)
    return (p[0], round(p[1], 1), round(p[2], 1), p[3])


def clean(s):
    return (s or '').replace(']', ')').replace('[', '(').replace('|', '/').replace(';', ',').strip()


RANK_TAG = {1: 'elite', 2: 'rare elite', 3: 'boss', 4: 'rare'}


def mob_label(npc):
    """NPC name with its rank, for the map pin's "drops from" note: "Sharptalon (rare)"."""
    tag = RANK_TAG.get(npc.get('rank') or 0)
    name = clean(npc.get('name'))
    return f'{name} ({tag})' if tag and name else name


# ---------------------------------------------------------------- quest model
class Quest:
    pass


def _build_xp_by_level():
    """Median known quest XP per quest level, over a +-2 level window (smooths odd levels)."""
    by = collections.defaultdict(list)
    for qid_s, q in Q.items():
        xp = (S['xp'].get(qid_s) or [None, 0])[1]
        lvl = q.get('questLevel')
        if xp and lvl and lvl > 0:
            by[lvl].append(xp)
    out = {}
    for lvl in range(1, 61):
        pool = [x for d in range(-2, 3) for x in by.get(lvl + d, [])]
        out[lvl] = int(sorted(pool)[len(pool) // 2]) if pool else 0
    return out


XP_BY_LEVEL = _build_xp_by_level()


def estimated_quest_xp(level):
    return XP_BY_LEVEL.get(max(1, min(60, level)), 0)


def zephras_races(races):
    """Zephras Isle is both Skyborne factions' start (its quests give Windshapers and High
    Order reputation), and only Skyborne quest there. QuestieDB's Nov 10 2026 Wowhead scrape
    marks 26 shared quests Skyborne-Alliance only (Coming of Age, Falling With Style: Wowhead
    lists one Skyborne race) and some with classic races (Welcome to Shen'dar Village, the
    start of the Horde village chain, as Tauren only). So a Skyborne-only mark there means both
    factions, and a mark naming any race of a faction includes that faction's Skyborne. A
    Horde-Skyborne-only mark isn't from that slip and stays as it is."""
    if races == RACE_BITS['SKYBORNE_A']:
        return SKYBORNE_BOTH
    if races & HORDE_CLASSIC:
        races |= RACE_BITS['SKYBORNE_H']
    if races & ALLIANCE_CLASSIC:
        races |= RACE_BITS['SKYBORNE_A']
    return races


def build_quests():
    quests = {}
    for qid_s, q in Q.items():
        qid = int(qid_s)
        races = q.get('requiredRaces') or 0
        sort = q.get('zoneOrSort') or 0
        if sort == ZEPHRAS_ISLE and races:
            races = zephras_races(races)
        if races and not (races & FMASK):
            continue
        # Negative sorts are categories, not zones: class quests use per-class ones (kept);
        # the rest are holidays and events (dropped).
        if (sort <= 0 and not class_specific(q.get('requiredClasses'))) or sort in SKIP_SORTS:
            continue
        if q.get('requiredSkill') or (q.get('specialFlags') or 0) & 1:
            continue
        lvl = q.get('questLevel')
        if lvl == -1 and q.get('requiredLevel'):
            lvl = q['requiredLevel']   # scales with you (the level 20 Warlock pet chains)
        if not lvl or lvl <= 0:
            continue
        if lvl - (q.get('requiredLevel') or 1) > 12:
            continue  # war-effort donations, faire turn-ins and similar non-leveling quests
        x = Quest()
        x.id, x.name, x.level = qid, clean(q.get('name')), lvl
        x.minLevel = q.get('requiredLevel') or 1
        x.maxLevel = q.get('requiredMaxLevel')
        x.races = races
        # Class quests name one to three classes. Wider masks are ordinary quests with a class
        # left out (Durotar's Vile Familiars has a separate Warlock version): those stay on the
        # main route with a class= filter.
        cmask = q.get('requiredClasses') or 0
        x.classes = cmask if class_specific(cmask) else 0
        x.classList = [c for c, b in CLASS_BITS.items() if cmask & b] if cmask and not x.classes else []
        sort = CORR_DUNGEON_SORT.get(qid, sort)
        x.sort = sort
        x.dungeon = dungeon_name(sort)
        x.text = ' '.join(q.get('objectivesText') or [])
        sb, fb = q.get('startedBy') or {}, q.get('finishedBy') or {}
        # start / finish: creature, else object
        x.start = x.startName = None
        x.startSpawns = []
        x.startNpc = None
        x.startKind = None      # npc | object | drop (item from mobs) | loot (item from an object)
        x.startFrom = []        # for drop/loot: the mobs or objects that give the starting item
        for kind, src in ((1, N), (2, O)):
            for eid in idx(sb, kind) or []:
                e = src.get(str(eid))
                if kind == 1 and e and e.get('friendlyToFaction') == ENEMY_FLAG:
                    continue  # giver only talks to the other faction
                sp = spawns_of(e) if e else []
                if sp:
                    x.start, x.startName = densest(sp), clean(e.get('name'))
                    x.startSpawns = sp
                    # How the quest starts, for the map pin's tooltip: an NPC, or an object
                    # you click (wanted poster, book, loose dirt).
                    x.startKind = 'npc' if kind == 1 else 'object'
                    x.startNpc = eid if kind == 1 else None   # for its patrol path (gen_questdb)
                    break
            if x.start:
                break
        x.itemStart = bool(idx(sb, 3))
        x.startItem = None
        start_elite = False
        if not x.start and x.itemStart:
            for iid in idx(sb, 3) or []:
                it = I.get(str(iid))
                if not it:
                    continue
                pts, elite_pts = [], []
                mobs, elite_mobs, objs = [], [], []
                for nid in it.get('npcDrops') or []:
                    e = N.get(str(nid))
                    sp = spawns_of(e) if e else []
                    if e and (e.get('rank') or 0) == 0:
                        pts += sp
                        mobs += [mob_label(e)] if sp else []
                    elif e:
                        elite_pts += sp
                        elite_mobs += [mob_label(e)] if sp else []
                for oid in it.get('objectDrops') or []:
                    e = O.get(str(oid))
                    sp = spawns_of(e) if e else []
                    if sp:
                        pts += sp
                        objs.append(clean(e.get('name')))
                if not pts and elite_pts:
                    # Only an elite drops the starting item (Croaky's Head): keep the quest,
                    # as a group quest, instead of losing it and its map pin.
                    pts, start_elite, mobs = elite_pts, True, elite_mobs
                if pts:
                    x.start = densest(pts)
                    x.startItem = clean(it.get('name'))
                    x.startKind = 'drop' if mobs else 'loot'
                    x.startFrom = list(dict.fromkeys(n for n in (mobs or objs) if n))
                    break
        x.finish = x.finishName = None
        for kind, src in ((1, N), (2, O)):
            for eid in idx(fb, kind) or []:
                e = src.get(str(eid))
                if kind == 1 and e and e.get('friendlyToFaction') == ENEMY_FLAG:
                    continue
                sp = spawns_of(e) if e else []
                if sp and x.start and any(p[0] == x.start[0] for p in sp):
                    # NPCs with spawns in several zones (spirits, race variants): use the one
                    # in the zone the quest starts in.
                    sp = [p for p in sp if p[0] == x.start[0]]
                if sp:
                    x.finish, x.finishName = densest(sp), clean(e.get('name'))
                    break
            if x.finish:
                break
        x.preAll = list(q.get('preQuestGroup') or [])
        for p in CORR_PREREQS.get(qid, ()):
            if p not in x.preAll:
                x.preAll.append(p)
        x.preAny = list(q.get('preQuestSingle') or []) if isinstance(q.get('preQuestSingle'), list) else []
        if qid in x.preAny:
            # A list naming the quest itself is a group of race variants (Call of Earth), not a
            # real prerequisite.
            x.preAny = []
        x.exclusive = list(q.get('exclusiveTo') or []) if isinstance(q.get('exclusiveTo'), list) else []
        x.breadcrumbFor = q.get('breadcrumbForQuestId')
        x.xp = (S['xp'].get(qid_s) or [None, 0])[1] or 0
        x.xpEstimated = False
        if not x.xp:
            # Mostly quests new to Forever, which the XP table doesn't cover yet.
            x.xp, x.xpEstimated = estimated_quest_xp(lvl), True
        # Givers and turn-ins inside a dungeon have no outdoor position: the quest is picked
        # up or handed in during a run of that dungeon (Sim.inside_run), placed at its entrance.
        x.startInside = x.finishInside = x.insideStartNote = x.insideFinishNote = None
        if not x.start:
            d = inside_dungeon(sb, items=True, sort=sort)
            ent = d and dungeon_entrance(d[1])
            if ent:
                x.start, x.startInside, x.startName = ent, d[0], d[2]
                x.startKind = 'inside'
                x.insideStartNote = f"Inside {d[0]}: picked up from {d[2]}."
        if not x.finish:
            d = inside_dungeon(fb)
            ent = d and dungeon_entrance(d[1])
            if ent:
                x.finish, x.finishInside, x.finishName = ent, d[0], d[2]
                x.insideFinishNote = f"Inside {d[0]}: turned in to {d[2]}."
        # objectives
        obj = q.get('objectives') or {}
        pts, mobs, items, elite = [], [], [], start_elite
        mob_levels = []     # levels of the hostile mobs the objectives have you kill
        x.kills, x.objects, x.contested = 0, 0, None   # time model inputs
        x.farm = []         # (npc id, kills needed) per mob type the objectives have you kill
        for o in idx(obj, 1) or []:
            nid = idx(o, 1) if isinstance(o, (list, dict)) else o
            e = N.get(str(nid))
            if e and (not hostile(e) or townsfolk(e) or int(nid) in CORR_NOT_MOBS):
                # A friendly NPC is someone to speak with, not to kill: Forever records "Speak
                # with Sergeant Ulka" (Right Place, Wrong Time) as a creature objective. Counted
                # as a kill, the lone spawn read as a contested mob in a crowded camp, and the
                # route never took the step that opens Alcaz Prison for the Horde. Townsfolk
                # without faction data (Sully McCleary, Our Man in Theramore) count as friendly
                # here too, as in the area danger model.
                pts += spawns_of(e)
                x.objects += 1
                continue
            if e:
                sp = spawns_of(e)
                pts += sp
                name = clean(e.get('name'))
                mobs.append(name)
                if mob_level(e):
                    mob_levels.append(mob_level(e))
                if elite_foe(e):
                    elite = True
                few = 0 < len(sp) <= 2
                n_kill = parse_count(x.text, name, 1 if few else 8)
                x.kills += n_kill
                x.farm.append((int(nid), n_kill))
                if few:
                    x.contested = (name, len(sp))
        for kc in idx(obj, 5) or []:
            ids = kc[0] if isinstance(kc, list) and kc and isinstance(kc[0], list) else []
            # Kill credit shared by several mobs: only elite if none of them is a normal mob
            # (Forever ranks some named mobs elite inside an otherwise normal group).
            credit = [e for e in (N.get(str(nid)) for nid in ids) if e]
            normal = [e for e in credit if not elite_foe(e)]
            for e in normal or credit:
                pts += spawns_of(e)
                if mob_level(e):
                    mob_levels.append(mob_level(e))
            if credit and not normal:
                elite = True
            base = N.get(str(kc[1])) if isinstance(kc, list) and len(kc) > 1 else None
            if base:
                mobs.append(clean(base.get('name')))
        for o in idx(obj, 2) or []:
            oid = idx(o, 1) if isinstance(o, (list, dict)) else o
            e = O.get(str(oid))
            if e:
                sp = spawns_of(e)
                pts += sp
                x.objects += parse_count(x.text, clean(e.get('name')), 1)
                if 0 < len(sp) <= 2 and not x.contested:
                    x.contested = (clean(e.get('name')), len(sp))
        best_drop = None
        for o in idx(obj, 3) or []:
            iid = idx(o, 1) if isinstance(o, (list, dict)) else o
            it = I.get(str(iid))
            if not it:
                continue
            iname = clean(it.get('name'))
            m = re.search(r'(\d+)\s+(?:\w+\s+){0,3}?' + re.escape(iname.split(' ')[-1]), x.text, re.I)
            count = int(m.group(1)) if m else None
            if count is not None and str(count) in iname:
                count = None   # the number is part of the item's name ("Super Reaper 6000 Blueprints")
            rates = S['drops'].get(str(iid)) or {}
            srcs = []
            for nid in it.get('npcDrops') or []:
                e = N.get(str(nid))
                if e:
                    sp = spawns_of(e)
                    srcs.append((rates.get(str(nid), 0) or 0, len(sp), e, sp, int(nid)))
            # An item that normal mobs also drop is a solo quest: one elite named mob in the
            # loot table (Nimsy for Kobold Candles, Croaky for Bounty on Murlocs) must not make
            # it a group quest. Farm the normal sources; elite only when every source is elite.
            # Nor does an elite drop of an item you can buy or loot from objects (Bronze Tube
            # for The Touch of Zanzil: sold by 23 vendors, and the Crowd Pummeler drops it).
            normal_srcs = [s for s in srcs if not elite_foe(s[2])]
            if srcs and not normal_srcs and not it.get('vendors') and not it.get('objectDrops'):
                elite = True
            srcs = normal_srcs or srcs
            for oid in it.get('objectDrops') or []:
                e = O.get(str(oid))
                if e:
                    pts += spawns_of(e)
            if srcs:
                srcs.sort(key=lambda s: (s[0], s[1]), reverse=True)
                rate, _, e, sp, src_id = srcs[0]
                pts += sp
                mobs.append(clean(e.get('name')))
                if mob_level(e):
                    mob_levels.append(mob_level(e))
                if rate and (best_drop is None or rate < best_drop):
                    best_drop = rate
                n = count or 1
                n_kill = math.ceil(n / (rate / 100)) if rate else n * 2
                x.kills += n_kill
                x.farm.append((src_id, n_kill))
                if 0 < len(sp) <= 2 and not x.contested:
                    x.contested = (clean(e.get('name')), len(sp))
            elif it.get('objectDrops'):
                x.objects += count or 1
            items.append((iid, count))
        te = q.get('triggerEnd')
        if te and isinstance(te, list) and len(te) > 1:
            for area, coords in area_items(te[1]):
                m = area_map(area)
                for c in coords or []:
                    if m and isinstance(c, list):
                        pts.append((m, c[0], c[1], int(area)))
        x.objPoints = pts
        x.target = densest(pts) if pts else None
        x.mobs = list(dict.fromkeys(mobs))[:2]
        x.mobLevel = max(mob_levels) if mob_levels else None
        x.items = [(i, c) for i, c in items if c]
        x.drop = round(best_drop) if best_drop else None
        x.elite = elite and not x.dungeon
        x.group = x.elite
        x.hasObjectives = bool(pts) or bool(items) or bool(idx(obj, 1)) or bool(idx(obj, 2))
        quests[qid] = x
    return quests


QUESTS = build_quests()


def _grab_items_at_start():
    """Quest items lying next to the quest giver (Blueleaf Tubers: the Crate With Holes and the
    Snufflenose Owner's Manual sit beside Mebok Mizzyrix). The accept step says to take them,
    since nothing else does. Only when the quest has other work too: when collecting things
    beside the giver is the whole quest (Cactus Apple Surprise), its own step covers it."""
    for q in QUESTS.values():
        q.grabItems = []
        if not q.start:
            continue
        obj = (Q.get(str(q.id)) or {}).get('objectives') or {}
        src = (Q.get(str(q.id)) or {}).get('sourceItemId')
        here, elsewhere = [], bool(idx(obj, 1) or idx(obj, 2) or idx(obj, 5))
        for entry in idx(obj, 3) or []:
            iid = entry[0] if isinstance(entry, list) and entry else entry
            if not isinstance(iid, int) or iid == src:
                continue
            it = I.get(str(iid)) or {}
            at_giver = any(
                m == q.start[0] and math.hypot(x - q.start[1], y - q.start[2]) <= 2
                for oid in it.get('objectDrops') or []
                for m, x, y, _ in spawns_of(O.get(str(oid)) or {}))
            if at_giver:
                here.append(clean(it.get('name')))
            else:
                elsewhere = True
        if elsewhere:
            q.grabItems = list(dict.fromkeys(n for n in here if n))


_grab_items_at_start()
# Follow-ups given by an NPC with spawns in several zones (Minor Manifestation of Earth):
# start at the copy in the zone where the previous quest ended.
for _q in QUESTS.values():
    _maps = {p[0] for p in _q.startSpawns}
    if len(_maps) > 1:
        for _p in _q.preAll + _q.preAny:
            _f = QUESTS[_p].finish if _p in QUESTS else None
            if _f and _f[0] in _maps:
                _q.start = densest([p for p in _q.startSpawns if p[0] == _f[0]])
                break

# ---------------------------------------------------------------- area danger
# How dangerous a spot is: the level of the hostile normal mobs living around it. A talk-only
# quest (Resting in Pieces' Talking Head inside Fenris Keep) has no objective level of its
# own, so without this a level 13 character gets sent through level 16-19 Rot Hides. The
# route doesn't go to a pickup, objective area or turn-in until it's within DANGER_MARGIN
# levels of that spot's danger.
DANGER_RADIUS = 2.5     # map units (percent of the zone map) around the spot
DANGER_MARGIN = 1       # go there once your level is at least danger - this
DANGER_FLOOR = 8        # starting areas mix level 1 quests with level 5 mobs by design
OBJECTIVE_MARGIN = 1    # solo quest objectives at most this many levels above you
DUNGEON_OBJECTIVE_MARGIN = 2


def pickup_lead(L):
    """How many levels above you a (non-dungeon) quest may be when picked up. With
    objectives at most OBJECTIVE_MARGIN above you, a wider lead fills the log with quests
    that can't be done yet, and from the 40s the route grinds instead of travelling."""
    return 4 if L < 30 else 3 if L < 40 else 2


_HOSTILE_SPAWNS = collections.defaultdict(list)    # map -> [(x, y, level, npc id)]


# Capitals (by area). No open-world mobs live there.
CAPITALS = {1637, 1638, 1497, 1519, 1537, 1657}
# Objectives that are all inside a capital:
# - a quest filed under a dungeon is done in the city, not on a run (Unending Torment's later
#   steps: reagents from Undercity vendors, Othmar's body in the Undercity, filed under Ruins
#   of Lordaeron). Without this each one got its own run.
# - a single-spawn NPC or object there is scripted (Sylvanas, Othmar's body, an incense burner),
#   not a farmed target: no respawn wait in the time model.
for _q in QUESTS.values():
    if _q.objPoints and all(p[3] in CAPITALS for p in _q.objPoints):
        _q.dungeon = None
        _q.contested = None
for _nid, _e in N.items():
    if (_e.get('rank') or 0) != 0:
        continue    # elites and rares: rare spawns, and named elites are their own quests
    if townsfolk(_e) or int(_nid) in CORR_NOT_MOBS:
        continue
    _lvl = mob_level(_e)
    if not _lvl:
        continue
    for _m, _x, _y, _a in spawns_of(_e):
        if _a in CAPITALS:
            continue    # city NPCs with no faction data (vendors, trainers, mount models) aren't mobs
        _HOSTILE_SPAWNS[_m].append((_x, _y, _e.get('minLevel'), _nid))
_DANGER_CACHE = {}


def area_danger(pt):
    """Median minimum level of the hostile normal mob types around a point (None if
    fewer than two types live there)."""
    if not pt:
        return None
    key = (pt[0], round(pt[1]), round(pt[2]))
    if key not in _DANGER_CACHE:
        levels = {}
        for x, y, lvl, nid in _HOSTILE_SPAWNS.get(pt[0], ()):
            if abs(x - pt[1]) <= DANGER_RADIUS and abs(y - pt[2]) <= DANGER_RADIUS                     and math.hypot(x - pt[1], y - pt[2]) <= DANGER_RADIUS:
                levels[nid] = lvl
        vals = sorted(levels.values())
        _DANGER_CACHE[key] = vals[(len(vals) - 1) // 2] if len(vals) >= 2 else None
    return _DANGER_CACHE[key]


for _q in QUESTS.values():
    _d = [area_danger(p) for p in (_q.start, _q.target, _q.finish)]
    _d = [d for d in _d if d]
    _q.danger = max(_d) if _d else None


def _farm_spots():
    """How crowded each kill objective is around its target: few targets mean waiting for
    respawns, and many other mobs there mean fighting through them (Elemental War: 5 Burning
    Ravagers for ~15 kills among dozens of Bloodfury harpies)."""
    for q in QUESTS.values():
        q.farmNear, q.crowd = [], 0
        t = q.target
        if not t or not q.farm:
            continue
        ids = set()
        for nid, need in q.farm:
            e = N.get(str(nid)) or {}
            near = [p for p in spawns_of(e)
                    if p[0] == t[0] and math.hypot(p[1] - t[1], p[2] - t[2]) <= FARM_RADIUS]
            if len(near) > 2:      # one or two spawns: the contested rule covers it
                q.farmNear.append((len(near), need))
            if near:
                ids.add(nid)
        if not ids:
            continue
        mine = others = 0
        for x, y, _, nid in _HOSTILE_SPAWNS.get(t[0], ()):
            if math.hypot(x - t[1], y - t[2]) <= CROWD_RADIUS:
                if int(nid) in ids:
                    mine += 1
                else:
                    others += 1
        q.crowd = min(max(0, others / max(mine, 1) - CROWD_FREE), CROWD_CAP)


_farm_spots()

# Quests whose giver (or start item) is inside a dungeon, by dungeon: picked up during a run.
INSIDE_STARTS = collections.defaultdict(list)
for _q in sorted(QUESTS.values(), key=lambda q: (q.level, q.id)):
    if _q.startInside:
        INSIDE_STARTS[_q.startInside].append(_q)


def entrance_of(dname):
    """Entrance of a dungeon by name (quests handed in inside may not belong to its sort)."""
    for key, v in S['dungeons'].items():
        if idx(v, 1) == dname:
            ent = dungeon_entrance(int(key))
            if ent:
                return ent
    return None


# ---------------------------------------------------------------- flight masters
FMS = []
for nid, name in FP_NODES.items():
    e = N.get(str(nid))
    if e:
        sp = spawns_of(e)
        if sp:
            FMS.append({'id': nid, 'node': name, 'loc': sp[0]})


# Innkeepers (for hearthstone steps), named after the nearest flight path town when close.
INNS = []
for nid, e in N.items():
    if (e.get('npcFlags') or 0) & 128 and e.get('subName') == 'Innkeeper' and e.get('friendlyToFaction') != ENEMY_FLAG:
        sp = spawns_of(e)
        if sp:
            INNS.append({'id': int(nid), 'name': clean(e.get('name')), 'loc': sp[0], 'town': None})


def _name_inns():
    for inn in INNS:
        near = [(math.hypot(fm['loc'][1] - inn['loc'][1], fm['loc'][2] - inn['loc'][2]), fm['node'])
                for fm in FMS if fm['loc'][0] == inn['loc'][0]]
        near = [x for x in near if x[0] <= 12]
        inn['town'] = min(near)[1] if near else ZONE_NAMES.get(inn['loc'][3], 'the inn')


# Class trainers friendly to this faction (WoW: Forever adds e.g. Undead Paladins and
# Dwarf Shamans, so classes come from the data, not Classic's race/class table).
CLASS_NAMES = ['Warrior', 'Paladin', 'Hunter', 'Rogue', 'Priest', 'Shaman', 'Mage', 'Warlock', 'Druid']
# A starting zone and its capital count as one place for class quests (trainers send you
# between the two).
_HOME = [(1411, 1454), (1412, 1456), (1420, 1458), (1429, 1453), (1426, 1455), (1438, 1457)]
HOME_MAPS = {}
for _z, _c in _HOME:
    HOME_MAPS[_z] = HOME_MAPS[_c] = {_z, _c}
TRAINERS = collections.defaultdict(list)     # class -> [{name, loc, town}]
for nid, e in N.items():
    sub = e.get('subName') or ''
    cls = sub[:-len(' Trainer')] if sub.endswith(' Trainer') else None
    if cls in CLASS_NAMES and e.get('friendlyToFaction') != ENEMY_FLAG:
        for loc in spawns_of(e)[:1]:
            TRAINERS[cls].append({'name': clean(e.get('name')), 'loc': loc, 'town': None})


def continent(area):
    if area in KALIMDOR:
        return 'K'
    if area in EASTERN:
        return 'E'
    return '?'


# Islands off both continents and how to leave or reach them (Forever's Zephras Isle).
ISLAND_CROSSING = {
    16593: {'Horde': 'take the portal from Zephras Isle to Orgrimmar',
            'Alliance': 'take the Skyborne Portal to Stormwind'},
}


# Direct boats between a zone and the other continent, per faction: zone -> text. Forever's
# Riverglades (Eastern Kingdoms) has a Horde boat to Tanaris.
ZONE_BOATS = {
    16591: {'Horde': 'take the boat between Tanaris and Riverglades'},
}


def crossing_text(pos, area):
    for island in (pos[3] if pos else None, area):
        text = ISLAND_CROSSING.get(island, {}).get(FACTION)
        if text:
            return text
    for zone in (pos[3] if pos else None, area):
        text = ZONE_BOATS.get(zone, {}).get(FACTION)
        if text:
            return text
    return CFG['crossing']


def dist(a, b):
    if a is None or b is None:
        return 1e9
    if a[0] != b[0]:
        return 400 if continent(a[3]) == continent(b[3]) else 900
    return math.hypot(a[1] - b[1], a[2] - b[2])


_name_inns()


def _name_trainers():
    for lst in TRAINERS.values():
        for t in lst:
            near = [(math.hypot(fm['loc'][1] - t['loc'][1], fm['loc'][2] - t['loc'][2]), fm['node'])
                    for fm in FMS if fm['loc'][0] == t['loc'][0]]
            near = [x for x in near if x[0] <= 12]
            area = t['loc'][3]
            t['town'] = (ZONE_NAMES.get(area) if area in CAPITALS else None) or (min(near)[1] if near else None) \
                or ZONE_NAMES.get(area, 'town')


_name_trainers()

CAPITAL_MAPS = {m for m in (area_map(a) for a in CAPITALS) if m}
# A quest giver this close (map percent) to where you stand is in the same town.
HUB_RADIUS = 4
# A quest giver this close to a flight master is named after that town; further out, the zone.
PLACE_RADIUS = 5


def place_name(loc):
    """Town or zone a quest giver stands in, shown next to the quest name ("Ratchet",
    "Thunder Bluff", "The Barrens"), so a step that sends you to another town says so."""
    if not loc:
        return None
    area = loc[3] if len(loc) > 3 else None
    if area in CAPITALS:
        return ZONE_NAMES.get(area)
    near = [(math.hypot(fm['loc'][1] - loc[1], fm['loc'][2] - loc[2]), fm['node'])
            for fm in FMS if fm['loc'][0] == loc[0]]
    near = [x for x in near if x[0] <= PLACE_RADIUS]
    if near:
        return min(near)[1]
    return ZONE_NAMES.get(area)


def same_hub(a, b):
    """Two quest givers you'd visit on one stop: the same capital, or a few steps apart."""
    if a is None or b is None or a[0] != b[0]:
        return False
    return a[0] in CAPITAL_MAPS or math.hypot(a[1] - b[1], a[2] - b[2]) <= HUB_RADIUS
# Class quests per class: done as class-only side trips at training visits (most start at or
# near the trainer). Dungeon/raid ones and level-60 endgame quests are left out; the level-40
# mount quests stay in.
CLASS_QUESTS = {}
for _q in QUESTS.values():
    # Summoning trials (The Binding) and items handed over by NPCs have nothing to point at:
    # the work happens at or near the quest giver.
    if _q.classes and _q.hasObjectives and not _q.target and _q.start:
        _q.target, _q.targetAtStart = _q.start, True
for _cls in TRAINERS:
    _bit = CLASS_BITS.get(_cls.upper(), 0)
    CLASS_QUESTS[_cls] = sorted(
        (q for q in QUESTS.values() if q.classes & _bit and not q.dungeon and q.level <= 58
         and q.start and q.finish and (q.target or not q.hasObjectives) and q.id not in CORR_SKIP),
        key=lambda q: (q.minLevel, q.level, q.id))
TRAIN_EVERY = 2          # train when passing a trainer this many levels after the last visit
TRAIN_TRIP_AFTER = 4     # make a dedicated trip once this many levels have gone untrained
VALLEY_CAP_LEVEL = 6     # starting-area trainers only teach up to here
VALLEY_POINTS = []       # first quest giver of each starting area (filled in main)

# Value of finishing a chain step: XP of the quests it unlocks counts partly toward it.
FOLLOW_XP = collections.Counter()
for _q in QUESTS.values():
    for _p in set(_q.preAll) | set(_q.preAny):
        FOLLOW_XP[_p] += _q.xp
for _q in QUESTS.values():
    if _q.breadcrumbFor and _q.breadcrumbFor in QUESTS:
        FOLLOW_XP[_q.id] += QUESTS[_q.breadcrumbFor].xp

# Quests that (through their chain) unlock a dungeon quest: the Defias Brotherhood chain
# leads into The Deadmines, so it's worth doing even when its own steps are slow.
_BREADCRUMBS = collections.defaultdict(set)    # quest -> breadcrumbs leading to it
for _q in QUESTS.values():
    if _q.breadcrumbFor:
        _BREADCRUMBS[_q.breadcrumbFor].add(_q.id)
DUNGEON_FEEDERS = collections.defaultdict(set)   # quest -> dungeon quests its chain leads to
_frontier = {q.id: {q.id} for q in QUESTS.values() if q.dungeon}
for _ in range(FEEDER_DEPTH):
    _prev = collections.defaultdict(set)
    for _qid, _ts in _frontier.items():
        for _p in set(QUESTS[_qid].preAll) | set(QUESTS[_qid].preAny) | _BREADCRUMBS[_qid]:
            if _p in QUESTS and not QUESTS[_p].dungeon and not _ts <= DUNGEON_FEEDERS[_p]:
                _prev[_p] |= _ts
    for _p, _ts in _prev.items():
        DUNGEON_FEEDERS[_p] |= _ts
    _frontier = _prev
    if not _frontier:
        break
DUNGEON_FEEDERS = dict(DUNGEON_FEEDERS)
# Dungeon quest -> later quests of the same dungeon its chain opens (transitively).
DUNGEON_FOLLOWONS = collections.defaultdict(set)
for _q in QUESTS.values():
    if _q.dungeon:
        for _p in set(_q.preAll) | set(_q.preAny):
            if _p in QUESTS and QUESTS[_p].dungeon == _q.dungeon:
                DUNGEON_FOLLOWONS[_p].add(_q.id)
for _ in range(FEEDER_DEPTH):
    _grew = False
    for _p, _fs in DUNGEON_FOLLOWONS.items():
        _more = set().union(*(DUNGEON_FOLLOWONS.get(f, set()) for f in _fs)) - _fs - {_p}
        if _more:
            _fs |= _more
            _grew = True
    if not _grew:
        break
DUNGEON_FOLLOWONS = dict(DUNGEON_FOLLOWONS)


def feeds_dungeon(q, dname):
    return any(QUESTS[t].dungeon == dname for t in DUNGEON_FEEDERS.get(q.id, ()))


def dungeon_work(q):
    return bool(q.dungeon) or q.id in DUNGEON_FEEDERS


def in_enemy_territory(q):
    """Starts, ends or is done in the other faction's home zones (see TERRITORY). A pickup or
    turn-in inside a dungeon sits at its entrance, which says nothing about whose quest it is:
    the run goes there anyway (the Horde's Titan Relic from Excavation Site: Wetlands, handed
    in at Thunder Bluff; Grime-Encrusted Ring, picked up and handed in inside Gnomeregan).
    An entrance inside the other faction's capital still counts (Ruins of Lordaeron, under the
    Undercity)."""
    def entrance_ok(p, inside):
        return inside and p and p[3] not in CAPITALS
    start = None if entrance_ok(q.start, getattr(q, 'startInside', None)) else q.start
    finish = None if entrance_ok(q.finish, getattr(q, 'finishInside', None)) else q.finish
    return any(p and p[3] in ENEMY_TERRITORY for p in (start, q.target, finish))


def dungeon_priority(q):
    """Dungeon work the route goes out of its way for."""
    return dungeon_work(q) and not in_enemy_territory(q)


def travel_seconds(a, b, L):
    if a is None or b is None:
        return 0
    if a[0] != b[0]:
        return ZONE_WALK_SECONDS if continent(a[3]) == continent(b[3]) else CROSSING_SECONDS
    return math.hypot(a[1] - b[1], a[2] - b[2]) * YARDS_PER_MAP_UNIT / speed(L)


def objective_seconds(q, L):
    spk = seconds_per_kill(L)
    secs = (q.kills * spk + min(q.objects, 30) * OBJECT_SECONDS
            + (RESPAWN_WAIT_SECONDS if q.contested else 0))
    # Fewer targets than kills: kill them all, then wait out the rest of each respawn.
    for n, need in getattr(q, 'farmNear', ()):
        if need > n:
            secs += min(math.ceil(need / n) - 1, FARM_ROUNDS) * max(0, RESPAWN_SECONDS - n * spk)
    # Targets mixed in with many other mobs: some of those have to be fought too.
    secs += q.kills * getattr(q, 'crowd', 0) * CROWD_PULLS * spk
    return secs


def xp_mult(q, L):
    gap = L - q.level
    return 1 if gap < 6 else 0.2 if gap >= 10 else 1 - (gap - 5) * 0.2


def quest_rate(q, L):
    """Estimated XP per second for doing this quest: reward + kills along the way + part of
    what it unlocks, over objective time + the detour it adds (half, since trips are shared)."""
    detour = 0.5 * (travel_seconds(q.start, q.target or q.start, L) + travel_seconds(q.target or q.start, q.finish, L))
    seconds = objective_seconds(q, L) + detour + 2 * QUEST_NPC_SECONDS
    value = q.xp * xp_mult(q, L) + q.kills * kill_xp(L) + 0.5 * FOLLOW_XP.get(q.id, 0)
    return value / max(seconds, 30)


def _typical_rates():
    out = {}
    pool = [q for q in QUESTS.values() if q.start and q.finish and not q.classes and not q.elite
            and not q.dungeon and (q.target or not q.hasObjectives)]
    for L in range(1, 61):
        rates = sorted(quest_rate(q, L) for q in pool if L - 2 <= q.level <= L + 3)
        out[L] = rates[len(rates) // 2] if rates else 0
    return out


TYPICAL_RATE = _typical_rates()


# ---------------------------------------------------------------- simulation
def grey_gap(L):
    return 5 if L < 10 else 6 if L < 20 else 7 if L < 30 else 8 if L < 40 else 9


class Sim:
    def __init__(self, race_mask, level=1, pos=None, done=None, learned=None, banned=None, prior=None, keep=None):
        self.race_mask = race_mask
        # Quests some starter guide already covered. The shared route never repeats them;
        # anything that needs one of them is optional (other races never had it).
        self.prior = set(prior or ())
        self.uncertain = set()
        self.cprior = {}              # class -> class quests some starter already covered
        # Quests a previous pass had to drop, and corrections.json 'skip' (the shared route
        # never got those before 2026-12-03: only starters and class quests did).
        self.banned = set(banned or ()) | CORR_SKIP
        self.keep = dict(keep or {})      # dropped dungeon chain step -> levels past its own to take it
        self._dest_cache = {}
        self.dropped = set()
        self.L, self.xp = level, 0
        self.pos = pos
        self.done = set(done or ())
        self.active = {}          # qid -> {'complete': bool}
        self.learned = set(learned or ())
        self.steps = []           # (line, level) tuples
        self.carried_dungeon = collections.defaultdict(set)
        self.errand = None            # map to collect dungeon quests from next
        self.fetched = set()          # (dungeon, map, level) fetch trips already made
        self.maps_visited = set()
        self.t = 0.0                  # simulated /played seconds
        self.bind = None              # inn your hearthstone is set to
        self.hearth_ready = 0.0
        self.slow = set()             # quests skipped as not worth the time
        self.level_times = {}
        self.trained = {c: 1 for c in TRAINERS}   # class -> level when last trained
        self.cdone = collections.defaultdict(set)   # class -> class quests done (incl. starters)
        self.cblock_maps = set()
        self.talent_note = set()
        self.dual_note = set()
        self.dungeon_only = False     # after 60: only dungeon quests and the chain steps to them

    # -- rules
    def race_ok(self, q):
        return not q.races or (q.races & self.race_mask)

    def eligible(self, q, for_route=True):
        if self.has(q.id) or q.id in self.active or q.id in self.banned or not self.race_ok(q) or q.classes:
            return False
        if not q.start or not q.finish:
            return False
        if in_enemy_territory(q):
            return False
        if q.elite and q.level > self.L:
            return False        # group quests only once you're at their level
        if q.id in self.keep and self.L < q.level + self.keep[q.id]:
            return False        # dropped by an earlier pass: take it once you can finish it
        if q.dungeon and q.level > MAX_DUNGEON_QUEST_LEVEL:
            return False
        if q.minLevel > self.L or (q.maxLevel and self.L > q.maxLevel):
            return False
        if q.level < self.L - grey_gap(self.L):
            return False
        if q.danger and q.danger >= DANGER_FLOOR and not q.dungeon and self.L < q.danger - DANGER_MARGIN:
            return False        # the pickup, objectives or turn-in sit among mobs above your level
        if any(not self.has(p) for p in q.preAll):
            return False
        if q.preAny and not any(self.has(p) for p in q.preAny):
            return False
        if any(self.has(e) or e in self.active for e in q.exclusive):
            return False
        if q.breadcrumbFor and (self.has(q.breadcrumbFor) or q.breadcrumbFor in self.active):
            return False
        if q.hasObjectives and not q.target and not q.dungeon:
            return False
        return True

    def has(self, qid):
        return qid in self.done or qid in self.prior

    def worthwhile(self, q):
        """New pickups should still be worth the time at this level."""
        # Dungeon work stays until it goes grey (eligible): see dungeon_errand's last chance.
        if not (q.level >= self.L - 5 or any(self.has(p) for p in q.preAll + q.preAny)
                or dungeon_work(q)):
            return False
        if q.dungeon and q.level > self.L + 5:
            return False            # don't carry dungeon quests for ages
        if q.dungeon and self.L < DUNGEON_MIN_LEVEL.get(q.dungeon, 0) - 5:
            return False            # nor long before you can run the dungeon
        if not q.dungeon and q.level > self.L + pickup_lead(self.L):
            return False
        # Mobs that are grey for you give no XP and the quest reward is all that's left: skip it
        # (killing level 10s at 16 in the Barrens). Dungeon work stays.
        if q.mobLevel and not dungeon_work(q) and q.mobLevel <= self.L - grey_gap(self.L):
            self.slow.add(q.id)
            return False
        # Not worth the time compared with other quests at this level: skip it so the route
        # fills the time with better ones. Dungeon quests and the chains leading to them stay.
        if not dungeon_work(q) and q.hasObjectives and quest_rate(q, self.L) < WORTH_RATIO * TYPICAL_RATE[self.L]:
            self.slow.add(q.id)
            return False
        if q.dungeon:
            return True    # the run takes you there anyway; turn-ins in capitals are on the way
        if self.dungeon_only:
            return True    # after 60 the trip is made for the dungeon quest the chain leads to
        if any(QUESTS[t].start and QUESTS[t].start[0] == q.finish[0] for t in DUNGEON_FEEDERS.get(q.id, ())):
            return True    # its turn-in is where the dungeon quest starts: that's the point of the
                           # trip (Down the Scarlet Path from Desolace to Southshore, for Scarlet
                           # Monastery's In the Name of the Light)
        # Quests that send you to other maps (objectives or turn-in) are only taken when
        # those maps are places we'd go anyway: they have a few quests for our level.
        for m in {q.finish[0], q.target[0] if q.target else q.start[0]}:
            if m != q.start[0] and not self.destination_ok(m, q.id):
                return False
        return True

    def destination_ok(self, mapID, exclude=None):
        key = (mapID, self.L)
        if key not in self._dest_cache:
            self._dest_cache[key] = sum(
                1 for o in self.map_quests.get(mapID, ())
                if o.id != exclude and self.L - 2 <= o.level <= self.L + 5 and self.race_ok(o)
                and not o.classes and not o.elite and o.start and not in_enemy_territory(o)) >= 4
        return self._dest_cache[key]

    def can_do_objectives(self, q):
        """Solo objectives at most OBJECTIVE_MARGIN levels above you (players found 2 too
        many: Desolace at 31 among level 33-35 mobs). Dungeon quests are group content, done
        on the run, so they keep the wider margin."""
        if self.L < 10:
            margin = 3
        elif q.dungeon:
            margin = DUNGEON_OBJECTIVE_MARGIN
        else:
            margin = OBJECTIVE_MARGIN
        return q.level <= self.L + margin

    def quick(self, q, mapID):
        """Can be finished right here, right now (used when the log is nearly full)."""
        return not q.hasObjectives or (q.target and q.target[0] == mapID and self.can_do_objectives(q))

    # -- clock and hearthstone
    def go(self, loc):
        if loc is not None and self.pos is not None:
            self.t += travel_seconds(self.pos, loc, self.L)
        self.pos = loc

    def hearth_ready_now(self):
        return self.bind is not None and self.t >= self.hearth_ready

    def use_hearth(self):
        self.emit(f"[H {self.bind['town']}]")
        self.t += HEARTH_SECONDS
        self.hearth_ready = self.t + HEARTH_COOLDOWN
        self.pos = self.bind['loc']

    def maybe_hearth_to(self, loc):
        """Hearth instead of running when the next stop is at your inn's town and far away."""
        if not self.hearth_ready_now() or loc is None or self.pos is None:
            return
        inn = self.bind['loc']
        if loc[0] != inn[0] or math.hypot(loc[1] - inn[1], loc[2] - inn[2]) > 12:
            return
        if self.pos[0] != inn[0] or math.hypot(self.pos[1] - loc[1], self.pos[2] - loc[2]) >= 45:
            self.use_hearth()

    def consider_bind(self, mapID):
        """Make the inn at this zone's main quest hub your home while there's real work here."""
        if self.bind and self.bind['loc'][0] == mapID:
            return
        if self.zone_score(mapID) < 0.6 * XP_TO_LEVEL[min(self.L, 59) - 1]:
            return
        starts = [q.start for q in self.map_quests.get(mapID, ()) if self.eligible(q)]
        hub = densest(starts) if starts else None
        inns = [i for i in INNS if i['loc'][0] == mapID]
        if not hub or not inns:
            return
        inn = min(inns, key=lambda i: math.hypot(i['loc'][1] - hub[1], i['loc'][2] - hub[2]))
        if math.hypot(inn['loc'][1] - hub[1], inn['loc'][2] - hub[2]) > 15:
            return
        self.go(inn['loc'])
        self.emit(f"[S {inn['town']} | {self.at(inn['loc'])}]")
        self.emit(f"Talk to {inn['name']} and make this inn your home.")
        self.t += QUEST_NPC_SECONDS
        self.bind = inn

    # -- class training
    def trainer_ok(self, t):
        if self.L <= VALLEY_CAP_LEVEL:
            return True
        loc = t['loc']
        return not any(v[0] == loc[0] and math.hypot(v[1] - loc[1], v[2] - loc[2]) <= 18 for v in VALLEY_POINTS)

    def emit_training(self, cls, t, trip):
        cf = cls.upper()
        self.emit(f"[R {cls} - {t['town']} | {self.at(t['loc'])}; class={cf}]")
        if trip:
            self.emit(f"Time to train: head to {t['name']} in {t['town']} for your new {cls} spells. "
                      f"The arrow takes you back to the route afterwards.")
        else:
            self.emit(f"{t['name']} is right here: pick up your new {cls} spells.")
        if self.L >= 10 and cls not in self.talent_note:
            self.talent_note.add(cls)
            self.emit("You have talent points from level 10 on: spend them (changing them later needs a trainer in a major city).")
        if self.L >= 40 and cls not in self.dual_note:
            self.dual_note.add(cls)
            self.emit("Dual Specialization can now be bought from your class trainer in a major city.")
        self.trained[cls] = self.L
        self.class_quest_block(cls, at=t['loc'])

    def class_has(self, cls, qid):
        return qid in self.cdone[cls] or self.has(qid)

    def class_quests_ready(self, cls, at=None):
        """Class quests this class can start now (level, race, chain all OK). With `at`, quests
        that start a chain must be a short trip from there (follow-ups go wherever they lead)."""
        out = []
        started = {(QUESTS[i].name, QUESTS[i].level) for i in self.cdone[cls]
                   if i in QUESTS and not QUESTS[i].preAll and not QUESTS[i].preAny}
        for q in CLASS_QUESTS.get(cls, ()):
            if q.id in self.cdone[cls] or q.id in self.banned or not self.race_ok(q):
                continue
            starter = not q.preAll and not q.preAny
            # Several races get their own copy of a quest (Taming the Beast, Call of Water):
            # one is enough.
            if starter and (q.name, q.level) in started:
                continue
            if at and q.start[0] not in HOME_MAPS.get(at[0], {at[0]}) and \
                    not (self.pos and q.start[0] == self.pos[0]) and q.start[0] not in self.cblock_maps:
                # Another zone: only a follow-up that picks up where its previous quest ended.
                # (Forever's data often lists every race's version for all races; the zone the
                # quest starts in is what tells them apart.)
                ends = [QUESTS[p].finish for p in q.preAll + q.preAny
                        if p in QUESTS and QUESTS[p].finish and self.class_has(cls, p)]
                if starter or not any(e[0] == q.start[0] for e in ends):
                    continue
            if q.minLevel > self.L or q.level > self.L + 3:
                continue
            if any(not self.class_has(cls, p) for p in q.preAll):
                continue
            if q.preAny and not any(self.class_has(cls, p) for p in q.preAny):
                continue
            if any(self.class_has(cls, e) for e in q.exclusive):
                continue
            out.append(q)
        return out

    def class_quest_block(self, cls, at=None):
        """Emit every class quest (and follow-ups) available now, as class-only steps."""
        cf = cls.upper()
        self.cblock_maps = set()   # zones this block's quests sent you to (breadcrumbs lead on)
        for _ in range(150):
            ready = self.class_quests_ready(cls, at=at)
            if not ready:
                return
            for q in ready[:1]:   # one at a time: each one done changes what's ready next
                pre = [p for p in q.preAll if self.class_has(cls, p)] + \
                      [p for p in q.preAny if self.class_has(cls, p)][:1]
                inherited = any(p in self.prior or p in self.cprior.get(cls, ()) for p in pre)
                tail = f"; class={cf}{self.race_key(q)}"
                opt = '; opt' if (q.group or inherited or q.breadcrumbFor) else ''
                prestr = ('; pre=' + ','.join(map(str, pre))) if pre else ''
                if q.exclusive:
                    prestr += '; ex=' + ','.join(map(str, sorted(q.exclusive)))
                self.emit(f"[A {q.id} {q.name} | {self.at(q.start)}{prestr}{opt}{self.place_key(q.start)}{tail}]")
                if q.startItem:
                    self.emit(f"Starts from {q.startItem}, which drops in this area.")
                if q.group:
                    self.emit("Group quest (elite enemies) - optional; skipped if you don't take it.")
                if q.hasObjectives and q.target:
                    opts = [self.at(q.target)]
                    if q.mobs:
                        opts.append('mob=' + ' / '.join(q.mobs))
                    if q.items:
                        opts.append('item=' + ','.join(f"{i}:{c}" for i, c in q.items))
                        if q.drop and q.drop < 100:
                            opts.append(f'drop={q.drop}')
                    self.emit(f"[C {q.id} {q.name} | {'; '.join(opts)}{opt}{tail}]")
                    if getattr(q, 'targetAtStart', False):
                        self.emit("Done near the quest giver: follow the quest text (summon, use the item or talk to the NPC).")
                    if q.contested:
                        name, n = q.contested
                        spots = 'one spawn point' if n == 1 else f'{n} spawn points'
                        self.emit(f"{name} has only {spots}. If others are waiting for it, group up to share it.")
                self.emit(f"[T {q.id} {q.name} | {self.at(q.finish)}{opt}{self.place_key(q.finish)}{tail}]")
                self.cdone[cls].add(q.id)
                self.cblock_maps.add(q.finish[0])

    def train_nearby(self):
        """Classes that are due and have a trainer within a short walk."""
        if not self.pos:
            return
        for cls, lst in TRAINERS.items():
            near = [t for t in lst if t['loc'][0] == self.pos[0] and self.trainer_ok(t)
                    and math.hypot(t['loc'][1] - self.pos[1], t['loc'][2] - self.pos[2]) <= 12]
            if not near:
                continue
            due = self.L - self.trained[cls] >= TRAIN_EVERY or \
                (self.L > self.trained[cls] and self.class_quests_ready(cls, at=near[0]['loc']))
            if due:
                self.emit_training(cls, near[0], trip=False)

    def train_trips(self):
        """Before leaving a zone: send classes that haven't trained in a while to their trainer."""
        if not self.pos:
            return
        for cls, lst in TRAINERS.items():
            ok = [t for t in lst if self.trainer_ok(t)]
            if continent(self.pos[3]) == '?':
                # On an island start (Zephras Isle) only its own trainers count: a class it has
                # no trainer for isn't one that race can play, so no trip off the island.
                ok = [t for t in ok if t['loc'][0] == self.pos[0]]
            if not ok:
                continue
            t = min(ok, key=lambda t: (travel_seconds(self.pos, t['loc'], self.L),
                                       0 if t['loc'][3] in CAPITALS else 1))
            due = self.L - self.trained[cls] >= TRAIN_TRIP_AFTER or \
                (self.L > self.trained[cls] and self.class_quests_ready(cls, at=t['loc']))
            if due:
                self.emit_training(cls, t, trip=True)

    # -- emit
    def emit(self, line):
        # Second element: the level the simulated player has when reaching this step,
        # with the fraction of the current level (12.4 = level 12, 40% of the way to 13).
        # Capped below .95 so it never rounds up: 41.0 always means level 41 (a run at 40 with
        # 99% XP showed 41.0, and the dungeon audit took level 41 quests as available there).
        frac = self.xp / XP_TO_LEVEL[self.L - 1] if self.L < 60 else 0
        self.steps.append((line, round(self.L + min(frac, 0.94), 1)))

    def at(self, loc):
        return f"at={loc[1]},{loc[2]},{loc[0]}"

    def add_xp(self, amount):
        self.xp += amount
        while self.L < 60 and self.xp >= XP_TO_LEVEL[self.L - 1]:
            self.xp -= XP_TO_LEVEL[self.L - 1]
            self.L += 1
            self.level_times[self.L] = self.t

    def race_key(self, q):
        """Race (and, for quests that leave a class out, class) filters for a step."""
        out = ''
        if getattr(q, 'classList', None):
            out += '; class=' + ','.join(q.classList)
        if not q.races or (q.races & FMASK) == FMASK:
            return out
        names = [RACE_NAME[r] for r, b in RACE_BITS.items() if (q.races & b) and (b & FMASK)]
        return out + '; race=' + ','.join(names)

    def place_key(self, loc):
        """'; place=Ratchet': the town or zone of a quest giver, shown next to the name."""
        name = place_name(loc)
        return f'; place={name}' if name else ''

    # -- actions
    def danger_key(self, *points):
        """'; danger=N' when a spot's mobs are at or above the route's level here, so the
        addon can warn a player who is behind the route's pace."""
        d = max((area_danger(p) or 0) for p in points if p) if any(points) else 0
        return f'; danger={d}' if d and d >= DANGER_FLOOR and d >= self.L + 1 else ''

    def accept(self, q):
        self.go(q.start)
        self.t += QUEST_NPC_SECONDS
        opts = [self.at(q.start)]
        pre = [p for p in q.preAll if self.has(p)] + [p for p in q.preAny if self.has(p)][:1]
        if pre:
            opts.append('pre=' + ','.join(map(str, pre)))
        if q.exclusive:
            # Either/or quests: the addon treats this one as done once you have another
            # (the game never flags the guide's version).
            opts.append('ex=' + ','.join(map(str, sorted(q.exclusive))))
        if any(p in self.prior or p in self.uncertain for p in pre):
            self.uncertain.add(q.id)
        if q.breadcrumbFor or q.group or q.id in self.uncertain:
            opts.append('opt')
        extra = self.danger_key(q.start, q.target, q.finish) + self.race_key(q)
        self.emit(f"[A {q.id} {q.name} | {'; '.join(opts)}{self.place_key(q.start)}{extra}]")
        if q.id in CORR_NOTES:
            self.emit(clean(CORR_NOTES[q.id]))
        if q.grabItems:
            names = q.grabItems[0] if len(q.grabItems) == 1 else \
                ', '.join(q.grabItems[:-1]) + ' and ' + q.grabItems[-1]
            them = 'it' if len(q.grabItems) == 1 else 'them'
            self.emit(f"Also pick up the {names} lying next to the quest giver: the quest needs {them}.")
        if q.startItem:
            self.emit(f"Starts from {q.startItem}, which drops in this area.")
        if q.group:
            self.emit("Group quest (elite enemies) - optional; the guide skips it if you don't take it.")
        self.active[q.id] = {'complete': not q.hasObjectives, 'acceptL': self.L}
        self.pos = q.start
        if q.dungeon:
            self.carried_dungeon[q.dungeon].add(q.id)
        if q.finishInside:
            self.carried_dungeon[q.finishInside].add(q.id)   # handed in during that run

    def complete(self, q):
        self.go(q.target)
        self.t += objective_seconds(q, self.L)
        opts = [self.at(q.target)]
        if q.mobs:
            opts.append('mob=' + ' / '.join(q.mobs))
        if q.mobLevel:
            opts.append(f'ml={q.mobLevel}')
        if q.items:
            opts.append('item=' + ','.join(f"{i}:{c}" for i, c in q.items))
            if q.drop and q.drop < 100:
                opts.append(f'drop={q.drop}')
        if q.group or q.id in self.uncertain:
            opts.append('opt')
        self.emit(f"[C {q.id} {q.name} | {'; '.join(opts)}{self.danger_key(q.target)}{self.race_key(q)}]")
        if q.contested:
            name, n = q.contested
            spots = 'one spawn point' if n == 1 else f'{n} spawn points'
            self.emit(f"{name} has only {spots}. If others are waiting for it, group up to share it, "
                      f"or skip this step and come back.")
        self.active[q.id]['complete'] = True
        self.pos = q.target

    def turnin(self, q):
        self.go(q.finish)
        self.t += QUEST_NPC_SECONDS
        opt = '; opt' if (q.group or q.id in self.uncertain) else ''
        self.emit(f"[T {q.id} {q.name} | {self.at(q.finish)}{self.place_key(q.finish)}{opt}"
                  f"{self.danger_key(q.finish)}{self.race_key(q)}]")
        del self.active[q.id]
        self.done.add(q.id)
        if q.dungeon and not DUNGEON_XP_COUNTS:
            self.pos = q.finish
            return
        gap = self.L - q.level
        mult = 1 if gap < 6 else 0.2 if gap >= 10 else 1 - (gap - 5) * 0.2
        self.add_xp(q.xp * kill_xp_factor(self.L) * mult * (0.5 if q.group else 1))
        self.pos = q.finish

    def maybe_learn_fp(self, radius=12):
        for fm in FMS:
            if fm['node'] not in self.learned and self.pos and dist(self.pos, fm['loc']) <= radius:
                self.go(fm['loc'])
                self.emit(f"[P {fm['node']} | {self.at(fm['loc'])}]")
                self.learned.add(fm['node'])

    def fm_on_map(self, mapID):
        return [fm for fm in FMS if fm['loc'][0] == mapID]

    # -- candidate actions on a map (shared by routing and zone scoring)
    def candidates(self, mapID):
        for qid, st in self.active.items():
            q = QUESTS[qid]
            if st['complete']:
                if q.finish[0] == mapID and not q.finishInside:
                    yield 'T', q, q.finish
            elif q.target and q.target[0] == mapID and not q.dungeon and self.can_do_objectives(q) \
                    and (not self.dungeon_only or dungeon_work(q)):
                yield 'C', q, q.target
        n = len(self.active)
        if n < LOG_LIMIT:
            for q in self.map_quests.get(mapID, ()):
                if self.dungeon_only and not (dungeon_work(q) and dungeon_priority(q)):
                    continue
                # The last slots are for quick quests, and for quests of a dungeon already in
                # the log (they ride along on the same run) or chain steps toward one (a run's
                # fetch trip to Burning Steppes for A Taste of Flame found no slot and Blackrock
                # Depths ran without it), or near your level (the route rarely passes their giver
                # twice: Shadowshard Fragments in Theramore for Maraudon). The very last slot
                # stays free for those.
                if self.eligible(q) and self.worthwhile(q) and (
                        n < LOG_LIMIT - 4 or self.quick(q, mapID) or q.dungeon in self.carried_dungeon
                        or any(feeds_dungeon(q, d) for d in self.carried_dungeon)
                        or (q.dungeon and n < LOG_LIMIT - 1 and self.L >= q.level - 2)):
                    yield 'A', q, q.start

    def next_action(self, mapID):
        best, best_cost = None, 1e18
        for kind, q, loc in self.candidates(mapID):
            d = dist(self.pos, loc)
            c = d * (0.85 if kind == 'T' else 0.6 if kind == 'A' and d < 4 else 1.0)
            if c < best_cost:
                best, best_cost = (kind, q), c
        return best

    def sweep_hub(self, mapID):
        """At a quest giver, hand in and pick up everything else in this town before
        heading out (and the follow-ups those hand-ins open), so the route never leaves
        with quests still waiting here and comes back for them later."""
        anchor = self.pos
        for _ in range(200):
            here = [(dist(self.pos, loc), kind, q.id, q) for kind, q, loc in self.candidates(mapID)
                    if kind != 'C' and same_hub(anchor, loc)]
            if not here:
                return
            _, kind, _, q = min(here, key=lambda x: (x[0], x[1] != 'T', x[2]))
            getattr(self, 'accept' if kind == 'A' else 'turnin')(q)

    def dungeon_errand(self, current, allowed_maps=None):
        """Another map with dungeon quests to pick up now, before they go grey (Ragefire
        Chasm's are in the capitals while the route is out in the Barrens)."""
        # With the log nearly full, only hand-ins: they free slots instead of taking them.
        room = len(self.active) < LOG_LIMIT - 4
        per_level = XP_TO_LEVEL[min(self.L, 59) - 1]
        # A dungeon's quests are often spread over several towns (one per capital), so a
        # trip is valued by the whole dungeon's bundle, not just this map's share.
        bundles = collections.defaultdict(list)    # dungeon -> [(map, quest, dungeon quests it unlocks)]
        handins = collections.Counter()    # map -> finished dungeon quests worth a trip to free the log
        last_chance = set()                # maps with dungeon work about to go grey
        # A chain step with nothing to do but carry it (a journal to deliver) needs only one
        # slot: Lonebrow's Journal, picked up from Desolace at 42 with 18 quests in the log,
        # opens The Crone of the Kraul before it goes grey.
        spare = len(self.active) < LOG_LIMIT - 1
        for m in (allowed_maps or self.map_quests):
            if m == current or not (room or spare):
                continue
            for q in self.map_quests.get(m, ()):
                if not room and (q.dungeon or q.hasObjectives):
                    continue
                # Chain steps toward a dungeon quest (the Defias Brotherhood chain) count too,
                # valued by the dungeon quests they unlock.
                if q.dungeon:
                    gains = {q.dungeon: {q.id}}
                else:
                    gains = collections.defaultdict(set)
                    for t in DUNGEON_FEEDERS.get(q.id, ()):
                        if not self.has(t) and t not in self.active and t not in self.banned:
                            gains[QUESTS[t].dungeon].add(t)
                if gains and dungeon_priority(q) and self.L >= q.level - 2 and self.eligible(q) \
                        and self.worthwhile(q):
                    for dn, ts in gains.items():
                        bundles[dn].append((m, q, ts))
                    # Last chance: it goes grey within two levels, and with it the dungeon
                    # quests it leads to. Worth a trip on this continent whatever it scores
                    # (Lonebrow's Journal, 34, in Thousand Needles while the route is in
                    # Desolace at 42: The Crone of the Kraul is the only way it's done).
                    if q.level < self.L + 2 - grey_gap(self.L + 2) and self.pos \
                            and continent(self.map_area[m]) == continent(self.pos[3]):
                        last_chance.add(m)
        # Objectives of chain steps toward a dungeon quest, on another map, once they've been
        # carried FEEDER_ERRAND_AGE levels: without the trip they're carried until dropped.
        # (Earlier trips pull the route around too much and cost more dungeon quests than
        # they save.)
        for qid, st in self.active.items():
            q = QUESTS[qid]
            if st['complete'] or q.dungeon or qid not in DUNGEON_FEEDERS or not q.target:
                continue
            if q.target[0] == current or not dungeon_priority(q) or not self.can_do_objectives(q):
                continue
            if allowed_maps and q.target[0] not in allowed_maps:
                continue
            # (After 60 there are no more levels to wait: go now.)
            aged = self.L - st['acceptL'] >= FEEDER_ERRAND_AGE or self.dungeon_only
            for t in DUNGEON_FEEDERS[qid]:
                if not self.has(t) and t not in self.active and t not in self.banned:
                    if room and aged:
                        bundles[QUESTS[t].dungeon].append((q.target[0], q, {t}))
                    # Last chance, as for deliveries below: Kurzen's Mystery, picked up in
                    # Stranglethorn at 35 before its tablets were safe, was carried to 60 and
                    # The Drowned City's Southshore quests went grey. Objectives take no slot.
                    lvl = QUESTS[t].level
                    if self.L - grey_gap(self.L) <= lvl < self.L + 2 - grey_gap(self.L + 2) and self.pos:
                        last_chance.add(q.target[0])
        # Hand-ins: finished dungeon quests, and deliveries that move a dungeon chain along
        # (the Defias Brotherhood to Westfall).
        for qid, st in self.active.items():
            q = QUESTS[qid]
            if not st['complete'] or not dungeon_priority(q) or q.finish[0] == current or q.finishInside:
                continue
            if allowed_maps and q.finish[0] not in allowed_maps:
                continue
            if q.dungeon:
                bundles[q.dungeon].append((q.finish[0], q, set()))
                if not room or self.L - st['acceptL'] >= HANDIN_STALE:
                    handins[q.finish[0]] += 1
            for t in DUNGEON_FEEDERS.get(qid, ()):
                if not self.has(t) and t not in self.active and t not in self.banned:
                    bundles[QUESTS[t].dungeon].append((q.finish[0], q, {t}))
                    # Last chance for what it opens (Lonebrow's Journal to Thalanaar before
                    # The Crone of the Kraul goes grey), even across the sea: it's already in
                    # the log (Return to Fel'Zerul, carried from the Hinterlands while the route
                    # was in Kalimdor, reached Stonard at 60 with the Sunken Temple quest grey).
                    lvl = QUESTS[t].level
                    if self.L - grey_gap(self.L) <= lvl < self.L + 2 - grey_gap(self.L + 2) and self.pos:
                        last_chance.add(q.finish[0])
        # A town with quests for several dungeons (Thunder Bluff: Ragefire Chasm and Wailing
        # Caverns) is one trip for all of them, so its value adds up every bundle it serves.
        map_xp = collections.Counter()
        for picks in bundles.values():
            gained = {q.id for _, q, _ in picks} | {t for _, _, ts in picks for t in ts}
            # The dungeon quests these open in turn, picked up inside or on the way back
            # (Alcaz Prison: No Orc Left Behind -> The Honor of the Kor'kron -> Bad News for
            # Folkar -> Thrall Needs to Know). Without them the Dustwallow trip for the chain's
            # start was worth too little to make.
            gained |= {f for t in list(gained) for f in DUNGEON_FOLLOWONS.get(t, ())
                       if not self.has(f) and f not in self.active and f not in self.banned}
            bundle_xp = sum(QUESTS[t].xp for t in gained) * DUNGEON_WEIGHT
            for m in {m for m, _, _ in picks}:
                map_xp[m] += bundle_xp
        # After 60 (dungeon_only) no trip is too small: XP no longer matters, the dungeon
        # quests do, and a level 59 bar made every errand look worthless.
        best, best_value = None, -1e18 if self.dungeon_only else per_level * ERRAND_MIN
        for m in sorted(map_xp):
            value = map_xp[m] - self.travel_cost(m) + handins[m] * per_level * HANDIN_SLOT
            if value > best_value:
                best, best_value = m, value
        if best is None and last_chance:
            best = min(sorted(last_chance), key=self.travel_cost)
        return best

    def run_map(self, mapID, area, allowed_maps=None):
        """Quest on one map until nothing worthwhile is left (or a dungeon errand calls)."""
        self.maps_visited.add(mapID)
        self.consider_bind(mapID)
        self.errand = None
        errand_level = self.L
        guard = 0
        while guard < 2000:
            guard += 1
            if self.L != errand_level:
                errand_level = self.L
                self.errand = self.dungeon_errand(mapID, allowed_maps)
                if self.errand is not None:
                    break
            act = self.next_action(mapID)
            if not act:
                break
            kind, q = act
            self.maybe_hearth_to({'A': q.start, 'C': q.target, 'T': q.finish}[kind])
            getattr(self, {'A': 'accept', 'C': 'complete', 'T': 'turnin'}[kind])(q)
            if kind != 'C':
                self.sweep_hub(mapID)
            self.train_nearby()
            self.maybe_learn_fp()
            self.check_dungeons(area)
            if self.errand is not None:
                break
        if self.errand is None:
            self.check_dungeons(area)    # runs held back for pickups on this map
        # learn this zone's flight path before leaving if we never walked past it
        for fm in self.fm_on_map(mapID):
            if fm['node'] not in self.learned:
                self.go(fm['loc'])
                self.emit(f"[P {fm['node']} | {self.at(fm['loc'])}]")
                self.learned.add(fm['node'])

    def check_dungeons(self, area, force=False, cross=False, only=None):
        """Run each carried dungeon once it's ready. cross: the route would grind otherwise,
        so don't wait to be on the dungeon's continent. only: run just these dungeons."""
        if self.dungeon_only and not force:
            return    # collecting after 60: wrap_up_dungeons runs them once everything is picked up
        for dname, qids in list(self.carried_dungeon.items()):
            if only is not None and dname not in only:
                continue
            # Quests to do in there: unfinished dungeon quests, plus quests handed in inside
            # once their objectives are done (or they have none outdoors).
            qids = {q for q in qids if q in self.active and (
                not self.active[q]['complete'] if QUESTS[q].finishInside != dname
                else (self.active[q]['complete'] or not QUESTS[q].target))}
            if not qids:
                continue
            levels = [QUESTS[q].level for q in qids]
            # One trip per dungeon: go once you can handle the hardest quest you carry,
            # but don't sit on the easiest one for more than ~5 levels.
            ready = min(max(levels) - 1, min(levels) + 5)
            ready = max(ready, DUNGEON_MIN_LEVEL.get(dname, 0) - 1)   # not below the dungeon's level
            if not force and self.L >= ready and len(self.active) >= LOG_LIMIT \
                    and self.dungeon_pickups_here(dname, full_log=True):
                self.make_room()    # the log is full, but this dungeon's quests are right here
            if not force and self.L >= ready and (self.dungeon_pickups_here(dname) or (
                    self.L <= min(levels) + 2 and self.dungeon_pickups_nearby(dname))):
                continue    # pick up the rest of this dungeon's quests first: one run for all
            if not force and self.L <= min(levels) + 5 and self.dungeon_chain_active(dname):
                continue    # a chain in the log unlocks another quest here (the Defias Brotherhood)
            q0 = QUESTS[next(iter(qids))]
            ent = entrance_of(dname) or dungeon_entrance(q0.sort)
            if not force and not cross and ent and self.pos and continent(ent[3]) != continent(self.pos[3]) \
                    and self.L < max(levels) + 3:
                continue    # wait until the route is on the dungeon's continent
            if not force and self.L >= ready and any(
                    self.dungeon_pickups_here(d) for d in self.carried_dungeon):
                continue    # take what's here first (Past Due in Alterac, before Uldaman's fetch)
            if not force and self.L >= ready:
                fetch = self.dungeon_fetch(dname, ent)
                if fetch is not None:
                    self.errand = fetch    # one run for all: collect the rest first
                    continue
            if force or self.L >= ready:
                at = f"; at={ent[1]},{ent[2]},{ent[0]}" if ent else ''
                if ent:
                    self.go(ent)
                # lvl= is the level the run is planned for: the addon holds the run back
                # (with its inside steps) when you're well below it, instead of sending you in.
                self.emit(f"[D {dname} | quests={','.join(map(str, sorted(qids)))}; lvl={ready}{at}]")
                self.emit(f"Find a group for {dname}. Quests you skip there are dropped automatically.")
                for q in qids:
                    self.active[q]['complete'] = True
                del self.carried_dungeon[dname]
                self.t += DUNGEON_SECONDS
                if DUNGEON_XP_COUNTS:
                    self.add_xp(XP_TO_LEVEL[min(self.L, 59) - 1] * DUNGEON_RUN_XP)  # the run itself
                held = self.inside_run(dname)
                if ent:
                    self.handin_at(ent[0])
                # Start items looted with a full log: the hand-ins freed slots (Krol'dok
                # Moulding, from Tunk, handed in to Kreza Darkthorn next to the entrance).
                for q in held:
                    if len(self.active) >= LOG_LIMIT or not self.eligible(q):
                        continue
                    self.accept(q)
                    self.emit(f"Start it from {q.startName.split(',')[0]}, looted in {dname}.")
                    if ent:
                        self.handin_at(ent[0])

    def handin_at(self, mapID):
        """Right after a run: hand in what's finished on the entrance's map, and take what that
        opens in the same town, before the route goes back to where it was (Unending Torment
        starts inside Ruins of Lordaeron and goes to Master Apothecary Faranell in the
        Undercity, next to the entrance; carried for levels, its follow-ups went grey)."""
        for _ in range(50):
            ready = [(dist(self.pos, loc), q.id, q) for kind, q, loc in self.candidates(mapID) if kind == 'T']
            if not ready:
                return
            q = min(ready)[2]
            self.turnin(q)
            self.sweep_hub(mapID)

    def inside_run(self, dname):
        """During a run: hand in quests whose turn-in is inside and pick up quests whose giver
        (or start item) is inside, repeating while that opens more (Necklace Recovery, Take 2
        -> Translating the Journal in Uldaman). Steps sit at the entrance with a note.
        Returns the quests whose start item dropped while the log was full and that nothing in
        here needs: you keep the item and start the quest once the run's hand-ins free a slot."""
        held = []
        for _ in range(10):
            changed = False
            for qid in [q for q, st in self.active.items()
                        if st['complete'] and QUESTS[q].finishInside == dname]:
                q = QUESTS[qid]
                self.turnin(q)
                self.emit(q.insideFinishNote)
                changed = True
            for q in INSIDE_STARTS.get(dname, ()):
                # Quests done right here on this run (The Platinum Discs, level 47, on an
                # Uldaman run at 41) don't wait for your level: the group is already there.
                if not self.eligible(q) or (q.level > self.L + 5 and q.dungeon != dname):
                    continue
                if len(self.active) >= LOG_LIMIT and not self.make_room():
                    if q.itemStart and not (q.hasObjectives and q.dungeon == dname) and q not in held:
                        held.append(q)
                    continue
                self.accept(q)
                self.emit(q.insideStartNote)
                if q.hasObjectives and q.dungeon == dname:
                    # Its objectives are in here too, like any quest a run finishes (Willix the
                    # Importer's escort; its objective point is a placeholder inside).
                    self.active[q.id]['complete'] = True
                changed = True
            if not changed:
                break
        # Quests finished in this run don't need another one.
        left = {q for q in self.carried_dungeon.get(dname, ())
                if q in self.active and not self.active[q]['complete']}
        if left:
            self.carried_dungeon[dname] = left
        else:
            self.carried_dungeon.pop(dname, None)
        return [q for q in held if q.id not in self.active]

    def dungeon_fetch(self, dname, ent):
        """A map on the dungeon's continent with quests for it to pick up now: the run waits
        for a trip there, so it's one run for all of them (Serpentbloom in Thunder Bluff for
        Wailing Caverns). Each map is fetched from once per dungeon and level. With nothing
        left on the dungeon's continent, the dungeon's own quests on another continent are
        fetched too: a zeppelin trip costs less than a second run (Necklace Recovery in
        Orgrimmar for Uldaman, left behind when the route sailed for the Eastern Kingdoms)."""
        if not self.pos or not ent:
            return None
        here = continent(ent[3])
        best, best_xp = None, 0
        for m, qs in self.map_quests.items():
            if m == self.pos[0] or continent(self.map_area[m]) != here \
                    or (dname, m, self.L) in self.fetched:
                continue
            xp = sum(q.xp for q in qs if (q.dungeon == dname or feeds_dungeon(q, dname))
                     and self.L >= q.level - 2 and self.eligible(q) and self.worthwhile(q))
            if xp > best_xp:
                best, best_xp = m, xp
        if best is None:
            for m, qs in self.map_quests.items():
                if m == self.pos[0] or continent(self.map_area[m]) == here \
                        or (dname, m, self.L) in self.fetched:
                    continue
                xp = sum(q.xp for q in qs if q.dungeon == dname
                         and self.L >= q.level - 2 and self.eligible(q) and self.worthwhile(q))
                if xp > best_xp:
                    best, best_xp = m, xp
        if best is not None and len(self.active) >= LOG_LIMIT and not self.make_room():
            return None    # a full log of dungeon quests: nothing to make room with
        if best is not None:
            self.fetched.add((dname, best, self.L))
        return best

    def dungeon_pickups_here(self, dname, full_log=False):
        """Quests for this dungeon (or chain steps toward one) still to pick up on this map.
        full_log: count them even when the log has no room for them yet."""
        if not self.pos or (len(self.active) >= LOG_LIMIT and not full_log):
            return False
        for q in self.map_quests.get(self.pos[0], ()):
            if (q.dungeon == dname or feeds_dungeon(q, dname)) \
                    and self.eligible(q) and self.worthwhile(q):
                return True
        return False

    def dungeon_chain_active(self, dname):
        """A quest in the log leads (through its chain) to a quest for this dungeon that
        isn't picked up yet: run once that chain has delivered it. A chain step that is itself
        an unfinished quest for this dungeon can't deliver anything before the run (KILL ON
        SIGHT: High Ranking Dark Iron Officials leads to Grark Lorkrub, but only after its own
        Blackrock Depths kills), so it doesn't hold the run back."""
        for qid, st in self.active.items():
            if QUESTS[qid].dungeon == dname and not st['complete']:
                continue
            for t in DUNGEON_FEEDERS.get(qid, ()):
                if QUESTS[t].dungeon == dname and not self.has(t) and t not in self.active                         and t not in self.banned:
                    return True
        return False

    def dungeon_pickups_nearby(self, dname):
        """Quests for this dungeon still to pick up elsewhere on this continent (the other
        capitals' Ragefire Chasm quests): errands collect those before the run."""
        if not self.pos or len(self.active) >= LOG_LIMIT - 4:
            return False
        here = continent(self.pos[3])
        for m, qs in self.map_quests.items():
            if m == self.pos[0] or continent(self.map_area[m]) != here:
                continue
            for q in qs:
                if q.dungeon == dname and self.L >= q.level - 2 and self.eligible(q) and self.worthwhile(q):
                    return True
        return False

    # -- zone choice
    def zone_score(self, mapID):
        w = {'A': 1.0, 'T': 1.0, 'C': 0.5}
        return sum(q.xp * w[k] * (DUNGEON_WEIGHT if k == 'A' and dungeon_priority(q) else 1)
                   for k, q, _ in self.candidates(mapID))

    def make_room(self):
        """With the log full at a dungeon's pickups (inside a run, or at a giver before it):
        drop the unfinished quest carried longest that leads to no dungeon (recorded, so the
        next pass never takes it). A full log cost Alliance The Platinum Discs in Uldaman and
        A Taste of Flame for Blackrock Depths."""
        plain = [(qid, st) for qid, st in self.active.items() if not QUESTS[qid].dungeon
                 and qid not in DUNGEON_FEEDERS and not QUESTS[qid].classes]
        cands = [(st['acceptL'], QUESTS[qid].xp, qid) for qid, st in plain if not st['complete']]
        if not cands:
            # Only finished ones left: the cheapest goes. Banned in the next pass, it's never
            # taken, so no turn-in is lost (a log full of hand-ins elsewhere at Uldaman).
            cands = [(QUESTS[qid].xp, st['acceptL'], qid) for qid, st in plain]
        if not cands:
            return False
        qid = min(cands)[2]
        del self.active[qid]
        self.dropped.add(qid)
        self.banned.add(qid)    # not again this pass either: retaking it refilled the log forever
        return True

    def tidy_log(self):
        """Drop quests carried 6+ levels without progress (recorded so the next pass never takes them).
        Chain steps toward a dungeon quest stay, as in make_room: Blisters on The Land, taken at
        22 with level 25 mobs, was dropped at 28 while the route was elsewhere, which barred
        Horrors in the Highland (Excavation Site: Wetlands) for every later pass."""
        if len(self.active) < LOG_LIMIT - 4:
            return
        stale = [(st['acceptL'], qid) for qid, st in self.active.items()
                 if self.L - st['acceptL'] >= 6 and not QUESTS[qid].dungeon
                 and qid not in DUNGEON_FEEDERS]
        for _, qid in sorted(stale)[:max(1, len(self.active) - (LOG_LIMIT - 6))]:
            del self.active[qid]
            self.dropped.add(qid)

    def travel_cost(self, mapID):
        """Rough XP-equivalent of the time spent getting somewhere."""
        per_level = XP_TO_LEVEL[min(self.L, 59) - 1]
        area = self.map_area[mapID]
        if self.pos and continent(area) != continent(self.pos[3]):
            return per_level * 0.35
        if any(fm['node'] in self.learned for fm in self.fm_on_map(mapID)):
            return per_level * 0.12
        return per_level * 0.2

    def future_quests(self, maps):
        """Quests on these maps that will open up later (level or chain gated)."""
        for m in maps:
            for q in self.map_quests.get(m, ()):
                if self.has(q.id) or q.id in self.active or not self.race_ok(q) or q.classes:
                    continue
                if not q.start or not q.finish or in_enemy_territory(q):
                    continue
                if q.minLevel > self.L or q.level > self.L + 2:
                    return True
        return False

    def travel_to(self, mapID):
        self.train_trips()
        area = self.map_area[mapID]
        name = ZONE_NAMES.get(area, f'zone {area}')
        dest_fms = [fm for fm in self.fm_on_map(mapID) if fm['node'] in self.learned]
        here_fms = [fm for fm in FMS if self.pos and fm['loc'][0] == self.pos[0] and fm['node'] in self.learned]
        same_cont = self.pos and continent(self.pos[3]) == continent(area)
        if self.hearth_ready_now() and self.bind['loc'][0] == mapID and self.pos and self.pos[0] != mapID:
            self.use_hearth()
            return area
        if dest_fms and here_fms:
            fm = dest_fms[0]
            self.go(here_fms[0]['loc'])
            self.emit(f"[F {fm['node']}]")
            self.t += FLIGHT_SECONDS
            self.pos = fm['loc']
        else:
            # head for the zone's busiest quest hub
            starts = [q.start for q in self.map_quests.get(mapID, ()) if self.eligible(q)]
            hub = densest([(s[0], s[1], s[2], s[3]) for s in starts]) if starts else None
            if hub:
                how = '' if same_cont else (' - ' + crossing_text(self.pos, area))
                self.emit(f"[G {hub[1]},{hub[2]} {mapID} Travel to {name}{how}]")
                self.t += ZONE_WALK_SECONDS if same_cont else CROSSING_SECONDS
                self.pos = hub
        return area

    def choose_next_map(self):
        best, best_score = None, 0
        for mapID in self.map_quests:
            sc = self.zone_score(mapID)
            if sc <= 0:
                continue
            # prefer staying on the same continent
            area = self.map_area[mapID]
            if self.pos and continent(area) != continent(self.pos[3]):
                sc *= 0.7
            if sc > best_score:
                best, best_score = mapID, sc
        return best

    def run(self, until_level=60, allowed_maps=None):
        segments = []
        current = self.pos[0] if self.pos else None
        grinds = 0
        while self.L < until_level and grinds < 25:
            if current is not None and (not allowed_maps or current in allowed_maps) and self.next_action(current):
                start_idx, start_level = len(self.steps), self.L
                self.run_map(current, self.map_area[current], allowed_maps)
                segments.append((current, start_idx, len(self.steps), start_level, self.L))
                grinds = 0
                if self.errand is not None:
                    self.travel_to(self.errand)
                    current = self.errand
                continue
            self.tidy_log()
            # Leaving this zone: collect dungeon quests and hand in dungeon-chain deliveries
            # nearby first, before the route heads somewhere they're a long way from.
            errand = self.dungeon_errand(current, allowed_maps)
            if errand is not None and self.next_action(errand):
                self.travel_to(errand)
                current = errand
                continue
            maps = allowed_maps or list(self.map_quests)
            scored = []
            for m in maps:
                if m == current:
                    continue
                sc = self.zone_score(m)
                if sc > 0:
                    scored.append((sc - self.travel_cost(m), sc, m))
            # Only travel when the trip pays for itself; otherwise grind a bit and let
            # small errands (single turn-ins, courier hops) pile up into one worthwhile trip.
            per_level = XP_TO_LEVEL[min(self.L, 59) - 1]
            worth = [x for x in scored if x[0] > 0]
            if not worth:
                # Least-bad trip beats grinding unless it's a trivial errand.
                worth = [x for x in scored if x[1] >= per_level * 0.08]
            if worth:
                nxt = max(worth)[2]
                self.travel_to(nxt)
                current = nxt
                continue
            if self.future_quests(maps):
                # A dungeon run that's ready beats grinding, even on the other continent
                # (Alliance sat in Silithus at 56-58 carrying Blackrock Depths quests).
                before = len(self.steps)
                self.errand = None
                self.check_dungeons(self.map_area.get(current), cross=True)
                if self.errand is not None and self.next_action(self.errand):
                    self.travel_to(self.errand)
                    current = self.errand
                    continue
                if len(self.steps) != before:
                    if self.pos and self.pos[0] in self.map_quests:
                        current = self.pos[0]
                    continue
                self.train_trips()
                # Nothing open yet: grind one level (counts as XP).
                target = min(60, self.L + 1)
                self.emit(f"[L {target}]")
                self.emit("Grind mobs around your level here; more quests open at the next level.")
                need = XP_TO_LEVEL[self.L - 1] - self.xp
                self.t += need / kill_xp(self.L) * seconds_per_kill(self.L)
                self.add_xp(need)
                grinds += 1
                continue
            break
        # Wrap up anything finished but not handed in on maps we can reach: dungeon quests
        # done on a late run (Hurley Blackbreath from Blackrock Depths at 58, the route hit 60
        # before Kharanos) are still handed in.
        if self.L >= until_level:
            segments += self.wrap_up_dungeons(allowed_maps, collect=until_level >= 60)
        return segments

    def wrap_up_dungeons(self, allowed_maps=None, collect=False):
        """At the end of the route: hand in finished dungeon quests and the chain steps that
        lead to them, take the dungeon quests those open in the same town, and run the dungeons
        still carrying unfinished quests that aren't grey yet. Blackrock Depths' late chains
        (KILL ON SIGHT, The Rise of the Machines: level 54-58 quests opened at 58) were left in
        the log when the route hit 60 before their second run.

        With collect (the shared route's end), dungeon quests and chain steps toward them that
        are still open and not grey are fetched too, one errand at a time, doing only that
        dungeon work. Otherwise whatever the route hadn't picked up by 60 was lost: whether
        Dire Maul's Feathermoon quests or the Alliance's Theramore chain into Alcaz Prison got
        done hung on where the last levels happened to be spent."""
        segments = []
        reach = lambda m: not allowed_maps or m in allowed_maps
        for _ in range(LOG_LIMIT * 3):
            start_idx, start_level = len(self.steps), self.L
            left = [QUESTS[qid] for qid, st in self.active.items() if st['complete']
                    and (QUESTS[qid].dungeon or qid in DUNGEON_FEEDERS)
                    and not QUESTS[qid].finishInside and reach(QUESTS[qid].finish[0])]
            if left:
                q = min(left, key=lambda x: (dist(self.pos, x.finish), x.id))
                if not self.pos or q.finish[0] != self.pos[0]:
                    self.travel_to(q.finish[0])
                self.turnin(q)
                # What the hand-in opens here: dungeon quests, and deliveries toward one
                # (The Rise of the Machines: Kargath, then Lotwil's camp in the Badlands).
                for nq in sorted(self.map_quests.get(self.pos[0], ()), key=lambda x: x.id):
                    if len(self.active) >= LOG_LIMIT:
                        break
                    if not (nq.dungeon or (nq.id in DUNGEON_FEEDERS and not nq.hasObjectives)):
                        continue
                    if self.eligible(nq) and self.worthwhile(nq) and same_hub(nq.start, self.pos):
                        self.accept(nq)
                segments.append((self.pos[0], start_idx, len(self.steps), start_level, self.L))
                continue
            # Collect before running, so each dungeon is still one trip with all its quests.
            if collect:
                here = self.pos[0] if self.pos else None
                self.dungeon_only = True
                try:
                    errand = self.dungeon_errand(here, allowed_maps)
                    if errand is None and here is not None and self.next_action(here):
                        errand = here    # dungeon work right where the route is
                    if errand is not None and self.next_action(errand):
                        if errand != here:
                            self.travel_to(errand)
                        self.run_map(errand, self.map_area[errand], allowed_maps)
                finally:
                    self.dungeon_only = False
                if len(self.steps) != start_idx:
                    segments.append((self.pos[0], start_idx, len(self.steps), start_level, self.L))
                    continue
            due = {QUESTS[qid].dungeon for qid, st in self.active.items()
                   if not st['complete'] and QUESTS[qid].dungeon in self.carried_dungeon
                   and QUESTS[qid].level >= self.L - grey_gap(self.L)}
            if not due:
                break
            self.check_dungeons(None, force=True, only=due)
            if len(self.steps) == start_idx:
                break
            segments.append((self.pos[0], start_idx, len(self.steps), start_level, self.L))
        return segments


def index_maps(sim):
    sim.map_quests = collections.defaultdict(list)
    sim.map_area = {}
    for q in QUESTS.values():
        if q.start and not q.startInside:   # those are picked up during a run (inside_run)
            sim.map_quests[q.start[0]].append(q)
            sim.map_area.setdefault(q.start[0], q.start[3])
    # normalise area per map to the parent zone where possible
    for m in list(sim.map_area):
        areas = collections.Counter(q.start[3] for q in sim.map_quests[m])
        sim.map_area[m] = areas.most_common(1)[0][0]


# ---------------------------------------------------------------- clean-up
STEP_RE = re.compile(r'^\[([ACT]) (\d+) ')
CLASS_TAG_RE = re.compile(r'; class=([A-Z,]+)')


def prune_unfinished(sim):
    """Drop pickups/objectives for quests this route never hands in (and duplicate pickups),
    plus the note lines attached to them, so the guide never has you carry dead quests.
    Returns a map old step index -> new step index (for segment boundaries)."""
    # A pickup counts as a duplicate only for the same class: a quest for two classes (Brought
    # to Heel, Hunter and Druid) is picked up once in each class's block.
    def accept_key(qid, line):
        cm = CLASS_TAG_RE.search(line)
        return qid, cm.group(1) if cm else None
    turned, last_accept = set(), {}
    for i, (line, _) in enumerate(sim.steps):
        m = STEP_RE.match(line)
        if m and m.group(1) == 'T':
            turned.add(int(m.group(2)))
        if m and m.group(1) == 'A':
            last_accept[accept_key(int(m.group(2)), line)] = i
    keep, remap, dropping = [], {}, False
    for i, (line, lvl) in enumerate(sim.steps):
        remap[i] = len(keep)
        if line.startswith('['):
            dropping = False
            m = STEP_RE.match(line)
            if m and m.group(1) in 'AC':
                qid = int(m.group(2))
                if qid not in turned or (m.group(1) == 'A' and last_accept.get(accept_key(qid, line)) != i):
                    dropping = True
                    continue
            if line.startswith('[D '):
                dm = re.search(r'quests=([\d,]+)', line)
                ids = [x for x in (dm.group(1).split(',') if dm else []) if int(x) in turned]
                if not ids:
                    dropping = True
                    continue
                line = line.replace(dm.group(0), 'quests=' + ','.join(ids))
        elif dropping:
            continue  # note belonging to a removed step
        keep.append((line, lvl))
    remap[len(sim.steps)] = len(keep)
    sim.removed = len(sim.steps) - len(keep)
    sim.steps[:] = keep
    return remap


# ---------------------------------------------------------------- guide writer
def with_expected_levels(pairs):
    """Add xl=<expected level> to every tagged step (notes are left alone)."""
    out = []
    for line, lvl in pairs:
        if line.startswith('[') and line.endswith(']'):
            sep = '; ' if '|' in line else ' | '
            line = f"{line[:-1]}{sep}xl={lvl}]"
        out.append(line)
    return out


def write_guide(path, name, steps, lo, hi, races=None, next_name=None, knownfp=None):
    head = [f'#levels {lo}-{hi}', f'#faction {FACTION}']
    if races:
        head.append('#race ' + ', '.join(races))
        if set(races) & UNCONFIRMED_RACE_NAMES:
            head.append('#fallback')
    if knownfp:
        head.append('#knownfp ' + ', '.join(sorted(knownfp)))
    if next_name:
        head.append('#next ' + next_name)
    body = '\n'.join(head + [''] + steps)
    with open(path, 'w', encoding='utf-8') as f:
        f.write('-- Generated by tools/gen_route.py from QuestieDB Forever data (GPL-3.0). Do not hand-edit;\n')
        f.write('-- fix the generator or add corrections instead.\n')
        f.write(f'MittenQuest:RegisterGuide([==[{name}]==], [==[\n{body}\n]==])\n')


def split_guides(prefix, sim, segments, start_learned, min_levels=4, max_steps=320):
    """Group zone passes into guides of a few levels each."""
    guides, cur = [], None
    for (mapID, a, b, l0, l1) in segments:
        if a == b:
            continue
        if cur is None:
            cur = {'a': a, 'b': b, 'l0': l0, 'l1': l1, 'zones': [mapID]}
        else:
            cur['b'], cur['l1'] = b, l1
            if mapID not in cur['zones']:
                cur['zones'].append(mapID)
        if (cur['l1'] - cur['l0'] >= min_levels) or (cur['b'] - cur['a'] >= max_steps):
            guides.append(cur)
            cur = None
    if cur:
        if guides and cur['b'] - cur['a'] < 60:
            guides[-1]['b'], guides[-1]['l1'] = cur['b'], cur['l1']
            guides[-1]['zones'] += [z for z in cur['zones'] if z not in guides[-1]['zones']]
        else:
            guides.append(cur)
    # include any trailing steps (e.g. travel) between groups
    for i in range(len(guides) - 1):
        guides[i]['b'] = guides[i + 1]['a']
    if guides:
        guides[0]['a'] = 0
        guides[-1]['b'] = len(sim.steps)
    for g in guides:
        zn = [ZONE_NAMES.get(sim.map_area[z], '?') for z in g['zones']]
        zn = list(dict.fromkeys(zn))
        g['title'] = f"{prefix} {g['l0']}-{max(g['l1'], g['l0'] + 1)} {', '.join(zn[:3])}"
    return guides


# ---------------------------------------------------------------- dungeon rule
# Every route puts dungeons first, and this check holds each new route to it:
#   1. coverage: every dungeon quest the faction can do is turned in somewhere on the route
#      (starter or shared), unless corrections.json 'dungeon_exempt' gives the reason why not;
#   2. one trip per dungeon: a later run of a dungeon only carries quests that weren't
#      available yet at the earlier run (level too low or prerequisites not done), so the
#      route never runs a dungeon while one of its quests is waiting to be picked up.
# A violation fails the build (exit 1), so the weekly workflow can't publish a route that
# quietly lost its dungeons. Fix it in the simulator, or exempt the quest in
# corrections.json 'dungeon_exempt' with the reason it can't be done.
# 'dungeon_backlog' (per faction) lists the gaps the routes had when the rule was introduced:
# they don't fail the build, but nothing may be added to it. Work it down by fixing the
# simulator, and remove entries once the build reports them fixed.
CORR_DUNGEON_EXEMPT = {int(q): t for q, t in CORR.get('dungeon_exempt', {}).items()}
NOT_DUNGEON_RUNS = {'Deeprun Tram'}   # instanced, but a city transit, not a group run
CORR_DUNGEON_BACKLOG = {int(q): t for q, t in CORR.get('dungeon_backlog', {}).get(FACTION, {}).items()}
STEP_XL_RE = re.compile(r'xl=([\d.]+)')


def dungeon_scope():
    """Dungeon quests this faction's route is expected to do: the whole faction can take
    them, they have a giver and a turn-in, and they're outside the other faction's zones."""
    scope = {}
    for q in QUESTS.values():
        if not q.dungeon or q.dungeon in NOT_DUNGEON_RUNS or q.classes or not q.start or not q.finish:
            continue
        if q.level > MAX_DUNGEON_QUEST_LEVEL or in_enemy_territory(q) or q.id in CORR_SKIP:
            continue
        if q.races and (q.races & FMASK) != FMASK:
            continue    # one race's quest: the shared route can't serve it
        scope[q.id] = q
    return scope


def audit_dungeons(starter_steps, shared_steps, sim=None):
    """Check the dungeon rule (see above). Steps are the final guide lines, in route order.
    Returns (quest id, message) pairs; empty means the route follows the rule."""
    problems = []
    starter_turned = set()
    for steps in starter_steps:
        for line in steps:
            m = STEP_RE.match(line)
            if m and m.group(1) == 'T':
                starter_turned.add(int(m.group(2)))
    turned_at = {}       # qid -> index of its turn-in in shared_steps
    runs = []            # (index, level, dungeon, quest ids)
    for i, line in enumerate(shared_steps):
        m = STEP_RE.match(line)
        if m and m.group(1) == 'T':
            turned_at.setdefault(int(m.group(2)), i)
        if line.startswith('[D '):
            dm = re.match(r'\[D ([^|]+?) \|.*?quests=([\d,]+)', line)
            xm = STEP_XL_RE.search(line)
            if dm:
                runs.append((i, float(xm.group(1)) if xm else 0.0, dm.group(1),
                             [int(x) for x in dm.group(2).split(',')]))
    turned = starter_turned | set(turned_at)

    # 1. coverage
    for qid, q in sorted(dungeon_scope().items(), key=lambda kv: (kv[1].level, kv[0])):
        if qid in turned or qid in CORR_DUNGEON_EXEMPT:
            continue
        if any(e in turned for e in q.exclusive):
            continue    # took the other quest of an either/or pair
        if q.breadcrumbFor and q.breadcrumbFor in turned:
            continue    # a breadcrumb to a quest the route picked up directly (Yuka Screwspigot)
        why = []
        missing_pre = [p for p in q.preAll if p not in turned]
        if q.preAny and not any(p in turned for p in q.preAny):
            missing_pre += q.preAny
        if missing_pre:
            why.append('prerequisite not on the route: ' + ','.join(map(str, missing_pre)))
        if q.elite:
            why.append('elite')
        if sim is not None:
            if qid in sim.banned:
                why.append('dropped: carried without being finished')
            elif qid in sim.slow:
                why.append('skipped as not worth the time')
            if q.danger and q.danger >= DANGER_FLOOR:
                why.append(f'area danger {q.danger}')
        problems.append((qid, f'{q.dungeon}: quest {qid} {q.name} (level {q.level}) is never done'
                        + (f" ({'; '.join(why)})" if why else '')))

    # 2. one trip per dungeon, with everything available picked up first
    def available(q, idx, level):
        if level < q.minLevel or level < q.level - 2 or q.level > level + 5:
            return False
        done = lambda p: p in starter_turned or turned_at.get(p, len(shared_steps)) < idx
        if any(not done(p) for p in q.preAll):
            return False
        if q.preAny and not any(done(p) for p in q.preAny):
            return False
        return True

    by_dungeon = collections.defaultdict(list)
    for run in runs:
        by_dungeon[run[2]].append(run)
    for dname, rs in by_dungeon.items():
        for k in range(1, len(rs)):
            idx, level, _, qids = rs[k]
            for qid in qids:
                if qid in CORR_DUNGEON_EXEMPT or qid not in QUESTS:
                    continue
                q = QUESTS[qid]
                for pidx, plevel, _, _ in rs[:k]:
                    if available(q, pidx, plevel):
                        problems.append((qid,
                            f'{dname}: run {k + 1} (level {level:.1f}) carries quest {qid} {q.name}, '
                            f'which was available at the run at level {plevel:.1f}'))
                        break
    return problems


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    out_files = []
    def run_starter(mask, start_areas, areas, banned):
        sim = Sim(mask, banned=banned)
        index_maps(sim)
        maps = {m for m, a in sim.map_area.items() if a in areas}
        # Begin in the starting zone itself: follow-up zones can have level 1 quests too
        # (Northshire and Orgrimmar for the Skyborne, who start on Zephras Isle).
        start_maps = {m for m, a in sim.map_area.items() if a in start_areas}
        first = min((q for m in start_maps for q in sim.map_quests[m] if sim.eligible(q)),
                    key=lambda q: (q.level, q.id))
        sim.pos = first.start
        segs = []
        if continent(first.start[3]) == '?':
            # An island start (Zephras Isle): finish the island before taking the portal, or
            # the route hops back and forth for the follow-up zones' level 1 quests.
            segs += sim.run(until_level=CFG['starter_until'], allowed_maps=start_maps)
        segs += sim.run(until_level=CFG['starter_until'], allowed_maps=maps)
        return sim, segs

    shared_start = next(fm for fm in FMS if fm['node'] == CFG['shared_node'])['loc']
    for key, races, display, mask, start_areas, follow_areas in CFG['starters']:
        probe = Sim(mask)
        index_maps(probe)
        maps = {m for m, a in probe.map_area.items() if a in start_areas}
        first = min((q for m in maps for q in probe.map_quests[m] if probe.eligible(q)), key=lambda q: (q.level, q.id))
        VALLEY_POINTS.append(first.start)
    starter_done = set()
    starter_cdone = collections.defaultdict(set)
    for key, races, display, mask, start_areas, follow_areas in CFG['starters']:
        banned = set(CORR_SKIP)
        for _ in range(6):
            sim, segs = run_starter(mask, start_areas, start_areas | follow_areas, banned)
            if not sim.dropped - banned:
                break
            banned |= sim.dropped
        prune_unfinished(sim)
        print('  pruned', sim.removed, 'steps for quests not finished in the starter')
        starter_done |= sim.done
        for c, qs in sim.cdone.items():
            starter_cdone[c] |= qs
        # Hand over to the shared route: one travel step to where it begins.
        here = sim.pos
        dest = ZONE_NAMES.get(shared_start[3], CFG['shared_node'])
        how = '' if here and continent(here[3]) == continent(shared_start[3]) else ' - ' + crossing_text(here, shared_start[3])
        sim.emit(f"[G {shared_start[1]},{shared_start[2]} {shared_start[0]} Travel to {CFG['shared_node']}, {dest}{how}]")
        lo, hi = 1, max(sim.L, 2)
        # Capitals aren't named: titles are the key for players' saved progress.
        zones = [ZONE_NAMES.get(min(start_areas), '')] + \
            [ZONE_NAMES.get(a, '') for a in sorted(follow_areas) if a not in CAPITALS]
        title = f"{FACTION} 1-{hi} {', '.join(zones)} ({display})"
        steps = with_expected_levels(sim.steps)
        out_files.append((f'Start_{key}.lua', title, steps, lo, hi, races, None, None))
        print(f'{title}: {len(steps)} steps, ends level {sim.L}, ~{sim.t / 3600:.1f}h played, '
              f'hearth steps {sum(1 for l in steps if l.startswith(("[S ", "[H ")))}, '
              f'skipped as slow {len(sim.slow - sim.done)}')

    # Shared route from the faction's hand-over point
    def shared_pass(banned, keep):
        sim = Sim(FMASK, level=CFG['shared_level'], banned=banned, prior=starter_done, keep=keep)
        sim.trained = {c: CFG['shared_level'] for c in TRAINERS}   # starters end with training
        sim.cdone = collections.defaultdict(set, {c: set(v) for c, v in starter_cdone.items()})
        sim.cprior = {c: set(v) for c, v in starter_cdone.items()}
        index_maps(sim)
        sim.pos = next(fm for fm in FMS if fm['node'] == CFG['shared_node'])['loc']
        segs = sim.run(until_level=60)
        return sim, segs

    def converge(banned, keep, label):
        banned = set(banned)
        for it in range(10):
            sim, segs = shared_pass(banned, keep)
            new = sim.dropped - banned
            if label:
                print(f'  {label} {it + 1}: level {sim.L}, {len(sim.steps)} steps, dropped {len(new)} new')
            if not new:
                break
            banned |= new
        return sim, segs, banned

    scope = dungeon_scope()
    def dungeon_done(sim):
        got = sim.done | starter_done
        return sum(1 for qid, q in scope.items() if qid in got or any(e in got for e in q.exclusive))

    sim, segs, banned = converge(set(), {}, 'pass')
    # Retry dropped chain steps toward dungeon quests, one at a time, taken only once you're at
    # their level. Dropping them early bars the dungeon quests they lead to for the rest of the
    # passes. The simulator is chaotic, so a retry is kept only when the route then does more
    # dungeon quests without getting much slower.
    keep, best = {}, dungeon_done(sim)
    for qid in sorted(q for q in banned if q in DUNGEON_FEEDERS and q not in CORR_SKIP):
        for late in RETRY_LATE:
            tsim, tsegs, tbanned = converge(banned - {qid}, {**keep, qid: late}, None)
            got = dungeon_done(tsim)
            if got > best and tsim.t <= sim.t * RETRY_SLOWER:
                print(f'  retry {qid} {QUESTS[qid].name} from level {QUESTS[qid].level + late}: '
                      f'dungeon quests {best} -> {got}, {sim.t / 3600:.1f}h -> {tsim.t / 3600:.1f}h')
                sim, segs, banned, best = tsim, tsegs, tbanned, got
                keep[qid] = late
                break
    remap = prune_unfinished(sim)
    segs = [(m, remap[a], remap[b], l0, l1) for m, a, b, l0, l1 in segs]
    print('  pruned', sim.removed, 'steps for quests the route never finishes')
    guides = split_guides(FACTION, sim, segs, set())
    learned_so_far = set()
    names = [g['title'] for g in guides]
    for i, g in enumerate(guides):
        seg = sim.steps[g['a']:g['b']]
        nxt = names[i + 1] if i + 1 < len(names) else None
        if nxt is not None:
            # A guide chains on when its last step is done, whatever your level. Players
            # slower than the route's pace would land in the next guide levels short (a level
            # 31 sent to Razorfen Downs), so end each guide on a level check: one level of
            # slack below where the next guide starts. It's done at once when you're on pace.
            start = guides[i + 1]['l0']
            need = start - 1
            if need > g['l0']:
                lvl = seg[-1][1] if seg else g['l1']
                seg = seg + [(f"[L {need}]", lvl),
                             (f"The next guide starts around level {start}. Below {need}? "
                              f"Grind here or finish leftover quests first.", lvl)]
        steps = with_expected_levels(seg)
        hi = 60 if nxt is None else max(g['l1'], g['l0'] + 1)   # last guide carries you to 60
        if nxt is None:
            g['title'] = re.sub(r' \d+-\d+ ', f" {g['l0']}-60 ", g['title'], count=1)
            if i > 0:
                prev = out_files[-1]
                out_files[-1] = prev[:6] + (g['title'],) + prev[7:]
        out_files.append((f'{FACTION}_{i + 1:02d}.lua', g['title'], steps, g['l0'], hi, None, nxt, set(learned_so_far)))
        for s in steps:
            m = re.match(r'\[P ([^|\]]+)', s)
            if m:
                learned_so_far.add(m.group(1).strip())
    # starters chain into the first shared guide
    first_shared = names[0] if names else None
    for f in os.listdir(OUTDIR):
        if f.endswith('.lua'):
            os.remove(os.path.join(OUTDIR, f))
    for fname, title, steps, lo, hi, races, nxt, known in out_files:
        if races and first_shared:
            nxt = first_shared
        write_guide(os.path.join(OUTDIR, fname), title, steps, lo, hi, races, nxt, known)
    print(f'shared: {len(sim.steps)} steps in {len(guides)} guides, ends level {sim.L}, '
          f'~{sim.t / 3600:.1f}h played from level {CFG["shared_level"]}; '
          f'hours at level 30/40/50/60: ' + ' / '.join(f'{sim.level_times.get(L, 0) / 3600:.0f}' for L in (30, 40, 50, 60)) +
          f'; grind levels {sum(1 for l, _ in sim.steps if l.startswith("[L "))}; skipped as slow {len(sim.slow - sim.done)}')
    globals()['LAST_SHARED_SIM'] = sim
    for g in guides:
        print('  ', g['title'], g['b'] - g['a'], 'steps')
    json.dump({'files': [f[0] for f in out_files], 'titles': [f[1] for f in out_files]},
              open(os.path.join(SP, 'out', f'{FACTION}_index.json'), 'w'))

    starter_steps = [f[2] for f in out_files if f[5]]
    shared_steps = [line for f in out_files if not f[5] for line in f[2]]
    runs = sum(1 for line in shared_steps if line.startswith('[D '))
    found = audit_dungeons(starter_steps, shared_steps, sim)
    new = [msg for qid, msg in found if qid not in CORR_DUNGEON_BACKLOG]
    fixed = sorted(set(CORR_DUNGEON_BACKLOG) - {qid for qid, _ in found})
    print(f'dungeon rule: {len(dungeon_scope())} dungeon quests in scope, {runs} runs, '
          f'{len(CORR_DUNGEON_EXEMPT)} exempt, backlog {len(CORR_DUNGEON_BACKLOG) - len(fixed)}, '
          f'{len(new)} violation(s)')
    for msg in new:
        print('  DUNGEON', msg)
    for qid in fixed:
        print(f'  dungeon backlog: {qid} is fixed, remove it from corrections.json dungeon_backlog.{FACTION}')
    if new:
        print('dungeon rule FAILED: fix the simulator or add the quest to dungeon_exempt with the reason')
        sys.exit(1)


if __name__ == '__main__':
    main()
