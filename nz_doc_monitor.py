"""DOC hut-availability monitor (Great Walks + standard huts).

Polls the New Zealand Department of Conservation (DOC) booking platform
(Tyler Technologies "RDR" reservation system behind https://bookings.doc.govt.nz)
and sends a push notification via ntfy.sh when a target trip becomes bookable.

Two tracks are monitored with different rules:

  * Milford Track  - a *fixed* 3-night Great Walk. All three huts must be
    available on consecutive nights, in travel order:
        Clinton Hut -> Mintaro Hut -> Dumpling Hut
  * Routeburn Track - a single night in Lake Mackenzie Hut is enough.

Overall fetch span: arrival between 2026-12-31 and 2027-01-14 (inclusive).
Each track can narrow this with its own per-track "start_windows".

----------------------------------------------------------------------------
API contract (verified against the live site by capturing the real request the
booking SPA sends via its "Search" button):

  POST {API_BASE}search/greatwalkplacefacility
  Content-Type: application/json
  Body: {
      "accomodation": "",                 # MUST be empty string -> returns all
                                          #   huts/campsites for the place.
                                          #   A numeric id yields an empty result.
      "placeId": <PlaceId>,               # the Great Walk place id
      "customerClassificationId": 0,      # 0 = public / default
      "arrivalDate": "YYYY-MM-DD",        # first day of the returned grid
      "nights": <int>                     # width of the returned grid (days)
  }
  ->  {
        "GreatWalkFacilityHeaderData": [ {"FullDate": "...T00:00:00", ...}, ... ],
        "GreatWalkFacilityData": [
          {
            "FacilityId": <int>,
            "FacilityName": <str>,
            "OrderBy": <int>,
            "GreatWalkFacilityDateData": [
              {
                "ArrivalDate": "YYYY-MM-DDT00:00:00",
                "IsSeasonAvailable": <bool>,
                "IsAvailable": <bool>,
                "TotalAvailable": <int>   # bunks free that night
              }, ...
            ]
          }, ...
        ]
      }

A night is bookable when, exactly as the website decides:
    IsSeasonAvailable and IsAvailable and TotalAvailable >= party_size
"""

from datetime import datetime, timedelta
import json
import os
import sys

import cloudscraper

# --- CONFIGURATION ---------------------------------------------------------

API_BASE = "https://prod-nz-rdr.recreation-management.tylerapp.com/nzrdr/rdr/"
CUSTOMER_CLASSIFICATION_ID = 0  # public / default pricing class

PARTY_SIZE = 2

# Shared arrival window for the trip start (inclusive). This is the OVERALL
# span fetched from the API. Each track may narrow it with its own
# "start_windows" (a list of [begin, end] inclusive ranges). A track without
# "start_windows" uses this full span.
START_WINDOW_BEGIN = "2026-12-31"
START_WINDOW_END = "2027-01-14"

# Send a "still watching" heartbeat notification. On ephemeral CI runners a
# local state file does not persist between runs, so cadence is controlled by
# *when* this runs: the workflow enables it on a once-a-day schedule only.
# Set env SEND_HEARTBEAT=1 to send a heartbeat this run, 0 to skip.
SEND_DAILY_HEARTBEAT = os.getenv("SEND_HEARTBEAT", "0") == "1"

