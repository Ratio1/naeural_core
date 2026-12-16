from collections import deque
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json

from naeural_core import constants as ct
from naeural_core.comm.communication_manager import CommunicationManager
from naeural_core.comm.default.mqtt import MQTTCommThread


SYNTHETIC_MARKER = 'mqtt-diagnostic-test-marker'


class TestMqttReceiveDiagnostics(TestCase):
  """Exercise the startup, processing and heartbeat seams of the MQTT communicator.

  Parameters
  ----------
  None

  Returns
  -------
  None

  Examples
  --------
  >>> # Run this class through unittest.
  """

  def test_periodic_policy_uses_effective_receive_route(self):
    """Cover legacy crossed routes, targeted-only CTRL and policy-disabled receive.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Only a central broadcast CTRL route expects periodic delivery.
    """
    class FixtureComm(MQTTCommThread):
      # Generate properties on a test-only class so other tests cannot affect this setup.
      pass

    for role, channel, topic, expected in (
      ('COMMANDCONTROL', 'CTRL_CHANNEL', 'mesh/ctrl', True),
      ('HEARTBEATS', 'CTRL_CHANNEL', 'mesh/ctrl', True),
      ('HEARTBEATS', 'CONFIG_CHANNEL', 'mesh/{}/config', False),
      ('DEFAULT', 'CONFIG_CHANNEL', 'mesh/{}/config', False),
      ('L_COMMANDCONTROL', 'CTRL_CHANNEL', 'mesh/ctrl', False),
      ('COMMANDCONTROL', 'CTRL_CHANNEL', 'mesh/{}/ctrl', False),
      ('COMMANDCONTROL', None, None, False),
    ):
      with self.subTest(role=role, channel=channel, topic=topic):
        comm = FixtureComm.__new__(FixtureComm)  # Keep the actual MQTT initialization path.
        comm._comm_type = role
        comm._recv_channel_name = channel
        comm._send_channel_name = 'CTRL_CHANNEL'
        comm._recv_buff = deque()
        comm._config = {'DEBUG_COMM_ERRORS': False, ct.EE_ID: 'test'}
        if channel is not None:
          comm._config[channel] = {ct.COMMS.TOPIC: topic}  # Match runtime config without a disabled route key.
        comm.shmem = {}
        comm.log = Mock(config_data={})
        comm.P = Mock()
        comm.config_data = comm._config
        comm.create_config_handlers()  # Read startup settings through the same generated properties as production.
        comm._maybe_reconnect_to_server = Mock()  # Delay opening a socket until startup assertions finish.
        with patch('naeural_core.comm.default.mqtt.MQTTWrapper') as wrapper:
          comm._init()
        wrapper.return_value.set_periodic_receive.assert_called_once_with(expected)
        comm._maybe_reconnect_to_server.assert_called_once_with()

  def test_status_uses_additive_snapshot_and_preserves_legacy_subscribe(self):
    """Assemble JSON-compatible comm status with both wrapper generations.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Run the same legacy local subscribe result with and without a snapshot.
    """
    for supports_diagnostics in (False, True):
      with self.subTest(supports_diagnostics=supports_diagnostics):
        legacy = SimpleNamespace(  # Exercise only the pre-feature wrapper interface.
          cfg_host=SYNTHETIC_MARKER,
          cfg_port=1883,
          subscribe=Mock(return_value={'has_connection': True, 'msg_type': 'NORMAL', 'msg': SYNTHETIC_MARKER}),
          get_connection_issues=lambda: {'test-time': SYNTHETIC_MARKER},
          get_recv_channel_def=lambda: {'TOPIC': SYNTHETIC_MARKER},
        )
        if supports_diagnostics:
          legacy.get_receive_diagnostics = lambda: {
            'broker_slot': 2, 'subscription_state': 'pending', 'received_count': 0,
          }
        comm = MQTTCommThread.__new__(MQTTCommThread)
        comm._controller = legacy
        comm._comm_type = 'HEARTBEATS'  # The legacy instance receives commands.
        comm._recv_channel_name = 'CONFIG_CHANNEL'
        comm._maybe_reconnect_to_server = Mock()
        comm._create_notification = Mock()
        comm.P = Mock()
        comm._error_messages = []
        comm._error_times = []
        comm._last_activity = None
        comm._recv_buff = deque()
        comm.get_incoming_bandwidth = lambda: 0
        comm.get_outgoing_bandwidth = lambda: 0
        comm.has_server_conn = True
        comm.has_send_conn = True
        comm.has_recv_conn = False
        comm._maybe_reconnect_recv()

        self.assertTrue(comm.has_recv_conn)  # Local subscribe admission still drives legacy readiness.
        notification = comm._create_notification.call_args.kwargs['msg']
        self.assertIn('request', notification.lower())
        self.assertNotIn(SYNTHETIC_MARKER, str((notification, comm.P.call_args_list)))

        manager = CommunicationManager.__new__(CommunicationManager)
        manager._dct_comm_plugins = {'DEFAULT': comm, 'HEARTBEATS': comm}
        manager.log = Mock()
        status = manager.get_comms_status()['HEARTBEATS']  # Same object forwarded by AppMonitor.
        self.assertNotIn(SYNTHETIC_MARKER, json.dumps(status))
        self.assertEqual(status['FAILS'], 1)
        self.assertTrue(status['RCV'])
        self.assertIn('1883', status['ADDR'])
        if supports_diagnostics:
          self.assertEqual(status['MQTT_RECEIVE']['subscription_state'], 'pending')
          self.assertEqual(status['MQTT_RECEIVE']['processing_stage'], 'consumer_json')
          self.assertIn('2', status['ADDR'])
        else:
          self.assertNotIn('MQTT_RECEIVE', status)

  def test_receive_processing_counts_only_accepted_messages(self):
    """Record heartbeat commits and successful generic parsing independently of delivery.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A commit consuming a previously queued item cannot change the delivery count.
    """
    processed = Mock()
    comm = MQTTCommThread.__new__(MQTTCommThread)
    comm._recv_channel_name = 'CTRL_CHANNEL'
    comm._controller = SimpleNamespace(record_receive_processed=processed)
    comm._heartbeat_ingress_processor = Mock()
    comm._heartbeat_ingress_processor.commit_authenticated.side_effect = [
      'invalid_json', 'signature_rejected', 'duplicate', 'committed',
    ]
    for expected in ('invalid_json', 'signature_rejected', 'duplicate'):
      self.assertEqual(comm._commit_authenticated_heartbeat(object()), expected)
      processed.assert_not_called()
    self.assertEqual(comm._commit_authenticated_heartbeat(object()), 'committed')
    processed.assert_called_once_with()

    comm._recv_channel_name = 'CONFIG_CHANNEL'
    comm._recv_buff = deque([SYNTHETIC_MARKER, '{"ACTION": "NOOP"}', '{"ACTION": "NOOP"}'])
    comm.P = Mock()
    comm.add_incoming = Mock()
    comm.already_received = Mock(side_effect=[False, True])
    self.assertIsNone(comm.get_message())
    self.assertNotIn(SYNTHETIC_MARKER, str(comm.P.call_args_list))
    self.assertEqual(comm.get_message(), {'ACTION': 'NOOP'})
    self.assertIsNone(comm.get_message())
    self.assertEqual(processed.call_count, 2)

  def test_invalid_command_details_stay_out_of_logs_and_notifications(self):
    """Reject a received command without exposing its unverified labels or data.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A well-formed JSON object can still fail signature checks.
    """
    manager = CommunicationManager.__new__(CommunicationManager)
    manager.log = SimpleNamespace(config_data={ct.CONFIG_STARTUP_v2.K_EE_ID: 'test'})
    manager._environment_variables = {}
    verify = Mock(return_value=SimpleNamespace(valid=False, sender=SYNTHETIC_MARKER, message=SYNTHETIC_MARKER))
    manager.shmem = {ct.BLOCKCHAIN_MANAGER: SimpleNamespace(address='test', eth_enabled=False, verify=verify)}
    manager.P = Mock()
    manager._create_notification = Mock()
    manager.process_decrypted_command = Mock()
    manager.process_command_message({
      ct.EE_ID: 'test',
      ct.COMMS.COMM_RECV_MESSAGE.K_ACTION: SYNTHETIC_MARKER,
      ct.COMMS.COMM_RECV_MESSAGE.K_PAYLOAD: {'marker': SYNTHETIC_MARKER},
      ct.COMMS.COMM_RECV_MESSAGE.K_SESSION_ID: SYNTHETIC_MARKER,
    })

    manager._create_notification.assert_called_once()
    manager.process_decrypted_command.assert_not_called()
    self.assertFalse(verify.call_args.kwargs['log_hash_sign_fails'])  # The verifier's own logs must be quiet.
    self.assertNotIn(SYNTHETIC_MARKER, str((manager.P.call_args_list, manager._create_notification.call_args_list)))

  def test_encrypted_flag_stays_out_of_command_logs(self):
    """Keep the encryption flag private whether the sender is allowed or rejected.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An arbitrary truthy flag follows the existing encrypted command path.
    """
    for allowed in (True, False):
      with self.subTest(allowed=allowed):
        manager = CommunicationManager.__new__(CommunicationManager)
        manager.log = SimpleNamespace(config_data={ct.CONFIG_STARTUP_v2.K_EE_ID: 'test'})
        manager._environment_variables = {'ACCEPT_UNENCRYPTED_COMMANDS': False}
        verifier = SimpleNamespace(
          address='test', eth_enabled=False,
          verify=Mock(return_value=SimpleNamespace(valid=True)),
          decrypt=Mock(return_value='{"ACTION": "NOOP", "PAYLOAD": {}}'),
          is_allowed=Mock(return_value=allowed),
        )
        manager.shmem = {ct.BLOCKCHAIN_MANAGER: verifier}
        manager.P = Mock()
        manager._create_notification = Mock()
        manager._verify_whitelist_command = Mock(return_value=False)
        manager.process_decrypted_command = Mock()
        manager.process_command_message({
          ct.EE_ID: 'test',
          ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR: 'sender',
          ct.COMMS.COMM_RECV_MESSAGE.K_EE_IS_ENCRYPTED: SYNTHETIC_MARKER,
          ct.COMMS.COMM_RECV_MESSAGE.K_EE_ENCRYPTED_DATA: 'ciphertext',
        })

        verifier.decrypt.assert_called_once_with(encrypted_data_b64='ciphertext', sender_address='sender', debug=False)
        verifier.is_allowed.assert_called_once_with('sender')
        self.assertEqual(manager.process_decrypted_command.called, allowed)
        self.assertNotIn(SYNTHETIC_MARKER, str((manager.P.call_args_list, manager._create_notification.call_args_list)))
