#!/usr/bin/env python3
"""
Turn EMI's solar data and NZTA's vehicle register into the static files
the map serves.

Runs weekly in GitHub Actions. Road positions come from OpenStreetMap via
Overpass, queried once per regional council (~16 requests) rather than
once per statistical area (~2,100). A full run takes about 45 minutes,
most of it the vehicle register's per-district make/model queries.

    EMI street CSV ─┐
    EMI region CSV ─┼─> join on (SA2 area + street name) ─> docs/streets.geojson
    OSM road data ──┘

    EMI trends report (GUEHMT) ─> docs/trends.json, council % and batteries
    NZTA Motor Vehicle Register ─> docs/ev.json, docs/ev_boundaries.geojson

Outputs everything under docs/, which GitHub Pages serves to the map.
See ARCHITECTURE.md for the methodology behind each figure.
"""

import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

import requests

# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

EMI_BASE = ("https://emidatasets.blob.core.windows.net/publicdata/Datasets/"
            "Retail/SolarInstallations/")
STREET_CSV = EMI_BASE + "SolarInstallationsByStreet.csv"
REGION_CSV = EMI_BASE + "SolarInstallationsByRegion.csv"

# Total ICPs (not just solar) by network reporting region -- lets us show
# "% of connections with solar", not just raw counts. The file is
# date-stamped and moves monthly, so we scrape the current link off the
# page rather than hardcoding a URL.
ICP_TOTALS_PAGE = "https://www.emi.ea.govt.nz/Retail/Datasets/MarketStructure/ICPandMeteringDetails"
ICP_TOTALS_LINK_RE = re.compile(r'href="([^"]*\d{8}_MarketShareByMEPandTrader\.csv)"')

# ICPs by ANZSIC industry classification per network region, same page as
# the total-ICPs file above -- gives a real ratio of all-connections to
# residential-only connections, used to scale a town's Census-dwelling
# estimate up to a full-ICP estimate (see fetch_anzsic_ratios).
ANZSIC_LINK_RE = re.compile(r'href="([^"]*\d{8}_MeterCategoryByLevel1ANZSIC\.csv)"')

# Official regional council boundaries (Eagle Technology, sourced from
# Stats NZ, CC-BY-4.0) -- used to decide which council an SA2/town falls
# inside, and to power the "regions within map view" filter. Network
# operators' footprints can't stand in for these: they don't follow
# council lines (most of Nelson city is served by Network Tasman, while
# "Nelson Electricity" is a small embedded network).
REGC_SERVICE = (
    "https://services.arcgis.com/XTtANUDT8Va4DLwI/arcgis/rest/services/"
    "nz_regional_councils/FeatureServer/0/query"
)
REGC_BOUNDS_CACHE = "regc_bounds.json"

# LINZ's Suburbs and Localities (CC-BY-4.0, mirrored publicly on ArcGIS
# Online -- no LINZ account/API key needed). Each row is a named locality
# (e.g. "Albert Town") tagged with the larger town it belongs to via
# major_name (e.g. "Wānaka") -- exactly the "one row per real town"
# granularity for the dashboard, without needing SA2's finer split
# ("Wanaka North"/"Wanaka West") or a district-level ("Queenstown-Lakes")
# grouping that would merge Queenstown and Wānaka together.
TOWN_ANCHORS_SERVICE = (
    "https://services.arcgis.com/xdsHIIxuCWByZiCB/arcgis/rest/services/"
    "LINZ_NZ_Suburbs_and_Localities/FeatureServer/0/query"
)
TOWN_ANCHORS_CACHE = "town_anchors.json"
# Each named town's real footprint -- the union of its LINZ locality
# polygons. Streets and Census dwellings are assigned by containment in
# these; see fetch_town_polygons.
TOWN_POLYGONS_CACHE = "town_polygons.json"

# Real 2018 and 2023 Census occupied-private-dwelling counts, one point
# (SA1 centroid) per statistical area nationally -- same Stats NZ ArcGIS
# org as the boundary layers below. Lets small towns (below EMI's
# per-network-region % granularity) get an *estimated* connection
# percentage: real dwellings inside the town's real boundary, not a
# population/household-size guess (see write_town_boundaries).
SA1_CENSUS_SERVICE = (
    "https://services.arcgis.com/XTtANUDT8Va4DLwI/arcgis/rest/services/"
    "Key_Census_Insights_2018_and_2023_by_SA1/FeatureServer/19/query"
)
SA1_CENSUS_CACHE = "sa1_dwellings.json"

# Stats NZ's official urban/rural classification, used to tell a farm
# apart from a business inside a rural town. Its own categories already
# draw exactly that line: a small town's built-up area (supermarket and
# all) is a "Small urban area" or "Rural settlement", while the paddocks
# around it are "Rural other" (e.g. Methven and Darfield townships
# classify urban, points a few km out classify rural).
#
# Only the *non*-rural polygons are fetched: rural is everything else.
# That's 597 small areas rather than 68 enormous ones covering 96% of
# the country, and it makes "is this rural?" a single negative test.
# Geometry is simplified to ~11m, which cuts the cache from ~47MB to
# ~1.6MB without changing any classification at street-point scale.
URBAN_AREAS_SERVICE = (
    "https://services2.arcgis.com/vKb0s8tBIA3bdocZ/arcgis/rest/services/"
    "Urban_Rural_Areas_2026/FeatureServer/0/query"
)
URBAN_AREAS_CACHE = "urban_areas.json"
URBAN_CLASSES = ("11", "12", "13", "14", "21")   # major/large/medium/small urban, rural settlement
URBAN_SIMPLIFY_DEG = 0.0001                      # ~11m
# A street point within this distance of an urban/settlement boundary is
# treated as inside it. Stats NZ boundaries hug the coastline and the
# fetched polygons are simplified by ~11 m, so a shore road or edge street
# can land a few metres outside the town it plainly belongs to (Frankton
# Road, Queenstown: 27 m into the lake). Degrees of latitude, so 100 m
# north-south and ~75 m east-west at NZ latitudes.
URBAN_EDGE_TOLERANCE_M = 100

# EMI's 39 "network reporting regions" (real distributor footprints, not
# fabricated) grouped under their NZ regional council. A handful of
# networks straddle a council boundary -- those are marked, and the
# grouping is a display choice only; every number shown is still the
# real, unmodified EMI/network figure.
NETWORK_TO_COUNCIL = {
    "Bay of Islands (Top Energy)": "Northland",
    "Whangārei and Kaipara (Northpower)": "Northland",
    "Waitemata (Vector)": "Auckland",
    "Auckland (Vector)": "Auckland",
    "Counties (Counties Power)": "Auckland",          # spans into Waikato district
    "Thames Valley (Powerco)": "Waikato",
    "Waikato (WEL Networks)": "Waikato",
    "Waipa (Waipa Networks)": "Waikato",
    "King Country (The Lines Company)": "Waikato",    # spans into Manawatū-Whanganui
    "Taupō (Unison Networks)": "Waikato",
    "Tauranga (Powerco)": "Bay of Plenty",
    "Eastern Bay of Plenty (Horizon Energy)": "Bay of Plenty",
    "Rotorua (Unison Networks)": "Bay of Plenty",
    "Tairāwhiti and Wairoa (Firstlight Network)": "Gisborne",  # Wairoa is technically Hawke's Bay
    "Hawke's Bay (Unison Networks)": "Hawke's Bay",
    "Central Hawke's Bay (Centralines)": "Hawke's Bay",
    "Southern Hawke's Bay (Scanpower)": "Manawatū-Whanganui",  # Tararua district
    "Taranaki (Powerco)": "Taranaki",
    "Manawatū (Powerco)": "Manawatū-Whanganui",
    "Whanganui (Powerco)": "Manawatū-Whanganui",
    "Kāpiti and Horowhenua (Electra)": "Wellington",  # Horowhenua is Manawatū-Whanganui
    "Wairarapa (Powerco)": "Wellington",
    "Wellington (Wellington Electricity)": "Wellington",
    "Tasman (Network Tasman)": "Tasman",
    "Nelson (Nelson Electricity)": "Nelson",
    "Marlborough (Marlborough Lines)": "Marlborough",
    "Buller (Buller Electricity)": "West Coast",
    "West Coast (Westpower)": "West Coast",
    "North Canterbury (MainPower NZ)": "Canterbury",
    "Central Canterbury (Orion New Zealand)": "Canterbury",
    "Ashburton (Electricity Ashburton)": "Canterbury",
    "South Canterbury (Alpine Energy)": "Canterbury",
    "Waitaki (Network Waitaki)": "Otago",
    "Central Otago (Aurora Energy)": "Otago",
    "Queenstown (Aurora Energy)": "Otago",
    "Frankton (Lakelands)": "Otago",
    "Dunedin (Aurora Energy)": "Otago",
    "Otago (OtagoNet)": "Otago",
    "Southland (The Power Company)": "Southland",
    "Invercargill (Electricity Invercargill)": "Southland",
}

# The archive layer (Eagle Technology, sourced from Stats NZ, CC-BY-4.0),
# not just current-year boundaries -- see get_areas() for why.
SA2_SERVICE = (
    "https://services.arcgis.com/XTtANUDT8Va4DLwI/arcgis/rest/services/"
    "nz_statistical_areas_2_archive/FeatureServer/0/query"
)

# Verified-working mirrors first (checked 2026-08-15): private.coffee and
# kumi.systems currently don't respond at all, and a 180s timeout per dead
# mirror meant every single lookup paid up to 6 minutes before reaching a
# working one -- ~2,100 areas at that rate is measured in days, not hours.
OVERPASS_MIRRORS = [
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
OVERPASS_TIMEOUT = 90   # live testing showed 3-44s depending on server load
                        # and area size; this comfortably covers that while
                        # still capping a dead mirror far below the old 180s

ROAD_CACHE = "road_cache.json"      # {sa2: {street: [lng, lat]}} -- committed
# Simplified road lines (the parts inside each street's SA2), kept only for
# streets with business solar -- the farm estimate looks along the whole
# road, not just at its centre point. {sa2: {street: [[[lng, lat], ...], ...]}}
ROAD_LINES_CACHE = "road_lines.json"
# {sa2: {street: packed line}} -- committed, see _pack_glow. Versioned
# by GLOW_SCALE: entries packed at another scale can't be mixed in.
GLOW_SCALE = 100000        # coordinates in 1e-5 degree units (~1 m)
GLOW_SIMPLIFY = 0.00008    # ~8 m: follows a street's curves at street zoom
GLOW_CACHE = "road_glow_v2.json"
OUT_STREET_LINES = "docs/street_lines.json"   # the map's "lines" view
SA2_CACHE = "sa2_areas.json"        # {sa2: [name, s, w, n, e]}   -- committed
OUT_GEOJSON = "docs/streets.geojson"
OUT_META = "docs/meta.json"
OUT_UNPLACED = "docs/unplaced_streets.json"   # search-only, see build()
OUT_TRENDS = "docs/trends.json"
OUT_REGION_BOUNDARIES = "docs/region_boundaries.geojson"
OUT_TOWN_BOUNDARIES = "docs/town_boundaries.geojson"

# The previous release's figures, kept purely so this run can attach a
# release-over-release change/changePct -- per region (the leaderboard),
# per district (EVs) and per street (the "+N since" in street popups).
# See rolling_baseline(). Small summary numbers only, no geometry.
PREV_TOWN_TOTALS = "previous_town_totals.json"   # per-region solar totals (historical name)
PREV_EV_TOTALS = "previous_ev_totals.json"
PREV_STREET_COUNTS = "previous_counts.json"

# EMI's "Installed distributed generation trends" report (GUEHMT) --
# monthly ICP-count history since 2014, exportable as CSV per fuel type
# and region granularity, keyless. Same report the rest of this pipeline
# is a snapshot of; this pulls the time series instead.
GUEHMT_URL = "https://www.emi.ea.govt.nz/Retail/Download/DataReport/CSV/GUEHMT"

# ----------------------------------------------------------------------
# EV dashboard -- a second, independent dataset the map can switch to.
# Built entirely from NZTA's Motor Vehicle Register (MVR): a live,
# keyless ArcGIS table of every currently-registered NZ vehicle (~5.9M
# rows). Never downloaded whole -- every number here comes from a
# server-side grouped-count query, same idea as EMI's own pre-aggregated
# figures, just aggregated by us instead of them.
# ----------------------------------------------------------------------

# NZTA names each published MVR service after the month they stood it
# up -- "MVR_Mar26", and "MVR_May23" before that. The current one *is*
# refreshed in place, so the name is a birth date, not a data vintage --
# but the day NZTA stands up the next one, a pinned name either 404s or,
# worse, keeps quietly serving a frozen copy. So resolve it by searching
# ArcGIS for whatever NZTA currently publishes, and keep the known-good
# name only as a fallback for when that search is unreachable.
MVR_SEARCH = "https://www.arcgis.com/sharing/rest/search"
MVR_SEARCH_QUERY = 'owner:Open.Data_NZTA title:"Motor Vehicle Register" type:"Feature Service"'
MVR_SERVICE_FALLBACK = (
    "https://services.arcgis.com/CXBb7LAjgIIdcsPt/arcgis/rest/services/"
    "MVR_Mar26/FeatureServer/0/query"
)
# Resolved once per run by resolve_mvr_service(); every _mvr_query reads
# this rather than re-searching.
MVR_SERVICE = MVR_SERVICE_FALLBACK

# Real Territorial Authority (district/city council) boundaries -- the
# MVR tags every vehicle with its owner's TLA directly, so unlike solar
# this needs no town-anchor approximation: TLA *is* the real, official
# "town level" granularity. Same ArcGIS org as the regional council
# boundaries above.
TLA_SERVICE = (
    "https://services.arcgis.com/XTtANUDT8Va4DLwI/arcgis/rest/services/"
    "nz_territorial_authorities/FeatureServer/0/query"
)
TLA_BOUNDS_CACHE = "tla_bounds.json"
OUT_EV = "docs/ev.json"
OUT_EV_BOUNDARIES = "docs/ev_boundaries.geojson"

# Vehicle categories for the EV dashboard, drawn straight from the MVR's
# own VEHICLE_TYPE/BODY_TYPE fields, not guessed from make/model. Vans are real BODY_TYPE values
# ("LIGHT VAN"/"HEAVY VAN") that show up under *both* the
# "PASSENGER CAR/VAN" and "GOODS VAN/TRUCK/UTILITY" VEHICLE_TYPE
# buckets -- a real quirk of NZ's vehicle classification (e.g. a
# passenger-configured Hyundai Staria vs a goods-configured Toyota
# HiAce), not a data error -- so Cars excludes them explicitly to
# avoid double-counting the same vehicle in two categories.
# Motorbikes covers MOPED and MOTORCYCLE; ATV (quad bikes) is left
# out even though the MVR tags it BODY_TYPE="MOTORCYCLE" too, since
# it isn't what "motorbike" means in common usage. Utes are any UTILITY
# body, including double-cabs registered as passenger cars; buses with a
# truck body stay buses. Each vehicle lands in at most one category.
EV_CATEGORIES = [
    ("Cars", "VEHICLE_TYPE = 'PASSENGER CAR/VAN' AND BODY_TYPE NOT IN ('LIGHT VAN','HEAVY VAN','UTILITY')"),
    ("Utes", "BODY_TYPE = 'UTILITY'"),
    ("Vans", "BODY_TYPE IN ('LIGHT VAN','HEAVY VAN')"),
    ("Motorbikes", "VEHICLE_TYPE IN ('MOTORCYCLE','MOPED')"),
    ("Trucks", "BODY_TYPE IN ('FLAT-DECK TRUCK','ARTICULATED TRUCK','OTHER TRUCK',"
               "'CAB AND CHASSIS ONLY') AND (VEHICLE_TYPE IS NULL OR VEHICLE_TYPE <> 'BUS')"),
    ("Buses", "VEHICLE_TYPE = 'BUS'"),
    ("Tractors", "VEHICLE_TYPE = 'TRACTOR'"),
]

# The fleet an EV share is measured against: every registered vehicle
# except trailers and caravans. Those are ~15% of the register (about
# 880,000) and have no engine at all, so counting them would understate
# every "% of the fleet" figure -- nationally 1.8% against a true 2.2%
# of powered vehicles. Per-category shares are unaffected (no category
# includes trailers).
#
# Mobile machines (forklifts, ~28,000, about 2,000 of them electric) are
# left out of both sides too: they're registered but aren't road vehicles,
# and counted ~1.8% of "electric vehicles" as forklifts.
NON_FLEET_TYPES = ("TRAILER/CARAVAN", "TRAILER NOT DESIGNED FOR H/WAY USE", "MOBILE MACHINE")
FLEET_WHERE = ("(VEHICLE_TYPE IS NULL OR VEHICLE_TYPE NOT IN ("
               + ",".join(f"'{t}'" for t in NON_FLEET_TYPES) + "))")
EV_WHERE = f"MOTIVE_POWER = 'ELECTRIC' AND {FLEET_WHERE}"

# Rotorua Lakes District's territory straddles Bay of Plenty and
# Waikato -- most of its area and Rotorua city itself is Bay of Plenty,
# but the district's geometric centroid falls on its (larger, rural)
# Waikato-side land. Other TLAs resolve correctly via real
# point-in-polygon against council boundaries; Rotorua and Waitaki
# (below) are the exceptions, the same kind of
# real-world straddle NETWORK_TO_COUNCIL above already documents.
TLA_REGION_OVERRIDES = {
    "Rotorua District": "Bay of Plenty",
    # Same straddle the other way: Waitaki's rural north bank of the
    # river is in Canterbury, but Oamaru and most of its people are in
    # Otago, which is the council it belongs to.
    "Waitaki District": "Otago",
}

# EMI spells one council without macrons across *every* one of its
# datasets -- GUEHMT and the installs-by-region file both say
# "Manawatu-Wanganui" where the real council name (and Stats NZ's
# boundaries) say "Manawatū-Whanganui". It is the only mismatch across
# all 16 councils in both sources. Applied at every point an EMI council
# name enters this file, so every dataset keys on the same spelling.
EMI_COUNCIL_ALIASES = {
    "Manawatu-Wanganui": "Manawatū-Whanganui",
}


def emi_council(name):
    """EMI's spelling of a council name -> the real one."""
    return EMI_COUNCIL_ALIASES.get(name, name)

SUPPRESSED = 2       # EMI's "3 or less" counted as this many
# When a street's solar is a grid-scale solar farm rather than rooftop:
# averaging 1 MW+ per connection, and either outside towns (farm and rural
# business rooftops run to a few hundred kW), or 3 MW+ per connection, or
# a published street total of 5 MW+ -- inside towns the largest warehouse
# and airport rooftops reach ~2 MW per connection but never 5 MW a street,
# while solar farms beside a settlement do.
GRID_SCALE_KW = 1000
GRID_SCALE_URBAN_KW = 3000
GRID_SCALE_STREET_KW = 5000

session = requests.Session()
session.headers["User-Agent"] = "nz-solar-map/1.0 (github actions; weekly build)"


def get(url, retries=3, backoff=10, **kwargs):
    """session.get() with retries -- most of this file's data sources are
    government ArcGIS/statistics endpoints, and a plain single-shot
    request would turn one transient hiccup (a slow day, a dropped
    connection) into a whole feature going missing for a week, even
    though the endpoint is otherwise fine. Every non-Overpass fetch in
    this file goes through here (Overpass gets its own retry-and-
    multi-mirror handling in overpass(), since it fails far more often
    and needs a bigger hammer).
    """
    last_exc = None
    for attempt in range(retries):
        try:
            r = session.get(url, **kwargs)
            r.raise_for_status()
            return r
        except Exception as exc:                      # noqa: BLE001
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(backoff)
    raise last_exc


# ----------------------------------------------------------------------
# Street name matching
# ----------------------------------------------------------------------

ABBREV = {
    "RD": "ROAD", "ST": "STREET", "AVE": "AVENUE", "AV": "AVENUE",
    "DR": "DRIVE", "CRES": "CRESCENT", "PL": "PLACE", "TCE": "TERRACE",
    "TER": "TERRACE", "LN": "LANE", "CT": "COURT", "HWY": "HIGHWAY",
    "GRV": "GROVE", "GRVE": "GROVE", "PDE": "PARADE", "CL": "CLOSE",
    "CLSE": "CLOSE", "BLVD": "BOULEVARD", "MT": "MOUNT", "SH": "STATE HIGHWAY",
    "HTS": "HEIGHTS",
}

# EMI's PhysicalAddressStreet always carries a formal street-type suffix
# (postal-address convention); OSM's own `name` tag sometimes doesn't --
# common for private roads, rural accessways and paddock tracks, e.g. a
# real Queenstown road is EMI "O'LEARYS PADDOCK ROAD" but OSM just
# "O'Learys Paddock". _strip_street_type() lets geocode() retry a lookup
# with the trailing suffix removed -- fallback only (see geocode()),
# never in place of an exact match, so it can't merge two distinctly
# named real streets that happen to share everything but the suffix.
STREET_TYPE_WORDS = set(ABBREV.values()) | {
    "ROAD", "STREET", "LANE", "PLACE", "DRIVE", "CRESCENT", "TERRACE",
    "COURT", "AVENUE", "WAY", "CLOSE", "GROVE", "RISE", "PARADE",
    "HIGHWAY", "TRACK", "LOOP", "RIDGE", "ESPLANADE", "QUAY", "SQUARE",
    "ROW", "WALK", "BEND", "CIRCLE", "CIRCUIT", "MEWS",
}


def _strip_street_type(norm):
    """'O LEARYS PADDOCK ROAD' -> 'O LEARYS PADDOCK', or None if the
    normalised name doesn't end in a recognised street-type word (or
    would be empty without it -- a bare "ROAD" shouldn't fall back to
    "").
    """
    words = norm.split()
    if len(words) > 1 and words[-1] in STREET_TYPE_WORDS:
        return " ".join(words[:-1])
    return None


def normalise(name):
    """EMI writes 'QUEEN ST', OSM writes 'Queen Street'.

    Only the final word is expanded, so 'St Andrews Road' keeps its
    saint instead of becoming 'Street Andrews Road'.

    Northland's EMI data appends "(PVT)" to private-road addresses --
    a real marker of who owns/maintains the road, not part of the
    road's own name, and never present in OSM's name tag -- stripped
    before anything else so "Dryland Track (Pvt)" still finds OSM's
    plain "Dryland Track". Nearly all of Northland's otherwise-unmatched
    (PVT) streets are in OSM under their plain name.

    Many OSM way names carry macrons on te reo Māori words ("Kākāpō
    Street") while EMI's own street field never does ("Kakapo Street") --
    NFD-decomposing and dropping the combining-mark codepoints (the same
    technique the frontend's own place search already uses for e.g.
    "Wanaka"/"Wānaka") folds a macron vowel down to its plain letter
    *before* the character-class filter below, which would otherwise
    silently blank out each accented letter into a space and mangle the
    whole word (e.g. "KĀKĀPŌ" -> "K K P", never matching anything).
    """
    if not name:
        return ""
    name = re.sub(r"\(PVT\)\s*$", "", name.strip(), flags=re.IGNORECASE)
    name = "".join(c for c in unicodedata.normalize("NFD", name) if unicodedata.category(c) != "Mn")
    words = re.sub(r"[^A-Z0-9 ]", " ", name.upper()).split()
    return " ".join(
        ABBREV[w] if (i == len(words) - 1 and w in ABBREV) else w
        for i, w in enumerate(words)
    )


def load(path, default):
    if os.path.exists(path):
        with open(path) as fh:
            return json.load(fh)
    return default


# Datasets that failed this run. Every optional source below is wrapped
# in its own try/except so one upstream outage can't take the whole
# build down -- but each of those saves sits *inside* its try, so a
# failure means that file simply isn't rewritten and the previously
# committed copy keeps being served. That's the right behaviour (stale
# real data beats no data), but on its own it's invisible: the run still
# goes green and the site still looks fine, so an upstream that broke in
# March wouldn't be noticed in August. Recording failures here lets the
# workflow surface them and go red *after* committing whatever did
# succeed. See BUILD_STATUS / report_failures().
FAILURES = []
BUILD_STATUS = "build_status.json"


def note_failure(dataset, exc, consequence):
    """Record (and print) an optional dataset failing, so the run can be
    marked failed at the end without losing the data that did build.
    """
    FAILURES.append({"dataset": dataset, "error": str(exc), "consequence": consequence})
    print(f"{dataset} unavailable ({exc}) -- {consequence}")


def reconcile(totals, region_tree, towns):
    """Check the figures about to be published against the source they
    claim to come from, and record a failure if they disagree.

    This exists because the pipeline has two kinds of number and it is
    easy to mix them up: figures EMI publishes directly (exact, and
    expected to add up), and figures derived from the privacy-suppressed
    street file (necessarily approximate -- 82% of its rows are "3 or
    less"). A regression that quietly starts summing the second kind
    where the first kind belongs is invisible in the UI but makes the
    whole dashboard irreconcilable with its source.

    Anything reported here is a real disagreement to explain, not a
    tolerance to widen.
    """
    checks = []

    def check(name, got, expected):
        """Exact identity. Used only where the source guarantees one."""
        ok = expected is not None and got is not None and got == expected
        checks.append((name, f"{got:,}" if isinstance(got, int) else got,
                       f"{expected:,}" if isinstance(expected, int) else expected, ok))
        return ok

    # Identities EMI's own file guarantees, so any drift is our bug.
    if totals.get("resIcps") is not None and totals.get("busIcps") is not None:
        check("national residential + business == national total",
              totals["resIcps"] + totals["busIcps"], totals.get("icps"))
    for r in region_tree:
        if "resIcps" in r and "busIcps" in r:
            if not check(f"{r['name']}: residential + business == total",
                         r["resIcps"] + r["busIcps"], r["icps"]):
                break   # one example is enough to diagnose; don't flood the log

    print("\nReconciliation against EMI's published figures:")
    for name, got, expected, ok in checks:
        print(f"  [{'ok' if ok else 'FAIL'}] {name}: {got} vs {expected}")

    # EMI's own aggregations don't perfectly agree with each other: its
    # NZ row, its 16 regional-council rows and its 39 network rows are
    # each internally consistent but differ slightly, because a small
    # number of connections aren't attributed to a council or network.
    # Measured live at 67 of 90,416 (0.07%). So this is reported as a
    # residual rather than asserted to zero -- but a threshold well
    # above it still catches the failure mode that matters: summing the
    # privacy-suppressed street file instead, which overstated the
    # country by 10.7%.
    RESIDUAL_LIMIT_PCT = 1.0
    if totals.get("icps") and region_tree:
        region_sum = sum(r["icps"] for r in region_tree)
        gap = totals["icps"] - region_sum
        pct = abs(gap) / totals["icps"] * 100
        verdict = "ok" if pct <= RESIDUAL_LIMIT_PCT else "FAIL"
        print(f"  [{verdict}] region sum {region_sum:,} vs EMI's NZ row {totals['icps']:,} "
              f"-- residual {gap:+,} ({pct:.2f}%, limit {RESIDUAL_LIMIT_PCT}%): "
              f"connections EMI doesn't attribute to any council")
        if pct > RESIDUAL_LIMIT_PCT:
            checks.append(("region sum vs national", f"{region_sum:,}", f"{totals['icps']:,}", False))

    bad = [c for c in checks if not c[3]]
    if bad:
        note_failure(
            "Reconciliation", f"{len(bad)} of {len(checks)} checks failed",
            "published figures disagree with EMI's own totals",
        )
    # Towns are built from geocoded streets, with suppressed streets
    # weighted to their council's measured average (suppressed_weights),
    # so they should land a little *under* EMI's total -- short by
    # roughly the streets that couldn't be placed on a road. Reported
    # rather than asserted, so the gap stays a known quantity.
    if towns and totals.get("icps"):
        town_sum = sum(t["icps"] for t in towns)
        print(f"  [info] town install sum {town_sum:,} vs EMI's {totals['icps']:,} "
              f"({town_sum / totals['icps'] * 100:.1f}%) -- expected slightly under 100%: "
              f"streets that couldn't be geocoded aren't in any town.")
    return not bad


def report_failures():
    """Write the run's failure list and emit a GitHub Actions error
    annotation per failure. Doesn't exit -- main() must still return
    normally so the workflow's commit step runs and publishes whatever
    did build; the workflow fails the job afterwards off this file.
    """
    save(BUILD_STATUS, {
        "ran": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "failures": FAILURES,
    }, indent=2)
    for f in FAILURES:
        print(f"::error title=Stale dataset: {f['dataset']}::"
              f"{f['error']} -- {f['consequence']} "
              f"(the previously committed file is still being served)")


def content_vintage(*parts):
    """A short fingerprint of the figures themselves, used as a dataset's
    "vintage" for change tracking. EMI rewrites its files (and bumps
    Last-Modified) far more often than the numbers in them change, so a
    date-keyed baseline kept rolling forward onto identical data and
    every change came out as zero. A fingerprint only moves when the
    data does."""
    import hashlib
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


BASELINE_MIN_DAYS = 7


def rolling_baseline(path, vintage, totals, date=None):
    """(baseline_totals, snapshot_to_save) for a change comparison.

    The snapshot only moves on when the *source* publishes something new,
    not on every pipeline run -- otherwise any run between two releases
    compares the data with itself, every change comes out as zero, and
    the leaderboard (which drops non-gainers) shows nothing.

    `vintage` identifies the release (content_vintage for EMI, NZTA's
    dataLastEditDate for the vehicle register); `date` is that release's
    publication date, kept alongside so the UI can say what a change is
    measured since. An older snapshot saved as a flat {key: value} dict
    is read as totals of unknown vintage.
    """
    snap = load(path, {}) or {}
    if snap and "vintage" not in snap:
        snap = {"vintage": None, "totals": snap}
    if snap.get("vintage") == vintage:
        # Nothing new upstream: keep comparing against the same release
        # as last time, and leave the stored snapshot alone.
        return snap.get("baseline") or {}, snap
    # EMI republishes almost daily, so rolling on every new release left
    # "+N since" measured over a day or two (and a manual run reset it).
    # Only move on once the stored release is at least a week old; until
    # then keep the snapshot, and its baseline, as they are.
    try:
        age = (datetime.fromisoformat(str(date)[:10]) - datetime.fromisoformat(str(snap.get("date"))[:10])).days
    except (TypeError, ValueError):
        age = None
    if snap.get("baseline") and age is not None and 0 <= age < BASELINE_MIN_DAYS:
        return snap.get("baseline") or {}, snap
    return snap.get("totals") or {}, {
        "vintage": vintage,
        "date": date,
        "totals": totals,
        "baselineVintage": snap.get("vintage"),
        # Snapshots written before dates were stored used the date itself
        # as the vintage, so fall back to that when it looks like one.
        "baselineDate": snap.get("date") or (
            snap.get("vintage") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(snap.get("vintage"))) else None),
        "baseline": snap.get("totals") or {},
    }


