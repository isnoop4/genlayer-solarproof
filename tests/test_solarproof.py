"""Direct-mode tests for SolarProof (gltest, no server, no network).

Run:  python -m pytest tests/test_solarproof.py -v
Needs the `genlayer-test` package. Web calls are mocked by gltest's
VMContext; the contract runs on the real GenLayer Python SDK.

gltest quirk (same as in the Gen402 tests): VMContext.activate() evicts
the SDK modules when the block exits, so deploy AND exercise the contract
inside ONE `with vm.activate():` block per test.
"""
import json
from pathlib import Path

import pytest
from gltest.direct import VMContext, deploy_contract, create_test_addresses

CONTRACT = Path(__file__).resolve().parent.parent / "contracts" / "solarproof.py"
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


@pytest.fixture()
def env():
    vm = VMContext()
    owner, stranger = create_test_addresses(2)
    return vm, owner, stranger


def _deploy(vm, owner):
    vm.sender = owner
    return deploy_contract(CONTRACT, vm)


def _serve(vm, status=200, body=""):
    """Replace every web mock with one Open-Meteo answer."""
    vm.clear_mocks()
    vm.mock_web(r".*archive-api\.open-meteo\.com.*", {"status": status, "body": body})


def _claim(contract, date=DATE_JUNE, claimed=30000, capacity=CAPACITY):
    return contract.submit_claim(INSTALLATION, date, claimed, capacity, LAT, LON, "")


def test_submit_and_owner(env):
    vm, owner, stranger = env
    with vm.activate():
        contract = _deploy(vm, owner)
        assert contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, LAT, LON) == 1
        claim = json.loads(contract.get_claim(1))
        assert claim["installation_id"] == INSTALLATION
        assert claim["date"] == DATE_JUNE
        assert claim["claimed_wh"] == 30000
        assert claim["capacity_w"] == CAPACITY
        assert claim["latitude"] == LAT and claim["longitude"] == LON
        assert contract.get_claim_count() == 1
        assert contract.get_verification_count() == 0
        assert contract.get_owner() != "0x" + "00" * 20
        vm.sender = stranger
        with pytest.raises(Exception):
            contract.transfer_ownership(stranger)
        vm.sender = owner
        contract.transfer_ownership(stranger)
        with pytest.raises(Exception):
            contract.get_claim(99)


def test_verify_plausible_on_real_sdk(env):
    vm, owner, stranger = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_JUNE, 30000)
        _serve(vm, 200, JUNE_BODY)
        vm.sender = stranger                        # anyone may verify
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "PLAUSIBLE"
        assert record["status"] == 200
        assert record["sunshine_seconds"] == 42534
        assert record["radiation_mj_x10000"] == 192700
        assert record["radiation_wh_m2"] == 5353
        assert record["expected_wh"] == 44306
        assert record["max_wh"] == 59075
        assert record["data_ok"] is True
        assert contract.recompute_verdict(1) == "PLAUSIBLE"
        # the captured validator re-fetches with the same mocks and agrees
        assert vm.run_validator() is True


def test_verify_implausible_on_real_sdk(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_JAN, 50000)
        _serve(vm, 200, JAN_BODY)
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "IMPLAUSIBLE"
        assert record["expected_wh"] == 15983
        assert record["max_wh"] == 21311
        assert contract.recompute_verdict(1) == "IMPLAUSIBLE"
        assert vm.run_validator() is True


def test_verify_unverifiable_future_date(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_FUTURE, 30000)
        _serve(vm, 400, '{"error": true, "reason": "out of range"}')
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "UNVERIFIABLE"
        assert record["status"] == 400
        assert record["data_ok"] is False
        assert contract.recompute_verdict(1) == "UNVERIFIABLE"
        assert [r["id"] for r in json.loads(contract.list_verifications(10))] == [1]


def test_verify_too_efficient_is_implausible(env):
    """A claim above expected*1.1 but below the physical max is still
    IMPLAUSIBLE: too efficient to be credible."""
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_JUNE, 50000)   # expected*1.1 = 48737, max = 59075
        _serve(vm, 200, JUNE_BODY)
        assert contract.verify(1) == 1
        assert json.loads(contract.get_verification(1))["verdict"] == "IMPLAUSIBLE"


def test_validator_rejects_a_changed_record(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_JUNE, 30000)
        _serve(vm, 200, JUNE_BODY)
        contract.verify(1)
        # the record changed between the leader's fetch and the validator's
        changed = json.dumps({
            "latitude": 52.52, "longitude": 13.405,
            "daily": {"time": [DATE_JUNE], "sunshine_duration": [40000.0],
                      "shortwave_radiation_sum": [19.27]},
        })
        _serve(vm, 200, changed)
        assert vm.run_validator() is False
        # a validator that cannot reach the API at all does not vouch either
        vm.clear_mocks()
        assert vm.run_validator() is False


def test_validator_accepts_only_the_exact_observation(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        _claim(contract, DATE_JUNE, 30000)
        _serve(vm, 200, JUNE_BODY)
        contract.verify(1)
        exact = {"status": 200, "sunshine_seconds": 42534,
                 "radiation_mj_x10000": 192700, "data_ok": True}
        assert vm.run_validator(leader_result=dict(exact)) is True
        for tampered in (
            dict(exact, status=404),
            dict(exact, status=0),
            dict(exact, sunshine_seconds=42533),
            dict(exact, radiation_mj_x10000=192701),
            dict(exact, data_ok=False),
            dict(exact, extra="trust me"),
            {k: v for k, v in exact.items() if k != "radiation_mj_x10000"},
        ):
            assert vm.run_validator(leader_result=tampered) is False, tampered


def test_submit_validation(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, "15-06-2026", 30000, CAPACITY, LAT, LON)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, "2026-02-30", 30000, CAPACITY, LAT, LON)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, DATE_JUNE, 0, CAPACITY, LAT, LON)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, 0, LAT, LON)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, "91", LON)
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, LAT, "181")
        with pytest.raises(Exception):
            contract.submit_claim(INSTALLATION, DATE_JUNE, 30000, CAPACITY, LAT, LON,
                                  "http://insecure.example.com/data")
        assert contract.get_claim_count() == 0
        with pytest.raises(Exception):
            contract.verify(1)
