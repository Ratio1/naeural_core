"""
IMPORTANT:
  The commands that the `CommunicationManager` responds to are defined directly in the Orchestrator `cmd_handlers_...` methods defined in `core/main/command_handlers.py`
"""

import json
import os
from copy import deepcopy
# sleep: the poll of the wait for the last heartbeat at the node's close.
from time import sleep, time

import numpy as np

from naeural_core import Logger
from naeural_core import constants as ct
from naeural_core.config.runtime_dauth_credentials import get_dauth_credentials
from naeural_core.bc import DefaultBlockEngine, VerifyMessage
from naeural_core.local_libraries import _ConfigHandlerMixin
from naeural_core.manager import Manager
from naeural_core.comm.communication_roles import resolve_receive_roles
from ratio1.bc import EE_VPN_IMPL


def node_is_secured(config_data):
  """
  Returns whether the node runs in secured mode.

  Ratio1 network nodes are always secured and ignore the `SECURED` startup
  value. Only VPN deployments (`EE_VPN_IMPL`) may turn it off through config.

  Parameters
  ----------
  config_data : dict
    The startup configuration.

  Returns
  -------
  bool
    True when the node must drop commands with invalid signatures.
  """
  if not EE_VPN_IMPL:
    return True
  return config_data.get(ct.CONFIG_STARTUP_v2.K_SECURED, False)