def _change(current, previous):
    """(change, changePct) against a prior run's total for the same
    area -- the leaderboard's whole data source. None/None (rather than
    treating a missing previous total as 0) both on this area's very
    first appearance, and on the very first run this feature has ever
    seen -- either way there's no real prior number to compare against,
    and claiming e.g. "+100%" against a fabricated zero baseline would be
    a fake signal, not a real one.
    """
    if not previous:
        return None, None
    change = current - previous
    return change, round(change / previous * 100, 1)


def save(path, obj, indent=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=indent)
    os.replace(tmp, path)


# ----------------------------------------------------------------------
# Step 1 - SA2 areas (cached; boundaries only change at census time)
# ----------------------------------------------------------------------

# EMI's data references a handful of SA2s with no land boundary (inlets,
# oceanic areas), so a few unknown codes are normal. More than this means
# EMI has moved to a boundary vintage the cache predates.
SA2_UNKNOWN_TOLERANCE = 20


def get_areas(required_codes=()):
    """{SA2 code: [name, s, w, n, e]}, cached. Refetched when EMI's data
    references more than SA2_UNKNOWN_TOLERANCE codes the cache doesn't
    have -- Stats NZ revises SA2 boundaries with each Census, and without
    this every street in a new-vintage SA2 would silently fail to place.
    """
    cached = load(SA2_CACHE, None)
    if cached:
        unknown = {c for c in required_codes if c not in cached}
        if len(unknown) <= SA2_UNKNOWN_TOLERANCE:
            print(f"Areas: {len(cached)} (cached)")
            return cached
        print(f"{len(unknown)} SA2 codes in EMI's data aren't in {SA2_CACHE} -- refetching boundaries")
        try:
            return _fetch_areas(required_codes)
        except Exception as exc:                       # noqa: BLE001
            note_failure("SA2 boundaries", exc, "streets in new SA2s can't be placed until the refetch succeeds")
            return cached
    return _fetch_areas(required_codes)


def _fetch_areas(required_codes=()):
    """Every SA2 boundary vintage from Stats NZ's archive layer, reduced
    to bboxes and cached.

    The archive (not just the current-year layer) matters: EMI's street
    data references a mix of SA2 vintages, including codes retired in
    boundary revisions. Querying every year and keeping the newest
    boundary per code covers current *and* legacy codes.

    No maxAllowableOffset: the geometry is only reduced to a bbox here,
    and a simplified polygon's bbox can be much smaller than the real
    one (small SA2s lose whole edges), which would reject genuine road
    matches near the cut-off side. The bbox is all that's kept, so full
    precision costs nothing downstream beyond a heavier fetch.
    """
    print("Fetching SA2 boundaries from Stats NZ (all vintages)...")
    areas, offset = {}, 0
    while True:
        r = get(SA2_SERVICE, timeout=180, params={
            "where": "1=1", "orderByFields": "dataset_year ASC",
            "outFields": "SA2_code,SA2_name,dataset_year",
            "returnGeometry": "true",
            "geometryPrecision": 5, "f": "geojson",
            "resultOffset": offset, "resultRecordCount": 1000,
        })
        feats = r.json().get("features", [])
        if not feats:
            break
        for f in feats:
            if not f.get("geometry"):
                continue
            xs, ys = [], []

            def scan(c):
                if isinstance(c[0], (int, float)):
                    xs.append(c[0]); ys.append(c[1])
                else:
                    for s in c:
                        scan(s)

            scan(f["geometry"]["coordinates"])
            if not xs:
                continue
            # Later years overwrite earlier ones (ordered ASC), so each
            # code ends up with its most recent known boundary.
            areas[str(f["properties"]["SA2_code"])] = [
                f["properties"]["SA2_name"],
                min(ys), min(xs), max(ys), max(xs),
            ]
        offset += len(feats)

    save(SA2_CACHE, areas)
    print(f"Areas: {len(areas)}")
    still = {c for c in required_codes if c not in areas}
    if len(still) > SA2_UNKNOWN_TOLERANCE:
        note_failure("SA2 boundaries", f"{len(still)} of EMI's SA2 codes have no boundary, e.g. "
                     f"{', '.join(sorted(still)[:5])}", "their streets can't be placed on the map")
    return areas


# ----------------------------------------------------------------------
# Step 2 - EMI data
# ----------------------------------------------------------------------

def icp_value(raw):
    if isinstance(raw, str) and "less" in raw.lower():
        return SUPPRESSED, True
    try:
        return int(float(raw)), False
    except (TypeError, ValueError):
        return 0, False


def fetch_csv(url):
    print(f"Downloading {url.rsplit('/', 1)[-1]}...")
    r = get(url, timeout=300)
    return r.content.decode("utf-8-sig", errors="replace")


def fetch_data_date(url):
    """When EMI itself last published this file (its HTTP Last-Modified
    header), not when our own pipeline happened to run -- the two can
    easily disagree by days or weeks, since EMI republishes on its own
    monthly cadence while this runs weekly. "Updated" should describe how
    fresh the *data* is, not how recently a cron job fired; a run on the
    20th showing "Updated August" would wrongly claim a month whose real
    figures EMI hasn't finished publishing yet. None (falling back to
    today's date at the call site) if the header is ever missing.
    """
    try:
        r = session.head(url, timeout=30)
        r.raise_for_status()
        last_modified = r.headers.get("Last-Modified")
        if last_modified:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(last_modified).date().isoformat()
    except Exception:                                  # noqa: BLE001
        pass
    return None


def read_streets(text):
    """One record per (area, street), with the three segments merged.

    Different spellings can normalise to the same street ("X WAY" and
    "X WAY (PVT)", "PARAPARA -TOATOA" / "PARAPARA-TOATOA"), so rows are
    added together rather than overwriting each other; the record is
    flagged suppressed if any part of it was."""
    import csv
    import io

    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        code = (row.get("StatisticalArea2Code") or "").strip()
        street = (row.get("PhysicalAddressStreet") or "").strip()
        if not code or not street:
            continue
        key = (code, normalise(street))
        rec = out.setdefault(key, {
            "street": street.title(),
            "area": (row.get("StatisticalArea2Name") or "").strip(),
            "code": code, "icps": 0, "res": 0, "bus": 0,
            "kW": 0.0, "est": False,
        })
        n, suppressed = icp_value(row.get("ICPs"))
        seg = row.get("MarketSegment")
        if seg == "All":
            rec["icps"] += n
            rec["est"] = rec["est"] or suppressed
            raw_sum = (row.get("GenerationCapacityKilowattsSum") or "").strip()
            if raw_sum:
                try:
                    rec["kW"] += float(raw_sum)
                except ValueError:
                    pass
            else:
                # EMI blanks the exact Sum for small-cell-suppressed rows
                # (privacy: "3 or less" ICPs) -- but still publishes a
                # real per-ICP Avg for that same row, since an average
                # alone doesn't identify a household the way an exact
                # count/sum pair could. Every non-suppressed row has a
                # Sum (~= Avg * ICPs) and every suppressed row a blank Sum
                # with a real Avg, so Avg * this row's placeholder count
                # is a grounded estimate. Leaving it at 0 would drop the
                # capacity of ~80% of street records from every total
                # summed over them.
                try:
                    avg = float(row.get("GenerationCapacityKilowattsAvg") or 0)
                    rec["kW"] += avg * n
                except ValueError:
                    pass
        elif seg == "Res":
            rec["res"] += n
        elif seg == "Bus":
            rec["bus"] += n
    return out


def read_regions(text):
    """National and per-network-region solar totals for the dashboard,
    including EMI's own residential/business split.

    Res and Bus are real published rows, not an apportionment: Res + Bus
    equals the All row exactly for every region (reconcile() checks it).
    """
    import csv
    import io

    totals, networks, councils = {}, {}, {}
    for row in csv.DictReader(io.StringIO(text)):
        seg = row.get("MarketSegment")
        if seg not in ("All", "Res", "Bus"):
            continue
        n, _ = icp_value(row.get("ICPs"))
        try:
            kw = round(float(row.get("GenerationCapacityKilowattsSum") or 0), 1)
        except ValueError:
            kw = 0.0
        if row.get("RegionType") == "NZ":
            bucket = totals
        elif row.get("RegionType") == "NWK_REPORTING_REGION":
            bucket = networks.setdefault(row.get("Region"), {})
        elif row.get("RegionType") == "REG_COUNCIL":
            # EMI's own council attribution. Preferred over rolling the
            # network regions up ourselves via NETWORK_TO_COUNCIL: it is
            # the publisher's own mapping, it sums exactly to the NZ row,
            # and it gets the embedded-network cases (Nelson) right
            # without needing a geographic workaround.
            bucket = councils.setdefault(emi_council(row.get("Region")), {})
        else:
            continue
        if seg == "All":
            bucket["icps"], bucket["kW"] = n, kw
        elif seg == "Res":
            bucket["resIcps"], bucket["resKW"] = n, kw
        else:
            bucket["busIcps"], bucket["busKW"] = n, kw
    return totals, networks, councils


def newest_dated_link(page, link_re):
    """The newest YYYYMMDD-stamped file matching link_re on an EMI page,
    as an absolute URL -- or None if the page has none.

    Picks by the date *in the filename* rather than trusting the page to
    list newest-first. EMI does currently list newest-first, so
    .search()'s first match happens to be right today -- but that's a
    presentation detail that could change without notice, and silently
    pulling last year's ICP totals would skew every "% of connections"
    on the map with nothing obviously broken to notice.
    """
    matches = link_re.findall(page)
    if not matches:
        return None
    newest = max(matches, key=lambda href: re.search(r"\d{8}", href).group(0))
    return "https://www.emi.ea.govt.nz" + newest if newest.startswith("/") else newest


def fetch_total_icps():
    """Total (not just solar) ICPs per network reporting region.

    The source file is a monthly, date-stamped CSV -- we scrape today's
    link off the EMI page rather than hardcoding a filename that expires.
    """
    page = get(ICP_TOTALS_PAGE, timeout=60).text
    url = newest_dated_link(page, ICP_TOTALS_LINK_RE)
    if not url:
        print("  ! Couldn't find the ICP totals CSV link -- skipping % of ICPs")
        return {}

    import csv
    import io

    text = fetch_csv(url)
    totals = {}
    for row in csv.DictReader(io.StringIO(text)):
        name = row.get("Network reporting region")
        n, _ = icp_value(row.get("ICPs (Total)"))
        totals[name] = totals.get(name, 0) + n
    return totals


