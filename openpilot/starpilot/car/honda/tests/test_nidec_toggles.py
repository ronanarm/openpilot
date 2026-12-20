"""Honda Nidec cruise-smoothing toggles: startup can never be blocked, and each toggle reaches its consumer.

Regression: VehicleStartupPreferences._prepare_honda_nidec assigned an IntFlag to the capnp UInt32 CarParams.flags.
pycapnp only accepts an exact int, so card raised inside its pre-create hook on every Nidec startup, CarParams was
never published and modeld waited forever ("loading model").
"""
import itertools
import os
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from opendbc.car import gen_empty_fingerprint
from opendbc.car.honda import stock_aol
from opendbc.car.honda.carcontroller import NIDEC_BRAKE_HYST_ON, actuator_hysteresis
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, HondaFlags
from opendbc.car.structs import car
from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.prefix import OpenpilotPrefix
from openpilot.selfdrive.controls.lib.longitudinal_planner import NIDEC_OVERSPEED_DEADBAND, nidec_overspeed_deadband
from openpilot.starpilot.vehicle_preferences import VehicleStartupPreferences

NIDEC_CARS = tuple(c for c in CAR if c.config.flags & HondaFlags.NIDEC)
OTHER_HONDA = tuple(c for c in CAR if not c.config.flags & HondaFlags.NIDEC)
PREFERENCE_BITS = int(HondaFlags.NIDEC_NO_SMOOTH_CRUISE | HondaFlags.NIDEC_NO_BRAKE_HYST)
TOGGLES = tuple(itertools.product((True, False), repeat=2))
KEYS = ('NidecSmoothCruise', 'NidecBrakeHyst')


def params_for(identity):
  return CarInterface.get_params(identity, gen_empty_fingerprint(), [], False, False, False)


def expected_bits(smooth, hyst):
  return (0 if smooth else int(HondaFlags.NIDEC_NO_SMOOTH_CRUISE)) | (0 if hyst else int(HondaFlags.NIDEC_NO_BRAKE_HYST))


def test_nidec_fleet_is_covered():
  assert CAR.HONDA_ODYSSEY in NIDEC_CARS and len(NIDEC_CARS) >= 10
  assert OTHER_HONDA


def test_pycapnp_rejects_intflag_for_carparams_flags():
  # Documents the root cause: the old `cp.flags &= ~(HondaFlags...)` produced an IntFlag, which capnp refuses.
  cp = car.CarParams.new_message()
  cp.flags = int(HondaFlags.NIDEC)
  with pytest.raises(Exception, match="unsupported type"):
    cp.flags &= ~(HondaFlags.NIDEC_NO_SMOOTH_CRUISE | HondaFlags.NIDEC_NO_BRAKE_HYST)


@pytest.mark.parametrize('identity', NIDEC_CARS)
@pytest.mark.parametrize('smooth,hyst', TOGGLES)
def test_prepare_and_finalize_set_exact_int_bits(identity, smooth, hyst):
  cp = params_for(identity)
  base = int(cp.flags)
  assert not base & PREFERENCE_BITS
  preferences = VehicleStartupPreferences(nidec_smooth_cruise=smooth, nidec_brake_hyst=hyst)
  cp = preferences.prepare(cp)
  preferences.finalize(cp)
  assert type(cp.flags) is int
  assert int(cp.flags) == base | expected_bits(smooth, hyst)
  reader = messaging.log_from_bytes(cp.to_bytes(), car.CarParams)
  assert int(reader.flags) == base | expected_bits(smooth, hyst)


@pytest.mark.parametrize('identity', NIDEC_CARS[:3])
def test_prepare_clears_stale_bits_from_cached_params(identity):
  cp = params_for(identity)
  cp.flags = int(cp.flags) | PREFERENCE_BITS  # e.g. a CarParamsCache written while both toggles were off
  VehicleStartupPreferences().prepare(cp)
  assert not int(cp.flags) & PREFERENCE_BITS


@pytest.mark.parametrize('identity', OTHER_HONDA)
def test_non_nidec_honda_is_untouched(identity):
  cp = params_for(identity)
  base = int(cp.flags)
  preferences = VehicleStartupPreferences(nidec_smooth_cruise=False, nidec_brake_hyst=False)
  preferences.finalize(preferences.prepare(cp))
  assert int(cp.flags) == base


