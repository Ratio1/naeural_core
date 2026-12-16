import abc
import json
import os

import numpy as np
import uuid

from copy import deepcopy
from itertools import islice
from time import perf_counter, time


from collections import deque
from naeural_core import DecentrAIObject
from naeural_core import Logger
# Event: the stop signal a comm thread can wait on, so a reconnect back-off ends the moment stop() is called.
from threading import Event, Lock, Thread

from naeural_core.bc import DefaultBlockEngine
from naeural_core.main.net_mon import NetworkMonitor
from naeural_core.utils.shm_manager import SharedMemoryManager
from naeural_core.utils.plugins_base.plugin_base_utils import _UtilsBaseMixin
from naeural_core import constants as ct

from naeural_core.comm.mixins import (
  _CommunicationTelemetryMixin,
  _DefaultCommMixin,
  _CommandControlCommMixin,
  _NotificationsCommMixin,
  _HeartbeatsCommMixin,
)

from naeural_core.local_libraries import _ConfigHandlerMixin
from .comm_loop_timing_debug import _CommLoopTimingDebugMixin
from ..heartbeat_ingress import HeartbeatIngressProcessor, HeartbeatIngressWorker
from ..message_buffer import ObservableMessageBuffer


RUN_ON_THREAD = True
# The largest message handed to the transport, in bytes of its UTF-8 text. The brokers the nodes use accept a
# packet of at most 1 MB (1,048,576 bytes, a common broker default), counted in bytes and including the topic
# and the packet header: 1,000,000 leaves 48,576 bytes for those, also where a bridge between brokers
# lengthens the topic. It was 2 MiB of characters, so a message above the brokers' limit was handed over and
# the broker then closed the communicator's connection, with no line that named the message.
# The margin has a price: a message of more than 1,000,000 bytes that still fitted a packet with its topic
# and header (a band of about 48 KB of sizes) was delivered before and is now dropped with the red line.
MAX_MESSAGE_LEN = 1_000_000

_CONFIG = {

  'LOG_SEND_COMMANDS': True,
  
  # If True, payloads are end-to-end encrypted for their destination too. Commands do not read it: a command a
  # node sends is always encrypted for its receiver (see _prepare_command).
  'ENCRYPTED_COMMS': False,

  'DEBUG_LOG_PAYLOADS': False,
  'DEBUG_LOG_PAYLOADS_PIPELINES': [],
  'DEBUG_LOG_PAYLOADS_SIGNATURES': [],
  'DEBUG_LOG_PAYLOADS_SAVE_FILTER': None,
  'DEBUG_LOG_PAYLOADS_REVALIDATE' : False,

  'DEBUG_COMM_ERRORS': False,

  'DEBUG_SAVE_MESSAGE_STAGES': False,

  'DEBUG_COMM_LOOP_TIMINGS': False,
  'DEBUG_COMM_LOOP_TIMINGS_INTERVAL': 30,
  'DEBUG_COMM_LOOP_TIMINGS_SLOW_SECONDS': 0.25,

  'DISABLE_ADDRESSED_PAYLOAD_SENDS': False,

  # Heartbeat CTRL ingress uses bounded parallel raw-envelope authentication
  # followed by one ordered state owner. ``shadow`` verifies and measures
  # legacy traffic without rejecting it; operators can move to ``enforce``
  # after rollout evidence.
  'HEARTBEAT_INGRESS_WORKER_ENABLED': True,
  'HEARTBEAT_INGRESS_QUEUE_SIZE': 10_000,
  'HEARTBEAT_AUTH_WORKERS': 4,
  'HEARTBEAT_AUTH_MAX_IN_FLIGHT': 32,
  'HEARTBEAT_AUTH_MODE': 'shadow',
  'HEARTBEAT_TARGETED_MIRROR_ENABLED': False,

  'VALIDATION_RULES': {
    'HEARTBEAT_INGRESS_QUEUE_SIZE': {
      'TYPE': 'int',
      'MIN_VAL': 1,
    },
    'HEARTBEAT_AUTH_WORKERS': {
      'TYPE': 'int',
      'MIN_VAL': 1,
      'MAX_VAL': 32,
    },
    'HEARTBEAT_AUTH_MAX_IN_FLIGHT': {
      'TYPE': 'int',
      'MIN_VAL': 1,
    },
    'HEARTBEAT_AUTH_MODE': {
      'TYPE': 'str',
      'ACCEPTED_VALUES': ['off', 'shadow', 'enforce'],
    },
  }
}


class _PublishTargetResolutionError(Exception):
  """Identify a publish destination resolution failure.

  Parameters
  ----------
  None

  Returns
  -------
  None

  Examples
  --------
  >>> # The publish wrapper can report this stage without rendering the cause.
  """


class _PublishTargets(list):
  """Keep destinations and their known positions in the original request.

  Parameters
  ----------
  targets : iterable, optional
    Effective destinations for the transport.
  positions : dict, optional
    Known one-based positions keyed by effective destination.

  Returns
  -------
  None

  Examples
  --------
  >>> _PublishTargets()
  []
  """

  def __init__(self, targets=(), positions=None):
    super().__init__(targets)
    self.positions = {} if positions is None else positions