def fetch_anzsic_ratios():
    """{council: total ICPs / residential ICPs}, from EMI's own ICP count
    by ANZSIC industry classification per network region (same page as
    fetch_total_icps, a different date-stamped CSV off it). ANZSIC L1
    code "0" is Residential; everything else is business/industrial.
    Rolled up from network to council via NETWORK_TO_COUNCIL, same as
    the rest of this file's region grouping.

    Used by write_town_boundaries to scale a town's real Census-dwelling
    count (residential-only) up to an estimated *total* ICP figure --
    the real ratio EMI's own data shows for that town's council, not a
    guessed multiplier.
    """
    page = get(ICP_TOTALS_PAGE, timeout=60).text
    url = newest_dated_link(page, ANZSIC_LINK_RE)
    if not url:
        print("  ! Couldn't find the ANZSIC breakdown CSV link -- skipping town % estimates")
        return {}

    import csv
    import io

    text = fetch_csv(url)
    totals, residential, agri = {}, {}, 0
    for row in csv.DictReader(io.StringIO(text)):
        region = row.get("Network reporting region")
        n, _ = icp_value(row.get("ICP count (total)"))
        totals[region] = totals.get(region, 0) + n
        if row.get("ANZSIC L1") == "0":
            residential[region] = residential.get(region, 0) + n
        elif row.get("ANZSIC L1") == "A":   # Agriculture, Forestry and Fishing
            agri += n

    council_totals, council_res = {}, {}
    for region, n in totals.items():
        council = NETWORK_TO_COUNCIL.get(region)
        if not council:
            continue
        council_totals[council] = council_totals.get(council, 0) + n
        council_res[council] = council_res.get(council, 0) + residential.get(region, 0)

    ratios = {
        c: council_totals[c] / council_res[c]
        for c in council_totals if council_res.get(c)
    }
    # National blend across every network, as a fallback for a council
    # whose own ratio is missing or unrepresentative (a council whose
    # network rollup is dominated by a neighbour's network, e.g. Nelson).
    # main() prefers GUEHMT's council-attributed ratio over these where
    # it's available.
    total_res = sum(residential.values())
    if total_res:
        ratios["__national__"] = sum(totals.values()) / total_res

    return ratios, agri


def fetch_urban_areas():
    """Stats NZ's urban areas and rural settlements as GeoJSON -- the
    footprints that a solar install must fall *outside* of to count as
    rural. See URBAN_AREAS_SERVICE for why it's the negative set.
    """
    cached = load(URBAN_AREAS_CACHE, None)
    if cached is not None:
        print(f"Urban/settlement areas: {len(cached.get('features', []))} (cached)")
        return cached

    print("Fetching Stats NZ urban/rural areas...")
    where = "IUR2026_V1_00 IN (" + ",".join(f"'{c}'" for c in URBAN_CLASSES) + ")"
    features, offset = [], 0
    while True:
        r = get(URBAN_AREAS_SERVICE, timeout=180, params={
            "where": where, "outFields": "IUR2026_V1_00,UR2026_V1_00_NAME",
            "returnGeometry": "true", "outSR": 4326,
            "maxAllowableOffset": URBAN_SIMPLIFY_DEG,
            "f": "geojson", "resultOffset": offset, "resultRecordCount": 200,
        })
        got = r.json().get("features", [])
        if not got:
            break
        features += got
        offset += len(got)
        if len(got) < 200:
            break

    if not features:
        raise RuntimeError("Urban/rural areas query returned nothing")
    out = {"type": "FeatureCollection", "features": features}
    save(URBAN_AREAS_CACHE, out)
    print(f"Urban/settlement areas: {len(features)}")
    return out


def rural_test_fn(urban_geojson):
    """A fn(lng, lat) -> True when that point is rural -- i.e. more than
    URBAN_EDGE_TOLERANCE_M outside every urban area and rural settlement.
    R-tree indexed, because this runs once per geocoded street (~36,000
    points).
    """
    from shapely.geometry import Point, shape
    from shapely.strtree import STRtree

    polys = [shape(f["geometry"]) for f in urban_geojson["features"] if f.get("geometry")]
    tree = STRtree(polys)

    tol_deg = URBAN_EDGE_TOLERANCE_M / 111_000

    def is_rural(lng, lat):
        p = Point(lng, lat)
        return len(tree.query(p, predicate="dwithin", distance=tol_deg)) == 0

    return is_rural


def fetch_sa1_dwellings():
    """[[lat, lng, dwellings_2018, dwellings_2023], ...] -- real Census
    occupied-private-dwelling counts, one point (SA1 centroid) per
    statistical area, nationally.

    Feeds _estimate_town_pcts' town-level % estimate: real dwellings in
    each town's real catchment (nearest-anchor, matched against these
    centroids -- see _nearest_town_fn), not a population/household-size
    guess. SA1 is Stats NZ's finest published granularity -- far smaller
    than the SA2 areas used elsewhere in this file -- so a centroid is
    precise enough without needing full SA1 geometry.
    """
    cached = load(SA1_CENSUS_CACHE, None)
    if cached is not None:
        print(f"SA1 dwelling points: {len(cached)} (cached)")
        return cached

    print("Fetching 2018/2023 Census dwelling counts by SA1...")
    rows, offset = [], 0
    while True:
        r = get(SA1_CENSUS_SERVICE, timeout=180, params={
            "where": "1=1",
            "outFields": "C18_DwellOccupancy_Occupied,C23_DwellOccupancy_Occupied",
            "returnCentroid": "true", "returnGeometry": "false", "f": "json",
            "outSR": 4326,   # this layer's native SR is NZTM (2193), not lat/lng
            "resultOffset": offset, "resultRecordCount": 2000,
        })
        feats = r.json().get("features", [])
        if not feats:
            break
        for f in feats:
            c = f.get("centroid")
            a = f["attributes"]
            c23 = a.get("C23_DwellOccupancy_Occupied")
            if not c or c23 is None:
                continue
            rows.append([c["y"], c["x"], a.get("C18_DwellOccupancy_Occupied") or 0, c23])
        offset += len(feats)

    save(SA1_CENSUS_CACHE, rows)
    print(f"SA1 dwelling points: {len(rows)}")
    return rows


def _bbox_of(geom):
    """[south, west, north, east] of a GeoJSON Polygon/MultiPolygon."""
    xs, ys = [], []

    def scan(c):
        if isinstance(c[0], (int, float)):
            xs.append(c[0]); ys.append(c[1])
        else:
            for s in c:
                scan(s)

    scan(geom["coordinates"])
    return [min(ys), min(xs), max(ys), max(xs)]