# Track definitions. Identifiers discovered from the live DOC booking platform.
#   place_id     : Great Walk place id
#   nights       : consecutive nights the trip needs
#   rule         : how to decide an "opening":
#       "full_chain"            -> every hut in `ordered_huts` must be free on
#                                  consecutive nights, in order (fixed Milford)
#       "any_single_night"      -> any single available hut-night qualifies
#                                  (Routeburn: one night is enough)
#       "two_huts_consecutive"  -> both huts in `ordered_huts` free on two
#                                  consecutive nights, in EITHER order
#                                  (Kepler: Luxmore + Iris Burn, direction free)
#   ordered_huts : huts (FacilityId + display name); order is the travel order
#                  for "full_chain" and ignored for the other rules.
TRACKS = [
    {
        "key": "milford",
        "name": "Milford Track",
        "place_id": 873,
        "nights": 3,
        "rule": "full_chain",
        # 3-night trek. Valid starts: Dec 31 - Jan 2 (trek ends before Kepler)
        # or Jan 11-12 (after Kepler). Jan 3-10 starts are not wanted.
        "start_windows": [
            ["2026-12-31", "2027-01-02"],
            ["2027-01-11", "2027-01-12"],
        ],
        "ordered_huts": [
            {"facility_id": 2857, "name": "Clinton Hut"},
            {"facility_id": 2859, "name": "Mintaro Hut"},
            {"facility_id": 2858, "name": "Dumpling Hut"},
        ],
    },
    {
        # We specifically want Lake Mackenzie Hut; a single night there is
        # enough to book, so only that hut is monitored.
        "key": "routeburn",
        "name": "Routeburn Track (Lake Mackenzie Hut)",
        "place_id": 874,
        "nights": 1,
        "rule": "any_single_night",
        # 1-night trek. Dec 31 - Jan 14, but NOT Jan 7-10 (we are on Kepler
        # then and cannot do both).
        "start_windows": [
            ["2026-12-31", "2027-01-06"],
            ["2027-01-11", "2027-01-14"],
        ],
        "ordered_huts": [
            {"facility_id": 2861, "name": "Lake Mackenzie Hut"},
        ],
    },
    {
        # Brewster Hut is a standard serviced hut (Mount Aspiring NP), NOT a
        # Great Walk, so it is fetched from the booking platform's `search/grid`
        # endpoint instead of `greatwalkplacefacility`. Fixed trip: arrive
        # 29 Dec 2026, depart 3 Jan 2027 -> 5 nights, all of which must be free
        # at the same time.
        "key": "brewster",
        "name": "Brewster Hut",
        "system": "standard",
        "place_id": 707,
        "rule": "single_hut_all_nights",
        "nights_begin": "2026-12-29",
        "nights_end": "2027-01-02",
        "booking_url": "https://bookings.doc.govt.nz/Web/Default.aspx#!park/707/",
        "ordered_huts": [
            {"facility_id": 2371, "name": "Brewster Hut"},
        ],
    },
    # Kepler Track — booked (Jan 7-9), so monitoring is disabled. Uncomment to
    # resume watching Luxmore + Iris Burn.
    #{
    #    "key": "kepler",
    #    "name": "Kepler Track",
    #    "place_id": 872,
    #    "nights": 2,
    #    "rule": "two_huts_consecutive",
    #    "ordered_huts": [
    #        {"facility_id": 2855, "name": "Luxmore Hut"},
    #        {"facility_id": 2854, "name": "Iris Burn Hut"},
    #    ],
    #},
    # Lake Waikaremoana — temporarily disabled (Panekire Hut has standing
    # availability, which produced a repeating alert every run). Uncomment this
    # block to resume monitoring Panekire Hut.
    # {
    #     "key": "waikaremoana",
    #     "name": "Lake Waikaremoana Track",
    #     "place_id": 878,
    #     "nights": 1,
    #     "rule": "any_single_night",
    #     "ordered_huts": [
    #         {"facility_id": 2911, "name": "Panekire Hut"},
    #     ],
    # },
]

# Required. Set it as the NTFY_TOPIC repository secret. The topic is the only
# "password" for ntfy.sh, so never commit it.
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")

BOOKING_URL = "https://bookings.doc.govt.nz/Web/Default.aspx#!greatwalk-result"

REQUEST_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://bookings.doc.govt.nz",
    "Referer": "https://bookings.doc.govt.nz/",
}


def _ascii_header(value: str) -> str:
  """HTTP header values must be latin-1 safe; drop any non-latin-1 chars.

  ntfy renders emoji from the `Tags` field, so the human-facing title stays
  readable without needing emoji in the (latin-1-only) Title header.
  """
  return value.encode("latin-1", "ignore").decode("latin-1").strip() or "DOC monitor"


