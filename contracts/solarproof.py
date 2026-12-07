# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""SolarProof — verify a daily solar-output claim against real public weather.

A claimant submits a daily output claim for a solar installation: an
installation id, a date, the claimed energy in watt-hours, the installed
capacity in watts, and the site's latitude/longitude (an inverter-data URL
may be attached as supporting evidence). Anyone may then call verify:
validators fetch the Open-Meteo archive for that place and date and agree
on the observation, and the contract stores a verdict that is a
deterministic function of what they agreed on. No LLM is involved
anywhere, and no money moves.

  leader     fetches the Open-Meteo archive daily record for the claim's
             latitude, longitude and date and proposes the raw
             observation: the HTTP status, the sunshine duration in
             seconds, the shortwave radiation sum, and whether the record
             covers the claimed date. It has no verdict of its own to choose.
  validator  fetches the same URL itself and accepts only if the proposal
             is exactly the observation its own fetch gives. A fetch that
             fails on both sides is itself an agreed observation
             (status 0, data_ok False).
  contract   after consensus, deterministic code computes the verdict from
             the accepted observation and stores it with the observation,
             so anyone can redo it:
               expected_wh = capacity_w * sunshine_hours * 0.75
               max_wh      = capacity_w * sunshine_hours
               no usable record for the date -> UNVERIFIABLE
               claimed_wh > max_wh           -> IMPLAUSIBLE
               claimed_wh * 10 <= expected_wh * 11 -> PLAUSIBLE
               otherwise (above expected, below the physical max)
                                           -> IMPLAUSIBLE

Why sunshine hours, not radiation: the verdict needs a physical upper
bound, and sunshine duration is the binding one — a panel cannot produce
more than its nameplate capacity times the hours the sun shone. The
radiation sum is recorded in every verification as an audit value (and
converted to Wh/m^2 in the record), but it does not drive the verdict.
Note the unit: Open-Meteo returns shortwave_radiation_sum in MJ/m^2, not
Wh/m^2 (Wh/m^2 = MJ/m^2 * 1,000,000 / 3,600).

All numbers in the observation and the verdict are integers. That is
deliberate: GenLayer's calldata encoding — which every non-deterministic
result passes through — supports None, booleans, integers, addresses,
bytes, strings, sequences and mappings, but NOT floats. An earlier version
of this contract put a float (radiation_mj) in the proposal and every
verify failed on-chain with exit_code 1 while the same code passed all
local tests; the observation now carries radiation in units of 0.0001
MJ/m^2 as an integer (19.27 MJ/m^2 -> 192700, -10000 when the API omits
it), and expected/max energies are whole watt-hours.

A verification is a point-in-time fact about one claimed day. It does not
prove the installation exists, that the claimant owns it, or that the
inverter URL (claimant-supplied, never fetched by validators) says what
the claimant says it says.

State (all storage is TreeMap + JSON strings / u256):
  owner                 Address   deployer; may transfer ownership
  claim_count           u256      claim ids are 1..claim_count
  claims[id]            str       JSON claim (installation_id, date,
                                  claimed_wh, capacity_w, latitude,
                                  longitude, inverter_url, submitted_at)
  verification_count    u256      verification ids are 1..verification_count
  verifications[id]     str       JSON verification record (id, claim_id,
                                  verdict, expected_wh, max_wh, status,
                                  sunshine_seconds, radiation_mj_x10000,
                                  radiation_wh_m2, data_ok, verified_at)
