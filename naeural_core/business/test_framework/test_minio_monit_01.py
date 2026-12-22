"""Regression tests for the MinIO admin request budget and usage contract."""
import json
import unittest
from unittest.mock import patch

import urllib3
from minio.minioadmin import MinioAdmin

from naeural_core.business.default.admin import minio_monit_01 as monitor
from naeural_core.data_structures import GeneralPayload


class _Reporter(monitor.MinioMonit01Plugin):
  """Use the actual plugin and alerter without starting a node or contacting a store."""

  is_supervisor_node = True
  os_environ = None
  ee_id = 'super-0'
  _signature = 'MINIO_MONIT_01'

  def __init__(self):
    for key, value in self.CONFIG.items():
      setattr(self, 'cfg_' + key.lower(), value)
    self.cfg_alert_lower_confirmation_time = 0
    self.cache = {}
    self.os_environ = {
      'EE_MINIO_MONITOR_REPORTER': self.ee_id,
      'EE_MINIO_MONITOR_ENDPOINT': 'storage.invalid',
      'EE_MINIO_MONITOR_ACCESS_KEY': 'test-only',
      'EE_MINIO_MONITOR_SECRET_KEY': 'test-only-secret',
    }
    self._create_alert_state_machine()
    self.on_init()

  def time(self):
    return 1735689700

  def P(self, *args, **kwargs):
    pass

  def cacheapi_save_json(self, obj):
    self.cache = obj

  def cacheapi_load_json(self, default):
    return self.cache or default

  def _create_payload(self, **fields):
    """Apply the same field precedence as GeneralPayload after sampling the alerter."""
    return {**self.alerter_status_dict(), **fields}