def send_push_notification(
    title: str, message: str, scraper: "cloudscraper.CloudScraper",
    priority: str = "high", tags: str = "rotating_light,mountain"
) -> None:
  """Sends a push notification via ntfy.sh.

  Title/Priority/Tags/Click are HTTP headers (latin-1 only); the message body
  is sent as UTF-8 so emoji there render fine.
  """
  endpoint = f"https://ntfy.sh/{NTFY_TOPIC}"
  try:
    response = scraper.post(
        endpoint,
        data=message.encode("utf-8"),
        headers={
            "Title": _ascii_header(title),
            "Priority": priority,
            "Tags": tags,
            "Click": BOOKING_URL,
        },
        timeout=10,
    )
    if response.status_code == 200:
      print(f"📲 Notification delivered: {title}")
    else:
      print(f"⚠ Notification delivery failed: {response.status_code}")
  except Exception as e:  # noqa: BLE001 - never let notification errors crash the run
    # Print only the type: the message can include the URL, which holds the topic.
    print(f"⚠ Notification error: {type(e).__name__}")


def fetch_track_availability(
    scraper: "cloudscraper.CloudScraper", track: dict, request_nights: int
) -> dict:
  """Fetches bookable (facility_id, 'YYYY-MM-DD') -> free-bunk map for a track.

  Note: `accomodation` MUST be an empty string; a numeric id makes the API
  return an empty result set (verified against the live booking site).
  """
  url = f"{API_BASE}search/greatwalkplacefacility"
  body = {
      "accomodation": "",
      "placeId": track["place_id"],
      "customerClassificationId": CUSTOMER_CLASSIFICATION_ID,
      "arrivalDate": START_WINDOW_BEGIN,
      "nights": request_nights,
  }

  print(
      f"📡 {track['name']}: querying place {track['place_id']} "
      f"({request_nights}-day grid from {START_WINDOW_BEGIN})..."
  )

  try:
    res = scraper.post(
        url, data=json.dumps(body), headers=REQUEST_HEADERS, timeout=30
    )
    print(f"   HTTP Status: {res.status_code}")
    res.raise_for_status()
    data = res.json()
  except Exception as e:  # noqa: BLE001 - treat any fetch error as "no data this run"
    print(f"   ❌ Failed to retrieve data: {e}")
    return {}

  facilities = data.get("GreatWalkFacilityData") or []
  availability: dict = {}

  for facility in facilities:
    facility_id = facility.get("FacilityId")
    for slice_ in facility.get("GreatWalkFacilityDateData") or []:
      arrival = str(slice_.get("ArrivalDate") or "")
      date_str = arrival.split("T", 1)[0]  # "2026-12-28T00:00:00" -> "2026-12-28"
      is_season = bool(slice_.get("IsSeasonAvailable"))
      is_available = bool(slice_.get("IsAvailable"))
      total_available = int(slice_.get("TotalAvailable") or 0)

      if date_str and is_season and is_available:
        availability[(facility_id, date_str)] = total_available

  print(f"   📊 {len(availability)} bookable hut-date records.")
  return availability


def candidate_start_dates(track: dict) -> list:
  """Valid trip start dates for a track, as datetimes, sorted ascending.

  Uses the track's own "start_windows" (list of [begin, end] inclusive
  ranges) when present, otherwise the shared START_WINDOW span.
  """
  windows = track.get("start_windows") or [[START_WINDOW_BEGIN, START_WINDOW_END]]
  dates = set()
  for begin_s, end_s in windows:
    d = datetime.strptime(begin_s, "%Y-%m-%d")
    end = datetime.strptime(end_s, "%Y-%m-%d")
    while d <= end:
      dates.add(d)
      d += timedelta(days=1)
  return sorted(dates)


def find_full_chain_itineraries(track: dict, availability: dict) -> list:
  """Finds contiguous full-chain openings (all huts, in order)."""
  itineraries = []

  for curr_start in candidate_start_dates(track):
    schedule = []
    is_valid_chain = True

    for day_idx, hut in enumerate(track["ordered_huts"]):
      night_date = (curr_start + timedelta(days=day_idx)).strftime("%Y-%m-%d")
      free_bunks = availability.get((hut["facility_id"], night_date), 0)
      if free_bunks < PARTY_SIZE:
        is_valid_chain = False
        break
      schedule.append({
          "night": day_idx + 1,
          "hut": hut["name"],
          "date": night_date,
          "bunks": free_bunks,
      })

    if is_valid_chain:
      itineraries.append({
          "start_date": curr_start.strftime("%Y-%m-%d"),
          "schedule": schedule,
      })

  return itineraries