@pytest.mark.parametrize('identity', NIDEC_CARS)
@pytest.mark.parametrize('smooth,hyst', TOGGLES)
def test_toggles_never_change_stock_aol_qualification(identity, smooth, hyst):
  cp = params_for(identity)
  for experience in (0, 32):
    cp.alternativeExperience = experience
    stock = stock_aol.qualified(cp)
    marked = cp.as_reader().as_builder()
    marked.flags = int(marked.flags) | expected_bits(smooth, hyst)
    assert stock_aol.qualified(marked) == stock, (identity, experience)


def test_foreign_flag_bits_still_disqualify_stock_aol():
  cp = params_for(CAR.HONDA_ODYSSEY)
  assert stock_aol.qualified(cp)
  cp.flags = int(cp.flags) | (1 << 30)
  assert not stock_aol.qualified(cp)


def test_preference_bits_do_not_collide_with_existing_flags():
  others = 0
  for member in HondaFlags:
    if member not in (HondaFlags.NIDEC_NO_SMOOTH_CRUISE, HondaFlags.NIDEC_NO_BRAKE_HYST):
      others |= int(member)
  assert not others & PREFERENCE_BITS
  assert PREFERENCE_BITS < 2 ** 32  # CarParams.flags is UInt32


def write_saved(params, values):
  for key, value in zip(KEYS, values, strict=True):
    if value is not None:
      with open(params.get_param_path(key), 'wb') as f:
        f.write(value)


@pytest.mark.parametrize('saved,expected', (
  ((None, None), (True, True)),        # never toggled: both on
  ((b'1', b'1'), (True, True)),
  ((b'0', b'1'), (False, True)),
  ((b'1', b'0'), (True, False)),
  ((b'0', b'0'), (False, False)),
))
def test_read_saved_toggles(saved, expected):
  with OpenpilotPrefix():
    params = Params()
    write_saved(params, saved)
    preferences = VehicleStartupPreferences.read(params, enabled=True)
    assert (preferences.nidec_smooth_cruise, preferences.nidec_brake_hyst) == expected


def test_read_defaults_on_when_params_cannot_resolve_the_key():
  class StaleRegistry:
    """Real Params, except the Nidec keys cannot be resolved (a native registry without them)."""
    def __init__(self, real):
      self.real = real

    def get_param_path(self, key=""):
      if key in KEYS:
        raise RuntimeError("unknown key")
      return self.real.get_param_path(key)

    def __getattr__(self, name):
      return getattr(self.real, name)

  with OpenpilotPrefix():
    preferences = VehicleStartupPreferences.read(StaleRegistry(Params()), enabled=True)
    assert preferences.nidec_smooth_cruise and preferences.nidec_brake_hyst


def test_saved_toggles_survive_manager_start_migration(tmp_path):
  """manager archives saved keys the native registry does not know; registered Nidec keys must be kept."""
  from openpilot.starpilot.state_migration import prepare_manager_start, OPERATIONAL_KEYS

  assert set(KEYS) <= OPERATIONAL_KEYS
  params = Params(str(tmp_path / 'params'))
  storage = tmp_path / 'recovery'
  assert all(params.check_key(key) for key in KEYS), "params registry (libparams_c) is missing the Nidec keys"
  prepare_manager_start(params, storage, auto_migrate=True)  # first start initializes the namespace marker
  params.put_bool('NidecSmoothCruise', False, block=True)
  params.put_bool('NidecBrakeHyst', False, block=True)
  for _ in range(2):  # every later boot
    prepare_manager_start(params, storage, dry_run=True)
    prepare_manager_start(params, storage, auto_migrate=True)
    assert params.get('NidecSmoothCruise') is False and params.get('NidecBrakeHyst') is False
  preferences = VehicleStartupPreferences.read(params, enabled=True)
  assert not preferences.nidec_smooth_cruise and not preferences.nidec_brake_hyst


def test_stale_registry_archives_toggle_at_manager_start(tmp_path):
  """Documents the second on-car symptom: with a libparams_c.so that predates the keys, the toggle reverts at boot."""
  from openpilot.starpilot.state_migration import prepare_manager_start

  real = Params(str(tmp_path / 'params'))

  class StaleRegistry:
    def all_keys(self):
      return [k for k in real.all_keys() if k.decode() not in KEYS]

    def __getattr__(self, name):
      return getattr(real, name)

  storage = tmp_path / 'recovery'
  prepare_manager_start(StaleRegistry(), storage, auto_migrate=True)
  with open(real.get_param_path('NidecSmoothCruise'), 'wb') as f:
    f.write(b'0')
  prepare_manager_start(StaleRegistry(), storage, auto_migrate=True)
  assert not os.path.exists(real.get_param_path('NidecSmoothCruise'))
  assert VehicleStartupPreferences.read(real, enabled=True).nidec_smooth_cruise  # silently back on


