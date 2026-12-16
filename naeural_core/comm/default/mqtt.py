"""
TODO: 
   - merge with MQTT controller implementation - then move to core
   - here just a simple inherited class with init and _CONFIG should reside
  
"""
from datetime import datetime

from naeural_core.comm import MQTTWrapper
from naeural_core import constants as ct
from naeural_core.comm.base import BaseCommThread
from naeural_core.config.runtime_dauth_credentials import node_mqtt_parameters

_CONFIG = {
  **BaseCommThread.CONFIG,

  "CONNECTION_FAIL_SLEEP_TIME": 50,
  "BURST_RECONNECTS" : 2,

  'VALIDATION_RULES': {
    **BaseCommThread.CONFIG['VALIDATION_RULES'],
  },

  "QOS": 2
}


def _safe_disconnect_timestamp(value):
  """Accept the timestamp format shared by the SDK disconnect histories.

  Parameters
  ----------
  value : object
    Candidate SDK history key.

  Returns
  -------
  str or None
    The original second-resolution timestamp if valid.

  Examples
  --------
  >>> _safe_disconnect_timestamp('2026-12-16 09:00:01')
  '2026-12-16 09:00:01'
  """
  if type(value) is not str or len(value) != 19:
    return None
  try:
    parsed = datetime.fromisoformat(value)
  except ValueError:
    return None  # Reject impossible calendar dates as well as arbitrary strings.
  return value if parsed.isoformat(sep=' ', timespec='seconds') == value else None