def find_single_night_openings(track: dict, availability: dict) -> list:
  """Finds any single hut-night opening within the window (one night suffices)."""
  valid_starts = {d.strftime("%Y-%m-%d") for d in candidate_start_dates(track)}
  openings = []

  for hut in track["ordered_huts"]:
    for (fac_id, date_str), bunks in availability.items():
      if fac_id != hut["facility_id"]:
        continue
      if date_str in valid_starts and bunks >= PARTY_SIZE:
        openings.append({"date": date_str, "hut": hut["name"], "bunks": bunks})

  openings.sort(key=lambda o: (o["date"], o["hut"]))
  return openings


def find_two_huts_consecutive(track: dict, availability: dict) -> list:
  """Finds openings where BOTH huts are free on two consecutive nights,
  in EITHER order (direction doesn't matter).

  For each candidate start date D in the window, checks both orderings:
    hutA on D + hutB on D+1, and hutB on D + hutA on D+1.
  """
  hut_a, hut_b = track["ordered_huts"][0], track["ordered_huts"][1]
  itineraries = []

  for curr in candidate_start_dates(track):
    d1 = curr.strftime("%Y-%m-%d")
    d2 = (curr + timedelta(days=1)).strftime("%Y-%m-%d")
    for first, second in ((hut_a, hut_b), (hut_b, hut_a)):
      b1 = availability.get((first["facility_id"], d1), 0)
      b2 = availability.get((second["facility_id"], d2), 0)
      if b1 >= PARTY_SIZE and b2 >= PARTY_SIZE:
        itineraries.append({
            "start_date": d1,
            "schedule": [
                {"night": 1, "hut": first["name"], "date": d1, "bunks": b1},
                {"night": 2, "hut": second["name"], "date": d2, "bunks": b2},
            ],
        })

  return itineraries


STANDARD_GRID_URL = f"{API_BASE}search/grid"


def standard_nights(track: dict) -> list:
  """Night dates (YYYY-MM-DD) a standard-hut trip needs, ascending.

  Inclusive range [nights_begin, nights_end]; nights_end is the last night
  slept (checkout is the morning after).
  """
  begin = datetime.strptime(track["nights_begin"], "%Y-%m-%d")
  end = datetime.strptime(track["nights_end"], "%Y-%m-%d")
  dates = []
  d = begin
  while d <= end:
    dates.append(d.strftime("%Y-%m-%d"))
    d += timedelta(days=1)
  return dates