"""
import datetime
import hashlib
import json

from genlayer import *


PERFORMANCE_NUM = 3
PERFORMANCE_DEN = 4
PLAUSIBLE_NUM = 11
PLAUSIBLE_DEN = 10
RADIATION_UNITS_PER_MJ = 10000
RADIATION_ABSENT = -10000
MAX_INSTALLATION_LEN = 64
MAX_INVERTER_URL_LEN = 512
MAX_LIST = 100


# ----------------------------------------------------------------------
# Pure helpers. No storage, no network: each is unit-tested on its own.
# ----------------------------------------------------------------------
def validate_installation_id(installation_id: str) -> str:
    """Check an installation id: 1-64 printable characters, no whitespace."""
    if not isinstance(installation_id, str):
        raise ValueError("installation_id must be a string")
    text = installation_id.strip()
    if len(text) < 1 or len(text) > MAX_INSTALLATION_LEN:
        raise ValueError("installation_id must be 1-64 chars")
    for ch in text:
        if not (ch.isascii() and 0x21 <= ord(ch) <= 0x7E):
            raise ValueError("installation_id may only contain printable non-space ASCII")
    return text


def validate_date(date: str) -> str:
    """Check a date as YYYY-MM-DD and a real calendar date between
    1940-01-01 and 2100-12-31. Whether Open-Meteo actually has data for it
    is decided by the fetch, not here: a future date is a valid claim that
    verifies as UNVERIFIABLE."""
    if not isinstance(date, str):
        raise ValueError("date must be a string")
    text = date.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        raise ValueError("date must be YYYY-MM-DD")
    try:
        parsed = datetime.date(int(text[0:4]), int(text[5:7]), int(text[8:10]))
    except (ValueError, TypeError):
        raise ValueError("date must be a real calendar date")
    if parsed < datetime.date(1940, 1, 1) or parsed > datetime.date(2100, 12, 31):
        raise ValueError("date must be between 1940-01-01 and 2100-12-31")
    return text


def validate_capacity(capacity_w) -> int:
    """Check the installed capacity: a whole number of watts, 1..1,000,000."""
    if isinstance(capacity_w, bool):
        raise ValueError("capacity_w must be a whole number of watts")
    try:
        value = int(capacity_w)
    except (TypeError, ValueError):
        raise ValueError("capacity_w must be a whole number of watts")
    if value < 1 or value > 1000000:
        raise ValueError("capacity_w must be 1..1000000 W")
    return value


def validate_claimed_wh(claimed_wh) -> int:
    """Check the claimed energy: a whole number of watt-hours, 1..10,000,000."""
    if isinstance(claimed_wh, bool):
        raise ValueError("claimed_wh must be a whole number of watt-hours")
    try:
        value = int(claimed_wh)
    except (TypeError, ValueError):
        raise ValueError("claimed_wh must be a whole number of watt-hours")
    if value < 1 or value > 10000000:
        raise ValueError("claimed_wh must be 1..10000000 Wh")
    return value


def validate_coord(text, name: str, low: float, high: float) -> str:
    """Check a latitude/longitude given as a string: optional minus, digits,
    optional fraction, in range. Kept as a string so the value that goes
    into the Open-Meteo URL is exactly the value that was validated."""
    if not isinstance(text, str):
        raise ValueError(name + " must be a string")
    value = text.strip()
    if len(value) < 1 or len(value) > 12:
        raise ValueError(name + " must be a decimal number")
    body = value[1:] if value.startswith("-") else value
    if body == "" or body.startswith(".") or body.endswith(".") or body.count(".") > 1:
        raise ValueError(name + " must be a decimal number")
    for ch in body:
        if not (ch.isdigit() or ch == "."):
            raise ValueError(name + " must be a decimal number")
    try:
        number = float(value)
    except ValueError:
        raise ValueError(name + " must be a decimal number")
    if number < low or number > high:
        raise ValueError(name + " must be between %s and %s" % (low, high))
    return value


def validate_inverter_url(url: str) -> str:
    """Check an optional inverter-data URL: "" or an https URL, at most 512
    chars, no whitespace. It is stored as claimant-supplied evidence only
    and is never fetched by validators."""
    if not isinstance(url, str):
        raise ValueError("inverter_url must be a string")
    text = url.strip()
    if text == "":
        return ""
    if len(text) > MAX_INVERTER_URL_LEN:
        raise ValueError("inverter_url must be at most 512 chars")
    if not text.startswith("https://"):
        raise ValueError("inverter_url must start with 'https://'")
    for ch in text:
        if ch.isspace() or not ch.isascii() or ord(ch) < 0x21:
            raise ValueError("inverter_url may not contain whitespace or control chars")
    return text


def build_openmeteo_url(latitude: str, longitude: str, date: str) -> str:
    """The one Open-Meteo archive URL a claim names: one day, daily
    sunshine duration and shortwave radiation sum."""
    return (
        "https://archive-api.open-meteo.com/v1/archive"
        "?latitude=" + validate_coord(latitude, "latitude", -90.0, 90.0)
        + "&longitude=" + validate_coord(longitude, "longitude", -180.0, 180.0)
        + "&start_date=" + validate_date(date)
        + "&end_date=" + validate_date(date)
        + "&daily=sunshine_duration,shortwave_radiation_sum&timezone=auto"
    )


def mj_to_wh(mj_x10000: int) -> int:
    """Convert shortwave radiation from 0.0001 MJ/m^2 units to whole
    Wh/m^2: 1 MJ = 1,000,000 J and 1 Wh = 3,600 J, so Wh/m^2 =
    mj_x10000 / 36, rounded to the nearest whole number. -10000 (absent)
    converts to -1, meaning absent."""
    if mj_x10000 == RADIATION_ABSENT:
        return -1
    return (mj_x10000 + 18) // 36


def compute_expected_wh(capacity_w: int, sunshine_seconds: int) -> int:
    """The energy a system of this capacity should produce on a day with
    this much sunshine, at a 3/4 performance ratio (inverter, temperature
    and angle losses). Whole watt-hours, rounded to the nearest one:
    capacity * sunshine_seconds * 3 / (4 * 3600)."""
    return (int(capacity_w) * int(sunshine_seconds) * PERFORMANCE_NUM + 2 * 3600) // (PERFORMANCE_DEN * 3600)


def compute_max_wh(capacity_w: int, sunshine_seconds: int) -> int:
    """The physical upper bound: nameplate capacity for every second the
    sun shone. No real system reaches it; a claim above it is impossible.
    Whole watt-hours, rounded to the nearest one."""
    return (int(capacity_w) * int(sunshine_seconds) + 1800) // 3600


def compute_verdict(claimed_wh: int, expected_wh: int, max_wh: int, data_ok: bool) -> str:
    """The verdict, as a pure function of the agreed observation and the
    claim, in integer arithmetic only. Nothing else enters into it: the
    same observation and claim always give the same verdict."""
    if not data_ok:
        return "UNVERIFIABLE"
    if claimed_wh > max_wh:
        return "IMPLAUSIBLE"
    if claimed_wh * PLAUSIBLE_DEN <= expected_wh * PLAUSIBLE_NUM:
        return "PLAUSIBLE"
    return "IMPLAUSIBLE"


def sha256_hex(data: bytes) -> str:
    """Lowercase hex sha256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def parse_weather(status: int, body) -> dict:
    """Parse an Open-Meteo archive response into the observation. The
    record is usable only if the HTTP status is 200, the JSON parses, and
    the daily arrays hold a non-null sunshine duration for the claimed
    date. Radiation is recorded when present, in 0.0001 MJ/m^2 units
    (-10000 when the API omits it); it never decides usability. All values
    are integers: the observation crosses the consensus boundary, and
    GenLayer's calldata encoding has no float."""
    failed = {"status": int(status), "sunshine_seconds": 0,
              "radiation_mj_x10000": RADIATION_ABSENT, "data_ok": False}
    if status != 200:
        return failed
    try:
        if isinstance(body, bytes):
            text = body.decode("utf-8", "ignore")
        else:
            text = str(body)
        data = json.loads(text)
    except (ValueError, TypeError):
        return failed
    if not isinstance(data, dict):
        return failed
    daily = data.get("daily")
    if not isinstance(daily, dict):
        return failed
    sunshine = daily.get("sunshine_duration")
    if not isinstance(sunshine, list) or len(sunshine) < 1 or sunshine[0] is None:
        return failed
    try:
        sunshine_seconds = int(round(float(sunshine[0])))
    except (TypeError, ValueError):
        return failed
    radiation = daily.get("shortwave_radiation_sum")
    radiation_x10000 = RADIATION_ABSENT
    if isinstance(radiation, list) and len(radiation) >= 1 and radiation[0] is not None:
        try:
            radiation_x10000 = int(round(float(radiation[0]) * RADIATION_UNITS_PER_MJ))
        except (TypeError, ValueError):
            radiation_x10000 = RADIATION_ABSENT
    return {"status": int(status), "sunshine_seconds": sunshine_seconds,
            "radiation_mj_x10000": radiation_x10000, "data_ok": True}