class MQTTCommThread(BaseCommThread):
  CONFIG = _CONFIG

  def __init__(self, **kwargs):
    self._controller = None
    super(MQTTCommThread, self).__init__(**kwargs)
    return

  def startup(self):
    """Resolve the MQTT transport after the base class merges node overrides.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # The comm manager constructs the thread before starting its loop.
    """
    super().startup()
    # Reject mismatched node overrides before launching the communication thread.
    node_mqtt_parameters(self.shmem, self._config)

  @property
  def send_to(self):
    return self._send_to

  @send_to.setter
  def send_to(self, x):
    self._send_to = x
    self._controller.send_channel_name = (self._send_channel_name, self._send_to)
    return

  @property
  def connection(self):
    return self._controller.connection

  @property
  def receive_disabled(self):
    return self._recv_channel_name is None

  def _get_errors(self):
    """Report disconnects using safe text and their existing timestamps.

    Parameters
    ----------
    None

    Returns
    -------
    tuple[list, list]
      Disconnect messages and timestamps in wrapper order.

    Examples
    --------
    >>> # The legacy error report uses these messages in COMM_STATS.
    """
    controller = getattr(self, '_controller', None)  # Status can be read during startup or shutdown.
    if controller is None:
      return [], []
    try:
      # Use the typed history alone so a disconnect cannot race a separate timestamp lookup.
      history = controller.get_connection_issue_details()
    except Exception:
      history = None
    if type(history) is dict:
      errors, times = [], []
      reasons = {'graceful': ' gracefully', 'unexpected': ' unexpectedly', 'unknown': ''}
      for timestamp, entry in history.items():
        if _safe_disconnect_timestamp(timestamp) is None or type(entry) is not dict:
          break
        if entry.keys() != {'kind', 'code'}:
          break
        kind, code = entry['kind'], entry['code']
        if type(kind) is not str or kind not in reasons:
          break
        if code is not None and (type(code) is not int or not 0 <= code <= 255):
          break
        if (kind == 'graceful' and code not in (0, None)) or (kind == 'unexpected' and code == 0):
          break  # The callback outcome and a supplied code must agree.
        suffix = '' if code is None else f' (code={code})'
        errors.append(f'MQTT broker disconnected{reasons[kind]}{suffix}.')
        times.append(timestamp)
      else:
        return errors, times  # The entire snapshot was valid, including an empty history.

    try:
      legacy = controller.get_connection_issues()
      legacy_times = [] if isinstance(legacy, (str, bytes)) else list(legacy)
    except Exception:
      legacy_times = []  # A custom wrapper may omit either optional history or fail to read it.
    # Keep the legacy failure count and order, omitting invalid timestamps and ignoring all wrapper text.
    return ['MQTT broker disconnected.'] * len(legacy_times), [
      _safe_disconnect_timestamp(timestamp) for timestamp in legacy_times
    ]

  def _get_server_address(self):
    """Return a safe broker label for the legacy address field.

    Parameters
    ----------
    None

    Returns
    -------
    str or None
      Network or local broker, with candidate number and port when available.

    Examples
    --------
    >>> # A network broker can appear as 'network broker 2:1883'.
    """
    controller = getattr(self, '_controller', None)  # A wrapper may not have been created yet.
    if controller is None:
      return None
    label = 'local broker' if self._comm_type.startswith('L_') else 'network broker'
    status = self.get_transport_receive_status() or {}  # Older SDKs have no candidate diagnostics.
    candidate = status.get('broker_slot')
    if type(candidate) is int and candidate > 0:
      label += f' {candidate}'  # Distinguish failover candidates without disclosing their names.
    port = controller.cfg_port
    if isinstance(port, str) and len(port) <= 5 and port.isascii() and port.isdecimal():
      port = int(port)  # Configurations may supply the port as a numeric string.
    if type(port) is int and 0 < port <= 65535:
      label += f':{port}'  # Do not pass through arbitrary strings from configuration.
    return label

  def get_transport_receive_status(self):
    """Describe receive progress when the SDK exposes MQTT diagnostics.

    Parameters
    ----------
    None

    Returns
    -------
    dict or None
      SDK transport facts with Core's processing boundary, or no snapshot on older SDKs.

    Examples
    --------
    >>> # A legacy Core COMMANDCONTROL instance receiving CTRL reports netmon_commit.
    """
    getter = getattr(getattr(self, '_controller', None), 'get_receive_diagnostics', None)
    if not callable(getter):
      return None  # The observation is optional throughout a mixed-package rollout.
    snapshot = getter()
    if not isinstance(snapshot, dict):
      return None  # A wrapper without active diagnostics can report an unavailable snapshot.
    status = snapshot.copy()  # Leave the SDK snapshot untouched.
    if self.receive_disabled:
      status['processing_stage'] = None
    elif self.receives_heartbeat_channel:
      status['processing_stage'] = 'netmon_commit'
    else:
      status['processing_stage'] = 'consumer_json'
    return status

  def _record_receive_processed(self):
    """Increment SDK processing diagnostics at a Core acceptance boundary.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Both heartbeat ingress modes call this after the shared successful commit.
    """
    record = getattr(getattr(self, '_controller', None), 'record_receive_processed', None)
    if callable(record):
      record()  # The SDK keeps this lifetime-scoped across broker reconnections.

  # base comm abstract implementations
  def _init(self):
    """Create the wrapper and declare periodic receive before connecting.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A central broadcast CTRL route expects periodic heartbeat delivery.
    """
    post_on_message = None
    if hasattr(self, '_post_on_message') and self._comm_type == ct.COMMS.COMMUNICATION_DEFAULT:
      # only if type is default we add "on_message" post-processor
      self.P('Using defined `_post_on_message` for incoming commands')
      post_on_message = self._post_on_message

    # Only the MQTT wrapper retains the resolved password.
    transport_config = node_mqtt_parameters(self.shmem, self._config)
    self._controller = MQTTWrapper(
      log=self.log, config=transport_config, recv_buff=self._recv_buff,
      send_channel_name=self._send_channel_name, recv_channel_name=self._recv_channel_name,
      comm_type=self._comm_type,
      post_default_on_message=post_on_message,
      debug_errors=self.cfg_debug_comm_errors,
      connection_name=self.cfg_ee_id,
    )
    set_periodic = getattr(self._controller, 'set_periodic_receive', None)
    if callable(set_periodic):
      channel = transport_config.get(self._recv_channel_name)
      topic = channel.get(ct.COMMS.TOPIC) if isinstance(channel, dict) else None
      set_periodic(
        self.receives_heartbeat_channel  # Follow the effective route, including the legacy crossed roles.
        and not self._comm_type.startswith('L_')  # A local broker need not have periodic peer traffic.
        and isinstance(topic, str) and bool(topic) and '{}' not in topic  # A targeted-only route is on demand.
      )
    self._maybe_reconnect_to_server()
    return

  def _maybe_reconnect_to_server(self):
    """
    Connect to the broker when there is no connection, and wait out a back-off when the connect burst fails.

    Does nothing while the client exists and the server connection flag is set. Otherwise it clears the send
    and receive flags and makes one connect burst of ``BURST_RECONNECTS`` attempts (the wrapper tries each
    configured broker at least once). A failed burst is counted, logged in red and followed by a wait of
    ``CONNECTION_FAIL_SLEEP_TIME`` seconds (50 by default), so a running node does not retry a broker that
    refuses it in a tight loop. The outcome of the burst is sent as a notification.

    Returns
    -------
    None

    Notes
    -----
    Once ``stop`` was asked the method opens no connection: it marks the server connection as gone and
    returns. The flag is cleared because a disconnect first seen after the stop leaves it set with no client
    behind it, and the loops send and subscribe when it is set. The lap that is running when stop is asked can
    call this again (the heartbeat and command loops reconnect for sending and then for receiving), and a
    burst against a broker that does not answer lasts until the client's connect timeout.

    The back-off waits on the stop event, which ``stop`` sets, so it ends the moment the node closes; while
    the node runs it lasts its whole length, as the plain sleep it replaces did.

    Examples
    --------
    >>> self._maybe_reconnect_to_server()   # broker refuses: one burst, then up to 50 s of back-off
    >>> self.has_server_conn
    False
    """
    if self.connection is None or not self.has_server_conn:
      self.has_send_conn = False
      self.has_recv_conn = False
      if self._stop:
        # Stopping: no new broker connection. The flag must say so: left set by a disconnect seen only now, it
        # would make the loop send to, and subscribe with, a client that no longer exists.
        self.has_server_conn = False
        return
      dct_ret = self._controller.server_connect(
        max_retries=self.cfg_burst_reconnects
      )
      self.has_server_conn = dct_ret['has_connection']
      # Wrapper replies from older SDKs may embed broker credentials or exception text.
      msg = 'MQTT broker connection established.' if self.has_server_conn else 'MQTT broker connection failed.'
      msg_type = dct_ret['msg_type']
      if not self.has_server_conn:
        self._nr_conn_retry_iters += 1
        self._total_conn_fails += 1
        self._error_messages.append((msg_type, msg))
        self._error_times.append(self.log.time_to_str())
        ##
        self.P("Multiple connection retry fails occured. Sleeping comms thread for {} sec".format(
          self.cfg_connection_fail_sleep_time), color='r'
        )
        # The same back-off as before while the node runs; stop() sets the event, so a closing node leaves it at
        # once instead of holding stop()'s join for the rest of the 50 s.
        self._stop_event.wait(self.cfg_connection_fail_sleep_time)
        ##
      else:
        self._nr_conn_retry_iters = 0
      self._create_notification(
        notif=msg_type,
        msg=msg
      )
      # self.P(msg)
    # endif
    return

  def _maybe_reconnect_send(self):
    self._maybe_reconnect_to_server()
    if self.has_server_conn:
      self.has_send_conn = True
    else:
      self.has_send_conn = False
    return

  def _maybe_reconnect_recv(self):
    """Maintain legacy receive readiness and report only local subscription admission.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # The SDK's separate subscription state reports actual broker confirmation.
    """
    if self.receive_disabled:
      if not self.has_recv_conn:
        self.has_recv_conn = True
        self._create_notification(
          notif=ct.STATUS_TYPE.STATUS_NORMAL,
          msg="MQTT receive disabled for this communicator.",
        )
      return
    self._maybe_reconnect_to_server()
    if self.has_server_conn and not self.has_recv_conn:
      dct_ret = self._controller.subscribe()
      self.has_recv_conn = dct_ret['has_connection']
      # Local API success is not a SUBACK. Older SDKs can also return raw topic text.
      msg = (
        'MQTT subscription request accepted locally.' if self.has_recv_conn
        else 'MQTT subscription request failed.'
      )
      msg_type = dct_ret['msg_type']
      if not self.has_recv_conn:
        self._total_conn_fails += 1
        self._error_messages.append((msg_type, msg))
        self._error_times.append(self.log.time_to_str())

      self._create_notification(
        notif=msg_type,
        msg=msg
      )

      self.P(msg, color='g' if self.has_recv_conn else 'r')
    # endif
    return

  def _maybe_fill_recv_buffer(self):
    self._controller.receive()
    return

  def _send(self, data, send_to=None):
    self._controller.send(data, send_to=send_to)
    return

  def _release(self):
    """Release the wrapper and clear communicator connection flags.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # The communicator invokes release when its loop stops.
    """
    self._controller.release()  # The wrapper owns release logging. Its returned text may contain raw errors.

    self.has_send_conn = False
    self.has_recv_conn = False
    self.has_send_conn = False

    del self._controller
    return