def _point_in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i, (xi, yi) in enumerate(ring):
        xj, yj = ring[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _point_in_polygon(x, y, coords, is_multi):
    """coords is GeoJSON Polygon or MultiPolygon coordinates: a polygon's
    first ring is its outer boundary, any further rings are holes."""
    for poly in (coords if is_multi else [coords]):
        if poly and _point_in_ring(x, y, poly[0]):
            if not any(_point_in_ring(x, y, ring) for ring in poly[1:]):
                return True
    return False


def council_of_point(lat, lng, councils):
    """Which council a point falls inside, checked properly (polygon,
    not bbox). NZ's regions are long and irregular, so adjacent
    councils' *bounding boxes* overlap heavily even though the councils
    themselves don't -- Otago's and Southland's boxes overlap enough
    that Invercargill's coordinates sit inside both. Bbox is used only
    to shortlist candidates before the precise check.
    """
    candidates = [name for name, c in councils.items()
                  if c["bbox"][0] <= lat <= c["bbox"][2] and c["bbox"][1] <= lng <= c["bbox"][3]]
    for name in candidates:
        c = councils[name]
        if _point_in_polygon(lng, lat, c["coords"], c["multi"]):
            return name
    return candidates[0] if candidates else None


def fetch_regional_councils():
    """Real regional-council polygons, keyed by the same council names
    used in NETWORK_TO_COUNCIL. Cached -- council boundaries essentially
    never change.

    Used to batch the geocoding queries (~16 requests instead of
    ~2,100, one per council), to assign each town/SA2 to its council for
    the dashboard, and (bbox only) to power the map-view filter.
    """
    cached = load(REGC_BOUNDS_CACHE, None)
    if cached:
        return cached

    print("Fetching regional council boundaries from Stats NZ...")
    # No maxAllowableOffset: for these large, coastline-heavy polygons it
    # doesn't just simplify, it corrupts -- a coarse offset collapses a
    # coastline like Otago's into a few rectangles, and real towns then
    # fail point-in-polygon for their own council. Full precision is
    # ~9k points per council, trivial for point-in-polygon.
    r = get(REGC_SERVICE, timeout=120, params={
        "where": "1=1", "outFields": "REGC_name",
        "returnGeometry": "true", "geometryPrecision": 6, "f": "geojson",
    })
    geo = r.json()

    councils = {}
    for f in geo["features"]:
        name = f["properties"].get("REGC_name", "")
        if name.endswith(" Region"):
            name = name[:-len(" Region")]
        if name in ("Area Outside",):     # offshore/exclusion polygon
            continue
        geom = f["geometry"]
        councils[name] = {
            "bbox": _bbox_of(geom),
            "coords": geom["coordinates"],
            "multi": geom["type"] == "MultiPolygon",
        }

    save(REGC_BOUNDS_CACHE, councils)
    return councils


def _compact_tlas(tlas):
    """{name: {"bbox", "point"}} -- all the pipeline uses from a TLA's
    full-precision polygon: its bbox (map-view filtering) and one
    representative point (region assignment and the label anchor). The
    full geometry cached as 95 MB of JSON, uncomfortably close to
    GitHub's 100 MB per-file limit, for two numbers per district."""
    out = {}
    for name, t in tlas.items():
        if "point" in t:
            out[name] = t
        else:
            lat, lng = _representative_point(t["coords"], t["multi"])
            out[name] = {"bbox": t["bbox"], "point": [lat, lng]}
    return out


def fetch_territorial_authorities():
    """TLA (district/city council) bboxes and representative points, for
    the EV dashboard. Cached -- these boundaries essentially never
    change. Fetched at full precision (see fetch_regional_councils for
    why simplification can corrupt a coastline) and then compacted; the
    choropleth draws from a separate simplified fetch
    (write_ev_boundaries).

    Unlike solar's towns, the EV data source (NZTA's vehicle register)
    already tags every vehicle with its real TLA directly -- these are
    only needed to derive each TLA's parent region (assign_tla_regions)
    and to filter districts to the map view.
    """
    cached = load(TLA_BOUNDS_CACHE, None)
    if cached:
        if any("coords" in t for t in cached.values()):
            cached = _compact_tlas(cached)
            save(TLA_BOUNDS_CACHE, cached)
        return cached

    print("Fetching territorial authority boundaries from Stats NZ...")
    r = get(TLA_SERVICE, timeout=120, params={
        "where": "1=1", "outFields": "TA_name_ascii",
        "returnGeometry": "true", "geometryPrecision": 6, "f": "geojson",
    })
    geo = r.json()

    tlas = {}
    for f in geo["features"]:
        name = f["properties"].get("TA_name_ascii", "")
        if not name or name in ("Area Outside Territorial Authority", "Chatham Islands Territory"):
            continue    # not part of any of the 16 mainland regions
        geom = f["geometry"]
        tlas[name] = {
            "bbox": _bbox_of(geom),
            "coords": geom["coordinates"],
            "multi": geom["type"] == "MultiPolygon",
        }

    tlas = _compact_tlas(tlas)
    save(TLA_BOUNDS_CACHE, tlas)
    return tlas


def write_ev_boundaries(ev_tla_rows):
    """docs/ev_boundaries.geojson -- TLA polygons for the EV choropleth,
    tagged with each TLA's stats so the frontend can colour them without
    a second lookup. A visually-simplified fetch (unlike
    fetch_territorial_authorities' full precision, which point-in-polygon
    needs to be exact) -- fine for a filled map layer, and cuts this from
    tens of MB to a few hundred KB.
    """
    print("Fetching simplified TLA boundaries for the EV choropleth...")
    r = get(TLA_SERVICE, timeout=120, params={
        "where": "1=1", "outFields": "TA_name_ascii",
        "returnGeometry": "true", "geometryPrecision": 4, "maxAllowableOffset": 0.005,
        "f": "geojson",
    })
    geo = r.json()

    by_name = {row["name"]: row for row in ev_tla_rows}
    features = []
    for f in geo["features"]:
        name = f["properties"].get("TA_name_ascii", "")
        row = by_name.get(name)
        if not row:
            continue
        features.append({
            "type": "Feature",
            "geometry": f["geometry"],
            "properties": {
                "name": name, "region": row["region"],
                "ev": row["ev"], "total": row["total"], "pct": row["pct"],
            },
        })

    save(OUT_EV_BOUNDARIES, {"type": "FeatureCollection", "features": features})


def write_region_boundaries(region_tree, tla_region, towns, sa1_dwellings, anzsic_ratios):
    """docs/region_boundaries.geojson -- for solar's "Regions" map mode.

    Drawn at TLA (district) granularity -- the same simplified shapes
    the EV choropleth uses. The choropleth's fill colour still comes
    from the *parent council's* real installs/MW/% (see
    build_region_tree) -- EMI's solar/%-of-ICPs join only exists at
    council granularity, so there's no real per-TLA figure to colour
    each shape by individually.

    But installs/MW themselves don't need EMI's join at all -- towns
    already carry real, geographically-placed install/kW figures (see
    build_towns), so summing the towns that fall inside each TLA's real
    boundary (point-in-polygon, not the council-wide total) gives every
    TLA its own genuine install/MW count. And for a district-level %,
    this reuses the same estimate _estimate_town_pcts builds for towns:
    real Census dwellings inside this exact TLA boundary, projected to
    the current year, scaled by the *parent council's* real
    residential/business ICP mix (EMI has no ANZSIC breakdown finer
    than council either) -- surfaced as "estPct", clearly an estimate,
    never confused with the real council-level "pct" that drives the
    colour.
    """
    from shapely.geometry import Point, mapping, shape
    from shapely.strtree import STRtree

    print("Fetching simplified TLA boundaries for the solar choropleth...")
    r = get(TLA_SERVICE, timeout=120, params={
        "where": "1=1", "outFields": "TA_name_ascii",
        "returnGeometry": "true", "geometryPrecision": 4, "maxAllowableOffset": 0.005,
        "f": "geojson",
    })
    geo = r.json()

    by_council = {row["name"]: row for row in region_tree}
    names, geoms, council_of = [], [], {}
    for f in geo["features"]:
        tla_name = f["properties"].get("TA_name_ascii", "")
        council_name = tla_region.get(tla_name)
        if council_name not in by_council:
            continue
        names.append(tla_name)
        geoms.append(shape(f["geometry"]).buffer(0))
        council_of[tla_name] = council_name

    tree = STRtree(geoms)

    def nearest_index(lng, lat):
        pt = Point(lng, lat)
        idx = tree.query(pt, predicate="intersects")
        if len(idx):
            return int(idx[0])
        return int(tree.nearest(pt))   # simplified boundary, tiny coastal gaps

    # Real installs/kW per TLA, from towns' already-real geographic data.
    tla_solar = [[0, 0.0] for _ in names]
    for t in towns:
        i = nearest_index(t["lng"], t["lat"])
        tla_solar[i][0] += t["icps"]
        tla_solar[i][1] += t["kW"]

    # Real Census dwellings inside each TLA's exact boundary, for estPct.
    tla_dwell = [[0, 0] for _ in names]
    for lat, lng, d18, d23 in sa1_dwellings:
        i = nearest_index(lng, lat)
        tla_dwell[i][0] += d18
        tla_dwell[i][1] += d23

    all_d18 = sum(v[0] for v in tla_dwell)
    all_d23 = sum(v[1] for v in tla_dwell)
    fallback_cagr = (all_d23 / all_d18) ** (1 / 5) - 1 if all_d18 else 0.0
    years_ahead = max(datetime.now(timezone.utc).year - CENSUS_YEAR, 0)
    national_ratio = anzsic_ratios.get("__national__")

    features = []
    for i, tla_name in enumerate(names):
        council_name = council_of[tla_name]
        row = by_council[council_name]
        icps, kW = tla_solar[i]
        d18, d23 = tla_dwell[i]
        est_pct = None
        if d23 >= 30:   # below this, the growth-rate projection is mostly noise
            cagr = (d23 / d18) ** (1 / 5) - 1 if d18 else fallback_cagr
            cagr = max(-0.05, min(0.15, cagr))
            est_dwellings = d23 * (1 + cagr) ** years_ahead
            # See _estimate_town_pcts for why a council's own ratio can
            # be unrepresentative (concretely Nelson) and needs a
            # national-blend fallback rather than just being omitted.
            if est_dwellings > 0:
                for ratio in (anzsic_ratios.get(council_name), national_ratio):
                    if not ratio:
                        continue
                    est_total = est_dwellings * ratio
                    if est_total >= icps:   # impossible otherwise -- omit, don't mislead
                        est_pct = round(icps / est_total * 100, 1)
                        break
        geom_dict = mapping(geoms[i])
        lat, lng = _representative_point(geom_dict["coordinates"], geom_dict["type"] == "MultiPolygon")
        features.append({
            "type": "Feature",
            "geometry": geom_dict,
            "properties": {
                # "name" is the parent council (what "pct"/the fill
                # colour measure); "tla" is this shape's own real name
                # with its own real icps/kW and estimated estPct.
                # lat/lng is this shape's single representative point
                # (frontend label anchor -- see _representative_point).
                "name": council_name, "tla": tla_name,
                "icps": icps, "kW": round(kW, 1), "pct": row["pct"],
                "estPct": est_pct,
                "lat": round(lat, 4), "lng": round(lng, 4),
            },
        })

    save(OUT_REGION_BOUNDARIES, {"type": "FeatureCollection", "features": features})


def _representative_point(coords, is_multi):
    """A single representative point for a (possibly fragmented)
    polygon -- the centroid of its largest ring, so a convoluted
    coastline (many small islands/inlets, e.g. Marlborough Sounds)
    still gets exactly one sensible anchor point instead of one per
    fragment. Used for region assignment (council_of_point needs a
    point, not a whole polygon) and as the single deliberate label
    anchor for choropleth map layers -- placing a symbol layer directly
    on a polygon source puts one label per *ring*, which spams a
    fragmented coastline with dozens of duplicate labels for one area.
    """
    ring = max((poly[0] for poly in (coords if is_multi else [coords])), key=len)
    lat = sum(p[1] for p in ring) / len(ring)
    lng = sum(p[0] for p in ring) / len(ring)
    return lat, lng


def assign_tla_regions(tlas, councils):
    """Which region each TLA belongs to -- derived geometrically (real
    point-in-polygon against council boundaries, same function used for
    every other region assignment in this file), not hand-typed, so it's
    checked against the same real boundary data everywhere else relies
    on. TLA_REGION_OVERRIDES covers the one exception among the 67
    (a TLA whose territory itself straddles two regions).

    Also returns each TLA's representative point (see
    _representative_point) -- the frontend's EV choropleth label layer.
    """
    result = {}
    centroids = {}
    for name, t in tlas.items():
        lat, lng = t["point"]
        centroids[name] = (lat, lng)
        if name in TLA_REGION_OVERRIDES:
            result[name] = TLA_REGION_OVERRIDES[name]
            continue
        result[name] = council_of_point(lat, lng, councils)
    return result, centroids


def segment_pcts_now(up, res_now, bus_now):
    """resPct/busPct for today's residential and business counts, over
    the residential and non-residential connection totals implied by
    EMI's latest uptake rates (see council_snapshot)."""
    out = {}
    res_total = up.get("resTotalIcps")
    if not res_total:
        return {k: up[k] for k in ("resPct", "busPct") if k in up}
    bus_total = up["totalIcps"] - res_total
    if res_now is not None:
        out["resPct"] = round(res_now / res_total * 100, 2)
    if bus_now is not None and bus_total > 0:
        out["busPct"] = round(bus_now / bus_total * 100, 2)
    return out


def build_region_tree(emi_councils, council_uptake, total_icps, council_bounds):
    """One row per regional council: installs, MW and the residential/
    business split from EMI's own per-council rows (read_regions), and
    % of connections from EMI's own published uptake rate for that
    council (council_snapshot). Both use EMI's regional-council
    attribution, so the % always describes the same area as the count
    beside it.

    Only if the trends report is unavailable does the % fall back to
    total ICPs rolled up from network reporting regions through
    NETWORK_TO_COUNCIL. Networks straddle council lines, so that
    denominator is approximate; where it is plainly impossible (fewer
    connections than solar installs -- Nelson, whose own network is a
    few blocks) the % is omitted rather than published.
    """
    rolled = {}
    for name, total in total_icps.items():
        council = NETWORK_TO_COUNCIL.get(name)
        if council:
            rolled[council] = rolled.get(council, 0) + total

    tree = []
    for council, row in emi_councils.items():
        if "icps" not in row:
            continue
        bounds = council_bounds.get(council)
        lat, lng = _representative_point(bounds["coords"], bounds["multi"]) if bounds else (None, None)
        up = council_uptake.get(council)
        if up:
            # The denominator (all connections) comes from EMI's uptake
            # rate for the latest trends month; the count is the near-
            # live region file. Recomputing the % from that count keeps
            # the figure and the "N of M" beside it on the same date --
            # the number of connections barely moves in a few weeks,
            # the number with solar does.
            total, pct_source = up["totalIcps"], "EMI uptake rate"
            pct = round(row["icps"] / total * 100, 2)
            seg_pcts = segment_pcts_now(up, row.get("resIcps"), row.get("busIcps"))
        else:
            total = rolled.get(council) or None
            pct = round(row["icps"] / total * 100, 2) if total and total >= row["icps"] else None
            pct_source = "network rollup" if pct is not None else None
            seg_pcts = {}
        entry = {
            "name": council,
            "icps": row["icps"],
            "kW": row.get("kW", 0.0),
            "totalIcps": total,
            "pct": pct,
            "pctSource": pct_source,
            "bbox": bounds.get("bbox") if bounds else None,
            "lat": round(lat, 4) if lat is not None else None,
            "lng": round(lng, 4) if lng is not None else None,
        }
        for k in ("resIcps", "resKW", "busIcps", "busKW"):
            if k in row:
                entry[k] = row[k]
        entry.update(seg_pcts)
        tree.append(entry)
    tree.sort(key=lambda r: r["pct"] if r["pct"] is not None else -1, reverse=True)
    return tree


def fetch_town_anchors():
    """One representative point per named NZ town ('major_name' in
    LINZ's Suburbs and Localities data), used to group solar
    installations by real, commonly-recognised town rather than a
    statistical-area fragment: SA2 alone would split "Wanaka" into
    "Wanaka North"/"Wanaka West"/etc, and a district-level grouping would
    merge Queenstown and Wanaka into one "Queenstown-Lakes" bucket.

    The anchor for each major_name cluster is the centroid of its
    highest-population locality (not every cluster has a locality
    literally named the same as its major_name).
    """
    cached = load(TOWN_ANCHORS_CACHE, None)
    if cached:
        return cached

    print("Fetching NZ town/locality names from LINZ...")
    best = {}   # major_name -> (population, [lat, lng])
    offset = 0
    while True:
        r = get(TOWN_ANCHORS_SERVICE, timeout=120, params={
            "where": "1=1", "outFields": "major_name,population_estimate",
            "returnCentroid": "true", "returnGeometry": "false", "f": "json",
            "resultOffset": offset, "resultRecordCount": 2000,
        })
        feats = r.json().get("features", [])
        if not feats:
            break
        for f in feats:
            name = f["attributes"].get("major_name")
            pop = f["attributes"].get("population_estimate") or 0
            c = f.get("centroid")
            if not name or not c:
                continue
            if name not in best or pop > best[name][0]:
                best[name] = (pop, [c["y"], c["x"]])
        offset += len(feats)

    anchors = {name: pt for name, (pop, pt) in best.items()}
    save(TOWN_ANCHORS_CACHE, anchors)
    return anchors


def fetch_town_polygons():
    """{major_name: GeoJSON geometry} -- each named town's footprint, the
    union of its LINZ locality polygons. Cached: localities change rarely
    and the fetch is several MB.

    Used two ways: to *assign* streets and Census dwellings to a town
    (see _nearest_town_fn) and to draw the Towns map mode. Assigning by
    nearest town centre instead (one point per town) goes badly wrong
    beside cities: a small town's catchment swallows the city's outer
    suburbs, and island coastlines snap to the nearest mainland town
    across the water. Containment in the town's real footprint has
    neither failure mode.
    """
    cached = load(TOWN_POLYGONS_CACHE, None)
    if cached:
        return cached

    from shapely.geometry import shape, mapping
    from shapely.ops import unary_union

    print("Fetching LINZ locality polygons for town footprints...")
    groups, offset = {}, 0
    while True:
        r = get(TOWN_ANCHORS_SERVICE, timeout=180, params={
            "where": "1=1", "outFields": "major_name",
            "returnGeometry": "true", "geometryPrecision": 4, "maxAllowableOffset": 0.002,
            "f": "geojson", "resultOffset": offset, "resultRecordCount": 2000,
        })
        feats = r.json().get("features", [])
        if not feats:
            break
        for f in feats:
            name = f["properties"].get("major_name")
            geom = f.get("geometry")
            if not name or not geom:
                continue
            # buffer(0) repairs the minor self-intersections
            # maxAllowableOffset's simplification sometimes introduces --
            # a standard fix, not a precision compromise: unary_union
            # refuses to run on invalid geometry otherwise.
            groups.setdefault(name, []).append(shape(geom).buffer(0))
        offset += len(feats)

    out = {}
    for name, polys in groups.items():
        try:
            out[name] = mapping(unary_union(polys))
        except Exception as exc:                       # noqa: BLE001
            print(f"  ! Couldn't merge locality boundary for {name}: {exc}")
    save(TOWN_POLYGONS_CACHE, out)
    return out


CENSUS_YEAR = 2023   # the Census SA1_CENSUS_SERVICE's dwelling counts come from


def census_projection_check():
    """Town and district estimates project Census dwellings forward from
    CENSUS_YEAR. That's reasonable for a few years; beyond that the
    projection error grows faster than the estimate is worth, and a
    newer Census will have been published. Flags the run (once) so the
    source gets updated rather than quietly extrapolating for a decade.
    """
    years = datetime.now(timezone.utc).year - CENSUS_YEAR
    if years > 6 and not any(f["dataset"] == "Census vintage" for f in FAILURES):
        note_failure("Census vintage", f"dwelling counts are from {CENSUS_YEAR}, projected {years} years forward",
                     "update SA1_CENSUS_SERVICE and CENSUS_YEAR to the latest Census")


def _estimate_town_pcts(towns, town_anchors, sa1_dwellings, anzsic_ratios, polygons=None):
    """Attaches row["estPct"] in place to entries of `towns`, for towns
    small enough that EMI has no real per-town ICP total to divide by
    (see build_towns). An *estimate*, built entirely from real numbers:

      1. Real 2018 and 2023 Census occupied-dwelling counts inside the
         town's real catchment -- SA1 centroids assigned through the
         *same* _nearest_town_fn rule build_towns uses for installs
         (containment in the town's LINZ footprint, nearest anchor only
         outside every footprint), so installs and dwellings are never
         drawn from different-sized catchments; see fetch_sa1_dwellings
         for the source.
      2. The town's own real 2018->2023 dwelling growth rate, compounded
         forward to the current year (clamped to +-5%/15% annually --
         a guard against small-sample noise in low-dwelling towns, not
         a claim about real growth ceilings).
      3. Scaled from a residential dwelling count to a full ICP estimate
         using its council's real residential/total ICP mix (EMI's own
         ANZSIC breakdown -- see fetch_anzsic_ratios).

    Two approximations remain even so -- dwellings aren't exactly
    residential ICPs, and a town's business density is assumed to match
    its whole council's -- which is why this is surfaced in the UI as
    an estimate, never with the same weight as the real region %.
    Towns where the chain doesn't produce a sane number (no dwelling
    data, no council ratio, or an impossible result) are left with no
    estPct at all -- the same "omit rather than mislead" rule the real
    percentages elsewhere in this file already follow.
    """
    if not sa1_dwellings or not anzsic_ratios or not town_anchors:
        return
    census_projection_check()

    nearest_town = _nearest_town_fn(town_anchors, polygons)
    sums = {}   # name -> [dwellings_2018, dwellings_2023]
    for lat, lng, d18, d23 in sa1_dwellings:
        acc = sums.setdefault(nearest_town(lat, lng), [0, 0])
        acc[0] += d18
        acc[1] += d23

    # A town with too few (or zero) 2018 dwellings to compute its own
    # growth rate falls back to the national rate across every matched
    # town, rather than getting no estimate at all.
    all_d18 = sum(v[0] for v in sums.values())
    all_d23 = sum(v[1] for v in sums.values())
    fallback_cagr = (all_d23 / all_d18) ** (1 / 5) - 1 if all_d18 else 0.0

    years_ahead = max(datetime.now(timezone.utc).year - CENSUS_YEAR, 0)
    by_name = {t["name"]: t for t in towns}

    national_ratio = anzsic_ratios.get("__national__")

    for name, (d18, d23) in sums.items():
        row = by_name.get(name)
        # Below ~30 dwellings the 2018->2023 ratio swings wildly on a
        # handful of houses -- too little signal for a compounded
        # projection to mean anything.
        if not row or d23 < 30:
            continue
        cagr = (d23 / d18) ** (1 / 5) - 1 if d18 else fallback_cagr
        cagr = max(-0.05, min(0.15, cagr))
        est_dwellings = d23 * (1 + cagr) ** years_ahead
        if est_dwellings <= 0:
            continue
        # Try the council's own ratio first; if it's missing, or -- as
        # happens for Nelson -- produces an "impossible" result (a
        # smaller estimated total than the real install count already
        # observed, because that council's own network-derived ratio is
        # unrepresentative; see fetch_anzsic_ratios), fall back to the
        # national blend rather than dropping the estimate entirely.
        for ratio in (anzsic_ratios.get(row["council"]), national_ratio):
            if not ratio:
                continue
            est_total_icps = est_dwellings * ratio
            if est_total_icps >= row["icps"]:
                row["estPct"] = round(row["icps"] / est_total_icps * 100, 1)
                break


def write_town_boundaries(towns, town_anchors=None, sa1_dwellings=None, anzsic_ratios=None, polygons=None):
    """docs/town_boundaries.geojson -- each town's footprint (the union
    of its LINZ locality polygons, see fetch_town_polygons) for solar's
    "Towns" map mode. The same footprints decide which town a street or
    Census dwelling belongs to, so what's drawn is exactly the catchment
    the numbers come from. A footprint can extend well beyond the
    built-up area where a locality group includes surrounding rural
    land; that's LINZ's own grouping.

    Also computes each town's estPct (see _estimate_town_pcts) when
    Census and connection-mix data are available -- mutates `towns` in
    place, so meta.json picks it up too.
    """
    from shapely.geometry import shape, mapping

    footprints = polygons or fetch_town_polygons()
    by_name = {t["name"]: t for t in towns}
    merged_by_name = {name: shape(g) for name, g in footprints.items() if name in by_name}

    try:
        _estimate_town_pcts(towns, town_anchors, sa1_dwellings, anzsic_ratios, footprints)
    except Exception as exc:                       # noqa: BLE001
        print(f"  ! Town %-estimate step failed ({exc}) -- towns will show no estPct")

    features = []
    for name, merged in merged_by_name.items():
        row = by_name[name]
        features.append({
            "type": "Feature",
            "geometry": mapping(merged),
            "properties": {
                "name": name, "council": row["council"],
                "icps": row["icps"], "kW": row["kW"], "councilPct": row.get("councilPct"),
                "estPct": row.get("estPct"),
                "councilBattInstalls": row.get("councilBattInstalls"),
                "councilBattPct": row.get("councilBattPct"),
            },
        })

    save(OUT_TOWN_BOUNDARIES, {"type": "FeatureCollection", "features": features})


GUEHMT_MW_COLUMN = "Total capacity installed (MW)"
GUEHMT_NEW_AVG_COLUMN = "Avg. capacity - new installations (kW)"
GUEHMT_NEW_COUNT_COLUMN = "ICP count - new installations"
# EMI's own "% of ICPs with this fuel type" for the region -- solar ICPs
# over that region's total ICPs, both counted under the same regional
# council attribution. This is the figure the site publishes as a
# region's "% of connections" (see council_snapshot).
GUEHMT_UPTAKE_COLUMN = "ICP uptake rate (%)"


def _fetch_guehmt(fuel_type, region_type, market_segment=None):
    """One slice of the GUEHMT report, as
    {region name: {date: {"icps", "mw", "avgNew", "uptake"}}}, with EMI's
    council names normalised through emi_council().

    Every metric comes out of one response: GUEHMT's CSV export carries
    all of its columns regardless of the report's own "Show" setting,
    so capacity, uptake rate and the new-installation average cost
    nothing beyond the request already being made.

    market_segment picks EMI's own market split -- None/"All", "Res",
    "Com", "Ind" (also "SME", but that one is a cross-cutting subset,
    not a fourth exclusive bucket: Res + Com + Ind sums exactly to All,
    while SME on its own is larger than Com).
    """
    params = {
        "DateFrom": "20130901",
        "DateTo": datetime.now(timezone.utc).strftime("%Y%m%d"),
        "FuelType": fuel_type, "RegionType": region_type, "_rsdr": "ALL",
    }
    if market_segment:
        params["MarketSegment"] = market_segment
    # EMI occasionally answers one of these requests with an error page
    # instead of the CSV (seen 14 Oct 2026; the same request worked a
    # minute later), so retry a couple of times before calling it a
    # format change.
    for attempt in range(3):
        r = get(GUEHMT_URL, timeout=180, params=params)
        text = r.content.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        start = next((i for i, ln in enumerate(lines) if ln.startswith("Month end,")), None)
        if start is not None:
            break
        time.sleep(20 * (attempt + 1))
    if start is None:
        raise RuntimeError("GUEHMT CSV format changed -- no 'Month end,' header found")

    import csv
    import io

    def num(row, col, dp):
        try:
            return round(float(row.get(col) or 0), dp)
        except ValueError:
            return 0.0

    def num_or_none(row, col, dp):
        # Blank means "nothing to average/count this month", which must
        # not become a real-looking 0 (a 0 kW average on the chart).
        try:
            return round(float(row.get(col) or ""), dp)
        except ValueError:
            return None

    def rate(row):
        # None rather than 0 when the column is missing or blank, so a
        # renamed column falls back to the network-derived % instead of
        # publishing 0% everywhere.
        try:
            v = float(row.get(GUEHMT_UPTAKE_COLUMN) or "")
        except ValueError:
            return None
        return v if v > 0 else None

    by_region = {}
    for row in csv.DictReader(io.StringIO("\n".join(lines[start:]))):
        name = row.get("Region name")
        date = row.get("Month end")   # DD/MM/YYYY
        if not name or not date:
            continue
        try:
            icps = int(float(row["ICP count"]))
        except (TypeError, ValueError):
            continue
        d, m, y = date.split("/")
        by_region.setdefault(emi_council(name), {})[f"{y}-{m}-{d}"] = {
            "uptake": rate(row),
            "icps": icps,
            "mw": num(row, GUEHMT_MW_COLUMN, 3),
            # Average size of the systems connected *that month*, as EMI
            # publishes it. Can't be derived from the cumulative figures
            # (those give the lifetime average), and can't be summed
            # across regions either -- so it's read per region, and the
            # national series takes it from GUEHMT's own NZ row.
            "avgNew": num_or_none(row, GUEHMT_NEW_AVG_COLUMN, 2),
            # Connections that gained solar that month, as EMI counts
            # them. Not the same as the month-on-month change in "ICP
            # count": that is net of systems removed and connections
            # moved between regions, and runs a little lower.
            "new": num_or_none(row, GUEHMT_NEW_COUNT_COLUMN, 0),
        }
    return by_region


def fetch_trends():
    """Monthly solar-install history since 2014, at council and network-
    reporting-region granularity, alongside how many of those installs
    also have a battery -- real EMI figures, the time-series view of the
    same "Installed distributed generation trends" report the rest of
    this pipeline draws a single snapshot from.

    Returns (trends, snapshot). trends is docs/trends.json. snapshot is
    the latest month's council and national figures EMI publishes in
    the same report -- see council_snapshot().
    """
    print("Fetching historical install trends from EMI...")
    council_all = _fetch_guehmt("solar_all", "REG_COUNCIL")
    council_batt = _fetch_guehmt("solarplusbattery", "REG_COUNCIL")
    council_res = _fetch_guehmt("solar_all", "REG_COUNCIL", "Res")
    network_all = _fetch_guehmt("solar_all", "NWK_REPORTING_REGION_DIST")
    network_batt = _fetch_guehmt("solarplusbattery", "NWK_REPORTING_REGION_DIST")
    network_res = _fetch_guehmt("solar_all", "NWK_REPORTING_REGION_DIST", "Res")
    # The national new-install average and uptake rate are ratios, so they
    # can't be summed from the councils the way counts and capacity can --
    # taken from GUEHMT's own New Zealand rows instead.
    nz_all = _fetch_guehmt("solar_all", "NZ")
    nz_res = _fetch_guehmt("solar_all", "NZ", "Res")
    nz_batt = _fetch_guehmt("solarplusbattery", "NZ")

    dates = sorted({d for series in council_all.values() for d in series}
                    | {d for series in network_all.values() for d in series})

    BLANK = {"icps": 0, "mw": 0.0, "avgNew": None, "uptake": None, "new": None}

    def new_count(row):
        return int(row["new"]) if row.get("new") is not None else None

    def series_for(all_map, batt_map, res_map):
        out = {}
        for name in all_map:
            # mw comes only off the all-solar pull: the battery pull's
            # own capacity column is the capacity of battery-equipped
            # systems, which isn't what "total installed MW" means here.
            # resAvgNewKW is residential-only and month-specific, which
            # is why it needs its own segment pull.
            out[name] = {
                "installs": [all_map[name].get(d, BLANK)["icps"] for d in dates],
                "newInstalls": [new_count(all_map[name].get(d, BLANK)) for d in dates],
                "battery": [batt_map.get(name, {}).get(d, BLANK)["icps"] for d in dates],
                # New solar-with-battery connections that month (EMI's own
                # count, from the battery pull's new-installations column).
                "newBattery": [new_count(batt_map.get(name, {}).get(d, BLANK)) for d in dates],
                "mw": [all_map[name].get(d, BLANK)["mw"] for d in dates],
                "resAvgNewKW": [res_map.get(name, {}).get(d, BLANK)["avgNew"] for d in dates],
            }
        return out

    councils = series_for(council_all, council_batt, council_res)
    networks = series_for(network_all, network_batt, network_res)

    # National from GUEHMT's own New Zealand rows, not the sum of
    # councils: about 70 solar connections (and ~18 MW) aren't attributed
    # to any council, so the sum runs short of EMI's national figure.
    # Falls back to the sum for any month the NZ rows lack.
    nz_row = nz_res.get("New Zealand", {})
    nz_tot, nz_bat = nz_all.get("New Zealand", {}), nz_batt.get("New Zealand", {})

    def nat(key, src, field, dp=None):
        out = []
        for i, d in enumerate(dates):
            row = src.get(d)
            v = row[field] if row and row.get(field) is not None else sum(
                (c[key][i] or 0) for c in councils.values())
            out.append(round(v, dp) if dp is not None else v)
        return out

    national = {
        "installs": nat("installs", nz_tot, "icps"),
        "newInstalls": [new_count(nz_tot[d]) if d in nz_tot else None for d in dates],
        "battery": nat("battery", nz_bat, "icps"),
        "newBattery": [new_count(nz_bat[d]) if d in nz_bat else None for d in dates],
        "mw": nat("mw", nz_tot, "mw", 3),
        "resAvgNewKW": [nz_row.get(d, BLANK)["avgNew"] for d in dates],
    }

    trends = {"dates": dates, "national": national, "councils": councils, "networks": networks}
    snapshot = council_snapshot(council_all, council_res, council_batt,
                                nz_all.get("New Zealand", {}), nz_row)
    return trends, snapshot


def _segment_pcts(entry, all_row, res_row):
    """Adds resTotalIcps, resPct and busPct to a snapshot entry, all from
    the same GUEHMT month. EMI's market segments split every ICP into
    residential and non-residential (SME + commercial + industrial), so
    non-residential is simply all minus residential, on both sides."""
    if not (res_row and res_row["uptake"] and res_row["icps"]):
        return
    res_total = round(res_row["icps"] / res_row["uptake"] * 100)
    entry["resTotalIcps"] = res_total
    entry["resPct"] = round(res_row["uptake"], 2)
    bus_total = entry["totalIcps"] - res_total
    bus_solar = all_row["icps"] - res_row["icps"]
    if bus_total > 0 and bus_solar >= 0:
        entry["busPct"] = round(bus_solar / bus_total * 100, 2)


def council_snapshot(council_all, council_res, council_batt, nz_all, nz_res):
    """The latest month's council and national figures from GUEHMT, each
    measured under EMI's own regional-council attribution:

      pct            EMI's published uptake rate (solar ICPs / all ICPs)
      totalIcps      the all-ICP count that rate implies
      resTotalIcps   residential ICPs, from the residential uptake rate
      resPct         EMI's residential uptake rate (residential solar / residential ICPs)
      busPct         non-residential solar / non-residential ICPs, from the two above
      battery        solar ICPs that also have a battery

    This is what "% of connections" is published from. The alternative
    -- dividing a council's solar count by total ICPs rolled up from
    EMI's network reporting regions -- mixes two attributions: networks
    don't follow council lines (Network Tasman serves most of Nelson
    city, Network Waitaki serves Oamaru in Otago, Electra serves
    Horowhenua in Manawatū-Whanganui), so the rolled-up denominator
    belongs to a different area from the numerator. That put Tasman at
    roughly half its real rate and left Nelson without one.
    """
    def latest(series):
        if not series:
            return None, None
        d = max(series)
        return d, series[d]

    out, month = {}, None
    for name, series in council_all.items():
        d, row = latest(series)
        if not row or not row["uptake"] or not row["icps"]:
            continue
        month = max(month or d, d)
        entry = {
            "month": d,
            "icps": row["icps"],
            "pct": round(row["uptake"], 2),
            "totalIcps": round(row["icps"] / row["uptake"] * 100),
        }
        _segment_pcts(entry, row, (council_res.get(name) or {}).get(d))
        batt = (council_batt.get(name) or {}).get(d)
        if batt is not None:
            entry["battery"] = batt["icps"]
        out[name] = entry

    national = None
    d, row = latest(nz_all)
    if row and row["uptake"] and row["icps"]:
        national = {"month": d, "icps": row["icps"], "pct": round(row["uptake"], 2),
                    "totalIcps": round(row["icps"] / row["uptake"] * 100)}
        _segment_pcts(national, row, nz_res.get(d))
    return {"month": month, "councils": out, "national": national}


# ----------------------------------------------------------------------
# EV dashboard
# ----------------------------------------------------------------------

def resolve_mvr_service():
    """Point MVR_SERVICE at whatever Motor Vehicle Register service NZTA
    currently publishes, and return that service's real data vintage
    (its layer's dataLastEditDate) as YYYY-MM-DD.

    The vintage is the EV equivalent of fetch_data_date's Last-Modified
    for the solar CSVs: when NZTA last refreshed the register, not when
    this pipeline happened to run. Without it a frozen upstream would
    still be stamped with today's date and look perfectly fresh.

    Falls back to the pinned MVR_SERVICE_FALLBACK (and a None vintage)
    if the search is unreachable -- a search outage shouldn't take the
    EV dashboard down while the service it would have found is fine.
    """
    global MVR_SERVICE
    try:
        r = get(MVR_SEARCH, timeout=60, params={
            "q": MVR_SEARCH_QUERY, "f": "json", "num": 25,
            "sortField": "created", "sortOrder": "desc",
        })
        results = r.json().get("results") or []
        base = results[0]["url"].rstrip("/") if results else None
    except Exception as exc:                           # noqa: BLE001
        MVR_SERVICE = MVR_SERVICE_FALLBACK
        print(f"  ! MVR service lookup failed ({exc}) -- using pinned {MVR_SERVICE_FALLBACK}")
        return None

    if not base:
        MVR_SERVICE = MVR_SERVICE_FALLBACK
        print(f"  ! MVR service lookup found nothing -- using pinned {MVR_SERVICE_FALLBACK}")
        return None

    MVR_SERVICE = f"{base}/0/query"
    print(f"MVR service: {base.rsplit('/', 2)[-2]}")

    try:
        info = get(f"{base}/0", timeout=60, params={"f": "json"}).json()
        edited = (info.get("editingInfo") or {}).get("dataLastEditDate")
        if edited:
            return datetime.fromtimestamp(edited / 1000, timezone.utc).date().isoformat()
    except Exception as exc:                           # noqa: BLE001
        print(f"  ! Couldn't read MVR data vintage ({exc})")
    return None


MVR_PAGE_ROWS = 2000   # the MVR server's own per-response cap on grouped rows


def _mvr_query(where, group_fields=None):
    """One query against the Motor Vehicle Register -- either a plain
    count, or a server-side grouped count (never raw rows: the table is
    ~5.9M records, far too large to page through for what's ultimately
    just a handful of numbers per TLA).
    """
    params = {"where": where, "f": "json"}
    if group_fields:
        params["groupByFieldsForStatistics"] = group_fields
        params["outStatistics"] = json.dumps([{
            "statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": "cnt",
        }])
        params["orderByFields"] = group_fields
        # The server caps any one grouped response at 2000 rows and sets
        # exceededTransferLimit rather than failing, so page through by
        # offset until it stops saying so -- otherwise a big grouping
        # (every make/model in Auckland) is silently truncated.
        features, offset = [], 0
        while True:
            params["resultOffset"] = offset
            params["resultRecordCount"] = MVR_PAGE_ROWS
            r = get(MVR_SERVICE, timeout=180, params=params).json()
            page = r.get("features", [])
            features.extend(page)
            if not r.get("exceededTransferLimit") or not page:
                return features
            offset += len(page)
    params["returnCountOnly"] = "true"
    r = get(MVR_SERVICE, timeout=180, params=params)
    return r.json().get("count", 0)


# Register districts the boundary layer has no polygon for, so they can't
# be mapped or attributed to a region: the Chatham Islands (a few hundred
# vehicles) sit outside every regional council. Known and expected, unlike
# a district that stops matching because one source changed its spelling.
TLAS_WITHOUT_BOUNDARY = {"CHATHAM ISLANDS TERRITORY"}


def fetch_ev_snapshot(tla_names):
    """Current EV counts, and each category's real % of the *local*
    vehicle fleet, by TLA -- one groupBy-TLA query per category for EVs
    and one for that category's total fleet, plus the two overall ones
    (see FLEET_WHERE for what "the fleet" includes), each aggregated
    server-side.

    tla_names maps the MVR's own ALL-CAPS TLA spelling (e.g. "FAR NORTH
    DISTRICT") to the boundary layer's proper-case name ("Far North
    District") -- the two are different fields from different sources,
    matched by uppercasing rather than str.title() (which mangles
    apostrophes: "Hawke's" -> "Hawke'S").
    """
    print("Fetching EV snapshot from the Motor Vehicle Register...")

    unmatched = {}

    def counts_by_tla(where):
        rows = _mvr_query(where, "TLA")
        out = {}
        for r in rows:
            raw = r["attributes"]["TLA"]
            name = tla_names.get(raw)
            if name:
                out[name] = out.get(name, 0) + r["attributes"]["cnt"]
            elif raw and raw not in TLAS_WITHOUT_BOUNDARY:
                unmatched[raw] = unmatched.get(raw, 0) + r["attributes"]["cnt"]
        return out

    overall_ev = counts_by_tla(EV_WHERE)
    overall_total = counts_by_tla(FLEET_WHERE)
    if unmatched:
        # A district spelt differently by the register and the boundary
        # layer (e.g. one side adopting macrons) would otherwise vanish
        # from every total without anything noticing.
        note_failure("EV district names", f"unmatched: {', '.join(sorted(unmatched))}",
                     "those districts are missing from the EV figures -- extend the name matching")

    categories = {}
    for name, clause in EV_CATEGORIES:
        categories[name] = {
            "ev": counts_by_tla(f"MOTIVE_POWER = 'ELECTRIC' AND {clause}"),
            "total": counts_by_tla(clause),
        }

    return overall_ev, overall_total, categories


def _fmt_vehicle_word(w):
    """NZTA's MAKE/MODEL come back shouting ("TESLA", "MODEL Y"). Title-
    case each word for display, except short tokens/anything with a
    digit -- brand initialisms (BMW, MG, BYD) and model codes (EV6,
    ID.4) read wrong title-cased ("Bmw", "Ev6"), so those are left as
    the register spells them.
    """
    return w if len(w) <= 3 or any(c.isdigit() for c in w) else w.capitalize()


def _fmt_vehicle(make, model):
    return (" ".join(_fmt_vehicle_word(w) for w in make.split()),
            " ".join(_fmt_vehicle_word(w) for w in model.split()))


def fetch_vehicle_models(tla_names):
    """Real Make/Model breakdown of the whole current fleet, per TLA,
    alongside each vehicle's MOTIVE_POWER and VEHICLE_TYPE/BODY_TYPE --
    everything EV_CATEGORIES' clauses and _fuel_label key off, so every
    row can be bucketed into a fuel list and a category client-side
    without further queries.

    One groupBy(MOTIVE_POWER, VEHICLE_TYPE, BODY_TYPE, MAKE, MODEL)
    query per TLA, paged (see _mvr_query) -- Auckland alone runs to
    several thousand rows across all fuels. Getting each TLA's *full*
    breakdown (not just a top slice) matters because region/national
    lists below are summed from these per-TLA results rather than
    fetched separately, and a truncated tail would quietly undercount
    every rollup.

    Returns {tla: [(fuel, vehicle_type, body_type, make, model, count)]},
    fuel being _fuel_label's word or None.
    """
    print("Fetching make/model breakdown from the Motor Vehicle Register...")
    by_tla = {}
    for raw, name in tla_names.items():
        escaped = raw.replace("'", "''")   # e.g. "Central Hawke's Bay District"
        rows = _mvr_query(f"TLA = '{escaped}'", "MOTIVE_POWER,VEHICLE_TYPE,BODY_TYPE,MAKE,MODEL")
        models = []
        for r in rows:
            a = r["attributes"]
            make, model = a.get("MAKE"), a.get("MODEL")
            if make and model:
                models.append((_fuel_label(a.get("MOTIVE_POWER")), a.get("VEHICLE_TYPE"),
                               a.get("BODY_TYPE"), make, model, a["cnt"]))
        by_tla[name] = models
    return by_tla


TOP_VEHICLES_N = 50
VEHICLE_CATEGORY_ALL = "All"

# The register's MOTIVE_POWER values, folded into the handful of fuel
# words shown after a model name. "electric" is exactly the EV_WHERE
# definition used for every EV count, so the electric list reconciles
# with the totals beside it. Everything with a combustion engine goes in
# the fossil-fuel list -- including plug-in and range-extended hybrids,
# since the point of that list is what still burns fuel. Vehicles with
# no motive power recorded (mostly trailers and caravans, ~15% of the
# register), "OTHER", and hydrogen fuel cells fit neither list.
FOSSIL_FUELS = ("petrol", "diesel", "hybrid", "PHEV", "LPG", "CNG", "range-extended EV")


def _fuel_label(motive_power):
    mp = (motive_power or "").upper()
    if mp == "ELECTRIC":
        return "electric"
    if not mp or mp == "OTHER" or "FUEL CELL" in mp:
        return None
    if mp.startswith("ELECTRIC ["):          # ELECTRIC [PETROL EXTENDED]
        return "range-extended EV"
    if mp.startswith("PLUGIN") or mp.startswith("PLUG IN"):
        return "PHEV"
    if "HYBRID" in mp:
        return "hybrid"
    if mp in ("PETROL", "DIESEL"):
        return mp.lower()
    if mp in ("LPG", "CNG"):
        return mp
    return None


def _ev_category_for(vehicle_type, body_type):
    """Classify one vehicle's VEHICLE_TYPE/BODY_TYPE into the same
    category a given EV_CATEGORIES clause would match -- hand-ported
    from those SQL clauses (kept in sync with them by hand, since
    they're simple enough that a real SQL-clause evaluator would be
    overkill) rather than 7 separate per-category queries.
    """
    if vehicle_type == "PASSENGER CAR/VAN" and body_type not in ("LIGHT VAN", "HEAVY VAN", "UTILITY"):
        return "Cars"
    if body_type == "UTILITY":
        return "Utes"
    if body_type in ("LIGHT VAN", "HEAVY VAN"):
        return "Vans"
    if vehicle_type in ("MOTORCYCLE", "MOPED"):
        return "Motorbikes"
    if vehicle_type == "BUS":
        return "Buses"
    if body_type in ("FLAT-DECK TRUCK", "ARTICULATED TRUCK", "OTHER TRUCK", "CAB AND CHASSIS ONLY"):
        return "Trucks"
    if vehicle_type == "TRACTOR":
        return "Tractors"
    return None   # e.g. ATVs -- in "All", but not one of EV_CATEGORIES' buckets


# The register's MODEL field names some electric versions after the
# petrol model they share a badge with; as an electric, these can only
# be the EV. Applied to the electric lists only.
EV_MODEL_NAMES = {
    ("BMW", "I"): "i3",
    ("BMW", "4 Series"): "i4",
    ("BMW", "X1"): "iX1",
    ("Ford", "Mustang"): "Mustang Mach-E",
    ("Volkswagen", "Golf"): "e-Golf",
    ("Peugeot", "208"): "e-208",
    ("Polestar", "Polestar 2"): "2",
}


def build_top_vehicles(tla_models, tla_region, fuels):
    """National + per-region + per-TLA "most popular vehicle" lists for
    the vehicles whose fuel word is in `fuels`, each keyed by category
    ("All" plus every name in EV_CATEGORIES) -- rolled up from
    fetch_vehicle_models' real per-TLA counts (never a separate
    national/region query -- see that function's docstring for why
    summing here is the accurate path, not just the convenient one).

    Each level also carries "_totals": that fuel set's full count per
    category at that level (every row, not just the top 50), so a
    list's percentages divide by exactly the population it was drawn
    from. Called once with ("electric",) and once with FOSSIL_FUELS.
    """
    categories = [VEHICLE_CATEGORY_ALL] + [name for name, _ in EV_CATEGORIES]

    def empty_counters():
        return {cat: {} for cat in categories}

    def top_all(counters):
        out = {
            cat: [
                {"make": make, "model": model, "fuel": fuel, "count": c}
                for (make, model, fuel), c in sorted(counter.items(), key=lambda kv: kv[1], reverse=True)[:TOP_VEHICLES_N]
            ]
            for cat, counter in counters.items()
        }
        out["_totals"] = {cat: sum(counter.values()) for cat, counter in counters.items()}
        return out

    tlas_out, region_acc, national_acc = {}, {}, empty_counters()
    for tla, models in tla_models.items():
        counters = empty_counters()
        for fuel, vehicle_type, body_type, make, model, cnt in models:
            if fuel not in fuels or vehicle_type in NON_FLEET_TYPES:
                continue
            make_f, model_f = _fmt_vehicle(make, model)
            if fuel == "electric":
                model_f = EV_MODEL_NAMES.get((make_f, model_f), model_f)
            key = (make_f, model_f, fuel)
            counters[VEHICLE_CATEGORY_ALL][key] = counters[VEHICLE_CATEGORY_ALL].get(key, 0) + cnt
            cat = _ev_category_for(vehicle_type, body_type)
            if cat:
                counters[cat][key] = counters[cat].get(key, 0) + cnt
        tlas_out[tla] = top_all(counters)

        region = tla_region.get(tla)
        racc = region_acc.setdefault(region, empty_counters()) if region else None
        for cat, counter in counters.items():
            for key, cnt in counter.items():
                if racc is not None:
                    racc[cat][key] = racc[cat].get(key, 0) + cnt
                national_acc[cat][key] = national_acc[cat].get(key, 0) + cnt

    return {
        "national": top_all(national_acc),
        "regions": {name: top_all(acc) for name, acc in region_acc.items()},
        "tlas": tlas_out,
    }


def fetch_ev_trends(tla_names):
    """Yearly EV history per TLA, overall and per category -- "vehicles
    first registered in NZ in year Y that are still on the road today",
    from one 2-D groupBy (TLA x year) query per series rather than one
    per TLA. This is current-fleet-by-vintage, not a strict historical
    registration count (a vehicle scrapped or exported since its first
    year wouldn't show) -- but EVs are almost all under ~12 years old,
    so the gap is negligible, same honest framing as the MVR itself
    supports.
    """
    print("Fetching EV registration history...")

    def yearly_by_tla(where):
        rows = _mvr_query(where, "TLA,FIRST_NZ_REGISTRATION_YEAR")
        out = {}
        for r in rows:
            a = r["attributes"]
            name, year = tla_names.get(a["TLA"]), a["FIRST_NZ_REGISTRATION_YEAR"]
            if not name or not year:
                continue
            yearly = out.setdefault(name, {})
            yearly[year] = yearly.get(year, 0) + a["cnt"]
        return out

    series = {"All": yearly_by_tla(EV_WHERE)}
    for name, clause in EV_CATEGORIES:
        series[name] = yearly_by_tla(f"MOTIVE_POWER = 'ELECTRIC' AND {clause}")

    years = sorted({y for by_tla in series.values() for counts in by_tla.values() for y in counts})
    return years, series


EV_SHARE_START_YEAR = 2013   # matches build_ev_data's DISPLAY_START_YEAR
# The base for "% of new vehicles electric": new light vehicles -- cars,
# utes and light vans sold new in NZ (IMPORT_STATUS 'NEW', not used
# imports) -- the measure the industry's own monthly figures use (e.g.
# EVDB's "share of all new light vehicles"). Used imports are a large
# share of each month's first registrations and almost none are
# battery-electric, so counting them would roughly halve the share and
# flatten its spikes.
NEW_LIGHT_WHERE = ("IMPORT_STATUS = 'NEW' AND (VEHICLE_TYPE = 'PASSENGER CAR/VAN' "
                   "OR BODY_TYPE IN ('UTILITY','LIGHT VAN'))")


def fetch_ev_new_share(tla_names, tla_region, vintage):
    """Share of the vehicles first registered in NZ each month that were
    battery-electric -- the "% of new vehicles" line on the EV video's
    chart -- per TLA, region and nationally, from EV_SHARE_START_YEAR to
    the last complete month before the register's own data month (as in
    fetch_ev_recent, so a half-reported month never looks like a slump).
    Same fleet definition as "% of the fleet" (FLEET_WHERE) and the same
    still-on-the-register caveat as fetch_ev_trends: a vehicle scrapped
    or exported since isn't counted, which flatters the oldest months'
    EV share a little. "First registered in NZ" includes used imports,
    so this is new-to-NZ, not new-car sales.
    """
    print("Fetching monthly first registrations (EV share of new light vehicles)...")
    today = datetime.fromisoformat(vintage).date() if vintage else datetime.now(timezone.utc).date()
    months = [(y, m) for y in range(EV_SHARE_START_YEAR, today.year + 1) for m in range(1, 13)
              if (y, m) < (today.year, today.month)]
    index = {ym: i for i, ym in enumerate(months)}

    def monthly_by_tla(where):
        rows = _mvr_query(f"{where} AND FIRST_NZ_REGISTRATION_YEAR >= {EV_SHARE_START_YEAR}",
                          "TLA,FIRST_NZ_REGISTRATION_YEAR,FIRST_NZ_REGISTRATION_MONTH")
        out = {}
        for r in rows:
            a = r["attributes"]
            name = tla_names.get(a["TLA"])
            i = index.get((a["FIRST_NZ_REGISTRATION_YEAR"], a["FIRST_NZ_REGISTRATION_MONTH"]))
            if name and i is not None:
                out.setdefault(name, [0] * len(months))[i] += a["cnt"]
        return out

    # New light vehicles if the register's import-status field answers;
    # every first registration otherwise, with the basis recorded so the
    # chart can say which it is.
    try:
        fleet = monthly_by_tla(f"{NEW_LIGHT_WHERE} AND {FLEET_WHERE}")
        ev = monthly_by_tla(f"{NEW_LIGHT_WHERE} AND {EV_WHERE}")
        basis = "newLight"
        if not fleet:
            raise RuntimeError("no rows")
    except Exception as e:
        print(f"  new-light-vehicle query failed ({e}); using every first registration")
        ev, fleet, basis = monthly_by_tla(EV_WHERE), monthly_by_tla(FLEET_WHERE), "allFirst"

    def share(e, a):
        return [round(100 * x / n, 2) if n else None for x, n in zip(e, a)]

    zero = [0] * len(months)
    add = lambda acc, v: [x + y for x, y in zip(acc, v)]
    region_ev, region_all, nat_ev, nat_all = {}, {}, zero, zero
    for name, counts in fleet.items():
        e = ev.get(name, zero)
        nat_all, nat_ev = add(nat_all, counts), add(nat_ev, e)
        region = tla_region.get(name)
        if region:
            region_all[region] = add(region_all.get(region, zero), counts)
            region_ev[region] = add(region_ev.get(region, zero), e)
    return {
        "basis": basis,
        "months": [f"{y}-{m:02d}" for y, m in months],
        "national": share(nat_ev, nat_all),
        "regions": {r: share(region_ev.get(r, zero), c) for r, c in region_all.items()},
        "tlas": {t: share(ev.get(t, zero), c) for t, c in fleet.items()},
    }


EV_RECENT_MONTHS = 12   # complete months of first registrations kept for the leaderboard


def fetch_ev_recent(tla_names, tla_region, vintage):
    """Electric vehicles -- and all vehicles -- first registered in NZ in
    each of the last EV_RECENT_MONTHS complete months, nationally and per
    region: the leaderboards' EV data, read straight from the register's own
    FIRST_NZ_REGISTRATION_YEAR/MONTH rather than from snapshots of past
    runs. "Complete" means before the register's own data month (its
    dataLastEditDate), so a half-reported month never looks like a slump.
    Counts vehicles still on the register, so a handful scrapped or
    exported since won't appear -- negligible over a year.
    """
    today = datetime.fromisoformat(vintage).date() if vintage else datetime.now(timezone.utc).date()
    y, m = today.year, today.month
    months = []
    for _ in range(EV_RECENT_MONTHS):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        months.append((y, m))
    months.reverse()
    index = {ym: i for i, ym in enumerate(months)}

    def monthly(where):
        rows = _mvr_query(f"{where} AND FIRST_NZ_REGISTRATION_YEAR >= {months[0][0]}",
                          "TLA,FIRST_NZ_REGISTRATION_YEAR,FIRST_NZ_REGISTRATION_MONTH")
        national = [0] * len(months)
        regions = {}
        for r in rows:
            a = r["attributes"]
            i = index.get((a["FIRST_NZ_REGISTRATION_YEAR"], a["FIRST_NZ_REGISTRATION_MONTH"]))
            name = tla_names.get(a["TLA"])
            if i is None or not name:
                continue
            national[i] += a["cnt"]
            region = tla_region.get(name)
            if region:
                regions.setdefault(region, [0] * len(months))[i] += a["cnt"]
        return national, regions

    ev_nat, ev_reg = monthly(EV_WHERE)
    # Every vehicle first registered that month (same fleet definition as
    # "% of the fleet": trailers and caravans excluded), so the monthly
    # leaderboard can rank regions by the share of new vehicles that were
    # electric -- the standard adoption measure.
    all_nat, all_reg = monthly(FLEET_WHERE)
    # The same, per vehicle type, nationally -- "how many of each kind
    # were added" under the leaderboard's headline. Same clauses as the
    # snapshot's categories, so the types add up the same way.
    categories = {name: monthly(f"{EV_WHERE} AND {clause}")[0] for name, clause in EV_CATEGORIES}
    return {"months": [f"{yy}-{mm:02d}" for yy, mm in months], "national": ev_nat, "regions": ev_reg,
            "allNational": all_nat, "allRegions": all_reg, "categories": categories}


def build_ev_data(tlas, tla_region, tla_centroids, council_bounds, overall_ev, overall_total, categories, years, trend_series):
    """Assemble docs/ev.json: national + per-region + per-TLA snapshots
    (counts and real % of the local fleet, overall and per category),
    plus cumulative yearly trend lines at the same three granularities.
    """
    def pct(ev, total):
        return round(ev / total * 100, 2) if total else None

    tla_rows = []
    for name, bounds in tlas.items():
        region = tla_region.get(name)
        if not region:
            continue
        ev = overall_ev.get(name, 0)
        total = overall_total.get(name, 0)
        cat_out = {}
        for cat_name, _ in EV_CATEGORIES:
            c_ev = categories[cat_name]["ev"].get(name, 0)
            c_total = categories[cat_name]["total"].get(name, 0)
            cat_out[cat_name] = {"ev": c_ev, "total": c_total, "pct": pct(c_ev, c_total)}
        lat, lng = tla_centroids.get(name, (None, None))
        tla_rows.append({
            "name": name, "region": region,
            "ev": ev, "total": total, "pct": pct(ev, total),
            "bbox": bounds["bbox"],
            "lat": round(lat, 4) if lat is not None else None,
            "lng": round(lng, 4) if lng is not None else None,
            "categories": cat_out,
        })
    tla_rows.sort(key=lambda r: r["ev"], reverse=True)

    region_acc = {}
    for row in tla_rows:
        acc = region_acc.setdefault(row["region"], {
            "ev": 0, "total": 0,
            "categories": {c: {"ev": 0, "total": 0} for c, _ in EV_CATEGORIES},
        })
        acc["ev"] += row["ev"]; acc["total"] += row["total"]
        for cat_name, _ in EV_CATEGORIES:
            acc["categories"][cat_name]["ev"] += row["categories"][cat_name]["ev"]
            acc["categories"][cat_name]["total"] += row["categories"][cat_name]["total"]

    region_rows = []
    for name, acc in region_acc.items():
        cat_out = {c: {"ev": v["ev"], "total": v["total"], "pct": pct(v["ev"], v["total"])}
                   for c, v in acc["categories"].items()}
        region_rows.append({
            "name": name, "ev": acc["ev"], "total": acc["total"], "pct": pct(acc["ev"], acc["total"]),
            "bbox": council_bounds.get(name, {}).get("bbox"), "categories": cat_out,
        })
    region_rows.sort(key=lambda r: r["ev"], reverse=True)

    national_categories = {}
    for cat_name, _ in EV_CATEGORIES:
        c_ev = sum(categories[cat_name]["ev"].values())
        c_total = sum(categories[cat_name]["total"].values())
        national_categories[cat_name] = {"ev": c_ev, "total": c_total, "pct": pct(c_ev, c_total)}
    national_ev, national_total = sum(overall_ev.values()), sum(overall_total.values())
    national = {
        "ev": national_ev, "total": national_total, "pct": pct(national_ev, national_total),
        "categories": national_categories,
    }

    # A handful of EVs go back to the 1930s (early imports/curiosities),
    # but real uptake doesn't start until ~2016 -- stretching the chart
    # back to cover 80-odd near-flat years wastes the whole width on
    # nothing. The cumulative running total still starts from the real
    # first year (so 2013's value correctly includes everything before
    # it); only the displayed window is trimmed.
    DISPLAY_START_YEAR = 2013
    start_idx = next((i for i, y in enumerate(years) if y >= DISPLAY_START_YEAR), 0)
    dates = [str(y) for y in years[start_idx:]]

    def cumulative(year_counts):
        out, running = [], 0
        for y in years:
            running += year_counts.get(y, 0)
            out.append(running)
        return out[start_idx:]

    trend_tlas, trend_regions, trend_national = {}, {}, {}
    for series_name, by_tla in trend_series.items():
        trend_tlas[series_name] = {tla: cumulative(counts) for tla, counts in by_tla.items()}

        region_year = {}
        for tla, counts in by_tla.items():
            region = tla_region.get(tla)
            if not region:
                continue
            acc = region_year.setdefault(region, {})
            for y, c in counts.items():
                acc[y] = acc.get(y, 0) + c
        trend_regions[series_name] = {r: cumulative(counts) for r, counts in region_year.items()}

        nat_year = {}
        for counts in by_tla.values():
            for y, c in counts.items():
                nat_year[y] = nat_year.get(y, 0) + c
        trend_national[series_name] = cumulative(nat_year)

    trends = {"dates": dates, "national": trend_national, "regions": trend_regions, "tlas": trend_tlas}

    return national, region_rows, tla_rows, trends


def _nearest_town_fn(town_anchors, polygons=None):
    """A lat,lng -> town-name closure. Containment in the town's real
    LINZ footprint first; nearest anchor only for points outside every
    footprint (~1% of streets, sparsely-named country). Shared by
    build_towns (streets) and _estimate_town_pcts (Census dwellings) so
    both sides of the estimated-%'s ratio use the identical rule -- the
    footprint alone would leave those outside points unassigned, which
    is why the fallback exists rather than dropping them.
    """
    # Containment first, nearest anchor only as the fallback for the
    # ~1% of points outside every town footprint (see fetch_town_polygons
    # for why the anchor-only version mis-assigned a quarter of streets).
    # Both consumers of this function -- streets and Census dwellings --
    # go through the identical rule, so the estimated-%'s numerator and
    # denominator are always drawn from the same catchment.
    tree = pgeoms = pnames = None
    if polygons:
        from shapely.geometry import shape, Point
        from shapely.strtree import STRtree
        pnames = [n for n in polygons if n in town_anchors]
        pgeoms = [shape(polygons[n]) for n in pnames]
        tree = STRtree(pgeoms)
    names = list(town_anchors)
    pts = [town_anchors[n] for n in names]

    def nearest_town(lat, lng):
        if tree is not None:
            p = Point(lng, lat)
            for i in tree.query(p):
                if pgeoms[i].contains(p):
                    return pnames[i]
        coslat = math.cos(math.radians(lat))
        best_i, best_d = 0, float("inf")
        for i, (alat, alng) in enumerate(pts):
            dx = (lng - alng) * coslat
            dy = lat - alat
            d = dx * dx + dy * dy
            if d < best_d:
                best_d, best_i = d, i
        return names[best_i]

    return nearest_town


SUPPRESSED_WEIGHT_RANGE = (1.0, 3.0)   # "3 or less" can only mean 1, 2 or 3


def suppressed_weights(records, areas, council_bounds, emi_councils):
    """{SA2 code: installs to count per "3 or less" street} for adding
    streets up into towns and districts.

    Counting every suppressed street as SUPPRESSED (2) is fine for one
    street, but summed over a town it drifts: most suppressed streets
    hold one install, so the flat 2 overstates town totals -- by
    anything from ~1% (Nelson) to ~40% (Southland) depending on how many
    of a region's streets are suppressed. EMI's exact per-council total
    pins that down. In each council the suppressed streets must hold
    whatever the exact streets don't:

        weight = (EMI council total - exact street installs) / suppressed streets

    so a council's streets add back up to EMI's own figure, and every
    town inherits its council's measured average rather than an
    assumption. Clamped to 1-3, the only values "3 or less" can mean.
    SA2s are assigned to a council by centre point, the same rule
    geocode() batches by.
    """
    exact, suppressed, council_of = {}, {}, {}
    for (code, _), rec in records.items():
        if code not in areas:
            continue
        if code not in council_of:
            _, s, w, n, e = areas[code]
            council_of[code] = council_of_point((s + n) / 2, (w + e) / 2, council_bounds)
        c = council_of[code]
        if rec["est"]:
            suppressed[c] = suppressed.get(c, 0) + 1
        else:
            exact[c] = exact.get(c, 0) + rec["icps"]

    per_council = {}
    lo, hi = SUPPRESSED_WEIGHT_RANGE
    for c, n in suppressed.items():
        total = (emi_councils.get(c) or {}).get("icps")
        if total and n:
            per_council[c] = round(min(hi, max(lo, (total - exact.get(c, 0)) / n)), 3)
    if per_council:
        print("Installs per suppressed street, by council: " +
              ", ".join(f"{c} {w:.2f}" for c, w in sorted(per_council.items())))
    return {code: per_council[c] for code, c in council_of.items() if c in per_council}


# ----------------------------------------------------------------------
# Farm estimate
# ----------------------------------------------------------------------
#
# EMI publishes no farm split. What it does publish is each street's
# business installs, and Stats NZ's urban/rural areas say which streets
# are out in the country. But "rural business" isn't "farm": rural roads
# also carry schools, marae, churches, shops, tourism, wineries' cellar
# doors and industry. So each rural business street is judged on the
# evidence along the road itself:
#
#   likely farm      the land along the road is mostly farmland and no
#                    other kind of business sits on it
#   likely not       a non-farm business sits right on a short road, or
#                    the land along it is mostly forest, scrub, water or
#                    built-up
#   uncertain        anything in between -- typically a long road with
#                    farmland and the odd school or hall somewhere on it
#
# An uncertain street counts as a farm in proportion to how many farms
# line it compared with other businesses: F / (F + k). F is the farm
# business connections a road that long would carry -- national
# agricultural connections (EMI) per km of rural road (NZTA), times the
# road's length and its farmland share. k is the non-farm businesses
# mapped along it, plus, on the non-farmland part of the road, the
# typical density of other businesses on these roads (OpenStreetMap
# doesn't know every one). The range is the same calculation with half
# and twice the farm density. Grid-scale solar farms are excluded.
#
# Evidence is cached per street (FARM_EVIDENCE_CACHE): land cover barely
# changes and businesses slowly, so each street is checked once and
# rechecked after FARM_EVIDENCE_MAX_AGE_DAYS.

LAND_COVER_SERVICE = (
    "https://services.arcgis.com/XTtANUDT8Va4DLwI/arcgis/rest/services/"
    "New_Zealand_Land_Cover/FeatureServer/0/query"
)
LAND_COVER_FIELD = "Name_2023"          # Manaaki Whenua LCDB, latest time step
FARMLAND_CLASSES = {
    "High Producing Exotic Grassland", "Low Producing Grassland", "Depleted Grassland",
    "Short-rotation Cropland", "Orchard, Vineyard or Other Perennial Crop", "Tall Tussock Grassland",
}
FARM_EVIDENCE_CACHE = "farm_evidence.json"
FARM_EVIDENCE_MAX_AGE_DAYS = 365
FARM_EVIDENCE_PER_RUN = 600             # cap on new lookups per run, so a cold cache can't stall a run
FARM_EVIDENCE_REFRESH_PER_RUN = 100     # stale roads rechecked per run, oldest first -- spreads the yearly refresh
FARM_ROAD_BUFFER_M = 250                # how far either side of the road counts as "on" it
FARM_SHORT_ROAD_KM = 1.5                # a business this close on a road this short is very likely the install
FARMLAND_LIKELY, FARMLAND_UNLIKELY = 0.6, 0.3
RURAL_ROAD_KM = 76_700                  # NZTA road length statistics, rural roads, June 2024
FARM_CONNECTIONS_PER_KM_FALLBACK = 1.1  # 85,357 agricultural ICPs (EMI, Aug 2026) / RURAL_ROAD_KM
# Things that are not farms but commonly have a business electricity
# connection on a rural road. Overpass regexes by key.
NONFARM_TAGS = {
    "amenity": "school|kindergarten|childcare|college|marae|place_of_worship|community_centre|"
               "social_facility|cafe|restaurant|pub|bar|fuel|fast_food|clinic|doctors|hospital|"
               "fire_station|police",
    "tourism": "motel|hotel|camp_site|caravan_site|guest_house|chalet|hostel|attraction|"
               "wine_cellar|apartment",
    "craft": "winery|brewery|distillery",
    "shop": ".",
    "landuse": "industrial|commercial|retail|quarry|landfill",
    "man_made": "works|wastewater_plant|water_works",
    "leisure": "golf_course|sports_centre|marina",
}


def _metric(lat):
    """(x scale, y scale) turning degrees into metres near latitude lat."""
    return 111_320 * math.cos(math.radians(lat)), 110_574


def _road_geometry(segs):
    """The road's line(s) in local metres, plus the projection back."""
    from shapely.geometry import LineString, MultiLineString, Point
    lat0 = sum(y for seg in segs for _, y in seg) / sum(len(seg) for seg in segs)
    kx, ky = _metric(lat0)
    parts = [LineString([(x * kx, y * ky) for x, y in seg]) if len(seg) > 1
             else Point(seg[0][0] * kx, seg[0][1] * ky) for seg in segs]
    lines = [g for g in parts if g.geom_type == "LineString"]
    geom = MultiLineString(lines) if lines else parts[0]
    return geom, kx, ky


def _land_cover_share(segs):
    """(farmland share, {class: share}) of the land within
    FARM_ROAD_BUFFER_M of the road, from Manaaki Whenua's land cover
    database. Polygons are fetched simplified to ~100 m -- plenty for a
    share over a 500 m-wide strip."""
    from shapely.geometry import shape
    from shapely.affinity import scale as affine_scale
    geom, kx, ky = _road_geometry(segs)
    strip = geom.buffer(FARM_ROAD_BUFFER_M).simplify(25)
    ring = [[round(x / kx, 6), round(y / ky, 6)] for x, y in strip.exterior.coords] \
        if strip.geom_type == "Polygon" else None
    if ring is None:   # a multi-part strip: query its hull, clip locally
        ring = [[round(x / kx, 6), round(y / ky, 6)] for x, y in strip.convex_hull.exterior.coords]
    r = session.post(LAND_COVER_SERVICE, timeout=120, data={
        "geometry": json.dumps({"rings": [ring], "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPolygon", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
        "outFields": LAND_COVER_FIELD, "returnGeometry": "true", "outSR": 4326,
        "maxAllowableOffset": 0.001, "geometryPrecision": 5, "f": "geojson",
    })
    r.raise_for_status()
    shares, area = {}, strip.area
    for f in r.json().get("features", []):
        cls = (f.get("properties") or {}).get(LAND_COVER_FIELD)
        if not cls or not f.get("geometry"):
            continue
        poly = affine_scale(shape(f["geometry"]).buffer(0), xfact=kx, yfact=ky, origin=(0, 0))
        shares[cls] = shares.get(cls, 0) + poly.intersection(strip).area / area
    farm = sum(v for k, v in shares.items() if k in FARMLAND_CLASSES)
    return round(min(1.0, farm), 3), {k: round(v, 3) for k, v in sorted(shares.items(), key=lambda kv: -kv[1])[:4]}


def _nonfarm_businesses(segs):
    """Non-farm businesses (OpenStreetMap) within FARM_ROAD_BUFFER_M of
    the road: (count, [up to 3 names with their type])."""
    pts = [p for seg in segs for p in seg][:120]
    around = ",".join(f"{y},{x}" for x, y in pts)
    # Any shop except a farm-gate shop (shop=farm), which is the farm.
    clauses = "".join(f'nwr(around:{FARM_ROAD_BUFFER_M},{around})["{k}"~"^({v})$"];'
                      if v != "." else f'nwr(around:{FARM_ROAD_BUFFER_M},{around})["{k}"]["{k}"!="farm"];'
                      for k, v in NONFARM_TAGS.items())
    data = overpass(f"[out:json][timeout:90];({clauses});out tags center;")
    names, n = [], 0
    for el in data.get("elements", []):
        t = el.get("tags", {})
        n += 1
        kind = next((t[k] for k in NONFARM_TAGS if k in t), "business").replace("_", " ")
        if len(names) < 3:
            names.append(f"{t['name']} ({kind})" if t.get("name") else f"a {kind} site")
    return n, names


def farm_evidence(features, lines):
    """{"sa2|NORM": evidence} for every rural business street that isn't a
    solar farm: road length, farmland share and the non-farm businesses
    along it. Cached. Streets with no evidence are looked up first (up to
    FARM_EVIDENCE_PER_RUN a run); stale ones keep their old evidence and
    are rechecked oldest-first, FARM_EVIDENCE_REFRESH_PER_RUN at a time,
    so a year's worth never expires in the same run."""
    cache = load(FARM_EVIDENCE_CACHE, {}) or {}
    today = datetime.now(timezone.utc).date()
    missing, stale = [], []
    for f in features:
        p = f["properties"]
        if not (p.get("rural") and p.get("bus", 0) > 0) or p.get("grid"):
            continue
        key = f"{p['sa2']}|{normalise(p['street'])}"
        if not lines.get(p["sa2"], {}).get(normalise(p["street"])):
            continue
        old = cache.get(key)
        if not old:
            missing.append(key)
        elif (today - datetime.fromisoformat(old["checked"]).date()).days > FARM_EVIDENCE_MAX_AGE_DAYS:
            stale.append((old["checked"], key))
    todo = missing[:FARM_EVIDENCE_PER_RUN] + [k for _, k in sorted(stale)[:FARM_EVIDENCE_REFRESH_PER_RUN]]
    done = failed = 0
    for key in todo:
        sa2, norm = key.split("|", 1)
        segs = lines[sa2][norm]
        try:
            geom, _, _ = _road_geometry(segs)
            farm, classes = _land_cover_share(segs)
            n, names = _nonfarm_businesses(segs)
        except Exception as exc:                       # noqa: BLE001
            failed += 1
            if failed <= 3:
                print(f"  ! farm evidence for {key} failed: {exc}")
            continue
        cache[key] = {"roadKm": round(geom.length / 1000, 2), "farmland": farm, "landCover": classes,
                      "nonfarm": n, "nonfarmNames": names, "checked": today.isoformat()}
        done += 1
        if done % 50 == 0:
            save(FARM_EVIDENCE_CACHE, cache)
            print(f"  farm evidence: {done}/{len(todo)}")
    save(FARM_EVIDENCE_CACHE, cache)
    if todo:
        left = max(0, len(missing) - FARM_EVIDENCE_PER_RUN) + max(0, len(stale) - FARM_EVIDENCE_REFRESH_PER_RUN)
        print(f"Farm evidence: {done} streets checked, {failed} failed, {left} left for later runs")
    if failed > max(10, len(todo) // 4):
        note_failure("Farm evidence", f"{failed} of {len(todo)} lookups failed",
                     "affected streets count as uncertain until rechecked")
    return cache


def farm_class(ev):
    """("likely" | "unlikely" | "uncertain", reason) for one street's
    evidence -- see the section comment above."""
    if not ev:
        return "uncertain", "not yet checked"
    if ev["nonfarm"] and ev["roadKm"] <= FARM_SHORT_ROAD_KM:
        return "unlikely", "other businesses on a short road: " + ", ".join(ev["nonfarmNames"][:2] or ["mapped but unnamed"])
    if ev["farmland"] < FARMLAND_UNLIKELY:
        top = next(iter(ev.get("landCover") or {}), "non-farm land")
        return "unlikely", f"mostly {top.lower()} along the road"
    if ev["farmland"] >= FARMLAND_LIKELY and not ev["nonfarm"]:
        return "likely", f"{round(ev['farmland'] * 100)}% farmland along the road, no other businesses"
    if ev["nonfarm"]:
        return "uncertain", "farmland, but also " + ", ".join(ev["nonfarmNames"][:2] or ["other businesses"]) + " on this road"
    return "uncertain", f"{round(ev['farmland'] * 100)}% farmland along the road"


def farm_probability(ev, density, other_per_km):
    """Chance an uncertain street's business solar is a farm: the farm
    connections expected along the road, over those plus the other
    businesses on it (see the section comment). Other businesses are the
    ones mapped, plus -- on the part of the road that isn't farmland --
    the typical density of other businesses on rural business roads,
    since OpenStreetMap doesn't know every one."""
    if not ev:
        return 0.5
    farms = density * ev["roadKm"] * ev["farmland"]
    others = ev["nonfarm"] + other_per_km * ev["roadKm"] * (1 - ev["farmland"])
    return farms / (farms + others) if farms + others else 0.5


def estimate_farms(features, evidence, region_tree, records, areas, council_bounds, agri_icps=None):
    """Per-region farm estimates (and national) -- see the section comment
    above. Each street's business installs count at their published value,
    or the national measured average per "3 or less" business row. A
    region's share of business installs in each class is applied to EMI's
    own business count for that region, so the estimates scale to EMI's
    totals rather than to the street file's.

    Also tags every rural business street with its class ("farm",
    "farmWhy") for the map, and returns the national figures."""
    density = agri_icps / RURAL_ROAD_KM if agri_icps else FARM_CONNECTIONS_PER_KM_FALLBACK
    checked = [e for e in evidence.values() if e.get("roadKm")]
    other_per_km = (sum(e["nonfarm"] for e in checked) / sum(e["roadKm"] for e in checked)) if checked else 0.4
    exact = sum(r["bus"] for r in records.values() if r["bus"] >= 4)
    suppressed = sum(1 for r in records.values() if 0 < r["bus"] < 4)
    nat_bus = sum(r.get("busIcps") or 0 for r in region_tree)
    per_row = min(3.0, max(1.0, (nat_bus - exact) / suppressed)) if suppressed and nat_bus else 1.0

    council_of = {}
    acc = {}   # council -> {"all", "likely", "unlikely", "uncertain", "solarFarms", "solarFarmKW"}
    for f in features:
        p = f["properties"]
        if not p.get("bus"):
            continue
        code = p["sa2"]
        if code not in areas:
            continue
        if code not in council_of:
            _, s, w, n, e = areas[code]
            council_of[code] = council_of_point((s + n) / 2, (w + e) / 2, council_bounds)
        a = acc.setdefault(council_of[code], {"all": 0.0, "likely": 0.0, "unlikely": 0.0, "uncertain": 0.0,
                                              "unc_mid": 0.0, "unc_low": 0.0, "unc_high": 0.0,
                                              "solarFarms": 0, "solarFarmKW": 0.0})
        wt = p["bus"] if p["bus"] >= 4 else per_row
        a["all"] += wt
        if p.get("grid"):
            a["solarFarms"] += 1
            a["solarFarmKW"] += p["kW"]
            continue
        if not p.get("rural"):
            continue
        ev = evidence.get(f"{code}|{normalise(p['street'])}")
        cls, why = farm_class(ev)
        p["farm"], p["farmWhy"] = cls, why
        a[cls] += wt
        if cls == "uncertain":
            prob = farm_probability(ev, density, other_per_km)
            p["farmP"] = round(prob, 2)
            a["unc_mid"] += wt * prob
            a["unc_low"] += wt * farm_probability(ev, density / 2, other_per_km)
            a["unc_high"] += wt * farm_probability(ev, density * 2, other_per_km)

    out = {"low": 0, "est": 0, "high": 0, "solarFarms": 0, "solarFarmKW": 0.0, "perRow": round(per_row, 2),
           "density": round(density, 2)}
    for r in region_tree:
        a = acc.get(r["name"])
        if not a or not a["all"] or r.get("busIcps") is None:
            continue
        scale = r["busIcps"] / a["all"]
        r["farmLow"] = round((a["likely"] + a["unc_low"]) * scale)
        r["farmEst"] = round((a["likely"] + a["unc_mid"]) * scale)
        r["farmHigh"] = round((a["likely"] + a["unc_high"]) * scale)
        r["ruralBus"] = round((a["likely"] + a["unlikely"] + a["uncertain"]) * scale)
        r["solarFarms"], r["solarFarmMW"] = a["solarFarms"], round(a["solarFarmKW"] / 1000, 1)
        for key, src in (("low", "farmLow"), ("est", "farmEst"), ("high", "farmHigh")):
            out[key] += r[src]
        out["solarFarms"] += a["solarFarms"]
        out["solarFarmKW"] += a["solarFarmKW"]
    print(f"Farm estimate: ~{out['est']:,} (range {out['low']:,}-{out['high']:,}, "
          f"{density:.2f} farm connections per km of rural road); "
          f"{out['solarFarms']} grid-scale solar farms, {out['solarFarmKW'] / 1000:.0f} MW")
    return out


def build_towns(features, town_anchors, council_bounds, rural_known=False, polygons=None,
                weights=None):
    """Group placed streets into real towns -- e.g. "Wānaka" and
    "Queenstown" as separate entries -- by containment in each town's
    LINZ footprint (see _nearest_town_fn). Each is tagged with the
    regional council its anchor falls inside and its own coordinates, so
    the dashboard can filter towns to the current map view directly.

    Suppressed ("3 or less") streets count as their council's measured
    weight (see suppressed_weights) rather than a flat SUPPRESSED, and
    their capacity scales with it, so town totals don't systematically
    overstate. Without weights they fall back to SUPPRESSED.

    Returns a flat list, sorted by installs descending.
    """
    if not town_anchors:
        return []

    nearest_town = _nearest_town_fn(town_anchors, polygons)
    weights = weights or {}

    towns = {}   # town name -> accumulator
    for f in features:
        p = f["properties"]
        lng, lat = f["geometry"]["coordinates"]
        name = nearest_town(lat, lng)
        t = towns.setdefault(name, {"icps": 0.0, "kW": 0.0, "res": 0.0, "bus": 0.0,
                                    "ruralBus": 0, "ruralBusKW": 0.0})
        if p.get("grid"):
            # Town and district figures describe rooftop uptake; a solar
            # farm is a power station that happens to sit inside the
            # footprint, and would swamp a small town's capacity.
            continue
        icps, kW = p["icps"], p["kW"]
        res, bus = p.get("res", 0), p.get("bus", 0)
        w = weights.get(p["sa2"]) if p.get("est") else None
        if w and icps:
            # kW for a suppressed row is EMI's per-install average times
            # the placeholder count (see read_streets), so rescale it --
            # and the res/bus split with it, so res + bus = icps.
            f = w / icps
            kW, icps, res, bus = kW * f, w, res * f, bus * f
        t["icps"] += icps; t["kW"] += kW
        t["res"] += res; t["bus"] += bus
        if p.get("rural"):
            t["ruralBus"] += p.get("bus", 0)
            # Apportion this street's capacity to its business share --
            # EMI publishes one kW total per street, not one per market
            # segment, so a business-only split isn't directly available
            # at street level. busShare is that street's own real
            # Bus/(Res+Bus) ratio, not a national assumption.
            t["ruralBusKW"] += p["kW"] * p.get("busShare", 0)

    out = []
    for name, t in towns.items():
        alat, alng = town_anchors[name]
        council = council_of_point(alat, alng, council_bounds)
        row = {
            "name": name, "council": council,
            "icps": round(t["icps"]), "kW": round(t["kW"], 1),
            "res": round(t["res"]), "bus": round(t["bus"]),
            "lat": round(alat, 4), "lng": round(alng, 4),
        }
        # Only when a rural classifier actually ran (see build()) --
        # absent means unknown, which the UI must not render as zero. A
        # wholly urban town still gets a real 0 here, which is a
        # different statement from "we couldn't tell".
        if rural_known:
            row["ruralBus"] = t["ruralBus"]
            row["ruralBusKW"] = round(t["ruralBusKW"], 1)
        out.append(row)

    out.sort(key=lambda x: x["icps"], reverse=True)
    return out


# ----------------------------------------------------------------------
# Step 3 - Geocode the streets we don't already know
# ----------------------------------------------------------------------

def overpass(query):
    """Try each mirror until one answers."""
    last = ""
    for url in OVERPASS_MIRRORS:
        try:
            r = session.post(url, data={"data": query}, timeout=OVERPASS_TIMEOUT)
            if r.status_code in (429, 504, 406):
                last = f"{r.status_code}"
                time.sleep(5)
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last = str(exc)
    raise RuntimeError(f"all Overpass mirrors failed ({last})")


def roads_in_bbox(bbox):
    """Every named-highway way's full node geometry (not just its centre)
    in a (possibly large) bbox, grouped by normalised name but
    deliberately NOT collapsed to one point -- a name can be several
    distinct real streets (NZ has a lot of Queen Streets), so every
    candidate way's geometry is kept and disambiguated later by which
    SA2 it actually falls inside.

    Full geometry, not a single centre point per way, because a real
    street is often one long OSM way spanning several SA2s (a
    residential street straddling two suburbs, a road running the
    length of a gorge) -- that way's overall centre can land outside
    the specific SA2 an install is actually in, even though part of
    the very same way genuinely passes through it. Keeping every node
    lets geocode() place a street using only the nodes that actually
    fall inside the SA2 in question.
    """
    s, w, n, e = bbox
    data = overpass(
        f'[out:json][timeout:180];way["highway"]["name"]({s},{w},{n},{e});'
        "out geom tags;"
    )
    by_name = {}
    for el in data.get("elements", []):
        name = el.get("tags", {}).get("name")
        geom = el.get("geometry")
        if not name or not geom:
            continue
        pts = [(pt["lon"], pt["lat"]) for pt in geom if "lon" in pt and "lat" in pt]
        if pts:
            by_name.setdefault(normalise(name), []).append(pts)
    return by_name


def _simplify_segments(segs):
    """Road segments (lists of (lng, lat)) simplified to ~30 m, as plain
    lists for JSON. Single-node segments are kept as one point."""
    from shapely.geometry import LineString
    out = []
    for seg in segs:
        if len(seg) >= 2:
            coords = LineString(seg).simplify(0.0003).coords
            out.append([[round(x, 5), round(y, 5)] for x, y in coords])
        elif seg:
            out.append([[round(seg[0][0], 5), round(seg[0][1], 5)]])
    return out


def _pack_glow(segs):
    """A street's road shape for the map's "lines" view, as small as it
    can usefully be while still following the road: every street with
    solar in the country is drawn at once. Simplified to ~8 m -- 40 m
    turned curved streets into straight chords across the corner -- and
    packed as integers in 1e-5 degree units, each segment's first point
    absolute and the rest as differences from the one before, a few
    characters per point instead of ~20."""
    from shapely.geometry import LineString
    out = []
    for seg in segs:
        if len(seg) < 2:
            continue
        coords = LineString(seg).simplify(GLOW_SIMPLIFY).coords
        pts = [(round(x * GLOW_SCALE), round(y * GLOW_SCALE)) for x, y in coords]
        flat, px, py = [], 0, 0
        for k, (x, y) in enumerate(pts):
            if k and x == px and y == py:
                continue
            flat += [x, y] if k == 0 else [x - px, y - py]
            px, py = x, y
        if len(flat) >= 4:
            out.append(flat)
    return out


def geocode(records, areas, council_bounds, line_keys=frozenset()):
    """One Overpass query per regional council (~16), not per SA2
    (~2,100). Batching by a much larger area cuts network round-trips by
    two orders of magnitude; even a large council (Wellington, ~18,800
    roads with full node geometry) returns in well under a minute.

    Each SA2's roads are then matched from its council's result set by
    keeping only the candidate *nodes* that fall inside *that SA2's own
    bbox* -- the same containment check the old per-SA2 design relied on,
    just done locally instead of via a separate network call, so multiple
    same-named streets in different towns still resolve correctly.

    A name with zero candidates falls back to a second lookup with its
    trailing street-type word stripped (see _strip_street_type) -- OSM
    sometimes tags a private/rural road without the generic suffix EMI's
    postal-address data always includes (e.g. EMI "O'Learys Paddock
    Road" vs OSM "O'Learys Paddock"). Only tried when the exact name
    found nothing at all, so it can't misroute a real "Queen Street" -
    style match.
    """
    codes_by_council = {}
    for code in {code for (code, _) in records}:
        if code not in areas:
            continue
        _, s, w, n, e = areas[code]
        cy, cx = (s + n) / 2, (w + e) / 2
        council = council_of_point(cy, cx, council_bounds)
        if council:
            codes_by_council.setdefault(council, []).append(code)

    names_by_code = {}
    for code, norm in records:
        names_by_code.setdefault(code, set()).add(norm)

    # Starts from last run's own cache, not empty -- a council's entries
    # are only ever touched below once its query actually succeeds. If
    # Overpass is having a bad day for one council, that council simply
    # keeps last week's real positions instead of every street in it
    # silently vanishing from the map. Overpass mirrors do have multi-day
    # outages, so without this one bad run could erase whole regions'
    # worth of previously placed streets.
    cache = load(ROAD_CACHE, {})
    lines_cache = load(ROAD_LINES_CACHE, {})
    glow_cache = load(GLOW_CACHE, {})
    n_councils = len(codes_by_council)
    for i, (council, codes) in enumerate(codes_by_council.items(), 1):
        bbox = council_bounds[council]["bbox"]
        print(f"  [{i}/{n_councils}] {council}: {len(codes)} areas...")
        # A single query covers ~100+ areas now, so a transient failure
        # (a busy mirror timing out, a 504) is worth retrying rather than
        # silently dropping that much data for the whole week.
        by_name, last_exc = None, None
        for attempt in range(3):
            try:
                by_name = roads_in_bbox(bbox)
                break
            except Exception as exc:                  # noqa: BLE001
                last_exc = exc
                if attempt < 2:
                    time.sleep(10)
        if by_name is None:
            print(f"  ! {council} failed after retries, keeping last run's data for its areas: {last_exc}")
            continue

        for code in codes:
            _, s, w, n, e = areas[code]
            local, local_lines, local_glow = {}, {}, {}

            def inside(name):
                return [[(lng, lat) for lng, lat in way if w <= lng <= e and s <= lat <= n]
                        for way in by_name.get(name, ())]

            for name in names_by_code.get(code, ()):
                # Only the nodes of each candidate way that actually fall
                # inside this SA2's own bbox -- not the way's overall
                # centre, which can sit outside it for a way that spans
                # multiple SA2s (see roads_in_bbox). A street real in
                # this SA2 is placed at the average of just its own
                # portion of the way, not dragged toward wherever the
                # rest of a long way happens to run.
                segs = [seg for seg in inside(name) if seg]
                if not segs:
                    # Exact name has no node in this SA2 at all -- try
                    # again without a trailing street-type word (see
                    # _strip_street_type) before giving up. Only reached
                    # when the exact match found literally nothing, so a
                    # real "Queen Street" is never at risk of being
                    # pulled toward an unrelated "Queen".
                    stripped = _strip_street_type(name)
                    if stripped:
                        segs = [seg for seg in inside(stripped) if seg]
                pts = [p for seg in segs for p in seg]
                if pts:
                    local[name] = [round(sum(p[0] for p in pts) / len(pts), 5),
                                    round(sum(p[1] for p in pts) / len(pts), 5)]
                    if (code, name) in line_keys:
                        local_lines[name] = _simplify_segments(segs)
                    packed = _pack_glow(segs)
                    if packed:
                        local_glow[name] = packed
            cache[code] = local
            lines_cache[code] = local_lines
            glow_cache[code] = local_glow

    save(ROAD_CACHE, cache)
    save(ROAD_LINES_CACHE, lines_cache)
    save(GLOW_CACHE, glow_cache)
    return cache, lines_cache, glow_cache


# ----------------------------------------------------------------------
# Step 4 - Build the GeoJSON
# ----------------------------------------------------------------------

def build(records, cache, areas, previous, is_rural=None):
    """Returns (features, unplaced, keys). unplaced is every EMI street that
    couldn't be put on a road -- not drawn on the map (a dot at a guessed
    spot would claim a location nobody knows), but kept for the search
    box, which flies to the middle of its suburb instead, so a street
    EMI lists is always findable even when OSM spells it differently."""
    features, unplaced, keys = [], [], []   # keys: (code, norm) per feature, for street_lines.json

    def skip(code, rec):
        if code not in areas:
            return
        _, s, w, n, e = areas[code]
        unplaced.append({"street": rec["street"], "area": rec["area"], "icps": rec["icps"],
                         "lng": round((w + e) / 2, 5), "lat": round((s + n) / 2, 5)})

    for (code, norm), rec in records.items():
        coord = cache.get(code, {}).get(norm)
        if not coord:
            skip(code, rec)
            continue
        lng, lat = coord
        # The road must sit inside the area EMI assigned it to. This is
        # what keeps Auckland's Queen Street out of Invercargill.
        if code in areas:
            _, s, w, n, e = areas[code]
            if not (w <= lng <= e and s <= lat <= n):
                skip(code, rec)
                continue

        known = rec["res"] + rec["bus"]
        props = {
            "street": rec["street"],
            "area": rec["area"],
            "sa2": code,
            "icps": rec["icps"],
            "res": rec["res"],
            "bus": rec["bus"],
            "kW": round(rec["kW"], 1),
            "busShare": round(rec["bus"] / known, 2) if known else 0,
        }
        # Rural means clear of every urban area and rural settlement
        # (see rural_test_fn for the edge tolerance). Only flagged, never inferred: with no
        # classifier available the key is simply absent rather than
        # defaulting to a guess.
        if is_rural is not None and is_rural(lng, lat):
            props["rural"] = 1
        if rec["est"]:
            props["est"] = 1
        # Growth since the last build, so the map can show what's moving.
        was = previous.get(f"{code}|{norm}")
        if was is not None and rec["icps"] != was:
            props["change"] = rec["icps"] - was
        if rec["kW"] and rec["icps"]:
            props["kWper"] = round(rec["kW"] / rec["icps"], 1)
            if props["kWper"] >= GRID_SCALE_KW and (
                    props.get("rural") or props["kWper"] >= GRID_SCALE_URBAN_KW
                    or (not rec["est"] and rec["kW"] >= GRID_SCALE_STREET_KW)):
                # A grid-scale solar farm, not rooftop solar. Kept out of
                # the farm and rural-business figures, and shown as its
                # own category. When EMI suppresses the row ("3 or less"),
                # its capacity is the published per-connection average
                # times the placeholder count -- for a plant that's almost
                # always one connection, so the placeholder would double
                # a 24 MW plant to 48 MW. Count it once.
                props["grid"] = 1
                if rec["est"]:
                    props["kW"] = props["kWper"]

        keys.append((code, norm))
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lng, lat]},
            "properties": props,
        })

    return features, unplaced, keys


