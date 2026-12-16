from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from naeural_core import constants as ct
from naeural_core.business.test_framework.test_comm_publish_size import _make_comm
from naeural_core.comm.communication_manager import CommunicationManager


MARKER = 'synthetic-private-log-marker'
FIRST_TIME = '2026-12-16 09:00:01'
SECOND_TIME = '2026-12-16 09:00:02'


class TestMqttOperatorLogs(TestCase):

  def test_generic_receive_reports_bounded_reasons_and_preserves_drain(self):
    comm, _, lines = _make_comm()
    comm._recv_channel_name = 'CONFIG_CHANNEL'
    comm._controller = SimpleNamespace(record_receive_processed=Mock())
    comm.add_incoming = Mock()
    first = '{"EE_HASH": "' + MARKER + '"}'
    second = '{"EE_HASH": "next"}'
    # A rejected entry stops this drain, leaving the following message queued.
    self.assertEqual(comm.get_messages(), [])
    self.assertEqual(lines, [])
    comm._recv_buff.extend([MARKER, first, 'null', first, second])
    with patch('naeural_core.comm.base.base_comm_thread.perf_counter', return_value=10):
      self.assertEqual(comm.get_messages(), [])
      self.assertEqual(comm.get_messages(), [{ct.PAYLOAD_DATA.EE_HASH: MARKER}])
      self.assertEqual(comm.get_messages(), [])
      self.assertEqual(comm.get_messages(), [{ct.PAYLOAD_DATA.EE_HASH: 'next'}])
      # Bursts of repeated malformed JSON and other rejections stay quiet.
      for raw in [MARKER, '[]', first] * 100:
        comm._recv_buff.append(raw)
        self.assertIsNone(comm.get_message())
    self.assertEqual(len(lines), 3)
    self.assertEqual(comm.add_incoming.call_count, 305)
    self.assertEqual(comm._controller.record_receive_processed.call_count, 2)
    for reason in ('invalid JSON', 'non-object envelope', 'duplicate'):
      self.assertTrue(any(reason in text for text, _ in lines))
    with patch('naeural_core.comm.base.base_comm_thread.perf_counter', return_value=600):
      comm._recv_buff.append(MARKER)
      self.assertIsNone(comm.get_message())
    self.assertIn('101', lines[-1][0])
    self.assertNotIn(MARKER, str(lines))

    # Logging is diagnostic only. Failure there still leaves the next queued message untouched.
    comm.P = Mock(side_effect=RuntimeError(MARKER))
    with patch('naeural_core.comm.base.base_comm_thread.perf_counter', return_value=1200):
      comm._recv_buff.extend([MARKER, '{}'])
      self.assertEqual(comm.get_messages(), [])
      self.assertEqual(comm.get_messages(), [{}])

  def test_publish_failure_reports_phase_without_exception_data(self):
    for method, stage in (
      ('_BaseCommThread__sign', 'signing'),
      ('_jsonify', 'serialization'),
      ('_check_send_message', 'size validation'),
      ('_resolve_publish_targets', 'destination resolution'),
    ):
      with self.subTest(stage=stage):
        comm, _, lines = _make_comm()
        del comm.__dict__['_publish_serialized_message']
        del comm.__dict__['_create_notification']
        setattr(comm, method, Mock(side_effect=RuntimeError(MARKER)))
        self.assertEqual(comm.send_wrapper({'BODY': MARKER}), 0)
        self.assertEqual(comm._last_send_outcome, 'retry_pending')
        notice, = comm.get_notifications()
        self.assertIn(stage, notice['NOTIFICATION'])
        self.assertIn(stage, lines[-1][0])
        self.assertFalse(notice['INFO'])
        self.assertNotIn(MARKER, str((lines, notice)))

  def test_partial_publish_positions_survive_noncontiguous_retries(self):
    comm, _, lines = _make_comm()
    del comm.__dict__['_publish_serialized_message']
    transport_targets = [f'{MARKER}-{position}' for position in range(1, 10)]
    failed = set(transport_targets[1:8:2])

    def send(message, send_to=None):
      attempts.append(send_to)
      if send_to in failed:
        raise RuntimeError(MARKER)

    attempts = []
    comm._send = send
    # A skipped recipient and a duplicate before the first failure still occupy request positions.
    request = [None, transport_targets[0], *transport_targets]
    self.assertEqual(comm.send_wrapper({}, send_to=request), 0)
    self.assertEqual(attempts, transport_targets)
    self.assertIn('4 of 9', lines[-1][0])
    self.assertIn('4, 6, 8, 10', lines[-1][0])
    first_retry = comm._last_send_retry_targets
    self.assertEqual(first_retry, transport_targets[1:8:2])

    attempts.clear()
    failed = {transport_targets[7]}
    self.assertEqual(comm.send_wrapper({}, send_to=first_retry), 0)
    self.assertEqual(attempts, first_retry)
    self.assertIn('1 of 4', lines[-1][0])
    self.assertIn('positions: 10', lines[-1][0])
    self.assertIn('handoff', lines[-1][0])
    self.assertNotIn(MARKER, str((lines, comm._create_notification.call_args_list)))

    attempts.clear()
    failed.clear()
    self.assertGreater(comm.send_wrapper({}, send_to=comm._last_send_retry_targets), 0)
    self.assertEqual(attempts, [transport_targets[7]])
    self.assertEqual(len(lines), 2)

  def test_publish_failure_caps_positions_and_handles_unformattable_exceptions(self):
    class PrivateError(Exception):
      def __str__(self):
        raise ValueError('This exception has no string form')

    comm, _, lines = _make_comm()
    del comm.__dict__['_publish_serialized_message']
    comm._send = Mock(side_effect=PrivateError)
    self.assertEqual(comm.send_wrapper({}, send_to=[f'{MARKER}-{i}' for i in range(30)]), 0)
    self.assertEqual(len(comm._last_send_retry_targets or []), 30)
    self.assertIn('30 of 30', lines[-1][0])
    self.assertLess(len(lines[-1][0]), 150)
    self.assertNotIn(MARKER, str(lines))
    self.assertEqual(comm.send_wrapper({}), 0)
    self.assertNotIn('positions', lines[-1][0])  # Implicit broadcast has no recipient request.

  def test_typed_disconnects_match_legacy_order_and_local_precedence(self):
    comm, _, _ = _make_comm()
    typed = Mock(return_value={
      FIRST_TIME: {'kind': 'graceful', 'code': 0},
      SECOND_TIME: {'kind': 'unexpected', 'code': 255},
    })
    legacy = Mock(side_effect=AssertionError('A typed snapshot needs no second read'))
    comm._controller = SimpleNamespace(
      cfg_port=1883, get_connection_issue_details=typed, get_connection_issues=legacy,
    )
    manager = CommunicationManager.__new__(CommunicationManager)
    manager._dct_comm_plugins = {'DEFAULT': comm}
    manager.log = Mock()

    status = manager.get_comms_status()['DEFAULT']
    self.assertEqual((status['FAILS'], status['ERRTM']), (2, SECOND_TIME))
    self.assertEqual(status['ERROR'], 'MQTT broker disconnected unexpectedly (code=255).')
    typed.assert_called_once_with()
    legacy.assert_not_called()
    errors, timestamps = comm.get_error_report()
    self.assertEqual(errors[0], 'MQTT broker disconnected gracefully (code=0).')
    self.assertEqual(timestamps, [FIRST_TIME, SECOND_TIME])
    # Existing local errors remain last, even if an SDK event is newer.
    local_error = ('EXCEPTION', 'MQTT broker connection failed.')
    comm._error_messages = [local_error]
    comm._error_times = [FIRST_TIME]
    status = manager.get_comms_status()['DEFAULT']
    self.assertEqual((status['FAILS'], status['ERROR'], status['ERRTM']),
                     (3, local_error, FIRST_TIME))

  def test_invalid_or_missing_typed_history_has_safe_legacy_fallback(self):
    comm, _, _ = _make_comm()
    legacy = Mock(return_value={FIRST_TIME: MARKER, MARKER: MARKER})
    expected = (['MQTT broker disconnected.'] * 2, [FIRST_TIME, None])
    for data in (
      {SECOND_TIME: {'kind': 'unexpected', 'code': True}},
      {SECOND_TIME: {'kind': 'unexpected', 'code': -1}},
      {SECOND_TIME: {'kind': 'unexpected', 'code': 256}},
      {SECOND_TIME: {'kind': 'unexpected', 'code': '2'}},
      {SECOND_TIME: {'kind': 'graceful', 'code': 7}},
      {SECOND_TIME: {'kind': 'unexpected', 'code': 0}},
      {SECOND_TIME: {'kind': MARKER, 'code': 2}},
      {SECOND_TIME: {'kind': 'unexpected', 'code': 2, 'extra': MARKER}},
      {'2026-02-31 09:00:02': {'kind': 'unexpected', 'code': 2}},
      {MARKER: {'kind': 'unexpected', 'code': 2}},
      [SECOND_TIME],
    ):
      with self.subTest(history=data):
        comm._controller = SimpleNamespace(
          get_connection_issue_details=lambda: data, get_connection_issues=legacy,
        )
        self.assertEqual(comm.get_error_report(), expected)
    comm._controller = SimpleNamespace(get_connection_issues=legacy)
    self.assertEqual(comm.get_error_report(), expected)
    comm._controller.get_connection_issue_details = Mock(side_effect=RuntimeError(MARKER))
    self.assertEqual(comm.get_error_report(), expected)
    comm._controller.get_connection_issues = Mock(side_effect=RuntimeError(MARKER))
    self.assertEqual(comm.get_error_report(), ([], []))