@pytest.mark.parametrize('identity', (CAR.HONDA_ODYSSEY, CAR.HONDA_PILOT, CAR.HONDA_CIVIC, CAR.ACURA_ILX))
@pytest.mark.parametrize('saved', ((None, None), (b'0', b'0'), (b'1', b'0'), (b'0', b'1')))
def test_card_publishes_carparams_for_nidec(identity, saved):
  """End to end through card's real constructor and pre-create hook, up to params.put("CarParams")."""
  from openpilot.selfdrive.car.card import Car

  with OpenpilotPrefix(), patch.dict(os.environ, {'SIMULATION': '1'}):
    params = Params()
    params.put_bool('OpenpilotEnabledToggle', True, block=True)
    write_saved(params, saved)
    cp = params_for(identity)

    def discover(*args, pre_create_hook, **kwargs):
      return CarInterface(pre_create_hook(cp.as_reader().as_builder(), cp.carFingerprint, {}, []))

    with patch('openpilot.selfdrive.car.card.messaging.recv_one_retry', return_value=NS(can=[1])), \
         patch('openpilot.selfdrive.car.card.get_car', side_effect=discover):
      card = Car()
    published = params.get('CarParams')
    assert published is not None, "card did not publish CarParams; modeld would wait on it forever"
    reader = messaging.log_from_bytes(published, car.CarParams)
    smooth, hyst = (value != b'0' for value in saved)
    assert int(reader.flags) & PREFERENCE_BITS == expected_bits(smooth, hyst)
    assert int(card.CP.flags) == int(reader.flags)
    assert nidec_overspeed_deadband(reader) == (NIDEC_OVERSPEED_DEADBAND if smooth and reader.pcmCruise else 0.)


@pytest.mark.parametrize('identity', NIDEC_CARS)
def test_planner_deadband_follows_toggle(identity):
  cp = params_for(identity)
  on = nidec_overspeed_deadband(cp)
  assert on == (NIDEC_OVERSPEED_DEADBAND if cp.pcmCruise else 0.)
  cp.flags = int(cp.flags) | int(HondaFlags.NIDEC_NO_SMOOTH_CRUISE)
  assert nidec_overspeed_deadband(cp) == 0.


@pytest.mark.parametrize('identity', OTHER_HONDA[:5])
def test_planner_deadband_off_for_other_cars(identity):
  assert nidec_overspeed_deadband(params_for(identity)) == 0.


def test_brake_hysteresis_threshold():
  # a 0.03 request applies with the stock threshold but not with the Nidec one
  assert actuator_hysteresis(0.03, False, 0.0)[1]
  assert not actuator_hysteresis(0.03, False, 0.0, NIDEC_BRAKE_HYST_ON)[1]
  assert actuator_hysteresis(0.05, False, 0.0, NIDEC_BRAKE_HYST_ON)[1]


@pytest.mark.parametrize('hyst', (True, False))
def test_carcontroller_uses_toggle_threshold(hyst):
  cp = params_for(CAR.HONDA_ODYSSEY)
  VehicleStartupPreferences(nidec_brake_hyst=hyst).prepare(cp)
  seen = []
  import opendbc.car.honda.carcontroller as carcontroller
  real = carcontroller.actuator_hysteresis

  def spy(brake, braking, brake_steady, brake_hyst_on=0.02):
    seen.append(brake_hyst_on)
    return real(brake, braking, brake_steady, brake_hyst_on)

  ci = CarInterface(cp.as_reader())
  ci.update([(0, [])])  # populate CarState (camera HUD/brake mirrors) from an empty CAN frame, like card's first loop
  cc = car.CarControl.new_message()
  cc.enabled = cc.longActive = True
  cc.actuators.accel = -0.5
  with patch.object(carcontroller, 'actuator_hysteresis', side_effect=spy):
    for frame in range(4):
      ci.apply(cc.as_reader(), frame * 10_000_000)
  assert seen and set(seen) == {NIDEC_BRAKE_HYST_ON if hyst else 0.02}