def main():
    records = read_streets(fetch_csv(STREET_CSV))
    print(f"EMI: {len(records):,} streets")
    # A real run has ~35-40k records; a number this far below that means
    # read_streets() couldn't find its expected columns at all (an EMI
    # schema/rename change) rather than there genuinely being almost no
    # solar installs in NZ. Unlike a low match *rate* (checked at the end,
    # once geocoding has actually run), this failure mode makes matched
    # and total collapse *together*, so the existing "< 50% matched"
    # guard alone would never catch it -- 0 of 0 doesn't trip a percentage
    # check. Failing here, before any of the expensive work below, keeps
    # a schema change from quietly publishing an empty map.
    if len(records) < 1000:
        print("Suspiciously few street records -- likely an EMI CSV schema "
              "change; failing so nothing broken gets published")
        sys.exit(1)
    areas = get_areas({code for code, _ in records})
    data_date = fetch_data_date(STREET_CSV) or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    try:
        totals, networks, emi_councils = read_regions(fetch_csv(REGION_CSV))
    except Exception as exc:                       # noqa: BLE001
        note_failure("Region file", exc, "region totals continue from the previous run")
        totals, networks, emi_councils = {}, {}, {}

    # Identifies this EMI release by its figures rather than its file date
    # (see content_vintage), for the per-street and per-region changes.
    solar_vintage = content_vintage(
        sorted((f"{c}|{n}", r["icps"]) for (c, n), r in records.items()), totals, emi_councils)

    try:
        total_icps = fetch_total_icps()
    except Exception as exc:                       # noqa: BLE001
        note_failure("ICP totals", exc, "% of connections will be omitted")
        total_icps = {}

    council_bounds = fetch_regional_councils()
    if not council_bounds:
        print("No council boundaries -- can't batch-geocode; aborting")
        sys.exit(1)

    # TLA boundaries/region-assignment are foundational to both the EV
    # dashboard and solar's Regions map mode -- fetched once, here, so
    # neither feature's availability depends on the other's.
    try:
        tlas = fetch_territorial_authorities()
        tla_region, tla_centroids = assign_tla_regions(tlas, council_bounds)
    except Exception as exc:                       # noqa: BLE001
        note_failure("TLA boundaries", exc, "EV dashboard and solar's Districts mode will be omitted")
        tlas, tla_region, tla_centroids = {}, {}, {}

    try:
        town_anchors = fetch_town_anchors()
    except Exception as exc:                       # noqa: BLE001
        note_failure("Town names", exc, "town-level grouping will be omitted")
        town_anchors = {}

    council_battery = {}   # {council: {"installs": N, "battery": N, "pct": N}} -- see below
    national_battery = None   # same, for the whole country
    snapshot = {"councils": {}, "national": None}   # see council_snapshot
    try:
        trends, snapshot = fetch_trends()
        # So the frontend can offer "drill into a network region within
        # this council" without a separate lookup.
        by_council = {}
        for network in trends["networks"]:
            council = NETWORK_TO_COUNCIL.get(network)
            if council:
                by_council.setdefault(council, []).append(network)
        trends["networksByCouncil"] = by_council
        # Real current-snapshot numbers per network (not just its trend
        # series) -- the same real EMI join build_region_tree uses at
        # council granularity (see fetch_total_icps), just not rolled
        # up. Lets the frontend show real installs/kW/% for a single
        # network picked from the chart dropdown, not only its parent
        # council's totals.
        trends["networkSnapshot"] = {
            name: {
                "icps": row["icps"], "kW": row["kW"],
                "totalIcps": total_icps.get(name),
                # Not for a network small enough that its count is EMI's
                # "3 or less" placeholder (Nelson Electricity's own patch
                # is a few blocks: 2 of 14 would read as 14%).
                "pct": round(row["icps"] / total_icps[name] * 100, 2)
                       if total_icps.get(name) and row["icps"] > 3 and total_icps[name] >= 100 else None,
            }
            for name, row in networks.items()
        }
        save(OUT_TRENDS, trends)

        # Council-level battery counts, for the region list/popups (see
        # below, after region_tree/towns exist). The most recent month of
        # the same EMI series the trend chart draws on -- installs and
        # battery come from the same GUEHMT month, so the % is a real
        # join rather than two figures from different reports. Only
        # council granularity is published, not per-TLA/town, so those
        # show this same council figure labelled as such.
        for name, s in snapshot["councils"].items():
            if s.get("battery") is not None and s["icps"]:
                council_battery[name] = {
                    "installs": s["icps"], "battery": s["battery"],
                    "pct": round(s["battery"] / s["icps"] * 100, 1),
                }

        # Whole-country equivalent, for the topbar's national view --
        # GUEHMT's own national rows (see fetch_trends), installs and
        # battery from the same month.
        nat_installs = trends["national"]["installs"][-1]
        nat_battery = trends["national"]["battery"][-1]
        if nat_installs:
            national_battery = {
                "installs": nat_installs, "battery": nat_battery,
                "pct": round(nat_battery / nat_installs * 100, 1),
            }
    except Exception as exc:                       # noqa: BLE001
        note_failure("Trend history / battery counts", exc, "charts and battery figures will be omitted")

    if tlas:
        try:
            tla_names = {name.upper(): name for name in tlas}
            ev_data_date = resolve_mvr_service()
            overall_ev, overall_total, ev_categories = fetch_ev_snapshot(tla_names)
            ev_years, ev_trend_series = fetch_ev_trends(tla_names)
            ev_national, ev_regions, ev_tlas, ev_trends = build_ev_data(
                tlas, tla_region, tla_centroids, council_bounds,
                overall_ev, overall_total, ev_categories, ev_years, ev_trend_series,
            )
            ev_recent = fetch_ev_recent(tla_names, tla_region, ev_data_date)
            # A nice-to-have for the video's chart: never worth failing the
            # EV data over, so on any error the line is just left out.
            try:
                ev_new_share = fetch_ev_new_share(tla_names, tla_region, ev_data_date)
            except Exception as e:
                print(f"  yearly first-registration share unavailable: {e}")
                ev_new_share = None
            vehicle_models = fetch_vehicle_models(tla_names)
            top_vehicles = build_top_vehicles(vehicle_models, tla_region, ("electric",))
            top_vehicles_fossil = build_top_vehicles(vehicle_models, tla_region, FOSSIL_FUELS)
            # The electric list is drawn from the same register rows as
            # the EV totals, so its national count must match them.
            ev_total_from_models = top_vehicles["national"]["_totals"][VEHICLE_CATEGORY_ALL]
            if abs(ev_total_from_models - ev_national["ev"]) > ev_national["ev"] * 0.01:
                raise RuntimeError(
                    f"EV make/model rows sum to {ev_total_from_models:,} but the EV total is "
                    f"{ev_national['ev']:,} -- the two queries no longer agree")

            # Release-over-release change, for the leaderboard -- see
            # _change() and rolling_baseline(). District totals compare
            # against the previous release's own snapshot; each region's
            # previous total is that snapshot summed by this run's
            # tla_region (districts don't change region).
            ev_totals = {row["name"]: {"ev": row["ev"]} for row in ev_tlas}
            prev_ev, ev_snapshot = rolling_baseline(
                PREV_EV_TOTALS, ev_data_date or content_vintage(ev_totals), ev_totals, ev_data_date)
            for row in ev_tlas:
                row["change"], row["changePct"] = _change(row["ev"], prev_ev.get(row["name"], {}).get("ev"))
            prev_region_ev = {}
            for row in ev_tlas:
                prev = prev_ev.get(row["name"])
                if prev:
                    prev_region_ev[row["region"]] = prev_region_ev.get(row["region"], 0) + prev["ev"]
            for row in ev_regions:
                row["change"], row["changePct"] = _change(row["ev"], prev_region_ev.get(row["name"]))
            save(PREV_EV_TOTALS, ev_snapshot)

            save(OUT_EV, {
                # NZTA's own last-refresh date, not this run's -- same
                # honest "how fresh is the data" framing as solar's
                # fetch_data_date. Today's date only as a last resort.
                "updated": ev_data_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "categories": [name for name, _ in EV_CATEGORIES],
                "national": ev_national,
                "regions": ev_regions,
                "tlas": ev_tlas,
                "trends": ev_trends,
                "topVehicles": top_vehicles,
                "topVehiclesFossil": top_vehicles_fossil,
                # Monthly first registrations, for the leaderboard.
                "recent": ev_recent,
                # Monthly % of first registrations that were electric (video chart).
                "newShare": ev_new_share,
                # The release the leaderboard's changes are measured from.
                "changeSince": ev_snapshot.get("baselineDate") or ev_snapshot.get("baselineVintage"),
            })
            write_ev_boundaries(ev_tlas)
        except Exception as exc:                       # noqa: BLE001
            note_failure("EV data", exc, "EV dashboard will be omitted")

    unmapped = sorted(n for n in set(networks) | set(total_icps) if n and n not in NETWORK_TO_COUNCIL)
    if unmapped:
        # EMI has renamed, merged or added a network reporting region.
        # Council figures don't depend on this mapping any more, but the
        # chart's network drill-down, the ANZSIC farm share and the
        # fallback % all do -- so it needs a human to extend the table.
        note_failure("Network-to-council mapping", f"unmapped: {', '.join(unmapped)}",
                     "add them to NETWORK_TO_COUNCIL in process.py")

    region_tree = build_region_tree(emi_councils, snapshot["councils"], total_icps, council_bounds)
    if not region_tree:
        # The region file failed or came back empty. Publishing an empty
        # region list would blank every regional figure on the site, so
        # keep last run's (real, if a week old) figures instead.
        prev_meta = load(OUT_META, {}) or {}
        if prev_meta.get("regions"):
            print("  ! No region rows this run -- keeping the previously published regions")
            region_tree = prev_meta["regions"]
            totals = totals or prev_meta.get("national") or {}
    nat_up = snapshot.get("national")
    if totals and nat_up:
        # Same rule as the councils: today's count over EMI's latest
        # connection total, so "93,896 (x%)" is one date.
        totals["totalIcps"] = nat_up["totalIcps"]
        totals["pct"] = round(totals["icps"] / nat_up["totalIcps"] * 100, 2)
        totals.update(segment_pcts_now(nat_up, totals.get("resIcps"), totals.get("busIcps")))
    elif totals and total_icps:
        national_total = sum(total_icps.values())
        totals["totalIcps"] = national_total
        totals["pct"] = round(totals["icps"] / national_total * 100, 2)
    if totals and national_battery:
        totals["battInstalls"] = national_battery["battery"]
        totals["battPct"] = national_battery["pct"]
        totals["battBase"] = national_battery["installs"]

    business_streets = {key for key, r in records.items() if r["bus"] > 0}
    cache, lines, glow = geocode(records, areas, council_bounds, business_streets)

    # Optional, like every other enrichment here -- if Stats NZ is
    # unreachable the streets still build, just without the rural flag,
    # and the UI omits the rural breakdown rather than guessing.
    is_rural = None
    try:
        is_rural = rural_test_fn(fetch_urban_areas())
    except Exception as exc:                       # noqa: BLE001
        note_failure("Urban/rural areas", exc, "the rural business breakdown will be omitted")

    street_counts = {f"{c}|{n}": r["icps"] for (c, n), r in records.items()}
    previous, street_snapshot = rolling_baseline(PREV_STREET_COUNTS, solar_vintage, street_counts, data_date)
    features, unplaced, feature_keys = build(records, cache, areas, previous, is_rural)
    missing = len(records) - len(features)

    # Real town footprints for assignment (see fetch_town_polygons).
    # Optional like the other enrichments: without them, assignment falls
    # back to one anchor per town -- and reports it, because that fallback
    # is the behaviour that mis-assigned a quarter of streets.
    town_polygons = None
    try:
        town_polygons = fetch_town_polygons()
    except Exception as exc:                       # noqa: BLE001
        note_failure("Town footprints", exc, "towns fall back to single-anchor assignment, which over-counts small towns near cities")
    weights = suppressed_weights(records, areas, council_bounds, emi_councils) if emi_councils else {}
    # Publish each suppressed street's calibrated count ("w") alongside
    # its placeholder, so anything on the page that adds streets up (the
    # dots video's counter) counts them the way the town totals do.
    for f in features:
        p = f["properties"]
        if p.get("est") and weights.get(p["sa2"]):
            p["w"] = round(weights[p["sa2"]], 2)
    towns = build_towns(features, town_anchors, council_bounds, is_rural is not None, town_polygons,
                        weights)

    # Each town's parent council's real % of ICPs, attached as labelled
    # regional context -- not a town-specific figure (see build_towns).
    council_pct = {r["name"]: r["pct"] for r in region_tree}
    council_icps = {r["name"]: r["icps"] for r in region_tree}
    for t in towns:
        t["councilPct"] = council_pct.get(t["council"])
        t["councilIcps"] = council_icps.get(t["council"])

    # Real battery counts (see council_battery, above) -- council-level
    # only, attached directly to region_tree entries (regions' own real
    # numbers) and as labelled council context on towns, same pattern as
    # councilPct just above.
    #
    # battBase is the install count GUEHMT itself counted the batteries
    # against. Both it and this region's "icps" use EMI's council
    # attribution, but they come from different EMI publications on
    # different dates (the trends report's latest month end versus the
    # installs-by-region file), so they can differ slightly.
    # Publishing the base lets the UI show exactly what the percentage
    # was measured against instead of inviting a division that disagrees
    # with it by a fraction of a percent.
    for r in region_tree:
        cb = council_battery.get(r["name"])
        if cb:
            r["battInstalls"], r["battPct"] = cb["battery"], cb["pct"]
            r["battBase"] = cb["installs"]
    for t in towns:
        cb = council_battery.get(t["council"])
        if cb:
            t["councilBattInstalls"], t["councilBattPct"] = cb["battery"], cb["pct"]
            t["councilBattBase"] = cb["installs"]

    # Release-over-release change per region, for the leaderboard -- see
    # _change() and rolling_baseline(). Compared against the region's own
    # figure at the previous EMI release: EMI's per-council rows on both
    # sides, never a street-derived sum on either.
    current_totals = {"regions": {r["name"]: {"icps": r["icps"]} for r in region_tree}}
    baseline, region_snapshot = rolling_baseline(PREV_TOWN_TOTALS, solar_vintage, current_totals, data_date)
    prev_regions = baseline.get("regions", {})
    for r in region_tree:
        # None until a baseline exists, which the leaderboard renders as
        # "no comparison data yet" rather than a fabricated jump.
        r["change"], r["changePct"] = _change(r["icps"], prev_regions.get(r["name"], {}).get("icps"))
    if totals:
        totals["changeSince"] = region_snapshot.get("baselineDate")
    save(PREV_TOWN_TOTALS, region_snapshot)

    # Census dwellings / ANZSIC ratio: fetched once here and shared by
    # both write_region_boundaries (TLA-level estPct) and
    # write_town_boundaries (town-level estPct) rather than twice.
    try:
        sa1_dwellings = fetch_sa1_dwellings()
    except Exception as exc:                       # noqa: BLE001
        note_failure("Census dwellings", exc, "district/town % estimates will be omitted")
        sa1_dwellings = []
    try:
        anzsic_ratios, agri_icps = fetch_anzsic_ratios()
    except Exception as exc:                       # noqa: BLE001
        note_failure("ANZSIC ICP breakdown", exc, "town estimates fall back to GUEHMT ratios only")
        anzsic_ratios, agri_icps = {}, None
    # All-connections / residential-connections per council, for scaling
    # Census dwellings up to a connection estimate. Taken from GUEHMT's
    # uptake rates where available -- total and residential ICPs under
    # EMI's own council attribution -- and from the ANZSIC file rolled up
    # through NETWORK_TO_COUNCIL otherwise. The two agree to within about
    # 1% wherever both exist; GUEHMT also covers Nelson, whose own network
    # is too small to give a representative ANZSIC ratio.
    for c, s in snapshot["councils"].items():
        if s.get("resTotalIcps"):
            anzsic_ratios[c] = s["totalIcps"] / s["resTotalIcps"]
    nat_up = snapshot.get("national") or {}
    if nat_up.get("resTotalIcps"):
        anzsic_ratios["__national__"] = nat_up["totalIcps"] / nat_up["resTotalIcps"]

    # Farms with solar (see the "Farm estimate" section). Needs the rural
    # flag; without it the UI simply omits the farm figure.
    if is_rural is not None and region_tree and emi_councils:
        try:
            evidence = farm_evidence(features, lines)
            farms = estimate_farms(features, evidence, region_tree, records, areas, council_bounds, agri_icps)
            if totals:
                totals["farmLow"], totals["farmEst"], totals["farmHigh"] = farms["low"], farms["est"], farms["high"]
                totals["solarFarms"] = farms["solarFarms"]
                totals["solarFarmMW"] = round(farms["solarFarmKW"] / 1000, 1)
        except Exception as exc:                       # noqa: BLE001
            note_failure("Farm estimate", exc, "the farm figure will be omitted")

    if region_tree and tla_region:
        try:
            write_region_boundaries(region_tree, tla_region, towns, sa1_dwellings, anzsic_ratios)
        except Exception as exc:                       # noqa: BLE001
            note_failure("Region boundaries", exc, "solar's Districts map mode will be omitted")

    if towns:
        try:
            write_town_boundaries(towns, town_anchors, sa1_dwellings, anzsic_ratios, town_polygons)
        except Exception as exc:                       # noqa: BLE001
            note_failure("Town boundaries", exc, "solar's Towns map mode will fall back to dots")

    # Re-sort now that estPct exists (build_towns sorted by installs,
    # before write_town_boundaries had computed it) -- % of connections
    # is the more meaningful ranking for the sidebar than raw install
    # count, which just favours big towns. Towns with no estimate (rare;
    # see _estimate_town_pcts) keep their prior installs-sorted relative
    # order and sink to the end, rather than being scattered by a
    # missing value sorting as if it were zero.
    towns.sort(key=lambda t: (t.get("estPct") is not None, t.get("estPct", 0)), reverse=True)

    save(OUT_GEOJSON, {"type": "FeatureCollection", "features": features})
    save(OUT_UNPLACED, unplaced)
    # Road shapes for the "lines" view, by position in streets.geojson
    # (written together, so always in step): [index, segment, segment...].
    street_lines = [[i] + glow[code][norm] for i, (code, norm) in enumerate(feature_keys)
                    if glow.get(code, {}).get(norm)]
    save(OUT_STREET_LINES, {"scale": GLOW_SCALE, "lines": street_lines})
    print(f"Wrote {OUT_STREET_LINES}: {len(street_lines):,} streets "
          f"({os.path.getsize(OUT_STREET_LINES) / 1e6:.1f} MB)")
    save(PREV_STREET_COUNTS, street_snapshot)

    matched = len(features)
    total = len(records)
    save(OUT_META, {
        "updated": data_date,
        "streets": matched,
        "streetsTotal": total,
        "matchRate": round(matched / total * 100, 1) if total else 0,
        "national": totals,
        "regions": region_tree,
        "towns": towns,
    }, indent=1)

    size = os.path.getsize(OUT_GEOJSON) / 1024 / 1024
    print(f"\nPlaced {matched:,} of {total:,} streets "
          f"({matched / total * 100:.1f}%), {missing:,} unmatched")
    print(f"Wrote {OUT_GEOJSON} ({size:.1f} MB)")

    if matched < total * 0.5:
        print("Match rate below 50% -- failing so the bad build isn't published")
        sys.exit(1)

    # Deliberately last, and deliberately not an exit code: everything
    # that did build is already written above and should still be
    # committed. The workflow reads BUILD_STATUS after committing and
    # fails the job there, so a partial build publishes real data *and*
    # shows up red rather than passing quietly with a stale file.
    reconcile(totals, region_tree, towns)

    report_failures()
    if FAILURES:
        print(f"\n{len(FAILURES)} dataset(s) failed -- see the errors above")
    else:
        print("\nAll datasets refreshed successfully")