def fetch_weather(url: str) -> dict:
    """Fetch one Open-Meteo archive day. Any failure (network, DNS,
    timeout) is the agreed observation {status: 0, ... , data_ok: False},
    never an exception: a failed fetch is an UNVERIFIABLE verdict, not
    a crash."""
    try:
        response = gl.nondet.web.get(url)
        status = int(response.status)
        return parse_weather(status, response.body)
    except Exception:
        return {"status": 0, "sunshine_seconds": 0,
                "radiation_mj_x10000": RADIATION_ABSENT, "data_ok": False}


def build_proposal(observation: dict) -> dict:
    """The one proposal that belongs to an observation: the observation
    itself, nothing chosen. Integers and a boolean only — no floats, which
    GenLayer's calldata encoding cannot carry."""
    return {
        "status": int(observation["status"]),
        "sunshine_seconds": int(observation["sunshine_seconds"]),
        "radiation_mj_x10000": int(observation["radiation_mj_x10000"]),
        "data_ok": bool(observation["data_ok"]),
    }


def clean_proposal(raw) -> dict:
    """Check the shape of a proposal and return a plain copy, or None if it
    is not exactly {status, sunshine_seconds, radiation_mj_x10000, data_ok}
    with a plausible status, a non-negative sunshine duration, a radiation
    value of -10000 or more (in 0.0001 MJ/m^2 units), and a real boolean
    (True is not 1). Floats are rejected: the observation is integers only."""
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) != {"status", "sunshine_seconds", "radiation_mj_x10000", "data_ok"}:
        return None
    status = raw["status"]
    if isinstance(status, bool) or not isinstance(status, int) or status < 0 or status > 999:
        return None
    sunshine = raw["sunshine_seconds"]
    if isinstance(sunshine, bool) or not isinstance(sunshine, int) or sunshine < 0 or sunshine > 86400:
        return None
    radiation = raw["radiation_mj_x10000"]
    if isinstance(radiation, bool) or not isinstance(radiation, int):
        return None
    if radiation < RADIATION_ABSENT or radiation > 1000000:
        return None
    if not isinstance(raw["data_ok"], bool):
        return None
    return {
        "status": int(status),
        "sunshine_seconds": int(sunshine),
        "radiation_mj_x10000": int(radiation),
        "data_ok": bool(raw["data_ok"]),
    }