class CommunicationManager(Manager, _ConfigHandlerMixin):
  def __init__(self,
               log: Logger,
               config,
               shmem,
               device_version,
               environment_variables=None,
               avail_commands=[],
               **kwargs):
    self.shmem = shmem
    # TODO: add Shared Memory Manager instance to each plugin under ct.SHMEM.COMM
    self.config = config
    self._device_version = device_version

    self._environment_variables = environment_variables
    self._dct_comm_plugins = None
    self._receive_roles = None
    self._last_print_info = time()
    self._command_queues = None
    self.__lst_commands_from_self = []
    self._predefined_commands = avail_commands
    self.default_comm_last_active = None

    self.avg_comm_loop_timings = 0

    self.__local_communication_enabled = False # controls if we should start the local communication
    self.__local_communication_active = False # flag that tells us if the local communication has been started
    self.__heartbeat_receive_disabled_by_policy = False

    super(CommunicationManager, self).__init__(log=log, prefix_log='[COMM]', **kwargs)
    return

  def startup(self):
    super().startup()
    self.config_data = self.config
    self._dct_comm_plugins = self._dct_subalterns
    self._command_queues = self._empty_commands()
    return
  
  @property
  def should_bypass_commands_to_self(self):
    return self._environment_variables.get("LOCAL_COMMAND_BYPASS", True)
  
  @property
  def save_received_commands(self):
    return self._environment_variables.get("SAVE_RECEIVED_COMMANDS", False)
  
  @property
  def blockchain_manager(self) -> DefaultBlockEngine:
    return self.shmem[ct.BLOCKCHAIN_MANAGER]
  
  @property
  def is_secured(self):
    return node_is_secured(self.log.config_data)

  def __runtime_value(self, *keys, default=None):
    env = self._environment_variables or {}
    for key in keys:
      if key in env:
        return env[key]
      if key in os.environ:
        return os.environ[key]
    return default

  def __runtime_bool(self, *keys, default=False):
    """Convert existing policy flags using the historical Logger grammar.

    Returns
    -------
    bool
      Effective policy value, retaining legacy aliases and whitespace behavior.

    Notes
    -----
    Unrecognized nonempty strings warn once per policy key without replacing
    the historical conversion result with a different default.
    """
    value = self.__runtime_value(*keys, default=default)
    if hasattr(self.log, "str_to_bool"):
      result = self.log.str_to_bool(value)
    elif isinstance(value, str):
      result = value.strip().lower() in {"1", "true", "yes", "y", "on"}
    else:
      result = bool(value)
    if (
      isinstance(value, str) and value and not result
      and value.lower() not in {"0", "false", "no", "n", "off"}
    ):
      warned_keys = getattr(self, "_invalid_runtime_bool_warnings", set())
      warning_key = keys[0]
      if warning_key not in warned_keys:
        warned_keys.add(warning_key)
        self._invalid_runtime_bool_warnings = warned_keys
        self.P(
          "Invalid {}={!r}; using legacy boolean conversion result {}.".format(
            warning_key, value, result,
          ),
          color="y",
        )
    return result

  def __runtime_qos(self, *keys):
    """Resolve QoS with legacy integer coercion followed by range validation.

    Returns
    -------
    int or None
      MQTT QoS in 0..2, or None when no override was supplied.
    """
    value = self.__runtime_value(*keys, default=None)
    if value is None or value == "":
      return None
    invalid_message = (
      "Invalid MQTT QoS {!r}. Expected one of 0, 1, 2.".format(value)
    )
    try:
      normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError(invalid_message) from exc
    if normalized not in [0, 1, 2]:
      raise ValueError(invalid_message)
    return normalized

  @property
  def is_supervisor_node(self):
    return self.__runtime_bool("IS_SUPERVISOR_NODE", "EE_SUPERVISOR", default=False)

  @property
  def oracle_only_heartbeat_mode_enabled(self):
    return self.__runtime_bool(
      "EE_NETMON_ORACLE_ONLY_HEARTBEAT_MODE",
      "NETMON_ORACLE_ONLY_HEARTBEAT_MODE",
      default=False,
    )

  @property
  def oracle_only_heartbeat_receive_enabled(self):
    explicit_value = self.__runtime_value(
      "EE_NETMON_ORACLE_ONLY_HEARTBEAT_RECEIVE",
      "NETMON_ORACLE_ONLY_HEARTBEAT_RECEIVE",
      default=None,
    )
    if explicit_value is not None:
      return self.__runtime_bool(
        "EE_NETMON_ORACLE_ONLY_HEARTBEAT_RECEIVE",
        "NETMON_ORACLE_ONLY_HEARTBEAT_RECEIVE",
        default=False,
      )
    return self.oracle_only_heartbeat_mode_enabled and not self.is_supervisor_node

  @property
  def netmon_summary_status_enabled(self):
    explicit_value = self.__runtime_value(
      "EE_NETMON_USE_SUMMARY_STATUS",
      "NETMON_USE_SUMMARY_STATUS",
      default=None,
    )
    if explicit_value is not None:
      return self.__runtime_bool(
        "EE_NETMON_USE_SUMMARY_STATUS",
        "NETMON_USE_SUMMARY_STATUS",
        default=False,
      )
    return self.oracle_only_heartbeat_mode_enabled and not self.is_supervisor_node

  @property
  def should_register_local_self_heartbeat(self):
    # Non-supervisors that intentionally skip CTRL subscriptions still need
    # their own heartbeat in NetMon for self-address API calls. Do not enable
    # this on supervisors, otherwise their self heartbeat can bypass epoch
    # registration when the broker echo later arrives as a duplicate.
    return getattr(self, "_CommunicationManager__heartbeat_receive_disabled_by_policy", False)

  def __has_channel_qos_config(self, config_instance):
    return any(
      isinstance(channel_cfg, dict) and ct.COMMS.QOS in channel_cfg
      for channel_cfg in config_instance.values()
    )

  def _prepare_comm_config_instance(self, config_instance):
    """Apply runtime MQTT options without changing the persisted config.

    Parameters
    ----------
    config_instance : dict
      Broker and topic settings for a central or local communicator.

    Returns
    -------
    dict
      Independent runtime parameters, including dAuth broker candidates only
      when HOST matches the primary allocated in EE_MQTT_HOST. Explicit HOSTS
      and unrelated local or custom broker configurations take precedence.
    """
    config_instance = deepcopy(config_instance)  # Preserve the shared MQTT reference until after comm overrides.
    scoped_mqtt = get_dauth_credentials(getattr(self, 'shmem', None)) is not None
    if (
      not scoped_mqtt  # The private resolver supplies candidates from the same generation as the password.
      and "HOSTS" not in config_instance
      and "HOSTS" not in (self._environment_variables or {})
      and config_instance.get(ct.COMMS.HOST)
      and config_instance[ct.COMMS.HOST] == self.__runtime_value("EE_MQTT_HOST")
    ):
      hosts = self.__runtime_value("EE_MQTT_HOSTS")
      if hosts:
        config_instance["HOSTS"] = hosts
    qos_overrides = [
      (
        ct.COMMS.COMMUNICATION_CTRL_CHANNEL,
        self.__runtime_qos("EE_MQTT_HEARTBEAT_QOS", "MQTT_HEARTBEAT_QOS"),
      ),
      (
        ct.COMMS.COMMUNICATION_CONFIG_CHANNEL,
        self.__runtime_qos("EE_MQTT_COMMAND_QOS", "MQTT_COMMAND_QOS"),
      ),
    ]
    if self.__has_channel_qos_config(config_instance) or any(qos is not None for _, qos in qos_overrides):
      from naeural_core.comm import MQTTWrapper
      if not callable(getattr(MQTTWrapper, "get_channel_qos", None)):
        # Channel-level QoS requires the paired SDK wrapper. Without this guard,
        # a mixed rollout can silently keep using the legacy top-level QoS for
        # both heartbeat and command topics.
        raise RuntimeError(
          "MQTT channel QoS overrides require ratio1.comm.MQTTWrapper.get_channel_qos. "
          "Deploy the matching ratio1/naeural_client update before enabling "
          "EE_MQTT_HEARTBEAT_QOS or EE_MQTT_COMMAND_QOS."
        )
    for channel_name, qos in qos_overrides:
      if qos is None:
        continue
      channel_cfg = config_instance.get(channel_name)
      if not isinstance(channel_cfg, dict):
        raise ValueError("Cannot set QoS for missing MQTT channel '{}'".format(channel_name))
      # Only add/replace QOS inside the existing channel dictionary. Replacing
      # the whole dict would drop TOPIC/TARGETED_TOPIC and silently break routing.
      channel_cfg[ct.COMMS.QOS] = qos
    return config_instance

  def _prepare_comm_instance_paths(self, comm_type, paths):
    paths = dict(paths)
    comm_type = comm_type.upper()
    recv_channel = paths.get("RECV_FROM")
    normalized_recv_channel = recv_channel.upper() if isinstance(recv_channel, str) else recv_channel
    if (
      self.oracle_only_heartbeat_receive_enabled
      and not self.is_supervisor_node
      and normalized_recv_channel == ct.COMMS.COMMUNICATION_CTRL_CHANNEL
    ):
      # In the current topology COMMANDCONTROL receives heartbeats from CTRL,
      # but custom deployments can rename/move instances. Key the rollout policy
      # to the actual CTRL subscription so command receive on CONFIG is not
      # accidentally disabled by communicator name.
      paths["RECV_FROM"] = None
      self.__heartbeat_receive_disabled_by_policy = True
      if not self.netmon_summary_status_enabled:
        self.P(
          "Oracle-only heartbeat receive is enabled but NetMon summary status is disabled. "
          "Remote NetMon display/status APIs will not have a replacement data source.",
          color='r',
        )
    return paths

  @property
  def _device_id(self):
    _id = self.log.config_data.get(ct.CONFIG_STARTUP_v2.K_EE_ID, '')[:ct.EE_ALIAS_MAX_SIZE]
    return _id  

  def _has_failed_comms(self):
    for comm in self._dct_comm_plugins.values():
      if comm.comm_failed_after_retries:
        return comm
    return None

  @property
  def has_failed_comms(self):
    comm = self._has_failed_comms()
    if comm is not None:
      retries = comm._nr_conn_retry_iters
      self.P("Detected {} comm failures on comm {}. This may generate shutdown/restart.".format(
          retries, comm.__class__.__name__
        ), 
        color='error'
      )
      return True
    return False  


  def _verify_command_signature(self, cmd, verify_allowed=False) -> VerifyMessage:
    """Verify a command envelope without logging attacker-controlled fields.

    Parameters
    ----------
    cmd : dict
      Incoming command envelope.
    verify_allowed : bool, optional
      Also check the sender's allow-list status during verification.

    Returns
    -------
    VerifyMessage
      The underlying verification result for the authorization step.

    Examples
    --------
    >>> # The command consumer checks the signature before decrypting the body.
    """
    result = None
    if self.blockchain_manager is not None:
      result = self.blockchain_manager.verify(
        cmd, return_full_info=True, verify_allowed=verify_allowed,
        log_hash_sign_fails=False,  # Failure details can include raw sender or envelope fields.
      )
      if not result.valid:
        self.P('INCOMING: Command signature verification failed.', color='r')
      else:
        self.P('INCOMING: Command signature verified.')
    else:
      raise ValueError("Blockchain Manager is unavailable for verifying the incoming command data")
    return result

  def _load_whitelist_commands(self):
    whitelist_commands_path = os.path.join(self.log.base_folder, ct.WHITELIST_COMMANDS_FILE)
    whitelist_commands = self.log.load_json(whitelist_commands_path)

    if whitelist_commands is None:
      self.P("Creating default whitelist commands file.", verbosity=1)
      self.log.save_json(ct.TEMPLATE_WHITELIST_COMMANDS, whitelist_commands_path)
      whitelist_commands = ct.TEMPLATE_WHITELIST_COMMANDS
    # endif whitelist_commands is None

    return whitelist_commands

  def _reset_whitelist_commands_to_template(self):
    whitelist_commands_path = os.path.join(self.log.base_folder, ct.WHITELIST_COMMANDS_FILE)
    self.log.save_json(ct.TEMPLATE_WHITELIST_COMMANDS, whitelist_commands_path)
    return

  def _verify_whitelist_command(self, cmd):
    # Outside VPN deployments every command needs an authorized sender,
    # whatever the whitelist file on disk says.
    if not EE_VPN_IMPL:
      return False
    template_whitelist_command: list[dict] = self._load_whitelist_commands()
    return any([self.log.match_template(cmd, template) for template in template_whitelist_command])

  def _verify_command_allowed(self, cmd, signed_sender):
    """
    Checks whether a received command may run on this node.

    Parameters
    ----------
    cmd : dict
      The command message, matched against the command whitelist templates.

    signed_sender : str or None
      The address whose key produced the command signature, or None when the
      signature did not verify. Only this address is checked against the
      allowed list: an `EE_SENDER` inside the message is never trusted.

    Returns
    -------
    tuple(bool, str)
      Whether the command is allowed and the reason.
    """
    is_authorized = signed_sender is not None and self.blockchain_manager.is_allowed(signed_sender)
    is_whitelisted = self._verify_whitelist_command(cmd)

    result = is_authorized or is_whitelisted
    result_message = ""

    if is_authorized:
      result_message = "Sender is authorized."
    elif is_whitelisted:
      result_message = "Sender is not authorized but command is allowed due to WHITELIST."
    elif signed_sender is None:
      result_message = "Sender is not authorized: command signature is not valid."
    else:
      result_message = "Sender is not authorized."

    return result, result_message

  def _empty_commands(self):
    return {
      x: [] for x in self._predefined_commands
    }

  def get_received_commands(self):
    # When someone from outside wants to get the received commands, they are automatically refreshed
    # in order to 'make space' for new commands

    # TODO: refactor with deque - this implementation is bad
    ret_received_commands = []
    for k, v in self._command_queues.items(): # for each command type
      for c in v: # for each command of that type
        # each command should be a tuple `payload, sender, session`
        ret_received_commands.append((k, c))
      # endfor each command of that type
    # endfor each command type
    self._command_queues = self._empty_commands()
    return ret_received_commands

  def _get_plugin_class(self, name):
    _module_name, _class_name, _class_def, _class_config = self._get_module_name_and_class(
      locations=ct.PLUGIN_SEARCH.LOC_COMM_PLUGINS,
      name=name,
      suffix=ct.PLUGIN_SEARCH.SUFFIX_COMM_PLUGINS,
      safety_check=True,  # perform safety check
      safe_locations=ct.PLUGIN_SEARCH.SAFE_LOC_COMM_PLUGINS,
    )

    if _class_def is None:
      msg = "Error loading communication plugin '{}'".format(name)
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
        msg=msg,
        info="No code/script defined for communication plugin '{}' in {}".format(
          name, ct.PLUGIN_SEARCH.LOC_COMM_PLUGINS)
      )
      raise ValueError(msg)
    # endif

    return _class_def, _class_config

  def __start_communication(self, config_instance, is_local=False):
    """Start configured instances, keeping receive consumers separate from paths.

    Parameters
    ----------
    config_instance : dict
      Broker parameters for the central or local connection.
    is_local : bool, optional
      Prefix runtime instance names with ``L_`` for the local connection.
    """
    # Resolve before oracle-only policy removes a runtime CTRL subscription.
    self._receive_roles = resolve_receive_roles(self.config["INSTANCES"])
    plugin_name = self.config["TYPE"]
    config_instance = self._prepare_comm_config_instance(config_instance)
    config_instance[ct.EE_ID] = self._device_id
    config_instance[ct.EE_ADDR] = self.blockchain_manager.address

    _class_def, _default_config = self._get_plugin_class(plugin_name)
    id_comm = 0
    for comm_type, paths in self.config["INSTANCES"].items():
      id_comm += 1
      comm_type = comm_type.upper()
      paths = self._prepare_comm_instance_paths(comm_type, paths)

      if not is_local:
        # the default connection, used to communicate with the network
        comm_type = comm_type
      else:
        # the local connection, used for local communication
        comm_type = "L_" + comm_type
      send_channel_name = paths.get("SEND_TO", None)
      recv_channel_name = paths.get("RECV_FROM", None)
      if send_channel_name is not None:
        send_channel_name = send_channel_name.upper()
      if recv_channel_name is not None:
        recv_channel_name = recv_channel_name.upper()
      
      # TODO: set next variable to TRUE if this is the HB handler
      has_extra_receive_buffer = False
      if has_extra_receive_buffer:
        extra_receive_buffer = 47_000
      else:
        extra_receive_buffer = 0

      try:
        comm_plugin = _class_def(
          log=self.log,
          shmem=self.shmem,
          signature=plugin_name,
          comm_type=comm_type,
          default_config=_default_config,
          upstream_config=config_instance,
          environment_variables=self._environment_variables,
          send_channel_name=send_channel_name,
          recv_channel_name=recv_channel_name,
          extra_receive_buffer=extra_receive_buffer,
          timers_section=str(id_comm) + '_' + comm_type,
        )
        comm_plugin.validate(raise_if_error=True)
        comm_plugin.start()
        self.add_subaltern(comm_type, comm_plugin)
      except Exception as exc:
        msg = "Exception '{}' when initializing communication plugin {}".format(exc, plugin_name)
        self.P(msg, color='r')
        self._create_notification(
          notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
          msg=msg,
          autocomplete_info=True
        )
        raise exc
      # end try-except
    # endfor
    return

  def __maybe_start_local_communication(self):
    if self.__local_communication_active:
      self.P("Local communication has already been started", color='y')
      return

    if not self.__local_communication_enabled:
      self.P("Local communication is disabled", color='y')
      return

    # TODO: maybe change LOCAL_PARAMS to something else
    if "LOCAL_PARAMS" not in self.config:
      self.config["LOCAL_PARAMS"] = {
        "HOST": "localhost",
        "PASS": "",
        "PORT": 1883,
        "USER": "",
        "QOS": 0,
        "SECURED": 0,
      }
      self.P("Local communication is not configured! Using default values: localhost:1883 no user and no password")

    local_config_instance = {**self.config["PARAMS"], **self.config["LOCAL_PARAMS"]} 
    self.__start_communication(local_config_instance, is_local=True)
    self.__local_communication_active = True
    return

  def start_communication(self):
    self.__start_communication(self.config["PARAMS"])

    # we use the local communication server for development and on-edge deployments
    self.__maybe_start_local_communication()
    return

  def __select_communicators_and_send(
      self,
      data,
      communicator_name,
      local_only=False,
      return_admission=False,
    ):
    if isinstance(data, dict):
      local_only = local_only or data.get('USE_LOCAL_COMMS_ONLY', False)

    central_communicator = self._dct_comm_plugins[communicator_name]
    local_communicator = self._dct_comm_plugins.get("L_" + communicator_name)

    # maybe the local communicator is disabled
    # TODO: maybe remove redundant check  (local_communicator is not None)
    if not return_admission:
      if self.__local_communication_enabled and local_communicator is not None and self.__local_communication_active:
        local_communicator.send(data)
      if not local_only:
        central_communicator.send(data)
      return central_communicator

    admission = {
      'attempted': [],
      'accepted_by': [],
      'rejected_by': [],
    }
    if self.__local_communication_enabled and local_communicator is not None and self.__local_communication_active:
      admission['attempted'].append('local')
      if local_communicator.send(data):
        admission['accepted_by'].append('local')
      else:
        admission['rejected_by'].append('local')

    if not local_only:
      admission['attempted'].append('central')
      if central_communicator.send(data):
        admission['accepted_by'].append('central')
      else:
        admission['rejected_by'].append('central')

    admission.update({
      'any_admitted': len(admission['accepted_by']) > 0,
      'fully_admitted': (
        len(admission['attempted']) > 0
        and len(admission['rejected_by']) == 0
      ),
      'local_only': bool(local_only),
    })
    return admission

  def send(self, data, event_type='PAYLOAD'):
    if event_type == 'COMMAND':
      receiver_id, receiver_addr, local_only, command_type, command_content = data
      
      # in some cases the receiver_addrs is a non-prefixed address
      receiver_addr = self.blockchain_manager.maybe_add_prefix(receiver_addr) # add prefix if needed

      is_command_to_self = receiver_addr == self.blockchain_manager.address

      if self.should_bypass_commands_to_self and is_command_to_self:
        # if we are the receiver, we bypass sending and receiving the command to the network
        self.P("Bypassing network communication for {} local command to self".format(command_type), color='y')
        self.__lst_commands_from_self.append((command_type, command_content))
        return {
          'attempted': ['self'],
          'accepted_by': ['self'],
          'rejected_by': [],
          'any_admitted': True,
          'fully_admitted': True,
          'local_only': True,
          'bypassed_network': True,
        }
      else:
        # we send the command to the network
        # EE_ID is the receiver ID for command and this is a ambiguity that we need to resolve
        # as well as EE_ADDR is the receiver address
        # but in normal payload messages, EE_ADDR is the sender address as EE_ID is the device ID
        command = {
          ct.EE_ADDR: receiver_addr,
          ct.EE_ID: receiver_id, 
          ct.COMMS.COMM_SEND_MESSAGE.K_ACTION: command_type,
          ct.COMMS.COMM_SEND_MESSAGE.K_PAYLOAD: command_content,
          ct.COMMS.COMM_SEND_MESSAGE.K_INITIATOR_ID: self._device_id,
          ct.COMMS.COMM_SEND_MESSAGE.K_SESSION_ID: self.log.session_id,
          ct.COMMS.COMM_SEND_MESSAGE.K_TIME: self.log.now_str()
        }
        # commands generated by plugins that are in local mode will be sent only locally
        # TODO: check if this is the correct behavior 
        return self.__select_communicators_and_send(
          (receiver_id, receiver_addr, command),
          ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
          local_only=local_only,
          return_admission=True,
        )
    else:
      message = {
        ct.EE_ADDR: self.blockchain_manager.address,
        ct.EE_ID: self._device_id,
        'EE_EVENT_TYPE': event_type,
        'EE_VERSION': self._device_version,
        **data
      }

      if event_type == 'PAYLOAD':
        # payloads should be sent to both local and central communicators
        # payloads need to be sent to local communicators only if a flag is present (flag checked in __select_communicators_and_send)
        communicator = self.__select_communicators_and_send(message, ct.COMMS.COMMUNICATION_DEFAULT, local_only=False)
        if len(communicator.loop_timings) > 0:
          self.avg_comm_loop_timings = np.mean(communicator.loop_timings)
      elif event_type == 'NOTIFICATION':
        self.__select_communicators_and_send(message, ct.COMMS.COMMUNICATION_NOTIFICATIONS, local_only=False)
      elif event_type == 'HEARTBEAT':
        self.__select_communicators_and_send(message, ct.COMMS.COMMUNICATION_HEARTBEATS, local_only=False)
      # endif
    # endif
    return

  def wait_heartbeats_sent(self, timeout):
    """
    Wait until the heartbeat communicator's thread has taken every queued heartbeat, for a bounded time.

    The orderly stop calls this right after it queued the SHUTDOWN heartbeat and before the communicators are
    stopped: a communicator that is stopped discards what is still in its queue, while a message its thread
    has already taken is sent in the same lap when the communicator has its connection. The queue is polled
    every 0.1 s.

    Parameters
    ----------
    timeout : int or float
      Longest time to wait, in seconds.

    Returns
    -------
    None

    Notes
    -----
    This replaces a fixed 5 s sleep at every orderly stop; the thread takes a queued heartbeat within one lap
    (20 ms at the default loop resolution) when its previous message was delivered, so the wait normally ends
    at its first or second poll. The thread takes no new heartbeat while it holds one it could not send (no
    broker connection, or a failed publish): when the time is up and a heartbeat is still queued for that
    reason, one red line says so and the close goes on; the heartbeat is then discarded when the communicator
    stops.

    Only the queue is watched. A heartbeat the thread took while the communicator had no connection is held
    and tried again each lap; this wait returns at once for it, with no line, and it is lost if the
    communicator stops before the connection is back.

    Examples
    --------
    >>> self._comm_manager.wait_heartbeats_sent(timeout=5)   # Orchestrator._maybe_gracefull_stop()
    """
    # The queue the heartbeat communicator's thread takes from; the SHUTDOWN heartbeat was appended to it.
    queued = self._dct_comm_plugins[ct.COMMS.COMMUNICATION_HEARTBEATS]._send_buff
    # The wait ends at this time at the latest.
    deadline = time() + timeout
    # Until the thread took everything or the time is up.
    while len(queued) > 0 and time() < deadline:
      # A short poll: the thread takes a message within one lap.
      sleep(0.1)
    if len(queued) > 0:
      self.P("Last heartbeat not sent after {}s; closing without it.".format(timeout), color='r')
    return

  def close(self):
    self.P("Clossing all comm plugins", color='y')
    for comm in self._dct_comm_plugins.values():
      comm.stop()
    self.__local_communication_active = False
    self.P("Done closing all comm plugins.", color='y')
    return
  
  def __maybe_close_local_communication(self):
    self.P("Clossing all local comm plugins", color='y')
    if not self.__local_communication_active:
      self.P("Local communication is already closed", color='y')
      return

    comms_to_close = [comm for comm in self._dct_comm_plugins.keys() if comm.startswith("L_")]
    for comm_name in comms_to_close:
      comm = self._dct_comm_plugins.pop(comm_name)
      comm.stop()
      del comm
    # endfor
    self.__local_communication_active = False
    self.P("Done closing all local comm plugins.", color='y')
    return

  def enable_local_communication(self):
    """
    Enable local communication. This method will start the local communication if it is not already started.
    """
    self.__local_communication_enabled = True
    self.__maybe_start_local_communication()
    return

  def disable_local_communication(self):
    """
    Disable local communication. This method will stop the local communication if it is started.
    """
    self.__local_communication_enabled = False
    self.__maybe_close_local_communication()
    return

  def maybe_process_incoming(self):
    """Drain the configured command consumer and its optional local counterpart.

    Returns
    -------
    list
      Validated commands ready for orchestrator dispatch. Passive subscribers
      are left untouched, matching the legacy HEARTBEATS-only consumer policy.
    """
    incoming_commands = []
    command_owner = self._receive_roles["command"].upper()
    for name in (command_owner, "L_" + command_owner):
      communicator = self._dct_comm_plugins.get(name)
      if communicator is not None:
        incoming_commands.extend(communicator.get_messages())

    for json_msg in incoming_commands:
      self.process_command_message(json_msg)
    self.process_commands_from_self()
    return self.get_received_commands()

  def get_total_bandwidth(self):
    inkB, outkB = 0, 0
    keys = list(self._dct_comm_plugins.keys())
    for name in keys:
      comm = self._dct_comm_plugins.get(name)
      if comm is not None:
        inkB += comm.get_incoming_bandwidth()
        outkB += comm.get_outgoing_bandwidth()
    return inkB, outkB

  def get_comms_status(self):
    """Build the per-communicator status included in the node heartbeat.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Legacy communication stats with optional queue, ingress and transport data.

    Examples
    --------
    >>> # AppMonitor exports this result as COMM_STATS.
    """
    dct_stats = {}
    try:
      self.default_comm_last_active = self.log.time_to_str(
          self._dct_comm_plugins[ct.COMMS.COMMUNICATION_DEFAULT].last_activity_time
      )
    except Exception:
      self.default_comm_last_active = 'ERROR: activity time unavailable'  # Keep exception data out of status.
    # endtry get last activity time
    
    keys = list(self._dct_comm_plugins.keys())
    for name in keys:
      comm = self._dct_comm_plugins.get(name)
      if comm is not None:
        errors, times = comm.get_error_report()
        comm_status = {
          'SVR': comm.has_server_conn,
          'RCV': comm.has_recv_conn,
          'RCV_DISABLED': getattr(comm, "receive_disabled", False),
          'SND': comm.has_send_conn,
          'ACT': comm.last_activity_time,
          'ADDR': comm.server_address,
          'FAILS': len(errors),
          'ERROR': errors[-1] if len(errors) > 0 else None,
          'ERRTM': times[-1] if len(times) > 0 else None,
          ct.HB.COMM_INFO.IN_KB: comm.get_incoming_bandwidth(),
          ct.HB.COMM_INFO.OUT_KB: comm.get_outgoing_bandwidth(),
        }
        if getattr(comm, 'receives_heartbeat_channel', False):
          comm_status['HEARTBEAT_INGRESS'] = comm.get_heartbeat_ingress_status()
        get_receive_status = getattr(comm, 'get_transport_receive_status', None)
        if callable(get_receive_status):  # Older SDKs and transport plugins can omit this capability.
          transport_receive = get_receive_status()
          if transport_receive is not None:
            comm_status['MQTT_RECEIVE'] = transport_receive
        inbound_queue = comm.get_inbound_queue_status()
        if inbound_queue.get('observable'):
          comm_status['COMMAND_INBOUND_QUEUE'] = inbound_queue
        if name in [
          ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
          "L_" + ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL,
        ]:
          comm_status['COMMAND_OUTBOUND_QUEUE'] = comm.get_outbound_queue_status()
          transport_delivery = comm.get_transport_delivery_status()
          if transport_delivery is not None:
            comm_status['MQTT_DELIVERY'] = transport_delivery
        dct_stats[name] = comm_status
    return dct_stats

  def maybe_show_info(self):
    now = time()
    if (now - self._last_print_info) >= ct.COMMS.COMM_SECS_SHOW_INFO:
      communicator = self._dct_comm_plugins[ct.COMMS.COMMUNICATION_DEFAULT]
      dct_stats = self.get_comms_status()
      keys = list(dct_stats.keys())
      ml = max([len(k) for k in keys])
      lines = []
      inkB, outkB = 0, 0
      for n in dct_stats:
        inkB += dct_stats[n][ct.HB.COMM_INFO.IN_KB]
        outkB += dct_stats[n][ct.HB.COMM_INFO.OUT_KB]
        active = dct_stats[n]['ACT']
        line = '    {}: live {}, conn:{}, rcv:{}, snd:{}, fails:{}, err: {}, {}'.format(
          n + ' ' * (ml - len(n)),
          self.log.time_to_str(active),
          int(dct_stats[n]['SVR']),
          int(dct_stats[n]['RCV']),
          int(dct_stats[n]['SND']),
          dct_stats[n]['FAILS'],
          dct_stats[n]['ERRTM'],
          dct_stats[n]['ADDR'],
        )
        lines.append(line)

      self.P("Showing comms statistics (In/Out/Total {:.2f} kB / {:.2f} kB / {:.2f} kB):\n{}".format(
        inkB, outkB, inkB + outkB,
        "\n".join(lines)),
        color=ct.COLORS.COMM
      )
      self._last_print_info = now
      statistics_payloads_trip = communicator.statistics_payloads_trip
      if len(statistics_payloads_trip):
        self.P(statistics_payloads_trip)
    # endif
    return

  def _save_input_command(self, payload):
    fn = '{}.json'.format(self.log.now_str())
    self.log.save_output_json(
      data_json=payload,
      fname=fn,
      subfolder_path='received_commands',
      verbose=True
    )
    return

  def process_commands_from_self(self):
    for action, payload in self.__lst_commands_from_self:
      # we populate the fields with our data because the message is supposed to be from us
      self.process_decrypted_command(
        action=action,
        payload=payload,
        sender_addr=self.blockchain_manager.address,
        initiator_id=self._device_id,
        session_id=self.log.session_id,
        validated_command=True,
      )
    self.__lst_commands_from_self = []
    return

  def process_decrypted_command(self, action, payload, sender_addr=None, initiator_id=None, session_id=None, validated_command=False, json_msg=None):
    """Queue a recognized command for dispatch after the caller authorizes it.

    Parameters
    ----------
    action : str or None
      Name of the requested action.
    payload : dict or None
      The decrypted command body.
    sender_addr : str, optional
      The address of the sender.
    initiator_id : str, optional
      The identifier of the initiator.
    session_id : str, optional
      The session identifier.
    validated_command : bool, optional
      Whether signature verification succeeded.
    json_msg : dict, optional
      The original envelope, accepted for caller compatibility.

    Returns
    -------
    None

    Examples
    --------
    >>> # The command queues store recognized actions for orchestrator dispatch.
    """
    if action is not None:
      action = action.upper()
      if payload is None:
        self.P('  Command does not contain a payload.', color='y')  # The action can be unrecognized text.
        payload = {}  # initialize payload
      # endif no payload

      if isinstance(payload, dict):
        # we add the sender address to the payload
        payload[ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR] = sender_addr
        # we add or modify payload session & initiator for downstream tasks
        if payload.get(ct.COMMS.COMM_RECV_MESSAGE.K_INITIATOR_ID) is None or initiator_id is not None:
          payload[ct.COMMS.COMM_RECV_MESSAGE.K_INITIATOR_ID] = initiator_id
        if payload.get(ct.COMMS.COMM_RECV_MESSAGE.K_SESSION_ID) is None or session_id is not None:
          payload[ct.COMMS.COMM_RECV_MESSAGE.K_SESSION_ID] = session_id
        # we send the message that this command was validated or not
        payload[ct.COMMS.COMM_RECV_MESSAGE.K_VALIDATED] = validated_command
      # endif

      if action not in self._command_queues.keys():
        self.P('  Command action is unknown.', color='y')
      else:
        # each command is a tuple as below
        self._command_queues[action].append((payload, sender_addr, initiator_id, session_id))
      # endif
    else:
      self.P('  Message does not contain action. Nothing to process...', color='y')
    return

  def process_command_message(self, json_msg):
    """Validate and dispatch an incoming command envelope.

    Parameters
    ----------
    json_msg : dict
      Parsed command envelope from a CONFIG consumer.

    Returns
    -------
    None

    Examples
    --------
    >>> # The command drain hands each parsed envelope to this method for validation.
    """
    device_id = json_msg.get(ct.EE_ID, None)
    action = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_ACTION, None)
    payload = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_PAYLOAD, None)
    initiator_id = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_INITIATOR_ID, None)
    session_id = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_SESSION_ID, None)
    sender_addr = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR, None)
    # next line is actually redundant as it should always be the same as the device_id
    # it was left here for compatibiliy with the normal payload structure
    dest_addr = json_msg.get(ct.PAYLOAD_DATA.EE_DESTINATION, None)
    
    if self.save_received_commands:
      self.P("INCOMING: Saving received command ...")
      self._save_input_command(json_msg)
    #endif save_received_commands

    self.P('INCOMING: Received command envelope.', color='y')  # Its labels are still unverified.
    failed = False

    is_eth_address = self.blockchain_manager.eth_enabled and (self.blockchain_manager.eth_address == device_id)

    if device_id != self._device_id and device_id != self.blockchain_manager.address and not is_eth_address:
      self.P('INCOMING: Message is addressed to another device.', color='y')
      failed = True
      
    ### signature verification    
    # allowed list will be checked later due to the fact that we will do one shot allowed check and 
    # command-whitelist check conditioned by the decryption of the command itsels (to check for potential whitelist)
    _verify_allowed_at_signature = False
    verify_msg = self._verify_command_signature(json_msg, verify_allowed=_verify_allowed_at_signature) 
    if not verify_msg.valid:
      if self.is_secured:
        msg = 'INCOMING: Dropping command after signature verification failed.'
        failed = True
      else:
        msg = 'INCOMING: Continuing command checks under the unsecured-node policy.'
        failed = False
      #endif failed or not
      notif_code=ct.NOTIFICATION_CODES.COMM_RECEIVED_BAD_COMMAND if failed else None
      # TODO: in future maybe we should NOT send notifications for invalid received commands
      #       just ignore them and ze zee zeet
      self.P(msg, color='error')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING,
        msg=msg,
        session_id=None,  # The rejected envelope's session ID has no authentication.
        notif_code=notif_code,
        displayed=False,
      )
    ### end signature verification
    validated_command = verify_msg.valid 


    if failed:
      self.P("INCOMING:   Message dropped.", color='r')      
    else:
      # Not failed, lets process
      is_encrypted = json_msg.get(ct.COMMS.COMM_RECV_MESSAGE.K_EE_IS_ENCRYPTED, False)
      if is_encrypted:
        encrypted_data = json_msg.pop(ct.COMMS.COMM_RECV_MESSAGE.K_EE_ENCRYPTED_DATA, None)
        # TODO: reduce log redundancy
        if dest_addr is not None and dest_addr != self.blockchain_manager.address:
          self.P("INCOMING:   Message is encrypted but not for this device. Decryption will fail.", color='r')
        str_data = self.blockchain_manager.decrypt(
          encrypted_data_b64=encrypted_data, 
          sender_address=sender_addr,
          debug=False, 
        )
        if str_data is None:
          self.P("INCOMING:   Decryption failed with SDKv{}. Message will be probably dropped.".format(
            self.log.version), 
            color='r'
          )
        else:
          try:
            dict_data = json.loads(str_data)
            action = dict_data.get(ct.COMMS.COMM_RECV_MESSAGE.K_ACTION, None)
            payload = dict_data.get(ct.COMMS.COMM_RECV_MESSAGE.K_PAYLOAD, None)
            # Senders encrypt only ACTION and PAYLOAD. The signed envelope keeps
            # EE_SENDER, EE_ID and the other routing fields: the encrypted body
            # must never override them.
            has_ignored_keys = any(
              key not in (ct.COMMS.COMM_RECV_MESSAGE.K_ACTION, ct.COMMS.COMM_RECV_MESSAGE.K_PAYLOAD)
              for key in dict_data
            )
            if has_ignored_keys:
              self.P('INCOMING: Ignoring envelope keys inside the encrypted body.', color='r')
            json_msg[ct.COMMS.COMM_RECV_MESSAGE.K_ACTION] = action
            json_msg[ct.COMMS.COMM_RECV_MESSAGE.K_PAYLOAD] = payload
          except Exception:
            self.P('INCOMING: Could not decode the decrypted command body.', color='r')
      # endif is_encrypted

      # TODO: change this value to False when all participants send encrypted messages
      if not is_encrypted and not self._environment_variables.get("ACCEPT_UNENCRYPTED_COMMANDS", True):
        self.P("INCOMING:   Message is not encrypted. Message dropped because `ACCEPT_UNENCRYPTED_COMMANDS=False`.", color='r')
      else:
        # now that the message is decrypted, we can check if it is allowed or not as well
        # as if it is whitelisted or not
        self.P("INCOMING: Message pre-processed (is_encrypted: {}), verifying allow list...".format(
          is_encrypted
        ))
        # verify() checks the signature with the key of the envelope EE_SENDER,
        # so a valid signature proves the command comes from sender_addr.
        signed_sender = sender_addr if validated_command else None
        allowed, allowed_msg = self._verify_command_allowed(json_msg, signed_sender=signed_sender)
        self.P("INCOMING:   Command allowed check: {}. Reason: {}".format(allowed, allowed_msg), color=None if allowed else 'r')
        if allowed:
          self.process_decrypted_command(
            action=action,
            payload=payload,
            sender_addr=sender_addr,
            initiator_id=initiator_id,
            session_id=session_id,
            validated_command=validated_command,
            json_msg=json_msg
          )
    return

  def validate_macro(self):
    communication = self.config_data
    if communication is None:
      msg = "'COMMUNICATION' is not configured in `config_app.txt`"
      self.add_error(msg)
      return

    plugin_name = communication.get("TYPE", None)
    params = communication.get("PARAMS", None)
    dct_instances = communication.get("INSTANCES", None)

    if plugin_name is None:
      msg = "Parameter 'TYPE' is not configured for 'COMMUNICATION' in `config_app.txt`"
      self.add_error(msg)

    if params is None:
      msg = "Parameter 'PARAMS' is not configured for 'COMMUNICATION' in `config_app.txt`"
      self.add_error(msg)
    else:
      found_channels = []
      for k in params:
        if k in ct.COMMS.COMMUNICATION_VALID_CHANNELS:
          found_channels.append(k)

      if len(set(ct.COMMS.COMMUNICATION_VALID_CHANNELS) - set(found_channels)) != 0:
        self.add_error("Make sure that all communication channels {} are configured as 'PARAMS' for 'COMMUNICATION' in `config_app.txt`".format(
          ct.COMMS.COMMUNICATION_VALID_CHANNELS))
      port = params.get("PORT", None)
      if port is not None:
        if not isinstance(port, int):
          self.add_warning("Parameter 'PORT' is not an integer for 'COMMUNICATION' in `config_app.txt` - casting to int")
          params["PORT"] = int(port)
        # endif not int
      # endif port
          
    #endif params

    if dct_instances is None:
      msg = "Parameter 'INSTANCES' is not configured for 'COMMUNICATION' in `config_app.txt`"
      self.add_error(msg)
    else:
      found_instances = []
      for comm_type, paths in dct_instances.items():
        comm_type = comm_type.upper()
        send_channel_name = paths.get("SEND_TO", None)
        recv_channel_name = paths.get("RECV_FROM", None)
        if send_channel_name is not None:
          send_channel_name = send_channel_name.upper()
        if recv_channel_name is not None:
          recv_channel_name = recv_channel_name.upper()
        if comm_type not in ct.COMMS.COMMUNICATION_VALID_TYPES:
          msg = "Parameter 'INSTANCE' is misconfigured for 'COMMUNICATION' in `config_app.txt` - unknown instance {}; please try one of these: {}".format(
            comm_type, ct.COMMS.COMMUNICATION_VALID_TYPES)
          self.add_error(msg)

        if send_channel_name is not None and send_channel_name not in ct.COMMS.COMMUNICATION_VALID_CHANNELS:
          msg = "Parameter 'INSTANCE' is misconfigured for 'COMMUNICATION' in `config_app.txt` - for instance {} 'SEND_TO' is not valid; please try one of these: {}".format(
            comm_type, ct.COMMS.COMMUNICATION_VALID_CHANNELS)
          self.add_error(msg)

        if recv_channel_name is not None and recv_channel_name not in ct.COMMS.COMMUNICATION_VALID_CHANNELS:
          msg = "Parameter 'INSTANCE' is misconfigured for 'COMMUNICATION' in `config_app.txt` - for instance {} 'RECV_FROM' is not valid; please try one of these: {}".format(
            comm_type, ct.COMMS.COMMUNICATION_VALID_CHANNELS)
          self.add_error(msg)

        found_instances.append(comm_type)
      # endfor
      if len(set(ct.COMMS.COMMUNICATION_VALID_TYPES) - set(found_instances)) != 0:
        self.add_error("Make sure that all communication instances {} are configured as 'INSTANCES' for 'COMMUNICATION' in `config_app.txt`".format(
          ct.COMMS.COMMUNICATION_VALID_TYPES))
      try:
        self._receive_roles = resolve_receive_roles(dct_instances)
      except ValueError as exc:
        self.add_error(
          "Invalid heartbeat/command receive topology in `config_app.txt`: {}".format(exc)
        )

    # endif

    return