def refresh_trends_only():
    """The daily light run (see .github/workflows/update-trends.yml):
    re-fetch only EMI's monthly trends report and republish
    docs/trends.json when it has changed -- in practice, when EMI adds a
    new month, which it does a few weeks after each month ends. Keeps the
    solar charts and leaderboards on the latest published month without
    waiting for the weekly full run. Everything trends.json carries that
    the full run derives from other sources (the network drill-down and
    network snapshot) is kept from the existing file."""
    old = load(OUT_TRENDS, {}) or {}
    trends, _ = fetch_trends()
    for key in ("networksByCouncil", "networkSnapshot"):
        if key in old:
            trends[key] = old[key]
    if trends.get("dates") and trends == old:
        print(f"Trends unchanged (latest month {trends['dates'][-1]})")
        return
    if old.get("dates") and trends.get("dates") and trends["dates"][-1] < old["dates"][-1]:
        # Never step backwards if EMI's report briefly returns less.
        print(f"EMI returned an older month ({trends['dates'][-1]}) than published ({old['dates'][-1]}); keeping it")
        return
    save(OUT_TRENDS, trends)
    print(f"Trends updated: latest month {trends['dates'][-1]}"
          + (f" (was {old['dates'][-1]})" if old.get("dates") else ""))


if __name__ == "__main__":
    if "--trends-only" in sys.argv:
        refresh_trends_only()
    else:
        main()