class BaseCommThread(
  DecentrAIObject,
  _CommunicationTelemetryMixin,
  _DefaultCommMixin,
  _CommandControlCommMixin,
  _NotificationsCommMixin,
  _HeartbeatsCommMixin,
  _ConfigHandlerMixin,
  _UtilsBaseMixin,
  _CommLoopTimingDebugMixin,
):

  __metaclass__ = abc.ABCMeta
  CONFIG = _CONFIG

  def __init__(self,
               log: Logger, shmem, signature,
               comm_type,
               default_config,
               upstream_config,
               environment_variables=None,
               send_channel_name=None,
               recv_channel_name=None,
               timers_section='comms',
               extra_receive_buffer=0,
               loop_resolution=50,
               **kwargs
               ):
    """
    Communicator thread base: prepare the buffers, the connection flags and the stop signals of one channel pair.

    Builds the send and receive buffers for the communicator type, merges the configuration (defaults, then the
    node environment) and validates it, and takes the managers it needs from the shared memory. No thread is
    started here: ``start`` does that.

    Parameters
    ----------
    log : Logger
      The node logger.
    shmem : dict
      The node's shared objects; ``heavy_ops_manager``, ``network_monitor`` and ``io_formatter_manager`` are read.
    signature : str
      Name of the communicator plugin, used in its log prefix.
    comm_type : str
      Communicator type (``DEFAULT``, ``COMMANDCONTROL``, ``HEARTBEATS``, ``NOTIFICATIONS`` or the same with
      the ``L_`` prefix of a local communicator); it selects the loop ``start`` runs and the buffer kinds.
    default_config : dict
      The plugin's default configuration.
    upstream_config : dict
      Configuration received from the communication manager.
    environment_variables : dict, optional
      Node environment configuration merged over the defaults. Default None (nothing merged).
    send_channel_name : str, optional
      Name of the channel this communicator publishes to. Default None.
    recv_channel_name : str, optional
      Name of the channel this communicator reads from; None disables receiving. Default None.
    timers_section : str, optional
      Section name for this communicator's timers. Default ``'comms'``.
    extra_receive_buffer : int, optional
      Slots added to the receive buffer's capacity. Default 0.
    loop_resolution : int, optional
      Laps per second of the communicator loop. Default 50.
    **kwargs
      Passed to the base object constructor.

    Returns
    -------
    None

    Notes
    -----
    Two stop signals are created, ``_stop`` (read by the loops at the top of each lap) and ``_stop_event`` (what
    a waiting thread sleeps on). ``stop`` is the only place that sets either, and it sets both: a caller that
    set ``_stop`` alone would leave a thread waiting out a reconnect back-off, and ``stop`` joins that thread
    without a time limit.

    Examples
    --------
    >>> comm = MQTTCommThread(
    ...   log=log, shmem=shmem, signature='MQTT', comm_type='HEARTBEATS',
    ...   default_config=MQTTCommThread.CONFIG, upstream_config={},
    ... )
    >>> comm._stop, comm._stop_event.is_set()
    (False, False)
    """
    self._signature = signature
    self._comm_type = comm_type
    self._config = None
    self._default_config = default_config
    self._upstream_config = upstream_config
    self._timers_section = timers_section
    self._environment_variables = environment_variables or {}
    self.__name__ = Logger.name_abbreviation(self._signature.lower()) + \
        '][' + Logger.name_abbreviation(self._comm_type.lower())

    self.shmem = shmem
    self.shm_manager = SharedMemoryManager(
      dct_shared=shmem,
      stream='DEFAULT',
      plugin=comm_type,
      instance=signature,
      category=ct.SHMEM.COMM,
      linked_instances=None,
      log=log,
    )

    self.has_server_conn = False  # public flag for SERVER connection
    self.has_send_conn = False  # public flag for SEND connection
    self.has_recv_conn = False  # public flag for RECV connection
    self._send_to = None
    self._last_send_retry_targets = None
    if comm_type in [
      ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
      "L_" + ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
    ]:
      self._send_buff = ObservableMessageBuffer(capacity=ct.COMM_SEND_BUFFER)
    else:
      self._send_buff = deque(maxlen=ct.COMM_SEND_BUFFER)
    self._send_buffer_lock = Lock()
    self._send_buffer_admitted = 0
    self._send_buffer_rejected_full = 0
    self._send_buffer_dequeued = 0
    self._send_buffer_discarded = 0
    self._send_buffer_high_water_mark = 0
    self._send_buffer_degraded = False
    self._outbound_state_lock = Lock()
    self._outbound_current = None
    self._outbound_transport_handoffs = 0
    self._outbound_terminal_discards = 0
    self._last_send_outcome = None
    self._send_channel_name = send_channel_name
    recv_capacity = ct.COMM_RECV_BUFFER + extra_receive_buffer
    if (
      recv_channel_name == ct.COMMS.COMMUNICATION_CONFIG_CHANNEL
      and comm_type not in [ct.COMMS.COMMUNICATION_DEFAULT, "L_" + ct.COMMS.COMMUNICATION_DEFAULT]
    ):
      self._recv_buff = ObservableMessageBuffer(capacity=recv_capacity)
    else:
      # DEFAULT's legacy CONFIG copy is passive: retain newest for its callback.
      self._recv_buff = deque(maxlen=recv_capacity)
    self._recv_channel_name = recv_channel_name
    self._heartbeat_ingress_processor = None
    self._heartbeat_ingress_worker = None
    self._heartbeat_ingress_stop_timed_out = False
    self._invalid_heartbeat_config_warnings = set()
    self._heartbeat_config_warning_lock = Lock()
    
    self.__deque_received_hashes = deque(maxlen=1000)
    
    self._nr_conn_retry_iters = 0
    self._total_conn_fails = 0
    self._error_messages = []
    self._error_times = []
    self._last_activity = None

    self._formatter = None
    self._formatter_name = None
    self._heavy_ops_manager = None
    self._network_monitor: NetworkMonitor = None

    self._msg_id = 0
    self.loop_timings = deque(maxlen=10)
    self._debug_comm_loop_timings_enabled = False
    self._debug_comm_loop_timings_interval = 30.0
    self._debug_comm_loop_timings_slow_seconds = 0.25
    self._debug_comm_loop_timings_since = perf_counter()
    self._debug_comm_loop_timing_stats = {}
    self._debug_comm_loop_timing_counters = {}

    self._incoming_lens = deque(maxlen=100)
    self._incoming_times = deque(maxlen=100)
    self._outgoing_lens = deque(maxlen=100)
    self._outgoing_times = deque(maxlen=100)
    self._bandwidth_mutex = False

    self._stop = False
    # Set by stop() together with _stop. A comm thread waits on it instead of sleeping, so the wait after a failed
    # connect burst (50 s by default) ends when the node closes; before, stop() joined a thread that slept on.
    self._stop_event = Event()
    self._thread_stopped = False
    self._thread_logs = deque()
    self._thread = None

    self.loop_resolution = loop_resolution
    super(BaseCommThread, self).__init__(log=log, **kwargs)
    return

  def startup(self):
    super().startup()
    self.P("{} Starting comm '{}' {}".format('=' * 10, self._comm_type, '=' * 10))
    if self._environment_variables is not None and len(self._environment_variables) > 0:
      self.P("Updating config with node environment config....", color='m')
      self._config = self._merge_prepare_config(
        delta_config=self._environment_variables
      )
    self._config = self._merge_prepare_config(
      default_config=self._config
    )

    self.setup_config_and_validate(self._config)

    if self.receives_heartbeat_channel:
      self._recv_buff = ObservableMessageBuffer(
        capacity=self.cfg_heartbeat_ingress_queue_size, stamp_heartbeats=True,
      )

    self._heavy_ops_manager = self.shmem['heavy_ops_manager']
    self._network_monitor: NetworkMonitor = self.shmem['network_monitor']
    self._io_formatter_manager = self.shmem['io_formatter_manager']
    self._formatter, self._formatter_name = self._io_formatter_manager.get_formatter()
    if self._formatter_name is not None:
      self._formatter_name = self._formatter_name.lower()
    self._configure_comm_loop_timing_debug()
    return

  @property
  def bc_engine(self) -> DefaultBlockEngine: 
    return self.shmem[ct.BLOCKCHAIN_MANAGER]

  def P(self, s, color=None, **kwargs):
    if color is None or (isinstance(color, str) and color[0] not in ['e', 'r']):
      color = ct.COLORS.COMM
    super().P(s, prefix=True, color=color, **kwargs)
    return

  @property
  def last_activity_time(self):
    return self._last_activity

  @property
  def recv_channel_name(self):
    """Configured receive channel used to derive the traffic role."""
    return self._recv_channel_name

  @property
  def receives_heartbeat_channel(self):
    recv_channel = self._recv_channel_name
    if isinstance(recv_channel, str):
      recv_channel = recv_channel.upper()
    return recv_channel == ct.COMMS.COMMUNICATION_CTRL_CHANNEL

  @property
  def heartbeat_ingress_worker_enabled(self):
    return (
      self.cfg_heartbeat_ingress_worker_enabled
      and self.receives_heartbeat_channel
    )

  def _heartbeat_config_value(self, key, default=None):
    env_key = 'EE_' + key
    environment_variables = getattr(self, '_environment_variables', {}) or {}
    if env_key in environment_variables:
      return environment_variables[env_key]
    if env_key in os.environ:
      return os.environ[env_key]
    return self._config.get(key, default)

  def _positive_heartbeat_config_value(
      self,
      key,
      default,
      max_value=None,
  ):
    """Resolve one bounded positive integer heartbeat setting."""
    raw_value = self._heartbeat_config_value(key, default)
    if isinstance(raw_value, bool):
      value = None
    elif isinstance(raw_value, int):
      value = raw_value
    elif isinstance(raw_value, str):
      try:
        value = int(raw_value)
      except ValueError:
        value = None
    else:
      value = None

    if value is not None and value >= 1 and (
        max_value is None or value <= max_value
    ):
      return value

    constraint = "a positive integer"
    if max_value is not None:
      constraint += " no greater than {}".format(max_value)
    self._warn_invalid_heartbeat_config(key, raw_value, constraint, default)
    return default

  def _warn_invalid_heartbeat_config(
      self,
      key,
      raw_value,
      constraint,
      default,
  ):
    """Log one warning per invalid effective heartbeat setting."""
    printer = getattr(self, 'P', None)
    warning_lock = getattr(self, '_heartbeat_config_warning_lock', None)
    if warning_lock is None:
      warning_lock = Lock()
      self._heartbeat_config_warning_lock = warning_lock
    with warning_lock:
      warned_keys = getattr(self, '_invalid_heartbeat_config_warnings', set())
      should_warn = key not in warned_keys
      if should_warn:
        warned_keys.add(key)
        self._invalid_heartbeat_config_warnings = warned_keys
    if callable(printer) and should_warn:
      printer(
        "Invalid {}={!r}; expected {}, using default {}.".format(
          key,
          raw_value,
          constraint,
          default,
        ),
        color='y',
      )
    return

  def _heartbeat_bool_config_value(self, key, default):
    """Resolve one heartbeat boolean without truthiness coercion."""
    raw_value = self._heartbeat_config_value(key, default)
    if isinstance(raw_value, bool):
      return raw_value
    if isinstance(raw_value, str):
      normalized = raw_value.strip().lower()
      if normalized in ['1', 'true', 'yes', 'y', 'on']:
        return True
      if normalized in ['0', 'false', 'no', 'n', 'off']:
        return False
    elif isinstance(raw_value, int) and raw_value in [0, 1]:
      return bool(raw_value)
    self._warn_invalid_heartbeat_config(
      key,
      raw_value,
      "a boolean",
      default,
    )
    return default

  def _heartbeat_choice_config_value(self, key, default, accepted_values):
    """Resolve one normalized heartbeat string choice."""
    raw_value = self._heartbeat_config_value(key, default)
    if isinstance(raw_value, str):
      normalized = raw_value.strip().lower()
      if normalized in accepted_values:
        return normalized
    self._warn_invalid_heartbeat_config(
      key,
      raw_value,
      "one of {}".format(tuple(accepted_values)),
      default,
    )
    return default

  @property
  def cfg_heartbeat_ingress_worker_enabled(self):
    return self._heartbeat_bool_config_value(
      'HEARTBEAT_INGRESS_WORKER_ENABLED', True,
    )

  @property
  def cfg_heartbeat_ingress_queue_size(self):
    return self._positive_heartbeat_config_value(
      'HEARTBEAT_INGRESS_QUEUE_SIZE', 10_000,
    )

  @property
  def cfg_heartbeat_auth_workers(self):
    return self._positive_heartbeat_config_value(
      'HEARTBEAT_AUTH_WORKERS', 4, max_value=32,
    )

  @property
  def cfg_heartbeat_auth_max_in_flight(self):
    return self._positive_heartbeat_config_value(
      'HEARTBEAT_AUTH_MAX_IN_FLIGHT', 32,
    )

  @property
  def cfg_heartbeat_auth_mode(self):
    return self._heartbeat_choice_config_value(
      'HEARTBEAT_AUTH_MODE',
      'shadow',
      ('off', 'shadow', 'enforce'),
    )

  @property
  def server_address(self):
    return self._get_server_address()

  @abc.abstractmethod
  def _init(self):
    # do stuff at thread start
    raise NotImplementedError()

  @abc.abstractmethod
  def _maybe_reconnect_send(self):
    # reconnect SEND connection if required
    raise NotImplementedError()

  @abc.abstractmethod
  def _maybe_reconnect_recv(self):
    # reconnect RECV connection if required
    raise NotImplementedError()

  @abc.abstractmethod
  def _send(self, data, send_to=None):
    # use SEND connection to send data
    raise NotImplementedError()

  @abc.abstractmethod
  def _maybe_fill_recv_buffer(self):
    # get message, decode it and append to self._recv_buffer
    raise NotImplementedError()

  @abc.abstractmethod
  def _release(self):
    # do thread cleanup stuff
    raise NotImplementedError()

  @property
  def cfg_max_retry_iters(self):
    return self._config.get(ct.CONN_MAX_RETRY_ITERS, 3)

  @property
  def comm_failed_after_retries(self):
    if self._nr_conn_retry_iters > self.cfg_max_retry_iters:
      return True
    return False

  def _process_signature(self, signature, payload):
    # add some signature processing if needed.
    # BC related stuff should happen in the BC engine
    return

  def __sign(self, data):
    if self.bc_engine is not None:
      self.start_timer('bc_sign')
      # if inplace=True, it will modify the original data and SAVE deepcopy time
      self.maybe_debug_save_message_stage(
        data=data,
        stage='before_replace_nan'
      )
      prepared_data = self.log.replace_nan(data, inplace=True)
      self.maybe_debug_save_message_stage(
        data=prepared_data,
        stage='after_replace_nan_before_bc_sign'
      )
      # TODO: should serialize sets
      # prepared_data = self.log.serialize_sets(prepared_data)
      signature = self.bc_engine.sign(prepared_data, add_data=True, use_digest=True)
      self._process_signature(signature=signature, payload=prepared_data)
      self.end_timer('bc_sign')      
      # self.P("DEBUG:\n{}".format(self.log.safe_dumps_json(data, indent=4)))            
    else:
      prepared_data = data
    return prepared_data

  def add_incoming(self, size):
    if self._bandwidth_mutex:
      return
    self._incoming_lens.append(size)
    self._incoming_times.append(time())
    return

  def add_outgoing(self, size):
    if self._bandwidth_mutex:
      return
    self._outgoing_lens.append(size)
    self._outgoing_times.append(time())
    return

  def _normalize_publish_targets(self, send_to):
    """
    Normalize one-or-many publish targets into an ordered list.

    Parameters
    ----------
    send_to : str or collection or None
      Requested publish destination or destinations. String values are normalized
      through the blockchain engine so non-prefixed addresses are prefixed before
      topic formatting.

    Returns
    -------
    list
      Ordered unique publish targets. A single `None` entry is returned for the
      broadcast case so callers can reuse the same loop for broadcast and
      targeted sends.
    """
    if send_to is None:
      return [None]
    if isinstance(send_to, str):
      send_targets = [send_to]
    elif isinstance(send_to, (list, tuple, set)):
      send_targets = list(send_to)
    else:
      send_targets = [send_to]

    normalized_targets = []
    positions = {}
    ordered = isinstance(send_to, (str, list, tuple))  # A set has no original recipient order.
    for position, target in enumerate(send_targets, start=1):
      normalized_target = target
      if isinstance(target, str) and self.bc_engine is not None:
        normalized_target = self.bc_engine.maybe_add_prefix(target)
      if normalized_target is not None:
        normalized_targets.append(normalized_target)
        if ordered and type(normalized_target) is str:
          if isinstance(send_to, _PublishTargets):
            position = send_to.positions.get(target) if type(target) is str else None
          if position is not None:
            positions.setdefault(normalized_target, position)  # Match first-seen deduplication below.

    if len(normalized_targets) == 0:
      return [None]
    # Preserve first-seen destination order while removing duplicates.
    return _PublishTargets(dict.fromkeys(normalized_targets), positions)

  def __disable_addressed_payload_sends(self):
    """Return whether addressed payload fanout is disabled locally.

    Returns
    -------
    bool
      ``True`` when payloads carrying ``EE_DESTINATION`` should be downgraded to
      one broadcast send instead of targeted fanout.
    """
    value = self._config.get('DISABLE_ADDRESSED_PAYLOAD_SENDS', False)
    if not value:
      value = os.environ.get('EE_DISABLE_ADDRESSED_PAYLOAD_SENDS', '')
    if isinstance(value, str):
      return value.strip().upper() in ['1', 'TRUE', 'YES']
    return bool(value)

  def __heartbeat_targeted_mirror_enabled(self):
    """Return whether this node mirrors its heartbeat to its exact topic."""
    return self._heartbeat_bool_config_value(
      'HEARTBEAT_TARGETED_MIRROR_ENABLED', False,
    )

  def _resolve_publish_targets(self, data, send_to=None):
    """
    Resolve the effective publish targets for an outgoing message.

    Parameters
    ----------
    data : dict
      Prepared outgoing payload data.
    send_to : str or collection or None, optional
      Explicit publish target override. When provided, it takes precedence over
      any destination embedded in the payload.

    Returns
    -------
    list
      Ordered unique publish targets normalized for the transport layer.

    Notes
    -----
    Targeted fanout is only valid when the active send channel exposes
    addressed routing through either ``TARGETED_TOPIC`` or a templated
    broadcast ``TOPIC``. If a payload carries ``EE_DESTINATION`` but the
    channel has only a fixed broadcast topic, the method falls back to a single
    broadcast send and logs the configuration mismatch instead of emitting the
    same payload once per destination onto the broadcast topic. The separate
    ``EE_DISABLE_ADDRESSED_PAYLOAD_SENDS`` rollout flag also forces a single
    broadcast send without the warning so operators can disable targeted sends
    intentionally without spamming logs.
    """
    if send_to is not None:
      return self._normalize_publish_targets(send_to)

    event_type = data.get(ct.PAYLOAD_DATA.EE_EVENT_TYPE, data.get('EE_EVENT_TYPE'))
    if event_type == ct.HEARTBEAT and self.__heartbeat_targeted_mirror_enabled():
      channel_cfg = (
        self._config.get(self._send_channel_name, {})
        if isinstance(self._send_channel_name, str)
        else {}
      )
      targeted_topic = channel_cfg.get('TARGETED_TOPIC')
      if not isinstance(targeted_topic, str) or '{}' not in targeted_topic:
        if not getattr(
          self,
          '_heartbeat_targeted_topic_warning_emitted',
          False,
        ):
          self.P(
            "Heartbeat targeted mirror is enabled but channel '{}' has no "
            "TARGETED_TOPIC. Publishing globally only.".format(
              self._send_channel_name,
            ),
            color='y',
          )
          self._heartbeat_targeted_topic_warning_emitted = True
        return [None]
      own_address = getattr(self.bc_engine, 'address', None)
      if own_address is None:
        return [None]
      return [None, self.bc_engine.maybe_add_prefix(own_address)]

    if event_type != 'PAYLOAD':
      return [None]

    destination = data.get(ct.PAYLOAD_DATA.EE_DESTINATION)
    if destination in [None, [], ()]:
      return [None]

    if self.__disable_addressed_payload_sends():
      return [None]

    channel_cfg = self._config.get(self._send_channel_name, {}) if isinstance(self._send_channel_name, str) else {}
    has_targeted_topic = channel_cfg.get('TARGETED_TOPIC') is not None
    has_templated_topic = '{}' in str(channel_cfg.get('TOPIC', ''))
    if not (has_targeted_topic or has_templated_topic):
      payload_path = data.get(ct.PAYLOAD_DATA.EE_PAYLOAD_PATH, '<Unknown path>')
      self.P(
        "Payload {} includes EE_DESTINATION but channel '{}' has no addressed topic template. Falling back to one broadcast send.".format(
          payload_path, self._send_channel_name
        ),
        color='y'
      )
      return [None]

    return self._normalize_publish_targets(destination)

  def _publish_serialized_message(self, message, data, send_to=None):
    """
    Publish one serialized message to one or many resolved targets.

    Parameters
    ----------
    message : str
      Serialized payload ready to be sent by the transport primitive.
    data : dict
      Signed payload dictionary associated with `message`.
    send_to : str or collection or None, optional
      Explicit publish target override.

    Returns
    -------
    dict
      Aggregate publish result with attempted targets, successful targets,
      failed targets (with any known original positions), private failure details,
      and the total published byte count.

    Examples
    --------
    >>> # The comm loop keeps only the failed destinations when retrying.
    """
    try:
      targets = self._resolve_publish_targets(data=data, send_to=send_to)
    except Exception as exc:
      raise _PublishTargetResolutionError() from exc  # Preserve the cause without rendering it.
    failed_targets = _PublishTargets()
    result = {
      'attempted_targets': targets,
      'successful_targets': [],
      'failed_targets': failed_targets,
      'published_bytes': 0,
      'failed_errors': [],
    }

    for target in targets:
      try:
        self._send(message, send_to=target)
        result['successful_targets'].append(target)
      except Exception as exc:
        failed_targets.append(target)  # Keep the existing retry subset regardless of diagnostic metadata.
        if isinstance(targets, _PublishTargets) and type(target) is str:
          position = targets.positions.get(target)
          if position is not None:
            failed_targets.positions[target] = position
        try:
          result['failed_errors'].append(str(exc))  # Retain this private result for protected callers.
        except Exception:
          result['failed_errors'].append('Transport handoff failed.')

    result['published_bytes'] = len(message) * len(result['successful_targets'])
    return result

  def get_incoming_bandwidth(self):
    result = 0
    self._bandwidth_mutex = True
    if len(self._incoming_lens) > 2:
      interval = self._incoming_times[-1] - self._incoming_times[0]
      result = round(np.sum(self._incoming_lens) / interval / 1024, 2)
    self._bandwidth_mutex = False
    return result

  def get_outgoing_bandwidth(self):
    result = 0
    self._bandwidth_mutex = True
    if len(self._outgoing_lens) > 2:
      interval = self._outgoing_times[-1] - self._outgoing_times[0]
      result = round(np.sum(self._outgoing_lens) / interval / 1024, 2)
    self._bandwidth_mutex = False
    return result

  def _get_server_address(self):
    return

  def _get_errors(self):
    return [], []

  def _decode_heartbeat_message(self, message):
    """Decode a verified outer envelope with its declared formatter."""
    formatter = self._io_formatter_manager.get_required_formatter_from_payload(message)
    if formatter is None:
      return None
    return formatter.decode_output(message)

  def _normalize_heartbeat_address(self, address):
    """Normalize both current and legacy Ratio1 address prefixes."""
    if not isinstance(address, str):
      return None
    lowered = address.lower()
    for prefix in ('0xai_', 'aixp_'):
      if lowered.startswith(prefix):
        return address[len(prefix):]
    if self.bc_engine is not None:
      return self.bc_engine.maybe_remove_prefix(address)
    return address

  def _verify_heartbeat_message(self, message):
    return self.bc_engine.verify(
      message,
      return_full_info=True,
      verify_allowed=False,
      log_hash_sign_fails=False,
      persist_canon_stats=False,
    )

  def _authenticate_raw_heartbeat_message(self, raw_message):
    payload = getattr(raw_message, "payload", raw_message)  # Account for the original wire bytes.
    incoming_len = len(payload) if hasattr(payload, '__len__') else 0
    self.add_incoming(incoming_len)
    return self._heartbeat_ingress_processor.authenticate(raw_message)

  def _commit_authenticated_heartbeat(self, authenticated):
    """Commit a heartbeat through the same NetMon boundary in both ingress modes.

    Parameters
    ----------
    authenticated : object
      Heartbeat authentication result from the ingress processor.

    Returns
    -------
    str
      Processor outcome. ``committed`` means the NetMon registration call returned normally.

    Examples
    --------
    >>> # The ordered worker and synchronous fallback both call this method.
    """
    outcome = self._heartbeat_ingress_processor.commit_authenticated(
      authenticated,
    )
    if outcome != 'invalid_json':
      self._last_activity = time()
    if outcome == 'committed':
      self._record_receive_processed()  # Count the returned registration call after ingress checks.
    return outcome

  def _record_receive_processed(self):
    """Allow the active transport to observe successful consumer processing.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Transports without diagnostics use this no-op.
    """
    return

  def _process_raw_heartbeat_message(self, raw_message):
    authenticated = self._authenticate_raw_heartbeat_message(raw_message)
    return self._commit_authenticated_heartbeat(authenticated)

  def _ensure_heartbeat_ingress_processor(self):
    if getattr(self, '_heartbeat_ingress_processor', None) is None:
      self._heartbeat_ingress_processor = HeartbeatIngressProcessor(
        verify_message=self._verify_heartbeat_message,
        decode_message=self._decode_heartbeat_message,
        register_heartbeat=self._network_monitor.register_heartbeat,
        register_verified_heartbeat=self._network_monitor.register_heartbeat,
        capacity_requested=getattr(self._network_monitor, "capacity_observation_requested", None),
        decompress_text=self.log.decompress_text,
        normalize_address=self._normalize_heartbeat_address,
        auth_mode=self.cfg_heartbeat_auth_mode,
      )
    return self._heartbeat_ingress_processor

  def _process_next_heartbeat_synchronously(self):
    """Preserve heartbeat processing when the worker rollout flag is off."""
    if (
      not self.receives_heartbeat_channel
      or self.heartbeat_ingress_worker_enabled
      or len(self._recv_buff) == 0
    ):
      return None
    self._ensure_heartbeat_ingress_processor()
    raw_message = self._recv_buff.popleft()
    return self._process_raw_heartbeat_message(raw_message)

  def _start_heartbeat_ingress_worker(self):
    """Start the dedicated CTRL consumer after transport initialization."""
    if not self.receives_heartbeat_channel:
      return
    self._ensure_heartbeat_ingress_processor()
    if not self.heartbeat_ingress_worker_enabled:
      self.P(
        "Heartbeat ingress worker is disabled; CTRL heartbeats will be "
        "processed synchronously on the communication loop.",
        color='y',
      )
      return
    if self._heartbeat_ingress_worker is not None and self._heartbeat_ingress_worker.is_alive():
      return

    self._heartbeat_ingress_stop_timed_out = False
    auth_workers = self.cfg_heartbeat_auth_workers
    max_in_flight = self.cfg_heartbeat_auth_max_in_flight
    if max_in_flight < auth_workers:
      self.P(
        "HEARTBEAT_AUTH_MAX_IN_FLIGHT={} is smaller than"
        " HEARTBEAT_AUTH_WORKERS={}; using {} to keep worker"
        " concurrency valid.".format(max_in_flight, auth_workers, auth_workers),
        color='y',
      )
      max_in_flight = auth_workers

    self._heartbeat_ingress_worker = HeartbeatIngressWorker(
      message_buffer=self._recv_buff,
      prepare_message=self._authenticate_raw_heartbeat_message,
      commit_message=self._commit_authenticated_heartbeat,
      prepare_workers=auth_workers,
      max_in_flight=max_in_flight,
      poll_timeout=0.1,
    )
    self._heartbeat_ingress_worker.start()
    self.P(
      "Heartbeat ingress worker started (capacity={}, auth_mode={}, "
      "auth_workers={}, max_in_flight={}).".format(
        self.cfg_heartbeat_ingress_queue_size,
        self.cfg_heartbeat_auth_mode,
        auth_workers,
        max_in_flight,
      ),
      color='g',
    )
    return

  def _stop_heartbeat_ingress_worker(self, drain=True, timeout=10.0):
    worker = self._heartbeat_ingress_worker
    if worker is not None:
      close_recv_buffer = getattr(self._recv_buff, 'close', None)
      if callable(close_recv_buffer):
        close_recv_buffer(discard=not drain)
      worker.stop(drain=drain, timeout=timeout)
      if worker.is_alive():
        worker.stop(drain=False, timeout=0)
        self._heartbeat_ingress_stop_timed_out = True
        printer = getattr(self, 'P', None)
        if callable(printer):
          printer(
            "Heartbeat ingress did not stop within {:.1f}s; verifier stats "
            "were not flushed and shutdown drain is incomplete.".format(
              float(timeout),
            ),
            color='r',
          )
        return False
      self._heartbeat_ingress_stop_timed_out = False
    if (
      worker is not None
      or getattr(self, '_heartbeat_ingress_processor', None) is not None
    ):
      flush_verify_stats = getattr(
        self.bc_engine,
        'flush_verify_canon_stats',
        None,
      )
      if callable(flush_verify_stats):
        flush_verify_stats(wait=True, timeout=timeout)
    return True

  def get_heartbeat_ingress_status(self):
    """Return low-overhead queue and processor conservation snapshots."""
    buffer_snapshot = None
    snapshot = getattr(self._recv_buff, 'snapshot', None)
    if callable(snapshot):
      buffer_snapshot = vars(snapshot())
    processor_snapshot = None
    if self._heartbeat_ingress_processor is not None:
      processor_snapshot = vars(self._heartbeat_ingress_processor.snapshot())
    worker_status = None
    if self._heartbeat_ingress_worker is not None:
      worker_status = {
        'alive': self._heartbeat_ingress_worker.is_alive(),
        'stop_timed_out': getattr(
          self,
          '_heartbeat_ingress_stop_timed_out',
          False,
        ),
        'auth_workers': self._heartbeat_ingress_worker.prepare_workers,
        'in_flight': self._heartbeat_ingress_worker.in_flight,
        'max_in_flight': self._heartbeat_ingress_worker.max_in_flight,
      }
    return {
      'enabled': self.heartbeat_ingress_worker_enabled,
      'queue': buffer_snapshot,
      'processor': processor_snapshot,
      'worker': worker_status,
    }

  def get_error_report(self):
    errors, times = self._get_errors()
    errors = errors + self._error_messages
    times = times + self._error_times
    return errors, times

  def payload_debugger(self, jsonpayload):
    """This method works in conjunction with the `DEBUG_LOG_PAYLOADS` config flag as follows:
      - if `DEBUG_LOG_PAYLOADS` is False, this method is not called
      - if `DEBUG_LOG_PAYLOADS_PIPELINES` has values, we only show payloads from those pipelines
      - if `DEBUG_LOG_PAYLOADS_SIGNATURES` has values, we only show payloads from those signatures


    Parameters
    ----------
    jsonpayload : str
        JSON text of the message that was published (a payload or a command).

    Returns
    -------
    None

    Notes
    -----
    A command is recognised by the payload path it does not carry. Its ``ACTION`` field cannot tell any more:
    commands leave encrypted, so the action is inside the encrypted body. Read by its action, every published
    command would end in the ``Failed debug`` line below, in error color and with the whole envelope.

    Examples
    --------
    >>> self.payload_debugger(message)   # send_wrapper(), after a publish, when DEBUG_LOG_PAYLOADS is on
    """
    pipelines = [x.upper() for x in self.cfg_debug_log_payloads_pipelines]  # constraint pipelines to upper
    signatures = [x.upper() for x in self.cfg_debug_log_payloads_signatures]  # constrain signatures to upper
    
    # payload filter save section
    str_filter = self.cfg_debug_log_payloads_save_filter            
    data = json.loads(jsonpayload)
    if isinstance(str_filter, str) and str_filter in jsonpayload:
      self._save_raw_payload(jsonpayload, prefix='')
    #endif save filter
    # end payload filter save section
    
    show = True
    try:    
      # Only a payload carries a payload path; a command has none, and its action is no longer readable here.
      is_command = ct.PAYLOAD_DATA.EE_PAYLOAD_PATH not in data
      if is_command:
        # this is a SEND command message
        pass
      else:
        pipe = data[ct.PAYLOAD_DATA.EE_PAYLOAD_PATH][1]
        sign = data[ct.PAYLOAD_DATA.EE_PAYLOAD_PATH][2]
        pipe = pipe or ""
        sign = sign or ""
        if len(pipelines) > 0:  # if we have constraint pipelines, we only show those
          show = pipe.upper() in pipelines
        if len(signatures) > 0:  # if we have constraint signatures, we only show those
          show = sign.upper() in signatures
        if show:
          self.P("{}: {}".format(
            len(jsonpayload),
            data[ct.PAYLOAD_DATA.EE_PAYLOAD_PATH])
          )
        #endif show
      #endif send command vs payload
    except:
      self.P("Failed debug: {}".format(data), color='error')
    return
  
  def _check_send_message(self, message):
    """
    This method is called before sending the message to the network.

    Parameters
    ----------
    message : str
        message to be validated.

    Returns
    -------
    bool
        True when the message may be published: its UTF-8 text is at most ``MAX_MESSAGE_LEN`` bytes.

    Raises
    ------
    UnicodeEncodeError
        For a text UTF-8 cannot encode (a lone surrogate). The transport raises the same for such a text;
        ``send_wrapper`` reports it and the message stays pending, as before.

    Notes
    -----
    The size is counted in bytes, as a broker counts a packet. Counted in characters, a text with characters
    outside ASCII was taken for up to four times smaller than it is on the wire.

    Examples
    --------
    >>> self._check_send_message("a" * 1_000_000), self._check_send_message("a" * 1_000_001)
    (True, False)
    >>> self._check_send_message("\u20ac" * 400_000)   # 400,000 characters, 1,200,000 bytes
    False
    """
    
    # Bytes of the UTF-8 text, which is what goes on the wire; before, the number of characters.
    if len(message.encode()) > MAX_MESSAGE_LEN:
      return False
    return True
    
  def maybe_debug_save_message_stage(self, data, stage: str, str_identifier: str = None):
    if self.cfg_debug_save_message_stages:
      if str_identifier is None:
        str_identifier = str(data.get(ct.PAYLOAD_DATA.EE_PAYLOAD_PATH))
      self.log.save_pickle(
        data=data,
        fn=f'{stage}.pickle',
        folder='output',
        subfolder_path=f'debug_message_stages/{str_identifier}'
      )
    # endif cfg_debug_save_message_stages
    return

  def send_wrapper(self, data, send_to: str = None):
    """
    This is the "final exit" function that gets called when the only thing left is to
    json-ify the message and send it to the network with the custom `_send`

    Parameters
    ----------
    data : dict (usually) although could be a list
      the data dictionary.
    send_to : str
      The recipient of the message. This is used in case we want to send the message on a queue that
      is not listened to by all the participants.
      This will only have effect on the formatable communication topics (e.g. root/{}/config).
      For fixed topics, this will be ignored.

    Returns
    -------
    is_ok : int
      `0` when the caller keeps the message for a retry: the publish to one of its targets failed, or a
      step of this method raised (signing, serializing, the size check). `1` when the serialized message is
      larger than ``MAX_MESSAGE_LEN`` bytes: it is dropped with a red line and the caller must not keep it.
      Otherwise the length of the serialized text (in characters, which are bytes for ASCII text) times the
      number of targets it was published to.

    Notes
    -----
    When a fanout send only partially succeeds, the serialized payload remains
    unchanged and ``self._last_send_retry_targets`` is populated with only the
    failed destinations so the comm loop can retry those targets without
    re-broadcasting to the successful ones.

    Examples
    --------
    >>> delivered = self.send_wrapper(msg, send_to=retry_send_to)   # a comm loop, for the message it took
    >>> delivered > 0   # published, or dropped for its size: the loop takes its next message
    True
    """
    is_ok = 0
    self._last_send_retry_targets = None
    self._last_send_outcome = 'preparing'
    stage = 'pre-sign diagnostics'
    try:
      # next step will add the signature, hash, addr and also cleanup the payload
      self.maybe_debug_save_message_stage(
        data=data,
        stage='pre_sign'
      )
      stage = 'signing'
      signed_data = self.__sign(data)
      stage = 'post-sign diagnostics'
      self.maybe_debug_save_message_stage(
        data=signed_data,
        stage='post_sign_pre_jsonify'
      )
      stage = 'serialization'
      message = self._jsonify(signed_data)
      stage = 'debug revalidation'
      if self.cfg_debug_log_payloads_revalidate:
        # debug area for revalidation
        msg_id = signed_data.get(ct.PAYLOAD_DATA.EE_MESSAGE_ID)
        if msg_id is None:
          str_init = signed_data.get(ct.PAYLOAD_DATA.INITIATOR_ID, "UnkSender")
          str_id = signed_data[ct.PAYLOAD_DATA.EE_ID]
          str_action = signed_data.get("ACTION", "Unknown")
          msg_id = f"{str_init}:{str_action}:{str_id}"
        result = self.bc_engine.verify(signed_data)
        if not result.valid:
          self.P("Failed revalidation on dict for {}: {}".format(msg_id, result.message), color='error')
          self._save_raw_payload(signed_data, prefix='_err-d-', pickle=True)
        #endif valid 
        json_data = json.loads(message)
        result = self.bc_engine.verify(json_data)
        if not result.valid:
          self.P("Failed revalidation on json for {}: {}".format(msg_id, result.message), color='error')
          self._save_raw_payload(message, prefix='_err-j-')
        #endif not valid         
      #endif debug area for revalidate
      
      stage = 'size validation'
      if self._check_send_message(message):
        stage = 'transport publish'
        publish_result = self._publish_serialized_message(message=message, data=signed_data, send_to=send_to)
        stage = 'publish reporting'
        published_bytes = publish_result['published_bytes']
        if published_bytes > 0 and self.cfg_debug_log_payloads:
          self.payload_debugger(message)
        if published_bytes > 0:
          self.add_outgoing(published_bytes)
          self._last_activity = time()
        failed_targets = publish_result['failed_targets']
        if failed_targets:
          self._last_send_outcome = 'retry_pending'
          self.has_send_conn = False
          msg = "Transport publish failed for {} of {} targets at transport handoff.".format(
            len(failed_targets), len(publish_result['attempted_targets']),
          )
          if isinstance(failed_targets, _PublishTargets):
            self._last_send_retry_targets = failed_targets  # Keep original positions across retries.
            positions = list(islice(failed_targets.positions.values(), 4))  # Keep the notice bounded.
            if positions:
              shown = ', '.join(map(str, positions))
              suffix = ', ...' if len(failed_targets) > len(positions) else ''
              msg += f' Original target positions: {shown}{suffix}.'
          else:
            self._last_send_retry_targets = list(failed_targets)  # Preserve custom publisher results.
          self.P(msg, color='r')
          self._create_notification(
            notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
            msg=msg,
            displayed=True,
          )
          is_ok = 0
        else:
          self._last_send_outcome = 'paho_handoff'
          is_ok = published_bytes
      else:
        self.P("Message size {:,.1f} KB was dropped for pipeline {}".format(
          # The size the check compared: bytes of the UTF-8 text, not characters.
          len(message.encode()) / 1024, signed_data.get(ct.PAYLOAD_DATA.EE_PAYLOAD_PATH, "<Unknown path>")
          ), color='r'
        )
        self._last_send_outcome = 'terminal_dropped_oversize'
        is_ok = 1 # we return 1 to signal that the message was dropped and should not be preserved
    except Exception as exc:
      self._last_send_outcome = 'retry_pending'
      self.has_send_conn = False
      if stage == 'transport publish' and type(exc) is _PublishTargetResolutionError:
        stage = 'destination resolution'
      msg = f'Message {stage} failed.'  # Only the fixed local stage is safe to report.
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
        msg=msg,
        displayed=True,
      )
    return is_ok

  def maybe_fill_recv_buffer_wrapper(self):
    """Poll the active transport and clear receive readiness on error.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Communicator loops call this before draining received messages.
    """
    try:
      self._maybe_fill_recv_buffer()
    except Exception:
      self.has_recv_conn = False
      msg = 'Transport receive failed.'  # The exception can include untrusted connection or message data.
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
        msg=msg,
      )
    return

  def _jsonify(self, data):
    """
    From data to json. 
    """
    # no need to `replace_nan=True` as the payload is supposed to be already cleaned up
    message = self.log.safe_dumps_json(data, replace_nan=False, ensure_ascii=False)
    return message

  def start(self):
    run_thread_func = None
    if self._comm_type in [ct.COMMS.COMMUNICATION_DEFAULT, "L_" + ct.COMMS.COMMUNICATION_DEFAULT]:
      run_thread_func = self._run_thread_default
    elif self._comm_type in [ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL, "L_" + ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL]:
      run_thread_func = self._run_thread_command_and_control
    elif self._comm_type in [ct.COMMS.COMMUNICATION_HEARTBEATS, "L_" + ct.COMMS.COMMUNICATION_HEARTBEATS]:
      run_thread_func = self._run_thread_heartbeats
    elif self._comm_type in [ct.COMMS.COMMUNICATION_NOTIFICATIONS, "L_" + ct.COMMS.COMMUNICATION_NOTIFICATIONS]:
      run_thread_func = self._run_thread_notifications

    if RUN_ON_THREAD:
      self._thread = Thread(
        target=run_thread_func,
        args=(),
        name=ct.THREADS_PREFIX + 'comm' + run_thread_func.__name__.replace('_run_thread', ''),
        daemon=True,
      )
      self._thread.daemon = True
      self._thread.start()
    else:
      self.P("Warning! Communication Thread does not run on thread", color='e')
      run_thread_func()
    return

  def stop(self):
    """
    Stop this communicator: end its thread, then discard what is still queued.

    Sets both stop signals, closes the buffers that can be closed, stops the heartbeat ingress worker (it drains
    for at most 10 s), then waits for the comm thread without a time limit and clears both buffers.

    Returns
    -------
    None

    Notes
    -----
    The join has no time limit, so everything the comm thread can wait on must end when stop is asked. The
    reconnect back-off (50 s by default) does: the thread waits on ``_stop_event``, which is set here. Before,
    that back-off was a plain sleep, and a node whose only broker was down when it closed stayed in this join
    for up to 50 s per communicator (100 s for the heartbeat and command loops, which reconnect twice in a
    lap); the node's close reached no plugin in that time. A connect attempt that is already running when stop
    is asked is not cut short; it ends at the client's own connect timeout.

    This method is the only place that sets ``_stop`` or ``_stop_event``.

    Examples
    --------
    >>> comm.stop()                       # CommunicationManager.close(), for each communicator
    >>> comm._stop, comm._stop_event.is_set()
    (True, True)
    """
    self._stop = True
    # Wake the comm thread if it is waiting out a failed connect burst: it returns from the wait at once, sees
    # _stop at the top of its next lap and ends, so the join below does not wait for the rest of the back-off.
    self._stop_event.set()
    close_send_buffer = getattr(self._send_buff, 'close', None)
    if callable(close_send_buffer):
      close_send_buffer(discard=False)
    close_recv_buffer = getattr(self._recv_buff, 'close', None)
    if callable(close_recv_buffer):
      close_recv_buffer(discard=False)
    self._stop_heartbeat_ingress_worker(drain=True, timeout=10.0)
    self._thread.join()
    self._finish_outbound_current(terminal_discard=True)
    self._send_buff.clear()
    self._recv_buff.clear()
    self.P('Received `stop` command. Cleaned everything.')
    return

  def get_logs(self):
    logs = []
    while len(self._thread_logs) > 0:
      msg, color = self._thread_logs.popleft()
      logs.append((msg, color))
    return logs
  
  def already_received(self, data):
    """Decide whether a received envelope repeats a recently observed hash.

    Parameters
    ----------
    data : dict
      Parsed message envelope.

    Returns
    -------
    bool
      True when the envelope hash is already present in the deduplication window.

    Examples
    --------
    >>> # Repeated hashes are dropped before the generic consumer observes them.
    """
    payload_hash = data.get(ct.PAYLOAD_DATA.EE_HASH, None)
    already_received = False    
    if payload_hash is not None:
      already_received = payload_hash in self.__deque_received_hashes
      if not already_received:
        self.__deque_received_hashes.append(payload_hash)
    return already_received
    

  def _report_generic_receive_rejection(self, reason):
    """Summarize repeated generic receive rejections at most once a minute per reason.

    Parameters
    ----------
    reason : str
      Fixed category selected at the point where a message was rejected.

    Returns
    -------
    None

    Examples
    --------
    >>> # An invalid JSON envelope produces a warning with its category and count.
    """
    if self.receives_heartbeat_channel:
      return  # CTRL ingress owns its own rejection counters.
    pending = getattr(self, '_generic_receive_rejections', None)
    if pending is None:
      pending = self._generic_receive_rejections = {}  # Only the fixed rejection categories are keys.
    previous, repeats = pending.get(reason, (None, 0))
    now = perf_counter()
    count = min(repeats + 1, 10000)  # Bound the counter under continuous rejection.
    if previous is not None and now - previous < 60:
      pending[reason] = (previous, count)
      return
    pending[reason] = (now, 0)
    display_count = '10000+' if count == 10000 else str(count)
    try:
      self.P(f'Message rejected: {reason} ({display_count} since last report).', color='y')
    except Exception:
      pass  # A logging failure must not change the receive sentinel or drain behavior.

  def get_message(self):
    """Return the next successfully parsed, nonduplicate object to its consumer.

    Parameters
    ----------
    None

    Returns
    -------
    dict or None
      An object ready for the downstream consumer, or no usable message.

    Examples
    --------
    >>> # The command consumer still validates authorization after this stage.
    """
    if len(self._recv_buff) == 0:
      return None  # An idle poll is not a rejected envelope.
    str_msg = self._recv_buff.popleft()
    self.add_incoming(len(str_msg))
    try:
      json_msg = json.loads(str_msg)
      self._last_activity = time()
    except Exception:
      self._report_generic_receive_rejection('invalid JSON')
      return None
    if not isinstance(json_msg, dict):
      self._report_generic_receive_rejection('non-object envelope')
      return None
    if self.already_received(json_msg):
      self._report_generic_receive_rejection('duplicate')
      return None
    if not self.receives_heartbeat_channel:
      self._record_receive_processed()  # Generic handoff precedes command validation or execution.
    return json_msg

  def get_messages(self):
    l = []
    while True:
      msg = self.get_message()
      if msg is None:
        break
      l.append(msg)
    return l

  def get_message_count(self):
    return self._msg_id

  def _mark_outbound_dequeued(self, msg_id, age_at_dequeue_seconds=0.0):
    """Record one command that left the local admission queue."""
    with self._outbound_state_lock:
      self._outbound_current = {
        'message_id': msg_id,
        'state': 'dequeued',
        'dequeued_at': perf_counter(),
        'age_at_dequeue_seconds': max(float(age_at_dequeue_seconds or 0.0), 0.0),
        'retry_attempts': 0,
        'retry_targets_count': 0,
      }

  def _set_outbound_current_state(
      self,
      state,
      retry_targets=None,
      increment_retry=False,
    ):
    """Update the payload-free state of the command currently being sent."""
    with self._outbound_state_lock:
      if self._outbound_current is None:
        return
      self._outbound_current['state'] = state
      if retry_targets is not None:
        if isinstance(retry_targets, (list, tuple, set)):
          self._outbound_current['retry_targets_count'] = len(retry_targets)
        else:
          self._outbound_current['retry_targets_count'] = 1
      if increment_retry:
        self._outbound_current['retry_attempts'] += 1

  def _finish_outbound_current(
      self,
      transport_handoff=False,
      terminal_discard=False,
    ):
    """Account for the terminal local outcome of the current command."""
    with self._outbound_state_lock:
      if self._outbound_current is None:
        return
      if transport_handoff:
        self._outbound_transport_handoffs += 1
      if terminal_discard:
        self._outbound_terminal_discards += 1
      self._outbound_current = None

  def get_inbound_queue_status(self):
    """Return receive admission state when the active buffer is observable."""
    snapshot = getattr(self._recv_buff, 'snapshot', None)
    if callable(snapshot):
      result = vars(snapshot())
      result['discarded'] = result['discarded_on_close']
      result['observable'] = True
      return result
    return {
      'capacity': getattr(self._recv_buff, 'maxlen', None),
      'depth': len(self._recv_buff),
      'observable': False,
    }

  def get_transport_delivery_status(self):
    """Return transport lifecycle state when the wrapper exposes it."""
    controller = getattr(self, '_controller', None)
    getter = getattr(controller, 'get_delivery_lifecycle_status', None)
    return getter() if callable(getter) else None

  def get_outbound_queue_status(self):
    """Return exact process-local command admission and queue state."""
    snapshot = getattr(self._send_buff, 'snapshot', None)
    if callable(snapshot):
      result = vars(snapshot())
      result['discarded'] = result['discarded_on_close']
    else:
      with self._send_buffer_lock:
        depth = len(self._send_buff)
        capacity = getattr(self._send_buff, 'maxlen', None)
        result = {
          'capacity': capacity,
          'depth': depth,
          'admitted': self._send_buffer_admitted,
          'rejected_full': self._send_buffer_rejected_full,
          'dequeued': self._send_buffer_dequeued,
          'discarded': self._send_buffer_discarded,
          'high_water_mark': self._send_buffer_high_water_mark,
          'oldest_age_seconds': None,
          'closed': False,
          'degraded': self._send_buffer_degraded,
          'conserved': self._send_buffer_admitted == (
            self._send_buffer_dequeued + self._send_buffer_discarded + depth
          ),
        }

    with self._outbound_state_lock:
      current = None if self._outbound_current is None else dict(self._outbound_current)
      transport_handoffs = self._outbound_transport_handoffs
      terminal_discards = self._outbound_terminal_discards
    current_age = None
    if current is not None:
      current_age = current.pop('age_at_dequeue_seconds') + max(
        perf_counter() - current.pop('dequeued_at'),
        0.0,
      )
      current['age_seconds'] = current_age
    queue_age = result.get('oldest_age_seconds')
    unfinished_ages = [age for age in [queue_age, current_age] if age is not None]
    result.update({
      'current': current,
      'oldest_unfinished_age_seconds': max(unfinished_ages) if unfinished_ages else None,
      'transport_handoff_completed': transport_handoffs,
      'terminal_discarded_after_dequeue': terminal_discards,
      'completion_conserved': result['dequeued'] == (
        transport_handoffs + terminal_discards + (1 if current is not None else 0)
      ),
      'application_execution_known': False,
    })
    return result

  def send(self, data):
    """Queue one outbound message for the comm loop.

    Parameters
    ----------
    data : Any
      Outbound payload or command object to be prepared later by the
      channel-specific comm loop.

    Notes
    -----
    The queued tuple also carries an internal retry-target override slot. That
    slot starts as ``None`` so the first attempt uses the message's natural
    routing, and later retries can narrow the publish target list without
    mutating the original payload.

    Returns
    -------
    bool or None
      Command communicators return ``True`` when the bounded queue admits the
      command and ``False`` when it rejects the newest command. Other
      communicators preserve the legacy deque contract and return ``None``.
    """
    is_command_communicator = self._comm_type in [
      ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
      "L_" + ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
    ]
    queued_data = deepcopy(data) if is_command_communicator else data

    self._msg_id += 1
    msg_id = self._msg_id
    now = self.log.now_str(nice_print=True, short=False)
    entry = (msg_id, queued_data, now, None)
    if not is_command_communicator:
      self._send_buff.append(entry)
      return

    try_append = getattr(self._send_buff, 'try_append', None)
    if callable(try_append):
      return try_append(entry)

    with self._send_buffer_lock:
      capacity = getattr(self._send_buff, 'maxlen', None)
      if capacity is not None and len(self._send_buff) >= capacity:
        self._send_buffer_rejected_full += 1
        self._send_buffer_degraded = True
        return False
      self._send_buff.append(entry)
      self._send_buffer_admitted += 1
      self._send_buffer_high_water_mark = max(
        self._send_buffer_high_water_mark,
        len(self._send_buff),
      )
      return True

  def _save_raw_payload(self, msg, prefix='', pickle=False):
    try:
      if pickle:
        data = msg
      else:
        data = json.loads(msg)
      msg_id = data[ct.PAYLOAD_DATA.EE_MESSAGE_ID]
      folder = self.log.get_data_subfolder('payloads', force_create=True)
      ext = 'pkl' if pickle else 'txt'
      fn = self.os_path.join(folder, f'{prefix}{msg_id}.{ext}')
      if pickle:
        import pickle
        with open(fn, 'wb') as fhandle:
          pickle.dump(msg, fhandle, protocol=pickle.HIGHEST_PROTOCOL)
      else:
        with open(fn, 'w') as f:
          f.write(msg)
      self.P(f"  Saved payload {msg_id} to {fn}")
    except Exception as exc:
      self.P("Failed raw payload save {}: {}".format(exc, msg), color='r')
    return

  def _save_formatted_payload(self, event_type, signature, formatted_msg):
    fn = '{}_{}_{}.txt'.format(self.log.now_str(), event_type, signature)
    self.log.save_output_json(
      data_json=formatted_msg,
      fname=fn,
      subfolder_path='payloads',
      verbose=False
    )
    return

  def _prepare_message(self, msg, msg_id):
    """
    Final dictionary preparation. This is called in `_run_thread_xxx` together with `send_wrapper`

    Parameters
    ----------
    msg : dict
      the upstream payload dict.
    msg_id : TBD
      TBD.

    Returns
    -------
    msg : dict
      final 'ready-to-json-ify' dict.
      
      
    TODO: review & optimize this method

    """
    WARNING_TIME = 0.1
    dct_original = self.deepcopy(msg) # just to cleanup any possible references still forgotten in the payload
    
    ee_encrypted_payload = dct_original.get(
      ct.PAYLOAD_DATA.EE_IS_ENCRYPTED.lower(), 
      dct_original.get(ct.PAYLOAD_DATA.EE_IS_ENCRYPTED.upper())
    )
    
    ee_encrypted_payload = bool(ee_encrypted_payload) or self.cfg_encrypted_comms
    destination_addr = dct_original.get(ct.PAYLOAD_DATA.EE_DESTINATION)
    destination_id = dct_original.get(ct.PAYLOAD_DATA.EE_DESTINATION_ID) # only for logging atm
    
    ee_id = dct_original.get(ct.EE_ID, None)
    session_id = dct_original.get(ct.PAYLOAD_DATA.SESSION_ID, None)
    
    initiator_id = dct_original.get(ct.PAYLOAD_DATA.INITIATOR_ID, None)
    initiator_addr = dct_original.get(ct.PAYLOAD_DATA.INITIATOR_ADDR, None)
    
    modified_by_id = dct_original.get(ct.PAYLOAD_DATA.MODIFIED_BY_ID, None)
    modified_by_addr = dct_original.get(ct.PAYLOAD_DATA.MODIFIED_BY_ADDR, None)
    
    stream_name = dct_original.get(ct.PAYLOAD_DATA.STREAM_NAME, None)
    signature = dct_original.get(ct.PAYLOAD_DATA.SIGNATURE, None)
    instance_id = dct_original.get(ct.PAYLOAD_DATA.INSTANCE_ID, None)
    payload_path = [ee_id, stream_name, signature, instance_id]
    sequence_number = msg_id  # sequence number for each communicator
    
    # TODO: delete below
    message_id = str(uuid.uuid4())  # unieuq payload ID
    
    ee_timestamp = self.log.now_str(nice_print=True, short=False)
    ee_timezone = self.log.utc_offset
    ee_tz = self.log.timezone
    ee_version = dct_original.get(ct.PAYLOAD_DATA.EE_VERSION, None)
    ee_event_type = dct_original.get(ct.PAYLOAD_DATA.EE_EVENT_TYPE, None)

    # now lets re-create the payload
    dct_outgoing = {
      ct.PAYLOAD_DATA.EE_TIMESTAMP: ee_timestamp,
      ct.PAYLOAD_DATA.EE_TIMEZONE: ee_timezone,
      ct.PAYLOAD_DATA.EE_TZ: ee_tz,
      ct.PAYLOAD_DATA.EE_MESSAGE_SEQ: sequence_number, # TODO: delete
      ct.PAYLOAD_DATA.EE_MESSAGE_ID: message_id,  # TODO: delete (left here for backward compatibility)
      ct.PAYLOAD_DATA.EE_TOTAL_MESSAGES: self.get_message_count(),
      **dct_original
    }

    formatter_name = None
    formatter = None

    if ct.PAYLOAD_DATA.EE_FORMATTER in dct_outgoing:
      # the user defined a custom formatter
      formatter_name = dct_outgoing[ct.PAYLOAD_DATA.EE_FORMATTER]
      formatter = self._io_formatter_manager.get_formatter_by_name(formatter_name)

    elif self._formatter is not None:
      formatter_name = self._formatter_name
      formatter = self._formatter

    if formatter is not None:
      max_elapsed = WARNING_TIME
      dct_outgoing, elapsed = formatter.encode_output(dct_outgoing)
      if elapsed >= max_elapsed:
        self.P(
          "Warning! Formatter time above {} for {}: {:.3f}s".format(
            max_elapsed,
            payload_path, elapsed),
          color='r'
        )
      # endif log too-much-time in formatter
    # endif we have formatter

    dct_outgoing[ct.PAYLOAD_DATA.EE_FORMATTER] = formatter_name    
    dct_output = {}
    
    if destination_addr is None:
      destination_addr, destination_id = None, None
      if initiator_addr is not None:
        destination_addr = initiator_addr
        destination_id = initiator_id
      else:
        destination_addr = modified_by_addr
        destination_id = modified_by_id
    #endif destination    
    if ee_encrypted_payload and destination_addr is not None:
      # encrypt the payload
      str_data = self.log.safe_json_dumps(dct_outgoing, ensure_ascii=False)
      str_enc_data = self.bc_engine.encrypt(
        plaintext=str_data,
        receiver_address=destination_addr, # this can be a address or a list of addresses
      )
      dct_output[ct.PAYLOAD_DATA.EE_ENCRYPTED_DATA] = str_enc_data
      dct_output[ct.PAYLOAD_DATA.EE_IS_ENCRYPTED] = True
      dct_output[ct.PAYLOAD_DATA.EE_DESTINATION] = destination_addr
      if self.cfg_debug_log_payloads:
        self.P("Encrypted {} for '{}' <{}>".format(
          payload_path, destination_id, destination_addr))
    else:
      # just copy data
      dct_output = {
        **dct_outgoing,
        **dct_output,
      }
      dct_output[ct.PAYLOAD_DATA.EE_IS_ENCRYPTED] = False
      if ee_encrypted_payload:
        dct_output[ct.PAYLOAD_DATA.EE_ENCRYPTED_DATA] = "ERROR: No receiver address found!"
    # endif encrypted payload

           
    dct_output[ct.PAYLOAD_DATA.EE_PAYLOAD_PATH] = payload_path    
    
    dct_output[ct.PAYLOAD_DATA.EE_VERSION] = ee_version
    dct_output[ct.PAYLOAD_DATA.EE_EVENT_TYPE] = ee_event_type
    dct_output[ct.PAYLOAD_DATA.SESSION_ID] = session_id
    
    dct_output[ct.PAYLOAD_DATA.INITIATOR_ID] = initiator_id
    dct_output[ct.PAYLOAD_DATA.INITIATOR_ADDR] = initiator_addr
    
    dct_output[ct.PAYLOAD_DATA.MODIFIED_BY_ID] = modified_by_id
    dct_output[ct.PAYLOAD_DATA.MODIFIED_BY_ADDR] = modified_by_addr
    
    dct_output[ct.PAYLOAD_DATA.EE_TIMESTAMP] = ee_timestamp
    dct_output[ct.PAYLOAD_DATA.EE_TIMEZONE] = ee_timezone
    dct_output[ct.PAYLOAD_DATA.EE_TZ] = ee_tz

    ## TODO: DELETE BELOW !
    ### START BACKWARD COMPATIBLE ###
    dct_output[ct.PAYLOAD_DATA.SB_IMPLEMENTATION] = formatter_name
    dct_output[ct.PAYLOAD_DATA.EE_MESSAGE_ID] = message_id # this must be changed to hash after BC is fully operational
    ### END BACKWARD COMPATIBLE ###
    
    # next the EE_HASH, EE_SIGN and EE_SENDER will be added by the BC engine
    
    return dct_output

  def _prepare_command(self, command, receiver_address):
    """
    Build the outgoing form of a command: its action and payload encrypted for the receiver.

    The command is copied, so the caller's object is not changed. ``ACTION`` and ``PAYLOAD`` are taken out of
    the copy, written as one JSON text and encrypted for ``receiver_address`` with this node's key; the
    outgoing command holds the remaining fields (the routing ones), this node's address as sender, the
    encrypted text and the flag that says so.

    Parameters
    ----------
    command : dict
      The command as queued: routing fields plus ``ACTION`` and ``PAYLOAD``.
    receiver_address : str
      Address of the node the command is for; its public key is read from it.

    Returns
    -------
    dict or None
      The outgoing command, or None when the command has no ``ACTION`` or ``PAYLOAD`` field (logged in red).

    Raises
    ------
    Exception
      When the command cannot be encrypted: no receiver address, an address no key can be read from, or text
      that cannot be encoded. Nothing is returned then, so nothing readable is published; the command loop
      drops that command with one red line and goes on with the next.

    Notes
    -----
    Before, a command was encrypted only when ``ENCRYPTED_COMMS`` was set, and it is off by default: commands
    (pipeline configurations with their environment values among them) left readable for every client of
    the brokers, on a topic any of them may subscribe to. There is no unencrypted form any more and no
    setting for one. Receivers need no change: they have always decrypted a command that says it is
    encrypted (the commands of SDK clients arrive this way), and they still accept an unencrypted one from a
    sender of an earlier release.

    Examples
    --------
    >>> out = self._prepare_command(command, receiver_addr)   # the command loop, before it publishes
    >>> out['EE_IS_ENCRYPTED'], 'ACTION' in out, 'PAYLOAD' in out
    (True, False, False)
    """
    try:
      command = deepcopy(command)
      critical_data = {
        ct.COMMS.COMM_SEND_MESSAGE.K_ACTION: command.pop(ct.COMMS.COMM_SEND_MESSAGE.K_ACTION),
        ct.COMMS.COMM_SEND_MESSAGE.K_PAYLOAD: command.pop(ct.COMMS.COMM_SEND_MESSAGE.K_PAYLOAD),
      }
    except Exception:
      self.P('Command fields could not be prepared.', color='r')  # Avoid disclosing command contents.
      return None

    # The action and the payload as one JSON text: the part of a command that is encrypted.
    str_data = self.log.safe_json_dumps(critical_data, ensure_ascii=False)
    # Always encrypted for the receiver, whatever ENCRYPTED_COMMS says; before, only with that setting, which
    # is off by default. A failure raises (no address, an address without a key): there is no unencrypted
    # form to fall back to.
    str_enc_data = self.bc_engine.encrypt(
      plaintext=str_data,
      receiver_address=receiver_address,
      #compressed=True, # default is True
      #embed_compressed=True, # default is True - data will be 13:end instead of 12:end due to compression flag
    )
    # What leaves in place of the action and the payload: the flag receivers read, and the encrypted text.
    critical_data = {
      ct.COMMS.COMM_SEND_MESSAGE.K_EE_IS_ENCRYPTED: True,
      ct.COMMS.COMM_SEND_MESSAGE.K_EE_ENCRYPTED_DATA: str_enc_data,
    }

    dct_outgoing = {
      **command,

      ct.COMMS.COMM_SEND_MESSAGE.K_SENDER_ADDR: self.bc_engine.address,

      **critical_data,
    }

    return dct_outgoing
