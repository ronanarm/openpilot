"""Nidec cruise-smoothing rows: toggling persists the exact bytes card reads, and a stale registry refuses edits."""
from dataclasses import replace
import tempfile
import unittest

from opendbc.car import gen_empty_fingerprint
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR
from openpilot.common.params import Params, UnknownKeyName
from openpilot.starpilot.ui.feature_settings_owner import FeatureSettingsOwner
from openpilot.starpilot.ui.feature_settings_state import row_change
from openpilot.starpilot.vehicle_preferences import VehicleStartupPreferences

KEYS = ('NidecSmoothCruise', 'NidecBrakeHyst')


class StaleRegistry:
  """Real Params whose native registry predates the Nidec keys (the prebuilt libparams_c.so failure)."""
  def __init__(self, real):
    self.real = real

  def check_key(self, key):
    if (key.decode() if isinstance(key, bytes) else key) in KEYS:
      raise UnknownKeyName(key)
    return self.real.check_key(key)

  def __getattr__(self, name):
    return getattr(self.real, name)


class NidecFeatureRowTests(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    self.params = Params(self.temp.name)
    self.cp = CarInterface.get_params(CAR.HONDA_ODYSSEY, gen_empty_fingerprint(), [], False, False, False)
    self.owner = self.make_owner(self.params)

  def make_owner(self, params):
    return FeatureSettingsOwner(params, lambda group: True, vehicle_fingerprint=lambda: str(self.cp.carFingerprint),
                                vehicle_params=lambda: self.cp)

  def rows(self, owner):
    state = owner.snapshot('vehicle', parked=True, system_long=True, lateral_context=True, metric=False)
    return {row.key: row for row in state.rows if row.key in KEYS}

  def test_rows_exist_default_on_and_toggle_round_trips_to_startup(self):
    rows = self.rows(self.owner)
    self.assertEqual(set(rows), set(KEYS))
    for key in KEYS:
      row = rows[key]
      self.assertTrue(row.available, row.reason)
      self.assertEqual(row.value, 'On')
      request = row_change(row, 1) or row_change(row, -1)
      self.assertIsNotNone(request)
      self.assertEqual(request.value, 'Off')
      self.assertTrue(self.owner.apply(replace(request, confirmation=True)))
      self.assertEqual(self.params.get(key), False)
      self.assertEqual(self.rows(self.owner)[key].value, 'Off')
    startup = VehicleStartupPreferences.read(self.params, enabled=True)
    self.assertFalse(startup.nidec_smooth_cruise)
    self.assertFalse(startup.nidec_brake_hyst)
    # and back on
    for key in KEYS:
      row = self.rows(self.owner)[key]
      request = row_change(row, 1) or row_change(row, -1)
      self.assertTrue(self.owner.apply(replace(request, confirmation=True)))
    startup = VehicleStartupPreferences.read(self.params, enabled=True)
    self.assertTrue(startup.nidec_smooth_cruise and startup.nidec_brake_hyst)

  def test_unconfirmed_change_is_refused(self):
    row = self.rows(self.owner)['NidecSmoothCruise']
    request = row_change(row, 1) or row_change(row, -1)
    self.assertFalse(self.owner.apply(replace(request, confirmation=False)))
    self.assertIsNone(self.params.get('NidecSmoothCruise'))

  def test_stale_registry_shows_rows_but_refuses_writes(self):
    owner = self.make_owner(StaleRegistry(self.params))
    rows = self.rows(owner)
    self.assertEqual(set(rows), set(KEYS))
    for key in KEYS:
      self.assertFalse(rows[key].available)
      self.assertIn('software build', rows[key].reason)
    # a request built against a current build still cannot write a key the running registry would archive
    current = self.rows(self.owner)['NidecBrakeHyst']
    request = replace(row_change(current, 1) or row_change(current, -1), confirmation=True)
    self.assertFalse(owner.apply(request))
    self.assertIsNone(self.params.get('NidecBrakeHyst'))

  def test_rows_hidden_for_non_nidec_honda(self):
    self.cp = CarInterface.get_params(CAR.HONDA_CIVIC_BOSCH, gen_empty_fingerprint(), [], False, False, False)
    self.assertEqual(self.rows(self.make_owner(self.params)), {})


if __name__ == '__main__':
  unittest.main()