def fetch_standard_availability(
    scraper: "cloudscraper.CloudScraper", track: dict
) -> dict:
  """Fetches (facility_id, 'YYYY-MM-DD') -> free-bunk count for a standard hut.

  Standard (non-Great-Walk) huts use the booking platform's `search/grid`
  endpoint, which returns a per-unit grid. Each hut "unit" is one bookable
  bunk; a bunk-night is free when IsFree and IsSeason and not IsBlocked
  (exactly as the website decides). The date range is passed as StartDate /
  EndDate, not a night count.
  """
  hut = track["ordered_huts"][0]
  nights = standard_nights(track)
  body = {
      "FacilityId": hut["facility_id"],
      "StartDate": nights[0],
      "EndDate": nights[-1],
      "customerClassificationId": CUSTOMER_CLASSIFICATION_ID,
      "CustomerId": 0,
      "UnitCategoryId": 0,
      "MinVehicleLength": 0,
      "IsADA": False,
      "RestrictADA": False,
      "SleepingUnitId": 0,
      "AmenityIds": [],
      "UnitTypesGroupIds": [],
      "InSeasonOnly": True,
      "UnitSort": "orderby",
  }

  print(
      f"📡 {track['name']}: querying facility {hut['facility_id']} "
      f"({nights[0]} to {nights[-1]})..."
  )

  try:
    res = scraper.post(
        STANDARD_GRID_URL, data=json.dumps(body), headers=REQUEST_HEADERS,
        timeout=30,
    )
    print(f"   HTTP Status: {res.status_code}")
    res.raise_for_status()
    data = res.json()
  except Exception as e:  # noqa: BLE001 - treat any fetch error as "no data this run"
    print(f"   ❌ Failed to retrieve data: {e}")
    return {}

  facility = data.get("Facility") or {}
  fac_id = facility.get("FacilityId", hut["facility_id"])
  units = facility.get("Units") or {}

  # One reservation holds a single physical unit (bunk) for the whole stay, so
  # availability is per UNIT across the whole range, NOT a per-night bunk count.
  # Mirror exactly what the booking site treats as web-bookable for a night:
  #   IsFree and IsSeason and not IsBlocked and Lock is None and ReservationId == 0,
  # on a unit that is web-viewable and allows web booking.
  unit_bookable_dates = []  # list[set[str]] - one entry per web-bookable unit
  for unit in units.values():
    if not (unit.get("IsWebViewable") and unit.get("AllowWebBooking")):
      continue
    dates = set()
    for slice_key, slice_ in (unit.get("Slices") or {}).items():
      date_str = str(slice_key).split("T", 1)[0]
      bookable = (
          bool(slice_.get("IsFree"))
          and bool(slice_.get("IsSeason"))
          and not bool(slice_.get("IsBlocked"))
          and slice_.get("Lock") is None
          and not slice_.get("ReservationId")
      )
      if date_str and bookable:
        dates.add(date_str)
    unit_bookable_dates.append(dates)

  print(f"   📊 {len(unit_bookable_dates)} web-bookable unit(s) in this facility.")
  return {fac_id: unit_bookable_dates}


def find_single_hut_all_nights(track: dict, availability: dict) -> list:
  """One hut over a fixed set of consecutive nights.

  A party of PARTY_SIZE can book only if at least PARTY_SIZE units are each free
  for EVERY night of the stay (the same bunk is held for the whole stay). This
  is stricter than "some bunk free each night": a night-by-night count gives
  false positives when no single bunk spans all the nights.
  """
  hut = track["ordered_huts"][0]
  nights = standard_nights(track)
  nights_set = set(nights)
  units = availability.get(hut["facility_id"], [])

  spanning = sum(1 for booked_dates in units if nights_set <= booked_dates)
  if spanning < PARTY_SIZE:
    return []

  schedule = [{"date": d, "bunks": spanning} for d in nights]
  return [{"hut": hut["name"], "schedule": schedule, "spanning_units": spanning}]


def format_single_hut_message(track: dict, trip: dict) -> str:
  nights = [n["date"] for n in trip["schedule"]]
  lines = [
      f"{trip['hut']}: {trip['spanning_units']} bunk(s) bookable for the whole "
      f"{len(nights)}-night stay ({nights[0]} to {nights[-1]}), "
      f"party of {PARTY_SIZE}."
  ]
  booking_url = track.get("booking_url")
  if booking_url:
    lines.append(f"\nBook: {booking_url}")
  return "\n".join(lines)


def format_full_chain_message(track: dict, itineraries: list) -> str:
  lines = [
      f"{track['name']}: found {len(itineraries)} full "
      f"{track['nights']}-night opening(s) for {PARTY_SIZE}p:"
  ]
  for trip in itineraries[:3]:
    lines.append(f"\nTrip starting {trip['start_date']}:")
    for night in trip["schedule"]:
      lines.append(
          f"  • Night {night['night']} ({night['date']}): "
          f"{night['hut']} ({night['bunks']} free)"
      )
  return "\n".join(lines)


def format_single_night_message(track: dict, openings: list) -> str:
  lines = [
      f"{track['name']}: found {len(openings)} hut-night opening(s) "
      f"for {PARTY_SIZE}p (1 night is enough):"
  ]
  for o in openings[:8]:
    lines.append(f"  • {o['date']}: {o['hut']} ({o['bunks']} free)")
  if len(openings) > 8:
    lines.append(f"  ... and {len(openings) - 8} more")
  return "\n".join(lines)