def same_proposal(left, right) -> bool:
    """Exact equality of two proposals, key for key and type for type.
    Anything that cannot be written as JSON is unequal."""
    try:
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
    except (TypeError, ValueError):
        return False


def judge(leader, own_observation: dict) -> bool:
    """The validator's decision. `leader` is the leader's proposal,
    `own_observation` is what this validator fetched itself from the same
    URL. Accept only if the leader's proposal is exactly the observation
    my own fetch gives. A proposal that claims any other status, sunshine
    duration, radiation value or flag is rejected, and so is one that is
    malformed in any way."""
    lead = clean_proposal(leader)
    own = clean_proposal(own_observation)
    if lead is None or own is None:
        return False
    return same_proposal(lead, build_proposal(own))


def now_ts() -> int:
    """Transaction time as unix seconds (UTC). GenVM serves datetime.now()
    from the transaction's own datetime, so this is the same on every
    node; it is read only outside the non-deterministic block."""
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp())


class SolarProof(gl.Contract):
    owner: Address
    claim_count: u256
    claims: TreeMap[u256, str]
    verification_count: u256
    verifications: TreeMap[u256, str]

    def __init__(self):
        self.owner = gl.message.sender_address
        self.claim_count = u256(0)
        self.verification_count = u256(0)

    # ------------------------------------------------------------------
    # Internal helpers (deterministic)
    # ------------------------------------------------------------------
    def _addr_key(self, addr) -> str:
        # The same address can arrive as an SDK Address, raw bytes or a
        # "0x..." string; compare on the lowercase hex of the 20 raw bytes.
        if isinstance(addr, str):
            return Address(addr).as_bytes.hex()
        raw = addr.as_bytes if hasattr(addr, "as_bytes") else bytes(addr)
        return raw.hex()

    def _only_owner(self) -> None:
        if self._addr_key(gl.message.sender_address) != self._addr_key(self.owner):
            raise gl.vm.UserError("Only owner")

    def _claim(self, claim_id) -> dict:
        raw = self.claims.get(u256(claim_id), "")
        if raw == "":
            raise gl.vm.UserError("Claim not found")
        return json.loads(raw)

    # ------------------------------------------------------------------
    # Anyone: submit a claim, then verify it against real weather data
    # ------------------------------------------------------------------
    @gl.public.write
    def submit_claim(self, installation_id: str, date: str, claimed_wh: u256,
                     capacity_w: u256, latitude: str, longitude: str,
                     inverter_url: str = "") -> u256:
        """Submit one daily output claim. Anyone may call this: submission
        is only a claim. What proves anything is a later verification, which
        means validators fetched the Open-Meteo archive for the claim's
        place and date and agreed on the sunshine that day."""
        try:
            installation_id = validate_installation_id(installation_id)
            date = validate_date(date)
            claimed = validate_claimed_wh(claimed_wh)
            capacity = validate_capacity(capacity_w)
            latitude = validate_coord(latitude, "latitude", -90.0, 90.0)
            longitude = validate_coord(longitude, "longitude", -180.0, 180.0)
            inverter_url = validate_inverter_url(inverter_url)
        except ValueError as err:
            raise gl.vm.UserError(str(err))
        claim_id = int(self.claim_count) + 1
        claim = {
            "id": claim_id,
            "installation_id": installation_id,
            "date": date,
            "claimed_wh": claimed,
            "capacity_w": capacity,
            "latitude": latitude,
            "longitude": longitude,
            "inverter_url": inverter_url,
            "submitted_at": now_ts(),
        }
        self.claims[u256(claim_id)] = json.dumps(claim)
        self.claim_count = u256(claim_id)
        return u256(claim_id)

    @gl.public.write
    def verify(self, claim_id: u256) -> u256:
        """Fetch the Open-Meteo archive for the claim's place and date,
        reach consensus on the observation, and store the verdict computed
        from it. Returns the new verification id. Reverts only on a
        malformed proposal or an unknown claim; a fetch that fails on every
        side is stored as UNVERIFIABLE."""
        claim = self._claim(claim_id)
        url = build_openmeteo_url(claim["latitude"], claim["longitude"], claim["date"])

        def leader() -> dict:
            return build_proposal(fetch_weather(url))

        def validator(leader_result) -> bool:
            if not isinstance(leader_result, gl.vm.Return):
                return False
            try:
                own_observation = fetch_weather(url)
            except Exception:
                return False
            return judge(leader_result.calldata, own_observation)

        proposal = gl.vm.run_nondet_unsafe(leader, validator)

        # From here on everything is deterministic and identical on all nodes.
        # The verdict is NOT taken from the proposal: it is recomputed here
        # from the accepted observation, and the proposal must match it exactly.
        observation = clean_proposal(proposal)
        if observation is None:
            raise gl.vm.UserError("Verify failed, malformed proposal")
        if not same_proposal(proposal, build_proposal(observation)):
            raise gl.vm.UserError("Verify failed, malformed proposal")
        expected_wh = compute_expected_wh(int(claim["capacity_w"]),
                                          observation["sunshine_seconds"])
        max_wh = compute_max_wh(int(claim["capacity_w"]),
                                observation["sunshine_seconds"])
        verdict = compute_verdict(int(claim["claimed_wh"]), expected_wh, max_wh,
                                  observation["data_ok"])

        verification_id = int(self.verification_count) + 1
        record = {
            "id": verification_id,
            "claim_id": int(claim_id),
            "installation_id": claim["installation_id"],
            "date": claim["date"],
            "claimed_wh": int(claim["claimed_wh"]),
            "capacity_w": int(claim["capacity_w"]),
            "verdict": verdict,
            "expected_wh": expected_wh,
            "max_wh": max_wh,
            "status": observation["status"],
            "sunshine_seconds": observation["sunshine_seconds"],
            "radiation_mj_x10000": observation["radiation_mj_x10000"],
            "radiation_wh_m2": mj_to_wh(observation["radiation_mj_x10000"]),
            "data_ok": observation["data_ok"],
            "verified_at": now_ts(),
        }
        self.verifications[u256(verification_id)] = json.dumps(record)
        self.verification_count = u256(verification_id)
        return u256(verification_id)

    @gl.public.write
    def transfer_ownership(self, new_owner: Address) -> None:
        self._only_owner()
        self.owner = Address("0x" + self._addr_key(new_owner))

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    @gl.public.view
    def get_claim(self, claim_id: u256) -> str:
        """One claim as JSON. Reverts if the claim does not exist."""
        return json.dumps(self._claim(claim_id))

    @gl.public.view
    def get_claim_count(self) -> u256:
        return self.claim_count

    @gl.public.view
    def get_verification(self, verification_id: u256) -> str:
        """One verification record as JSON, including the observation its
        verdict was computed from (status, sunshine, radiation, data_ok)
        and the expected/max bounds."""
        raw = self.verifications.get(verification_id, "")
        if raw == "":
            raise gl.vm.UserError("Verification not found")
        return raw

    @gl.public.view
    def get_verification_count(self) -> u256:
        return self.verification_count

    @gl.public.view
    def list_verifications(self, limit: u256) -> str:
        """Up to `limit` most recent verification records (max 100),
        newest first, as JSON."""
        count = int(self.verification_count)
        wanted = min(int(limit), MAX_LIST, count)
        out = []
        for verification_id in range(count, count - wanted, -1):
            out.append(json.loads(self.verifications[u256(verification_id)]))
        return json.dumps(out)

    @gl.public.view
    def recompute_verdict(self, verification_id: u256) -> str:
        """Run compute_verdict() again on a stored verification's own
        observation and claim, and return the verdict that gives. It always
        equals the record's stored verdict; the view exists so a consumer
        or auditor can check that with one call instead of trusting it."""
        raw = self.verifications.get(verification_id, "")
        if raw == "":
            raise gl.vm.UserError("Verification not found")
        record = json.loads(raw)
        expected_wh = compute_expected_wh(int(record["capacity_w"]),
                                          int(record["sunshine_seconds"]))
        max_wh = compute_max_wh(int(record["capacity_w"]),
                                int(record["sunshine_seconds"]))
        return compute_verdict(int(record["claimed_wh"]), expected_wh, max_wh,
                               bool(record["data_ok"]))

    @gl.public.view
    def get_owner(self) -> str:
        return "0x" + self._addr_key(self.owner)