class TestMinioMonitor(unittest.TestCase):
  """Use a deterministic clock and intercept the transport below SDK signing."""

  def setUp(self):
    clock = patch.object(monitor, 'monotonic', return_value=0)
    http = patch.object(urllib3.PoolManager, 'urlopen')
    self.clock = clock.start()
    self.addCleanup(clock.stop)
    self.http = http.start()
    self.addCleanup(http.stop)
    self.node = _Reporter()
    self.data = {
      'lastUpdate': '2025-01-01T00:00:00.123456789Z',
      'objectsTotalSize': 2**30, 'objectsCount': 3500000, 'bucketsCount': 1,
      'bucketsUsageInfo': {'images': {'size': 2**30, 'objectsCount': 3500000}},
    }
    self.clock.return_value = 300

  def poll(self, status=200):
    """Advance exactly one interval after each attempt."""
    self.http.return_value = urllib3.HTTPResponse(status=status, body=json.dumps(self.data).encode())
    result = self.node._process()
    self.clock.return_value += 300
    return result

  def test_selection_and_restart(self):
    env = self.node.os_environ
    for reporter in ('', 'super-1'):
      env['EE_MINIO_MONITOR_REPORTER'] = reporter
      self.assertIsNone(self.node._process())
    env['EE_MINIO_MONITOR_REPORTER'] = self.node.ee_id
    self.node.is_supervisor_node = False
    self.assertIsNone(self.node._process())
    self.node.is_supervisor_node = True
    self.node.on_init()
    self.clock.return_value += 299.99
    self.assertIsNone(self.node._process())
    self.clock.return_value += 1
    env['EE_MINIO_ACCESS_KEY'] = env['EE_MINIO_MONITOR_ACCESS_KEY']
    self.assertFalse(self.poll()['minio_usage_valid'])
    del env['EE_MINIO_MONITOR_SECRET_KEY']
    self.assertFalse(self.poll()['minio_usage_valid'])
    self.http.assert_not_called()

  def test_unsupported_sdk(self):
    with patch.object(MinioAdmin, 'get_data_usage_info', None, create=True):
      self.assertFalse(self.poll()['minio_usage_valid'])
    self.http.assert_not_called()

  @unittest.skipUnless(hasattr(MinioAdmin, 'get_data_usage_info'), 'SDK lacks usage API')
  def test_one_request_even_after_errors(self):
    self.node.cfg_max_server_quota = 1  # alone must not enable legacy quotas
    self.node.cfg_min_time_between_payloads = 0
    self.clock.return_value = 299.99
    self.assertIsNone(self.node._process())
    self.clock.return_value = 300
    for i, status in enumerate((403, 307, 503, 206, 200), 1):
      result = self.poll(status)
      self.assertEqual(result['minio_usage_valid'], status == 200)
      self.assertEqual(self.http.call_count, i)
      args, kwargs = self.http.call_args
      self.assertEqual(args, ('GET', 'https://storage.invalid/minio/admin/v3/datausageinfo'))
      self.assertFalse(kwargs['redirect'])
      self.assertFalse(kwargs['retries'])
      self.clock.return_value -= .01
      self.assertIsNone(self.node._process())
      self.clock.return_value += .01
    self.assertEqual(result['server_size'], 2**30)
    self.assertEqual(result['buckets']['images'], {
      'size': 2**30, 'objects': 3500000, 'size_h': '1.00 GB', 'minio_errors': 0,
    })
    self.assertEqual(result['minio_measurement_time'], self.data['lastUpdate'])
    self.assertEqual(result['minio_poll_time'], self.node.time())
    self.assertFalse(result['is_alert'])

  @unittest.skipUnless(hasattr(MinioAdmin, 'get_data_usage_info'), 'SDK lacks usage API')
  def test_manual_takeover_and_timeout(self):
    standby = _Reporter()
    standby.ee_id = 'super-1'
    self.clock.return_value = 600
    self.assertIsNone(standby._process())
    self.http.side_effect = TimeoutError('private response body')
    result = self.node._process()
    self.assertNotIn('private response body', str(result))
    self.assertFalse(result['minio_usage_valid'])
    self.node.os_environ['EE_MINIO_MONITOR_REPORTER'] = standby.ee_id
    standby.os_environ = self.node.os_environ
    self.clock.return_value = 900
    self.assertIsNone(self.node._process())
    self.assertFalse(standby._process()['minio_usage_valid'])
    self.assertEqual(self.http.call_count, 2)

  @unittest.skipUnless(hasattr(MinioAdmin, 'get_data_usage_info'), 'SDK lacks usage API')
  def test_restart_rejects_an_older_but_fresh_snapshot(self):
    self.assertTrue(self.poll()['minio_usage_valid'])
    old = self.node
    self.node = _Reporter()
    self.node.cache = old.cache
    self.node.cfg_max_server_quota = 1
    self.node.cfg_minio_quota_alerts = True
    self.data['lastUpdate'] = '2024-12-31T23:00:00Z'
    self.clock.return_value += 300
    result = self.poll()
    self.assertFalse(result['minio_usage_valid'])
    self.assertNotIn('server_size', result)
    self.assertNotIn('buckets', result)
    self.assertFalse(result['is_alert'] or result['is_alert_status_changed'])
    self.assertEqual(self.node.cache, old.cache)

  def assert_quiet_lifecycle(self):
    """Check both payload fields and the real pre-field notification staging path."""
    for action in ('pause', 'resume'):
      fields = self.node._create_payload(status=action)
      self.assertFalse(any(fields[k] for k in (
        'is_alert_status_changed', 'is_new_raise', 'is_new_lower', 'is_alert_new_raise', 'is_alert_new_lower',
      )))
      payload = GeneralPayload.__new__(GeneralPayload)
      payload.owner = self.node
      self.assertIsNone(payload._build_notification_transition_message())

  @unittest.skipUnless(hasattr(MinioAdmin, 'get_data_usage_info'), 'SDK lacks usage API')
  def test_invalid_usage_never_replaces_totals_or_repeats_a_transition(self):
    self.node.cfg_max_server_quota = 1
    self.node.cfg_minio_quota_alerts = True
    self.assertTrue(self.poll()['is_new_raise'])
    self.assert_quiet_lifecycle()
    self.assertFalse(self.poll(403)['minio_usage_valid'])
    self.assert_quiet_lifecycle()
    valid = self.data
    for change in (
      {'objectsTotalSize': 0}, {'objectsCount': 1}, {'bucketsCount': True},
      {'bucketsUsageInfo': {}}, {'bucketsUsageInfo': {'images': {'size': -1}}},
      {'lastUpdate': '2025-01-01T00:00:00.123456788Z'},
      {'lastUpdate': '2025-01-01T00:02:00Z'}, {'lastUpdate': 'invalid'},
    ):
      self.data = {**valid, **change}
      result = self.poll()
      self.assertFalse(result['minio_usage_valid'])
      self.assertEqual(result['minio_errors_during_analisys'], 1)
      self.assertNotIn('server_size', result)
      self.assertNotIn('buckets', result)
      self.assertTrue(result['is_alert'])
      self.assertFalse(any(result[k] for k in ('is_new_raise', 'is_new_lower', 'is_alert_status_changed')))
    self.data = valid
    self.assertTrue(self.poll()['minio_usage_valid'])
    self.node.cfg_minio_max_age_seconds = 60
    expired = self.poll()
    self.assertFalse(expired['minio_usage_valid'])
    self.assertEqual(expired['minio_measurement_time'], valid['lastUpdate'])
    self.data = dict(lastUpdate='2025-01-01T00:01:00Z', bucketsCount=0,
                     bucketsUsageInfo={}, objectsTotalSize=0, objectsCount=0)
    result = self.poll()
    self.assertEqual(result['buckets'], {})
    self.assertEqual(result['server_size'], 0)
    self.assertTrue(result['is_new_lower'])
    self.assert_quiet_lifecycle()
