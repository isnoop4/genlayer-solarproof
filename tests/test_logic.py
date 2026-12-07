"""Logic tests for SolarProof. Standard library only.

Run either way:
    python3 tests/test_logic.py
    python -m pytest tests/test_logic.py -v

These run the real contract source against tests/_stub_sdk.py, a small
stand-in for the GenLayer SDK. They check the contract's own logic. GenVM
behaviour is covered by tests/test_solarproof.py (gltest direct mode).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _stub_sdk  # noqa: E402

INSTALLATION = "berlin-rooftop-1"
LAT, LON = "52.52", "13.405"
CAPACITY = 5000
DATE_JUNE = "2026-06-15"
DATE_JAN = "2026-01-15"
DATE_FUTURE = "2027-06-15"
JUNE_BODY = json.dumps({
    "latitude": 52.52, "longitude": 13.405,
    "daily": {"time": [DATE_JUNE], "sunshine_duration": [42534.01],
              "shortwave_radiation_sum": [19.27]},
})
JAN_BODY = json.dumps({
    "latitude": 52.52, "longitude": 13.405,
    "daily": {"time": [DATE_JAN], "sunshine_duration": [15344.35],
              "shortwave_radiation_sum": [2.98]},
})
OWNER = _stub_sdk.Address(b"\x01" * 20)
STRANGER = _stub_sdk.Address(b"\x02" * 20)


def fresh():
    world = _stub_sdk.World()
    mod = _stub_sdk.load(world)
    world.sender = OWNER
    return world, mod, mod.SolarProof()


def submit(contract, date=DATE_JUNE, claimed=30000, capacity=CAPACITY,
           installation=INSTALLATION, lat=LAT, lon=LON, inverter=""):
    return contract.submit_claim(installation, date, claimed, capacity, lat, lon, inverter)


def raises(fn, fragment=""):
    try:
        fn()
    except Exception as err:  # the stub's UserError, or ValueError for pure helpers
        assert fragment in str(err), "expected %r in %r" % (fragment, str(err))
        return True
    raise AssertionError("expected an error containing %r" % fragment)


# ---------------------------------------------------------------- pure helpers
def test_validate_installation_id():
    _, mod, _ = fresh()
    v = mod.validate_installation_id
    assert v("berlin-rooftop-1") == "berlin-rooftop-1"
    assert v("  site_7 ") == "site_7"
    assert v("x" * 64) == "x" * 64
    raises(lambda: v(""), "1-64")
    raises(lambda: v("x" * 65), "1-64")
    raises(lambda: v("has space"), "printable")
    raises(lambda: v(None), "string")


def test_validate_date():
    _, mod, _ = fresh()
    v = mod.validate_date
    assert v("2026-06-15") == "2026-06-15"
    assert v("1940-01-01") == "1940-01-01"
    assert v("2024-02-29") == "2024-02-29"        # leap day is real
    for bad, frag in [
        ("", "YYYY-MM-DD"), ("15-06-2026", "YYYY-MM-DD"),
        ("2026/06/15", "YYYY-MM-DD"), ("2026-6-15", "YYYY-MM-DD"),
        ("2026-02-30", "real calendar"), ("2023-02-29", "real calendar"),
        ("2026-13-01", "real calendar"), ("2026-00-10", "real calendar"),
        ("1939-12-31", "1940-01-01"), ("2101-01-01", "2100-12-31"),
    ]:
        raises(lambda b=bad: v(b), frag)
    raises(lambda: v(None), "string")


def test_validate_capacity_and_claimed():
    _, mod, _ = fresh()
    assert mod.validate_capacity(1) == 1
    assert mod.validate_capacity(1000000) == 1000000
    assert mod.validate_claimed_wh(1) == 1
    assert mod.validate_claimed_wh(10000000) == 10000000
    for bad in (0, -5, 1000001):
        raises(lambda b=bad: mod.validate_capacity(b), "1..1000000")
    for bad in (0, -1, 10000001):
        raises(lambda b=bad: mod.validate_claimed_wh(b), "1..10000000")
    raises(lambda: mod.validate_capacity(True), "whole number")
    raises(lambda: mod.validate_claimed_wh("30000x"), "whole number")


def test_validate_coord():
    _, mod, _ = fresh()
    v = lambda t, name, lo, hi: mod.validate_coord(t, name, lo, hi)
    assert v("52.52", "latitude", -90.0, 90.0) == "52.52"
    assert v("-33.86", "latitude", -90.0, 90.0) == "-33.86"
    assert v("90", "latitude", -90.0, 90.0) == "90"
    assert v("-180", "longitude", -180.0, 180.0) == "-180"
    for bad, frag in [
        ("", "decimal"), ("abc", "decimal"), ("52.52.1", "decimal"),
        ("52,52", "decimal"), ("  ", "decimal"), (".5", "decimal"),
        ("5.", "decimal"), ("91", "between"), ("-91", "between"),
        ("181", "between"), ("-181", "between"),
    ]:
        raises(lambda b=bad: v(b, "latitude", -90.0, 90.0)
               if b not in ("181", "-181") else v(b, "longitude", -180.0, 180.0), frag)
    raises(lambda: v(None, "latitude", -90.0, 90.0), "string")


def test_validate_inverter_url():
    _, mod, _ = fresh()
    v = mod.validate_inverter_url
    assert v("") == ""
    assert v("https://inverter.example.com/api/daily/2026-06-15") == \
        "https://inverter.example.com/api/daily/2026-06-15"
    raises(lambda: v("http://insecure.example.com"), "https://")
    raises(lambda: v("https://example.com/a b"), "whitespace")
    raises(lambda: v("https://example.com/" + "x" * 512), "512")
    raises(lambda: v(None), "string")


def test_build_openmeteo_url():
    _, mod, _ = fresh()
    url = mod.build_openmeteo_url(LAT, LON, DATE_JUNE)
    assert url == ("https://archive-api.open-meteo.com/v1/archive"
                   "?latitude=52.52&longitude=13.405"
                   "&start_date=2026-06-15&end_date=2026-06-15"
                   "&daily=sunshine_duration,shortwave_radiation_sum&timezone=auto")
    raises(lambda: mod.build_openmeteo_url("91", LON, DATE_JUNE), "between")
    raises(lambda: mod.build_openmeteo_url(LAT, LON, "15-06-2026"), "YYYY-MM-DD")


def test_mj_to_wh_and_bounds():
    _, mod, _ = fresh()
    # radiation arrives in 0.0001 MJ/m^2 units: 19.27 MJ/m^2 -> 192700
    assert mod.mj_to_wh(192700) == 5353
    assert mod.mj_to_wh(29800) == 828
    assert mod.mj_to_wh(0) == 0
    assert mod.mj_to_wh(36000) == 1000
    assert mod.mj_to_wh(-10000) == -1          # absent stays absent
    assert mod.compute_expected_wh(5000, 42534) == 44306
    assert mod.compute_max_wh(5000, 42534) == 59075
    assert mod.compute_expected_wh(5000, 15344) == 15983
    assert mod.compute_max_wh(5000, 15344) == 21311
    assert mod.compute_expected_wh(5000, 0) == 0
    assert mod.compute_max_wh(5000, 0) == 0


def test_compute_verdict():
    _, mod, _ = fresh()
    c = mod.compute_verdict
    # June, 5 kW: expected 44306, max 59075, plausible up to 48736
    assert c(30000, 44306, 59075, True) == "PLAUSIBLE"
    assert c(48736, 44306, 59075, True) == "PLAUSIBLE"
    assert c(48737, 44306, 59075, True) == "IMPLAUSIBLE"   # above expected*1.1
    assert c(59075, 44306, 59075, True) == "IMPLAUSIBLE"   # at the max, still too efficient
    assert c(59076, 44306, 59075, True) == "IMPLAUSIBLE"   # above the max
    assert c(50000, 15983, 21311, True) == "IMPLAUSIBLE"  # January case
    assert c(30000, 44306, 59075, False) == "UNVERIFIABLE"  # no data wins
    assert c(999999, 44306, 59075, False) == "UNVERIFIABLE"


def test_parse_weather():
    _, mod, _ = fresh()
    p = mod.parse_weather
    june = p(200, JUNE_BODY)
    assert june == {"status": 200, "sunshine_seconds": 42534,
                    "radiation_mj_x10000": 192700, "data_ok": True}
    jan = p(200, JAN_BODY)
    assert jan == {"status": 200, "sunshine_seconds": 15344,
                   "radiation_mj_x10000": 29800, "data_ok": True}
    # bytes body parses the same
    assert p(200, JUNE_BODY.encode()) == june
    # non-200: future date, API error body
    assert p(400, '{"error": true}')["data_ok"] is False
    assert p(400, '{"error": true}')["status"] == 400
    assert p(500, "boom")["data_ok"] is False
    # malformed or incomplete payloads
    assert p(200, "not json")["data_ok"] is False
    assert p(200, '{"daily": {}}')["data_ok"] is False
    assert p(200, json.dumps({"daily": {"time": [DATE_JUNE],
                                        "sunshine_duration": [None]}}))["data_ok"] is False
    assert p(200, json.dumps({"daily": {"time": [DATE_JUNE],
                                        "sunshine_duration": []}}))["data_ok"] is False
    # radiation missing is fine; sunshine is what matters
    no_rad = p(200, json.dumps({"daily": {"time": [DATE_JUNE],
                                          "sunshine_duration": [3600.0]}}))
    assert no_rad["data_ok"] is True and no_rad["radiation_mj_x10000"] == -10000
    assert no_rad["sunshine_seconds"] == 3600


def test_build_and_clean_proposal():
    _, mod, _ = fresh()
    obs = {"status": 200, "sunshine_seconds": 42534, "radiation_mj_x10000": 192700, "data_ok": True}
    built = mod.build_proposal(obs)
    assert built == obs
    assert mod.build_proposal(obs) == built        # nothing in it is chosen
    assert mod.clean_proposal(dict(built)) == built
    failed = {"status": 0, "sunshine_seconds": 0, "radiation_mj_x10000": -10000, "data_ok": False}
    assert mod.clean_proposal(dict(failed)) == failed
    for bad in (
        None, "junk", [],
        dict(built, extra=0),
        {k: v for k, v in built.items() if k != "status"},
        dict(built, status=True),                  # True is not 1
        dict(built, status="200"),
        dict(built, status=-1),
        dict(built, status=1000),
        dict(built, sunshine_seconds=-1),
        dict(built, sunshine_seconds=86401),
        dict(built, sunshine_seconds=42534.5),
        dict(built, radiation_mj_x10000=-10001),
        dict(built, radiation_mj_x10000=1000001),
        dict(built, radiation_mj_x10000=19.27),    # a float is not an integer
        dict(built, radiation_mj_x10000="192700"),
        dict(built, data_ok=1),
        dict(built, data_ok="yes"),
    ):
        assert mod.clean_proposal(bad) is None, bad
    assert mod.same_proposal(built, dict(built)) is True
    assert mod.same_proposal(built, dict(built, status=404)) is False
    assert mod.same_proposal(built, dict(built, sunshine_seconds=42533)) is False
    assert mod.same_proposal(built, dict(built, radiation_mj_x10000=192701)) is False
    assert mod.same_proposal(built, dict(built, data_ok=False)) is False
    assert mod.same_proposal(built, "junk") is False


def test_judge_accepts_only_the_exact_observation():
    _, mod, _ = fresh()
    own = {"status": 200, "sunshine_seconds": 42534, "radiation_mj_x10000": 192700, "data_ok": True}
    j = lambda leader: mod.judge(leader, own)
    assert j(dict(own)) is True
    assert j(dict(own, status=404)) is False
    assert j(dict(own, status=0)) is False
    assert j(dict(own, sunshine_seconds=42533)) is False
    assert j(dict(own, radiation_mj_x10000=192701)) is False
    assert j(dict(own, data_ok=False)) is False
    assert j(dict(own, extra=0)) is False
    assert j(dict(own, status="200")) is False
    assert j("not a dict") is False
    assert j(None) is False
    assert mod.judge(dict(own), {"status": 200}) is False
    failed = {"status": 0, "sunshine_seconds": 0, "radiation_mj_x10000": -10000, "data_ok": False}
    assert mod.judge(dict(failed), dict(failed)) is True
    assert mod.judge(dict(failed), dict(own)) is False
    assert mod.judge(dict(own), dict(failed)) is False


# ---------------------------------------------------------------- contract flow
def test_submit_and_views():
    world, mod, contract = fresh()
    submit(contract)
    claim = json.loads(contract.get_claim(1))
    assert claim["installation_id"] == INSTALLATION
    assert claim["date"] == DATE_JUNE
    assert claim["claimed_wh"] == 30000
    assert claim["capacity_w"] == CAPACITY
    assert claim["latitude"] == LAT and claim["longitude"] == LON
    assert claim["inverter_url"] == ""
    assert isinstance(claim["submitted_at"], int)
    assert contract.get_claim_count() == 1
    assert contract.get_verification_count() == 0
    assert json.loads(contract.list_verifications(10)) == []
    assert contract.get_owner() == "0x" + "01" * 20
    raises(lambda: contract.get_claim(2), "not found")
    raises(lambda: contract.get_verification(1), "not found")
    raises(lambda: contract.recompute_verdict(1), "not found")
    # a second claim gets id 2
    assert submit(contract, date=DATE_JAN, claimed=50000) == 2
    assert contract.get_claim_count() == 2


def test_submit_validation():
    _, mod, contract = fresh()
    raises(lambda: contract.submit_claim(INSTALLATION, "15-06-2026", 30000, CAPACITY, LAT, LON), "YYYY-MM-DD")
    raises(lambda: contract.submit_claim(INSTALLATION, DATE_JUNE, 0, CAPACITY, LAT, LON), "1..10000000")
    raises(lambda: contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, 0, LAT, LON), "1..1000000")
    raises(lambda: contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, "91", LON), "between")
    raises(lambda: contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, LAT, "181"), "between")
    raises(lambda: contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, LAT, LON,
                                         "http://x.example.com"), "https://")
    assert contract.get_claim_count() == 0


def test_verify_plausible():
    world, mod, contract = fresh()
    submit(contract)
    mod.now_ts = lambda: 1000
    world.mock("archive-api.open-meteo.com", 200, JUNE_BODY)
    world.sender = STRANGER                        # anyone may verify
    assert contract.verify(1) == 1
    record = json.loads(contract.get_verification(1))
    assert record == {
        "id": 1, "claim_id": 1, "installation_id": INSTALLATION, "date": DATE_JUNE,
        "claimed_wh": 30000, "capacity_w": CAPACITY, "verdict": "PLAUSIBLE",
        "expected_wh": 44306, "max_wh": 59075, "status": 200,
        "sunshine_seconds": 42534, "radiation_mj_x10000": 192700, "radiation_wh_m2": 5353,
        "data_ok": True, "verified_at": 1000,
    }
    assert contract.get_verification_count() == 1
    assert contract.recompute_verdict(1) == "PLAUSIBLE"
    assert world.run_validator() is True           # same record, same answer
    assert json.loads(contract.list_verifications(10))[0]["id"] == 1


def test_verify_implausible_and_unverifiable():
    world, mod, contract = fresh()
    submit(contract, date=DATE_JAN, claimed=50000)
    world.mock("archive-api.open-meteo.com", 200, JAN_BODY)
    assert contract.verify(1) == 1
    record = json.loads(contract.get_verification(1))
    assert record["verdict"] == "IMPLAUSIBLE"
    assert record["expected_wh"] == 15983 and record["max_wh"] == 21311
    assert record["radiation_wh_m2"] == 828
    assert contract.recompute_verdict(1) == "IMPLAUSIBLE"
    # a future date: the API answers 400, so the claim is UNVERIFIABLE
    submit(contract, date=DATE_FUTURE, claimed=30000)
    world.mock("archive-api.open-meteo.com", 400, '{"error": true}')
    assert contract.verify(2) == 2
    record = json.loads(contract.get_verification(2))
    assert record["verdict"] == "UNVERIFIABLE" and record["status"] == 400
    assert record["data_ok"] is False
    assert contract.recompute_verdict(2) == "UNVERIFIABLE"
    # a failed fetch is also UNVERIFIABLE, with status 0
    submit(contract, date=DATE_JUNE, claimed=30000)
    world.fail("archive-api.open-meteo.com")
    assert contract.verify(3) == 3
    record = json.loads(contract.get_verification(3))
    assert record["verdict"] == "UNVERIFIABLE" and record["status"] == 0
    assert record["data_ok"] is False
    assert [r["id"] for r in json.loads(contract.list_verifications(10))] == [3, 2, 1]
    assert [r["id"] for r in json.loads(contract.list_verifications(2))] == [3, 2]
    assert json.loads(contract.list_verifications(0)) == []


def test_verify_unknown_claim():
    world, mod, contract = fresh()
    world.mock("archive-api.open-meteo.com", 200, JUNE_BODY)
    raises(lambda: contract.verify(1), "not found")
    assert contract.get_verification_count() == 0


def test_stored_verdict_is_recomputed_from_the_observation():
    """The stored verdict is a function of the accepted observation and
    the claim, and nothing else: same observation, same verdict, and a
    proposal that claims any other observation never reaches storage."""
    world, mod, contract = fresh()
    submit(contract)
    mod.now_ts = lambda: 1000
    world.mock("archive-api.open-meteo.com", 200, JUNE_BODY)
    assert contract.verify(1) == 1
    record = json.loads(contract.get_verification(1))
    assert record["verdict"] == "PLAUSIBLE"
    assert mod.compute_verdict(record["claimed_wh"], record["expected_wh"],
                               record["max_wh"], record["data_ok"]) == record["verdict"]
    assert contract.recompute_verdict(1) == record["verdict"]

    # a second, independent contract fed the same record stores the same record
    world2, mod2, contract2 = fresh()
    submit(contract2)
    mod2.now_ts = lambda: 1000
    world2.mock("archive-api.open-meteo.com", 200, JUNE_BODY)
    contract2.verify(1)
    assert contract2.get_verification(1) == contract.get_verification(1)

    # whatever a leader result claims, only the verdict recomputed from it
    # can be stored — and no validator accepts an observation that is not
    # its own fetch. (In the stub, run_nondet_unsafe returns the leader's
    # result without running consensus, so a well-formed observation that
    # differs from the real record still reaches storage here; on-chain the
    # validators reject it first and the transaction fails. What the stub
    # does prove is the second layer: the stored verdict is always the
    # recompute of the stored observation, never the leader's word.)
    exact = world.captured[-1][0]
    assert exact == mod.build_proposal(mod.fetch_weather(
        mod.build_openmeteo_url(LAT, LON, DATE_JUNE)))
    well_formed = [
        (dict(exact, status=404, data_ok=False), "UNVERIFIABLE"),
        (dict(exact, status=0, sunshine_seconds=0, radiation_mj_x10000=-10000, data_ok=False), "UNVERIFIABLE"),
        (dict(exact, sunshine_seconds=1000), "IMPLAUSIBLE"),   # tiny sunshine, same claim
        (dict(exact, sunshine_seconds=86400), "PLAUSIBLE"),    # a full sunny day
    ]
    for bad, expected_verdict in well_formed:
        world.forced = bad
        new_id = contract.verify(1)
        stored = json.loads(contract.get_verification(new_id))
        assert stored["verdict"] == expected_verdict
        assert stored["verdict"] == mod.compute_verdict(
            stored["claimed_wh"], stored["expected_wh"], stored["max_wh"], stored["data_ok"])
        assert contract.recompute_verdict(new_id) == expected_verdict
        assert world.run_validator() is False      # no validator accepts it
    world.forced = None
    count_after_well_formed = contract.get_verification_count()
    malformed = [
        dict(exact, extra="trust me"),
        {k: v for k, v in exact.items() if k != "radiation_mj_x10000"},
        dict(exact, status="200"),
        "junk",
    ]
    for bad in malformed:
        world.forced = bad
        raises(lambda: contract.verify(1), "malformed proposal")
        assert world.run_validator() is False      # and no validator accepts it
        assert contract.get_verification_count() == count_after_well_formed
        assert json.loads(contract.get_verification(1)) == record
    world.forced = None


def test_validator_rejects_a_changed_record():
    world, mod, contract = fresh()
    submit(contract)
    world.mock("archive-api.open-meteo.com", 200, JUNE_BODY)
    contract.verify(1)
    # the record changed between the leader's fetch and the validator's: the
    # validator's own fetch gives different sunshine, so it does not vouch
    world.mock("archive-api.open-meteo.com", 200, json.dumps({
        "daily": {"time": [DATE_JUNE], "sunshine_duration": [40000.0],
                  "shortwave_radiation_sum": [19.27]}}))
    assert world.run_validator() is False
    # a validator that cannot reach the API at all does not vouch either
    world.fail("archive-api.open-meteo.com")
    assert world.run_validator() is False


def test_owner_controls():
    world, mod, contract = fresh()
    submit(contract)
    world.sender = STRANGER
    raises(lambda: contract.transfer_ownership(STRANGER), "Only owner")
    world.sender = OWNER
    contract.transfer_ownership(STRANGER)
    assert contract.get_owner() == "0x" + "02" * 20
    raises(lambda: contract.transfer_ownership(OWNER), "Only owner")
    world.sender = STRANGER
    contract.transfer_ownership(OWNER)


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception as err:
            failed += 1
            print("FAIL", name, "-", type(err).__name__, err)
    print("%d passed, %d failed" % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
