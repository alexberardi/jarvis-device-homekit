"""Behavioral tests for the HomeKit device protocol.

Mirrors the jarvis-device-hue test scaffold: load ``protocol.py`` via importlib
(repo root on sys.path so ``homekit_shared`` resolves), inject a fake
``HomekitClient`` and an in-memory storage backend, and drive the async API with
``asyncio.run``. No real HAP stack (aiohomekit) is needed.

    <node venv with jarvis_command_sdk>/bin/python -m pytest tests/ -q
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))  # so `homekit_shared` resolves

from jarvis_command_sdk import DiscoveredDevice, StorageBackend, set_backend  # noqa: E402

_PROTOCOL_PATH = _REPO_ROOT / "device_families" / "homekit" / "protocol.py"


def _load_protocol() -> Any:
    spec = importlib.util.spec_from_file_location("homekit_protocol_under_test", _PROTOCOL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hk_mod = _load_protocol()
HomekitProtocol = hk_mod.HomekitProtocol


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
def _uuid(short: str) -> str:
    """Build a full HAP characteristic/service UUID from its short hex id."""
    return f"{int(short, 16):08X}-0000-1000-8000-0026BB765291"


def _char(short: str, iid: int, value: Any, **extra: Any) -> dict[str, Any]:
    return {"iid": iid, "type": _uuid(short), "value": value, **extra}


# Thermostat accessory DB (full UUIDs, current values in °C).
THERMOSTAT_ACC = [
    {
        "aid": 1,
        "services": [
            {
                "iid": 8,
                "type": _uuid("4A"),  # Thermostat
                "characteristics": [
                    _char("11", 9, 21.0),   # CurrentTemperature
                    _char("35", 10, 20.0, minValue=10, maxValue=35, minStep=0.5),  # TargetTemperature
                    _char("33", 11, 1),     # TargetHeatingCoolingState (heat)
                    _char("F", 12, 1),      # CurrentHeatingCoolingState (heating)
                    _char("10", 13, 44),    # CurrentRelativeHumidity
                ],
            }
        ],
    }
]

SWITCH_ACC = [
    {"aid": 1, "services": [
        {"iid": 7, "type": _uuid("49"), "characteristics": [_char("25", 5, False)]}  # Switch / On
    ]}
]

LOCK_ACC = [
    {"aid": 1, "services": [
        {"iid": 6, "type": _uuid("45"), "characteristics": [  # LockMechanism
            _char("1D", 6, 1),   # LockCurrentState (secured)
            _char("1E", 7, 1),   # LockTargetState
        ]}
    ]}
]


class FakeHomekitClient:
    def __init__(self, discover_result: list[dict] | None = None, accessories: list | None = None,
                 pair_error: Exception | None = None) -> None:
        self._discover = discover_result or []
        self._pair_error = pair_error
        self._accessories = accessories or []
        self.writes: list[tuple[int, int, Any]] = []
        self.paired: dict | None = None
        self.removed: dict | None = None
        self.put_status: dict = {}  # put_characteristics' refusals, (aid, iid) -> {status, description}
        self.remove_error: Exception | None = None

    async def discover(self, timeout: float = 5.0) -> list[dict]:
        return self._discover

    async def remove_pairing(self, pairing_data: dict) -> None:
        if self.remove_error is not None:
            raise self.remove_error
        self.removed = pairing_data

    async def pair(self, hap_id: str, alias: str, code: str) -> dict:
        # Single-shot pairing (the whole handshake in one call).
        if self._pair_error is not None:
            raise self._pair_error
        self.paired = {"hap": hap_id, "alias": alias, "code": code}
        return {"AccessoryPairingID": "AA:BB:CC", "secret": "ltsk"}

    async def get_accessories(self, pairing_data: dict) -> list:
        return self._accessories

    async def put_characteristics(self, pairing_data: dict, writes: list) -> dict:
        self.writes.extend(writes)
        return dict(self.put_status)

    async def control(self, pairing_data: dict, build: Any) -> tuple:
        accessories = await self.get_accessories(pairing_data)
        writes = build(accessories)
        if not writes:
            return writes, {}
        return writes, await self.put_characteristics(pairing_data, writes)


class FakeBackend(StorageBackend):
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], dict] = {}
        self.secrets: dict[str, str] = {}

    def save(self, command_name, data_key, data, expires_at=None):
        self.data[(command_name, data_key)] = data

    def get(self, command_name, data_key):
        return self.data.get((command_name, data_key))

    def get_all(self, command_name):
        # As the node's backend: each record carries its key.
        return [{**v, "_data_key": k} for (c, k), v in self.data.items() if c == command_name]

    def delete(self, command_name, data_key):
        return self.data.pop((command_name, data_key), None) is not None

    def delete_all(self, command_name):
        keys = [k for k in self.data if k[0] == command_name]
        for k in keys:
            self.data.pop(k)
        return len(keys)

    def get_secret(self, key, scope, user_id=None):
        return self.secrets.get(key)

    def set_secret(self, key, value, scope, value_type="string", user_id=None):
        self.secrets[key] = value

    def delete_secret(self, key, scope, user_id=None):
        self.secrets.pop(key, None)


@pytest.fixture()
def backend() -> FakeBackend:
    be = FakeBackend()
    set_backend(be)
    return be


def _device(domain: str = "climate", entity_id: str = "bedroom", hap: str = "AA:BB:CC") -> DiscoveredDevice:
    return DiscoveredDevice(
        name="Bedroom", domain=domain, manufacturer="HomeKit",
        model="ecobee", protocol="homekit", entity_id=entity_id, cloud_id=hap,
    )


def _seed_pairing(backend: FakeBackend, entity_id: str = "bedroom") -> None:
    backend.save("homekit_device", f"pairing:{entity_id}", {"AccessoryPairingID": "AA:BB:CC"})


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def test_discover_maps_category_to_domain_and_stashes_hap_id(backend: FakeBackend) -> None:
    client = FakeHomekitClient(discover_result=[
        {"hap_id": "AA:BB:CC", "name": "Hallway", "model": "ecobee", "category": 9, "paired": False},
        {"hap_id": "DD:EE:FF", "name": "Lamp", "model": "Bulb", "category": 5, "paired": False},
        # Apple's HomeKit Accessory Simulator advertises a thermostat as category 1
        # (Other) — domain must fall back to the name/model keyword guess.
        {"hap_id": "11:22:33", "name": "Thermostat", "model": "Thermostat", "category": 1, "paired": False},
    ])
    devices = asyncio.run(HomekitProtocol(client=client).discover())
    by_name = {d.name: d for d in devices}
    assert by_name["Hallway"].domain == "climate"
    assert by_name["Hallway"].cloud_id == "AA:BB:CC"  # survives node record reconstruction
    assert by_name["Lamp"].domain == "light"
    assert by_name["Thermostat"].domain == "climate"  # category-1 → name fallback


def test_domain_from_name_keyword_fallback() -> None:
    from homekit_shared.characteristics import domain_from_name

    assert domain_from_name("Sim Thermostat") == "climate"
    assert domain_from_name("Front Door Lock") == "lock"
    assert domain_from_name("Desk Lamp") == "light"
    assert domain_from_name("Mystery Gadget") is None


def test_control_redetects_domain_when_stored_domain_wrong(backend: FakeBackend) -> None:
    # Device imported as "switch" (mis-categorized at discovery) but the paired
    # accessory is actually a thermostat — control must re-detect climate from the
    # accessory's services so set_temperature still works.
    _seed_pairing(backend, "bedroom")
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    result = asyncio.run(
        HomekitProtocol(client=client).control(
            _device("switch", "bedroom"), "set_temperature", {"temperature": 72}
        )
    )
    assert result.success
    assert client.writes == [(1, 10, 22.0)]


# --------------------------------------------------------------------------- #
# Pairing
# --------------------------------------------------------------------------- #
def test_pair_start_returns_input_request(backend: FakeBackend) -> None:
    client = FakeHomekitClient()
    result = asyncio.run(HomekitProtocol(client=client).control(_device(), "pair_start"))
    assert result.success
    assert result.input_required is not None
    assert result.input_required.follow_up_action == "pair_finish"
    assert result.input_required.type == "text"
    # pair_start does NO aiohomekit work (the handshake happens in pair_finish).
    assert client.paired is None


def test_pair_finish_does_full_pairing_and_persists(backend: FakeBackend) -> None:
    proto = HomekitProtocol(client=FakeHomekitClient())
    start = asyncio.run(proto.control(_device(), "pair_start"))
    session_id = start.input_required.session_id
    result = asyncio.run(proto.control(_device(), "pair_finish", {"session_id": session_id, "pin": "12345678"}))
    assert result.success
    # pair() called with the device's hap id + code reformatted to XXX-XX-XXX
    assert proto._client.paired["hap"] == "AA:BB:CC"
    assert proto._client.paired["code"] == "123-45-678"
    # pairing data persisted under the entity_id
    assert backend.get("homekit_device", "pairing:bedroom") == {"AccessoryPairingID": "AA:BB:CC", "secret": "ltsk"}


def test_pair_finish_with_expired_session_errors(backend: FakeBackend) -> None:
    result = asyncio.run(
        HomekitProtocol(client=FakeHomekitClient()).control(
            _device(), "pair_finish", {"session_id": "nope", "pin": "12345678"}
        )
    )
    assert not result.success
    assert "expired" in (result.error or "").lower()


# --------------------------------------------------------------------------- #
# Control — climate
# --------------------------------------------------------------------------- #
def test_set_temperature_fahrenheit_converts_to_celsius(backend: FakeBackend) -> None:
    _seed_pairing(backend)  # default unit = F
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    result = asyncio.run(client_control(client, "set_temperature", {"temperature": 72}))
    assert result.success
    # 72°F → 22.0°C, written to TargetTemperature (iid 10) on aid 1
    assert client.writes == [(1, 10, 22.0)]


def test_set_temperature_celsius_unit(backend: FakeBackend) -> None:
    backend.set_secret("HOMEKIT_TEMP_UNIT", "C", "integration")
    _seed_pairing(backend)
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    result = asyncio.run(client_control(client, "set_temperature", {"temperature": 21}))
    assert result.success
    assert client.writes == [(1, 10, 21.0)]


def test_set_mode_writes_target_heating_cooling_state(backend: FakeBackend) -> None:
    _seed_pairing(backend)
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    result = asyncio.run(client_control(client, "set_mode", {"mode": "cool"}))
    assert result.success
    assert client.writes == [(1, 11, 2)]  # cool == 2 on iid 11


def test_control_without_pairing_errors(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    result = asyncio.run(client_control(client, "set_temperature", {"temperature": 70}))
    assert not result.success
    assert "not paired" in (result.error or "").lower()


# --------------------------------------------------------------------------- #
# Control — switch / lock
# --------------------------------------------------------------------------- #
def test_switch_turn_on(backend: FakeBackend) -> None:
    _seed_pairing(backend, "outlet")
    client = FakeHomekitClient(accessories=SWITCH_ACC)
    result = asyncio.run(
        HomekitProtocol(client=client).control(_device("switch", "outlet"), "turn_on")
    )
    assert result.success
    assert client.writes == [(1, 5, True)]


def test_lock_lock(backend: FakeBackend) -> None:
    _seed_pairing(backend, "frontdoor")
    client = FakeHomekitClient(accessories=LOCK_ACC)
    result = asyncio.run(
        HomekitProtocol(client=client).control(_device("lock", "frontdoor"), "lock")
    )
    assert result.success
    assert client.writes == [(1, 7, 1)]  # LockTargetState iid 7 → secured(1)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def test_on_removed_unpairs_and_clears(backend: FakeBackend) -> None:
    _seed_pairing(backend, "bedroom")
    client = FakeHomekitClient()
    asyncio.run(HomekitProtocol(client=client).on_removed(_device("climate", "bedroom")))
    assert client.removed is not None  # HAP remove_pairing was called
    assert backend.get("homekit_device", "pairing:bedroom") is None  # forgot our side


def test_on_removed_without_pairing_is_noop(backend: FakeBackend) -> None:
    client = FakeHomekitClient()
    asyncio.run(HomekitProtocol(client=client).on_removed(_device("climate", "neverpaired")))
    assert client.removed is None


def test_get_state_unpaired_signals_needs_pairing(backend: FakeBackend) -> None:
    state = asyncio.run(
        HomekitProtocol(client=FakeHomekitClient()).get_state(device=_device())
    )
    assert state == {"needs_pairing": True, "state": "unpaired"}


def test_get_state_climate_converts_to_user_unit(backend: FakeBackend) -> None:
    _seed_pairing(backend)
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    state = asyncio.run(HomekitProtocol(client=client).get_state(device=_device()))
    assert state["current_temperature"] == 70   # 21.0°C → 70°F
    assert state["target_temperature"] == 68     # 20.0°C → 68°F
    assert state["mode"] == "heat"               # node climate normalizer reads `mode`
    assert state["hvac_action"] == "heating"
    assert state["humidity"] == 44
    assert "off" in state["available_modes"]


def test_get_state_real_handler_signature_detects_domain(backend: FakeBackend) -> None:
    # The node state-query path calls get_state(ip=, entity_id=, cloud_id=, mac_address=)
    # with NO device and NO domain — the protocol must detect the domain from the
    # accessory's services (Thermostat → climate).
    _seed_pairing(backend, "bedroom")
    client = FakeHomekitClient(accessories=THERMOSTAT_ACC)
    state = asyncio.run(
        HomekitProtocol(client=client).get_state(
            ip="", entity_id="bedroom", cloud_id="AA:BB:CC", mac_address=""
        )
    )
    assert state["current_temperature"] == 70
    assert state["mode"] == "heat"


def client_control(client: FakeHomekitClient, action: str, data: dict) -> Any:
    """Helper: run a climate control action against the bedroom device."""
    return HomekitProtocol(client=client).control(_device(), action, data)


# --------------------------------------------------------------------------- #
# Already paired elsewhere (issue #3: "Pairing failed: step bytearray(b'\\x02')")
# --------------------------------------------------------------------------- #
# aiohomekit's errors, by name: pair_finish maps the class (its message is only the stage).
class UnavailableError(Exception):
    pass


class AuthenticationError(Exception):
    pass


def _pair(proto: Any, device: DiscoveredDevice) -> Any:
    start = asyncio.run(proto.control(device, "pair_start"))
    return asyncio.run(proto.control(device, "pair_finish", {"session_id": start.input_required.session_id, "pin": "12345678"}))


@pytest.fixture(autouse=True)
def _forget_paired_elsewhere() -> None:
    hk_mod._PAIRED_ELSEWHERE.clear()


@pytest.mark.parametrize("error, says", [
    (UnavailableError(bytearray(b"\x02")), "already paired with another home"),
    (AuthenticationError("step 4"), "setup code didn't work"),
    (RuntimeError("socket closed"), "Pairing failed (RuntimeError: socket closed)"),
])
def test_pair_finish_says_why(backend: FakeBackend, error: Exception, says: str) -> None:
    result = _pair(HomekitProtocol(client=FakeHomekitClient(pair_error=error)), _device())
    assert not result.success
    assert says in result.error
    assert "bytearray" not in result.error
    assert backend.get("homekit_device", "pairing:bedroom") is None


def test_paired_elsewhere_is_refused_before_asking_for_a_code(backend: FakeBackend) -> None:
    hue = {"hap_id": "67:E4:76:B1:12:AA", "name": "Philips Hue HomeKit", "model": "BSB002", "category": 2, "paired": True}
    proto = HomekitProtocol(client=FakeHomekitClient(discover_result=[hue]))
    devices = asyncio.run(proto.discover())
    assert devices[0].extra["paired_elsewhere"] is True
    device = _device("switch", devices[0].entity_id, hue["hap_id"])

    # The app shows the reason instead of a Pair button…
    state = asyncio.run(proto.get_state(device=device))
    assert "needs_pairing" not in state and "already paired with another home" in state["error"]
    # …and pair_start (an old screen, a routine) refuses without prompting for a code.
    result = asyncio.run(proto.control(device, "pair_start"))
    assert not result.success and result.input_required is None
    assert "already paired with another home" in result.error

    # Removed from Apple Home: the next discovery brings Pair back.
    proto._client._discover = [{**hue, "paired": False}]
    asyncio.run(proto.discover())
    assert asyncio.run(proto.get_state(device=device)) == {"needs_pairing": True, "state": "unpaired"}
    assert asyncio.run(proto.control(device, "pair_start")).input_required is not None


def test_pair_start_looks_first_when_not_discovered_yet(backend: FakeBackend) -> None:
    # After a node restart nothing is known until an app scan; pair_start discovers itself.
    hue = {"hap_id": "AA:BB:CC", "name": "Bedroom", "model": "BSB002", "category": 2, "paired": True}
    result = asyncio.run(HomekitProtocol(client=FakeHomekitClient(discover_result=[hue])).control(_device(), "pair_start"))
    assert not result.success and result.input_required is None
    assert "already paired with another home" in result.error


def test_paired_here_is_not_paired_elsewhere(backend: FakeBackend) -> None:
    # Once Jarvis holds the pairing, the accessory advertises paired: that's us, not another home.
    _seed_pairing(backend, "bedroom")
    proto = HomekitProtocol(client=FakeHomekitClient(
        discover_result=[{"hap_id": "AA:BB:CC", "name": "Bedroom", "model": "ecobee", "category": 9, "paired": True}],
        accessories=THERMOSTAT_ACC))
    asyncio.run(proto.discover())
    assert "error" not in asyncio.run(proto.get_state(device=_device()))


# --------------------------------------------------------------------------- #
# Thermostat hardening
# --------------------------------------------------------------------------- #
def _thermo(mode: int = 1, heat: float | None = None, cool: float | None = None,
            valid: list[int] | None = None) -> list:
    """A thermostat in `mode`, range 10–35 °C, optionally with auto thresholds and valid-values."""
    extra = {"valid-values": valid} if valid is not None else {}
    chars = [
        _char("11", 9, 21.0),
        _char("35", 10, 20.0, minValue=10, maxValue=35, minStep=0.5),
        _char("33", 11, mode, **extra),
        _char("F", 12, 0),
    ]
    if heat is not None:
        chars.append(_char("12", 14, heat, minValue=0, maxValue=25, minStep=0.5))
    if cool is not None:
        chars.append(_char("D", 15, cool, minValue=10, maxValue=35, minStep=0.5))
    return [{"aid": 1, "services": [{"iid": 8, "type": _uuid("4A"), "characteristics": chars}]}]


def _control(client, backend, action, data, unit=None):
    if unit:
        backend.secrets["HOMEKIT_TEMP_UNIT"] = unit
    _seed_pairing(backend)
    return asyncio.run(HomekitProtocol(client=client).control(_device(), action, data))


def test_out_of_range_setpoint_is_refused_not_clamped(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=_thermo())
    r = _control(client, backend, "set_temperature", {"value": "70"}, unit="C")  # 70 °C
    assert not r.success and "outside" in r.error and "°C" in r.error
    r = _control(client, backend, "set_temperature", {"value": 21}, unit="F")  # meant °C, got °F
    assert not r.success and "outside" in r.error
    assert client.writes == []


def test_a_refused_write_is_a_failure(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=_thermo())
    client.put_status = {(1, 11): {"status": -70410, "description": "Invalid value"}}
    r = _control(client, backend, "set_mode", {"mode": "cool"})
    assert not r.success and "Invalid value" in r.error


def test_spoken_temperature_text_is_parsed(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=_thermo())
    assert _control(client, backend, "set_temperature", {"value": "70 degrees"}).success
    assert client.writes == [(1, 10, 21.0)]
    r = _control(client, backend, "set_temperature", {"value": "warmer"})
    assert not r.success and "number" in r.error


def test_auto_moves_the_threshold_band(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=_thermo(mode=3, heat=20.0, cool=24.0))
    assert _control(client, backend, "set_temperature", {"value": 22}, unit="C").success
    assert client.writes == [(1, 14, 20.0), (1, 15, 24.0)]  # centered on 22, width kept
    state = asyncio.run(HomekitProtocol(client=client).get_state(device=_device()))
    assert (state["target_temp_low"], state["target_temp_high"], state["target_temperature"]) == (20.0, 24.0, 22.0)


def test_modes_follow_the_thermostats_valid_values(backend: FakeBackend) -> None:
    client = FakeHomekitClient(accessories=_thermo(valid=[0, 1]))
    r = _control(client, backend, "set_mode", {"mode": "auto"})
    assert not r.success and "no auto mode" in r.error
    state = asyncio.run(HomekitProtocol(client=client).get_state(device=_device()))
    assert state["available_modes"] == ["off", "heat"]
    assert state["temperature_unit"] == "F"


def test_turn_on_a_thermostat_says_how(backend: FakeBackend) -> None:
    r = _control(FakeHomekitClient(accessories=_thermo()), backend, "turn_on", {})
    assert not r.success and "mode" in r.error


def test_unpair_failure_keeps_the_pairing(backend: FakeBackend) -> None:
    client = FakeHomekitClient()
    client.remove_error = ConnectionError("offline")
    _seed_pairing(backend)
    asyncio.run(HomekitProtocol(client=client).on_removed(_device()))
    assert backend.get("homekit_device", "pairing:bedroom") is not None


def test_pair_retry_after_a_late_success_is_success(backend: FakeBackend) -> None:
    class AlreadyPairedError(Exception):
        pass

    client = FakeHomekitClient(pair_error=AlreadyPairedError())
    proto = HomekitProtocol(client=client)
    _seed_pairing(backend)  # the earlier attempt finished after the app stopped waiting
    hk_mod._PAIRED_ELSEWHERE.pop("AA:BB:CC", None)
    hk_mod._PAIRED_ELSEWHERE["AA:BB:CC"] = False
    start = asyncio.run(proto.control(_device(), "pair_start", {}))
    sid = start.input_required.session_id
    r = asyncio.run(proto.control(_device(), "pair_finish", {"session_id": sid, "pin": "12345678"}))
    assert r.success


# --------------------------------------------------------------------------- #
# watch_states (SDK 0.32.0)
# --------------------------------------------------------------------------- #
import copy  # noqa: E402

from homekit_shared.homekit_client import HomekitClient  # noqa: E402


def _switch(on: bool) -> list:
    acc = copy.deepcopy(SWITCH_ACC)
    acc[0]["services"][0]["characteristics"][0]["value"] = on
    return acc


class WatchClient(FakeHomekitClient):
    """client.watch plays scripted batches, one per opening of the watch."""

    def __init__(self, plays: list) -> None:
        super().__init__()
        self.plays = iter(plays)
        self.opened: list[set] = []

    async def watch(self, pairings, tick=60.0):
        self.opened.append(set(pairings))
        for item in next(self.plays):
            if callable(item):
                item()
                continue
            yield item


def _watch(protocol, want: int) -> list:
    async def run():
        got = []
        gen = protocol.watch_states()
        async for entity_id in gen:
            got.append(entity_id)
            if len(got) == want:
                await gen.aclose()
        return got

    return asyncio.run(asyncio.wait_for(run(), 5))


def test_watch_yields_only_a_change_get_state_shows(backend: FakeBackend) -> None:
    _seed_pairing(backend, "lamp")
    client = WatchClient([[
        ("lamp", _switch(False)),
        ("lamp", _switch(False)),  # an event that changes nothing shown
        ("", None),
        ("lamp", _switch(True)),
    ]])
    p = HomekitProtocol(client=client)
    p._WATCH_RETRY_SECONDS = 0
    assert _watch(p, 2) == ["lamp", "lamp"]
    assert client.opened == [{"lamp"}]


def test_watch_reopens_for_a_new_pairing_and_an_unreachable_one(backend: FakeBackend) -> None:
    _seed_pairing(backend, "lamp")
    client = WatchClient([
        [("lamp", None), ("", None)],  # off: reopened after the delay
        [("lamp", _switch(False)), lambda: _seed_pairing(backend, "bedroom"), ("", None)],  # a new pairing
        [("bedroom", THERMOSTAT_ACC), ("lamp", _switch(False))],
    ])
    p = HomekitProtocol(client=client)
    p._WATCH_RETRY_SECONDS = 0
    assert _watch(p, 2) == ["lamp", "bedroom"]
    assert client.opened == [{"lamp"}, {"lamp"}, {"lamp", "bedroom"}]


class _FakePairing:
    def __init__(self, accessories, fail=False):
        self.accessories, self.fail = accessories, fail
        self.listeners, self.subscribed, self.closed = [], None, False

    async def list_accessories_and_characteristics(self):
        if self.fail:
            raise OSError("unreachable")
        return copy.deepcopy(self.accessories)

    async def subscribe(self, chars):
        self.subscribed = list(chars)

    def dispatcher_connect(self, cb):
        self.listeners.append(cb)

    async def close(self):
        self.closed = True


def test_client_watch_applies_events_and_rereads_after_a_reconnect(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    lamp = copy.deepcopy(SWITCH_ACC)
    lamp[0]["services"][0]["characteristics"][0]["perms"] = ["pr", "pw", "ev"]
    pairings = {"lamp": _FakePairing(lamp), "gone": _FakePairing([], fail=True)}

    class Controller:
        def load_pairing(self, alias, data):
            return pairings[data["k"]]

    @asynccontextmanager
    async def controller(self):
        yield Controller()

    monkeypatch.setattr(HomekitClient, "_controller", controller)

    async def run():
        got = []
        gen = HomekitClient().watch({"lamp": {"k": "lamp"}, "gone": {"k": "gone"}}, tick=0.01)
        async for key, accessories in gen:
            value = accessories[0]["services"][0]["characteristics"][0]["value"] if accessories else None
            got.append((key, value))
            if len(got) == 2:
                pairings["lamp"].listeners[0]({(1, 5): {"value": True}, (9, 9): {"value": 1}})
            if len(got) == 4:
                pairings["lamp"].accessories[0]["services"][0]["characteristics"][0]["value"] = "re-read"
                pairings["lamp"].listeners[0]({})  # aiohomekit's empty event on a reconnect
            if len(got) == 5:
                await gen.aclose()
        return got

    got = asyncio.run(asyncio.wait_for(run(), 5))
    assert got == [("lamp", False), ("gone", None), ("lamp", True), ("", None), ("lamp", "re-read")]
    assert pairings["lamp"].subscribed == [(1, 5)]
    assert pairings["lamp"].closed and pairings["gone"].closed