def check_track(scraper: "cloudscraper.CloudScraper", track: dict):
  """Returns (title, message) if an opening is found, else None."""
  if track.get("system", "greatwalk") == "standard":
    availability = fetch_standard_availability(scraper, track)
  else:
    window_days = (
        datetime.strptime(START_WINDOW_END, "%Y-%m-%d")
        - datetime.strptime(START_WINDOW_BEGIN, "%Y-%m-%d")
    ).days
    # Request enough days to cover the whole window plus one trip length.
    request_nights = window_days + track["nights"] + 1
    availability = fetch_track_availability(scraper, track, request_nights)

  rule = track["rule"]
  title = f"🚨 {track['name'].upper()} OPENING FOUND!"

  if rule == "full_chain":
    itineraries = find_full_chain_itineraries(track, availability)
    if itineraries:
      print(f"   🚨 {track['name']}: {len(itineraries)} full-chain itinerary(ies)!")
      return (title, format_full_chain_message(track, itineraries))
  elif rule == "two_huts_consecutive":
    itineraries = find_two_huts_consecutive(track, availability)
    if itineraries:
      print(f"   🚨 {track['name']}: {len(itineraries)} two-hut opening(s)!")
      return (title, format_full_chain_message(track, itineraries))
  elif rule == "any_single_night":
    openings = find_single_night_openings(track, availability)
    if openings:
      print(f"   🚨 {track['name']}: {len(openings)} single-night opening(s)!")
      return (title, format_single_night_message(track, openings))
  elif rule == "single_hut_all_nights":
    trips = find_single_hut_all_nights(track, availability)
    if trips:
      trip = trips[0]
      print(
          f"   🚨 {track['name']}: {trip['spanning_units']} bunk(s) free for "
          f"all {len(trip['schedule'])} night(s)!"
      )
      return (title, format_single_hut_message(track, trip))
  else:
    print(f"   ⚠ {track['name']}: unknown rule {rule!r}; skipping.")

  print(f"   ℹ {track['name']}: no qualifying openings.")
  return None


def maybe_send_daily_heartbeat(scraper, any_hits: bool) -> None:
  """Sends a 'still watching' heartbeat when SEND_HEARTBEAT=1.

  Cadence is controlled by the caller/scheduler (the workflow enables this on a
  once-a-day cron), so no local state file is needed — which is important on
  ephemeral CI runners where files do not persist between runs.
  """
  if not SEND_DAILY_HEARTBEAT:
    return

  status = "openings found this run" if any_hits else "no openings yet"
  msg = (
      f"DOC monitor is alive ✅\n"
      f"Daily check OK — {status}.\n"
      f"Party of {PARTY_SIZE}.\n"
      f"Tracks: {', '.join(t['name'] for t in TRACKS)}."
  )
  send_push_notification(
      "DOC monitor daily check", msg, scraper,
      priority="low", tags="white_check_mark,calendar",
  )


def main() -> None:
  if not NTFY_TOPIC:
    sys.exit("NTFY_TOPIC is not set. Add it as a repository secret.")
  scraper = cloudscraper.create_scraper(
      browser={"browser": "chrome", "platform": "linux", "desktop": True}
  )
  # Prime cookies by touching the booking site first.
  try:
    scraper.get("https://bookings.doc.govt.nz/Web/Default.aspx", timeout=30)
  except Exception:  # noqa: BLE001 - priming is best-effort
    pass

  print(f"Window: {START_WINDOW_BEGIN} to {START_WINDOW_END}, party of {PARTY_SIZE}\n")

  hits = []
  for track in TRACKS:
    result = check_track(scraper, track)
    if result:
      hits.append(result)

  if hits:
    for title, message in hits:
      send_push_notification(title, message, scraper)
  else:
    print("\nℹ Check finished: no openings for any monitored track.")

  maybe_send_daily_heartbeat(scraper, any_hits=bool(hits))


if __name__ == "__main__":
  main()
